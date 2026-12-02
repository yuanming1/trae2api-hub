import gzip
import io
import json
import socket
import unittest
import zlib
from email.message import Message
from unittest.mock import Mock, patch

import trae_web_fetch as fetch


def response(status=200, location=None, body=b"<title>Example</title><p>Readable content</p>",
             content_type="text/html; charset=utf-8", compression=None, cookies=()):
    result = io.BytesIO(body)
    result.status = status
    result.headers = Message()
    if content_type is not None:
        result.headers["Content-Type"] = content_type
    if compression is not None:
        result.headers["Content-Encoding"] = compression
    result.getheader = result.headers.get
    result.info = lambda: result.headers
    for cookie in cookies:
        result.headers.add_header("Set-Cookie", cookie)
    if location:
        result.headers["Location"] = location
    return result


class WebFetchTests(unittest.TestCase):
    def setUp(self):
        renderer = patch.object(fetch, "_render_page", return_value=None)
        renderer.start()
        self.addCleanup(renderer.stop)
        self.records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        dns = patch.object(fetch.socket, "getaddrinfo", return_value=self.records)
        self.resolve = dns.start()
        self.addCleanup(dns.stop)
        env = patch.dict("os.environ", {"TRAE_WEB_FETCH_PROXY": "http://127.0.0.1:10808"})
        env.start()
        self.addCleanup(env.stop)

    def test_direct_success_skips_proxy(self):
        direct = Mock()
        direct.getresponse.return_value = response()
        with patch.object(fetch, "_connection", return_value=direct) as connection:
            self.assertEqual(fetch.fetch_page("https://example.com/")["title"], "Example")
        connection.assert_called_once()
        self.assertIsNone(connection.call_args.args[-1])

    def test_browser_compatible_request_gets_readable_https_homepage(self):
        direct = Mock()

        def public_homepage():
            headers = direct.request.call_args.kwargs["headers"]
            if "AppleWebKit/537.36" not in headers["User-Agent"]:
                return response(body=b"<script>location.replace('http://example.com/')</script>")
            return response(body=b"""
                <head><title>Example Search</title><style>head CSS</style></head>
                <body><nav>News</nav><button>Search</button>
                <textarea style="display:none">&lt;style&gt;.result{}&lt;/style&gt;</textarea>
                <ul><li>Trending story</li></ul>
                <textarea hidden>{"hotsearch": []}</textarea>
                <img src="logo.png" alt="Logo"><footer>Registration</footer></body>
            """)

        direct.getresponse.side_effect = public_homepage
        with patch.object(fetch, "_connection", return_value=direct) as connection:
            result = fetch.fetch_page("https://example.com/")
        self.assertEqual(result["url"], "https://example.com/")
        self.assertEqual(result["title"], "Example Search")
        self.assertEqual(result["content"], "News\nSearch\nTrending story\nRegistration")
        connection.assert_called_once()

    def test_connect_failure_uses_pinned_address_through_proxy(self):
        direct = Mock()
        direct.connect.side_effect = ConnectionRefusedError()
        fallback = Mock()
        fallback.getresponse.return_value = response()
        with patch.object(fetch, "_connection", side_effect=[direct, fallback]) as connection:
            result = fetch.fetch_page("https://example.com/")
        self.assertEqual(result["content"], "Readable content")
        self.assertEqual(connection.call_count, 2)
        scheme, host, port, _, records, proxy = connection.call_args.args
        self.assertEqual((scheme, host, port), ("https", "example.com", 443))
        self.assertIs(records, self.records)
        self.assertEqual((proxy.hostname, proxy.port), ("127.0.0.1", 10808))
        self.resolve.assert_called_once()
        direct.close.assert_called_once()
        with patch.object(fetch, "open_tunnel") as tunnel:
            conn = fetch._connection(scheme, host, port, float("inf"), records, proxy)
            conn._create_connection((host, port), 10, None)
        self.assertEqual(tunnel.call_args.args[:3], (proxy, "93.184.216.34", 443))

    def test_body_timeout_retries_only_the_failed_resource(self):
        proxy = fetch.get_web_proxy("TRAE_WEB_FETCH_PROXY")
        direct = Mock()
        timed_out = response(content_type="application/javascript")
        timed_out.read1 = Mock(side_effect=[b"partial script", TimeoutError()])
        direct.getresponse.return_value = timed_out
        retried = Mock()
        retried.getresponse.return_value = response(
            body=b"complete script", content_type="application/javascript")
        next_resource = Mock()
        next_resource.getresponse.return_value = response(body=b"{}", content_type="application/json")
        deadline = fetch.time.monotonic() + 6

        with patch.object(fetch, "_connection", side_effect=[direct, retried, next_resource]) as connection:
            script = fetch._browser_resource("https://example.com/main.js", deadline, proxy)
            data = fetch._browser_resource("https://example.com/article.json", deadline, proxy)

        self.assertEqual(script[2], b"complete script")
        self.assertEqual(data[2], b"{}")
        self.assertEqual([call.args[-1] for call in connection.call_args_list], [None, proxy, None])
        for transport in (direct, retried):
            self.assertEqual(transport.request.call_args.args[:2], ("GET", "/main.js"))
            transport.close.assert_called_once()
        self.assertTrue(timed_out.closed)

    def test_early_eof_retries_the_page_body(self):
        short = response(body=b"<title>Partial</title>")
        short.length = 100
        direct, retried = Mock(), Mock()
        direct.getresponse.return_value = short
        retried.getresponse.return_value = response()
        with patch.object(fetch, "_connection", side_effect=[direct, retried]) as connection:
            self.assertEqual(fetch.fetch_page("https://example.com/")["title"], "Example")
        self.assertIsNone(connection.call_args_list[0].args[-1])
        self.assertEqual(connection.call_args_list[1].args[-1].port, 10808)
        self.assertTrue(short.closed)

    def test_unavailable_proxy_ends_resource_download_after_one_retry(self):
        direct, proxy_connection = Mock(), Mock()
        timed_out = response(content_type="application/javascript")
        timed_out.read1 = Mock(side_effect=TimeoutError())
        direct.getresponse.return_value = timed_out
        proxy_connection.connect.side_effect = ConnectionRefusedError()
        proxy = fetch.get_web_proxy("TRAE_WEB_FETCH_PROXY")
        with patch.object(fetch, "_connection", side_effect=[direct, proxy_connection]) as connection:
            result = fetch._browser_resource("https://example.com/main.js", fetch.time.monotonic() + 6, proxy)
        self.assertIsNone(result)
        self.assertEqual([call.args[-1] for call in connection.call_args_list], [None, proxy])

    def test_http_error_skips_proxy_and_private_redirect_is_rejected(self):
        for status, location, code in ((403, None, 502), (429, None, 502), (503, None, 502),
                                       (302, "https://localhost/", 403)):
            with self.subTest(status=status):
                direct = Mock()
                direct.getresponse.return_value = response(status, location)
                self.resolve.side_effect = [self.records, [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
                ]]
                with patch.object(fetch, "_connection", return_value=direct) as connection:
                    with self.assertRaises(fetch.WebFetchError) as error:
                        fetch.fetch_page("https://example.com/")
                self.assertEqual(error.exception.status, code)
                connection.assert_called_once()
                self.assertIsNone(connection.call_args.args[-1])

    def test_render_fallback_for_blocked_upstream_is_opt_in(self):
        # 上游 401/403/429：默认直接 502（不起浏览器）；只有 render=True 才走整页渲染。
        def blocked(status):
            # 每次调用都要新的响应对象：BytesIO 在 with 退出后即关闭，不能复用。
            direct = Mock()
            direct.getresponse.return_value = response(status)
            self.resolve.side_effect = [self.records, [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
            ]]
            return direct

        for status in (401, 403, 429):
            with self.subTest(status=status):
                with patch.object(fetch, "_connection", return_value=blocked(status)):
                    with patch.object(fetch, "_render_fetch") as render_fetch:
                        with self.assertRaisesRegex(
                                fetch.WebFetchError, "page returned HTTP %d" % status) as error:
                            fetch.fetch_page("https://example.com/", timeout=7)
                self.assertEqual(error.exception.status, 502)
                render_fetch.assert_not_called()

                rendered = {"url": "https://example.com/", "title": "Rendered",
                            "content": "text", "format": "markdown"}
                with patch.object(fetch, "_connection", return_value=blocked(status)):
                    with patch.object(fetch, "_render_fetch", return_value=rendered) as render_fetch:
                        result = fetch.fetch_page("https://example.com/", timeout=7,
                                                  return_format="markdown", render=True)
                self.assertIs(result, rendered)
                render_fetch.assert_called_once_with("https://example.com/", 7, "markdown")

        # 渲染不可用时把渲染层的错误原样抛出，不吞成成功
        with patch.object(fetch, "_connection", return_value=blocked(403)):
            with patch.object(fetch, "_render_fetch",
                              side_effect=fetch.WebFetchError(502, "playwright not installed")):
                with self.assertRaisesRegex(fetch.WebFetchError, "playwright not installed"):
                    fetch.fetch_page("https://example.com/", render=True)

    def test_unicode_url_and_redirect_preserve_existing_percent_escapes(self):
        first = Mock()
        first.getresponse.return_value = response(302, "/目标?key=%2f&词=中文")
        final = Mock()
        final.getresponse.return_value = response()
        with patch.object(fetch, "_connection", side_effect=[first, final]) as connection:
            result = fetch.fetch_page("https://例子.com/北京/%2F?q=春分#section")
        self.assertEqual(connection.call_args_list[0].args[1], "xn--fsqu00a.com")
        self.assertEqual(first.request.call_args.args[:2], ("GET", "/%E5%8C%97%E4%BA%AC/%2F?q=%E6%98%A5%E5%88%86"))
        target = "/%E7%9B%AE%E6%A0%87?key=%2f&%E8%AF%8D=%E4%B8%AD%E6%96%87"
        self.assertEqual(final.request.call_args.args[:2], ("GET", target))
        self.assertEqual(result["url"], "https://xn--fsqu00a.com" + target)

    def test_feishu_guest_redirect_keeps_cookies_within_one_fetch(self):
        doc = "https://tenant.feishu.cn/wiki/public"
        auth = "https://accounts.feishu.cn/accounts/page/login?with_guest=1"
        login = "https://login.feishu.cn/accounts/page/login?with_guest=1"
        upstream = Mock()
        upstream.getresponse.side_effect = [
            response(302, auth),
            response(302, login, cookies=("host_only=1; Path=/; Secure",)),
            response(302, auth + "&no_trap=1", cookies=(
                "guest_context=1; Domain=.feishu.cn; Path=/; Secure",
                "login_only=1; Domain=.feishu.cn; Path=/accounts/; Secure",
            )),
            response(302, doc + "?login_redirect_times=1", cookies=(
                "guest_session=1; Domain=.feishu.cn; Path=/; Secure",
            )),
            response(302, doc, cookies=("doc_session=1; Path=/wiki/; Secure",)),
            response(),
            response(),
        ]
        with patch.object(fetch, "_connection", return_value=upstream):
            self.assertEqual(fetch.fetch_page(doc)["content"], "Readable content")
            fetch.fetch_page(doc)
        cookies = [call.kwargs["headers"].get("Cookie", "") for call in upstream.request.call_args_list]
        self.assertEqual(cookies[:3], ["", "", ""])
        self.assertEqual(set(cookies[3].split("; ")), {"host_only=1", "guest_context=1", "login_only=1"})
        self.assertEqual(set(cookies[4].split("; ")), {"guest_context=1", "guest_session=1"})
        self.assertEqual(set(cookies[5].split("; ")), {"guest_context=1", "guest_session=1", "doc_session=1"})
        self.assertEqual(cookies[6], "")

    def test_feishu_guest_redirect_does_not_send_cookies_outside_allowed_https_hosts(self):
        for target in ("https://other.feishu.cn/wiki/other", "https://example.com/",
                       "http://tenant.feishu.cn/wiki/public"):
            with self.subTest(target=target):
                upstream = Mock()
                upstream.getresponse.side_effect = [
                    response(302, "https://accounts.feishu.cn/accounts/page/login?with_guest=1"),
                    response(302, target, cookies=("guest=1; Domain=.feishu.cn; Path=/",)),
                    response(),
                ]
                with patch.object(fetch, "_connection", return_value=upstream):
                    fetch.fetch_page("https://tenant.feishu.cn/wiki/public")
                self.assertNotIn("Cookie", upstream.request.call_args.kwargs["headers"])

    def fetch_response(self, upstream, path="/article", return_format="text"):
        direct = Mock()
        direct.getresponse.return_value = upstream
        with patch.object(fetch, "_connection", return_value=direct):
            return fetch.fetch_page("https://example.com" + path, return_format=return_format)

    def test_feishu_uses_embedded_blocks_in_document_order(self):
        def field(value):
            return {"initialAttributedTexts": {"text": {"0": value}}}

        blocks = {
            "later": {"type": "code", "language": "SQL", "text": field("select *\n  from shots;")},
            "picture": {"type": "image", "image": {"token": "fixtureImage", "caption": {"text": field("Shot")}}},
            "grid": {"type": "grid", "children": ["column"]},
            "column": {"type": "grid_column", "children": ["picture"]},
            "section": {"type": "heading2", "text": field("Prompts")},
            "first": {"type": "text", "text": field("Shown in the initial HTML")},
            "unreachable": {"type": "text", "text": field("Do not emit detached blocks")},
            "root": {"type": "page", "text": field("Image comparison"),
                     "children": ["first", "section", "grid", "later"]},
        }
        state = {"data": {"id": "root", "block_map": {key: {"data": value} for key, value in blocks.items()}}}
        html = ('<title>Docs</title><p>Shown in the initial HTML</p><script>'
                'window.DATA = Object.assign({}, window.DATA, {clientVars: Object('
                + json.dumps(state) + ')});</script>')
        wiki = "https://tenant.feishu.cn/wiki/doc"
        img = "https://internal-api-drive-stream.feishu.cn/space/api/box/stream/download/preview/fixtureImage/?preview_type=16"
        title, markdown = fetch._extract_html(html, wiki, "markdown")
        self.assertEqual(title, "Image comparison")
        self.assertEqual(markdown, "# Image comparison\n\nShown in the initial HTML\n\n## Prompts\n\n"
                         f"![Shot](<{img}>)\n\n\x60\x60\x60sql\nselect *\n  from shots;\n\x60\x60\x60")
        _, plain = fetch._extract_html(html, wiki, "text")
        self.assertIn("select *\n  from shots;", plain)
        self.assertIn(img, plain)
        self.assertNotIn("\x60\x60\x60", plain)
        self.assertEqual(fetch._extract_html(html, "https://example.com/wiki/doc", "text"),
                         ("Docs", "Shown in the initial HTML"))

    def test_feishu_invalid_embedded_state_uses_regular_html(self):
        html = ('<title>Example</title><p>Visible visitor content</p>'
                '<script>window.DATA = Object.assign({}, window.DATA, {clientVars: Object({oops})});</script>')
        self.assertEqual(fetch._extract_html(html, "https://tenant.feishu.cn/docx/doc", "text"),
                         ("Example", "Visible visitor content"))

    def test_feishu_fetches_continuation_with_the_same_guest_session(self):
        doc = "https://tenant.feishu.cn/wiki/doc"
        auth = "https://accounts.feishu.cn/accounts/page/login?with_guest=1"

        def block(kind, value="", children=()):
            return {"data": {"type": kind, "children": list(children),
                             "text": {"initialAttributedTexts": {"text": {"0": value}}}}}

        state = {"mode": 7, "data": {
            "id": "root", "has_more": True, "cursor": "next + cursor",
            "block_map": {"root": block("page", "Document", ("first", "last")),
                          "first": block("text", "First page")},
        }}
        html = ('<p>First page</p><script>window.DATA = Object.assign({}, window.DATA, {clientVars: Object('
                + json.dumps(state) + ')});</script>')
        continuation = {"code": 0, "data": {"has_more": False, "block_map": {"last": block("text", "Last page")}}}
        for upstream_response, expected in (
            (response(body=json.dumps(continuation).encode(), content_type="application/json"),
             "Document\nFirst page\nLast page"),
            (response(403), "Document\nFirst page\n[飞书后续文档块未读取]"),
        ):
            with self.subTest(response=upstream_response.status):
                upstream = Mock()
                upstream.getresponse.side_effect = [
                    response(302, auth),
                    response(302, doc, cookies=("guest=1; Domain=.feishu.cn; Path=/; Secure",)),
                    response(body=html.encode()),
                    upstream_response,
                ]
                with patch.object(fetch, "_connection", return_value=upstream) as connection:
                    page = fetch.fetch_page(doc)
                self.assertEqual(page["content"], expected)
                self.assertEqual(connection.call_args.args[1], "tenant.feishu.cn")
                self.assertEqual(upstream.request.call_args.kwargs["headers"]["Cookie"], "guest=1")
                self.assertEqual(upstream.request.call_args.args, (
                    "GET", "/space/api/docx/pages/client_vars?id=root&mode=7&limit=200&cursor=next+%2B+cursor",
                ))

    def test_markdown_preserves_structure_and_text_keeps_plain_extraction(self):
        body = b"""<title>Guide</title><h1>Guide</h1><p><a href="./spec">Spec</a>
            <a href="javascript:alert(1)">Unsafe</a> with <code>x</code>.</p>
            <ul><li>First<ul><li>Nested</li></ul></li><li>Second</li></ul>
            <pre><code class="language-python">if ready:
    run()`

    done()</code></pre>
            <table><thead><tr><th>Option</th><th>Value</th></tr></thead>
            <tbody><tr><td>size</td><td>A|B</td></tr></tbody></table>
            <script>hidden()</script>"""
        markdown = self.fetch_response(response(body=body), return_format="markdown")
        self.assertEqual(markdown["format"], "markdown")
        self.assertIn("# Guide", markdown["content"])
        self.assertIn("[Spec](<https://example.com/spec>) Unsafe with `x`.", markdown["content"])
        self.assertIn("- First\n\n  - Nested\n- Second", markdown["content"])
        self.assertIn("```python\nif ready:\n    run()`\n\n    done()\n```", markdown["content"])
        self.assertIn("| Option | Value |\n| --- | --- |\n| size | A\\|B |", markdown["content"])
        self.assertNotIn("hidden()", markdown["content"])
        plain = self.fetch_response(response(body=body))
        self.assertEqual(plain["format"], "text")
        self.assertTrue(plain["content"].startswith("Guide\nSpec Unsafe with x."))

    def test_markdown_respects_native_content_types_and_rejects_unknown_format(self):
        native = b"## Native Markdown\n\n- Preserve syntax\n"
        result = self.fetch_response(response(body=native, content_type="text/markdown"),
                                     return_format="markdown")
        self.assertEqual(result["content"], native.decode())
        result = self.fetch_response(response(body=b'{"value": 1}', content_type="application/json"),
                                     return_format="markdown")
        self.assertEqual(result["content"], '```json\n{"value": 1}\n```')
        self.resolve.reset_mock()
        with self.assertRaises(fetch.WebFetchError) as error:
            fetch.fetch_page("https://example.com", return_format="html")
        self.assertEqual(error.exception.status, 400)
        self.resolve.assert_not_called()

    def test_layout_tables_preserve_block_content(self):
        body = b"""<table><tr><td><h2>OPTIONS</h2>
            <pre>curl --verbose
    https://example.com</pre></td></tr></table>"""
        result = self.fetch_response(response(body=body), return_format="markdown")
        self.assertIn("## OPTIONS\n\n", result["content"])
        self.assertIn("curl --verbose\n    https://example.com", result["content"])
        self.assertNotIn("| --- |", result["content"])

    def test_wikipedia_uses_article_body_and_preserves_reference_material(self):
        body = b"""<title>Example - Wikipedia</title><body class="ns-0"><main id="content">
            <p>Outside the article</p><div class="mw-parser-output"></div>
            <div class="mw-content-ltr mw-parser-output">
              <table class="infobox"><tr><th>Fact</th></tr><tr><td>Example datum</td></tr></table>
              <table class="plainlinks ambox"><tr><td>Maintenance widget</td></tr></table>
              <div id="toc"><div>Contents widget</div></div>
              <h2>History <span class="mw-editsection"><span>Edit widget</span></span></h2>
              <p>Article paragraph with a <a href="#reference">citation</a>.</p>
              <div class="navbox"><table><tr><td>Navigation widget</td></tr></table></div>
              <ol class="references"><li id="reference">Source publication</li></ol>
            </div><p>Outside again</p></main></body>"""
        url = "https://en.wikipedia.org/wiki/Example"
        for mode in ("text", "markdown"):
            with self.subTest(mode=mode):
                direct = Mock()
                direct.getresponse.return_value = response(body=body)
                with patch.object(fetch, "_connection", return_value=direct):
                    result = fetch.fetch_page(url, return_format=mode)["content"]
                self.assertIn("Article paragraph", result)
                self.assertIn("Example datum", result)
                self.assertIn("Source publication", result)
                self.assertNotRegex(result, r"widget|Outside")

    def test_wikipedia_uses_generic_content_without_a_matching_article(self):
        url = "https://en.wikipedia.org/wiki/Category:Example"
        for body in (
            b"<main><p>Generic content</p></main>",
            b'<body class="ns-14"><main><div class="mw-parser-output"><p>Category summary</p></div>'
            b"<p>Generic content</p></main></body>",
        ):
            direct = Mock()
            direct.getresponse.return_value = response(body=body)
            with patch.object(fetch, "_connection", return_value=direct):
                self.assertIn("Generic content", fetch.fetch_page(url)["content"])

    def test_simpread_rule_selects_article_and_excludes_only_inside_it(self):
        from trae_web_article import _selector, _url_pattern
        from importlib.util import find_spec

        if not find_spec("bs4"):
            self.skipTest("Beautiful Soup is unavailable")
        rule = (_url_pattern("http://example.com/post/"),
                (_selector("<div class='story content'>"),), (_selector("<p class='advert'>"),))
        body = """<title>Story</title><p>Outside</p>
            <div class="story content"><p>Actual prose</p><p class="advert">Advertisement</p></div>"""
        with patch.object(fetch, "load_rules", return_value=(rule,)):
            _, content = fetch._extract_html(body, "https://example.com/post/17", "markdown")
        self.assertEqual(content, "Actual prose")

    def test_readability_extracts_prose_when_no_site_or_main_matches(self):
        from importlib.util import find_spec

        prose = "Useful documentation explains the operation in an independent paragraph. " * 4
        body = f'<title>Guide</title><div class="sidebar">Site menu</div><div><p>{prose}</p><p>{prose}</p></div>'
        if not find_spec("readability"):
            self.skipTest("Readability is unavailable")
        _, content = fetch._extract_html(body, "https://example.com/post", "text")
        self.assertIn("Useful documentation", content)
        self.assertNotIn("Site menu", content)

    def test_dynamic_snapshot_passes_through_the_normal_extractor(self):
        body = '<title>App</title><script src="app.js"></script><div id="root"></div>'
        snapshot = "<title>App</title><main><h1>Report</h1><p>The app produced this report after its data became available.</p></main>"
        render = Mock(return_value=snapshot)
        title, content = fetch._extract_html(body, "https://example.com/post", "markdown", render)
        self.assertEqual(title, "App")
        self.assertIn("# Report", content)
        self.assertIn("after its data became available", content)
        render.assert_called_once_with(body, 0)

    def test_unrendered_navigation_is_reported_as_missing_content(self):
        body = '<title>App</title><script src="app.js"></script><nav><a href="/">Home</a></nav>'
        with self.assertRaisesRegex(fetch.WebFetchError, "did not load after rendering"):
            fetch._extract_html(body, "https://example.com/post", "markdown", Mock(return_value=None))

    def test_baike_security_verification_is_reported_separately(self):
        challenge = "<title>百度安全验证</title><p>安全验证</p>".encode()
        for status, body, compression, message in (
            (403, gzip.compress(challenge), "gzip", fetch.BAIKE_VERIFICATION),
            (200, challenge, None, fetch.BAIKE_VERIFICATION),
            (403, b"<title>Forbidden</title>", None, "page returned HTTP 403"),
        ):
            with self.subTest(status=status, message=message):
                upstream = response(status=status, body=body, compression=compression)
                direct = Mock()
                direct.getresponse.return_value = upstream
                with patch.object(fetch, "_connection", return_value=direct):
                    with self.assertRaisesRegex(fetch.WebFetchError, message):
                        fetch.fetch_page("https://baike.baidu.com/item/HTML/97049")

    def test_plain_text_and_machine_readable_representations(self):
        cases = (
            ("application/problem+json", '{"title": "中文"}\n', "utf-8-sig"),
            ("application/atom+xml", '<?xml version="1.0" encoding="iso-8859-1"?><feed>café</feed>', "latin-1"),
            ("text/markdown", "## Heading\n\n    code\n", "utf-8"),
            ("text/plain", "plain text\n\n\n", "utf-16"),
        )
        for media, content, codec in cases:
            with self.subTest(media=media):
                result = self.fetch_response(response(body=content.encode(codec), content_type=media))
                self.assertEqual(result["content"], content)

    def test_compressed_json_is_supported_with_bounded_decompression(self):
        payload = b'{"item": 1}'
        def raw_deflate(data):
            compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
            return compressor.compress(data) + compressor.flush()

        for compression, compress in (("gzip", gzip.compress), ("deflate", zlib.compress),
                                      ("deflate", raw_deflate)):
            with self.subTest(compression=compression):
                result = self.fetch_response(response(body=compress(payload), content_type="application/json",
                                                      compression=compression))
                self.assertEqual(result["content"], payload.decode())
                with patch.object(fetch, "MAX_BYTES", 128), self.assertRaises(fetch.WebFetchError) as error:
                    self.fetch_response(response(body=compress(b"A" * 500), compression=compression))
                self.assertEqual(error.exception.status, 413)
                with self.assertRaises(fetch.WebFetchError) as error:
                    self.fetch_response(response(body=compress(payload)[:-3], compression=compression))
                self.assertEqual(error.exception.status, 502)

    def test_meta_charset_and_head_without_end_tag(self):
        body = '<head><meta http-equiv="Content-Type" content="text/html; charset=gb18030">' \
               '<title>标题</title><body><p>可阅读的中文正文</p>'
        result = self.fetch_response(response(body=body.encode("gb18030"), content_type="text/html"))
        self.assertEqual(result["title"], "标题")
        self.assertEqual(result["content"], "可阅读的中文正文")

    def test_legacy_chinese_encoding_overrides_broken_header(self):
        body = '<meta charset=gb2312><title>标题</title><p>扩展字符𠀀</p>'.encode("gb18030")
        for encoding in ("utf-8", "unknown-charset"):
            with self.subTest(encoding=encoding):
                result = self.fetch_response(response(body=body, content_type="text/html; charset=" + encoding))
                self.assertEqual(result["content"], "扩展字符𠀀")

    def test_semantic_body_preserves_code_and_homepage_navigation(self):
        lead = b"Documentation paragraph. " * 12
        body = (b"<nav>Site menu</nav><div role=main><div><p>" + lead
                + b"</p></div><pre>if True:\r\n    print(<span>1</span>)\n\n    print(2)</pre>"
                  b"<pre>  second snippet</pre><p>After code</p></div><footer>Site footer</footer>")
        result = self.fetch_response(response(body=body))
        self.assertEqual(result["content"], lead.decode().strip() +
                         "\nif True:\n    print(1)\n\n    print(2)\n  second snippet\nAfter code")
        home = self.fetch_response(response(body=body), path="/")
        self.assertTrue(home["content"].startswith("Site menu\n"))
        self.assertTrue(home["content"].endswith("\nSite footer"))

    def test_script_only_page_metadata_is_labeled(self):
        body = b'<meta name="description" content="App summary"><div id="root"></div><script>render()</script>'
        result = self.fetch_response(response(body=body))
        self.assertEqual(result["content"], "[页面描述，未获取到正文]\nApp summary")
        body = b"<title>Example App</title><header>Example</header>" + body
        result = self.fetch_response(response(body=body))
        self.assertEqual(result["content"], "Example\n\n[页面描述，未获取到正文]\nApp summary")
        with self.assertRaises(fetch.WebFetchError) as error:
            self.fetch_response(response(body=b"<script>render()</script>"))
        self.assertEqual(error.exception.status, 502)

    def test_script_shell_uses_public_static_body_when_present(self):
        shell = (b"<script type>render()</script><title>Example</title>"
                 b"<p>You need to enable JavaScript to run this app.</p>")
        fallback = b"<noscript><article><h2>Public article</h2><p>Some details.</p></article></noscript>"
        structured = (
            b'<script type="application/ld+json">{broken}</script>'
            b'<script type="application/ld+json">{"@graph":[{"mainEntity":'
            b'{"@type":"NewsArticle","articleBody":"Full article from structured data."}}]}</script>'
        )
        plain = self.fetch_response(response(body=shell + fallback))
        self.assertIn("Some details.", plain["content"])
        markdown = self.fetch_response(response(body=shell + fallback), return_format="markdown")
        self.assertIn("## Public article", markdown["content"])
        self.assertEqual(self.fetch_response(response(body=shell + structured))["content"],
                         "Full article from structured data.")
        self.assertEqual(self.fetch_response(response(body=b"<p>Visible text.</p>" + structured))["content"],
                         "Visible text.")
        with self.assertRaisesRegex(fetch.WebFetchError, "requires JavaScript"):
            self.fetch_response(response(body=shell))

    def test_inline_json_data_is_used_when_visible_html_is_only_a_shell(self):
        body = b"""<title>Quotes</title><div><a href='/login'>Login</a>
        <a href='/page/2'>Next</a></div>
        <script>
        var data = [{"text":"The world as we have created it is a process of our thinking. It cannot be changed without changing our thinking.",
                     "author":{"name":"Albert Einstein"},"tags":["thinking","world"]}];
        </script>"""
        result = self.fetch_response(response(body=body), return_format="markdown")
        self.assertIn("The world as we have created it", result["content"])
        self.assertIn("Albert Einstein", result["content"])
        self.assertNotIn("Next", result["content"])
        article = b"<p>This short article is already visible and should remain the selected content.</p>"
        self.assertIn("This short article is already visible",
                      self.fetch_response(response(body=article + body))["content"])

    def test_mime_handling_for_missing_type_and_unsupported_binaries(self):
        result = self.fetch_response(response(content_type=None))
        self.assertEqual(result["content"], "Readable content")
        for upstream in (response(content_type="application/pdf"), response(compression="br"),
                         response(body=b"%PDF-1.7", content_type="application/octet-stream"),
                         response(body=b"image\x00", content_type=None)):
            with self.assertRaises(fetch.WebFetchError) as error:
                self.fetch_response(upstream)
            self.assertEqual(error.exception.status, 415)

    def test_missing_or_generic_type_sniffs_html_and_xml(self):
        for content_type in (None, "text/plain", "application/octet-stream"):
            with self.subTest(content_type=content_type):
                html = "<!-- leading comment --> <article><h1>Article</h1><p>正文</p></article>"
                result = self.fetch_response(
                    response(body=html.encode("utf-16"), content_type=content_type), return_format="markdown")
                self.assertIn("# Article", result["content"])
                self.assertIn("正文", result["content"])
        xml = b'<?xml version="1.0"?><rss><channel><title>Feed</title></channel></rss>'
        result = self.fetch_response(response(body=xml, content_type=None), return_format="markdown")
        self.assertIn("\u0060\u0060\u0060xml", result["content"])


if __name__ == "__main__":
    unittest.main()
