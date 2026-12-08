# -*- coding: utf-8 -*-
"""Offline SOLO routing fixtures; run with python -m unittest test_issue_solo_groups."""
import http.client
from http.server import ThreadingHTTPServer
import io
import json
import os
import tempfile
import threading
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
        self.assertTrue(self.responses[-1].closed_event.wait(2))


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
        directory = tempfile.TemporaryDirectory(prefix="solo-routing-")
        self.addCleanup(directory.cleanup)
        self.pool = mock.Mock()
        self.pool.pick.return_value = ACCOUNT
        self.raw = mock.Mock(side_effect=RuntimeError("raw fixture intentionally stopped"))
        self.qoder = mock.Mock(side_effect=AssertionError("unexpected Qoder route"))
        self.entry = {}
        config = mock.patch.multiple(P, POOL=self.pool, ACCOUNTS_DIR=directory.name,
                                     open_upstream=self.raw, record_usage=mock.Mock(),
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
        model = "glm-5.3-solo"
        status, body = self.post("/v1/chat/completions", model)
        self.assertEqual(status, 502, body)
        self.raw.assert_called_once()
        self.assertEqual(self.raw.call_args.args[0]["model"], model)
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

    def test_responses_and_anthropic_keep_raw_transport(self):
        for path, payload in (("/v1/responses", {"input": "hi"}),
                              ("/v1/messages", {"max_tokens": 32})):
            with self.subTest(path=path):
                self.raw.reset_mock()
                status, body = self.post(path, SEED, **payload)
                self.assertEqual(status, 502, body)
                self.raw.assert_called_once()
                self.assertEqual(self.raw.call_args.args[0]["model"], SEED)
        self.assertEqual(self.requests, [])

    def test_seed_turbo_model_rule_locks_normal_apis_to_international_accounts(self):
        model = "Seed-2.1-Turbo"
        P.trae_routing.save_rules(P.ACCOUNTS_DIR, [{"model": model, "realm": "intl"}])
        with mock.patch.multiple(P, CURRENT_REALM="cn", AUTO_REALM_ENABLED=False):
            for path, name, extra in (("/v1/chat/completions", model, {}),
                                      ("/v1/responses", "seed-2-1-turbo", {"input": "hi"}),
                                      ("/v1/messages", "Dola-Seed-2.0-Code", {"max_tokens": 32})):
                with self.subTest(path=path):
                    self.raw.reset_mock()
                    status, body = self.post(path, name, **extra)
                    self.assertEqual(status, 502, body)  # fixture stops before upstream I/O
                    self.raw.assert_called_once()
                    self.assertEqual(self.raw.call_args.kwargs["target_realm"], "intl")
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
        paths = (("/v1/chat/completions", {}), ("/v1/responses", {"input": "hi"}),
                 ("/v1/messages", {"max_tokens": 32}))
        with mock.patch.multiple(P, POOL=pool, CURRENT_REALM="cn"), \
                mock.patch.object(P.random, "choice", choose):
            for path, fields in paths:
                choose.reset_mock()
                self.raw.reset_mock()
                status, body = self.post(path, model, **fields)
                self.assertEqual(status, 502, body)  # fixture stops before upstream I/O
                choose.assert_called_once_with(["cn", "intl"])
                self.assertEqual(self.raw.call_args.kwargs["target_realm"], "intl")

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

        def raw(payload, target_realm=None, **kwargs):
            realms.append(target_realm)
            if target_realm == "intl":
                limit = P.ProviderRateLimit(3004, "fixture rate limit")
                P._note_provider_quota(intl, limit, model)
                raise limit
            raise RuntimeError("raw fixture intentionally stopped")

        self.raw.side_effect = raw
        choose = mock.Mock(side_effect=lambda options: options[-1])
        with mock.patch.multiple(P, POOL=pool, CURRENT_REALM="cn"), \
                mock.patch.object(P.random, "choice", choose):
            status, body = self.post("/v1/chat/completions", model)
            self.assertEqual(status, 502, body)  # fixture stops before upstream I/O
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
            self.raw.reset_mock()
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
        expected = {"picked", "grouped"}
        preview = P.trae_routing.preview(P.ACCOUNTS_DIR, pool.accounts, rule["model"], key=self.entry)
        self.assertEqual({a["uid"] for a in preview["eligible_accounts"]}, expected)
        with mock.patch.object(P, "POOL", pool):
            for path, extra in (("/v1/chat/completions", {}),
                                ("/v1/responses", {"input": "hi"}),
                                ("/v1/messages", {"max_tokens": 32})):
                with self.subTest(path=path):
                    status, body = self.post(path, rule["model"], **extra)
                    self.assertEqual(status, 502, body)  # fixture stops before upstream I/O
                    self.assertEqual(self.raw.call_args.kwargs["target_realm"], "intl")
                    self.assertEqual(self.raw.call_args.kwargs["allowed_uids"], expected)
            self.entry = {"id": "different-key"}
            self.raw.reset_mock()
            self.post("/v1/responses", rule["model"], input="hi")
            self.assertIsNone(self.raw.call_args.kwargs["allowed_uids"])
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
            self.post("/v1/chat/completions", model)
            self.assertEqual(self.raw.call_args.kwargs["allowed_uids"], {intl.uid})
            self.assertEqual(self.raw.call_args.kwargs["target_realm"], "intl")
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
                for path in ("/v1/chat/completions", "/v1/agent/chat"):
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
        self.entry["realm"] = "intl"
        for path in ("/v1/chat/completions", "/v1/agent/chat"):
            with self.subTest(path=path):
                status, body = self.post(path, "Qwen3.8-Flash-solo")
                self.assertEqual(status, 400, body)
                self.assertIn("国内版", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])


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
