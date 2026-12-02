import io
import unittest
from unittest.mock import Mock, patch

import trae_client
import trae_proxy


class WebSearchTests(unittest.TestCase):
    def setUp(self):
        self.gateway_key = {"id": "client", "realm": "cn", "account_groups": ["search"]}
        self.account = Mock(uid="allowed", group="search", realm="intl")
        other = Mock(uid="other", group="team", realm="intl")
        self.pool = Mock(accounts=[self.account, other])
        self.pool.pick.return_value = self.account
        pool_patch = patch.object(trae_proxy, "POOL", self.pool)
        self.addCleanup(pool_patch.stop)
        pool_patch.start()
        backend_patch = patch.object(trae_client, "request_json")
        self.addCleanup(backend_patch.stop)
        self.backend = backend_patch.start()

    def post(self, body, key="gateway-test-key", address="127.0.0.1", realm=None):
        handler = object.__new__(trae_proxy.Handler)
        handler.client_address = (address, 12345)
        handler.path = "/v1/web_search"
        handler.headers = {"Content-Length": str(len(body))}
        if key:
            handler.headers["Authorization"] = "Bearer " + key
        if realm:
            handler.headers["X-Realm"] = realm
        handler.rfile = io.BytesIO(body)

        def identify(value):
            return self.gateway_key if value == "gateway-test-key" else None

        with patch.object(trae_proxy, "identify_key", side_effect=identify):
            with patch.object(handler, "_json") as write:
                handler.do_POST()
        return write.call_args.args

    def test_route_access_and_validation(self):
        self.assertEqual(self.post(b"{}", address="192.0.2.10")[0], 403)
        self.assertEqual(self.post(b"{}", key=None)[0], 401)
        self.assertEqual(self.post(b"{}", key="wrong")[0], 401)
        self.assertEqual(self.post(b"{" + b" " * 8192)[0], 413)
        self.assertEqual(self.post(b"{")[0], 400)
        self.assertEqual(self.post(b'{"query":" ","count":3}')[0], 400)
        self.assertEqual(self.post(b'{"query":"docs","count":true}')[0], 400)
        self.assertEqual(self.post(b'{"query":"\\ud800"}')[0], 400)
        self.pool.pick.assert_not_called()
        self.backend.assert_not_called()

    def test_route_uses_intl_despite_cn_key_and_header(self):
        self.backend.return_value = {"references": [
            {"title": "Invalid", "uri": "file:///test", "snippets": ["test"]},
            {"title": "Docs", "uri": "https://example.com/docs", "snippets": ["Hello", "World"]},
            {"title": "Duplicate", "uri": "https://example.com/docs"},
            {"title": "FAQ", "uri": "https://example.com/faq"},
            {"title": "Overflow", "uri": "https://example.com/overflow"},
        ]}
        status, body = self.post(b'{"query":"  docs  ","count":2}', address="::1", realm="cn")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"query": "docs", "results": [
            {"title": "Docs", "url": "https://example.com/docs", "snippet": "Hello\nWorld"},
            {"title": "FAQ", "url": "https://example.com/faq", "snippet": ""},
        ]})
        self.pool.pick.assert_called_once_with(realm="intl", allowed_uids={"allowed"})
        self.backend.assert_called_once_with(
            self.account, realm="intl", path="/api/ide/v1/web_search",
            body={"user_input": "docs", "top_k": 2}, timeout=15,
        )
        self.account.add_inflight.assert_called_once_with()
        self.account.release_inflight.assert_called_once_with()

    def test_missing_account_does_not_call_upstream(self):
        self.gateway_key.pop("realm")
        self.pool.pick.return_value = None
        with patch.object(trae_proxy, "CURRENT_REALM", "cn"):
            status, body = self.post(b'{"query":"docs"}')
        self.assertEqual(status, 503)
        self.assertIn("no usable TRAE account for web search in intl", body["error"]["message"])
        self.pool.pick.assert_called_once_with(realm="intl", allowed_uids={"allowed"})
        self.backend.assert_not_called()

    def test_upstream_error_releases_account(self):
        self.backend.side_effect = trae_client.UpstreamError(429, "upstream internal detail", 429)
        status, body = self.post(b'{"query":"docs"}')
        self.assertEqual(status, 429)
        self.assertEqual(body["error"]["type"], "web_search_error")
        self.assertNotIn("internal detail", body["error"]["message"])
        self.backend.assert_called_once()
        self.account.release_inflight.assert_called_once_with()

    def test_connection_failure_uses_existing_trae_transport(self):
        self.backend.side_effect = trae_client.UpstreamError("network", "unreachable")
        status, body = self.post(b'{"query":"docs"}')
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["type"], "web_search_error")
        self.backend.assert_called_once_with(
            self.account, realm="intl", path="/api/ide/v1/web_search",
            body={"user_input": "docs", "top_k": 5}, timeout=15,
        )
        self.account.release_inflight.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
