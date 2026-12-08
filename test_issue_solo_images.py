# -*- coding: utf-8 -*-
"""Verify only bounded inline SOLO image parts reach the mock transport,
and that images outside user messages are moved into a user message."""
import base64
import http.client
import json
import os
import unittest
from unittest.mock import patch

import trae_proxy as P
import test_issue_solo_groups as fixture


PNG = ("data:image/png;base64,"
       "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=")
TEXT = {"type": "text", "text": "Keep this text"}


def image(url):
    return {"type": "image_url", "image_url": {"url": url}}


class SoloImages(unittest.TestCase):
    def setUp(self):
        self.http = fixture.SoloHTTP("runTest")
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def post(self, content, *, role="user", path="/v1/chat/completions", model="Seed-Code",
             stream=False, history=()):
        return self.post_payload({"model": model, "stream": stream,
                                  "messages": [*history, {"role": role, "content": content}]}, path)

    def post_payload(self, payload, path="/v1/chat/completions"):
        conn = http.client.HTTPConnection(*self.http.server.server_address, timeout=5)
        try:
            conn.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            with conn.getresponse() as resp:
                return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    def tool_turn(self, content, call_id="c_img", name="view_image"):
        """user -> assistant(tool_calls) -> tool(回执)：最小的一轮工具往返。"""
        return [
            {"role": "user", "content": "look at a.png"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": call_id, "content": content},
        ]

    def sent_messages(self):
        return json.loads(self.http.requests[-1].data)["messages"]

    def test_image_only_and_mixed_messages_reach_the_actual_solo_request(self):
        for path, model, group in (("/v1/chat/completions", "Seed-Code", fixture.AGENT),
                                    ("/v1/agent/chat", "glm-5.3", fixture.WORK)):
            for content in ([image(PNG)], [TEXT, image(PNG), TEXT]):
                with self.subTest(path=path, parts=len(content), model=model):
                    before = len(self.http.requests)
                    status, body = self.post(content, path=path, model=model)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(len(self.http.requests), before + 1)
                    outbound = json.loads(self.http.requests[-1].data)
                    self.assertEqual(outbound["function"], group)
                    if model in P._SOLO_IMAGE_UNSUPPORTED:
                        # 2026-12-04：glm-5.3 在 SOLO 通道不识图（1210 -> 3003 -> 502）。
                        # 与官方客户端一致：图片 part 被占位文本替换后发上游。
                        expected = []
                        for p in content:
                            if p.get("type") in ("text", "input_text", "output_text"):
                                expected.append({"type": "text", "text": p.get("text")})
                            else:
                                expected.append({"type": "text",
                                                  "text": P._SOLO_IMAGE_PLACEHOLDER})
                        self.assertEqual(outbound["messages"],
                                         [{"role": "user", "content": expected}])
                    else:
                        self.assertEqual(outbound["messages"],
                                         [{"role": "user", "content": content}])
                    self.assertTrue(fixture.wait_closed(self.http.responses[-1]))

    def test_unsupported_model_replaces_image_with_official_placeholder(self):
        """glm-5.3 带图：官方客户端同款行为——图变占位文本，请求 200 而非 502。"""
        status, body = self.post([TEXT, image(PNG)], model="glm-5.3")
        self.assertEqual(status, 200, body)
        outbound = json.loads(self.http.requests[-1].data)
        self.assertEqual(outbound["messages"], [{"role": "user", "content": [
            {"type": "text", "text": "Keep this text"},
            {"type": "text", "text": P._SOLO_IMAGE_PLACEHOLDER}]}])

    def test_unsupported_model_remote_image_also_replaced_not_400(self):
        """名单模型的外链图片同样落占位（图反正发不了，不必本地 400）。"""
        status, body = self.post(
            [TEXT, image("https://example.invalid/fixture-private-marker")],
            model="glm-5.3", stream=True)
        self.assertEqual(status, 200, body)
        outbound = json.loads(self.http.requests[-1].data)
        self.assertNotIn("fixture-private-marker",
                        json.dumps(outbound, ensure_ascii=False))
        self.assertIn(P._SOLO_IMAGE_PLACEHOLDER,
                      json.dumps(outbound, ensure_ascii=False))

    def assert_rejected(self, content, **kwargs):
        status, body = self.post(content, **kwargs)
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"]["type"], "invalid_request_error")
        self.assertNotIn("fixture-private-marker", body)
        self.assertEqual(self.http.requests, [])
        self.http.raw.assert_not_called()
        return json.loads(body)["error"]["message"]

    def test_malformed_and_remote_images_fail_before_the_upstream(self):
        cases = [image("https://example.invalid/fixture-private-marker"), image("data:image/png;base64,!!"),
                 image("data:image/png;base64,"), image("data:image/png;base64,汉字"),
                 image("data:image/svg+xml;base64,AAAA"), image(123),
                 {"type": "image_url"}, {"type": "input_image", "image_url": PNG}]
        for part in cases:
            with self.subTest(part=part):
                self.assert_rejected([TEXT, part], stream=True)

    def test_tool_output_image_is_moved_into_a_following_user_message(self):
        """Codex 的 view_image / 回图的 MCP 工具把图放进 tool 回执：KR 2026-12-01、12-07
        共 9 次 400，而历史每轮回灌 -> 会话每轮必挂。图改挪进回执之后的一条 user 消息。"""
        for stream in (False, True):
            with self.subTest(stream=stream):
                status, body = self.post_payload({"model": "Seed-Code", "stream": stream,
                                                  "messages": self.tool_turn([TEXT, image(PNG)])})
                self.assertEqual(status, 200, body)
                sent = self.sent_messages()
                self.assertEqual([m["role"] for m in sent],
                                 ["user", "assistant", "tool", "user"], sent)
                self.assertEqual(sent[2]["content"],
                                 [TEXT, {"type": "text", "text": P._SOLO_IMAGE_MOVED_NOTE}])
                self.assertEqual(sent[3]["content"], [
                    {"type": "text", "text": "[image 1 from tool call c_img (view_image)]"},
                    image(PNG)])

    def test_responses_function_call_output_image_is_moved_like_chat(self):
        """/v1/responses 同一根因（KR 实际报错的就是这条入口）：function_call_output.output
        里带 input_image。这里断言 responses_to_chat -> _solo_messages 的组合；真实
        open_upstream 的全链路见 test_issue_solo_stray_tool。"""
        chat_req = P.responses_to_chat({"model": "Seed-Code", "input": [
            {"role": "user", "content": "look at a.png"},
            {"type": "function_call", "call_id": "c_img", "name": "view_image", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c_img", "output": [
                {"type": "input_text", "text": "Attached image: a.png"},
                {"type": "input_image", "image_url": PNG}]},
        ]})
        with patch.object(P, "log") as logged:
            sent = P._solo_messages(chat_req)
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "tool", "user"], sent)
        self.assertEqual(sent[2]["content"], [
            {"type": "text", "text": "Attached image: a.png"},
            {"type": "text", "text": P._SOLO_IMAGE_MOVED_NOTE}])
        self.assertEqual(sent[3]["content"], [
            {"type": "text", "text": "[image 1 from tool call c_img (view_image)]"}, image(PNG)])
        self.assertIn("SOLO moved 1 image(s)", logged.call_args.args[0])

    def test_moved_image_waits_for_the_whole_tool_run(self):
        """并行工具调用：图排在整串回执之后，user 消息不插在两条 tool 回执中间；
        只有图的回执也不会被当成空消息剔掉（否则 assistant.tool_calls 缺回执）。"""
        status, body = self.post_payload({"model": "Seed-Code", "messages": [
            {"role": "user", "content": "look"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c_a", "type": "function",
                 "function": {"name": "view_image", "arguments": "{}"}},
                {"id": "c_b", "type": "function",
                 "function": {"name": "stat", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c_a", "content": [image(PNG)]},
            {"role": "tool", "tool_call_id": "c_b", "content": "22C"},
        ]})
        self.assertEqual(status, 200, body)
        sent = self.sent_messages()
        self.assertEqual([m["role"] for m in sent],
                         ["user", "assistant", "tool", "tool", "user"], sent)
        self.assertEqual(sent[2]["content"],
                         [{"type": "text", "text": P._SOLO_IMAGE_MOVED_NOTE}])
        self.assertEqual(sent[3]["content"], [{"type": "text", "text": "22C"}])
        self.assertEqual(sent[4]["content"], [
            {"type": "text", "text": "[image 1 from tool call c_a (view_image)]"}, image(PNG)])

    def test_image_in_assistant_or_system_message_is_moved_not_rejected(self):
        for role in ("assistant", "system"):
            with self.subTest(role=role):
                status, body = self.post([TEXT, image(PNG)], role=role)
                self.assertEqual(status, 200, body)
                sent = self.sent_messages()
                self.assertEqual([m["role"] for m in sent], [role, "user"], sent)
                self.assertEqual(sent[0]["content"],
                                 [TEXT, {"type": "text", "text": P._SOLO_IMAGE_MOVED_NOTE}])
                self.assertEqual(sent[1]["content"], [
                    {"type": "text", "text": "[image 1 from %s message]" % role}, image(PNG)])

    def test_moving_the_image_does_not_relax_validation(self):
        """tool 回执里的外链图 / 坏 base64 照旧本地 400，不打上游。"""
        for bad in (image("https://example.invalid/fixture-private-marker"),
                    image("data:image/png;base64,!!")):
            with self.subTest(part=bad):
                status, body = self.post_payload({"model": "Seed-Code", "stream": True,
                                                  "messages": self.tool_turn([TEXT, bad])})
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body)["error"]["type"], "invalid_request_error")
                self.assertNotIn("fixture-private-marker", body)
        self.assertEqual(self.http.requests, [])
        self.http.raw.assert_not_called()

    def test_stray_tool_result_takes_its_image_with_it(self):
        """越界调用的回执被剔掉时，它带的图一起走——user 消息里不留无主的图。"""
        status, body = self.post_payload({
            "model": "Seed-Code",
            "tools": [{"type": "function", "function": {"name": "other", "parameters": {"type": "object"}}}],
            "messages": self.tool_turn([TEXT, image(PNG)])})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sent_messages(),
                         [{"role": "user", "content": [{"type": "text", "text": "look at a.png"}]}])

    def test_unsupported_model_tool_image_becomes_placeholder_in_place(self):
        """glm-5.3（不识图名单）的 tool 回执带图：原位落占位文本，不另造 user 消息。"""
        status, body = self.post_payload({"model": "glm-5.3",
                                          "messages": self.tool_turn([TEXT, image(PNG)])})
        self.assertEqual(status, 200, body)
        sent = self.sent_messages()
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "tool"], sent)
        self.assertEqual(sent[2]["content"],
                         [TEXT, {"type": "text", "text": P._SOLO_IMAGE_PLACEHOLDER}])

    def test_per_image_and_aggregate_decoded_byte_limits(self):
        tiny = image("data:image/png;base64,YWJj")  # size-only fixture: three bytes
        with patch.object(P, "_SOLO_IMAGE_LIMIT", 2):
            self.assertIn("single image", self.assert_rejected([tiny]))
        with patch.object(P, "_SOLO_IMAGE_TOTAL_LIMIT", 5):
            self.assert_rejected([tiny, tiny])
            # 挪走的图与 user 消息里的图共用同一份总预算
            status, body = self.post_payload({"model": "Seed-Code", "messages": [
                {"role": "user", "content": [tiny]},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c_img", "type": "function",
                     "function": {"name": "view_image", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c_img", "content": [tiny]}]})
            self.assertEqual(status, 400, body)
            message = self.assert_rejected([tiny], history=[{"role": "user", "content": [tiny]}])
            self.assertIn("request total", message)
            self.assertIn("5 bytes per request", message)

    def test_configurable_limits_accept_image_larger_than_default(self):
        size = 5 * 1024 * 1024 + 1
        part = image("data:image/png;base64," + base64.b64encode(b"x" * size).decode("ascii"))
        with patch.object(P, "_SOLO_IMAGE_LIMIT", 5 * 1024 * 1024):
            self.assertIn("single image", self.assert_rejected([part]))
        with patch.dict(os.environ, {"TRAE_SOLO_MAX_IMAGE_BYTES": str(size),
                                     "TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES": str(size)}):
            limits = P._solo_image_limits()
        with patch.multiple(P, _SOLO_IMAGE_LIMIT=limits[0], _SOLO_IMAGE_TOTAL_LIMIT=limits[1]):
            status, body = self.post([part])
        self.assertEqual(status, 200, body)
        outbound = json.loads(self.http.requests[-1].data)
        self.assertTrue(outbound["messages"][0]["content"][0] == part)

    def test_oversize_request_does_not_stop_gateway(self):
        part = image("data:image/png;base64,YWJj")
        with patch.object(P, "_SOLO_IMAGE_LIMIT", 2):
            self.assertIn("single image", self.assert_rejected([part], stream=True))
        conn = http.client.HTTPConnection(*self.http.server.server_address, timeout=5)
        try:
            conn.request("GET", "/ping")
            with conn.getresponse() as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
        finally:
            conn.close()
        status, body = self.post([image(PNG)])
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.http.requests), 1)

    def test_invalid_environment_values_do_not_disable_budget(self):
        for image_bytes, total_bytes, name in (("0", "10", "TRAE_SOLO_MAX_IMAGE_BYTES"),
                                               ("8", "5", "TRAE_SOLO_MAX_IMAGE_BYTES"),
                                               ("8", "abc", "TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES")):
            with self.subTest(image_bytes=image_bytes, total_bytes=total_bytes), patch.dict(
                    os.environ, {"TRAE_SOLO_MAX_IMAGE_BYTES": image_bytes,
                                 "TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES": total_bytes}):
                with self.assertRaisesRegex(ValueError, name):
                    P._solo_image_limits()


if __name__ == "__main__":
    unittest.main()
