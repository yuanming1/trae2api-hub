"""Render the readable parts of a static HTML page as Markdown."""

import re
from dataclasses import dataclass, field
from urllib.parse import quote, urljoin, urlsplit


HEADINGS = {f"h{level}" for level in range(1, 7)}
BLOCKS = {
    "address", "article", "aside", "button", "caption", "dd", "details", "div", "dt",
    "figcaption", "figure", "footer", "form", "header", "main", "nav", "p", "section",
    "summary",
} | HEADINGS
INLINE_MARKERS = {"b": "**", "strong": "**", "i": "*", "em": "*", "s": "~~", "del": "~~"}
CONTAINERS = BLOCKS | INLINE_MARKERS.keys() | {
    "a", "blockquote", "code", "li", "ol", "pre", "table", "tbody", "td", "th",
    "thead", "tfoot", "tr", "ul",
}


def _escape(text):
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\#*_~\x60\[\]])", r"\\\1", text)


def _fenced(text, language=""):
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    fence = "\x60" * max(3, 1 + max((len(run) for run in re.findall(r"\x60+", text)), default=0))
    return f"{fence}{language}\n{text}\n{fence}"


def as_markdown(text, media):
    if not text.strip() or media in {"text/markdown", "text/x-markdown"}:
        return text
    if media == "application/json" or media.endswith("+json"):
        return _fenced(text, "json")
    if media.endswith("/xml") or media.endswith("+xml"):
        return _fenced(text, "xml")
    return _fenced(text)


@dataclass
class _Element:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def raw_text(self):
        return "".join(child if isinstance(child, str) else child.raw_text() for child in self.children)


def _block(text):
    text = text.strip(" \t\r\n")
    return f"\n\n{text}\n\n" if text else ""


def _join(parts):
    # Merge blank lines between elements while leaving whitespace inside code blocks intact.
    result = []
    pending = 0
    for part in parts:
        body = part.strip("\n")
        if not body:
            pending = max(pending, len(part))
            continue
        leading = len(part) - len(part.lstrip("\n"))
        separator = max(pending, leading)
        if separator and result:
            result.append("\n" * separator)
        result.append(body)
        pending = len(part) - len(part.rstrip("\n"))
    return "".join(result)


class PageMarkdown:
    def __init__(self, url):
        self.url = url
        self.root = _Element("")
        self.stack = [self.root]
        self.primary = []

    def _close(self, tags, boundary=()):
        for i in range(len(self.stack) - 1, 0, -1):
            tag = self.stack[i].tag
            if tag in tags:
                del self.stack[i:]
                break
            if tag in boundary:
                break

    def start(self, tag, attrs, primary=False):
        if tag in {"br", "hr"}:
            self.stack[-1].children.append(_Element(tag))
            return
        if tag == "input":
            attrs = dict(attrs)
            if (attrs.get("type") or "").lower() in {"submit", "button", "reset"}:
                self.stack[-1].children.append(_Element("p", children=[attrs.get("value") or ""]))
            return
        if tag not in CONTAINERS or len(self.stack) >= 64:
            return
        if tag == "li":
            self._close({"li"}, {"ul", "ol"})
        elif tag == "tr":
            self._close({"tr"}, {"table"})
        elif tag in {"td", "th"}:
            self._close({"td", "th"}, {"tr", "table"})
        if tag in BLOCKS or tag in {"blockquote", "ol", "pre", "table", "ul"}:
            self._close({"p"})
        node = _Element(tag, dict(attrs) if tag in {"a", "ol", "code", "table"} else {})
        self.stack[-1].children.append(node)
        self.stack.append(node)
        if primary:
            self.primary.append(node)

    def end(self, tag):
        if tag in CONTAINERS:
            self._close({tag})

    def data(self, text):
        self.stack[-1].children.append(text)

    def render(self, prefer_primary):
        nodes = self.primary if prefer_primary and self.primary else self.root.children
        return _join(self._render(node) for node in nodes)

    def _render(self, node):
        if isinstance(node, str):
            return _escape(re.sub(r"\s+", " ", node))
        tag = node.tag
        if tag == "br":
            return "  \n"
        if tag == "hr":
            return _block("---")
        if tag == "pre":
            code = next((child for child in node.children
                         if isinstance(child, _Element) and child.tag == "code"), None)
            css = (code.attrs.get("class") or "") if code else ""
            language = re.search(r"(?:^|\s)language-([\w+-]+)(?=\s|$)", css)
            return _block(_fenced(node.raw_text(), language[1] if language else ""))
        if tag == "code":
            text = re.sub(r"\s+", " ", node.raw_text()).strip()
            ticks = "\x60" * (1 + max((len(run) for run in re.findall(r"\x60+", text)), default=0))
            pad = " " if text.startswith("\x60") or text.endswith("\x60") else ""
            return f"{ticks}{pad}{text}{pad}{ticks}" if text else ""
        if tag in {"ul", "ol"}:
            return self._list(node)
        if tag == "table":
            return self._table(node)

        text = _join(self._render(child) for child in node.children)
        if tag == "a":
            return self._link(text, node.attrs.get("href") or "")
        if tag in INLINE_MARKERS:
            marker = INLINE_MARKERS[tag]
            return self._inline(text, lambda content: f"{marker}{content}{marker}")
        if tag in HEADINGS:
            return _block(f"{'#' * int(tag[1])} {' '.join(text.split())}") if text.strip() else ""
        if tag == "blockquote":
            return _block("\n".join("> " + line if line else ">" for line in text.strip().splitlines()))
        return _block(text) if tag in BLOCKS else text

    @staticmethod
    def _inline(text, format_text):
        content = text.strip()
        if not content:
            return text
        start = len(text) - len(text.lstrip())
        end = len(text.rstrip())
        return text[:start] + format_text(content) + text[end:]

    def _link(self, text, href):
        if not href:
            return text
        try:
            url = urlsplit(urljoin(self.url, href))
            if url.scheme in {"http", "https"} and url.hostname and not (url.username or url.password):
                target = quote(url.geturl(), safe=":/?#[]@!$&'()*+,;=%")
                return self._inline(text, lambda content: f"[{content}](<{target}>)")
        except ValueError:
            pass
        return text

    def _list(self, node):
        try:
            start = int(node.attrs.get("start") or 1)
        except ValueError:
            start = 1
        start = min(max(start, 0), 999_999_999)
        lines = []
        for child in node.children:
            if not isinstance(child, _Element) or child.tag != "li":
                continue
            text = self._render(child).strip()
            if not text:
                continue
            marker = f"{start}. " if node.tag == "ol" else "- "
            parts = text.split("\n")
            lines.append(marker + parts[0])
            lines.extend(" " * len(marker) + line if line else "" for line in parts[1:])
            start += 1
        return _block("\n".join(lines))

    def _table(self, node):
        rows = []
        header = False
        sections = {"thead", "tbody", "tfoot"}
        children = (item for child in node.children if isinstance(child, _Element)
                    for item in (child.children if child.tag in sections else [child]))
        for child in children:
            if not isinstance(child, _Element) or child.tag != "tr":
                continue
            cells = [cell for cell in child.children
                     if isinstance(cell, _Element) and cell.tag in {"th", "td"}]
            if cells:
                if not rows:
                    header = any(cell.tag == "th" for cell in cells)
                rows.append([self._render(cell) for cell in cells])
        if not rows:
            return _block(_join(self._render(child) for child in node.children))
        width = max(len(row) for row in rows)
        role = (node.attrs.get("role") or "").strip().lower()
        if role in {"presentation", "none"} or (width == 1 and not header):
            return _block("\n\n".join(cell.strip("\n") for row in rows for cell in row if cell.strip()))
        rows = [[" ".join(cell.split()).replace("|", r"\|") for cell in row] for row in rows]
        if width > 64:
            return _block("\n".join("- " + " · ".join(row) for row in rows))
        if not header:
            rows.insert(0, [""] * width)
        rows.insert(1, ["---"] * width)
        return _block("\n".join("| " + " | ".join(row + [""] * (width - len(row))) + " |"
                                for row in rows))
