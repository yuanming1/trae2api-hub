# -*- coding: utf-8 -*-
"""Offline SOLO routing fixtures; run with python -m unittest test_issue_solo_groups."""
import http.client
from http.server import ThreadingHTTPServer
import io
import json
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import trae_proxy as P


OPEN_UPSTREAM = P.open_upstream
AGENT = "solo_agent_remote"
WORK = "solo_work_lite"
ENDPOINT = "https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat"
SEED = "Doubao-Seed-Code"
QWEN = "qwen3.8-flash"
# Fixed expectations, not computed from the production resolver or alias table.
CASES = (
    (SEED, SEED), ("Seed-Code", SEED), ("seedcode", SEED),
    ("Seed-Code-solo", SEED), ("Doubao-Seed-Code-solo", SEED),
    (QWEN, QWEN), ("Qwen3.8-Flash", QWEN), ("qwen3-8-flash", QWEN),
    ("Qwen3.8-Flash-solo", QWEN), ("qwen3.8-flash-solo", QWEN),
)
MESSAGES = [{"role": "user", "content": "hi"}]
USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
ACCOUNT = SimpleNamespace(realm="cn", uid="fixture-uid", token="fixture-token",
                          extra={"device_id": "fixture-device", "machine_id": "fixture-machine"})


def wait_closed(response, timeout=2.0):
    """Wait for the handler thread to close an upstream fixture response.

    The handler closes the upstream right after the client body is written, so
    a client that already read the last byte can observe `.closed` first. The
    assertion stays strict (the upstream must always be closed); only the
    observation is bounded instead of racing the server thread.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if response.closed:
            return True
        time.sleep(0.005)
    return response.closed


SUCCESS = (
    b'event:progress_notice\n'
    b'data:{"response":"fixture "}\n'
    b'data:{"response":"reply","finish_reason":"stop","prompt_tokens":3,'
    b'"completion_tokens":2,"total_tokens":5}\n'
    b'data:[DONE]\n'
)


class _FixtureResponse(io.BytesIO):
    def __init__(self, frames):
        super().__init__(frames)
        self.closed_event = threading.Event()

    def close(self):
        super().close()
        self.closed_event.set()


class _TransportFixture:
    def setUp(self):
        self.requests = []
        self.responses = []
        self.frames = SUCCESS
        upstream = mock.patch.object(P.urllib.request, "urlopen", side_effect=self.fixture)
        self.addCleanup(upstream.stop)
        upstream.start()

    def fixture(self, request, timeout=None):
        self.requests.append(request)
        response = _FixtureResponse(self.frames)
        self.responses.append(response)
        return response

    def assert_request(self, key, function):
        req = self.requests[-1]
        self.assertEqual(req.full_url, ENDPOINT)
        self.assertEqual(req.get_method(), "POST")
        body = json.loads(req.data)
        self.assertEqual((body["function"], body["model"], body["config_name"]),
                         (function, key, key))
        self.assertTrue(body["stream"])
        self.assertTrue(wait_closed(self.responses[-1]))


class SoloTransport(_TransportFixture, unittest.TestCase):
    def test_international_seed_turbo_uses_agent_endpoint_with_chat_parts(self):
        client = P._trae_client
        model = P.trae_catalog.resolve_upstream_key("Seed-2.1-Turbo", "intl")
        payload = {"model": "Seed-2.1-Turbo", "messages": MESSAGES, "max_tokens": 96}
        body = P.build_trae_body(payload, model_key=model, realm="intl")
        account = {"uid": "fixture-intl", "token": "fixture-token"}
        with mock.patch.object(client, "_open", return_value=io.BytesIO()) as upstream:
            with client.open_chat(account, "intl", body):
                pass
            request = upstream.call_args.args[0]
            self.assertEqual(request.full_url, "https://core-normal.trae.ai/api/agent/v3/llm_utils_chat")
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
            sent = json.loads(request.data)
            self.assertEqual(sent["function"], AGENT)
            self.assertEqual(sent["config_name"], "Dola-Seed-2.0-Code")
            self.assertEqual(sent["model"], sent["config_name"])
            self.assertEqual(sent["messages"], body["messages"])
            self.assertEqual(sent["max_tokens"], 96)
            self.assertEqual(body["model_name"], "Dola-Seed-2.0-Code")
            self.assertNotIn("function", body)
        with mock.patch.object(client, "_open", return_value=io.BytesIO()) as upstream:
            with client.open_chat(account, "intl", {**body, "model_name": "gpt-5.5"}):
                pass
            request = upstream.call_args.args[0]
            self.assertTrue(request.full_url.endswith("/api/ide/v1/llm_raw_chat"))
            self.assertNotIn("function", json.loads(request.data))

    def test_catalog_groups_and_all_work_models(self):
        self.assertEqual(P.SOLO_AGENT_ONLY, {SEED, QWEN})
        canonical = set(P.SOLO_MODEL_ALIASES.values())
        cn_agent_keys = {m["key"] for m in P.trae_catalog.all_models("cn")
                         if "solo_agent" in m.get("groups", ())}
        self.assertEqual(len(canonical), 20)
        self.assertEqual(canonical, cn_agent_keys)
        for key in canonical:
            with self.subTest(key=key):
                self.assertIn(key, P.SOLO_AGENT_MODELS)
                self.assertEqual(P.solo_function_for(key), AGENT if key in {SEED, QWEN} else WORK)
        for alias, key in CASES:
            with self.subTest(alias=alias):
                self.assertEqual(P._solo_agent_only_key(alias), key)
        for alias in ("glm-5.3", "GLM-5.3-solo", "provider/Seed-Code", "qoder/Qwen3.8-Flash"):
            with self.subTest(alias=alias):
                self.assertIsNone(P._solo_agent_only_key(alias))

    def test_real_request_and_successful_sse_parse(self):
        for alias, key in (*CASES, ("GLM-5.3", "glm-5.3"), ("glm-5.3-solo", "glm-5.3")):
            with self.subTest(alias=alias):
                result = P.trae_solo_chat(ACCOUNT, {"model": alias, "messages": MESSAGES})
                self.assert_request(key, AGENT if key in {SEED, QWEN} else WORK)
                self.assertEqual(result["model"], key)
                self.assertEqual(result["content"], "fixture reply")
                self.assertEqual(result["finish_reason"], "stop")
                self.assertEqual(result["usage"], USAGE)
        self.assertEqual(len(self.requests), len(CASES) + 2)

    def test_business_error_closes_response_and_is_reported(self):
        self.frames = b'data:{"code":4001,"message":"fixture error"}\n'
        with self.assertRaisesRegex(RuntimeError, "solo error 4001: fixture error"):
            P.trae_solo_chat(ACCOUNT, {"model": "Seed-Code", "messages": MESSAGES})
        self.assert_request(SEED, AGENT)


class SoloHTTP(_TransportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Upstream's fixture wires `self.raw` as the raw IDE transport and lets it answer a
        # real 4008. The routing tests below only verify the routing decision, so they
        # stop at this open_upstream recorder instead of the transport.
        real_open = P.open_upstream
        self._real_open = real_open
        self.opener = mock.Mock(side_effect=lambda payload, **kw: real_open(payload, **kw))
        opener = mock.patch.object(P, "open_upstream", self.opener)
        self.addCleanup(opener.stop)
        opener.start()
        directory = tempfile.TemporaryDirectory(prefix="solo-routing-")
        self.addCleanup(directory.cleanup)
        self.pool = mock.Mock()
        self.pool.pick.return_value = ACCOUNT
        account = P.trae_accounts.Account(vars(ACCOUNT), directory=directory.name)
        self.pool.pick_for_session.side_effect = lambda **kw: None if kw["exclude"] else account
        self.pool.accounts = [account]
        self.pool.count_ready.return_value = 1
        self.pool.guard.return_value = (True, "", "")
        self.raw = mock.Mock(side_effect=P._trae_client.UpstreamError(4008, "raw fixture intentionally stopped"))
        self.qoder = mock.Mock(side_effect=AssertionError("unexpected Qoder route"))
        self.entry = {}
        config = mock.patch.multiple(P, POOL=self.pool, ACCOUNTS_DIR=directory.name,
                                     trae_open_chat=self.raw, record_usage=mock.Mock(),
                                     record_error=mock.Mock(), identify_key=lambda _: self.entry,
                                     auth_required=lambda: False)
        self.addCleanup(config.stop)
        config.start()
        qoder = mock.patch.object(P.Handler, "_handle_qoder_chat", self.qoder)
        self.addCleanup(qoder.stop)
        qoder.start()
        fallback = mock.patch.dict(os.environ, {"TRAE_AGENT_UI_FALLBACK": "0"})
        self.addCleanup(fallback.stop)
        fallback.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, model, stream=False, **fields):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            body = json.dumps({"model": model, "messages": MESSAGES, "stream": stream, **fields})
            conn.request("POST", path, body, {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                return response.status, response.read().decode("utf-8")
        finally:
            conn.close()

    def test_aliases_and_versioned_endpoints_reach_same_transport(self):
        for path in ("/v1/chat/completions", "/chat/completions", "/v1/agent/chat", "/agent/chat"):
            for alias, key in CASES:
                with self.subTest(path=path, alias=alias):
                    before = len(self.requests)
                    status, body = self.post(path, alias)
                    self.assertEqual(status, 200, body)
                    result = json.loads(body)
                    self.assertEqual(result["model"], alias)
                    self.assertEqual(result["choices"][0]["message"]["content"], "fixture reply")
                    self.assertEqual(result["usage"], USAGE)
                    self.assertEqual(len(self.requests), before + 1)
                    self.assert_request(key, AGENT)
        self.raw.assert_not_called()
        self.qoder.assert_not_called()

    def test_client_stream_finishes(self):
        status, body = self.post("/v1/chat/completions", "Qwen3.8-Flash-solo", stream=True)
        self.assertEqual(status, 200, body)
        chunks = [line.removeprefix("data: ") for line in body.splitlines() if line.startswith("data: ")]
        self.assertEqual(chunks[-1], "[DONE]")
        first, second, finish, usage = map(json.loads, chunks[:-1])
        finish = finish["choices"][0]
        self.assertEqual(usage["choices"], [])
        self.assertEqual(usage["usage"], USAGE)
        self.assertEqual(first["choices"][0]["delta"], {"role": "assistant", "content": "fixture "})
        self.assertEqual(second["choices"][0]["delta"], {"content": "reply"})
        self.assertEqual(finish["finish_reason"], "stop")
        self.assert_request(QWEN, AGENT)

    def test_agent_chat_skips_accounts_at_the_credit_floor(self):
        pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        at_floor, above_floor = [
            P.trae_accounts.Account({
                "uid": uid, "realm": "cn", "token": "fixture-token",
                "entitlement": {"ent_usage": {"total_balance": balance}},
            }, directory=P.ACCOUNTS_DIR)
            for uid, balance in (("at-floor", 100), ("above-floor", 100.01))
        ]
        pool.accounts.extend((at_floor, above_floor))
        pool.apply_settings({"reserve_credits": {"global": 100}})
        model = "Qwen3.8-Flash-solo"

        reply = {"content": "fixture reply", "reasoning": "", "finish_reason": "stop",
                 "usage": USAGE}
        with mock.patch.object(P, "POOL", pool), mock.patch.object(
                P, "trae_solo_chat", return_value=reply) as upstream:
            status, body = self.post("/v1/agent/chat", model)
            self.assertEqual(status, 200, body)
            self.assertIs(upstream.call_args.args[0], above_floor)

            upstream.reset_mock()
            above_floor.enabled = False
            status, body = self.post("/v1/agent/chat", model)
            self.assertEqual(status, 429, body)
            self.assertEqual(json.loads(body)["error"]["code"], "reserve_credits")
            upstream.assert_not_called()

    def test_other_raw_chat_aliases_are_unchanged(self):
        # glm-5.3 and each of its aliases are SOLO models on every entry point here (see
        # test_glm_53_models_use_solo_across_protocols); only the unresolved "-solo"
        # spelling of a model that is not agent-only stays on the raw transport.
        for model in ("glm-5.3-solo",):
            with self.subTest(model=model):
                self.raw.reset_mock()
                status, body = self.post("/v1/chat/completions", model)
                self.assertEqual(status, 429, body)
                self.raw.assert_called_once()
                self.assertEqual(self.raw.call_args.args[2]["model_name"],
                                 P.trae_catalog.resolve_upstream_key(model, realm="cn"))
        self.assertEqual(self.requests, [])

    def test_glm_53_models_use_solo_across_protocols(self):
        account = SimpleNamespace(**vars(ACCOUNT), note_success=mock.Mock(),
                                  add_inflight=mock.Mock(), release_inflight=mock.Mock())
        self.pool.pick_for_session.return_value = account
        self.pool.count_ready.return_value = 1
        self.pool.guard.return_value = (True, "", "")
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        with mock.patch.object(P, "open_upstream", OPEN_UPSTREAM), \
                mock.patch.object(P, "trae_open_chat") as raw:
            for canonical, compact, display in (
                    ("glm-5.3", "glm53", "GLM-5.3"),
                    ("glm-5.3-flash", "glm53flash", "GLM-5.3-Flash"),
                    ("DeepSeek-V4-Flash-Official", "DeepSeek-V4-Flash", "DeepSeek-V4-Flash-Official"),
                    ("deepseek-v4.1-flash", "deepseek-v4.1-flash", "DeepSeek-V4.1-Flash"),
                    ("kimi-k3", "kimi-k3", "Kimi-K3")):
                for path, model, fields, terminal in (
                        ("/v1/chat/completions", compact, {}, "[DONE]"),
                        ("/v1/responses", canonical, {"input": "hi", "tools": [tool]}, "response.completed"),
                        ("/v1/messages", display, {"max_tokens": 32}, "message_stop")):
                    for stream in (False, True):
                        with self.subTest(path=path, model=model, stream=stream):
                            status, body = self.post(path, model, stream=stream, **fields)
                            self.assertEqual(status, 200, body)
                            if stream:
                                self.assertIn(terminal, body)
                                self.assertIn("reply", body)
                            else:
                                self.assertIn("fixture reply", body)
                            self.assert_request(canonical, WORK)
                            if path == "/v1/responses":
                                sent_tool, = json.loads(self.requests[-1].data)["tools"]
                                self.assertEqual(sent_tool["type"], "function")
                                self.assertEqual(sent_tool["function"]["name"], tool["name"])
                                self.assertEqual(json.loads(sent_tool["function"]["parameters"]),
                                                 tool["parameters"])
            raw.assert_not_called()
        self.assertEqual(len(self.requests), 30)

    def test_responses_route_solo_models_and_return_provider_usage(self):
        for path, alias, key, group in (("/v1/responses", "GLM-5.3", "glm-5.3", WORK),
                                        ("/responses", "DeepSeek-V4.1-Flash", "deepseek-v4.1-flash", WORK),
                                        ("/v1/responses", "Seed-Code-solo", SEED, AGENT)):
            with self.subTest(model=alias):
                status, body = self.post(path, alias, input="hi", instructions="Be concise.", max_output_tokens=16)
                self.assertEqual(status, 200, body)
                result = json.loads(body)
                self.assertEqual((result["object"], result["model"], result["status"]), ("response", alias, "completed"))
                self.assertEqual(result["output"][0]["content"][0]["text"], "fixture reply")
                self.assertEqual(result["usage"]["total_tokens"], 5)
                self.assert_request(key, group)
                sent = json.loads(self.requests[-1].data)
                self.assertEqual([m["role"] for m in sent["messages"]], ["system", "user"])
                self.assertEqual(sent["max_tokens"], 16)

    def test_responses_and_anthropic_keep_raw_transport(self):
        # Models that are not SOLO models keep the raw transport on both entry points;
        # SOLO models use the SOLO transport here as well (see the test above).
        for path, model, payload in (("/v1/responses", "auto", {"input": "hi"}),
                                     ("/v1/messages", "kimi-k2.6", {"max_tokens": 32})):
            with self.subTest(path=path):
                self.raw.reset_mock()
                status, body = self.post(path, model, **payload)
                self.assertEqual(status, 429, body)
                self.raw.assert_called_once()
                self.assertEqual(self.raw.call_args.args[2]["model_name"], P.trae_catalog.resolve_upstream_key(model, realm="cn"))
        self.assertEqual(self.requests, [])

    def test_seed_turbo_model_rule_locks_normal_apis_to_international_accounts(self):
        model = "Seed-2.1-Turbo"
        P.trae_routing.save_rules(P.ACCOUNTS_DIR, [{"model": model, "realm": "intl"}])
        self.opener.side_effect = RuntimeError("opener fixture intentionally stopped")
        with mock.patch.multiple(P, CURRENT_REALM="cn", AUTO_REALM_ENABLED=False):
            for path, name, extra in (("/v1/chat/completions", model, {}),
                                      ("/v1/responses", "seed-2-1-turbo", {"input": "hi"}),
                                      ("/v1/messages", "Dola-Seed-2.0-Code", {"max_tokens": 32})):
                with self.subTest(path=path):
                    self.opener.reset_mock()
                    status, body = self.post(path, name, **extra)
                    self.assertEqual(status, 502, body)  # opener fixture stops before account lookup
                    self.assertEqual(self.opener.call_args.kwargs["target_realm"], "intl")
            self.raw.reset_mock()
            self.entry = {"id": "cn-key", "realm": "cn"}
            status, body = self.post("/v1/chat/completions", model)
            self.assertEqual(status, 400, body)
            self.assertIn("国际版", json.loads(body)["error"]["message"])
            self.assertEqual(self.post("/v1/agent/chat", model)[0], 400)
            self.raw.assert_not_called()
        self.assertEqual(self.requests, [])
        self.pool.pick.assert_not_called()

    def test_advanced_auto_rule_randomizes_only_eligible_regions(self):
        model = "Seed-2.1-Turbo"
        pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        cn, intl = [
            P.trae_accounts.Account({"uid": realm, "realm": realm, "token": "fixture-token"})
            for realm in ("cn", "intl")
        ]
        pool.accounts.extend((cn, intl))
        P.trae_routing.save_rules(P.ACCOUNTS_DIR, [{"model": model}])
        choose = mock.Mock(side_effect=lambda realms: realms[-1])
        # routing only: a real account lookup would note the failed transport on the
        # intl account and remove it from the eligible realms of the next request
        self.opener.side_effect = RuntimeError("opener fixture intentionally stopped")
        paths = (("/v1/chat/completions", {}), ("/v1/responses", {"input": "hi"}),
                 ("/v1/messages", {"max_tokens": 32}))
        with mock.patch.multiple(P, POOL=pool, CURRENT_REALM="cn"), \
                mock.patch.object(P.random, "choice", choose):
            for path, fields in paths:
                choose.reset_mock()
                self.raw.reset_mock()
                status, body = self.post(path, model, **fields)
                self.assertEqual(status, 502, body)  # opener fixture stops before account lookup
                choose.assert_called_once_with(["cn", "intl"])
                self.assertEqual(self.opener.call_args.kwargs["target_realm"], "intl")

            # back to the real opener: the requests from here on must reach the SOLO fixture
            self.opener.side_effect = lambda payload, **kw: self._real_open(payload, **kw)
            preview = P.trae_routing.preview(P.ACCOUNTS_DIR, pool.accounts, model, fallback_realm="cn")
            self.assertEqual({a["realm"] for a in preview["eligible_accounts"]}, {"cn", "intl"})
            self.assertTrue(all("share" not in a for a in preview["eligible_accounts"]))

            intl.cool_quota("Dola-Seed-2.0-Code", 60)
            choose.reset_mock()
            self.raw.reset_mock()
            status, body = self.post("/v1/chat/completions", model)
            self.assertEqual(status, 200, body)
            choose.assert_called_once_with(["cn"])
            self.raw.assert_not_called()
            self.assert_request("Doubao-Seed-2.1-Turbo", P.solo_function_for("Doubao-Seed-2.1-Turbo"))
            self.assertTrue(intl.quota_cooling(model))

            handler = object.__new__(P.Handler)
            handler.path = "/v1/chat/completions"
            handler.headers = {}
            handler.key_entry = {"account_ids": ["cn"]}
            self.assertEqual(handler._effective_realm(model), "cn")
            choose.assert_called_with(["cn"])

            choose.reset_mock()
            handler.key_entry = {"realm": "cn"}
            self.assertEqual(handler._effective_realm(model), "cn")
            handler.key_entry = {}
            handler.headers = {"X-Realm": "intl"}
            self.assertEqual(handler._effective_realm(model), "intl")
            handler.headers = {}
            self.assertEqual(handler._effective_realm("unmatched-model"), "cn")
            P.trae_routing.save_rules(P.ACCOUNTS_DIR, [{"model": model, "realm": "cn"}])
            self.assertEqual(handler._effective_realm(model), "cn")
            choose.assert_not_called()

    def test_auto_rule_model_limit_falls_back_to_the_other_realm(self):
        model = "Seed-2.1-Turbo"
        pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        cn, intl = [
            P.trae_accounts.Account({"uid": realm, "realm": realm, "token": "fixture-token"},
                                    directory=P.ACCOUNTS_DIR)
            for realm in ("cn", "intl")
        ]
        pool.accounts.extend((cn, intl))
        P.trae_routing.save_rules(P.ACCOUNTS_DIR, [{"model": model}])
        realms = []

        def opener(payload, target_realm=None, **kwargs):
            realms.append(target_realm)
            if target_realm == "intl":
                limit = P.ProviderRateLimit(3004, "fixture rate limit")
                P._note_provider_quota(intl, limit, model)
                raise limit
            raise RuntimeError("opener fixture intentionally stopped")

        self.opener.side_effect = opener
        choose = mock.Mock(side_effect=lambda options: options[-1])
        with mock.patch.multiple(P, POOL=pool, CURRENT_REALM="cn"), \
                mock.patch.object(P.random, "choice", choose):
            status, body = self.post("/v1/chat/completions", model)
            self.assertEqual(status, 502, body)  # opener fixture stops before upstream I/O
            self.assertEqual(realms, ["intl", "cn"])
            self.assertTrue(intl.quota_cooling(model))
            self.assertTrue(intl.ready("other-model"))

            # intl 的该模型已冷却：后续请求只剩 cn 可选，也就没有兜底区域
            handler = object.__new__(P.Handler)
            handler.path = "/v1/chat/completions"
            handler.headers = {}
            handler.key_entry = {}
            self.assertEqual(handler._effective_realm(model), "cn")
            self.assertEqual(handler._routing_fallbacks, ())
            self.assertEqual(choose.call_args_list, [mock.call(["cn", "intl"]), mock.call(["cn"])])

            # 显式限区的规则没有兜底区域：直接 429，带命中的限额码
            P.trae_routing.save_rules(P.ACCOUNTS_DIR, [{"model": model, "realm": "intl"}])
            handler._effective_realm(model)
            self.assertEqual(handler._routing_fallbacks, ())
            realms.clear()
            self.opener.reset_mock()
            status, body = self.post("/v1/chat/completions", model)
            self.assertEqual(status, 429, body)
            error = json.loads(body)["error"]
            self.assertEqual((error["code"], error["type"]), (3004, "rate_limit_error"))
            self.assertEqual(realms, ["intl"])
        self.assertEqual(choose.call_count, 2)

    def test_solo_4008_cools_the_model_without_an_advanced_rule(self):
        model = "Seed-2.1-Turbo"
        pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        account = P.trae_accounts.Account({
            "uid": "only-cn", "realm": "cn", "token": "fixture-token",
        })
        pool.accounts.append(account)
        self.frames = b'data:{"code":4008,"message":"exceeded the quota"}\n'
        with mock.patch.multiple(P, POOL=pool, CURRENT_REALM="cn"):
            for _ in range(2):
                status, body = self.post("/v1/chat/completions", model)
                self.assertEqual(status, 429, body)
                self.assertEqual(json.loads(body)["error"]["code"], 4008)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(account.quota_cooling("Doubao-Seed-2.1-Turbo"))
        self.assertTrue(account.ready("other-model"))

    def test_model_rule_account_and_group_scope_applies_to_routing_and_affinity(self):
        pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        for uid, realm, group in (("outside", "intl", ""), ("picked", "intl", ""),
                                  ("grouped", "intl", "team"), ("domestic", "cn", "team")):
            pool.accounts.append(P.trae_accounts.Account({
                "uid": uid, "realm": realm, "group": group, "token": "fixture-token",
            }, directory=P.ACCOUNTS_DIR))
        rule = {"model": "Seed-2.1-Turbo", "realm": "intl", "accounts": ["picked"],
                "groups": ["team"], "key_ids": ["test-key"]}
        P.trae_routing.save_rules(P.ACCOUNTS_DIR, [rule])
        self.entry = {"id": "test-key"}
        self.opener.side_effect = RuntimeError("opener fixture intentionally stopped")
        expected = {"picked", "grouped"}
        preview = P.trae_routing.preview(P.ACCOUNTS_DIR, pool.accounts, rule["model"], key=self.entry)
        self.assertEqual({a["uid"] for a in preview["eligible_accounts"]}, expected)
        with mock.patch.object(P, "POOL", pool):
            for path, extra in (("/v1/chat/completions", {}),
                                ("/v1/responses", {"input": "hi"}),
                                ("/v1/messages", {"max_tokens": 32})):
                with self.subTest(path=path):
                    status, body = self.post(path, rule["model"], **extra)
                    self.assertEqual(status, 502, body)  # opener fixture stops before account lookup
                    self.assertEqual(self.opener.call_args.kwargs["target_realm"], "intl")
                    self.assertEqual(self.opener.call_args.kwargs["allowed_uids"], expected)
            self.entry = {"id": "different-key"}
            self.opener.reset_mock()
            self.post("/v1/responses", rule["model"], input="hi")
            self.assertIsNone(self.opener.call_args.kwargs["allowed_uids"])
        pool.affinity.bind("pinned", "outside")
        picked = pool.pick_for_session(realm="intl", session_key="pinned", allowed_uids=expected)
        self.assertIn(picked.uid, expected)
        self.assertIsNone(pool.pick_for_session(realm="intl", session_key="pinned",
                                               allowed_uids=expected, exclude=expected))

    def test_intl_rule_accepts_legacy_tier_ids_and_stable_panel_refs(self):
        pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        domestic, intl = [P.trae_accounts.Account({"uid": uid, "realm": realm,
            "token": "fixture-token"}) for uid, realm in (("account-8560", "cn"),
                                                           ("account-4117", "intl"))]
        pool.accounts.extend((domestic, intl))
        model = "Seed-2.1-Turbo"
        intl_panel = intl.public()
        config = P.trae_routing.save_config(P.ACCOUNTS_DIR,
            rules=[{"model": model, "realm": "intl"}],
            tiers=[{"id": "first", "accounts": [domestic.public()["uid"], intl_panel["uid"]],
                    "weights": {intl_panel["uid"]: 3}}])
        panel = P.trae_routing.panel_config(config, pool.accounts)
        self.assertEqual(panel["tiers"][0]["weights"][intl_panel["uidHash"]], 3)
        preview = P.trae_routing.preview(P.ACCOUNTS_DIR, pool.accounts, model, panel_refs=True)
        self.assertEqual([a["uid"] for a in preview["eligible_accounts"]], [intl_panel["uidHash"]])
        with mock.patch.object(P, "POOL", pool):
            self.opener.side_effect = RuntimeError("opener fixture intentionally stopped")
            self.post("/v1/chat/completions", model)
            self.assertEqual(self.opener.call_args.kwargs["allowed_uids"], {intl.uid})
            self.assertEqual(self.opener.call_args.kwargs["target_realm"], "intl")
        pool.accounts.append(P.trae_accounts.Account(
            {"uid": "other-4117", "realm": "intl", "token": "fixture-token"}))
        ambiguous = P.trae_routing.resolve(P.ACCOUNTS_DIR, pool.accounts, model)
        self.assertTrue({intl.uid, "other-4117"}.isdisjoint(ambiguous["allowed_uids"]))
        stable = P.trae_routing.resolve(P.ACCOUNTS_DIR, pool.accounts, model, config=panel)
        self.assertIn(intl.uid, stable["allowed_uids"])
        self.assertNotIn("other-4117", stable["allowed_uids"])

    def test_banned_alias_and_canonical_model_block_all_spellings(self):
        for banned in ("Doubao-Seed-Code", "Seed-Code"):
            with mock.patch.object(P.trae_settings, "banned_models", return_value=[banned.lower()]):
                for path in ("/v1/chat/completions", "/v1/agent/chat", "/v1/responses"):
                    for model in ("Seed-Code-solo", "Doubao-Seed-Code"):
                        with self.subTest(path=path, banned=banned, model=model):
                            status, body = self.post(path, model)
                            self.assertEqual(status, 400, body)
                            self.assertIn("封禁", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_allowlist_only_matches_client_supplied_model(self):
        for permitted in ("Seed-Code", "Doubao-Seed-Code", "Seed-Code-solo"):
            self.entry["models"] = [permitted]
            status, body = self.post("/v1/chat/completions", permitted)
            self.assertEqual(status, 200, body)
            self.assert_request(SEED, AGENT)
            for model in ({"Seed-Code", "Doubao-Seed-Code", "Seed-Code-solo", QWEN} - {permitted}):
                with self.subTest(model=model, permitted=permitted):
                    status, body = self.post("/v1/agent/chat", model)
                    self.assertEqual(status, 400, body)
                    self.assertIn("模型限制不允许", body)
        self.assertEqual(len(self.requests), 3)

    def test_context_budget_keeps_requested_and_canonical_overrides(self):
        alias = "Seed-Code-solo"
        for configured in (alias, SEED):
            with self.subTest(configured=configured), mock.patch.object(
                    P.trae_settings, "model_context", return_value={configured: "1"}):
                status, body = self.post("/v1/chat/completions", alias)
                self.assertEqual(status, 400, body)
                self.assertIn("Configured local context budget exceeded", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_intl_realm_binding_stops_cn_transport(self):
        # Every SOLO model is CN-only, not just the agent-only pair.
        self.entry["realm"] = "intl"
        for path in ("/v1/chat/completions", "/v1/agent/chat", "/v1/responses"):
            for model in ("Qwen3.8-Flash-solo", "GLM-5.3", "glm-5.3"):
                with self.subTest(path=path, model=model):
                    status, body = self.post(path, model)
                    self.assertEqual(status, 400, body)
                    self.assertIn("国内版", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_provider_business_codes_keep_their_http_class(self):
        for code, status, kind in ((4008, 429, "quota_exceeded"),
                                   (4015, 403, "risk_control"),
                                   (4019, 403, "risk_control")):
            with self.subTest(code=code):
                for path in ("/v1/chat/completions", "/v1/agent/chat"):
                    self.frames = solo_frames({"code": code, "message": "fixture refusal"})
                    before = len(self.requests)
                    status_code, body = self.post(path, "GLM-5.3")
                    self.assertEqual(status_code, status, body)
                    error = json.loads(body)["error"]
                    self.assertEqual((error["code"], error["type"]), (code, kind))
                    self.assertNotIn("fixture refusal", json.dumps(error))
                    self.assertEqual(len(self.requests), before + 1)
                    self.assertEqual(self.http_closed(), True)
        P.record_usage.assert_not_called()
        self.raw.assert_not_called()

    def http_closed(self):
        return all(response.closed for response in self.responses)


def solo_frames(*objects):
    return b"".join(("data: " + json.dumps(obj) + "\n\n").encode() for obj in objects)


def response_events(body):
    return [json.loads(line[5:]) for line in body.splitlines() if line.startswith("data:")]


class SoloResponses(unittest.TestCase):
    def setUp(self):
        self.http = SoloHTTP("runTest")
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def post(self, **kwargs):
        return self.http.post("/v1/responses", "GLM-5.3", **kwargs)

    def test_text_arrives_before_the_upstream_finishes(self):
        release = threading.Event()

        class Paused(io.BytesIO):
            def __iter__(self):
                yield b'data:{"response":"first"}\n'
                if not release.wait(3):
                    raise TimeoutError("client did not receive the first delta")
                yield b'data:{"response":" second","finish_reason":"stop"}\n'

        upstream = Paused()
        with mock.patch.object(P.urllib.request, "urlopen", return_value=upstream):
            conn = http.client.HTTPConnection(*self.http.server.server_address, timeout=5)
            try:
                conn.request("POST", "/v1/responses", json.dumps({"model": "GLM-5.3", "input": "hi", "stream": True}))
                with conn.getresponse() as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.getheader("X-Trae-Realm"), "cn")
                    for line in resp:
                        if line.startswith(b"data:"):
                            event = json.loads(line[5:])
                            if event["type"] == "response.output_text.delta":
                                self.assertEqual(event["delta"], "first")
                                break
                    else:
                        self.fail("no text arrived while the provider was paused")
                    release.set()
                    end = response_events(resp.read().decode())[-1]
                    self.assertEqual(end["type"], "response.completed")
                    self.assertEqual(end["response"]["output_text"], "first second")
                    self.assertNotIn("usage", end["response"])
            finally:
                release.set()
                conn.close()
        self.assertTrue(wait_closed(upstream))

    def test_function_and_freeform_tools_round_trip_with_names_and_ids(self):
        raw_input = "hello\n世界"
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        tools = [{"type": "function", "name": "read", "parameters": schema},
                 {"type": "namespace", "name": "editor", "tools": [
                     {"type": "custom", "name": "write", "format": {"type": "text"}}]}]
        first = {"type": "message", "role": "developer", "content": "Use the tools"}
        for streaming in (False, True):
            with self.subTest(stream=streaming):
                self.http.frames = solo_frames(
                    {"tool_calls": [{"index": 1, "id": "custom-1", "function_call": {
                        "name": "editor__write", "arguments": '{"input":'}},
                                    {"index": 0, "id": "fn-1", "function_call": {
                                        "name": "read", "arguments": '{"n":'}}]},
                    {"tool_calls": [{"index": 0, "function_call": {"arguments": "2}"}},
                                    {"index": 1, "function_call": {"arguments": json.dumps(raw_input) + "}"}}]},
                    {"finish_reason": "tool_calls", **USAGE})
                code, body = self.post(stream=streaming, tools=tools, input=[first, {"role": "user", "content": "go"}])
                self.assertEqual(code, 200, body)
                if streaming:
                    events = response_events(body)
                    self.assertEqual(events[-1]["type"], "response.completed")
                    response = events[-1]["response"]
                else:
                    response = json.loads(body)
                fn, custom = response["output"]
                self.assertEqual((fn["type"], fn["name"], fn["call_id"], json.loads(fn["arguments"])),
                                 ("function_call", "read", "fn-1", {"n": 2}))
                self.assertEqual((custom["type"], custom["namespace"], custom["name"], custom["call_id"], custom["input"]),
                                 ("custom_tool_call", "editor", "write", "custom-1", raw_input))
                self.assertEqual(response["usage"]["total_tokens"], 5)
                if streaming:
                    for typ, item, value in (("function_call_arguments", fn, fn["arguments"]),
                                             ("custom_tool_call_input", custom, raw_input)):
                        deltas = [e for e in events if e["type"] == "response." + typ + ".delta"]
                        self.assertEqual("".join(e["delta"] for e in deltas), value)
                        self.assertTrue(all(e["item_id"] == item["id"] for e in deltas))
                sent = json.loads(self.http.requests[-1].data)
                self.assertEqual([t["function"]["name"] for t in sent["tools"]], ["read", "editor__write"])
                self.assertEqual(json.loads(sent["tools"][0]["function"]["parameters"]), schema)
                self.assertEqual(sent["messages"][0]["role"], "system")
                self.http.frames = SUCCESS
                history = [first, fn, custom, {"type": "function_call_output", "call_id": "fn-1", "output": "read ok"},
                           {"type": "custom_tool_call_output", "call_id": "custom-1", "output": "write ok"}]
                code, body = self.post(input=history, tools=tools)
                self.assertEqual(code, 200, body)
                messages = json.loads(self.http.requests[-1].data)["messages"]
                self.assertEqual([(m["name"], m["tool_call_id"]) for m in messages if m["role"] == "tool"],
                                 [("read", "fn-1"), ("editor__write", "custom-1")])
                self.assertEqual(json.loads(messages[1]["tool_calls"][1]["function_call"]["arguments"]), {"input": raw_input})

    def test_malformed_usage_frame_still_terminates_the_stream(self):
        self.http.frames = solo_frames(
            {"response": "ok", "prompt_tokens": {"bad": 1},
             "completion_tokens": 2, "total_tokens": 3, "finish_reason": "stop"})
        status, body = self.post(stream=True, input="hi")
        self.assertEqual(status, 200, body)
        events = response_events(body)
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output_text"], "ok")
        self.assertNotIn("usage", events[-1]["response"])

    def test_partial_streams_fail_once_without_executable_tools(self):
        for tail in (({"code": 4001, "message": "provider error"},), (),
                     ({"tool_calls": [{"function_call": {"name": "read", "arguments": '{"n":'}}]}, {"finish_reason": "stop"}),
                     ({"tool_calls": [{"function_call": {"name": "read", "arguments": "{}"}}]}, {"finish_reason": "length"})):
            with self.subTest(tail=tail):
                self.http.frames = solo_frames({"response": "partial"}, *tail)
                before = len(self.http.requests)
                code, body = self.post(stream=True, input="hi")
                self.assertEqual(code, 200, body)
                events = response_events(body)
                self.assertEqual([e["type"] for e in events if e["type"] in
                                  ("response.completed", "response.incomplete", "response.failed")], ["response.failed"])
                self.assertEqual(events[0]["response"]["id"], events[-1]["response"]["id"])
                self.assertEqual([e["sequence_number"] for e in events], list(range(1, len(events) + 1)))
                self.assertFalse(any(e.get("item", {}).get("type") in ("function_call", "custom_tool_call") for e in events))
                self.assertEqual(len(self.http.requests), before + 1)
                self.assertTrue(wait_closed(self.http.responses[-1]))
        P.record_usage.assert_not_called()

    def test_retry_before_output_keeps_solo_transport_and_response_id(self):
        for stream in (True, False):
            first = io.BytesIO(solo_frames({"code": 3003, "message": "upstream unavailable"}))
            second = io.BytesIO(SUCCESS)
            with self.subTest(stream=stream), mock.patch.object(
                    P.urllib.request, "urlopen", side_effect=[first, second]) as opened, mock.patch.object(P.time, "sleep"):
                status, body = self.post(input="retry", stream=stream)
                self.assertEqual(status, 200, body)
                self.assertEqual([call.args[0].full_url for call in opened.call_args_list], [ENDPOINT, ENDPOINT])
                self.assertTrue(wait_closed(first))
                self.assertTrue(wait_closed(second))
                if stream:
                    events = response_events(body)
                    starts = [e["response"]["id"] for e in events if e["type"] == "response.created"]
                    self.assertEqual(starts, [events[-1]["response"]["id"]])
                    self.assertEqual([e["sequence_number"] for e in events], list(range(1, len(events) + 1)))
                    self.assertEqual(events[-1]["type"], "response.completed")
                else:
                    self.assertEqual(json.loads(body)["output_text"], "fixture reply")

    def test_length_limit_on_plain_text_returns_incomplete(self):
        self.http.frames = solo_frames({"response": "short", "finish_reason": "length"})
        for streaming in (True, False):
            status, body = self.post(stream=streaming, input="hi")
            self.assertEqual(status, 200)
            if streaming:
                last = response_events(body)[-1]
                self.assertEqual(last["type"], "response.incomplete")
                obj = last["response"]
            else:
                obj = json.loads(body)
            self.assertEqual((obj["status"], obj["incomplete_details"]["reason"]), ("incomplete", "max_output_tokens"))

    def test_context_key_quota_and_invalid_images_stop_before_upstream(self):
        with mock.patch.object(P.trae_settings, "model_context", return_value={"glm-5.3": "1"}):
            status, body = self.post(input="some words")
            self.assertEqual(status, 400, body)
            self.assertIn("context budget", body)
        self.http.entry["models"] = [SEED]
        self.assertEqual(self.post(input="hi")[0], 400)
        self.http.entry.clear()
        self.http.pool.guard.return_value = (False, "daily_token_limit", "daily limit")
        status, body = self.post(input="hi")
        self.assertEqual(status, 429, body)
        self.http.pool.guard.return_value = (True, "", "")
        img = {"role": "user", "content": [{"type": "input_image", "image_url": "https://example.invalid/image"}]}
        # GLM-5.3 does not read images on the SOLO channel and gets the official placeholder
        # here; a vision-capable SOLO model still rejects a remote URL before the upstream.
        self.assertEqual(self.http.post("/v1/responses", "Seed-Code", input=[img], stream=True)[0], 400)
        self.assertEqual(self.post(input="next", previous_response_id="unknown")[0], 400)
        self.assertEqual(self.post(input=[])[0], 400)
        self.assertEqual(self.post(input=[{"type": "function_call_output", "call_id": "missing", "output": "x"}])[0], 400)
        self.assertEqual(self.http.requests, [])


class ExpiringCreditsRouting(unittest.TestCase):
    def test_reserve_credits_uses_known_balance_and_removes_expired_credits(self):
        now = 2_000_000_000
        pool = P.trae_accounts.AccountPool()
        pool.apply_settings({"reserve_credits": {"global": 100}})
        account = P.trae_accounts.Account({"uid": "credit-floor", "realm": "cn",
                                           "token": "fixture-token"})
        usage = {"total_balance": 250, "user_entitlement_pack_list": [
            {"quota": {"credits_limit": 150}, "expire_time": now},
            {"quota": {"credits_limit": 100}, "expire_time": now + 86_400},
        ]}
        account.entitlement = {"ent_usage": usage}
        with mock.patch("trae_tasks.time.time", return_value=now - 1):
            self.assertTrue(pool.guard(account)[0])
        with mock.patch("trae_tasks.time.time", return_value=now):
            self.assertEqual(pool.guard(account)[:2], (False, "reserve_credits"))
        account.entitlement = {"ent_usage": {"total_balance": 0}}
        self.assertEqual(pool.guard(account)[:2], (False, "reserve_credits"))
        account.entitlement = {"ent_usage": {"total_balance": 0, "is_dollar_usage_billing": True}}
        self.assertTrue(pool.guard(account)[0])
        account.entitlement = {}
        self.assertTrue(pool.guard(account)[0])
        account.entitlement = {"ent_usage": {"total_balance": 0}}
        pool.apply_settings({"reserve_credits": {"global": 100, "cn": 0}})
        self.assertTrue(pool.guard(account)[0])

    def test_uses_credit_window_for_unbound_requests_and_falls_back(self):
        now = 2_000_000_000
        day = 86_400

        def make_account(uid, expiry, used=0):
            pack = {"expire_time": expiry, "quota": {"credits_limit": 100},
                    "usage": {"credits_amount": used}}
            return P.trae_accounts.Account({
                "uid": uid, "realm": "cn", "token": "fixture-token",
                "expired_at": now + 6 * day,
                "entitlement": {"ent_usage": {"user_entitlement_pack_list": [pack]}},
            })

        pool = P.trae_accounts.AccountPool()
        ordinary = make_account("ordinary", now + 20 * day)
        expired = make_account("expired", now)
        depleted = make_account("depleted", now + day, used=100)
        expiring = make_account("expiring", now + 2 * day)
        pool.accounts.extend((ordinary, expired, depleted, expiring))
        pool.apply_settings({"expiring_window_days": {"global": 7}})

        self.assertIs(pool.pick(realm="cn", now=now), expiring)
        with mock.patch.object(P.trae_accounts, "_now", return_value=now):
            self.assertEqual(pool.guard(expiring, realm="cn"), (True, "", ""))
        self.assertIs(pool.pick(realm="cn", now=now, allowed_uids={ordinary.uid}), ordinary)
        self.assertIs(pool.pick(realm="cn", now=now,
                                exclude={expired.uid, depleted.uid, expiring.uid}), ordinary)
        expiring.inflight = pool.max_inflight
        self.assertIsNot(pool.pick(realm="cn", now=now), expiring)
        expiring.inflight = 0
        with mock.patch.object(pool, "_weighted_pick", wraps=pool._weighted_pick) as choose:
            pool.pick(realm="cn", now=now + 2 * day)
            choose.assert_called_once_with(pool.accounts)

        pool.affinity.bind("existing", ordinary.uid)
        self.assertIs(pool.pick(realm="cn", now=now, session_key="existing"), ordinary)
        pool.apply_settings({"expiring_window_days": {"global": 7, "cn": 0}})
        with mock.patch.object(pool, "_weighted_pick", wraps=pool._weighted_pick) as choose:
            pool.pick(realm="cn", now=now)
            choose.assert_called_once_with(pool.accounts)


class QuietHandler(P.Handler):
    def log_message(self, *args):
        pass


if __name__ == "__main__":
    unittest.main()
