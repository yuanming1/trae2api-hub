"""Extract published Feishu document blocks from the initial HTML."""

import json
import re
from collections import deque
from urllib.parse import urlencode

from trae_web_markdown import _escape, _fenced


CLIENT_VARS = re.compile(r"\bclientVars\s*:\s*(?:Object\(\s*)?(?=\{)")
IMAGE_PREVIEW = (
    "https://internal-api-drive-stream.feishu.cn/space/api/box/stream/download/preview/"
    "{}/?preview_type=16"
)
CONTINUATION_PATH = "/space/api/docx/pages/client_vars"
MAX_CONTINUATIONS = 8


def is_feishu_doc(scheme, host, path):
    return scheme == "https" and host.endswith(".feishu.cn") and path.startswith(
        ("/wiki/", "/docx/", "/docs/"),
    )


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _documents(script_blocks):
    decoder = json.JSONDecoder()
    for _, parts in script_blocks:
        source = "".join(parts)
        if "window.DATA" not in source or "block_map" not in source:
            continue
        for match in CLIENT_VARS.finditer(source):
            try:
                payload, _ = decoder.raw_decode(source, match.end())
            except (ValueError, RecursionError):
                continue
            data = _mapping(_mapping(payload).get("data"))
            if isinstance(data.get("block_map"), dict) and isinstance(data.get("id"), str):
                yield data, payload.get("mode")


def _continuation_cursors(data):
    cursors = data.get("next_cursors")
    if data.get("concurrent") and isinstance(cursors, list) and cursors:
        return [cursor for cursor in cursors if isinstance(cursor, str) and cursor]
    cursor = data.get("cursor")
    return [cursor] if data.get("has_more") and isinstance(cursor, str) and cursor else []


def _load_blocks(data, mode, fetch_more):
    block_map = data["block_map"].copy()
    cursors = _continuation_cursors(data)
    if not cursors:
        return block_map, bool(data.get("has_more"))
    if fetch_more is None or type(mode) is not int:
        return block_map, True

    pending = deque(cursors)
    seen = set()
    incomplete = False
    while pending and len(seen) < MAX_CONTINUATIONS:
        cursor = pending.popleft()
        if cursor in seen:
            incomplete = True
            continue
        seen.add(cursor)
        query = urlencode({"id": data["id"], "mode": mode, "limit": 200, "cursor": cursor})
        payload = _mapping(fetch_more(f"{CONTINUATION_PATH}?{query}"))
        continuation = _mapping(payload.get("data"))
        extra = continuation.get("block_map")
        if payload.get("code") != 0 or not isinstance(extra, dict):
            incomplete = True
            continue
        block_map.update(extra)
        next_cursors = _continuation_cursors(continuation)
        incomplete |= bool(continuation.get("has_more") and not next_cursors)
        pending.extend(next_cursors)
    return block_map, incomplete or bool(pending)


def _text(field):
    attributed = _mapping(_mapping(field).get("initialAttributedTexts"))
    segments = _mapping(attributed.get("text"))
    return "\n".join(value for value in segments.values() if isinstance(value, str))


def _document_blocks(block_map, root_id):
    pending = [root_id]
    seen = set()
    while pending:
        block_id = pending.pop()
        if block_id in seen:
            continue
        seen.add(block_id)
        block = _mapping(_mapping(block_map.get(block_id)).get("data"))
        if not block or block.get("hidden") is True:
            continue
        yield block
        children = block.get("children")
        if isinstance(children, list):
            pending.extend(child for child in reversed(children) if isinstance(child, str))


def _image(block, markdown):
    image = _mapping(block.get("image"))
    token = image.get("token")
    caption = _text(_mapping(image.get("caption")).get("text")).strip()
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token):
        return _escape(caption) if markdown else caption
    alt = " ".join(caption.split()) or "图片"
    target = IMAGE_PREVIEW.format(token)
    return f"![{_escape(alt)}](<{target}>)" if markdown else f"{alt} {target}"


def feishu_article(script_blocks, markdown, fetch_more=None):
    for data, mode in _documents(script_blocks):
        root = _mapping(_mapping(data["block_map"].get(data["id"])).get("data"))
        if root.get("type") != "page":
            continue
        block_map, incomplete = _load_blocks(data, mode, fetch_more)
        blocks = _document_blocks(block_map, data["id"])
        page = next(blocks, {})
        if not page:
            continue
        title = " ".join(_text(page.get("text")).split())[:512]
        content = []
        numbering = 0
        for block in blocks:
            kind = block.get("type")
            if kind == "image":
                image = _image(block, markdown)
                if image:
                    content.append(image)
                continue
            text = _text(block.get("text"))
            if not text.strip():
                continue
            if kind == "code":
                language = block.get("language")
                language = language.lower() if isinstance(language, str) and re.fullmatch(
                    r"[A-Za-z0-9_+-]+", language,
                ) else ""
                content.append(_fenced(text, language) if markdown else text.strip("\n"))
                continue
            text = _escape(text.strip()) if markdown else text.strip()
            heading = re.fullmatch(r"heading([1-6])", kind) if isinstance(kind, str) else None
            if heading:
                numbering = 0
                if markdown:
                    text = "#" * int(heading[1]) + " " + " ".join(text.split())
            elif kind == "ordered":
                seq = block.get("seq")
                numbering = int(seq) if isinstance(seq, str) and re.fullmatch(r"[0-9]{1,9}", seq) else numbering + 1
                text = f"{numbering}. {text}"
            elif kind == "bullet":
                text = "- " + text
            content.append(text)
        if content:
            if title:
                content.insert(0, "# " + _escape(title) if markdown else title)
            if incomplete:
                content.append("[飞书后续文档块未读取]")
            return title, ("\n\n" if markdown else "\n").join(content)
    return None
