"""Bounded public-page fetch for the loopback web-reader integration."""

import codecs
import gzip
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import time
import zlib
from html.parser import HTMLParser
from http.cookiejar import CookieJar, DefaultCookiePolicy
from itertools import groupby
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request

from trae_web_markdown import PageMarkdown, as_markdown
from trae_web_proxy import DIRECT_CONNECT_TIMEOUT, get_web_proxy, open_tunnel
from trae_web_article import load_rules, readable_article, site_article
from trae_web_feishu import feishu_article, is_feishu_doc

MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 100_000
MAX_SCRIPT_TEXT = 512 * 1024
BAIKE_VERIFICATION = "Baidu Baike returned a security verification page"
JSON_ASSIGNMENT = re.compile(r"(?:^|[;\n])\s*(?:(?:var|let|const)\s+)?[\w$]+\s*=\s*(?=[\[{])")
REDIRECTS = {301, 302, 303, 307, 308}
PUBLIC_V6 = ipaddress.ip_network("2000::/3")
HTML_TYPES = ("text/html", "application/xhtml+xml")
TEXT_TYPES = {"text/plain", "text/markdown", "text/x-markdown", "text/x-rst"}
XML_TYPES = {"text/xml", "application/xml", "application/rss+xml", "application/atom+xml"}
GENERIC_TYPES = {"text/plain", "application/octet-stream", "binary/octet-stream"}
HTML_START = re.compile(
    r"<(?:!doctype\s+html\b|(?:html|head|body|title|meta|main|article|section|div|p|h[1-6])(?=[\s/>]))",
    re.I,
)
XML_START = re.compile(r"<(?:\?xml(?=\s)|(?:rss|feed)(?=[\s/>]))", re.I)
LEADING_COMMENTS = re.compile(r"\A\s*(?:<!--[\s\S]*?-->\s*)*")
JS_NOTICE = re.compile(
    r"(?:you need to enable javascript to run this app|"
    r"(?:please )?enable javascript to (?:view|use|continue using) this (?:site|page|app|website)|"
    r"javascript is (?:disabled|required)(?: in your browser)?|"
    r"(?:请启用|请开启)\s*javascript(?:\s*(?:后再访问|以继续|以查看(?:本|此)页面))?)[.!。！]?",
    re.I,
)
BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
    (codecs.BOM_UTF8, "utf-8-sig"),
)
URI_PATH_SAFE = "/!$&'()*+,;=:@%"
# Some public sites serve a script-only compatibility page to bare client identifiers.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class WebFetchError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _BlockedError(Exception):
    """上游 401/403/429：是否改走浏览器渲染由 fetch_page(render=...) 决定。"""
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class PageText(HTMLParser):
    # Textareas can hold application data or escaped CSS rather than prose.
    hidden_tags = {"script", "style", "svg", "template", "noscript", "iframe", "textarea"}
    block_tags = {
        "address", "article", "aside", "blockquote", "br", "button", "caption", "dd",
        "details", "div", "dt", "figcaption", "figure", "footer", "form", "h1", "h2",
        "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "p", "section",
        "summary", "table", "td", "th", "tr",
    }
    content_ids = {"content", "main-content", "mw-content-text"}
    wikipedia_noise_classes = {"ambox", "mw-editsection", "navbox", "navbox-styles"}

    def __init__(self, markdown=None, include_noscript=False, wikipedia=False):
        super().__init__()
        self.markdown = markdown
        self.title = []
        self.text = []
        self.primary = []
        self.primary_tag = None
        self.primary_depth = 0
        self.description = ""
        self.charset = ""
        self.hidden = []
        self.in_head = False
        self.in_title = False
        self.in_pre = False
        self.has_script = False
        self.has_executable_script = False
        self.has_noscript = False
        self.include_noscript = include_noscript
        self.article_scripts = []
        self.in_article_script = False
        self.script_blocks = []
        self.active_script = None
        self.in_link = False
        self.non_link_chars = 0
        self.wikipedia = wikipedia
        self.wikipedia_article = True
        self.excluded_tag = None
        self.excluded_depth = 0

    def _emit(self, data):
        part = (self.in_pre, data)
        self.text.append(part)
        if self.primary_tag is not None:
            self.primary.append(part)

    def handle_starttag(self, tag, attrs):
        if self.excluded_tag:
            if tag == self.excluded_tag:
                self.excluded_depth += 1
            return
        if tag == "script":
            attrs = dict(attrs)
            self.has_script = True
            script_type = (attrs.get("type") or "").strip().lower()
            if script_type in {"", "application/javascript", "text/javascript", "module"}:
                self.has_executable_script = True
            if not self.hidden and "src" not in attrs and script_type in {
                "", "application/json", "application/javascript", "text/javascript", "module",
            }:
                self.active_script = []
                self.script_blocks.append((script_type, self.active_script))
            if not self.hidden and script_type == "application/ld+json":
                self.article_scripts.append([])
                self.in_article_script = True
        elif tag == "noscript":
            self.has_noscript = True
        if tag in self.hidden_tags and not (tag == "noscript" and self.include_noscript):
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag == "head":
            self.in_head = True
        elif tag == "body":
            # A new body ends the head even when its closing tag is omitted.
            self.in_head = False
            if self.wikipedia:
                body_classes = (dict(attrs).get("class") or "").split()
                namespaces = [name for name in body_classes if re.fullmatch(r"ns--?\d+", name)]
                self.wikipedia_article = not namespaces or "ns-0" in namespaces
        elif tag == "title":
            self.in_title = True
        elif tag == "meta":
            self._meta(dict(attrs))
        elif not self.in_head:
            attrs_map = dict(attrs)
            classes = (attrs_map.get("class") or "").split() if self.wikipedia else ()
            if (self.wikipedia and tag in {"div", "nav", "section", "span", "table"}
                    and (attrs_map.get("id") == "toc"
                         or self.wikipedia_noise_classes.intersection(classes))):
                self.excluded_tag, self.excluded_depth = tag, 1
                return
            if tag == "a":
                self.in_link = True
            starts_primary = False
            if self.primary_tag is None and tag in {"main", "article", "div", "section"}:
                primary = "mw-parser-output" in classes if self.wikipedia else (
                    tag in {"main", "article"} or attrs_map.get("role") == "main"
                    or attrs_map.get("id") in self.content_ids
                )
                if primary:
                    self.primary_tag, self.primary_depth = tag, 1
                    starts_primary = True
                    self._emit("\n")
            elif tag == self.primary_tag:
                self.primary_depth += 1
            if self.markdown is not None:
                self.markdown.start(tag, attrs, starts_primary)
            if tag == "pre":
                self._emit("\n")
                self.in_pre = True
            elif tag == "br" or (not self.in_pre and tag in self.block_tags):
                self._emit("\n")
            elif tag == "input":
                attrs = dict(attrs)
                if (attrs.get("type") or "").lower() in {"submit", "button", "reset"}:
                    label = " ".join((attrs.get("value") or "").split())
                    if label:
                        self._emit("\n" + label + "\n")

    def _meta(self, attrs):
        if not self.charset:
            self.charset = attrs.get("charset") or ""
            if (not self.charset and (attrs.get("http-equiv") or "").lower() == "content-type"):
                match = re.search(r'''charset\s*=\s*["']?([\w.-]+)''', attrs.get("content") or "", re.I)
                if match:
                    self.charset = match[1]
        if not self.description and (attrs.get("name") == "description"
                                     or attrs.get("property") == "og:description"):
            self.description = " ".join((attrs.get("content") or "").split())[:1024]

    def handle_endtag(self, tag):
        if self.excluded_tag:
            if tag == self.excluded_tag:
                self.excluded_depth -= 1
                if self.excluded_depth == 0:
                    self.excluded_tag = None
            return
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
                if tag == "script":
                    self.in_article_script = False
                    self.active_script = None
        elif tag == "head":
            self.in_head = False
        elif tag == "title":
            self.in_title = False
        elif not self.in_head:
            if tag == "a":
                self.in_link = False
            if self.markdown is not None:
                self.markdown.end(tag)
            if tag == "pre":
                self.in_pre = False
                self._emit("\n")
            elif not self.in_pre and tag in self.block_tags:
                self._emit("\n")
            if tag == self.primary_tag:
                self.primary_depth -= 1
                if self.primary_depth == 0:
                    self.primary_tag = None

    def handle_data(self, data):
        if self.excluded_tag:
            return
        if self.hidden:
            if self.active_script is not None:
                self.active_script.append(data)
            if self.in_article_script:
                self.article_scripts[-1].append(data)
            return
        if self.in_title:
            self.title.append(data)
        elif not self.in_head:
            if not self.in_link and self.non_link_chars <= 40:
                self.non_link_chars += sum(char.isalnum() for char in data)
            self._emit(data if self.in_pre else re.sub(r"\s+", " ", data))
            if self.markdown is not None:
                self.markdown.data(data)

    @staticmethod
    def _render(parts):
        groups = []
        for pre, run in groupby(parts, key=lambda part: part[0]):
            content = "".join(data for _, data in run)
            if pre:
                content = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            else:
                content = "\n".join(line.strip() for line in content.splitlines() if line.strip())
            if content.strip():
                groups.append(content)
        return "\n".join(groups)

    def result(self, prefer_primary):
        title = " ".join("".join(self.title).split())[:512]
        text = self._render(self.text)
        use_primary = False
        if self.wikipedia:
            text = self._render(self.primary)
            use_primary = True
        elif prefer_primary:
            primary = self._render(self.primary)
            if len(primary) >= max(160, len(text) // 4):
                text = primary
                use_primary = True
        shell = (self.has_script or self.has_noscript) and _is_shell(text, title)
        if self.markdown is not None:
            text = self.markdown.render(use_primary).strip() if text else ""
        return title, text, shell


def _is_shell(text, title):
    if not text:
        return True
    title = title.casefold()
    return all(JS_NOTICE.fullmatch(line) or (
        len(line) <= 80 and (line.casefold() == title or title.startswith(line.casefold() + " "))
    ) for line in text.splitlines() if line.strip())


def _article_body(scripts):
    for parts in scripts:
        try:
            data = json.loads("".join(parts))
        except (ValueError, RecursionError):
            continue
        nodes = [data]
        while nodes:
            node = nodes.pop()
            if isinstance(node, list):
                nodes.extend(reversed(node))
            elif isinstance(node, dict):
                body = node.get("articleBody")
                if isinstance(body, str) and body.strip():
                    return body.strip()
                nodes.extend((node.get("@graph"), node.get("mainEntity")))
    return ""


def _script_json_values(script_blocks):
    decoder = json.JSONDecoder()
    for script_type, parts in script_blocks:
        source = "".join(parts).strip()
        if not source or len(source) > MAX_SCRIPT_TEXT:
            continue
        starts = (0,) if script_type == "application/json" else (
            match.end() for match in JSON_ASSIGNMENT.finditer(source)
        )
        end = 0
        for start in starts:
            if start < end:
                continue
            try:
                value, end = decoder.raw_decode(source, start)
            except (ValueError, RecursionError):
                continue
            yield value


def _authored_entries(value):
    if isinstance(value, dict):
        value = next((value[key] for key in ("quotes", "items", "data")
                      if isinstance(value.get(key), list)), None)
    if not isinstance(value, list):
        return ""
    entries = []
    for row in value:
        if not isinstance(row, dict):
            return ""
        text, author = row.get("text"), row.get("author")
        if isinstance(author, dict):
            author = author.get("name")
        if not (isinstance(text, str) and text.strip()
                and isinstance(author, str) and author.strip()):
            return ""
        entry = " ".join(text.split()) + "\nby " + " ".join(author.split())
        tags = row.get("tags")
        if isinstance(tags, list):
            tags = " ".join(tag.strip() for tag in tags if isinstance(tag, str) and tag.strip())
            if tags:
                entry += "\nTags: " + tags
        entries.append(entry)
    return "\n\n".join(entries)


def _embedded_script_body(script_blocks):
    candidates = (_authored_entries(value) for value in _script_json_values(script_blocks))
    return max(candidates, key=len, default="")


def _parse_html(text, url, markdown, **options):
    parser = PageText(PageMarkdown(url) if markdown else None, **options)
    parser.feed(text)
    parser.close()
    return parser


def _extract_html(text, url, return_format, render=None, fetch_feishu_more=None):
    markdown = return_format == "markdown"
    parts = urlsplit(url)
    prefer_primary = parts.path != "/"
    host = parts.hostname or ""
    if host.endswith(".wikipedia.org") and parts.path.startswith("/wiki/"):
        wiki_parser = _parse_html(text, url, markdown, wikipedia=True)
        title, article, shell = wiki_parser.result(prefer_primary)
        if wiki_parser.wikipedia_article and article and not shell:
            return title, article
    parser = _parse_html(text, url, markdown)
    title, content, shell = parser.result(prefer_primary)
    if is_feishu_doc(parts.scheme, host, parts.path):
        feishu = feishu_article(parser.script_blocks, markdown, fetch_feishu_more)
        if feishu:
            doc_title, article = feishu
            return doc_title or title, article

    # The Wikipedia adapter preserves reference material removed by the upstream rule.
    if not host.endswith(".wikipedia.org"):
        selected = site_article(text, url, load_rules())
        if selected:
            _, article, article_shell = _parse_html(selected, url, markdown).result(False)
            if article and not article_shell:
                return title, article

    navigation_only = parser.has_executable_script and parser.non_link_chars <= 40 and len(content) < 800
    if content and not shell:
        # A short, mostly linked page can be the navigation around a client-rendered list.
        if navigation_only:
            embedded = _embedded_script_body(parser.script_blocks)
            if len(embedded) >= max(80, len(content) + 20):
                return title, embedded
        else:
            # A substantial semantic main is a stronger signal than a generic text score.
            if prefer_primary and len(parser._render(parser.primary)) < 160 and parser.non_link_chars > 40:
                readable = readable_article(text)
                if readable:
                    _, article, _ = _parse_html(readable, url, markdown).result(False)
                    if article:
                        return title, article
            return title, content

    if parser.has_noscript:
        fallback = _parse_html(text, url, markdown, include_noscript=True)
        _, fallback_content, fallback_shell = fallback.result(prefer_primary)
        if fallback_content and not fallback_shell:
            return title, fallback_content
    article = _article_body(parser.article_scripts)
    if article:
        return title, as_markdown(article, "text/plain") if markdown else article
    embedded = _embedded_script_body(parser.script_blocks)
    if embedded:
        return title, embedded
    if render and parser.has_executable_script and title != "百度安全验证":
        rendered = render(text, parser.non_link_chars)
        if rendered:
            # Remove script nodes from the rendered snapshot before classifying it again.
            snapshot = re.sub(r"<script\b[^>]*>[\s\S]*?</script\s*>", "", rendered, flags=re.I)
            rendered_parser = _parse_html(snapshot, url, markdown)
            _, visible, _ = rendered_parser.result(prefer_primary)
            if len(visible) > len(content) + 40 and _clean_rendered_text(visible, title):
                return _extract_html(snapshot, url, return_format)
        if navigation_only and not shell and not parser.description:
            raise WebFetchError(502, "page content did not load after rendering")
    if navigation_only and not shell and content and not render:
        return title, content
    if parser.description:
        description = "[页面描述，未获取到正文]\n" + parser.description
        if markdown:
            description = as_markdown(description, "text/plain")
        return title, content + "\n\n" + description if content else description
    if shell and content:
        raise WebFetchError(502, "page requires JavaScript to render")
    return title, content


def _clean_rendered_text(content, title):
    return not _is_shell(content, title) and any(
        len(re.findall(r"\w", line)) > 20 and not JS_NOTICE.fullmatch(line.strip())
        for line in content.splitlines()
    )


def _target(url):
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)
            or "\\" in url):
        raise WebFetchError(400, "invalid URL")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise WebFetchError(400, "invalid URL") from exc
    ports = {"http": 80, "https": 443}
    if (parts.scheme not in ports or not host or "%" in host
            or parts.username is not None or parts.password is not None
            or port not in (None, ports[parts.scheme])):
        raise WebFetchError(400, "only public HTTP(S) URLs on standard ports are supported")
    try:
        host = host.encode("idna").decode("ascii") if ":" not in host else host
        path = quote(parts.path or "/", safe=URI_PATH_SAFE)
        query = quote(parts.query, safe=URI_PATH_SAFE + "?")
    except UnicodeError as exc:
        raise WebFetchError(400, "invalid URL") from exc
    authority = "[%s]" % host if ":" in host else host
    if port is not None:
        authority += ":%d" % port
    relative = urlunsplit(("", "", path, query, ""))
    canonical = urlunsplit((parts.scheme, authority, path, query, ""))
    return canonical, parts.scheme, host, ports[parts.scheme], relative


def _is_public(value):
    address = ipaddress.ip_address(value)
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if address.version == 6:
        return address in PUBLIC_V6 and not (address.sixtofour or address.teredo)
    return True


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _public_records(host, port):
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not records or any(not _is_public(record[4][0]) for record in records):
        raise WebFetchError(403, "target resolves to a non-public address")
    return records


def _connection(scheme, host, port, deadline, records=None, proxy=None):
    if records is None:
        records = _public_records(host, port)

    def connect_pinned(_address, _timeout, _source):
        last_error = None
        for family, kind, proto, _, sockaddr in records:
            if proxy is not None:
                try:
                    return open_tunnel(proxy, sockaddr[0], port, _remaining(deadline))
                except OSError as exc:
                    last_error = exc
                    continue
            with socket.socket(family, kind, proto) as candidate:
                candidate.settimeout(_remaining(deadline))
                try:
                    candidate.connect(sockaddr)
                except OSError as exc:
                    last_error = exc
                    continue
                return candidate.dup()
        _remaining(deadline)
        raise OSError("could not connect") from last_error

    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = cls(host, port, timeout=_remaining(deadline))
    connection._create_connection = connect_pinned
    return connection


def _request_page(scheme, host, port, path, deadline, proxy, consume, *, cookie=None):
    records = _public_records(host, port)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": ("text/html, application/xhtml+xml, text/plain, text/markdown, "
                   "application/json, application/xml, application/rss+xml, application/atom+xml, */*;q=0.1"),
        "Accept-Encoding": "gzip, deflate",
    }
    if cookie:
        headers["Cookie"] = cookie
    attempts = (None, proxy) if proxy is not None else (None,)
    for via_proxy in attempts:
        attempt_deadline = deadline
        connect_deadline = deadline
        if via_proxy is None and proxy is not None:
            left = _remaining(deadline)
            now = time.monotonic()
            attempt_deadline = deadline - min(2.5, left / 3)
            connect_deadline = min(attempt_deadline, now + DIRECT_CONNECT_TIMEOUT)
        connection = _connection(scheme, host, port, connect_deadline, records, via_proxy)
        try:
            connection.connect()
            sock = connection.sock
            sock.settimeout(_remaining(connect_deadline))
            connection.request("GET", path, headers=headers)
            with connection.getresponse() as response:
                return consume(response, attempt_deadline, sock)
        except (ssl.SSLCertVerificationError, http.client.InvalidURL):
            raise
        except (OSError, http.client.IncompleteRead):
            if via_proxy is not None or proxy is None:
                raise
            _remaining(deadline)
        finally:
            connection.close()


def _read_body(response, deadline, sock):
    body = bytearray()
    while len(body) <= MAX_BYTES:
        sock.settimeout(_remaining(deadline))
        chunk = response.read1(min(64 * 1024, MAX_BYTES + 1 - len(body)))
        if not chunk:
            missing = getattr(response, "length", None)
            if isinstance(missing, int) and missing > 0:
                raise http.client.IncompleteRead(bytes(body), missing)
            return body
        body.extend(chunk)
    raise WebFetchError(413, "page exceeds 2 MiB")


def _decompress(body, compression):
    if compression in ("", "identity"):
        return body
    try:
        if compression in ("gzip", "x-gzip"):
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                body = stream.read(MAX_BYTES + 1)
        else:
            try:
                body = _inflate(body, zlib.MAX_WBITS)
            except zlib.error:
                body = _inflate(body, -zlib.MAX_WBITS)
    except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
        raise WebFetchError(502, "invalid compressed page body") from exc
    if len(body) > MAX_BYTES:
        raise WebFetchError(413, "decompressed page exceeds 2 MiB")
    return body


def _inflate(body, window_bits):
    decoder = zlib.decompressobj(window_bits)
    body = decoder.decompress(body, MAX_BYTES + 1)
    if len(body) <= MAX_BYTES and (not decoder.eof or decoder.unused_data):
        raise WebFetchError(502, "invalid compressed page body")
    return body


def _bom_codec(body):
    return next((codec for bom, codec in BOMS if body.startswith(bom)), None)


def _page_media(body, declared_type, media):
    if declared_type is not None and media not in GENERIC_TYPES:
        return media
    preview = body[:4096].decode(_bom_codec(body) or "latin-1", errors="replace")
    start = LEADING_COMMENTS.match(preview).end()
    if HTML_START.match(preview, start):
        return "text/html"
    if XML_START.match(preview, start):
        return "application/xml"
    return media


def _decode_text(body, media, encoding):
    bom = _bom_codec(body)
    if bom:
        return body.decode(bom, errors="replace")
    declared = _decode_strict(body, encoding, html=media in HTML_TYPES)
    if declared is not None:
        return declared
    if media in HTML_TYPES:
        probe = PageText()
        probe.feed(body[:4096].decode("latin-1"))
        encoding = probe.charset
    elif media in XML_TYPES:
        match = re.match(br'''\s*<\?xml\b[^>]*?\bencoding\s*=\s*["']([\w.-]+)["']''', body[:512], re.I)
        encoding = match[1].decode("ascii") if match else None
    declared = _decode_strict(body, encoding, html=media in HTML_TYPES)
    return declared if declared is not None else body.decode("utf-8", errors="replace")


def _decode_strict(body, encoding, html):
    if not encoding:
        return None
    try:
        codec = codecs.lookup(encoding).name
        if html:
            codec = {"gb2312": "gb18030", "iso8859-1": "cp1252"}.get(codec, codec)
        return body.decode(codec)
    except (LookupError, UnicodeError, ValueError):
        return None


def _baike_verification(response, deadline, sock):
    if response.headers.get_content_type() not in HTML_TYPES:
        return False
    encoding = response.getheader("Content-Encoding", "identity").strip().lower()
    if encoding not in {"", "identity", "gzip", "x-gzip", "deflate"}:
        return False
    try:
        body = _decompress(_read_body(response, deadline, sock), encoding)
    except (OSError, http.client.HTTPException, WebFetchError):
        return False
    return bool(re.search(rb"<title>\s*" + "百度安全验证".encode() + rb"\s*</title\s*>", body, re.I))


def _response_compression(response):
    return response.getheader("Content-Encoding", "identity").strip().lower()


def _resource_response(response, deadline, sock):
    if response.status != 200:
        return None
    compression = _response_compression(response)
    if compression not in {"", "identity", "gzip", "x-gzip", "deflate"}:
        return None
    body = _decompress(_read_body(response, deadline, sock), compression)
    headers = {}
    for key in ("Content-Type", "Access-Control-Allow-Origin", "X-Content-Type-Options"):
        value = response.getheader(key)
        if value is not None:
            headers[key] = value
    return 200, headers, bytes(body)


def _browser_resource(url, deadline, proxy):
    try:
        _, scheme, host, port, path = _target(url)
        return _request_page(scheme, host, port, path, deadline, proxy, _resource_response)
    except (WebFetchError, OSError, http.client.HTTPException):
        return None


def _fetch_feishu_more(url, path, deadline, proxy, guest_jar):
    try:
        target, scheme, host, port, relative = _target(urljoin(url, path))
        request = Request(target)
        guest_jar.add_cookie_header(request)
        page = _request_page(
            scheme, host, port, relative, min(deadline - 0.3, time.monotonic() + 6),
            proxy, _resource_response, cookie=request.get_header("Cookie"),
        )
        return json.loads(page[2]) if page is not None else None
    except (WebFetchError, OSError, http.client.HTTPException, ValueError, RecursionError):
        return None


def _render_page(url, html, deadline, initial_text_chars):
    from trae_web_browser import render_html
    browser_deadline = min(deadline - 0.3, time.monotonic() + 15)
    if browser_deadline <= time.monotonic():
        return None
    rendered = render_html(url, html, browser_deadline, initial_text_chars)
    return rendered if rendered and len(rendered) <= MAX_BYTES else None


def _page_response(response, deadline, sock, host, guest_jar, guest_request):
    if response.status in REDIRECTS:
        if guest_request is not None:
            guest_jar.extract_cookies(response, guest_request)
        return response.getheader("Location"), None, None
    if response.status != 200:
        if (response.status == 403 and host == "baike.baidu.com"
                and _baike_verification(response, deadline, sock)):
            raise WebFetchError(502, BAIKE_VERIFICATION)
        if response.status in (401, 403, 429):
            # 交给 fetch_page 决定：默认回 502，render=True 时改走浏览器渲染。
            raise _BlockedError(response.status)
        raise WebFetchError(502, "page returned HTTP %d" % response.status)
    media = response.headers.get_content_type()
    if (media not in (*HTML_TYPES, *TEXT_TYPES, *XML_TYPES, *GENERIC_TYPES, "application/json")
            and not (media.startswith("application/") and media.endswith("+json"))):
        raise WebFetchError(415, "unsupported page type: %s" % media)
    compression = _response_compression(response)
    if compression not in ("", "identity", "gzip", "x-gzip", "deflate"):
        raise WebFetchError(415, "unsupported HTTP content encoding")
    return None, response.headers, _decompress(_read_body(response, deadline, sock), compression)




def _render_fetch(url, timeout=20, return_format="text"):
    """Fallback: use Playwright Chromium when plain HTTP is blocked."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise WebFetchError(502, "playwright not installed for render fallback")

    deadline = time.monotonic() + min(timeout, 60)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                context = browser.new_context(user_agent=USER_AGENT)
                page = context.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=int((deadline - time.monotonic()) * 1000))
                status = resp.status if resp else 0
                if status >= 400:
                    raise WebFetchError(502, f"page returned HTTP {status}")
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                html = page.content()
                title, text = _extract_html(html, url, return_format)
                if text and text.strip():
                    return {"url": url, "title": title, "content": text, "format": return_format}
                raise WebFetchError(502, "render fallback: no readable text")
            finally:
                context.close()
                browser.close()
    except WebFetchError:
        raise
    except Exception as exc:
        raise WebFetchError(502, f"render fallback failed: {type(exc).__name__}")


def fetch_page(url, timeout=20, return_format="text", render=False):
    """抓取页面。render=True 时，上游 401/403/429 改走 Playwright 整页渲染；
    默认直接回 502（与 HTTP 错误的既有语义一致，也不会在请求路径上起浏览器）。"""
    try:
        return _fetch_page_inner(url, timeout, return_format)
    except _BlockedError as exc:
        if render:
            return _render_fetch(url, timeout, return_format)
        raise WebFetchError(502, "page returned HTTP %d" % exc.status) from exc


def _fetch_page_inner(url, timeout=20, return_format="text"):
    if type(timeout) is not int or not 1 <= timeout <= 60:
        raise WebFetchError(400, "timeout must be an integer from 1 to 60")
    if return_format not in ("markdown", "text"):
        raise WebFetchError(400, "return_format must be markdown or text")
    try:
        proxy = get_web_proxy("TRAE_WEB_FETCH_PROXY")
    except ValueError as exc:
        raise WebFetchError(503, "invalid TRAE_WEB_FETCH_PROXY") from exc
    deadline = time.monotonic() + timeout
    try:
        target = _target(url)
        _, scheme, host, _, path = target
        guest_hosts = ()
        guest_jar = None
        if is_feishu_doc(scheme, host, path):
            # Feishu sets cookies across its account hosts and the document host before serving the page.
            guest_hosts = (host, "accounts.feishu.cn", "login.feishu.cn")
            guest_jar = CookieJar(DefaultCookiePolicy(
                strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain,
            ))
        max_redirects = 8 if guest_hosts else 4
        for hop in range(max_redirects + 1):
            url, scheme, host, port, path = target
            guest_request = None
            cookie = None
            if scheme == "https" and host in guest_hosts:
                guest_request = Request(url)
                guest_jar.add_cookie_header(guest_request)
                cookie = guest_request.get_header("Cookie")
            location, headers, body = _request_page(
                scheme, host, port, path, deadline, proxy,
                lambda response, end, sock: _page_response(
                    response, end, sock, host, guest_jar, guest_request,
                ),
                cookie=cookie,
            )
            if headers is None:
                if hop == max_redirects or not location:
                    raise WebFetchError(502, "redirect limit exceeded or missing location")
                target = _target(urljoin(url, location))
                continue
            _remaining(deadline)
            declared_type = headers.get("Content-Type")
            response_type = headers.get_content_type()
            media = _page_media(body, declared_type, response_type)
            if media in GENERIC_TYPES - {"text/plain"}:
                raise WebFetchError(415, "unsupported page type: %s" % media)
            text = _decode_text(body, media, headers.get_content_charset())
            if (declared_type is None or response_type in GENERIC_TYPES) and "\x00" in text:
                raise WebFetchError(415, "unrecognized binary page")
            title = ""
            if media in HTML_TYPES:
                renderer = None
                fetch_feishu_more = None
                if os.environ.get("TRAE_WEB_FETCH_RENDER", "1") != "0":
                    renderer = lambda html, initial: _render_page(url, html, deadline, initial)
                if guest_hosts and host == guest_hosts[0] and is_feishu_doc(scheme, host, path):
                    fetch_feishu_more = lambda more: _fetch_feishu_more(url, more, deadline, proxy, guest_jar)
                title, text = _extract_html(
                    text, url, return_format, render=renderer, fetch_feishu_more=fetch_feishu_more,
                )
                if host == "baike.baidu.com" and title == "百度安全验证":
                    raise WebFetchError(502, BAIKE_VERIFICATION)
            elif return_format == "markdown":
                text = as_markdown(text, media)
            _remaining(deadline)
            if not text.strip():
                raise WebFetchError(502, "page contains no readable text")
            if len(text) > MAX_TEXT:
                text = text[:MAX_TEXT] + "\n[正文已截断]"
            return {"url": url, "title": title, "content": text, "format": return_format}
    except TimeoutError as exc:
        raise WebFetchError(504, "page read timed out") from exc
    except ssl.SSLCertVerificationError as exc:
        raise WebFetchError(502, "target TLS certificate verification failed") from exc
    except (OSError, http.client.HTTPException, UnicodeError) as exc:
        raise WebFetchError(502, "could not read the target page") from exc
