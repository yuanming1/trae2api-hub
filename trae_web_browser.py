"""Render an HTML response in a fresh browser context."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import BoundedSemaphore


_browser_slots = BoundedSemaphore(2)
_allowed_resources = {"script", "xhr", "fetch"}


def render_html(url, html, deadline, initial_text_chars):
    if not _browser_slots.acquire(blocking=False):
        return None
    try:
        timeout = deadline - time.monotonic()
        if timeout < 1:
            return None
        executable = Path(__file__).resolve()
        try:
            completed = subprocess.run(
                [sys.executable, str(executable)],
                input=json.dumps([url, html, deadline, initial_text_chars]).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                cwd=executable.parent,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if completed.returncode == 0 and completed.stdout:
            return completed.stdout.decode("utf-8", errors="replace")
        return None
    finally:
        _browser_slots.release()


def _render(url, html, deadline, initial_text_chars, fetch_resource):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        return None

    def remaining():
        return max(0, int((deadline - time.monotonic()) * 1000))

    resources = 0
    resource_bytes = 0
    document_sent = False

    def serve(route):
        nonlocal resources, resource_bytes, document_sent
        request = route.request
        if request.url == url and request.resource_type == "document" and not document_sent:
            document_sent = True
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
            return
        if (request.resource_type not in _allowed_resources or request.method != "GET"
                or resources >= 32 or resource_bytes >= 8 * 1024 * 1024):
            route.abort()
            return
        resources += 1
        resource_deadline = min(deadline - 0.75, time.monotonic() + 7)
        asset = fetch_resource(request.url, resource_deadline) if remaining() > 750 else None
        if asset is None:
            route.abort()
            return
        status, headers, body = asset
        resource_bytes += len(body)
        route.fulfill(status=status, headers=headers, body=body)

    try:
        with sync_playwright() as playwright:
            channel = os.environ.get("TRAE_WEB_FETCH_BROWSER_CHANNEL") or None
            browser = playwright.chromium.launch(
                channel=channel, timeout=max(1, remaining()), chromium_sandbox=True,
                args=["--proxy-server=http://127.0.0.1:1", "--proxy-bypass-list=<-loopback>",
                      "--disable-background-networking", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            )
            try:
                context = browser.new_context(service_workers="block", accept_downloads=False)
                context.route("**/*", serve)
                context.route_web_socket("**/*", lambda socket: socket.close())
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=max(1, remaining()))
                page.wait_for_function(r"""initial => {
                    if (!document.body) return false;
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let chars = 0;
                    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
                        const parent = node.parentElement;
                        if (!parent || !parent.getClientRects().length ||
                            parent.closest('a, nav, header, footer, script, style, template, noscript, [hidden]')) {
                            continue;
                        }
                        chars += (node.textContent.match(/[\p{L}\p{N}]/gu) || []).length;
                        if (chars >= initial + 40) return true;
                    }
                    return false;
                }""", arg=initial_text_chars, polling=200, timeout=max(1, remaining() - 750))
                return page.locator("html").evaluate("""node => {
                    const clone = node.cloneNode(true);
                    clone.querySelectorAll('script, template, [hidden]').forEach(node => node.remove());
                    return clone.outerHTML;
                }""", timeout=max(1, remaining())) if remaining() else None
            finally:
                browser.close()
    except (Error, OSError):
        return None


if __name__ == "__main__":
    from trae_web_fetch import _browser_resource
    from trae_web_proxy import get_web_proxy

    page_url, markup, end, initial_chars = json.load(sys.stdin.buffer)
    proxy = get_web_proxy("TRAE_WEB_FETCH_PROXY")
    snapshot = _render(page_url, markup, end, initial_chars,
                       lambda address, limit: _browser_resource(address, limit, proxy))
    if snapshot:
        sys.stdout.buffer.write(snapshot.encode("utf-8"))
