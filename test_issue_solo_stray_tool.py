"""SOLO 流式出口：上游吐出请求里没声明的工具名时照常透传，不再整条 502。

重现路径（与线上一致）：真实 ThreadingHTTPServer + 真实 Handler -> open_upstream(use_solo)
-> iter_inner_sse -> _iter_solo_events，只把 urllib.urlopen 换成假上游；不联网、不碰真实凭证。

哪些入口能走到那道守卫（resp.trae_solo=True，由 open_upstream 的 use_solo 分支决定）：
  · /v1/messages   （Anthropic 协议，Claude Code 等客户端）—— 没有短路，必经守卫
  · /v1/responses  —— 同上
  · /v1/chat/completions —— 取决于请求里模型名的写法：
      compact 别名（如 glm53）不在 SOLO_AGENT_MODELS 里，do_POST 不短路 -> 主链路 -> 守卫；
      目录名（如 GLM-5.3 / glm-5.3）会短路到 _handle_agent_solo（trae_solo_chat，无守卫）。
运行：python -m unittest test_issue_solo_stray_tool
"""
import http.client
import json
import os
import tempfile
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
import unittest
from unittest import mock

import trae_proxy as P
from test_issue_solo_groups import ACCOUNT, QuietHandler, _TransportFixture

DECLARED = "get_weather"                # 请求声明的唯一工具
STRAY = "web_search"                    # 上游越界吐出的名字
PROMPT = "weather in Beijing?"
USAGE = ('"prompt_tokens":3,"completion_tokens":2,"total_tokens":5')
PNG = ("data:image/png;base64,"        # 1x1 PNG：tool 回执带图的内联图夹具
       "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=")


def _frames(text_before=""):
    """一段 SOLO SSE：可选正文 -> 一个名字越界的完整 tool_call -> stop -> [DONE]。"""
    head = (('data:{"response":%s}\n' % json.dumps(text_before, ensure_ascii=False))
            .encode("utf-8") if text_before else b"")
    call = ('data:{"response":"","tool_calls":[{"index":0,"id":"c1","type":"function",'
            '"function_call":{"name":"%s","arguments":"{\\"q\\":\\"beijing weather\\"}"}}]}\n'
            % STRAY).encode("utf-8")
    tail = ('data:{"finish_reason":"stop",%s}\ndata:[DONE]\n' % USAGE).encode("utf-8")
    return head + call + tail


def _json_frames(body):
    """把 SSE 正文里所有 data: JSON 抠出来（Anthropic 的 event: 行跳过）。"""
    out = []
    for line in body.splitlines():
        if line.startswith("data:") and line[5:].strip() not in ("[DONE]", ""):
            try:
                out.append(json.loads(line[5:]))
            except ValueError:
                pass
    return out


def _named_calls(obj, kinds):
    """递归找出所有 type∈kinds 的 tool 调用块并返回其 name。

    兼容三种形状：Anthropic tool_use / Responses function_call 的 name 在本层；
    OpenAI chat 的 name 在 function.name 下一层。
    """
    found = []
    if isinstance(obj, dict):
        if obj.get("type") in kinds:
            name = obj.get("name")
            if not isinstance(name, str) and isinstance(obj.get("function"), dict):
                name = obj["function"].get("name")
            if isinstance(name, str):
                found.append(name)
        for v in obj.values():
            found.extend(_named_calls(v, kinds))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(_named_calls(v, kinds))
    return found


class StrayToolHTTP(_TransportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(prefix="solo-stray-tool-")
        self.addCleanup(directory.cleanup)
        self.pool = mock.Mock()
        # 真实 open_upstream 会走 use_solo 分支 -> _open_trae_solo_chat -> urlopen(假)，
        # 所以这里**不能**像 SoloHTTP 那样把 open_upstream 换成 raise；只给 pool 配好返回值。
        self.account = SimpleNamespace(**vars(ACCOUNT), note_success=mock.Mock(),
                                       add_inflight=mock.Mock(), release_inflight=mock.Mock())
        self.pool.pick_for_session.return_value = self.account
        self.pool.pick.return_value = self.account
        self.pool.count_ready.return_value = 1
        self.pool.guard.return_value = (True, "", "")
        self.entry = {}
        self.record_usage, self.record_error = mock.Mock(), mock.Mock()
        config = mock.patch.multiple(
            P, POOL=self.pool, ACCOUNTS_DIR=directory.name,
            record_usage=self.record_usage, record_error=self.record_error,
            identify_key=lambda _: self.entry, auth_required=lambda: False)
        self.addCleanup(config.stop)
        config.start()
        logs = mock.patch.object(P, "log")
        self.log = logs.start()
        self.addCleanup(logs.stop)
        fallback = mock.patch.dict(os.environ, {"TRAE_AGENT_UI_FALLBACK": "0"})
        self.addCleanup(fallback.stop)
        fallback.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, body):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request("POST", path, json.dumps(body),
                         {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                return response.status, response.read().decode("utf-8")
        finally:
            conn.close()

    # ---- 三种协议的请求体 ----
    def anthropic(self, stream=True, tool=DECLARED):
        return self.post("/v1/messages", {
            "model": "GLM-5.3", "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": PROMPT}],
            "tools": [{"name": tool, "input_schema": {"type": "object", "properties": {}}}]})

    def post_responses(self, stream=True, tool=DECLARED):
        return self.post("/v1/responses", {
            "model": "glm-5.3", "input": PROMPT, "stream": stream,
            "tools": [{"type": "function", "name": tool, "parameters": {"type": "object"}}]})

    def chat(self, model="glm53", stream=True):
        return self.post("/v1/chat/completions", {
            "model": model, "stream": stream, "messages": [{"role": "user", "content": PROMPT}],
            "tools": [{"type": "function", "function": {"name": DECLARED,
                                                        "parameters": {"type": "object"}}}]})

    # ---- 断言辅助 ----
    def assert_upstream_declared_only(self):
        """上游收到的 tools 只含 get_weather：证明 web_search 确实在声明集之外。"""
        sent = json.loads(self.requests[-1].data)
        names = set()
        for t in sent.get("tools") or []:
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            if fn.get("name"):
                names.add(fn["name"])
        self.assertEqual(names, {DECLARED}, names)

    def assert_warned_with_stray_name(self):
        warned = [c for c in self.log.call_args_list
                  if c.args and "outside the requested tools" in c.args[0]]
        self.assertTrue(warned, "expected WARN for stray tool, got %r"
                        % [c.args[:1] for c in self.log.call_args_list])
        text = warned[0].args[0]
        self.assertIn(STRAY, text)
        self.assertIn("requested=%s" % DECLARED, text)
        self.assertEqual(warned[0].kwargs.get("level"), "WARN")

    def assert_no_stray_warning(self):
        self.assertEqual([c for c in self.log.call_args_list
                          if c.args and "outside the requested tools" in c.args[0]], [])

    # ---- /v1/messages：线上 502 的来源 ----
    def test_anthropic_stream_stray_tool_passes_through(self):
        """越界工具是第一帧：修复前这里 502，现在 200 + tool_use 块 + message_stop。"""
        self.frames = _frames()
        status, body = self.anthropic(stream=True)
        self.assertEqual(status, 200, body)
        frames = _json_frames(body)
        calls = _named_calls(frames, {"tool_use"})
        self.assertEqual(calls, [STRAY], body[:800])
        self.assertNotIn('"type":"error"', body.replace(" ", ""), body[:800])
        self.assertTrue(body.rstrip().endswith("event: message_stop")
                        or "message_stop" in body, body[-300:])
        self.assert_upstream_declared_only()
        self.assert_warned_with_stray_name()

    def test_anthropic_stream_stray_tool_after_content(self):
        """越界工具前已有正文：正文与 tool_use 都完整送达。"""
        self.frames = _frames(text_before="let me look that up")
        status, body = self.anthropic(stream=True)
        self.assertEqual(status, 200, body)
        frames = _json_frames(body)
        self.assertIn("let me look that up", body)
        self.assertEqual(_named_calls(frames, {"tool_use"}), [STRAY])
        self.assert_warned_with_stray_name()

    def test_anthropic_non_stream_stray_tool_passes_through(self):
        """非流式同样 200：content 里带 tool_use 块，stop_reason=tool_use。"""
        self.frames = _frames()
        status, body = self.anthropic(stream=False)
        self.assertEqual(status, 200, body)
        obj = json.loads(body)
        self.assertEqual(_named_calls(obj, {"tool_use"}), [STRAY], body[:600])
        self.assertEqual(obj.get("stop_reason"), "tool_use")
        self.assert_warned_with_stray_name()

    # ---- /v1/responses：同一守卫 ----
    def test_responses_stream_stray_tool_passes_through(self):
        self.frames = _frames()
        status, body = self.post_responses(stream=True)
        self.assertEqual(status, 200, body)
        frames = _json_frames(body)
        # 同一个 function_call 在 output_item.added / .done / response.completed 里各出现一次
        self.assertEqual(sorted(set(_named_calls(frames, {"function_call"}))), [STRAY], body[:800])
        self.assertIn("response.completed", body)
        self.assert_upstream_declared_only()
        self.assert_warned_with_stray_name()

    # ---- /v1/chat/completions：能否走到守卫取决于模型名写法 ----
    def test_chat_completions_compact_alias_hits_guard(self):
        """compact 别名 glm53 不在 SOLO_AGENT_MODELS，do_POST 不短路 -> 主链路 -> 守卫。
        修复前这里同样 502。"""
        self.frames = _frames()
        status, body = self.chat(model="glm53", stream=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(_named_calls(_json_frames(body), {"function"}), [STRAY], body[:800])
        self.assertIn("[DONE]", body)
        self.assert_upstream_declared_only()
        self.assert_warned_with_stray_name()

    def test_chat_completions_catalog_name_bypasses_guard(self):
        """目录名 GLM-5.3 在 SOLO_AGENT_MODELS 里，短路到 _handle_agent_solo（trae_solo_chat），
        不经 iter_inner_sse：修复前后都透传、都无 WARN。"""
        self.frames = _frames()
        status, body = self.chat(model="GLM-5.3", stream=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(_named_calls(_json_frames(body), {"function"}), [STRAY], body[:800])
        self.assert_no_stray_warning()

    def test_declared_tool_passes_silently(self):
        """对照：名字在声明集内时不该有 WARN（守卫只对越界名报警）。"""
        self.frames = _frames().replace(STRAY.encode(), DECLARED.encode())
        status, body = self.anthropic(stream=True)
        self.assertEqual(status, 200, body)
        self.assertIn(DECLARED, body)
        self.assert_no_stray_warning()

    # ---- 历史回灌过滤：被污染的会话不能再把陌生工具名送上游（否则每轮 4001）----
    def _upstream_messages(self):
        return json.loads(self.requests[-1].data)["messages"]

    def _warns_history_dropped(self):
        return [c for c in self.log.call_args_list
                if c.args and "history dropped tool_calls" in c.args[0]]

    def test_chat_completions_poisoned_history_is_sanitized(self):
        """/v1/chat/completions（目录名 -> _handle_agent_solo -> trae_solo_chat）：
        回灌里越界调用及其回执都不发给上游；合法往返原样保留；记 WARN。"""
        self.frames = _frames().replace(STRAY.encode(), DECLARED.encode())
        status, body = self.post("/v1/chat/completions", {
            "model": "GLM-5.3", "stream": False,
            "tools": [{"type": "function", "function": {"name": DECLARED,
                                                        "parameters": {"type": "object"}}}],
            "messages": _poisoned_history()})
        self.assertEqual(status, 200, body)
        sent = self._upstream_messages()
        self.assertNotIn(STRAY, json.dumps(sent, ensure_ascii=False), sent)
        kept = [m for m in sent if m.get("role") == "assistant" and m.get("tool_calls")]
        self.assertEqual([c["function_call"]["name"] for m in kept for c in m["tool_calls"]],
                         [DECLARED], sent)
        self.assertEqual([c["index"] for m in kept for c in m["tool_calls"]], [0], sent)
        results = [m for m in sent if m.get("role") == "tool"]
        self.assertEqual([(m["tool_call_id"], m["name"]) for m in results],
                         [("c_ok", DECLARED)], sent)
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "tool", "user"], sent)
        warned = self._warns_history_dropped()
        self.assertTrue(warned, [c.args[:1] for c in self.log.call_args_list])
        self.assertIn(STRAY, warned[0].args[0])
        self.assertIn("requested=%s" % DECLARED, warned[0].args[0])

    def test_anthropic_poisoned_history_is_sanitized(self):
        """/v1/messages（Anthropic 协议 -> messages_to_chat -> open_upstream）：同一过滤。"""
        self.frames = _frames().replace(STRAY.encode(), DECLARED.encode())
        status, body = self.post("/v1/messages", {
            "model": "GLM-5.3", "max_tokens": 64, "stream": True,
            "tools": [{"name": DECLARED, "input_schema": {"type": "object", "properties": {}}}],
            "messages": [
                {"role": "user", "content": PROMPT},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "tu_stray", "name": STRAY, "input": {"q": "x"}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu_stray", "content": "results"}]},
                {"role": "user", "content": "and tomorrow?"},
            ]})
        self.assertEqual(status, 200, body)
        sent = self._upstream_messages()
        self.assertNotIn(STRAY, json.dumps(sent, ensure_ascii=False), sent)
        self.assertNotIn("tu_stray", json.dumps(sent, ensure_ascii=False), sent)
        self.assertTrue(self._warns_history_dropped(), "expected history WARN")

    # ---- 本地校验拒绝：必须以 400 + 原文回客户端，不能变成 502 "upstream status 400" ----
    # 实测线上一夜 162 条 502/upstream status 400，真身是会话里一张 SOLO 不接受的图片；
    # open_upstream 同步抛的 UpstreamStatus(400, detail) 此前掉进泛型 except，detail 全丢。
    # 2026-12-04 起 glm-5.3 在 _SOLO_IMAGE_UNSUPPORTED 名单里（带图占位替换），这些
    # 用例换成 Seed-Code（识图模型）保持"本地 400 + 原文"路径的覆盖。
    REMOTE_IMAGE_DETAIL = "remote URLs are not supported"
    REMOTE_IMAGE_MODEL = "Doubao-Seed-Code"

    def _assert_local_400(self, status, body):
        self.assertEqual(status, 400, body)
        obj = json.loads(body).get("error") or {}
        self.assertEqual(obj.get("type"), "invalid_request_error", body)
        self.assertIn(self.REMOTE_IMAGE_DETAIL, obj.get("message", ""), body)
        recorded = [(c.args[1], c.args[2]) for c in self.record_error.call_args_list if len(c.args) >= 3]
        self.assertTrue(any(s == 400 and self.REMOTE_IMAGE_DETAIL in str(m) for s, m in recorded),
                        recorded)

    def test_anthropic_remote_image_is_400_with_detail(self):
        """/v1/messages：外链图片 -> 400 + "remote URLs are not supported"（此前 502）。"""
        status, body = self.post("/v1/messages", {
            "model": self.REMOTE_IMAGE_MODEL, "max_tokens": 32, "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "这是什么"},
                {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}]}]})
        self._assert_local_400(status, body)
        self.assertEqual(self.requests, [], "本地拒绝不应打到上游")

    def test_responses_remote_image_is_400_with_detail(self):
        """/v1/responses：input_image 外链 -> 400 + 原文。"""
        status, body = self.post("/v1/responses", {
            "model": self.REMOTE_IMAGE_MODEL, "stream": False,
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": "这是什么"},
                {"type": "input_image", "image_url": "https://example.com/a.png"}]}]})
        self._assert_local_400(status, body)
        self.assertEqual(self.requests, [])

    def test_responses_tool_output_image_is_moved_into_a_user_message(self):
        """/v1/responses：function_call_output.output 带 input_image（Codex 的 view_image /
        回图的 MCP 工具）。原先本地 400 "SOLO images are supported only in user messages"，
        而历史每轮回灌 -> 会话每轮必挂（KR 2026-12-01、12-07 共 9 次）。
        现在：回执原位留说明，图挪进回执之后的一条 user 消息。"""
        status, body = self.post("/v1/responses", {
            "model": self.REMOTE_IMAGE_MODEL, "stream": True,
            "tools": [{"type": "function", "name": "view_image", "parameters": {"type": "object"}}],
            "input": [
                {"role": "user", "content": "look at a.png"},
                {"type": "function_call", "call_id": "c_img", "name": "view_image", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c_img", "output": [
                    {"type": "input_text", "text": "Attached image: a.png"},
                    {"type": "input_image", "image_url": PNG}]},
            ]})
        self.assertEqual(status, 200, body)
        sent = self._upstream_messages()
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "tool", "user"], sent)
        self.assertEqual(sent[2]["content"], [
            {"type": "text", "text": "Attached image: a.png"},
            {"type": "text", "text": P._SOLO_IMAGE_MOVED_NOTE}], sent)
        self.assertEqual(sent[3]["content"], [
            {"type": "text", "text": "[image 1 from tool call c_img (view_image)]"},
            {"type": "image_url", "image_url": {"url": PNG}}], sent)

    def test_chat_compact_alias_remote_image_is_400_with_detail(self):
        """/v1/chat/completions 用别名（走 open_upstream 守卫路）。

        2026-12-04：glm53 解析到 glm-5.3（不识图名单）后，外链图落占位替换，
        不再本地 400；这条用例保留"别名也能进守卫"的覆盖，断言新行为。"""
        status, body = self.post("/v1/chat/completions", {
            "model": "glm53", "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "这是什么"},
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]})
        self.assertEqual(status, 200, body)
        sent = self._upstream_messages()
        self.assertIn(P._SOLO_IMAGE_PLACEHOLDER,
                      json.dumps(sent, ensure_ascii=False))

    def test_chat_catalog_name_remote_image_still_400(self):
        """对照：目录名走 _handle_agent_solo，本来就正确回 400 + 原文，保持不变。

        （Seed-Code 识图：外链 URL 本地校验拒绝，与 glm-5.3 的占位替换是两条路。）"""
        status, body = self.post("/v1/chat/completions", {
            "model": self.REMOTE_IMAGE_MODEL, "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "这是什么"},
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]})
        self.assertEqual(status, 400, body)
        self.assertIn(self.REMOTE_IMAGE_DETAIL, body)
        self.assertEqual(self.requests, [])

    def test_unsupported_model_remote_image_becomes_placeholder_not_400(self):
        """glm-5.3（不识图名单）外链图：不再本地 400，改成官方占位文本发上游。"""
        status, body = self.post("/v1/chat/completions", {
            "model": "GLM-5.3", "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "这是什么"},
                {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]})
        self.assertEqual(status, 200, body)
        sent = self._upstream_messages()
        self.assertIn(P._SOLO_IMAGE_PLACEHOLDER,
                      json.dumps(sent, ensure_ascii=False))
        self.assertNotIn("example.com", json.dumps(sent, ensure_ascii=False))


def _call(call_id, name, arguments='{"city":"x"}'):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _poisoned_history():
    """合法往返 + 越界往返混在同一条 assistant 消息里，再加一条只有越界调用的 assistant。"""
    return [
        {"role": "user", "content": "weather?"},
        {"role": "assistant", "content": None,
         "tool_calls": [_call("c_ok", DECLARED), _call("c_bad", STRAY, '{"q":"x"}')]},
        {"role": "tool", "tool_call_id": "c_ok", "content": "22C"},
        {"role": "tool", "tool_call_id": "c_bad", "content": "search results"},
        {"role": "assistant", "content": None, "tool_calls": [_call("c_bad2", STRAY, "{}")]},
        {"role": "tool", "tool_call_id": "c_bad2", "content": "more results"},
        {"role": "user", "content": "and tomorrow?"},
    ]


class HistoryFilterPure(unittest.TestCase):
    """_solo_messages 的纯函数断言：精确剔除，不误伤。"""

    def setUp(self):
        logs = mock.patch.object(P, "log")
        self.log = logs.start()
        self.addCleanup(logs.stop)

    def build(self, messages, tools):
        payload = {"model": "kimi-k3", "messages": messages}
        if tools is not None:
            payload["tools"] = [{"type": "function", "function": {"name": n,
                                 "parameters": {"type": "object"}}} for n in tools]
        return P._solo_messages(payload)

    def test_mixed_history_drops_only_stray(self):
        out = self.build(_poisoned_history(), [DECLARED])
        roles = [m["role"] for m in out]
        self.assertEqual(roles, ["user", "assistant", "tool", "user"], out)
        calls = out[1]["tool_calls"]
        self.assertEqual([(c["index"], c["id"], c["function_call"]["name"]) for c in calls],
                         [(0, "c_ok", DECLARED)], calls)
        self.assertEqual((out[2]["tool_call_id"], out[2]["name"]), ("c_ok", DECLARED))
        self.assertNotIn(STRAY, json.dumps(out, ensure_ascii=False))
        warned = [c for c in self.log.call_args_list if c.args and "history dropped" in c.args[0]]
        self.assertEqual(len(warned), 1)
        self.assertIn("2 call(s) [%s]" % STRAY, warned[0].args[0])
        self.assertIn("2 result(s)", warned[0].args[0])
        self.assertEqual(warned[0].kwargs.get("level"), "WARN")

    def test_declared_only_history_unchanged(self):
        msgs = [{"role": "user", "content": "w?"},
                {"role": "assistant", "content": None, "tool_calls": [_call("c_ok", DECLARED)]},
                {"role": "tool", "tool_call_id": "c_ok", "content": "22C"}]
        out = self.build(msgs, [DECLARED])
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "tool"])
        self.assertEqual(out[1]["tool_calls"][0]["function_call"]["name"], DECLARED)
        self.assertEqual(self.log.call_args_list, [])

    def test_no_declared_tools_preserves_history(self):
        """请求没声明 tools 时不过滤（与响应侧守卫同口径；现有 _test_trae [6] 依赖此行为）。"""
        msgs = [{"role": "user", "content": "w?"},
                {"role": "assistant", "content": None, "tool_calls": [_call("c1", STRAY)]},
                {"role": "tool", "tool_call_id": "c1", "content": "r"}]
        out = self.build(msgs, None)
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "tool"])
        self.assertEqual(out[1]["tool_calls"][0]["function_call"]["name"], STRAY)
        self.assertEqual(out[2]["name"], STRAY)
        self.assertEqual(self.log.call_args_list, [])

    def test_stray_only_assistant_turn_vanishes(self):
        """assistant 只有越界调用（content=null）：整条消息连同回执一起消失，不留空 assistant。"""
        out = self.build([
            {"role": "user", "content": "w?"},
            {"role": "assistant", "content": None, "tool_calls": [_call("c1", STRAY)]},
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
            {"role": "user", "content": "again?"},
        ], [DECLARED])
        self.assertEqual([m["role"] for m in out], ["user", "user"], out)

    def test_stray_call_with_text_keeps_text(self):
        """assistant 有正文 + 越界调用：正文保留，只剔调用。"""
        out = self.build([
            {"role": "user", "content": "w?"},
            {"role": "assistant", "content": "let me search",
             "tool_calls": [_call("c1", STRAY)]},
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
        ], [DECLARED])
        self.assertEqual([m["role"] for m in out], ["user", "assistant"], out)
        self.assertEqual(out[1]["content"], [{"type": "text", "text": "let me search"}])
        self.assertNotIn("tool_calls", out[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
