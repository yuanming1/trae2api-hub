"""Search through TRAE's native IDE web search API."""

from urllib.parse import urlsplit

import trae_client


class WebSearchError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def validate_search(query, count):
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
        raise WebSearchError(400, "query must contain 1 to 500 characters")
    if type(count) is not int or not 1 <= count <= 10:
        raise WebSearchError(400, "count must be an integer from 1 to 10")
    try:
        query.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise WebSearchError(400, "query must contain valid Unicode") from exc
    return query.strip(), count


def search_web(account, query, count):
    """Search with the selected account and return up to count valid references."""
    try:
        response = trae_client.request_json(
            account, realm=account.realm, path="/api/ide/v1/web_search",
            body={"user_input": query, "top_k": count}, timeout=15,
        )
    except trae_client.UpstreamError as exc:
        if exc.status == 429 or exc.code == 429:
            raise WebSearchError(429, "TRAE search rate limit reached") from exc
        if exc.status == 504 or exc.code == "timeout":
            raise WebSearchError(504, "TRAE search timed out") from exc
        raise WebSearchError(502, "TRAE web search request failed") from exc

    references = response.get("references") if isinstance(response, dict) else None
    if not isinstance(references, list):
        raise WebSearchError(502, "TRAE web search returned an invalid result")

    results = []
    seen = set()
    for reference in references:
        if not isinstance(reference, dict):
            continue
        title, url = reference.get("title"), reference.get("uri")
        if not isinstance(title, str) or not isinstance(url, str):
            continue
        url = url.strip()
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                continue
        except ValueError:
            continue
        if url in seen:
            continue
        seen.add(url)
        snippets = reference.get("snippets")
        snippet = ""
        if isinstance(snippets, list):
            snippet = "\n".join(text.strip() for text in snippets
                                if isinstance(text, str) and text.strip())
        results.append({"title": title.strip(), "url": url, "snippet": snippet})
        if len(results) == count:
            break
    return {"query": query, "results": results}
