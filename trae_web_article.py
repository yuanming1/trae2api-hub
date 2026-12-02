"""Static site adapters and Readability extraction for public HTML."""

import json
import os
import re
from copy import copy
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit


TAG = re.compile(r"<([a-z][\w-]*)\s*((?:[\w:-]+\s*=\s*(?:'[^']*'|\"[^\"]*\")\s*)*)>", re.I)
ATTRIBUTE = re.compile(r"""([\w:-]+)\s*=\s*(['"])(.*?)\2""")
JQUERY = re.compile(r"""\[{2,3}\s*[\[{]?\s*\$\((['"])([^'"]+)\1\)\s*[\]}]{2,4}""")
CSS = re.compile(r"[\w .#,:>+~*()\[\]=\"'-]+")

# Prefer selectors checked against current public HTML for these hosts.
CURRENT_SELECTORS = {
    "blog.csdn.net": ("#content_views", "#article_content"),
    "developer.mozilla.org": ("article#wikiArticle", "main#content"),
}


def _selector(value):
    if not isinstance(value, str):
        return None
    match = TAG.fullmatch(value.strip())
    if match:
        tag, attrs = match.groups()
        conditions = []
        for name, _, text in ATTRIBUTE.findall(attrs):
            name = name.lower()
            values = text.split() if name == "class" else [text]
            operator = "~=" if name == "class" else "="
            for part in values:
                quoted = part.replace("\\", "\\\\").replace('"', '\\"')
                conditions.append(f'[{name}{operator}"{quoted}"]')
        return tag + "".join(conditions)
    match = JQUERY.fullmatch(value.strip())
    if match and CSS.fullmatch(match[2]):
        return match[2]
    return None


def _url_pattern(value):
    match = re.fullmatch(r"(https?|http\*)://([^/?#]+)(.*)", value) if isinstance(value, str) else None
    if not match:
        return None
    scheme, host, path = match.groups()
    path = path or "/"
    if path.endswith("/"):
        path += "*"
    return scheme, host.lower(), path.replace("?", "[?]")


@lru_cache(maxsize=4)
def _rules(path, modified):
    try:
        sites = json.loads(path.read_text(encoding="utf-8-sig")).get("sites", ())
    except (OSError, ValueError, AttributeError):
        return ()
    compiled = []
    for site in sites if isinstance(sites, list) else ():
        if not isinstance(site, dict):
            continue
        pattern = _url_pattern(site.get("url"))
        name = site.get("name")
        includes = CURRENT_SELECTORS.get(name) if isinstance(name, str) else None
        includes = includes or (_selector(site.get("include")),)
        if pattern and includes[0]:
            raw_excludes = site.get("exclude")
            excludes = tuple(filter(None, map(_selector, raw_excludes))) if isinstance(raw_excludes, list) else ()
            compiled.append((pattern, includes, excludes))
    return tuple(compiled)


def load_rules():
    default = Path(__file__).resolve().parent.parent / "simpread" / "src" / "website_list.json"
    path = Path(os.environ.get("TRAE_WEB_FETCH_SITE_RULES", default))
    try:
        return _rules(path, path.stat().st_mtime_ns)
    except OSError:
        return ()


def _matches(rule, parts):
    scheme, host, path = rule
    if scheme != "http*" and scheme != parts.scheme:
        # Simpread's older HTTP rules also apply to the same site's HTTPS pages.
        if (scheme, parts.scheme) != ("http", "https"):
            return False
    hostname = parts.hostname or ""
    target = parts.path + ("?" + parts.query if "?" in path else "")
    return fnmatchcase(hostname, host) and fnmatchcase(target, path)


def site_article(html, url, rules):
    parts = urlsplit(url)
    matches = [(includes, excludes) for pattern, includes, excludes in rules if _matches(pattern, parts)]
    if not matches:
        return None
    try:
        from bs4 import BeautifulSoup
        from soupsieve import SelectorSyntaxError
    except ImportError:
        return None
    soup = BeautifulSoup(html, "lxml")
    for includes, excludes in matches:
        for selector in includes:
            try:
                article = soup.select_one(selector)
            except SelectorSyntaxError:
                continue
            if article is None or not article.get_text(strip=True):
                continue
            if excludes:
                article = copy(article)
            for exclude in excludes:
                try:
                    for unwanted in article.select(exclude):
                        unwanted.decompose()
                except SelectorSyntaxError:
                    continue
            if article.get_text(strip=True):
                return str(article)
    return None


def readable_article(html):
    try:
        from readability import Document
        from lxml import html as lxml_html
        from lxml.etree import ParserError
    except ImportError:
        return None
    try:
        document = Document(html)
        article = document.summary(html_partial=True)
        tree = lxml_html.fromstring(article)
    except (ValueError, ParserError):
        return None
    paragraphs = tree.xpath(".//p[normalize-space()]")
    if len(paragraphs) < 2 or sum(len(p.text_content().strip()) for p in paragraphs) < 180:
        return None
    return article
