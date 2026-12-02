"""HTTP CONNECT fallback for web_fetch."""

import base64
import http.client
import os
import socket
from urllib.parse import unquote, urlsplit


DEFAULT_WEB_PROXY = "http://127.0.0.1:10808"
DIRECT_CONNECT_TIMEOUT = 5


def get_web_proxy(setting):
    value = os.environ.get(setting, DEFAULT_WEB_PROXY).strip()
    if not value:
        return None
    parsed = urlsplit(value)
    port = parsed.port
    if (parsed.scheme != "http" or not parsed.hostname or port == 0
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)
            or "\\" in value):
        raise ValueError("invalid HTTP proxy")
    return parsed


def open_tunnel(proxy, host, port, timeout):
    host = host.encode("idna").decode("ascii")
    authority = "[%s]:%d" % (host, port) if ":" in host else "%s:%d" % (host, port)
    lines = ["CONNECT %s HTTP/1.1" % authority, "Host: " + authority]
    if proxy.username is not None:
        credentials = "%s:%s" % (unquote(proxy.username), unquote(proxy.password or ""))
        auth = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
        lines.append("Proxy-Authorization: Basic " + auth)
    sock = socket.create_connection((proxy.hostname, proxy.port or 80), timeout)
    try:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        with http.client.HTTPResponse(sock, method="CONNECT") as response:
            response.begin()
            if response.status != 200:
                raise OSError("HTTP proxy CONNECT returned %d" % response.status)
    except BaseException:
        sock.close()
        raise
    return sock
