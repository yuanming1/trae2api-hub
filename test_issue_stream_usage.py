# -*- coding: utf-8 -*-
"""SOLO usage on the wire: real gateway and parser, synthetic provider SSE."""
import http.client
import io
import json
import threading
import unittest
from unittest.mock import patch

import trae_proxy as P
import test_issue_solo_groups as fixture


class SoloStreamUsage(unittest.TestCase):
    def setUp(self):
        # Reuse the real loopback server and capture only the transport boundary.
        self.http = fixture.SoloHTTP("runTest")
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def wire(self, path, model):
        status, body = self.http.post(path, model, stream=True)
        self.assertEqual(status, 200, body)
        data = [line.removeprefix("data: ") for line in body.splitlines()
                if line.startswith("data: ")]
        self.assertEqual(data[-1], "[DONE]")
        return [json.loads(item) for item in data[:-1]]

    def test_usage_is_final_chunk_with_same_identity_and_nonstream_totals(self):
        for path in ("/v1/chat/completions", "/v1/agent/chat"):
            for model, key, group in (("glm-5.3", "glm-5.3", fixture.WORK),
                                      ("Seed-Code", fixture.SEED, fixture.AGENT)):
                with self.subTest(path=path, model=model):
                    status, body = self.http.post(path, model)
                    self.assertEqual(status, 200, body)
                    first, second, finish, usage = self.wire(path, model)
                    self.http.assert_request(key, group)
                    self.assertEqual(usage["choices"], [])
                    self.assertEqual(usage["usage"], fixture.USAGE)
                    self.assertEqual(usage["usage"], json.loads(body)["usage"])
                    self.assertEqual(finish["choices"][0]["finish_reason"], "stop")
                    for field in ("id", "object", "model", "created"):
                        self.assertEqual(first[field], finish[field])
                        self.assertEqual(second[field], finish[field])
                        self.assertEqual(finish[field], usage[field])

    def test_missing_usage_does_not_create_a_synthetic_frame(self):
        self.http.frames = (b'data:{"response":"fixture","finish_reason":"stop"}\n'
                            b'data:[DONE]\n')
        frames = self.wire("/v1/agent/chat", "Seed-Code")
        self.assertEqual(len(frames), 2)
        self.assertTrue(all("usage" not in frame for frame in frames))
        self.assertEqual(frames[-1]["choices"][0]["finish_reason"], "stop")

    def test_explicit_zero_upstream_counts_are_not_treated_as_missing(self):
        self.http.frames = (
            b'data:{"response":"fixture","finish_reason":"stop","prompt_tokens":0,'
            b'"completion_tokens":0,"total_tokens":0}\n'
            b'data:[DONE]\n'
        )
        usage = self.wire("/v1/chat/completions", "Seed-Code")[-1]
        self.assertEqual(usage["choices"], [])
        self.assertEqual(usage["usage"], {key: 0 for key in fixture.USAGE})

    def test_reasoning_chunk_arrives_before_upstream_finishes(self):
        release_upstream = threading.Event()

        class SlowUpstream(io.BytesIO):
            def __iter__(self):
                yield b'data:{"reasoning_content":"abc"}\n'
                if not release_upstream.wait(4):
                    raise TimeoutError("client did not receive the first delta")
                yield b'data:{"response":"OK","finish_reason":"stop","prompt_tokens":3,' \
                      b'"completion_tokens":5,"total_tokens":8,"reasoning_tokens":3}\n'
                yield b'data:[DONE]\n'

        conn = http.client.HTTPConnection(*self.http.server.server_address, timeout=3)
        try:
            with patch.object(P.urllib.request, "urlopen", return_value=SlowUpstream()):
                body = json.dumps({"model": "GLM-5.3-Flash", "messages": fixture.MESSAGES,
                                   "stream": True, "reasoning_effort": "max"})
                conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
                    first = json.loads(response.readline().removeprefix(b"data: "))
                    self.assertEqual(first["choices"][0]["delta"]["reasoning_content"], "abc")
                    release_upstream.set()
                    frames = [json.loads(line[6:]) for line in response.read().splitlines()
                              if line.startswith(b"data: ") and line != b"data: [DONE]"]
        finally:
            release_upstream.set()
            conn.close()

        self.assertEqual(frames[0]["choices"][0]["delta"], {"content": "OK"})
        self.assertEqual(frames[-1]["usage"]["completion_tokens_details"], {"reasoning_tokens": 3})
        billing = P.record_usage.call_args
        self.assertEqual(billing.kwargs["effort_requested"], "max")
        timing = billing.kwargs["solo_timing"]
        self.assertLessEqual(timing["first_reasoning_ms"], timing["first_text_ms"])
        self.assertEqual(timing["reasoning_chars"], 3)


if __name__ == "__main__":
    unittest.main()
