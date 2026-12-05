#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Vertex AI OpenAI 兼容代理

只做一件事：把客户端发来的 OpenAI 格式请求，用「运行时的服务账号身份」
转发给 Vertex AI 的 OpenAI 兼容端点，然后把响应（含流式）原样回传。

磁盘上不存在任何 JSON 私钥：access token 由 Cloud Run 的 metadata server
按实例签发，1 小时过期、自动轮换。

环境变量：
  PROXY_API_KEY     必填。客户端要带的 Bearer key（由 Secret 挂载）
  VERTEX_PROJECT    必填。GCP 项目 ID
  VERTEX_LOCATION   可选。默认 global，可填 global / us / eu / us-central1
  VERTEX_FALLBACK   可选。主端点连续 429 时换着打的备用端点，冒号或逗号分隔，
                    默认 us:eu。Gemini 4 族只铺在 global / us / eu 三个多区域端点
  PORT              可选。监听端口，默认 8080（Cloud Run 注入）
  MODELS            可选。逗号分隔，仅影响 /v1/models 的返回内容
  VERTEX_BASE       可选。覆盖上游 base，供本地自测
  ACCESS_TOKEN      可选。覆盖 token 获取，供本地自测
  UPSTREAM_TIMEOUT  可选。上游读超时秒数，默认 600
"""

from __future__ import annotations

import hmac
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT = os.environ.get("VERTEX_PROJECT", "").strip()
LOCATION = os.environ.get("VERTEX_LOCATION", "global").strip() or "global"
# 429 是共享池容量不足，不是配额用尽；换一个端点往往立刻通。
# Gemini 4 族只有 global / us / eu 三个多区域端点，所以默认在这三者之间轮换。
FALLBACK = [x.strip() for x in re.split(r"[,:]", os.environ.get("VERTEX_FALLBACK", "us,eu"))
            if x.strip()]
ENDPOINTS = [LOCATION] + [x for x in FALLBACK if x != LOCATION]
RETRY_ROUNDS = int(os.environ.get("RETRY_ROUNDS", "2"))
BACKOFF = (0.6, 1.6)
PROXY_KEY = os.environ.get("PROXY_API_KEY", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
MODELS = [m.strip() for m in os.environ.get(
    "MODELS",
    "gemini-4-hydrogen,gemini-4-carbon,gemini-4-argon,gemini-4-neon,"
    "gemini-3.8-flash,gemini-3.5-flash").split(",") if m.strip()]
# Gemini 4 系列把这几个采样参数删掉了，客户端默认会带，直接丢掉免得上游 400
DROP_PARAMS = ("temperature", "top_p", "top_k")
BASE_OVERRIDE = os.environ.get("VERTEX_BASE", "").rstrip("/")
TOKEN_OVERRIDE = os.environ.get("ACCESS_TOKEN", "")
TOKEN_URL = os.environ.get(
    "METADATA_TOKEN_URL",
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token")
UPSTREAM_TIMEOUT = int(os.environ.get("UPSTREAM_TIMEOUT", "600"))

_tok = {"value": "", "exp": 0.0}


def log(msg: str) -> None:
    sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def _fetch_token() -> tuple[str, float]:
    req = urllib.request.Request(TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["access_token"], float(data.get("expires_in", 3600))


def access_token(force: bool = False) -> str:
    """取服务账号 access token。提前 2 分钟刷新，避免边界过期。"""
    if TOKEN_OVERRIDE:
        return TOKEN_OVERRIDE
    now = time.time()
    if force or not _tok["value"] or now >= _tok["exp"] - 120:
        value, ttl = _fetch_token()
        _tok["value"] = value
        _tok["exp"] = now + ttl
        log("token 已刷新，有效期 %ds" % int(ttl))
    return _tok["value"]


def vertex_host(loc: str) -> str:
    """global -> aiplatform.googleapis.com
    us / eu  -> aiplatform.us.rep.googleapis.com（多区域代表端点，主机名不同）
    其余单区 -> {region}-aiplatform.googleapis.com"""
    if loc == "global":
        return "aiplatform.googleapis.com"
    if loc in ("us", "eu"):
        return "aiplatform.%s.rep.googleapis.com" % loc
    return "%s-aiplatform.googleapis.com" % loc


def upstream_base(loc: str) -> str:
    if BASE_OVERRIDE:
        return BASE_OVERRIDE
    return "https://%s/v1/projects/%s/locations/%s/endpoints/openapi" % (
        vertex_host(loc), PROJECT, loc)


def upstream_model(name: str) -> str:
    """客户端可能填 gemini-2.5-flash / google/... / vertex_ai/...，统一成上游要的 google/xxx。
    不校验型号：gemini-4-argon、gemini-3.8-flash 这类新 ID 原样透传，上游认不认由 Vertex 决定。"""
    n = (name or "").strip()
    for prefix in ("vertex_ai/", "vertex/", "gemini/", "google/"):
        if n.startswith(prefix):
            n = n[len(prefix):]
            break
    return "google/" + n if n else n


def sanitize(payload: dict) -> dict:
    """gemini-4-* 已移除 temperature/top_p/top_k，传了会被上游拒。这几个参数在新模型上
    本来就不起作用，剥掉比让客户端改配置省事。"""
    model = str(payload.get("model", ""))
    if not (model.startswith("google/gemini-4") or model.startswith("gemini-4")):
        return payload
    dropped = [k for k in DROP_PARAMS if k in payload]
    for k in dropped:
        payload.pop(k, None)
    if dropped:
        log("%s 不支持 %s，已剥离" % (model, ",".join(dropped)))
    return payload


def model_entry(mid: str) -> dict:
    return {"id": mid, "object": "model", "created": 0, "owned_by": "google"}


class Handler(BaseHTTPRequestHandler):
    server_version = "vertex-proxy/1.0"
    protocol_version = "HTTP/1.1"

    # ---------- 基础工具 ----------

    def log_message(self, fmt, *args):  # 访问日志走 stderr，Cloud Logging 能收
        sys.stderr.write("[http] %s\n" % (fmt % args))

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, x-api-key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code: int, message: str, etype: str = "invalid_request_error") -> None:
        self._drain_request()
        self._json(code, {"error": {"message": message, "type": etype, "code": code}})

    def _authorized(self) -> bool:
        if not PROXY_KEY:          # 没有配置 key 就一律拒绝，绝不明文开放
            return False
        header = self.headers.get("Authorization", "") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            token = (self.headers.get("x-api-key", "") or "").strip()
        return bool(token) and hmac.compare_digest(token, PROXY_KEY)

    def _read_json(self) -> dict | None:
        self._body_consumed = True
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True      # 分块请求体不支持，断开以免后续解析错位
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw or b"{}")
        except Exception:
            return None

    def _drain_request(self) -> None:
        """提前返回错误前必须把请求体吃掉，否则长连接上下一个请求会被当成请求行解析。
        已经读过体的请求不能再读，否则会阻塞等一个永不到来的字节。"""
        if getattr(self, "_body_consumed", False):
            return
        self._body_consumed = True
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return
        if n > 2 * 1024 * 1024:      # 超大的包没必要读完，直接断开连接
            self.close_connection = True
            return
        try:
            self.rfile.read(n)
        except Exception:
            self.close_connection = True

    # ---------- GET ----------

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._body_consumed = False
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/healthz", "/health"):
            self._json(200, {"status": "ok", "location": LOCATION, "endpoints": ENDPOINTS})
            return
        if path in ("", "/"):
            self._json(200, {
                "service": "vertex-proxy",
                "note": "OpenAI 兼容入口在 /v1，健康检查在 /healthz",
                "models": MODELS,
            })
            return
        if path == "/v1/models":
            self._json(200, {"object": "list", "data": [model_entry(m) for m in MODELS]})
            return
        if path.startswith("/v1/models/"):
            mid = path[len("/v1/models/"):]
            self._json(200, model_entry(upstream_model(mid).split("/", 1)[1]))
            return
        self._err(404, "没有这个路径：%s" % self.path)

    # ---------- POST ----------

    def do_POST(self):
        self._body_consumed = False
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/v1/chat/completions", "/chat/completions"):
            self._chat()
            return
        if path in ("/v1/embeddings", "/embeddings"):
            self._err(501, "本代理只做了 chat/completions。Embedding 走 Vertex 的 predict 接口，"
                           "格式不同，未在此实现。", "not_implemented")
            return
        self._err(404, "没有这个路径：%s" % self.path)

    def _chat(self):
        if not self._authorized():
            self._err(401, "API key 无效。请求头需要 Authorization: Bearer <key>", "authentication_error")
            return

        payload = self._read_json()
        if payload is None:
            self._err(400, "请求体不是合法 JSON")
            return

        raw_model = str(payload.get("model", "") or "")
        payload["model"] = upstream_model(raw_model)
        payload = sanitize(payload)
        stream = bool(payload.get("stream"))
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        started = time.time()
        resp, failure = self._forward(body)
        if failure is not None:
            code, data = failure
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            log("POST chat model=%s -> %d (%.1fs)" % (payload["model"], code, time.time() - started))
            return

        ctype = resp.headers.get("Content-Type", "application/json")

        if stream:
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype or "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self._cors()
            self.end_headers()
            first = True
            try:
                while True:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    self.wfile.flush()
                    if first:
                        log("POST chat stream model=%s 首块 %.2fs" % (
                            payload["model"], time.time() - started))
                        first = False
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                log("客户端提前断开，流已中止")
            finally:
                resp.close()
            return

        data = resp.read()
        resp.close()
        self.send_response(resp.status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)
        log("POST chat model=%s -> %d (%.1fs)" % (payload["model"], resp.status, time.time() - started))

    def _forward(self, body: bytes):
        """返回 (响应对象, None) 或 (None, (状态码, 响应体))。

        429 在随用随付下是「共享池当下挤」，不是配额用尽（官方 429 文档原文：
        Resource exhausted, please try again later）。所以按端点轮换 + 指数退避重试：
        同一秒里 global 满、us/eu 还空着是常态。400/404 这类跟端点无关的错误立刻返回。
        """
        last = None
        for rnd in range(RETRY_ROUNDS):
            for loc in ENDPOINTS:
                url = upstream_base(loc) + "/chat/completions"
                for attempt in (0, 1):
                    token = access_token(force=attempt == 1)
                    req = urllib.request.Request(url, data=body, method="POST", headers={
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    })
                    try:
                        resp = urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT)
                        if loc != LOCATION:
                            log("端点 %s 抢到容量，本次改用它" % loc)
                        return resp, None
                    except urllib.error.HTTPError as exc:
                        data = exc.read()
                        if exc.code == 401 and attempt == 0:
                            log("端点 %s 返回 401，刷新 token 后重试" % loc)
                            last = (exc.code, data)
                            continue
                        if exc.code == 429 or exc.code >= 500:
                            last = (exc.code, data)
                            log("端点 %s 返回 %d，换下一个端点" % (loc, exc.code))
                            break
                        return None, (exc.code, data)      # 400 / 404：换端点也没用
                    except Exception as exc:               # 网络层失败，同样换端点
                        msg = "上游不可达（%s）：%s: %s" % (loc, type(exc).__name__, exc)
                        log(msg)
                        last = (502, json.dumps(
                            {"error": {"message": msg, "type": "upstream_error", "code": 502}},
                            ensure_ascii=False).encode("utf-8"))
                        break
            if rnd + 1 < RETRY_ROUNDS:
                wait = BACKOFF[min(rnd, len(BACKOFF) - 1)] + random.uniform(0, 0.5)
                log("所有端点都没容量，%.1fs 后再来一轮" % wait)
                time.sleep(wait)
        return None, last


class Server(ThreadingHTTPServer):
    """客户端断连是常态，不要把这类异常打成堆栈刷日志。"""

    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def main() -> int:
    if not PROJECT:
        log("缺少 VERTEX_PROJECT，退出")
        return 2
    if not PROXY_KEY:
        log("缺少 PROXY_API_KEY，拒绝以无鉴权方式启动")
        return 2
    log("启动：project=%s location=%s port=%d models=%d 个" % (
        PROJECT, LOCATION, PORT, len(MODELS)))
    log("上游端点（按顺序轮换）：%s" % " -> ".join(ENDPOINTS))
    log("首个端点完整 URL：%s" % upstream_base(ENDPOINTS[0]))
    httpd = Server(("0.0.0.0", PORT), Handler)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
