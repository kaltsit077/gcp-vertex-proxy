#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桩测：不 bind socket，直接替换 urllib.request.urlopen 与 handler 的读写端。

跑法：python -m unittest discover -s tests -v
（本机 Windows 上 HTTPServer 会 WinError 10013，所以不端到端起服务）
"""

from __future__ import annotations

import email.message
import importlib
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app as appmod  # noqa: E402

MANAGED = [
    "VERTEX_PROJECT", "PROXY_API_KEY", "ADMIN_KEY", "DAILY_BUDGET_USD",
    "FALLBACK_CHAIN", "STREAM_USAGE", "MODELS", "VERTEX_BASE", "ACCESS_TOKEN",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "PRICE_TABLE",
    "RETRY_ROUNDS", "UPSTREAM_TIMEOUT", "VERTEX_LOCATION", "VERTEX_FALLBACK",
]
DEFAULTS = {
    "VERTEX_PROJECT": "test-proj",
    "PROXY_API_KEY": "sk-test-client",
    "ADMIN_KEY": "admin-test-key",
    "VERTEX_BASE": "https://vertex.test/openapi",
    "ACCESS_TOKEN": "tok",
    "STREAM_USAGE": "1",
    "RETRY_ROUNDS": "1",
}


def load(**overrides):
    """按指定环境变量重新加载 app 模块（配置在 import 时求值）。"""
    for key in MANAGED:
        os.environ.pop(key, None)
    env = dict(DEFAULTS)
    env.update({k: str(v) for k, v in overrides.items()})
    for key, value in env.items():
        os.environ[key] = value
    return importlib.reload(appmod)


# ------------------------------------------------------------------ 桩

class FakeResp:
    def __init__(self, status=200, body=b"{}", ctype="application/json"):
        self.status = status
        self._body = body
        self._pos = 0
        self.headers = {"Content-Type": ctype}
        self.closed = False

    def read(self):
        data = self._body[self._pos:]
        self._pos = len(self._body)
        return data

    def read1(self, size=4096):
        data = self._body[self._pos:self._pos + size]
        self._pos += len(data)
        return data

    def readline(self):
        stop = self._body.find(b"\n", self._pos)
        if stop == -1:
            if self._pos >= len(self._body):
                return b""
            data = self._body[self._pos:]
            self._pos = len(self._body)
            return data
        data = self._body[self._pos:stop + 1]
        self._pos = stop + 1
        return data

    def close(self):
        self.closed = True


class Stub:
    """按顺序消费脚本；每项 (matcher, status, body)。matcher 收 (url, body)。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, req, timeout=None):
        url = req.full_url
        body = req.data or b""
        self.calls.append({"url": url, "body": body,
                           "headers": {k.lower(): v for k, v in dict(req.header_items()).items()}})
        for idx, (matcher, status, payload) in enumerate(self.script):
            if matcher is None or matcher(url, body):
                self.script.pop(idx)
                if status >= 400:
                    raise urllib.error.HTTPError(url, status, "stub", {}, io.BytesIO(payload))
                return FakeResp(status, payload)
        raise AssertionError("桩没有匹配的响应：%s %s" % (url, body[:160]))


def bodies_contain(token):
    token = token.encode()

    def matcher(url, body):
        return token in body

    return matcher


def by_host(host):
    def matcher(url, body):
        return host in url

    return matcher


# ------------------------------------------------------------------ handler 桩

def make_handler(mod, method, path, body=None, headers=None):
    handler = mod.Handler.__new__(mod.Handler)
    handler.command = method
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.requestline = "%s %s HTTP/1.1" % (method, path)
    handler.client_address = ("127.0.0.1", 34567)
    raw = b"" if body is None else (
        body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler._headers_buffer = []
    handler.close_connection = False
    msg = email.message.Message()
    merged = dict(headers or {})
    if body is not None:
        merged.setdefault("Content-Length", str(len(raw)))
        merged.setdefault("Content-Type", "application/json")
    for key, value in merged.items():
        msg[key] = value
    handler.headers = msg
    handler.log_message = lambda *a, **k: None
    return handler


def dechunk(data: bytes) -> bytes:
    out = b""
    pos = 0
    while True:
        stop = data.find(b"\r\n", pos)
        if stop == -1:
            break
        size = int(data[pos:stop].split(b";")[0], 16)
        if size == 0:
            break
        out += data[stop + 2:stop + 2 + size]
        pos = stop + 2 + size + 2
    return out


def response_of(handler):
    raw = handler.wfile.getvalue()
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        if key:
            headers[key.decode("utf-8").lower()] = value.strip().decode("utf-8")
    if headers.get("transfer-encoding") == "chunked":
        body = dechunk(body)
    return status, headers, body


def chat_body(model, **extra):
    payload = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
    payload.update(extra)
    return payload


def ok_payload(model="gemini-4-hydrogen", prompt=10, completion=5):
    return json.dumps({
        "id": "x", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "好"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    }, ensure_ascii=False).encode("utf-8")


# ------------------------------------------------------------------ 纯函数

class TestPureFunctions(unittest.TestCase):

    def test_vertex_host_three_branches(self):
        mod = load()
        self.assertEqual(mod.vertex_host("global"), "aiplatform.googleapis.com")
        self.assertEqual(mod.vertex_host("us"), "aiplatform.us.rep.googleapis.com")
        self.assertEqual(mod.vertex_host("eu"), "aiplatform.eu.rep.googleapis.com")
        self.assertEqual(mod.vertex_host("asia-northeast1"),
                         "asia-northeast1-aiplatform.googleapis.com")

    def test_model_prefix_normalisation(self):
        mod = load()
        for raw in ("gemini-4-argon", "google/gemini-4-argon",
                    "vertex_ai/gemini-4-argon", "gemini/gemini-4-argon"):
            self.assertEqual(mod.upstream_model(raw), "google/gemini-4-argon")
            self.assertEqual(mod.resolve_route(raw)[:2], ("vertex", "gemini-4-argon"))

    def test_four_family_drops_sampling_params(self):
        mod = load()
        four = mod.sanitize({"model": "google/gemini-4-argon",
                             "temperature": 1, "top_p": 1, "max_tokens": 8})
        self.assertNotIn("temperature", four)
        self.assertNotIn("top_p", four)
        self.assertEqual(four["max_tokens"], 8)
        older = mod.sanitize({"model": "google/gemini-3.8-flash", "temperature": 1})
        self.assertEqual(older["temperature"], 1)

    def test_unknown_provider_prefix_is_400_able(self):
        mod = load()
        provider, bare, err = mod.resolve_route("cohere/command")
        self.assertEqual((provider, bare), ("", ""))
        self.assertIn("google/", err)
        self.assertIn("openai/", err)

    def test_default_chain_is_monotonic(self):
        mod = load()
        self.assertEqual(mod.chain_problems(), [])

    def test_reversed_chain_is_rejected(self):
        mod = load()
        problems = mod.chain_problems({"gemini-3.8-flash": ["gemini-4-argon"]})
        self.assertTrue(any("成本上升" in p for p in problems), problems)

    def test_chain_self_reference_is_rejected(self):
        mod = load()
        problems = mod.chain_problems({"gemini-4-argon": ["gemini-4-argon"]})
        self.assertTrue(any("回环" in p for p in problems), problems)

    def test_chain_models_expands(self):
        mod = load()
        self.assertEqual(mod.chain_models("gemini-4-argon"),
                         ["gemini-4-argon", "gemini-4-carbon",
                          "gemini-4-hydrogen", "gemini-3.8-flash"])
        self.assertEqual(mod.chain_models("gemini-4-unknown"), ["gemini-4-unknown"])

    def test_cost_is_pure_and_honest(self):
        mod = load()
        self.assertEqual(mod.cost("gemini-4-argon", 1_000_000, 0), 4.0)
        self.assertEqual(mod.cost("google/gemini-4-argon", 0, 1_000_000), 20.0)
        self.assertEqual(mod.cost("gemini-3.8-flash", 1_000_000, 1_000_000), 4.5)
        self.assertEqual(mod.cost("gemini-4-hydrogen", 1_000_000, 1_000_000), 9.0)
        self.assertEqual(mod.cost("gemini-4-neon", 0, 1_000_000), 15.0)
        self.assertEqual(mod.cost("gemini-4-carbon", 1_000_000, 0), 4.0)
        self.assertIsNone(mod.cost("gemini-4-unknown", 1000, 1000))     # 没有单价 -> n/a
        self.assertIsNone(mod.cost("gemini-3.5-flash", 1000, 1000))     # 故意留空 -> n/a

    def test_chain_allows_equal_cost_but_not_rise(self):
        mod = load()
        # argon 与 carbon 同为 $20/M 输出，等价换型号放行；flash -> argon 才算成本上升
        self.assertEqual(mod.chain_problems({"gemini-4-argon": ["gemini-4-carbon"]}), [])
        self.assertEqual(mod.chain_problems({"gemini-4-carbon": ["gemini-4-argon"]}), [])
        self.assertTrue(mod.chain_problems({"gemini-3.8-flash": ["gemini-4-argon"]}))

    def test_price_table_override(self):
        mod = load(PRICE_TABLE=json.dumps({"gemini-4-hydrogen": {"input": 1, "output": 2}}))
        self.assertEqual(mod.cost("gemini-4-hydrogen", 1_000_000, 1_000_000), 3.0)

    def test_usage_of(self):
        mod = load()
        self.assertEqual(mod.usage_of({"usage": {"prompt_tokens": 3,
                                                 "completion_tokens": 4}}),
                         {"prompt": 3, "completion": 4, "total": 7})
        self.assertIsNone(mod.usage_of({"choices": []}))
        self.assertIsNone(mod.usage_of(None))


# ------------------------------------------------------------------ 端点轮换

class TestEndpointRotation(unittest.TestCase):

    def test_429_then_success_rotates_global_us_eu(self):
        mod = load()
        stub = Stub([
            (None, 429, b'{"error":"busy"}'),
            (None, 429, b'{"error":"busy"}'),
            (None, 200, ok_payload()),
        ])
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            resp, failure, endpoint = mod.forward_vertex(b"{}")
        self.assertIsNone(failure)
        self.assertEqual(resp.status, 200)
        self.assertEqual(endpoint, "eu")
        hosts = [c["url"].split("/")[2] for c in stub.calls]
        self.assertEqual(hosts, ["vertex.test"] * 3)   # VERTEX_BASE 覆盖了主机名
        self.assertEqual(len(stub.calls), 3)

    def test_rotation_without_base_override_uses_three_hosts(self):
        mod = load(VERTEX_BASE="")
        mod.PROJECT = "p"
        stub = Stub([(None, 429, b"{}"), (None, 429, b"{}"), (None, 200, ok_payload())])
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            resp, failure, endpoint = mod.forward_vertex(b"{}")
        self.assertEqual(endpoint, "eu")
        hosts = [c["url"].split("/")[2] for c in stub.calls]
        self.assertEqual(hosts, [
            "aiplatform.googleapis.com",
            "aiplatform.us.rep.googleapis.com",
            "aiplatform.eu.rep.googleapis.com",
        ])

    def test_400_returns_immediately(self):
        mod = load()
        stub = Stub([(None, 400, b'{"error":"invalid argument"}')])
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            resp, failure, _ = mod.forward_vertex(b"{}")
        self.assertIsNone(resp)
        self.assertEqual(failure[0], 400)
        self.assertEqual(len(stub.calls), 1)

    def test_all_429_two_rounds_makes_six_calls(self):
        mod = load(RETRY_ROUNDS="2")
        stub = Stub([(None, 429, b"{}")] * 6)
        with mock.patch.object(mod.urllib.request, "urlopen", stub), \
                mock.patch.object(mod.time, "sleep", lambda *_: None):
            resp, failure, _ = mod.forward_vertex(b"{}")
        self.assertIsNone(resp)
        self.assertEqual(failure[0], 429)
        self.assertEqual(len(stub.calls), 6)


# ------------------------------------------------------------------ F1 fallback

class TestModelFallback(unittest.TestCase):

    def test_argon_429_falls_back_to_hydrogen(self):
        mod = load()
        stub = Stub([
            (bodies_contain("gemini-4-argon"), 429, b'{"error":"resource exhausted"}'),
            (bodies_contain("gemini-4-argon"), 429, b'{"error":"resource exhausted"}'),
            (bodies_contain("gemini-4-argon"), 429, b'{"error":"resource exhausted"}'),
            (bodies_contain("gemini-4-carbon"), 429, b'{"error":"resource exhausted"}'),
            (bodies_contain("gemini-4-carbon"), 429, b'{"error":"resource exhausted"}'),
            (bodies_contain("gemini-4-carbon"), 429, b'{"error":"resource exhausted"}'),
            (bodies_contain("gemini-4-hydrogen"), 200, ok_payload()),
        ])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon", temperature=1),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, headers, body = response_of(handler)
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-model-used"], "gemini-4-hydrogen")
        payload = json.loads(body)
        self.assertEqual(payload["model"], "gemini-4-hydrogen")   # 响应体也改写
        self.assertIn("gemini-4-hydrogen", stub.calls[-1]["body"].decode())
        self.assertNotIn("temperature", stub.calls[-1]["body"].decode())
        entry = list(mod.STATE["recent"])[0]
        self.assertEqual(entry["fallback_from"], "gemini-4-argon")
        self.assertEqual(entry["model_used"], "gemini-4-hydrogen")

    def test_404_model_not_found_also_falls_back(self):
        mod = load()
        stub = Stub([
            (bodies_contain("gemini-4-neon"), 404,
             b'{"error":{"message":"model not found"}}'),
            (bodies_contain("gemini-4-hydrogen"), 200, ok_payload()),
        ])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-neon"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, headers, _ = response_of(handler)
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-model-used"], "gemini-4-hydrogen")

    def test_client_error_does_not_fall_back(self):
        mod = load()
        stub = Stub([(None, 400, b'{"error":"bad request: messages missing"}')])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, headers, _ = response_of(handler)
        self.assertEqual(status, 400)
        self.assertNotIn("x-model-used", headers)
        self.assertEqual(len(stub.calls), 1)

    def test_whole_chain_exhausted_returns_last_failure(self):
        mod = load()
        stub = Stub([(None, 429, b'{"error":"busy"}')] * 12)
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, _, body = response_of(handler)
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(body)["error"], "busy")

    def test_startup_rejects_upward_chain(self):
        mod = load(FALLBACK_CHAIN="gemini-3.8-flash=gemini-4-argon")
        self.assertTrue(mod.startup_problems())
        self.assertEqual(mod.main(["--check"]), 2)


# ------------------------------------------------------------------ F3 usage

class TestUsageAccounting(unittest.TestCase):

    def test_non_stream_usage_and_cost(self):
        mod = load()
        stub = Stub([(None, 200, ok_payload(prompt=1000, completion=500))])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        _, headers, _ = response_of(handler)
        self.assertEqual(headers["x-cost-usd"], "0.014000")   # 1k*4/1M + 0.5k*20/1M
        entry = list(mod.STATE["recent"])[0]
        self.assertEqual((entry["prompt"], entry["completion"], entry["total"]),
                         (1000, 500, 1500))
        self.assertAlmostEqual(entry["cost_usd"], 0.014)
        self.assertEqual(mod.STATE["cost"], 0.014)

    def test_unknown_price_logs_na_not_zero(self):
        mod = load()
        stub = Stub([(None, 200, ok_payload(model="gemini-4-unknown"))])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-unknown"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        _, headers, _ = response_of(handler)
        self.assertEqual(headers["x-cost-usd"], "n/a")
        entry = list(mod.STATE["recent"])[0]
        self.assertIsNone(entry["cost_usd"])      # 必须是 null，字符串 "n/a" 会让管理页显示 $NaN
        self.assertEqual(mod.STATE["cost_unknown"], 1)

    def test_stream_usage_collected_and_model_rewritten(self):
        mod = load()
        sse = b'data: {"model":"gemini-4-argon","choices":[{"delta":{"content":"a"}}]}\n\n' \
              b'data: {"model":"gemini-4-argon","choices":[{"delta":{}}],' \
              b'"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}\n\n' \
              b'data: [DONE]\n\n'
        stub = Stub([
            (bodies_contain("gemini-4-argon"), 429, b'{"error":"busy"}'),
            (bodies_contain("gemini-4-argon"), 429, b'{"error":"busy"}'),
            (bodies_contain("gemini-4-argon"), 429, b'{"error":"busy"}'),
            (bodies_contain("gemini-4-carbon"), 429, b'{"error":"busy"}'),
            (bodies_contain("gemini-4-carbon"), 429, b'{"error":"busy"}'),
            (bodies_contain("gemini-4-carbon"), 429, b'{"error":"busy"}'),
            (bodies_contain("gemini-4-hydrogen"), 200, sse),
        ])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon", stream=True),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, headers, body = response_of(handler)
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-model-used"], "gemini-4-hydrogen")
        self.assertIn(b'"model":"gemini-4-hydrogen"', body)
        self.assertIn(b'"usage"', body)
        entry = list(mod.STATE["recent"])[0]
        self.assertEqual(entry["prompt"], 7)
        self.assertEqual(entry["completion"], 3)

    def test_stream_options_rejected_once_then_retried(self):
        mod = load()
        stub = Stub([
            (None, 400, b'{"error":"Invalid JSON payload: unknown name stream_options"}'),
            (None, 200, b'data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: [DONE]\n\n'),
        ])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-3.8-flash", stream=True),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, headers, _ = response_of(handler)
        self.assertEqual(status, 200)
        self.assertIn(b"stream_options", stub.calls[0]["body"])
        self.assertNotIn(b"stream_options", stub.calls[1]["body"])
        self.assertFalse(mod.CALLS["stream_usage"])


# ------------------------------------------------------------------ F4 budget

class TestBudget(unittest.TestCase):

    def test_second_request_blocked_without_upstream_call(self):
        mod = load(DAILY_BUDGET_USD="0.001")
        stub = Stub([(None, 200, ok_payload(prompt=1000, completion=1000))])
        headers = {"Authorization": "Bearer sk-test-client"}
        first = make_handler(mod, "POST", "/v1/chat/completions",
                             chat_body("gemini-4-argon"), headers)
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            first.do_POST()
            self.assertEqual(response_of(first)[0], 200)
            calls_after_first = len(stub.calls)
            second = make_handler(mod, "POST", "/v1/chat/completions",
                                  chat_body("gemini-4-argon"), headers)
            second.do_POST()
            status, _, body = response_of(second)
        self.assertEqual(status, 402)
        self.assertEqual(json.loads(body)["error"]["type"], "budget_exceeded")
        self.assertEqual(len(stub.calls), calls_after_first)   # 上游零请求
        self.assertEqual(mod.STATE["budget_hits"], 1)

    def test_budget_disabled_by_default(self):
        mod = load()
        self.assertIsNone(mod.budget_block())

    def test_budget_ignores_models_without_price(self):
        mod = load(DAILY_BUDGET_USD="0.0001")
        stub = Stub([(None, 200, ok_payload(model="gemini-4-unknown",
                                            prompt=1000, completion=1000))])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-unknown"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        self.assertIsNone(mod.budget_block())   # 没单价就不算花费，不误拦

    def test_budget_blocks_priced_model(self):
        mod = load(DAILY_BUDGET_USD="0.0001")
        stub = Stub([(None, 200, ok_payload(model="gemini-4-hydrogen",
                                            prompt=1000, completion=1000))])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-hydrogen"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        self.assertIsNotNone(mod.budget_block())


# ------------------------------------------------------------------ F5 admin

class TestAdmin(unittest.TestCase):

    def test_admin_401_without_key(self):
        mod = load()
        handler = make_handler(mod, "GET", "/admin")
        handler.do_GET()
        self.assertEqual(response_of(handler)[0], 401)

    def test_admin_200_with_header_and_no_secret_in_html(self):
        mod = load()
        handler = make_handler(mod, "GET", "/admin", None, {"x-api-key": "admin-test-key"})
        handler.do_GET()
        status, headers, body = response_of(handler)
        html = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("viewport", html)
        self.assertNotIn("sk-test-client", html)
        self.assertNotIn("admin-test-key", html)
        self.assertNotIn("sk-", html)

    def test_admin_key_via_query(self):
        mod = load()
        handler = make_handler(mod, "GET", "/admin?key=admin-test-key")
        handler.do_GET()
        self.assertEqual(response_of(handler)[0], 200)

    def test_admin_disabled_without_admin_key(self):
        mod = load(ADMIN_KEY="")
        handler = make_handler(mod, "GET", "/admin")
        handler.do_GET()
        self.assertEqual(response_of(handler)[0], 503)

    def test_summary_reflects_traffic(self):
        mod = load()
        stub = Stub([(None, 200, ok_payload(prompt=100, completion=50))])
        auth = {"Authorization": "Bearer sk-test-client"}
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon"), auth)
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        api = make_handler(mod, "GET", "/admin/api/summary", None,
                           {"x-api-key": "admin-test-key"})
        api.do_GET()
        status, _, body = response_of(api)
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data["requests"], 1)
        self.assertEqual(data["ok"], 1)
        self.assertEqual(data["prompt_tokens"], 100)
        self.assertEqual(data["by_model"]["gemini-4-argon"]["requests"], 1)
        self.assertFalse(data["budget"]["enabled"])

    def test_recent_returns_entries(self):
        mod = load()
        stub = Stub([(None, 200, ok_payload())])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-hydrogen"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        api = make_handler(mod, "GET", "/admin/api/recent?limit=10", None,
                           {"x-api-key": "admin-test-key"})
        api.do_GET()
        rows = json.loads(response_of(api)[2])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], 200)


# ------------------------------------------------------------------ F2 providers

class TestProviders(unittest.TestCase):

    def test_missing_provider_key_is_400_and_no_call(self):
        mod = load()
        stub = Stub([])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("openai/gpt-4o"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, _, body = response_of(handler)
        self.assertEqual(status, 400)
        self.assertIn("OPENAI_API_KEY", json.loads(body)["error"]["message"])
        self.assertEqual(stub.calls, [])

    def test_openai_prefix_routes_to_openai(self):
        mod = load(OPENAI_API_KEY="sk-openai")
        stub = Stub([(by_host("api.openai.com"), 200, ok_payload(model="gpt-4o"))])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("openai/gpt-4o"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, headers, _ = response_of(handler)
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-model-used"], "gpt-4o")
        call = stub.calls[0]
        self.assertTrue(call["url"].startswith("https://api.openai.com/v1/chat/completions"))
        self.assertEqual(json.loads(call["body"])["model"], "gpt-4o")
        self.assertEqual(call["headers"]["authorization"], "Bearer sk-openai")

    def test_deepseek_prefix_routes_to_deepseek(self):
        mod = load(DEEPSEEK_API_KEY="sk-ds")
        stub = Stub([(by_host("api.deepseek.com"), 200,
                      ok_payload(model="deepseek-chat"))])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("deepseek/deepseek-chat"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        self.assertEqual(response_of(handler)[0], 200)
        self.assertIn("api.deepseek.com", stub.calls[0]["url"])

    def test_unknown_prefix_is_400(self):
        mod = load()
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("cohere/command"),
                               {"Authorization": "Bearer sk-test-client"})
        handler.do_POST()
        status, _, body = response_of(handler)
        self.assertEqual(status, 400)
        self.assertIn("google/", json.loads(body)["error"]["message"])


# ------------------------------------------------------------------ 基础表面

class TestBasicSurface(unittest.TestCase):

    def test_healthz(self):
        mod = load()
        handler = make_handler(mod, "GET", "/healthz")
        handler.do_GET()
        status, _, body = response_of(handler)
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["endpoints"][0], "global")

    def test_model_list(self):
        mod = load(MODELS="gemini-4-argon,gemini-3.8-flash")
        handler = make_handler(mod, "GET", "/v1/models")
        handler.do_GET()
        data = json.loads(response_of(handler)[2])
        self.assertEqual([m["id"] for m in data["data"]],
                         ["gemini-4-argon", "gemini-3.8-flash"])

    def test_wrong_key_is_401_and_body_drained(self):
        mod = load()
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon"),
                               {"Authorization": "Bearer nope"})
        handler.do_POST()
        self.assertEqual(response_of(handler)[0], 401)
        self.assertEqual(handler.rfile.read(), b"")      # 请求体已被吃掉
        self.assertTrue(handler._body_consumed)

    def test_embeddings_is_501(self):
        mod = load()
        handler = make_handler(mod, "POST", "/v1/embeddings",
                               {"model": "text-embedding-004", "input": "x"},
                               {"Authorization": "Bearer sk-test-client"})
        handler.do_POST()
        self.assertEqual(response_of(handler)[0], 501)

    def test_no_key_refuses_to_start(self):
        mod = load(PROXY_API_KEY="")
        self.assertEqual(mod.main(["--check"]), 2)

    def test_upstream_403_keeps_message_and_skips_cost_unknown(self):
        mod = load()
        body = json.dumps({"error": {
            "code": 403,
            "message": "Permission 'aiplatform.endpoints.predict' denied on resource "
                       "'projects/test-proj/locations/global/publishers/google/models/gemini-4-argon'",
            "status": "PERMISSION_DENIED"}}).encode()
        stub = Stub([(None, 403, body)])
        handler = make_handler(mod, "POST", "/v1/chat/completions",
                               chat_body("gemini-4-argon"),
                               {"Authorization": "Bearer sk-test-client"})
        with mock.patch.object(mod.urllib.request, "urlopen", stub):
            handler.do_POST()
        status, _, payload = response_of(handler)
        self.assertEqual(status, 403)
        self.assertEqual(payload, body)                    # 上游原文照回，不吞
        entry = list(mod.STATE["recent"])[0]
        self.assertIn("Permission", entry["upstream_error"])
        self.assertIn("gemini-4-argon", entry["upstream_error"])
        self.assertIsNone(entry["cost_usd"])
        self.assertEqual(mod.STATE["failed"], 1)
        self.assertEqual(mod.STATE["cost_unknown"], 0)     # 失败请求不计入「无单价」

    def test_upstream_message_shapes(self):
        mod = load()
        messy = json.dumps({"error": {"message": "  Vertex AI API has not been used   in "
                                                 "project x ", "status": "PERMISSION_DENIED"}}).encode()
        self.assertEqual(mod.upstream_message(messy), "Vertex AI API has not been used in project x")
        self.assertEqual(mod.upstream_message(b'{"error":"plain string"}'), "plain string")
        self.assertEqual(mod.upstream_message(b'not json at all'), "not json at all")
        self.assertEqual(mod.upstream_message(b''), "")
        self.assertEqual(mod.upstream_message(b'{"message":"\u4e2d\u6587\u9519\u8bef"}'), "\u4e2d\u6587\u9519\u8bef")
        self.assertEqual(len(mod.upstream_message(b"x" * 999)), 240)


if __name__ == "__main__":
    unittest.main(verbosity=2)
