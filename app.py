#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Vertex AI OpenAI 兼容代理（单文件 / 纯标准库）

只做一件事：把客户端发来的 OpenAI 格式请求，用「运行时的服务账号身份」转发给
Vertex AI 的 OpenAI 兼容端点，然后把响应（含流式）回传。
磁盘上不存在任何 JSON 私钥：access token 由 Cloud Run 的 metadata server
按实例签发，1 小时过期、自动轮换。

在此之上补的五项能力：
  F1 型号 fallback    同一请求在某型号上彻底失败时，按「成本只降不升」的链换型号重发
  F2 多 provider      显式前缀路由（openai/ anthropic/ deepseek/），默认只开 Vertex
  F3 用量与花费        每发请求一条结构化 JSON 日志，含 token 与金额；价格表显式配置
  F4 日预算            超限直接 402 budget_exceeded，且不向上游发请求
  F5 管理页            /admin 内联 HTML，手机可直接看；独立 ADMIN_KEY 鉴权

环境变量：
  PROXY_API_KEY      必填。客户端要带的 Bearer key（Secret 挂载）
  VERTEX_PROJECT     必填。GCP 项目 ID
  VERTEX_LOCATION    默认 global。4 族只有 global / us / eu 三个多区域端点
  VERTEX_FALLBACK    默认 us,eu。429 时轮换的备用端点，逗号或冒号分隔
  RETRY_ROUNDS       默认 2。全部端点轮空后重来几轮
  MODELS             仅影响 /v1/models 的返回内容，不影响可调用范围
  VERTEX_BASE        覆盖上游 base（本地自测）
  ACCESS_TOKEN       覆盖 token 获取（本地自测）
  UPSTREAM_TIMEOUT   上游读超时秒数，默认 600

  FALLBACK_CHAIN     型号降级链，格式 "argon=carbon>hydrogen>flash;neon=hydrogen>flash"
                     留空用内置默认链；启动时会校验成本是否上升，上升即拒绝启动
  MODEL_COST_RANK    相对成本档位 JSON（只用于校验单调，不是单价）
  PRICE_TABLE        价格表 JSON，形如 {"gemini-4-argon":{"input":4,"output":20}}
  PRICE_TABLE_FILE   价格表 JSON 文件路径（与 PRICE_TABLE 二选一）
  STREAM_USAGE       默认 1。流式请求自动加 stream_options.include_usage；
                     上游不认这个字段时会自动降级并下次不再发
  DAILY_BUDGET_USD   默认 0（不限制）。日预算上限，超限返回 402
  ADMIN_KEY          管理页密钥。留空则 /admin 返回 503，即管理页关闭
  OPENAI_API_KEY / ANTHROPIC_API_KEY / DEEPSEEK_API_KEY
                     只有请求带对应前缀时才会用到；缺 key 时返回 400 指明缺哪个

自检：python app.py --check   （只校验配置，不监听端口）
"""

from __future__ import annotations

import hmac
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.1.1"


# ============================================================ 配置

def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)) or default)
    except ValueError:
        return default


def _load_json_env(env_name: str, file_env: str) -> tuple[dict, str]:
    """优先读内联 JSON，其次读文件。返回 (数据, 错误说明)。"""
    raw = _env(env_name)
    if not raw:
        path = _env(file_env)
        if not path:
            return {}, ""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as exc:
            return {}, "%s 读取失败：%s" % (file_env, exc)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {}, "%s 不是合法 JSON：%s" % (env_name, exc)
    if not isinstance(data, dict):
        return {}, "%s 必须是 JSON 对象" % env_name
    return data, ""


PROJECT = _env("VERTEX_PROJECT")
LOCATION = _env("VERTEX_LOCATION", "global") or "global"
# 429 是共享池容量不足，不是配额用尽；换一个端点往往立刻通。
# Gemini 4 族只有 global / us / eu 三个多区域端点，所以默认在这三者之间轮换。
FALLBACK_ENDPOINTS = [x.strip() for x in re.split(r"[,:]", _env("VERTEX_FALLBACK", "us,eu"))
                      if x.strip()]
ENDPOINTS = [LOCATION] + [x for x in FALLBACK_ENDPOINTS if x != LOCATION]
RETRY_ROUNDS = max(1, _env_int("RETRY_ROUNDS", 2))
BACKOFF = (0.6, 1.6)
PROXY_KEY = _env("PROXY_API_KEY")
ADMIN_KEY = _env("ADMIN_KEY")
PORT = _env_int("PORT", 8080)
MODELS = [m.strip() for m in _env(
    "MODELS",
    "gemini-4-hydrogen,gemini-4-carbon,gemini-4-argon,gemini-4-neon,"
    "gemini-3.8-flash,gemini-3.5-flash").split(",") if m.strip()]
# Gemini 4 系列把这几个采样参数删掉了，客户端默认会带，直接丢掉免得上游 400
DROP_PARAMS = ("temperature", "top_p", "top_k")
BASE_OVERRIDE = _env("VERTEX_BASE").rstrip("/")
TOKEN_OVERRIDE = _env("ACCESS_TOKEN")
TOKEN_URL = _env(
    "METADATA_TOKEN_URL",
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token")
UPSTREAM_TIMEOUT = _env_int("UPSTREAM_TIMEOUT", 600)

# F1：默认降级链。四条硬约束里「省钱」排在功能前面，所以只能往便宜的方向走。
DEFAULT_CHAIN = {
    "gemini-4-argon": ["gemini-4-carbon", "gemini-4-hydrogen", "gemini-3.8-flash"],
    "gemini-4-carbon": ["gemini-4-hydrogen", "gemini-3.8-flash"],
    "gemini-4-neon": ["gemini-4-hydrogen", "gemini-3.8-flash"],
    "gemini-4-hydrogen": ["gemini-3.8-flash"],
    "gemini-3.8-flash": [],
    "gemini-3.5-flash": [],
}
# 成本档位：取「输出价 USD / 百万 token」，用来判断「换型号是不是更贵」。
# 链条两端档位相等（argon 与 carbon 现在同价）是允许的，变小或相等都放行。
DEFAULT_COST_RANK = {
    "gemini-4-argon": 20.0,
    "gemini-4-carbon": 20.0,
    "gemini-4-neon": 15.0,
    "gemini-4-hydrogen": 7.5,
    "gemini-3.8-flash": 3.75,
    "gemini-3.5-flash": 3.75,
}
DEFAULT_PRICES = {
    # 每百万 token 的美元价，取 2026-12-05 多个价格页的一致口径：
    #   Argon / Carbon 2026-12-01 起 $4 / $20（之前的 $2/$10 导入价已到期）
    #   Neon $3 / $15（无导入价），Hydrogen $1.50 / $7.50（无导入价）
    #   3.8 Flash 至 2026-12-31 $0.75 / $3.75，2027-01-01 起 $1.50 / $7.50
    # 3.5 Flash 已从官方价格页撤下且各站口径不一，故意留空 → 日志记 n/a
    "gemini-4-argon": {"input": 4.0, "output": 20.0},
    "gemini-4-carbon": {"input": 4.0, "output": 20.0},
    "gemini-4-neon": {"input": 3.0, "output": 15.0},
    "gemini-4-hydrogen": {"input": 1.5, "output": 7.5},
    "gemini-3.8-flash": {"input": 0.75, "output": 3.75},
}

STREAM_USAGE = _env("STREAM_USAGE", "1") not in ("0", "false", "False", "no")
DAILY_BUDGET_USD = _env_float("DAILY_BUDGET_USD", 0.0)
RECENT_MAX = 200

# F2：只有请求显式带前缀时才会走这些 provider，默认行为与旧版完全一致。
PROVIDERS = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
}
VERTEX_PREFIXES = ("vertex_ai/", "vertex/", "gemini/", "google/")


def _parse_chain(spec: str) -> dict:
    out = {}
    for part in spec.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError("片段 %r 缺少 =，正确写法 argon=carbon>hydrogen" % part)
        src, rest = part.split("=", 1)
        out[src.strip()] = [t.strip() for t in re.split(r"-?>", rest) if t.strip()]
    return out


_chain_error = ""
if _env("FALLBACK_CHAIN"):
    try:
        CHAIN = _parse_chain(_env("FALLBACK_CHAIN"))
    except ValueError as exc:
        CHAIN = dict(DEFAULT_CHAIN)
        _chain_error = "FALLBACK_CHAIN 解析失败（已退回默认链）：%s" % exc
else:
    CHAIN = dict(DEFAULT_CHAIN)

_rank_override, _rank_error = _load_json_env("MODEL_COST_RANK", "MODEL_COST_RANK_FILE")
COST_RANK = dict(DEFAULT_COST_RANK)
for _k, _v in _rank_override.items():
    try:
        COST_RANK[_k] = float(_v)
    except (TypeError, ValueError):
        _rank_error = "MODEL_COST_RANK 里 %s 不是数字：%r" % (_k, _v)

_price_override, _price_error = _load_json_env("PRICE_TABLE", "PRICE_TABLE_FILE")
PRICES = {k: dict(v) for k, v in DEFAULT_PRICES.items()}
for _k, _v in _price_override.items():
    if isinstance(_v, dict):
        PRICES[_k] = {"input": _v.get("input"), "output": _v.get("output")}

CONFIG_ERRORS = [e for e in (_chain_error, _rank_error, _price_error) if e]


# ============================================================ 日志 / token

def log(msg: str) -> None:
    sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def _fetch_token() -> tuple[str, float]:
    req = urllib.request.Request(TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["access_token"], float(data.get("expires_in", 3600))


_tok = {"value": "", "exp": 0.0}
_tok_lock = threading.Lock()


def access_token(force: bool = False) -> str:
    """取服务账号 access token。提前 2 分钟刷新，避免边界过期。"""
    if TOKEN_OVERRIDE:
        return TOKEN_OVERRIDE
    with _tok_lock:
        now = time.time()
        if force or not _tok["value"] or now >= _tok["exp"] - 120:
            value, ttl = _fetch_token()
            _tok["value"] = value
            _tok["exp"] = now + ttl
            log("token 已刷新，有效期 %ds" % int(ttl))
        return _tok["value"]


# ============================================================ 主机名 / 型号

def vertex_host(loc: str) -> str:
    """global -> aiplatform.googleapis.com
    us / eu  -> aiplatform.us.rep.googleapis.com（多区域代表端点，主机名不同）
    其余单区 -> {region}-aiplatform.googleapis.com"""
    if loc == "global":
        return "aiplatform.googleapis.com"
    if loc in ("us", "eu"):
        return "aiplatform.%s.rep.googleapis.com" % loc
    return "%s-aiplatform.googleapis.com" % loc


def vertex_base(loc: str) -> str:
    if BASE_OVERRIDE:
        return BASE_OVERRIDE
    return "https://%s/v1/projects/%s/locations/%s/endpoints/openapi" % (
        vertex_host(loc), PROJECT, loc)


def bare_model(name: str) -> str:
    n = (name or "").strip()
    low = n.lower()
    for prefix in VERTEX_PREFIXES:
        if low.startswith(prefix):
            return n[len(prefix):]
    if "/" in n:                       # 非 Vertex 的 provider 前缀
        return n.split("/", 1)[1]
    return n


def upstream_model(name: str) -> str:
    """客户端可能填 google/... / vertex_ai/...，统一成上游要的 google/xxx。
    不校验型号：新 ID 原样透传，上游认不认由 Vertex 决定。"""
    n = bare_model(name)
    return "google/" + n if n else n


def resolve_route(name: str) -> tuple[str, str, str | None]:
    """返回 (provider, 不带前缀的型号, 错误说明)。"""
    n = (name or "").strip()
    if not n:
        return "", "", "缺少 model 字段"
    low = n.lower()
    for prefix in VERTEX_PREFIXES:
        if low.startswith(prefix):
            rest = n[len(prefix):].strip()
            return ("vertex", rest, None) if rest else ("", "", "model 字段只有前缀")
    if "/" in n:
        head, rest = n.split("/", 1)
        head = head.lower()
        if head not in PROVIDERS:
            known = "、".join(["google/"] + ["%s/" % p for p in PROVIDERS])
            return "", "", ("未知的 provider 前缀 %r。可用：%s（不带前缀则默认走 Vertex）"
                            % (head + "/", known))
        rest = rest.strip()
        if not rest:
            return "", "", "model 字段只有前缀 %s/" % head
        return head, rest, None
    return "vertex", n, None


def sanitize(payload: dict) -> dict:
    """gemini-4-* 已移除 temperature/top_p/top_k，传了会被上游拒。
    这几个参数在新模型上本来就不起作用，剥掉比让客户端改配置省事。"""
    model = str(payload.get("model", ""))
    if not (model.startswith("google/gemini-4") or model.startswith("gemini-4")):
        return payload
    dropped = [k for k in DROP_PARAMS if k in payload]
    for k in dropped:
        payload.pop(k, None)
    if dropped:
        log("%s 不支持 %s，已剥离" % (model, ",".join(dropped)))
    return payload


def build_body(payload: dict, provider: str, model: str) -> bytes:
    """按目标型号重打包：Vertex 加 google/ 前缀，其他 provider 用裸名。"""
    body = dict(payload)
    if provider == "vertex":
        body["model"] = upstream_model(model)
        body = sanitize(body)
    else:
        body["model"] = model
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def chain_models(bare: str) -> list:
    """返回 [请求的型号] + 降级链。链里只放裸名。"""
    out = [bare]
    for target in CHAIN.get(bare, []):
        t = bare_model(target)
        if t and t not in out:
            out.append(t)
    return out


def chain_problems(chain: dict | None = None, ranks: dict | None = None) -> list:
    """启动校验：链条只许往便宜走。反向（flash -> argon）必须拒绝启动，
    否则一次静默升档就烧掉赠金。"""
    chain = CHAIN if chain is None else chain
    ranks = COST_RANK if ranks is None else ranks
    problems = []
    for src, targets in chain.items():
        prev = ranks.get(bare_model(src))
        if prev is None:
            problems.append("链条起点 %s 没有成本档位，无法校验单调性；"
                            "请在 MODEL_COST_RANK 里补一个数字" % src)
            continue
        seen = {bare_model(src)}
        for raw in targets:
            t = bare_model(raw)
            if t in seen:
                problems.append("链条 %s 重复出现 %s（回环会让 fallback 死循环）" % (src, t))
                continue
            seen.add(t)
            rank = ranks.get(t)
            if rank is None:
                problems.append("链条 %s -> %s：目标型号没有成本档位，无法保证成本不上升"
                                % (src, t))
                continue
            if rank > prev:
                problems.append("链条 %s -> %s 会让成本上升（档位 %.0f -> %.0f），按硬约束拒绝启动"
                                % (src, t, prev, rank))
            prev = rank
    return problems


# ============================================================ 费用

def cost(model: str, prompt: int, completion: int) -> float | None:
    """纯函数：给了单价和 token 数就必须返回定值；没有单价返回 None（记 n/a，不算 0）。"""
    price = PRICES.get(bare_model(model))
    if not isinstance(price, dict):
        return None
    try:
        p_in = float(price["input"])
        p_out = float(price["output"])
    except (KeyError, TypeError, ValueError):
        return None
    return round(prompt / 1_000_000.0 * p_in + completion / 1_000_000.0 * p_out, 8)


def usage_of(obj) -> dict | None:
    if not isinstance(obj, dict):
        return None
    u = obj.get("usage")
    if not isinstance(u, dict):
        return None
    p = u.get("prompt_tokens")
    c = u.get("completion_tokens")
    if p is None and c is None:
        return None
    try:
        p = int(p or 0)
        c = int(c or 0)
        total = int(u.get("total_tokens") or (p + c))
    except (TypeError, ValueError):      # 上游给了非数字，就当没有 usage
        return None
    return {"prompt": p, "completion": c, "total": total}


# ============================================================ 统计 / 预算

STATE = {
    "day": "",
    "requests": 0,
    "ok": 0,
    "failed": 0,
    "prompt": 0,
    "completion": 0,
    "cost": 0.0,
    "cost_unknown": 0,
    "budget_hits": 0,
    "by_model": {},
    "recent": deque(maxlen=RECENT_MAX),
    "start": time.time(),
}
CALLS = {"stream_usage": STREAM_USAGE}
_state_lock = threading.Lock()


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _roll_locked() -> None:
    today = _today()
    if STATE["day"] == today:
        return
    STATE["day"] = today
    for k in ("requests", "ok", "failed", "prompt", "completion", "cost_unknown", "budget_hits"):
        STATE[k] = 0
    STATE["cost"] = 0.0
    STATE["by_model"] = {}


def budget_block() -> dict | None:
    """超过日预算就返回 402 体；调用方必须在向 upstream 发请求之前问一次。
    昂贵的是 token，不是 CPU——先问再发，省掉一次注定被丢弃的调用。"""
    if DAILY_BUDGET_USD <= 0:
        return None
    with _state_lock:
        _roll_locked()
        spent = STATE["cost"]
        if spent < DAILY_BUDGET_USD:
            return None
        STATE["budget_hits"] += 1
    return {"error": {
        "message": "今日预算已用完（已花 %.4f USD / 上限 %.4f USD）。"
                   "明天 UTC 零点自动重置，或调高 DAILY_BUDGET_USD。" % (spent, DAILY_BUDGET_USD),
        "type": "budget_exceeded",
        "code": 402,
        "spent_usd": round(spent, 6),
        "limit_usd": DAILY_BUDGET_USD,
    }}


def record(entry: dict, cost_usd: float | None) -> dict:
    """一发请求一条结构化日志。进程内只做当日累计（管理页用），聚合交给 Cloud Logging。"""
    entry = dict(entry)
    entry.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    # 必须是 JSON null，不能是字符串 "n/a"：前端 money() 拿到 "n/a" 会 Number() 成 NaN，
    # 管理页就会显示 $NaN（已出现过一次）。
    entry["cost_usd"] = None if cost_usd is None else round(cost_usd, 8)
    prompt = int(entry.get("prompt") or 0)
    completion = int(entry.get("completion") or 0)
    status = int(entry.get("status") or 0)
    used = entry.get("model_used") or "?"
    with _state_lock:
        _roll_locked()
        STATE["requests"] += 1
        if 200 <= status < 300:
            STATE["ok"] += 1
        else:
            STATE["failed"] += 1
        STATE["prompt"] += prompt
        STATE["completion"] += completion
        if cost_usd is None:
            # 只有「成功但拿不到 usage / 单价」才算无单价。失败请求本来就没有 token，
            # 混进这个计数会让「2 条无单价」看起来像价格表缺项。
            if 200 <= status < 300:
                STATE["cost_unknown"] += 1
        else:
            STATE["cost"] += cost_usd
        bucket = STATE["by_model"].setdefault(
            used, {"requests": 0, "prompt": 0, "completion": 0, "cost": 0.0})
        bucket["requests"] += 1
        bucket["prompt"] += prompt
        bucket["completion"] += completion
        if cost_usd:
            bucket["cost"] = round(bucket["cost"] + cost_usd, 8)
        STATE["recent"].appendleft(entry)
    sys.stderr.write(json.dumps(entry, ensure_ascii=False) + "\n")
    sys.stderr.flush()
    return entry


def summary() -> dict:
    with _state_lock:
        _roll_locked()
        spent = STATE["cost"]
        payload = {
            "day": STATE["day"],
            "requests": STATE["requests"],
            "ok": STATE["ok"],
            "failed": STATE["failed"],
            "prompt_tokens": STATE["prompt"],
            "completion_tokens": STATE["completion"],
            "cost_usd": round(spent, 6),
            "cost_unknown": STATE["cost_unknown"],
            "budget_hits": STATE["budget_hits"],
            "by_model": {k: dict(v) for k, v in sorted(STATE["by_model"].items())},
            "uptime_s": int(time.time() - STATE["start"]),
        }
    payload.update({
        "budget": {
            "enabled": DAILY_BUDGET_USD > 0,
            "limit_usd": DAILY_BUDGET_USD,
            "spent_usd": round(spent, 6),
            "remaining_usd": (round(max(0.0, DAILY_BUDGET_USD - spent), 6)
                              if DAILY_BUDGET_USD > 0 else None),
        },
        "chain": {k: list(v) for k, v in CHAIN.items()},
        "endpoints": ENDPOINTS,
        "location": LOCATION,
        "models": MODELS,
        "providers": {p: bool(_env(key_env)) for p, (_b, key_env) in PROVIDERS.items()},
        "stream_usage": CALLS["stream_usage"],
        "version": VERSION,
    })
    return payload


def recent(limit: int = 50) -> list:
    with _state_lock:
        _roll_locked()
        items = list(STATE["recent"])
    return items[:max(1, min(limit, RECENT_MAX))]


# ============================================================ 上游转发

def _errbody(message: str, etype: str, code: int) -> bytes:
    return json.dumps({"error": {"message": message, "type": etype, "code": code}},
                      ensure_ascii=False).encode("utf-8")


def upstream_message(data: bytes, limit: int = 240) -> str:
    """从上游错误体里抽出能直接读懂的那句话。

    上游 403 的原文形如 {"error":{"code":403,"message":"Permission
    'aiplatform.endpoints.predict' denied on resource ...","status":"PERMISSION_DENIED"}}。
    只回给客户端状态码、不记原文时，管理页只能显示一个 403，看不出是缺 IAM、
    API 没启用，还是端点没铺这个型号。这个函数把 message 抽出来压成一行。
    """
    text = ""
    try:
        obj = json.loads((data or b"").decode("utf-8", "replace"))
    except Exception:
        obj = None
    if isinstance(obj, dict):
        err = obj.get("error")
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("status") or "")
        elif isinstance(err, str):
            text = err
        if not text:
            text = str(obj.get("message") or "")
    if not text:
        text = (data or b"").decode("utf-8", "replace")
    return " ".join(str(text).split())[:limit]


def retryable_failure(code: int, data: bytes) -> bool:
    """哪些失败值得换型号再试一次：容量类、上游抖动、以及「这个型号不在」。"""
    if code == 429 or code >= 500:
        return True
    if code in (400, 404):
        low = (data or b"").lower()
        for marker in (b"not found", b"not_found", b"does not exist",
                       b"unsupported model", b"unknown model", b"not supported"):
            if marker in low:
                return True
    return False


def forward_vertex(body: bytes):
    """返回 (响应对象, 失败元组, 实际端点)。只管「同一型号换端点」，不换型号。"""
    last = None
    last_loc = ENDPOINTS[-1]
    for rnd in range(RETRY_ROUNDS):
        for loc in ENDPOINTS:
            last_loc = loc
            url = vertex_base(loc) + "/chat/completions"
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
                    return resp, None, loc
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
                    return None, (exc.code, data), loc      # 400 / 404：换端点也没用
                except Exception as exc:                   # 网络层失败，同样换端点
                    msg = "上游不可达（%s）：%s: %s" % (loc, type(exc).__name__, exc)
                    log(msg)
                    last = (502, _errbody(msg, "upstream_error", 502))
                    break
        if rnd + 1 < RETRY_ROUNDS:
            wait = BACKOFF[min(rnd, len(BACKOFF) - 1)] + random.uniform(0, 0.5)
            log("所有端点都没容量，%.1fs 后再来一轮" % wait)
            time.sleep(wait)
    return None, last, last_loc


def forward_external(body: bytes, provider: str):
    """非 Vertex 的 provider：单发不重试（重试策略各不相同，别在这里猜）。"""
    base, key_env = PROVIDERS[provider]
    key = _env(key_env)
    if not key:
        msg = ("provider %s 未配置 %s。把 key 写进 Secret 并挂到环境变量后重启服务；"
               "默认只有 Vertex 可用。" % (provider, key_env))
        return None, (400, _errbody(msg, "provider_not_configured", 400)), base
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if provider == "anthropic":         # 兼容层既要 Bearer 也认 x-api-key
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
    req = urllib.request.Request(base + "/chat/completions", data=body,
                                 method="POST", headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT), None, base
    except urllib.error.HTTPError as exc:
        return None, (exc.code, exc.read()), base
    except Exception as exc:
        msg = "%s 上游不可达：%s: %s" % (provider, type(exc).__name__, exc)
        log(msg)
        return None, (502, _errbody(msg, "upstream_error", 502)), base


# ============================================================ 管理页

ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>vertex-proxy</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 16px 14px 40px; background: #14161a; color: #e6e3dc;
         font: 15px/1.55 -apple-system, "Segoe UI", "Noto Sans SC", sans-serif; }
  h1 { font-size: 16px; font-weight: 600; letter-spacing: .04em; margin: 0 0 2px; }
  .sub { color: #7b8189; font-size: 12px; margin-bottom: 18px; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 18px; }
  .card { background: #1b1e23; border: 1px solid #272b32; border-radius: 10px; padding: 12px 13px; }
  .k { color: #7b8189; font-size: 11px; letter-spacing: .08em; text-transform: uppercase; }
  .v { font-size: 21px; font-weight: 600; margin-top: 4px;
       font-variant-numeric: tabular-nums; font-feature-settings: "tnum"; }
  .v small { font-size: 12px; font-weight: 400; color: #7b8189; margin-left: 3px; }
  h2 { font-size: 12px; letter-spacing: .08em; text-transform: uppercase; color: #7b8189;
       font-weight: 600; margin: 22px 0 8px; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th { text-align: left; font-weight: 500; color: #7b8189; padding: 5px 6px;
       border-bottom: 1px solid #272b32; white-space: nowrap; }
  td { padding: 6px; border-bottom: 1px solid #1f2228; font-variant-numeric: tabular-nums; }
  td.mono, .mono { font-family: ui-monospace, "SF Mono", Consolas, monospace; font-size: 12px; }
  .ok { color: #6fbf8b; } .bad { color: #e0705f; } .dim { color: #7b8189; }
  .scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip { background: #1b1e23; border: 1px solid #272b32; border-radius: 999px;
          padding: 3px 9px; font-size: 12px; }
  .foot { margin-top: 26px; color: #5d636b; font-size: 11px; }
  .login { background: #1b1e23; border: 1px solid #272b32; border-radius: 10px; padding: 16px; }
  input[type=password] { width: 100%; padding: 10px; border-radius: 8px; border: 1px solid #30353d;
          background: #14161a; color: #e6e3dc; font-size: 15px; margin: 10px 0; }
  button { width: 100%; padding: 10px; border-radius: 8px; border: 0; background: #2f5fd0;
          color: #fff; font-size: 15px; font-weight: 500; }
</style>
</head>
<body>
<h1>vertex-proxy</h1>
<div class="sub" id="sub">读取中…</div>

<div id="login" class="login" hidden>
  <div class="k">管理员密钥</div>
  <input id="key" type="password" autocomplete="current-password" placeholder="ADMIN_KEY">
  <button onclick="save()">进入</button>
</div>

<div id="main" hidden>
  <div class="grid">
    <div class="card"><div class="k">今日请求</div><div class="v" id="req">–</div></div>
    <div class="card"><div class="k">今日花费</div><div class="v" id="cost">–</div></div>
    <div class="card"><div class="k">预算剩余</div><div class="v" id="left">–</div></div>
    <div class="card"><div class="k">今日 tokens</div><div class="v" id="tok">–</div></div>
  </div>

  <h2>按型号</h2>
  <div class="scroll"><table id="models"><thead><tr>
    <th>型号</th><th>次数</th><th>入</th><th>出</th><th>花费</th>
  </tr></thead><tbody></tbody></table></div>

  <h2>fallback 链</h2>
  <div class="chips" id="chain"></div>

  <h2>端点 / provider</h2>
  <div class="chips" id="eps"></div>

  <h2>最近请求</h2>
  <div class="scroll"><table id="recent"><thead><tr>
    <th>时间</th><th>型号</th><th>状态</th><th>入/出</th><th>耗时</th><th>花费</th>
  </tr></thead><tbody></tbody></table></div>

  <div class="foot" id="foot"></div>
</div>

<script>
let KEY = new URLSearchParams(location.search).get("key") || sessionStorage.getItem("k") || "";
if (KEY) { sessionStorage.setItem("k", KEY); history.replaceState(null, "", location.pathname); }

const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const money = v => (v == null || !isFinite(Number(v))) ? "n/a"
  : "$" + Number(v).toFixed(Number(v) < 0.01 ? 4 : 2);
const num = v => Number(v || 0).toLocaleString("zh-CN");

async function api(path) {
  const r = await fetch(path, { headers: { "x-api-key": KEY } });
  if (r.status === 401) { sessionStorage.removeItem("k"); KEY = ""; throw new Error("401"); }
  if (!r.ok) throw new Error(String(r.status));
  return r.json();
}

function save() {
  KEY = document.getElementById("key").value.trim();
  sessionStorage.setItem("k", KEY);
  load();
}

async function load() {
  if (!KEY) { document.getElementById("login").hidden = false; document.getElementById("main").hidden = true;
              document.getElementById("sub").textContent = "需要 ADMIN_KEY"; return; }
  try {
    const s = await api("/admin/api/summary");
    const rows = await api("/admin/api/recent?limit=40");
    document.getElementById("login").hidden = true;
    document.getElementById("main").hidden = false;
    document.getElementById("sub").textContent =
      s.day + " · v" + s.version + " · " + s.location + " · 已运行 " + s.uptime_s + "s";
    document.getElementById("req").innerHTML = num(s.requests) +
      '<small>' + s.ok + " 成功 / " + s.failed + " 失败</small>";
    document.getElementById("cost").innerHTML = money(s.cost_usd) +
      (s.cost_unknown ? '<small>' + s.cost_unknown + " 条无单价</small>" : "");
    document.getElementById("left").innerHTML = s.budget.enabled
      ? money(s.budget.remaining_usd) + '<small>/ ' + money(s.budget.limit_usd) + "</small>"
      : '<span class="dim" style="font-size:15px">未启用</span>';
    document.getElementById("tok").innerHTML = num(s.prompt_tokens + s.completion_tokens) +
      '<small>' + num(s.prompt_tokens) + " 入 / " + num(s.completion_tokens) + " 出</small>";

    const mb = document.querySelector("#models tbody");
    const keys = Object.keys(s.by_model);
    mb.innerHTML = keys.length ? keys.map(k => {
      const m = s.by_model[k];
      return "<tr><td class='mono'>" + esc(k) + "</td><td>" + num(m.requests) +
        "</td><td>" + num(m.prompt) + "</td><td>" + num(m.completion) +
        "</td><td>" + money(m.cost) + "</td></tr>";
    }).join("") : "<tr><td colspan=5 class='dim'>今天还没有请求</td></tr>";

    document.getElementById("chain").innerHTML = Object.entries(s.chain)
      .map(([k, v]) => '<span class="chip mono">' + esc(k) + (v.length ? " → " + v.map(esc).join(" → ") : " →（链尾）") + "</span>")
      .join("");
    const eps = s.endpoints.map((e, i) => '<span class="chip mono">' + (i ? "" : "主 ") + esc(e) + "</span>");
    for (const [p, on] of Object.entries(s.providers))
      eps.push('<span class="chip mono ' + (on ? "ok" : "dim") + '">' + p + (on ? " 已配 key" : " 未配 key") + "</span>");
    document.getElementById("eps").innerHTML = eps.join("");

    const rb = document.querySelector("#recent tbody");
    rb.innerHTML = rows.length ? rows.map(r => {
      const st = Number(r.status || 0);
      return "<tr><td class='mono dim'>" + esc((r.ts || "").slice(11, 19)) + "</td><td class='mono'>" +
        esc(r.model_used) + (r.fallback_from ? " <span class='dim'>↩</span>" : "") +
        "</td><td class='" + (st < 300 ? "ok" : "bad") + "'>" + st +
        (r.upstream_error ? "<div class='dim' style='max-width:280px;white-space:normal;font-size:11px;line-height:1.35;margin-top:2px'>" + esc(r.upstream_error) + "</div>" : "") +
        "</td><td>" + num(r.prompt) + "/" + num(r.completion) +
        "</td><td>" + (r.latency_ms || 0) + "ms</td><td>" + money(r.cost_usd) + "</td></tr>";
    }).join("") : "<tr><td colspan=6 class='dim'>暂无记录</td></tr>";

    document.getElementById("foot").textContent =
      "数据只在本进程内存里，重启即清；要长期留档请看 Cloud Logging 的 chat 日志。";
  } catch (e) {
    document.getElementById("main").hidden = true;
    document.getElementById("login").hidden = false;
    document.getElementById("sub").textContent = "密钥无效或服务异常（" + e.message + "）";
  }
}
load();
setInterval(load, 15000);
</script>
</body>
</html>
"""


# ============================================================ HTTP 处理

class Handler(BaseHTTPRequestHandler):
    server_version = "vertex-proxy/" + VERSION
    protocol_version = "HTTP/1.1"

    # ---------- 基础工具 ----------

    def log_message(self, fmt, *args):
        # 管理页的 key 走 query 传进来，访问日志必须把它抹掉
        line = fmt % args
        if "?" in line:
            line = line.split("?", 1)[0] + "?<redacted>"
        sys.stderr.write("[http] %s\n" % line)

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, x-api-key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Expose-Headers",
                         "x-model-used, x-upstream-endpoint, x-cost-usd")

    def _send_bytes(self, code: int, body: bytes, headers: dict | None = None) -> None:
        headers = headers or {}
        self.send_response(code)
        self.send_header("Content-Type", headers.get("Content-Type",
                                                     "application/json; charset=utf-8"))
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            if key.lower() == "content-type" or not value:
                continue
            self.send_header(key, value)
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict, headers: dict | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, body, headers)

    def _html(self, code: int, text: str) -> None:
        self._send_bytes(code, text.encode("utf-8"),
                         {"Content-Type": "text/html; charset=utf-8"})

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

    def _admin_token(self) -> str:
        header = self.headers.get("Authorization", "") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            token = (self.headers.get("x-api-key", "") or "").strip()
        if not token and "?" in self.path:
            query = urllib.parse.parse_qs(self.path.split("?", 1)[1])
            token = (query.get("key") or [""])[0]
        return token

    def _admin_gate(self) -> bool:
        """True 表示已放行；否则已经写好响应，调用方直接 return。"""
        if not ADMIN_KEY:
            self._json(503, {"error": {
                "message": "未配置 ADMIN_KEY，管理页已关闭。"
                           "创建 Secret 并挂到环境变量 ADMIN_KEY 后重启服务。",
                "type": "admin_disabled", "code": 503}})
            return False
        token = self._admin_token()
        if not token or not hmac.compare_digest(token, ADMIN_KEY):
            self._err(401, "管理页需要 ADMIN_KEY。header 用 x-api-key，或 URL 加 ?key=",
                      "authentication_error")
            return False
        return True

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
            self._json(200, {"status": "ok", "location": LOCATION, "endpoints": ENDPOINTS,
                             "fallback_chain": CHAIN, "budget_usd": DAILY_BUDGET_USD,
                             "version": VERSION})
            return
        if path in ("", "/"):
            self._json(200, {
                "service": "vertex-proxy",
                "version": VERSION,
                "note": "OpenAI 兼容入口在 /v1，健康检查在 /healthz，管理页在 /admin",
                "models": MODELS,
            })
            return
        if path == "/v1/models":
            self._json(200, {"object": "list", "data": [model_entry(m) for m in MODELS]})
            return
        if path.startswith("/v1/models/"):
            mid = self.path.split("?")[0][len("/v1/models/"):]
            _, bare, err = resolve_route(mid)
            self._json(200, model_entry(bare if not err else mid))
            return
        if path == "/admin":
            if not self._admin_gate():
                return
            self._html(200, ADMIN_HTML)
            return
        if path == "/admin/api/summary":
            if not self._admin_gate():
                return
            self._json(200, summary())
            return
        if path == "/admin/api/recent":
            if not self._admin_gate():
                return
            limit = 50
            if "?" in self.path:
                query = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                try:
                    limit = int((query.get("limit") or ["50"])[0])
                except ValueError:
                    limit = 50
            self._json(200, recent(limit))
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

    # ---------- 主流程 ----------

    def _chat(self):
        if not self._authorized():
            self._err(401, "API key 无效。请求头需要 Authorization: Bearer <key>",
                      "authentication_error")
            return

        payload = self._read_json()
        if payload is None:
            self._err(400, "请求体不是合法 JSON")
            return
        if not isinstance(payload, dict):
            self._err(400, "请求体必须是 JSON 对象")
            return

        raw_model = str(payload.get("model", "") or "")
        provider, bare, route_err = resolve_route(raw_model)
        if route_err:
            self._err(400, route_err)
            return

        blocked = budget_block()
        if blocked is not None:
            log("预算已到上限，拒绝 %s（未向上游发请求）" % raw_model)
            self._json(402, blocked)
            return

        stream = bool(payload.get("stream"))
        if (stream and CALLS["stream_usage"] and provider == "vertex"
                and "stream_options" not in payload):
            # 标准 OpenAI 客户端的流式响应默认不带 usage；这里主动要一份。
            # 上游若不认这个字段，下面会自动退一步并记下来，不会一直撞。
            payload["stream_options"] = {"include_usage": True}

        chain = chain_models(bare) if provider == "vertex" else [bare]
        started = time.time()
        resp = failure = endpoint = None
        used = bare
        idx = 0
        while idx < len(chain):
            candidate = chain[idx]
            body = build_body(payload, provider, candidate)
            if provider == "vertex":
                resp, failure, endpoint = forward_vertex(body)
            else:
                resp, failure, endpoint = forward_external(body, provider)
            if resp is not None:
                used = candidate
                break
            code, data = failure or (502, b"")
            if code == 400 and b"stream_options" in (data or b"") and "stream_options" in payload:
                payload.pop("stream_options", None)
                CALLS["stream_usage"] = False
                log("上游不认识 stream_options，停用用量回传并重发（本次不换型号）")
                continue     # 同型号重来一次，不加索引
            if idx + 1 < len(chain) and retryable_failure(code, data):
                log("型号 %s 在所有端点失败（%d），fallback 到 %s"
                    % (candidate, code, chain[idx + 1]))
                idx += 1
                continue
            break

        if resp is None:
            used = chain[min(idx, len(chain) - 1)]     # 失败也要记下最后试的是哪个
            code, data = failure or (502, _errbody("上游无任何响应", "upstream_error", 502))
            why = upstream_message(data)
            self._send_bytes(code, data)
            record({"event": "chat", "provider": provider, "model_requested": raw_model,
                    "model_used": used, "fallback_from": raw_model if used != bare else None,
                    "endpoint": endpoint, "status": code,
                    "upstream_error": why or None,
                    "latency_ms": int((time.time() - started) * 1000)}, None)
            log("POST chat %s -> %d（fail）%s"
                % (raw_model, code, ("：%s" % why) if why else ""))
            return

        meta = {
            "event": "chat",
            "provider": provider,
            "model_requested": raw_model,
            "model_used": used,
            "fallback_from": raw_model if used != bare else None,
            "endpoint": endpoint,
            "latency_ms": int((time.time() - started) * 1000),
        }
        if stream:
            self._relay_stream(resp, bare, used, meta)
        else:
            self._relay_json(resp, used, meta)

    # ---------- 回写 ----------

    def _relay_json(self, resp, used: str, meta: dict) -> None:
        try:
            data = resp.read()
        finally:
            resp.close()
        ctype = (resp.headers.get("Content-Type", "application/json")
                 if hasattr(resp.headers, "get") else "application/json")
        hover = None
        out = data
        try:
            obj = json.loads(data.decode("utf-8"))
        except Exception:
            obj = None
        if isinstance(obj, dict):
            hover = usage_of(obj)
            if obj.get("model") != used:      # 客户端得看得见实际用的是哪个型号
                obj["model"] = used
                out = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        spent = cost(used, hover["prompt"], hover["completion"]) if hover else None
        headers = {
            "Content-Type": ctype or "application/json",
            "x-model-used": used,
            "x-upstream-endpoint": str(meta.get("endpoint") or ""),
            "x-cost-usd": "n/a" if spent is None else "%.6f" % spent,
        }
        self._send_bytes(resp.status, out, headers)
        meta.update({
            "status": resp.status,
            "prompt": hover["prompt"] if hover else None,
            "completion": hover["completion"] if hover else None,
            "total": hover["total"] if hover else None,
        })
        record(meta, spent)
        log("POST chat %s -> %s %d (%.1fs) cost=%s"
            % (meta.get("model_requested"), used, resp.status,
               meta["latency_ms"] / 1000.0, "n/a" if spent is None else "%.4f" % spent))

    def _relay_stream(self, resp, requested: str, used: str, meta: dict) -> None:
        self.send_response(resp.status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("x-model-used", used)
        self.send_header("x-upstream-endpoint", str(meta.get("endpoint") or ""))
        self._cors()
        self.end_headers()
        rewrite = used != requested
        old, new = requested.encode(), used.encode()
        hover = None
        written = 0
        try:
            while True:
                line = resp.readline()
                if not line:
                    break
                if rewrite and old in line:
                    line = line.replace(old, new)
                if line.startswith(b"data:"):
                    frag = line[5:].strip()
                    if frag and frag != b"[DONE]":
                        try:
                            hover = usage_of(json.loads(frag)) or hover
                        except Exception:
                            pass
                self.wfile.write(b"%x\r\n" % len(line) + line + b"\r\n")
                self.wfile.flush()
                if written == 0:
                    log("POST chat stream %s -> %s 首块 %.2fs"
                        % (meta.get("model_requested"), used, meta["latency_ms"] / 1000.0))
                written += len(line)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            log("客户端提前断开，流已中止")
        finally:
            resp.close()
        spent = cost(used, hover["prompt"], hover["completion"]) if hover else None
        meta.update({
            "status": resp.status,
            "prompt": hover["prompt"] if hover else None,
            "completion": hover["completion"] if hover else None,
            "total": hover["total"] if hover else None,
        })
        record(meta, spent)
        log("POST chat stream %s -> %s %d %dB cost=%s"
            % (meta.get("model_requested"), used, resp.status, written,
               "n/a" if spent is None else "%.4f" % spent))


class Server(ThreadingHTTPServer):
    """客户端断连是常态，不要把这类异常打成堆栈刷日志。"""

    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def model_entry(mid: str) -> dict:
    return {"id": mid, "object": "model", "created": 0, "owned_by": "google"}


# ============================================================ 启动

def startup_problems() -> list:
    problems = list(CONFIG_ERRORS)
    if not PROJECT:
        problems.append("缺少 VERTEX_PROJECT，退出")
    if not PROXY_KEY:
        problems.append("缺少 PROXY_API_KEY，拒绝以无鉴权方式启动")
    if DAILY_BUDGET_USD < 0:
        problems.append("DAILY_BUDGET_USD 不能为负：%s" % DAILY_BUDGET_USD)
    problems.extend(chain_problems())
    return problems


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    problems = startup_problems()
    if "--check" in argv:
        for p in problems:
            log("配置问题：%s" % p)
        log("配置自检%s（链 %d 条 / 价格表 %d 个型号 / 预算 %s）"
            % ("未通过" if problems else "通过", len(CHAIN), len(PRICES),
               "关闭" if DAILY_BUDGET_USD <= 0 else "%.2f USD/日" % DAILY_BUDGET_USD))
        return 2 if problems else 0
    if problems:
        for p in problems:
            log(p)
        return 2
    if not ADMIN_KEY:
        log("未配置 ADMIN_KEY，/admin 返回 503（管理页关闭）")
    if DAILY_BUDGET_USD > 0:
        unpriced = sorted({m for m in MODELS if cost(m, 0, 0) is None})
        if unpriced:
            log("警告：预算已启用，但这几个型号没有单价，它们的花费不计入预算：%s"
                % ",".join(unpriced))
    log("启动：project=%s location=%s port=%d models=%d 个 v%s" % (
        PROJECT, LOCATION, PORT, len(MODELS), VERSION))
    log("上游端点（按顺序轮换）：%s" % " -> ".join(ENDPOINTS))
    log("fallback 链：%s" % json.dumps(CHAIN, ensure_ascii=False))
    log("日预算：%s" % ("关闭" if DAILY_BUDGET_USD <= 0
                        else "%.2f USD（进程内计数，多实例会各算一份）" % DAILY_BUDGET_USD))
    log("首个端点完整 URL：%s" % vertex_base(ENDPOINTS[0]))
    httpd = Server(("0.0.0.0", PORT), Handler)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
