#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "fastapi>=0.104.0",
#     "uvicorn>=0.24.0",
#     "httpx[socks]>=0.25.0",
#     "requests>=2.31.0",
# ]
# ///
"""Local OpenAI/Responses/Anthropic compatible proxy for CodeBuddy.

High-performance async implementation with FastAPI + httpx.

Features:
- High concurrency: 1000+ concurrent requests
- Low memory footprint: ~5KB per request
- Robust timeout handling with async iterators

Usage with uv:
    uv run codebuddy_proxy.py
    uv run codebuddy_proxy.py --desensitize
    uv run codebuddy_proxy.py --host 0.0.0.0 --port 8787
"""

import argparse
import asyncio
import base64
import gzip
import hashlib
import hmac
import io
import json
import logging
import logging.handlers
import math
import os
import pathlib
import random
import re
import sys
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse, Response
import uvicorn
from dsml_parser import DSMLStreamBuffer, parse_all_tool_calls, remove_all_tool_call_markers

from codebuddy_client_demo import CodeBuddyClient, CodeBuddyError
from device_identity import session_id_header_value
from account_pool import (
    AccountPool,
    AccountPoolError,
    account_banned_message,
    fetch_credits_for_client,
    is_account_banned,
    is_rate_limit_error,
    is_session_revoked,
    revoked_session_message,
)

# 尝试导入高级功能模块（可选）
try:
    from desensitize import desensitize_body
    HAS_DESENSITIZE = True
except ImportError:
    HAS_DESENSITIZE = False
    def desensitize_body(body, **kwargs):
        return body

try:
    from responses_projection import project_responses_chat_body
    HAS_PROJECTION = True
except ImportError:
    HAS_PROJECTION = False
    def project_responses_chat_body(body):
        return body, {}

# 导入协议转换器
try:
    from responses_adapter import responses_request_to_chat, ResponsesStreamConverter
    HAS_RESPONSES_ADAPTER = True
except ImportError:
    HAS_RESPONSES_ADAPTER = False
    def responses_request_to_chat(body): 
        raise RuntimeError("responses_adapter not available - cannot convert /v1/responses requests")
    ResponsesStreamConverter = None

try:
    from anthropic_adapter import anthropic_to_chat, AnthropicStreamConverter
    HAS_ANTHROPIC_ADAPTER = True
except ImportError:
    HAS_ANTHROPIC_ADAPTER = False
    def anthropic_to_chat(body): 
        raise RuntimeError("anthropic_adapter not available - cannot convert /v1/messages requests")
    AnthropicStreamConverter = None

# x-device-token 提取器（P1：官方 IDE 指纹设备令牌）
try:
    from extract_device_token import (
        coerce_token_value as _coerce_token_value,
        find_device_token as _find_device_token,
    )
    HAS_DEVICE_TOKEN_EXTRACTOR = True
except ImportError:
    HAS_DEVICE_TOKEN_EXTRACTOR = False
    def _coerce_token_value(raw):
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    def _find_device_token(**kwargs):
        return None


# ============================================================================
# 日志配置
# ============================================================================

class _SafeTimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """多进程/外部日志清理并发时轮转可能遇到文件消失，轮转失败不应影响请求日志。"""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            pass


def setup_logging(log_dir: pathlib.Path, port: int | None = None) -> logging.Logger:
    """配置滚动日志：按天分片，保留30天；按端口分文件避免 CN/Globe 进程争抢同一文件。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / (f"proxy-{port}.log" if port else "proxy.log")
    
    logger = logging.getLogger("codebuddy_proxy")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    
    handler = _SafeTimedRotatingFileHandler(
        log_file, when='midnight', interval=1, backupCount=30, encoding='utf-8'
    )
    handler.suffix = "%Y-%m-%d"
    formatter = logging.Formatter(
        '%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    
    return logger


def now_s() -> int:
    return int(time.time())


# ============================================================================
# 全局状态管理
# ============================================================================

class ProxyState:
    """管理 proxy 的全局状态：认证、日志、配置。"""
    
    def __init__(
        self,
        client: CodeBuddyClient,
        mock_dir: pathlib.Path | None,
        log_file: pathlib.Path | None,
        enable_desensitize: bool = False,
        enable_optimize_context: bool = False,
        verbose_llm: bool = False,
        logger: logging.Logger | None = None,
        device_token: str | None = None,
        rate_qps: float = 0.0,
        rate_burst: int = 10,
        rate_jitter: float = 0.0,
        credit_burn_threshold: float = 0.3,
        breaker_enabled: bool = False,
        pool: AccountPool | None = None,
        accounts_file: pathlib.Path | None = None,
    ):
        self.client = client
        self.mock_dir = mock_dir
        self.log_file = log_file
        self.enable_desensitize = enable_desensitize
        self.enable_optimize_context = enable_optimize_context
        self.verbose_llm = verbose_llm
        self.logger = logger
        self.started_at = time.time()
        # 官方 IDE 设备指纹令牌（x-device-token）；None 表示不发送该头
        self.device_token = device_token
        # P2：全局限速器（默认关闭 = 0 QPS 不限速、无抖动）+ 熔断器（默认关闭）
        self.rate_limiter = RateLimiter(rate_qps=rate_qps, burst=rate_burst, jitter=rate_jitter)
        self.breaker = UpstreamCircuitBreaker()
        # 2026-12 起熔断默认关闭：上游 6004 限频是账号级而非全局，
        # 多账号池会按账号冷却轮换，不需要把整个网关挡在门外。
        self.breaker_enabled = bool(breaker_enabled)
        # 多账号池：真实运行用持久化账号文件；mock/测试模式用内存单账号池
        if pool is not None:
            self.pool = pool
        elif mock_dir is not None:
            self.pool = AccountPool.ephemeral(client)
        else:
            self.pool = AccountPool.for_client(
                client, accounts_file=accounts_file, device_token=device_token)
        # P2：消耗速率监控——滑动窗口（最近 10 分钟）(timestamp, 估算消耗)
        self.credit_burn_threshold = credit_burn_threshold
        self._usage_events: deque[tuple[float, float, float]] = deque()
        self._credits_total_remain: float | None = None  # 最近一次成功获取的剩余额度
        self._credits_cache: dict[str, Any] | None = None  # {"fetched_at": float, "payload": dict}
        # 云端模型列表缓存（/v3/config）：{"fetched_at": float, "models": list[dict]}
        self._cloud_models_cache: dict[str, Any] | None = None
        self._burn_warned = False
        self._burn_has_credits = False  # 窗口内是否出现过非零 credit 数据
        # 客户端会话键（body 轻量指纹）→ conversation_id，模拟 IDE 会话链路
        self._conversations: dict[str, str] = {}
        # conv_id → 上一轮上游响应 id（previous_response_id 会话延续）
        self._last_response_id: dict[str, str] = {}
        # conv_id → (traceid, 递增计数)：同会话复用 b3 traceid
        self._trace_ids: dict[str, tuple[str, int]] = {}

    def ensure_auth(self, *, open_browser: bool = False) -> None:
        """非交互式确保认证；请求路径绝不主动弹出浏览器登录。"""
        if self.mock_dir is None:
            self.client.ensure_authenticated(open_browser=open_browser)

    # P2 熔断器默认关闭（只保留观测 / 手动开关）。这些薄封装让请求路径
    # 统一经过 state，不必到处判断 breaker_enabled。
    def breaker_check(self, endpoint: str, model: str) -> tuple[bool, float]:
        if not self.breaker_enabled:
            return False, 0.0
        return self.breaker.check(endpoint, model)

    def breaker_trip(self, endpoint: str, model: str, reset_at: float | None = None,
                     reason: str = "") -> float:
        if not self.breaker_enabled:
            return 0.0
        return self.breaker.trip(endpoint, model, reset_at, reason=reason)

    def breaker_note_success(self, endpoint: str, model: str) -> None:
        if self.breaker_enabled:
            self.breaker.note_success(endpoint, model)

    def breaker_note_5xx(self, endpoint: str, model: str) -> tuple[bool, float]:
        if not self.breaker_enabled:
            return False, 0.0
        return self.breaker.note_5xx(endpoint, model)

    def acquire_account(self, conv_id: str, model: str,
                        exclude_ids: set[str] | None = None):
        """从多账号池选一个账号；失败时抛 HTTPException（结构化错误）。"""
        try:
            return self.pool.acquire(conv_id=conv_id, model=model, exclude_ids=exclude_ids)
        except AccountPoolError as exc:
            diagnostic("account_pool_reject", model=model, error_type=exc.error_type,
                       message=str(exc)[:200])
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error": {"message": str(exc), "type": exc.error_type, **exc.extra}},
            ) from exc

    @staticmethod
    def _content_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    if isinstance(block.get("text"), str):
                        parts.append(block["text"])
                    elif isinstance(block.get("content"), (str, list)):
                        parts.append(ProxyState._content_text(block["content"]))
            return "\n".join(parts)
        if isinstance(content, dict):
            return str(content.get("text") or content.get("content") or "")
        return str(content or "")

    @staticmethod
    def _conversation_fingerprint(body: dict[str, Any], *,
                                 raw_body: dict[str, Any] | None = None,
                                 session_key: str | None = None) -> str:
        """对请求做会话指纹。

        不能只用 system + model + tools 数量：Claude Code / Codex 等客户端所有
        独立会话都有相同的 system prompt 和工具集，那样会把不同对话合并成一个
        conv_id，导致账号粘性、previous_response_id 和 trace 跨会话串线。
        优先使用客户端显式会话标识；否则至少纳入首条 user 消息（对话历史中的
        第一条 user 在后续轮次保持不变），保证同一会话复用、不同会话隔离。
        """
        raw = raw_body if isinstance(raw_body, dict) else body
        # 优先从客户端原始请求提取：Responses 的上下文投影可能压缩/移除早期 user 消息，
        # 不能拿投影后的 messages 当会话指纹，否则同一会话跨轮次会变 conv_id。
        raw_messages = raw.get("messages") if isinstance(raw, dict) else None
        messages = raw_messages if isinstance(raw_messages, list) and raw_messages else (body.get("messages") or [])
        system_prefix = ""
        first_user = ""
        if isinstance(raw, dict) and isinstance(raw.get("instructions"), str):
            system_prefix = raw["instructions"][:200]
        elif isinstance(raw, dict) and isinstance(raw.get("system"), str):
            system_prefix = raw["system"][:200]
        elif isinstance(raw, dict) and isinstance(raw.get("system"), list):
            system_prefix = ProxyState._content_text(raw["system"])[:200]
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "system" and not system_prefix:
                system_prefix = ProxyState._content_text(msg.get("content", ""))[:200]
            elif role == "user" and not first_user:
                first_user = ProxyState._content_text(msg.get("content", ""))[:1000]
                break
        # Responses 原始请求字段叫 input（字符串或 message item 列表）
        if not first_user and isinstance(raw, dict) and "input" in raw:
            input_val = raw.get("input")
            if isinstance(input_val, str):
                first_user = input_val[:1000]
            elif isinstance(input_val, list):
                for item in input_val:
                    if not isinstance(item, dict):
                        continue
                    if item.get("role") == "user" or item.get("type") == "message":
                        if item.get("role") in (None, "user"):
                            txt = ProxyState._content_text(item.get("content", ""))
                            if txt:
                                first_user = txt[:1000]
                                break
        tools_count = len(body.get("tools") or raw.get("tools") or [])
        model = str(body.get("model") or raw.get("model") or "")
        session_key = (session_key or "").strip()[:200]
        seed = f"session:{session_key}|" if session_key else ""
        raw_str = f"{seed}{system_prefix}|{model}|{tools_count}|{first_user}"
        return hashlib.sha1(raw_str.encode("utf-8")).hexdigest()

    def get_conversation_id(self, body: dict[str, Any], *,
                            raw_body: dict[str, Any] | None = None,
                            session_key: str | None = None) -> str:
        """相同会话指纹复用同一 conversation_id；dict 超过 1000 条时清空防内存增长。"""
        if len(self._conversations) > 1000:
            self._conversations.clear()
        key = self._conversation_fingerprint(body, raw_body=raw_body, session_key=session_key)
        conv_id = self._conversations.get(key)
        if not conv_id:
            conv_id = uuid.uuid4().hex
            self._conversations[key] = conv_id
        return conv_id

    def record_response_id(self, conv_id: str, response_id: str) -> None:
        """记录会话最近一次上游响应 id（仅流正常结束时调用）。"""
        if not conv_id or not response_id:
            return
        if len(self._last_response_id) > 1000:
            self._last_response_id.clear()
        self._last_response_id[conv_id] = response_id

    def peek_previous_response_id(self, conv_id: str) -> str | None:
        """读取会话上一轮响应 id（供 forward_chat 注入 previous_response_id）。"""
        return self._last_response_id.get(conv_id)

    def get_parent_span_id(self, conv_id: str, current_span_id: str) -> str:
        """返回上一请求的 spanid 作为 parentspanid（官方 IDE 链式行为），无则用当前值。"""
        prev = self._trace_ids.get(("span", conv_id))
        self._trace_ids[("span", conv_id)] = current_span_id
        return prev if prev else current_span_id

    def get_trace_id(self, conv_id: str) -> str:
        """同 conv_id 复用同一 b3 traceid（官方 IDE 同会话延续 traceid，spanid 每请求新生成）。"""
        if len(self._trace_ids) > 1000:
            self._trace_ids.clear()
        entry = self._trace_ids.get(conv_id)
        if entry:
            trace_id, count = entry
            self._trace_ids[conv_id] = (trace_id, count + 1)
            return trace_id
        trace_id = _hex32()
        self._trace_ids[conv_id] = (trace_id, 1)
        return trace_id

    def _prune_usage(self, now: float | None = None) -> tuple[float, float]:
        """清理 10 分钟窗口外的消耗事件，返回 (窗口内 tokens, 窗口内 credits)。"""
        now = time.time() if now is None else now
        cutoff = now - 600
        while self._usage_events and self._usage_events[0][0] < cutoff:
            self._usage_events.popleft()
        tokens = sum(e[1] for e in self._usage_events)
        credits = sum(e[2] for e in self._usage_events)
        return tokens, credits

    def _burn_threshold(self, has_credits: bool | None = None) -> float:
        """消耗速率告警阈值。

        必须与 window 里的单位一致：
        - 有 credits 数据时，窗口记 credits，阈值 = total_remain × ratio（同单位）
        - 否则窗口记 tokens，阈值用 token 单位的兜底值

        曾经的 bug：阈值用 credits × ratio，窗口却累加 tokens，两个单位直接比较。
        国内版计费接口返回 403（code 10085）拿不到 credits，于是走兜底 500 ——
        而 500 是 token 数，一次真实请求（大上下文 + 代码）就上万 token，
        结果一两个请求就报 credit_burn_warning，用户误以为网关"过于保守"。
        """
        if has_credits is None:
            has_credits = self._burn_has_credits
        if self._credits_total_remain is not None and has_credits:
            return max(0.0, self._credits_total_remain) * self.credit_burn_threshold
        return float(BURN_FALLBACK_TOKENS)

    def record_burn(self, model: str, usage: dict[str, Any] | None) -> None:
        """记录一次成功上游请求的消耗，只告警不拒绝。

        同时记录 tokens 与 credits：上游 usage 带 credit 字段（与 /v1/credits 的
        total_remain 同单位）时按 credits 比较，否则退回 tokens。
        """
        if not isinstance(usage, dict):
            return
        try:
            tokens = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0
        try:
            credits = float(usage.get("credit") or 0)
        except (TypeError, ValueError):
            credits = 0.0
        if tokens <= 0 and credits <= 0:
            return

        now = time.time()
        self._usage_events.append((now, float(tokens), credits))
        if credits > 0:
            self._burn_has_credits = True
        window_tokens, window_credits = self._prune_usage(now)
        # 只在当前窗口内确实存在非零 credit 事件时才用 credits 单位，
        # 窗口滚出后自动退回 tokens，不能永久卡在 credits 口径。
        self._burn_has_credits = any(e[2] > 0 for e in self._usage_events)
        threshold = self._burn_threshold(self._burn_has_credits)
        window = window_credits if (
            self._credits_total_remain is not None and self._burn_has_credits
        ) else window_tokens

        if window > threshold:
            if not self._burn_warned:
                self._burn_warned = True
                diagnostic(
                    "credit_burn_warning",
                    model=model,
                    window_tokens=round(window_tokens, 1),
                    window_credits=round(window_credits, 3),
                    unit="credits" if window is window_credits else "tokens",
                    threshold=round(threshold, 2),
                    credits_available=self._credits_total_remain is not None,
                )
        else:
            self._burn_warned = False

    def burn_window(self) -> tuple[float, float]:
        """当前 10 分钟滑动窗口内的 (tokens, credits)。"""
        return self._prune_usage()

    def write_log(self, event: str, **kwargs) -> None:
        if self.log_file is None:
            return
        try:
            record = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **kwargs}
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass
    
    def write_body_log(self, event: str, body: bytes, **kwargs) -> None:
        if self.log_file is None:
            return
        try:
            text = body.decode("utf-8", errors="replace")
            record = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "event": event,
                "body_bytes": len(body),
                "body_text": text,
                **kwargs
            }
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass


# ============================================================================
# FastAPI 应用
# ============================================================================

app = FastAPI(title="CodeBuddy Proxy (FastAPI)", version="2.0")

# ---------------------------------------------------------------------------
# 本机安全配置（CORS / Host / CSRF / 可选 API Key）
# 默认只服务回环地址，并且只允许控制台自身的精确来源（8787/8788），
# 避免任意 localhost 端口的网页读取账号列表或触发签到/删除/消费积分。
# 可通过环境变量 CODEBUDDY_ALLOWED_ORIGINS / CODEBUDDY_ALLOWED_HOSTS
# 追加自定义部署来源；非回环监听必须配置 CODEBUDDY_API_KEY。
# ---------------------------------------------------------------------------
DEFAULT_ALLOWED_ORIGINS = (
    "http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787",
    "http://127.0.0.1:8788", "http://localhost:8788", "http://[::1]:8788",
)
ALLOWED_ORIGINS: set[str] = set(DEFAULT_ALLOWED_ORIGINS)
ALLOWED_HOSTS: set[str] = {"127.0.0.1", "localhost", "::1", "testserver", "testclient"}
PROXY_API_KEY: str | None = None
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def configure_security(host: str = "127.0.0.1", api_key: str | None = None) -> None:
    """由 main() / 测试在启动时配置安全参数。"""
    global ALLOWED_ORIGINS, ALLOWED_HOSTS, PROXY_API_KEY
    origins = set(DEFAULT_ALLOWED_ORIGINS)
    extra_origins = os.getenv("CODEBUDDY_ALLOWED_ORIGINS", "").strip()
    if extra_origins:
        origins.update(o.strip().rstrip("/") for o in extra_origins.split(",") if o.strip())
    ALLOWED_ORIGINS = origins
    hosts = {"127.0.0.1", "localhost", "::1", "testserver", "testclient"}
    extra_hosts = os.getenv("CODEBUDDY_ALLOWED_HOSTS", "").strip()
    if extra_hosts:
        hosts.update(h.strip().lower() for h in extra_hosts.split(",") if h.strip())
    if host and host not in ("0.0.0.0", "::"):
        hosts.add(host.lower())
    ALLOWED_HOSTS = hosts
    PROXY_API_KEY = (api_key or os.getenv("CODEBUDDY_API_KEY") or "").strip() or None


def _host_without_port(value: str) -> str:
    value = (value or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else value
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


def _is_loopback_client(host: str | None) -> bool:
    return (host or "").lower() in LOOPBACK_HOSTS


@app.middleware("http")
async def security_guard(request: Request, call_next):
    origin = request.headers.get("origin")
    host = _host_without_port(request.headers.get("host", ""))
    if host not in ALLOWED_HOSTS:
        return JSONResponse(status_code=403, content={"error": {"message": "Host 不被允许", "type": "forbidden"}})

    # 跨源请求：仅放行精确的控制台来源；非白名单 Origin 在预检和实际请求都拒绝，
    # 同时阻止外部网页用 text/plain 简单 POST 绕过 CORS 做 CSRF。
    if origin and origin.rstrip("/") not in ALLOWED_ORIGINS:
        return JSONResponse(status_code=403, content={"error": {"message": "Origin 不被允许", "type": "forbidden"}})
    allowed_origin = origin.rstrip("/") if origin else None

    if request.method == "OPTIONS" and origin:
        return Response(status_code=204, headers={
            "Access-Control-Allow-Origin": allowed_origin,
            "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-API-Key",
            "Access-Control-Max-Age": "600",
            "Vary": "Origin",
        })

    path = request.url.path
    is_api = path.startswith("/api/")
    is_v1 = path.startswith("/v1/") or path == "/health"
    if is_api and request.method in ("POST", "PUT", "PATCH"):
        length = request.headers.get("content-length", "0").strip()
        if length not in ("", "0"):
            ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse(status_code=415, content={
                    "error": {"message": "内容类型必须为 application/json", "type": "unsupported_media_type"}})

    if PROXY_API_KEY:
        needs_key = is_v1 or (is_api and not _is_loopback_client(request.client.host if request.client else None))
        if needs_key:
            provided = request.headers.get("x-api-key", "").strip()
            auth = request.headers.get("authorization", "").strip()
            if not provided and auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
            if not hmac.compare_digest(provided, PROXY_API_KEY):
                return JSONResponse(status_code=401, content={
                    "error": {"message": "API Key 无效或缺失", "type": "unauthorized"}})

    response = await call_next(request)
    if allowed_origin:
        response.headers["Access-Control-Allow-Origin"] = allowed_origin
        existing_vary = response.headers.get("Vary")
        response.headers["Vary"] = f"{existing_vary}, Origin" if existing_vary else "Origin"
    return response

# 全局状态（在 main() 中初始化）
proxy_state: ProxyState | None = None


def get_state() -> ProxyState:
    if proxy_state is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "proxy not initialized", "type": "internal_error"}})
    return proxy_state


# ============================================================================
# 辅助函数
# ============================================================================

OFFICIAL_IDE_VERSION = "4.12.0"
# 国际版官方客户端指纹。
# 2026-10-09 实测（本机 WorkBuddyAI.exe 5.7.6 抓包，见 wb/capture/chat2_dump.jsonl）：
#   官方真实 UA = `workbuddy-ai/5.7.6 workbuddy-ai/5.7.6 CLI/2.156.0`（全小写，
#   与旧版 `WorkBuddy/5.5.2 ... CLI/2.137.1` 大小写与版本号都不同）。
# 旧值 5.5.2/2.137.1 来自 2026-09-25 抓包（doc/HANDOFF-intl-token.md），已过期。
INTL_IDE_VERSION = "5.7.6"
INTL_CLI_VERSION = "2.156.0"
INTL_CLIENT_UA = (
    f"workbuddy-ai/{INTL_IDE_VERSION} workbuddy-ai/{INTL_IDE_VERSION} CLI/{INTL_CLI_VERSION}"
)


def _hex32() -> str:
    return uuid.uuid4().hex


def _hex16() -> str:
    return uuid.uuid4().hex[:16]


class RateLimiter:
    """异步令牌桶全局限速：持续 rate QPS、突发容量 burst。

    acquire() 排队等待而非拒绝——排队是"好公民"行为；令牌到手后再附加随机抖动。
    rate_qps <= 0 表示不限速（仅抖动）。
    """

    def __init__(self, rate_qps: float = 3.0, burst: int = 10, jitter: float = 0.5):
        self.rate_qps = float(rate_qps)
        self.burst = max(1, int(burst))
        self.jitter = max(0.0, float(jitter))
        self._tokens = float(self.burst)
        self._last_refill = time.monotonic()
        self._waiting = 0

    def _refill(self) -> None:
        now = time.monotonic()
        if self.rate_qps > 0:
            elapsed = now - self._last_refill
            self._tokens = min(float(self.burst), self._tokens + elapsed * self.rate_qps)
        self._last_refill = now

    async def acquire(self) -> float:
        """等待获取一个令牌（外加随机抖动），返回实际等待秒数。"""
        self._waiting += 1
        try:
            waited = 0.0
            while True:
                self._refill()
                if self.rate_qps <= 0:
                    break
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    break
                delay = max((1.0 - self._tokens) / self.rate_qps, 0.005)
                t0 = time.monotonic()
                await asyncio.sleep(delay)
                waited += time.monotonic() - t0
            if self.jitter > 0:
                t0 = time.monotonic()
                await asyncio.sleep(random.uniform(0.0, self.jitter))
                waited += time.monotonic() - t0
            return waited
        finally:
            self._waiting -= 1

    def status(self) -> dict[str, Any]:
        self._refill()
        return {
            "rate_qps": self.rate_qps,
            "burst": self.burst,
            "jitter_seconds": self.jitter,
            "available_tokens": round(self._tokens, 2),
            "queued_requests": self._waiting,
        }


class UpstreamCircuitBreaker:
    """上游熔断器：按 (endpoint, model) 二元组独立熔断。

    - 429：按 details 中的 reset 时间冷却（中英文文案，UTC+8 解析），解析不出默认 300s
    - 连续 8 次 5xx：熔断 60s；200 成功清零连续计数
    - 冷却到期惰性恢复（无后台线程）

    阈值取过的教训：曾用「连续 5 次 5xx 熔断 120s」，上游偶发抖动就会把用户
    挡在门外 2 分钟，反馈「用一会儿就被网关拦」。5xx 更可能是瞬时抖动而非封控，
    封控的信号是 429/6004，那条路径本来就会按上游 reset 时间冷却。
    """

    DEFAULT_429_COOLDOWN = 300.0
    DEFAULT_5XX_COOLDOWN = 60.0
    MAX_5XX_STREAK = 8
    _RESET_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}:\d{2}")

    def __init__(self):
        self._trips: dict[tuple[str, str], dict[str, Any]] = {}
        self._streaks: dict[tuple[str, str], int] = {}

    @staticmethod
    def parse_reset_at(text: str | None, now: float | None = None) -> float | None:
        """解析 429 details 中的重置时间为 epoch（文案中的时间按 UTC+8 解释）。

        支持中英文两种实测文案：
          "usage will reset at 2026-09-13 10:46:15 UTC+8"
          "将在 2026-09-13 14:48:28 UTC+8 重置"
        解析不出或时间已过返回 None（调用方回退默认 300s 冷却）。
        """
        if not text:
            return None
        m = UpstreamCircuitBreaker._RESET_RE.search(text)
        if not m:
            return None
        try:
            dt = datetime.strptime(m.group(0).replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        epoch = dt.replace(tzinfo=timezone(timedelta(hours=8))).timestamp()
        if now is None:
            now = time.time()
        return epoch if epoch > now else None

    @staticmethod
    def _key(endpoint: str, model: str) -> tuple[str, str]:
        return (endpoint or "", model or "")

    def trip(self, endpoint: str, model: str, reset_at: float | None = None, reason: str = "") -> float:
        """记录熔断；reset_at 缺省时默认从现在起冷却 300 秒。返回冷却总时长。"""
        if reset_at is None:
            reset_at = time.time() + self.DEFAULT_429_COOLDOWN
        self._trips[self._key(endpoint, model)] = {
            "reset_at": float(reset_at),
            "reason": reason,
            "tripped_at": time.time(),
        }
        return max(0.0, float(reset_at) - time.time())

    def check(self, endpoint: str, model: str) -> tuple[bool, float]:
        """返回 (是否熔断中, 剩余秒数)；冷却到期惰性恢复并清理条目。"""
        key = self._key(endpoint, model)
        entry = self._trips.get(key)
        if not entry:
            return False, 0.0
        remaining = entry["reset_at"] - time.time()
        if remaining <= 0:
            del self._trips[key]
            return False, 0.0
        return True, remaining

    def note_success(self, endpoint: str, model: str) -> None:
        """200 成功：清零 5xx 连续计数（不清除已熔断的冷却条目）。"""
        self._streaks.pop(self._key(endpoint, model), None)

    def note_5xx(self, endpoint: str, model: str) -> tuple[bool, float]:
        """5xx 记账：连续第 MAX_5XX_STREAK 次触发熔断。返回 (是否触发, 冷却秒数)。"""
        key = self._key(endpoint, model)
        streak = self._streaks.get(key, 0) + 1
        self._streaks[key] = streak
        if streak >= self.MAX_5XX_STREAK:
            self._streaks[key] = 0
            self.trip(endpoint, model, time.time() + self.DEFAULT_5XX_COOLDOWN,
                      reason=f"consecutive {self.MAX_5XX_STREAK} 5xx responses")
            return True, self.DEFAULT_5XX_COOLDOWN
        return False, 0.0

    def snapshot(self) -> list[dict[str, Any]]:
        """当前熔断状态（活跃冷却 + 进行中的 5xx 计数），过期条目惰性清理。"""
        now = time.time()
        out: list[dict[str, Any]] = []
        for key in list(self._trips):
            entry = self._trips[key]
            remaining = entry["reset_at"] - now
            if remaining <= 0:
                del self._trips[key]
                continue
            endpoint, model = key
            out.append({
                "endpoint": endpoint,
                "model": model,
                "tripped": True,
                "reason": entry["reason"],
                "reset_at": entry["reset_at"],
                "reset_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(entry["reset_at"])),
                "remaining_seconds": round(remaining, 1),
                "streak_5xx": self._streaks.get(key, 0),
            })
        for key, streak in self._streaks.items():
            if streak > 0 and key not in self._trips:
                endpoint, model = key
                out.append({
                    "endpoint": endpoint,
                    "model": model,
                    "tripped": False,
                    "reason": "",
                    "reset_at": None,
                    "reset_at_iso": None,
                    "remaining_seconds": 0.0,
                    "streak_5xx": streak,
                })
        return out

    def clear(self, model: str | None = None) -> int:
        """手动清除熔断：model 指定仅清该模型，None 清全部。返回清除的键数。"""
        keys = set()
        for store in (self._trips, self._streaks):
            for key in store:
                if model is None or key[1] == model:
                    keys.add(key)
        for key in keys:
            self._trips.pop(key, None)
            self._streaks.pop(key, None)
        return len(keys)


def official_ide_headers(model: str, conversation_id: str, platform: str, device_token: str = "") -> dict:
    """构造官方客户端指纹 headers。

    platform == "workbuddy-ai" 时按国际版官方 WorkBuddy AI chat 抓包指纹伪装：
    User-Agent: WorkBuddy/5.5.2 WorkBuddy/5.5.2 CLI/2.137.1，
    x-ide-name/type: WorkBuddy，x-ide-version: 5.5.2，
    不发送 CN 特有的 x-product-code/x-product-version/x-env-id/x-model-id。
    x-product: SaaS 保留（官方 intl chat 实测会带，2026-09-25 t006 报文头）。
    否则按国内 CodeBuddyIDE/4.12.0 指纹（x-domain www.codebuddy.cn）。

    x-device-token 预留接口：国际版官方客户端本身不发送该头（TuringShield
    standardService 不可用，见 doc/HANDOFF-intl-token.md），为空时不发送。
    """
    if platform == "workbuddy-ai":
        headers = {
            "user-agent": INTL_CLIENT_UA,
            "accept": "application/json",
            "x-requested-with": "XMLHttpRequest",
            "x-ide-name": "WorkBuddy",
            "x-ide-type": "WorkBuddy",
            "x-ide-version": INTL_IDE_VERSION,
            "x-domain": "www.workbuddy.ai",
            "x-agent-intent": "craft",
            "x-agent-purpose": "conversation",
            "x-agent-type": "main",
            "x-private-data": "true",
            "x-codebuddy-request": "1",
            "x-product": "SaaS",
            "x-conversation-id": conversation_id,
            "x-stainless-arch": "arm64",
            "x-stainless-lang": "js",
            "x-stainless-os": "MacOS",
            "x-stainless-package-version": "6.25.0",
            "x-stainless-retry-count": "0",
            "x-stainless-runtime": "node",
            "x-stainless-runtime-version": "v22.21.1",
        }
    else:
        headers = {
            "user-agent": f"CodeBuddyIDE/{OFFICIAL_IDE_VERSION} CodeBuddy/{OFFICIAL_IDE_VERSION}",
            "accept": "*/*",
            "accept-language": "*",
            "sec-fetch-mode": "cors",
            "x-requested-with": "XMLHttpRequest",
            "x-ide-name": "CodeBuddyIDE",
            "x-ide-type": "CodeBuddyIDE",
            "x-ide-version": OFFICIAL_IDE_VERSION,
            "x-product": "SaaS",
            "x-product-code": "codebuddy",
            "x-product-version": OFFICIAL_IDE_VERSION,
            "x-env-id": "production",
            "x-domain": "www.codebuddy.cn",
            "x-agent-intent": "craft",
            "x-model-id": model,
            "x-conversation-id": conversation_id,
        }
    if device_token:
        headers["x-device-token"] = device_token
    return headers


def gzip_body_if_large(body_bytes: bytes, threshold: int = 4096) -> tuple[bytes, dict]:
    """body 超过 threshold 时 gzip 压缩，返回 (数据, {"Content-Encoding": "gzip"})"""
    if len(body_bytes) <= threshold:
        return body_bytes, {}
    return gzip.compress(body_bytes), {"Content-Encoding": "gzip"}


def _prepare_upstream_payload(body: dict[str, Any]) -> tuple[bytes, dict]:
    """序列化上游 body，超过阈值时 gzip（返回 (payload, extra_headers)）。"""
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return gzip_body_if_large(raw)


def _strip_http_framework_noise(request: httpx.Request, platform: str) -> httpx.Request:
    """国际版：删掉 httpx 默认注入的 accept-encoding（官方 intl chat 头里没有）。

    官方抓包（mitm，2026-09-25）显示 x-stainless-runtime=node/undici 不发
    accept-encoding；python-httpx 默认会注入 "gzip, deflate"。为头集 100% 对齐
    官方、避免任何非指纹头被上游侧记录，国际版发送前剥离。国内版不动。
    """
    if platform == "workbuddy-ai":
        request.headers = httpx.Headers(
            [(k, v) for k, v in request.headers.raw if k.lower() != b"accept-encoding"]
        )
    return request


def _upstream_error_text(err: dict[str, Any]) -> str:
    """从上游错误对象里提取可读文本（可能嵌在 message 的 JSON 字符串里）。"""
    raw = err.get("message") or err.get("msg") or err.get("detail") or ""
    text = str(raw)
    # 上游常把 {"code":11155,"msg":"..."} 序列化后塞进 message
    if text.startswith("{"):
        try:
            inner = json.loads(text)
            if isinstance(inner, dict):
                code = inner.get("code")
                msg = inner.get("msg") or inner.get("message") or text
                return f"upstream error {code}: {msg}" if code else str(msg)
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return text or "upstream stream error"


def _upstream_stream_error_frame(
    err: dict[str, Any],
    protocol: str,
    responses_state: Any = None,
    anthropic_state: Any = None,
) -> bytes:
    """把上游流内错误转成对应协议的错误帧。

    必须按协议正确组帧：Responses/Anthropic 用 `event: error`，裸 `data:` 会
    让客户端触发 422 格式转换错误；openai 用裸 data。
    """
    message = _upstream_error_text(err)
    diagnostic("upstream_stream_error", protocol=protocol, message=message[:300])

    if protocol == "responses":
        event = {"type": "error", "error": {"type": "server_error", "message": message}}
        return f"event: error\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
    if protocol == "anthropic":
        event = {"type": "error", "error": {"type": "api_error", "message": message}}
        return f"event: error\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
    payload = {"error": {"message": message, "type": "upstream_error"}}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _extract_upstream_response_id(chunk: dict[str, Any]) -> str | None:
    """从上游 SSE data JSON 中提取响应 id（cmb- 前缀，或 responses 协议的 response.id）。

    cmb-xxx 是"上一轮响应 id"（每轮都变），与会话级 conversation_id 语义不同，勿混用。
    """
    if not isinstance(chunk, dict):
        return None
    response = chunk.get("response")
    if isinstance(response, dict):
        rid = response.get("id")
        if isinstance(rid, str) and rid:
            return rid
    rid = chunk.get("id")
    if isinstance(rid, str) and rid.startswith("cmb-"):
        return rid
    return None


def _looks_like_transient_reject(collected: dict[str, Any]) -> bool:
    """判断聚合结果是否为「上游瞬时拒绝」：HTTP 200 但上游一帧都没给。

    典型形态（issue 反馈）：上游对超长上下文的 stream:false 请求秒拒，
    返回 HTTP 200 + 空事件流（chunk_count=0、"0 stream events received"），
    客户端只能报 "empty or malformed response"。

    判据是 collect_upstream 记录的 `_upstream_frames == 0`（上游确实什么都没吐），
    而不是"内容为空"——后者是模型合法回答空串的情形（有 data: 帧，只是内容空）。
    """
    return int(collected.get("_upstream_frames") or 0) == 0


def _http_exception_message(exc: HTTPException) -> str:
    """把 HTTPException.detail 里的错误文本抽出来，用于识别上游限频。"""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        err = detail.get("error") if isinstance(detail.get("error"), dict) else detail
        try:
            return json.dumps(err, ensure_ascii=False) + " " + str(err.get("message") or "")
        except (TypeError, ValueError):
            return str(err)
    return str(detail or "")


def _pick_retry_model(state: ProxyState, current: str) -> str | None:
    """挑一个不同于 current 的重试模型（优先最便宜档位，跳过补全/重写类专用模型）。

    只列 chat 可用的模型 id（补全 codewise-* / nes-gf、图像 hunyuan-image-alpha
    是专用通道，不能用于对话），不依赖 /v1/models 的内联清单，避免两处漂移。
    """
    current = (current or "").lower()
    overseas = (
        "workbuddy" in (state.client.endpoint or "").lower()
        or state.client.platform.lower() == "workbuddy-ai"
    )
    candidates = (
        # 国际版（与 /v1/models 实测清单同源）
        ["default-model", "fast-model", "deepseek-v4.1-flash", "hy3", "glm-5.3"]
        if overseas else
        # 国内版：auto/default 交上游自选，其后是最便宜的快模型
        ["auto", "default", "hy3", "hy3-x", "hunyuan-chat", "deepseek-v4.1-flash"]
    )
    for mid in candidates:
        if mid.lower() != current:
            return mid
    return None


def resolve_device_token(cli_value: str | None = None) -> tuple[str | None, str]:
    """解析 x-device-token：CLI 参数 > 环境变量 CODEBUDDY_DEVICE_TOKEN > 自动发现。

    CLI/env 值可以是裸 token、JSON（{"token": ...}）或指向此类文件的路径。
    返回 (token, source)；找不到返回 (None, "")。
    """
    for source_name, raw in (
        ("cli:--device-token", cli_value),
        ("env:CODEBUDDY_DEVICE_TOKEN", os.getenv("CODEBUDDY_DEVICE_TOKEN")),
    ):
        token = _coerce_token_value(raw)
        if token:
            return token, source_name
    try:
        found = _find_device_token()
    except Exception:
        found = None
    if found and found.get("token"):
        return str(found["token"]), str(found.get("source") or "auto-discovery")
    return None, ""


def body_summary(body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages") or []
    message_summary = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        content = item.get("content", "")
        if isinstance(content, str):
            content_length = len(content)
            content_type = "text"
        elif isinstance(content, list):
            content_length = sum(
                len(str(part.get("text", ""))) for part in content if isinstance(part, dict)
            )
            content_type = "parts"
        else:
            content_length = 0
            content_type = type(content).__name__
        message_summary.append({
            "role": item.get("role"),
            "content_type": content_type,
            "content_length": content_length,
        })
    return {
        "model": body.get("model"),
        "stream": bool(body.get("stream")),
        "message_count": len(messages),
        "messages": message_summary,
        "tool_count": len(body.get("tools") or []),
    }


# 安全词检测统一关键词（中英混合）
_SAFETY_KEYWORDS = ("sensitive", "cannot respond", "敏感内容", "无法响应", "unable to")

def is_policy_blocked(text: str) -> bool:
    """检测文本是否包含安全策略拦截标记"""
    return any(marker in text.lower() for marker in _SAFETY_KEYWORDS)


def text_summary(value: str) -> dict[str, Any]:
    return {
        "content_length": len(value),
        "content_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest()[:16],
        "safety_message_detected": is_policy_blocked(value),
    }


def diagnostic(event: str, **kwargs) -> None:
    """输出诊断日志到 logger。"""
    state = get_state()
    if state.logger:
        state.logger.info(f"{event}: {json.dumps(kwargs, ensure_ascii=False)}")


def log_client_request(method: str, path: str, body: dict[str, Any] | None) -> None:
    """Log client request with verbosity control."""
    state = get_state()
    
    if state.verbose_llm:
        state.write_log("client_request", method=method, path=path, body=body)
    else:
        if body:
            summary = body_summary(body)
            state.write_log("client_request_summary", method=method, path=path, **summary)
        else:
            state.write_log("client_request_summary", method=method, path=path)


def log_upstream_request(protocol: str, body: dict[str, Any]) -> None:
    """Log upstream request with verbosity control."""
    state = get_state()
    
    if state.verbose_llm:
        state.write_log("upstream_request", protocol=protocol,
                       method="POST", path="/v2/chat/completions", body=body)
        diagnostic("upstream_request", protocol=protocol, **body_summary(body))
    else:
        messages = body.get("messages", [])
        total_chars = sum(
            len(str(m.get("content", "")))
            for m in messages
            if isinstance(m, dict)
        )
        summary = {
            "model": body.get("model"),
            "message_count": len(messages),
            "tool_count": len(body.get("tools", [])),
            "stream": bool(body.get("stream")),
            "total_chars": total_chars
        }
        state.write_log("upstream_request_summary", protocol=protocol, **summary)
        diagnostic("upstream_request_summary", protocol=protocol, **summary)


def log_upstream_response(protocol: str, text: str, **stats) -> None:
    """Log upstream response with verbosity control."""
    state = get_state()
    
    common = {
        "protocol": protocol,
        "content_length": len(text),
        "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        "safety_message_detected": is_policy_blocked(text),
        **stats
    }
    
    if state.verbose_llm:
        common["content_preview"] = text[:200] if text else ""
    
    diagnostic("response", **common)
    state.write_log("stream_completed" if stats.get("stream") else "response",
                   **{k: v for k, v in common.items() 
                      if k not in ("content_preview",)})


# ============================================================================
# 端点：/health
# ============================================================================

@app.get("/health")
async def health():
    state = get_state()
    accounts = state.pool.public_accounts() if state.pool is not None else []
    return {
        "status": "ok",
        "realm": state.pool.realm if state.pool is not None else None,
        "authenticated": any(a.get("has_access_token") for a in accounts),
        "token_valid": any(a.get("token_valid") for a in accounts),
        "accounts_total": len(accounts),
        "accounts_available": sum(1 for a in accounts if a.get("available")),
        "uptime_seconds": int(time.time() - state.started_at),
        "rate_limiter": state.rate_limiter.status(),
        "breaker_enabled": state.breaker_enabled,
    }


# ---------------------------------------------------------------------------
# 模型上下文档位
#
# 为什么要在 /v1/models 里暴露：客户端（AI 编码编辑器）大多带硬编码的模型元数据表，
# 表里没有我们的模型时就 fallback 到一个保守默认值（opencode 是 128000），然后
# **在发请求之前**就把上下文截断到那个值——我们的 bridge 明明支持 100 万也收不到。
#
# 查找优先级（每个字段独立）：上游 /v3/config 声明 > 本表 > 默认。
# 未知 context 一律给 1_000_000：宁可高估，低估会让客户端提前截断上下文。
# 未知 output 则省略该字段，避免客户端按错误的值限制生成长度。
# ---------------------------------------------------------------------------
DEFAULT_CONTEXT_TOKENS = 1_000_000

# (context, output)；数据来自上游 /v3/config 的 maxInputTokens/maxOutputTokens，
# 个别上游未声明的用实测值（见 README「模型列表」）。
MODEL_CONTEXT_TABLE: dict[str, tuple[int, int | None]] = {
    # --- 100 万档 ---
    "glm-5.3": (1_000_000, 131_072),
    "glm-5.3-flash": (1_000_000, 131_072),
    "glm-5.3-flashx": (1_000_000, 131_072),
    "glm-5.2": (1_000_000, 131_072),
    "glm-5.1": (1_000_000, 131_072),
    "kimi-k3-1": (1_000_000, 1_048_576),
    "kimi-k3.1-pro": (1_000_000, 32_000),
    "kimi-k2.8-preview": (1_000_000, 131_072),
    "minimax-m3.1-flash": (1_000_000, 128_000),
    "mimo-v2.6-pro": (1_000_000, 128_000),
    "deepseek-v4-pro": (1_000_000, 393_216),
    "deepseek-v4-flash": (1_000_000, 50_000),
    "deepseek-v4.1-flash": (1_000_000, 393_216),
    "deepseek-v4.1-flash-sg": (1_000_000, 393_216),
    "hy4free": (1_000_000, 64_000),
    "hy4std": (1_000_000, 64_000),
    "step-5-preview": (1_000_000, 64_000),
    "space-bunny": (1_000_000, 128_000),
    # 上游未声明档位，实测 30 万+ 通过；与同族 hy4free/hy4std 对齐
    "hy4-preview": (1_000_000, 64_000),
    "hy4-preview-f": (1_000_000, 64_000),
    # --- 低档位 ---
    "auto": (256_000, 32_000),
    "hy3": (192_000, 64_000),
    "hy3-x": (192_000, 64_000),
    "codewise-default-model-v2": (96_000, 32_000),
}


def _resolve_context_limits(model_id: str,
                            remote: tuple[int | None, int | None] = (None, None)
                            ) -> tuple[int, int | None]:
    """解析模型的 (context, output)。

    remote 是上游 /v3/config 声明的 (maxInputTokens, maxOutputTokens)，优先使用。
    """
    remote_ctx, remote_out = remote
    try:
        remote_ctx = int(remote_ctx or 0)
    except (TypeError, ValueError):
        remote_ctx = 0
    try:
        remote_out = int(remote_out or 0)
    except (TypeError, ValueError):
        remote_out = 0

    table_ctx, table_out = MODEL_CONTEXT_TABLE.get(model_id, (0, 0))
    context = remote_ctx or table_ctx or DEFAULT_CONTEXT_TOKENS
    output = remote_out or table_out or None
    return context, output


def _model_limits_payload(model_id: str,
                          remote: tuple[int | None, int | None] = (None, None)
                          ) -> dict[str, Any]:
    """构造 /v1/models 单条模型的上限字段。

    同一个值发多个别名：不同客户端读的键名不一（OpenAI 官方用
    context_length，OpenRouter 系用 context_window/max_input_tokens，
    另有客户端读 max_completion_tokens）。宁可多发，不可漏发。
    """
    context, output = _resolve_context_limits(model_id, remote)
    payload: dict[str, Any] = {
        "context_length": context,
        "max_input_tokens": context,
        # OpenRouter 形状的块，部分多 provider 客户端只读这里
        "context_window": context,
        "top_provider": {"context_length": context},
        "architecture": {
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "modality": "text->text",
        },
        "input_modalities": ["text"],
        "output_modalities": ["text"],
    }
    if output:
        payload["max_output_tokens"] = output
        payload["max_completion_tokens"] = output
    return payload


def _guess_vendor(model_id: str) -> str:
    """按 id 前缀猜测厂商（上游 /v3/config 的 vendor 是 e/f/j/i 等档位码，
    不是厂商名，无法直接用于 owned_by，故沿用本文件的命名风格推断）。"""
    mid = (model_id or "").lower()
    if mid.startswith(("gpt-", "chatgpt")):
        return "openai"
    if mid.startswith("gemini"):
        return "google"
    if mid.startswith("glm"):
        return "zhipu"
    if mid.startswith("kimi"):
        return "moonshot"
    if mid.startswith(("deepseek", "deepseek-")):
        return "deepseek"
    if mid.startswith(("hy", "hunyuan", "space-bunny", "nes-")):
        return "tencent"
    if mid.startswith("grok"):
        return "xai"
    if mid.startswith("minimax"):
        return "minimax"
    if mid.startswith("seedance"):
        return "bytedance"
    if mid.startswith("step-"):
        return "stepfun"
    return "codebuddy"


def _parse_credit_rate(raw: Any) -> float | None:
    """解析上游 credits 字段里的倍率。

    实测上游取值有四种形态（2026-10-15 /v3/config）：
      'x0.34 credits' / 'x0.77' / ''（未定价）/ None
    只取首个 x 之后的数字；解析不出或非数字返回 None。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = re.search(r"x\s*([0-9]+(?:\.[0-9]+)?)", text, re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _decorate_model_name(name: str, rate: float | None) -> str:
    """把倍率附到展示名后面，便于客户端挑便宜模型：'Fast' -> 'Fast (x0.34)'。

    固定两位小数：上游 credits 一律两位（x0.00 / x0.34 / x3.31），
    用 :g 会把 x0.00 显示成 x0、x1.90 显示成 x1.9，与上游不一致。
    """
    if rate is None:
        return name
    return f"{name} (x{rate:.2f})"


# /v1/models 的 id 上附加的倍率后缀，形如 " (x0.34)"。用于让只展示 id 的客户端
# （如 cc-switch）也能看到消耗倍率。转发到上游前必须剥掉——上游不认识这个后缀。
_CREDIT_SUFFIX_RE = re.compile(r"\s*\(\s*x\s*[0-9]+(?:\.[0-9]+)?\s*\)\s*$", re.IGNORECASE)
# 上下文长度标记（cc-switch/Claude Code 会写 hy4-preview-f[1M]），上游同样不认
_CONTEXT_TAG_RE = re.compile(r"\s*\[\s*\d+\s*[kKmM]\s*\]\s*$")


def _context_tag(context: int) -> str:
    """把 context token 数格式化成客户端认的短标记：1000000 -> '1M'。"""
    if not context:
        return ""
    if context >= 1_000_000:
        return f"{context // 1_000_000}M"
    if context >= 1_000:
        return f"{context // 1_000}k"
    return str(context)


def _decorate_model_id(model_id: str, rate: float | None) -> str:
    """给 /v1/models 里返回的 id 附上倍率：'fast-model' -> 'fast-model (x0.34)'。

    只改对外展示的 id；转发时由 _normalize_model_id() 剥回真 id。
    """
    if rate is None or not model_id:
        return model_id
    return f"{model_id} (x{rate:.2f})"


def _normalize_model_id(model: Any) -> Any:
    """把客户端回传的展示用模型名还原成上游真 id。

    客户端（cc-switch / Claude Code 等）会把 /v1/models 里的 id 原样回传，
    因此可能带上我们附加的倍率后缀 " (x0.34)"，也可能带上下文标记 "[1M]"，
    甚至两者叠加成 "fast-model (x0.34)[1M]"。两者上游都不认识，需在转发前剥掉；
    非字符串或没有后缀时原样返回。

    必须循环剥到稳定：两个后缀的先后顺序不固定，单次 sub 只能剥掉末尾那个。
    """
    if not isinstance(model, str) or not model:
        return model
    cleaned = model
    for _ in range(4):  # 后缀最多两层，4 次足够且防死循环
        stripped = _CREDIT_SUFFIX_RE.sub("", cleaned)
        stripped = _CONTEXT_TAG_RE.sub("", stripped).strip()
        if stripped == cleaned:
            break
        cleaned = stripped
    return cleaned or model


async def _ensure_available_client(state: ProxyState) -> Any | None:
    """非交互式准备一个可用账号的 client。

    优先使用多账号池中第一个启用账号；失败再尝试 legacy state.client，
    但一律 open_browser=False，避免 /v1/models、/v1/credits 在请求路径里
    阻塞 300 秒等待浏览器登录。全部失败返回 None，由调用方决定回退或报错。
    """
    if state.mock_dir is not None:
        return state.client
    pool = getattr(state, "pool", None)
    if pool is not None:
        lock = getattr(pool, "_lock", None)
        if lock is not None:
            with lock:
                candidates = [a for a in pool.accounts if a.enabled and a.client is not None]
        else:
            candidates = [a for a in pool.accounts if a.enabled and a.client is not None]
        for acc in candidates:
            try:
                await asyncio.to_thread(pool._ensure_client_auth, acc)
                return acc.client
            except Exception as exc:
                diagnostic("account_auth_failed", account_id=acc.id, error=str(exc)[:200])
                continue
    try:
        await asyncio.to_thread(state.client.ensure_authenticated, open_browser=False)
        return state.client
    except Exception as exc:
        diagnostic("ensure_auth_failed", error=str(exc)[:200])
        return None


async def _fetch_cloud_models(state: ProxyState, auth_client: Any | None = None) -> list[dict[str, Any]] | None:
    """从上游 /v3/config 拉取云端模型列表；失败返回 None（调用方回退到硬编码列表）。

    海外端点必须带官方 UA，否则服务端以 400
    "check ua, get coding copilot version error" 拒绝（2026-10-09 实测）。
    """
    auth_client = auth_client or state.client
    url = auth_client.endpoint.rstrip("/") + "/v3/config"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=30.0), trust_env=False) as client:
            resp = await client.get(
                url,
                params={"repos": ""},
                headers={
                    **auth_client.auth_headers(),
                    "User-Agent": INTL_CLIENT_UA,
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        diagnostic("cloud_models_fetch_error", error=str(exc)[:200])
        return None
    if resp.status_code != 200:
        diagnostic("cloud_models_fetch_error", http_status=resp.status_code,
                   detail=resp.text[:300])
        return None
    try:
        payload = resp.json()
    except ValueError:
        diagnostic("cloud_models_fetch_error", detail="non-JSON response")
        return None
    # /v3/config 统一包 {"code":0,"data":{...,"models":[...]}}
    node = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(node, dict) and isinstance(node.get("data"), dict):
        node = node["data"]
    models = (node or {}).get("models") if isinstance(node, dict) else None
    if not isinstance(models, list):
        return None
    out: list[dict[str, Any]] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not mid:
            continue
        name = m.get("name") or str(mid)
        rate = _parse_credit_rate(m.get("credits"))
        out.append({
            # id 也带上倍率，让只看 id 的客户端（cc-switch）可见；
            # 转发时 _normalize_model_id() 会剥掉，不影响上游
            "id": _decorate_model_id(str(mid), rate),
            "name": _decorate_model_name(name, rate),
            "vendor": _guess_vendor(str(mid)),
            # 原始倍率单独给一份，方便客户端自行排序/过滤，不依赖名字解析
            "credit_rate": rate,
            # 上游声明的上下文档位，/v1/models 会优先采用
            "max_input_tokens": m.get("maxInputTokens"),
            "max_output_tokens": m.get("maxOutputTokens"),
        })
    return out or None


# ============================================================================
# 端点：/v1/models
# ============================================================================

@app.get("/v1/models")
async def list_models(refresh: int = 0):
    """模型列表。

    海外端点优先用上游 /v3/config 的实时列表（缓存 10 分钟，?refresh=1 强制刷新），
    上游不可用/未登录时回退到内置快照，避免硬编码列表过期后与新上游不一致。
    """
    state = get_state()
    log_client_request("GET", "/v1/models", None)
    active_client = await _ensure_available_client(state)
    model_client = active_client or state.client
    
    endpoint = model_client.endpoint.lower()
    overseas = (
        "workbuddy" in endpoint
        or "codebuddy.ai" in endpoint
        or "workbuddy.ai" in endpoint
        or model_client.platform.lower() == "workbuddy-ai"
    )
    
    if overseas:
        # 海外 WorkBuddy AI 模型快照。仅作为上游 /v3/config 不可用时的回退，
        # 实时列表优先，见上方 _fetch_cloud_models。
        #
        # 共 26 个 [实测]（personal_free_user 账号逐个请求验证可用）
        # + 11 个上游快照（付费账号可能可用，免费账号会 11158）。
        #
        # 已确认不可用、不要加回来：
        #   step-5-preview / deep-model            11102 已下线
        #   gpt-image-2.5-sunburst / seedance-2.5   11103 图像视频模型，不能走 chat
        #   kimi-k3.1-pro / -highspeed              11158 免费账号权限不足
        #   hy-image-3.5 / kling-video-v3           11103 图像视频模型
        #
        # ⚠️ /v3/config 实时列表会把 11158/11102 的模型也列出来（如 gpt-6-*、
        #    gemini-3.8-flash、grok-4.7、primary-model），客户端仍会选中后报错。
        models = [
            # --- [实测] personal_free_user 可用 ---
            {"id": "default-model", "name": "Auto", "vendor": "codebuddy"},
            {"id": "fast-model", "name": "Fast", "vendor": "codebuddy"},
            {"id": "balanced-model", "name": "Balanced", "vendor": "codebuddy"},
            {"id": "max-model", "name": "Max", "vendor": "codebuddy"},
            {"id": "auto", "name": "Auto", "vendor": "codebuddy"},
            {"id": "hy4-preview", "name": "Hy4 preview", "vendor": "tencent"},
            {"id": "hy4-preview-f", "name": "Hy4 preview", "vendor": "tencent"},
            {"id": "hy4free", "name": "Hy4 Free", "vendor": "tencent"},
            {"id": "hy4std", "name": "Hy4 Standard", "vendor": "tencent"},
            {"id": "hy3", "name": "Hy3", "vendor": "tencent"},
            {"id": "gpt-5.3-codex", "name": "GPT-5.3-Codex", "vendor": "openai"},
            {"id": "glm-5.3", "name": "GLM-5.3", "vendor": "zhipu"},
            {"id": "glm-5.3-flash", "name": "GLM-5.3-Flash", "vendor": "zhipu"},
            {"id": "glm-5.2", "name": "GLM-5.2", "vendor": "zhipu"},
            {"id": "glm-5.1", "name": "GLM-5.1", "vendor": "zhipu"},
            {"id": "glm-5v-turbo", "name": "GLM-5v-Turbo", "vendor": "zhipu"},
            {"id": "kimi-k3", "name": "Kimi-K3", "vendor": "moonshot"},
            {"id": "kimi-k2.8-preview", "name": "Kimi-K2.8-Preview", "vendor": "moonshot"},
            {"id": "kimi-k2.7", "name": "Kimi-K2.7-Code", "vendor": "moonshot"},
            {"id": "kimi-k2.6", "name": "Kimi-K2.6", "vendor": "moonshot"},
            {"id": "kimi-k2.5", "name": "Kimi-K2.5", "vendor": "moonshot"},
            {"id": "minimax-m3", "name": "MiniMax-M3", "vendor": "minimax"},
            {"id": "minimax-m3.1-flash", "name": "MiniMax-M3.1-Flash", "vendor": "minimax"},
            {"id": "space-bunny", "name": "Space-Bunny", "vendor": "tencent"},
            {"id": "deepseek-v4.1-flash", "name": "Deepseek-V4.1-Flash", "vendor": "deepseek"},
            {"id": "deepseek-v4.1-flash-sg", "name": "Deepseek-V4.1-Flash", "vendor": "deepseek"},
            # --- 上游 /v3/config 快照，未在免费账号实测（付费账号可能可用）---
            {"id": "primary-model", "name": "Primary", "vendor": "codebuddy"},
            {"id": "deep-model", "name": "Deep", "vendor": "codebuddy"},
            {"id": "gpt-5.6-terra", "name": "GPT-5.6-Terra", "vendor": "openai"},
            {"id": "gpt-5.6-luna", "name": "GPT-5.6-Luna", "vendor": "openai"},
            {"id": "gpt-6-sol", "name": "GPT-6-Sol", "vendor": "openai"},
            {"id": "gpt-6-luna", "name": "GPT-6-Luna", "vendor": "openai"},
            {"id": "gpt-5.5", "name": "GPT-5.5", "vendor": "openai"},
            {"id": "gpt-5.4", "name": "GPT-5.4", "vendor": "openai"},
            {"id": "gemini-3.5-flash", "name": "Gemini-3.5-Flash", "vendor": "google"},
            {"id": "gemini-3.8-flash", "name": "Gemini-3.8-Flash", "vendor": "google"},
            {"id": "grok-4.7", "name": "Grok-4.7", "vendor": "xai"},
        ]
        # 实时优先：拉取上游 /v3/config（缓存 10 分钟），失败静默回退到快照
        now = time.time()
        cached = state._cloud_models_cache
        live: list[dict[str, Any]] | None = None
        if not refresh and cached and (now - cached["fetched_at"]) < 600:
            live = cached["models"]
        elif active_client is None:
            live = cached["models"] if cached else None
        else:
            live = await _fetch_cloud_models(state, active_client)
            if live:
                state._cloud_models_cache = {"fetched_at": now, "models": live}
            elif cached:
                # 刷新失败时继续用旧缓存，避免瞬时抖动把列表打空
                live = cached["models"]
        if live:
            models = live
    else:
        # 国内 CodeBuddy 模型（逐个实测可用，共 37 个）
        # 已移除：codewise-completions / codewise-default-model-v2（分别映射到已下线的
        #         completion-077 与 glm-4.7）、hunyuan-image-alpha（code 11103 后端不支持 chat）
        models = [
            {"id": "auto", "name": "Auto", "vendor": "codebuddy"},
            {"id": "default", "name": "Default", "vendor": "codebuddy"},
            {"id": "fast-model", "name": "Fast", "vendor": "codebuddy"},
            {"id": "balanced-model", "name": "Balanced", "vendor": "codebuddy"},
            {"id": "deep-model", "name": "Deep", "vendor": "codebuddy"},
            {"id": "hy4-preview", "name": "Hy4 preview", "vendor": "tencent"},
            {"id": "hy4-preview-f", "name": "Hy4 preview", "vendor": "tencent"},
            {"id": "hy4free", "name": "Hy4 Free", "vendor": "tencent"},
            {"id": "hy4std", "name": "Hy4 Standard", "vendor": "tencent"},
            {"id": "hy3", "name": "Hy3", "vendor": "tencent"},
            {"id": "hy3-x", "name": "Hy3", "vendor": "tencent"},
            {"id": "hunyuan-chat", "name": "Hunyuan-Turbos", "vendor": "tencent"},
            {"id": "glm-5.3", "name": "GLM-5.3", "vendor": "zhipu"},
            {"id": "glm-5.3-flash", "name": "GLM-5.3-flash", "vendor": "zhipu"},
            {"id": "glm-5.3-flashx", "name": "GLM-5.3-FlashX", "vendor": "zhipu"},
            {"id": "glm-5.2", "name": "GLM-5.2", "vendor": "zhipu"},
            {"id": "glm-5.1", "name": "GLM-5.1", "vendor": "zhipu"},
            {"id": "glm-5v-turbo", "name": "GLM-5v-Turbo", "vendor": "zhipu"},
            {"id": "kimi-k3", "name": "Kimi-K3", "vendor": "moonshot"},
            {"id": "kimi-k3-1", "name": "Kimi-K3.1", "vendor": "moonshot"},
            {"id": "kimi-k3.1-pro", "name": "Kimi-K3.1-Pro", "vendor": "moonshot"},
            {"id": "kimi-k2.8-preview", "name": "Kimi-K2.8-Preview", "vendor": "moonshot"},
            {"id": "kimi-k2.7", "name": "Kimi-K2.7-Code", "vendor": "moonshot"},
            {"id": "kimi-k2.6", "name": "Kimi-K2.6", "vendor": "moonshot"},
            {"id": "kimi-k2.5", "name": "Kimi-K2.5", "vendor": "moonshot"},
            {"id": "minimax-m3", "name": "MiniMax-M3", "vendor": "minimax"},
            {"id": "minimax-m3.1-flash", "name": "MiniMax-M3.1-Flash", "vendor": "minimax"},
            {"id": "mimo-v2.6-pro", "name": "Xiaomi MiMo-V2.6-Pro", "vendor": "xiaomi"},
            {"id": "step-5-preview", "name": "Step-5-Preview", "vendor": "stepfun"},
            {"id": "minimax-m2.7", "name": "MiniMax-M2.7", "vendor": "minimax"},
            {"id": "space-bunny", "name": "Space-Bunny", "vendor": "tencent"},
            {"id": "deepseek-v4-pro", "name": "Deepseek-V4-Pro", "vendor": "deepseek"},
            {"id": "deepseek-v4-flash", "name": "Deepseek-V4-Flash", "vendor": "deepseek"},
            {"id": "deepseek-v4.1-flash", "name": "Deepseek-V4.1-Flash", "vendor": "deepseek"},
            {"id": "codewise-rewrite", "name": "codewise-rewrite", "vendor": "tencent"},
            {"id": "codewise-jump", "name": "codewise-jump", "vendor": "tencent"},
            {"id": "nes-gf", "name": "nes-gf", "vendor": "tencent"},
        ]
    
    data = [
        {
            "id": m["id"],
            "object": "model",
            "created": 0,
            "owned_by": m.get("vendor", "codebuddy"),
            "name": m.get("name", m["id"]),
            # 上游 credits 倍率（海外 /v3/config 实时列表才有；国内/快照为 None）
            "credit_rate": m.get("credit_rate"),
            # 上下文档位。客户端拿不到可靠值时会在发请求前自行截断上下文
            # （opencode 对未知模型 fallback 128000），所以这里必须给准，
            # 且未知时给高估值而非低估值。
            **_model_limits_payload(
                _normalize_model_id(m["id"]),
                (m.get("max_input_tokens"), m.get("max_output_tokens")),
            ),
        }
        for m in models
    ]

    # 在展示 id / name 末尾附上下文标记（如 "hy4-preview-f[1M]"）。
    # cc-switch / Claude Code 等只展示 id 的客户端靠这个才能看出档位；
    # 转发时 _normalize_model_id() 会剥掉，上游不受影响。
    for item in data:
        tag = _context_tag(item.get("context_length") or 0)
        if tag:
            item["id"] = f"{item['id']}[{tag}]"
            item["name"] = f"{item['name']} [{tag}]"

    return {"object": "list", "data": data}


# ============================================================================
# 端点：/v1/breaker（熔断状态运维）
# ============================================================================

@app.get("/v1/breaker")
async def breaker_status():
    state = get_state()
    breakers = state.breaker.snapshot()
    return {"breakers": breakers, "count": len(breakers)}


@app.delete("/v1/breaker")
async def breaker_clear(model: str | None = None):
    state = get_state()
    cleared = state.breaker.clear(model)
    diagnostic("circuit_breaker_cleared", model=model, cleared=cleared)
    return {"cleared": cleared, "model": model}


# ============================================================================
# 端点：/v1/credits（额度监控）
# ============================================================================

def _parse_credits_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """解析 billing/meter/get-user-resource 响应 → accounts 明细 + 汇总；无 Accounts 返回 None。"""
    if not isinstance(payload, dict):
        return None
    accounts_raw = payload.get("Accounts")
    if accounts_raw is None and isinstance(payload.get("data"), dict):
        d = payload["data"]
        # 结构 A: {data: {Accounts: []}}
        accounts_raw = d.get("Accounts")
        # 结构 B（实测海外）: {data: {Response: {Data: {Accounts: []}}}}
        if accounts_raw is None and isinstance(d.get("Response"), dict):
            resp = d["Response"]
            if isinstance(resp.get("Data"), dict):
                accounts_raw = resp["Data"].get("Accounts")
    if not isinstance(accounts_raw, list) or not accounts_raw:
        return None

    def _f(v: Any) -> float:
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def _pick(a: dict[str, Any], cycle_key: str, base_key: str) -> float:
        # 国内版套餐：CapacityRemainPrecise 是套餐总额剩余，CycleCapacityRemainPrecise
        # 才是当前周期真正可用余额（实测体验版 CapacityRemain=500，但本周期只剩 474.09）。
        if a.get(cycle_key) is not None:
            return _f(a.get(cycle_key))
        return _f(a.get(base_key))

    items = []
    total_remain = 0.0
    total_size = 0.0
    for a in accounts_raw:
        if not isinstance(a, dict):
            continue
        remain = _pick(a, "CycleCapacityRemainPrecise", "CapacityRemainPrecise")
        size = _pick(a, "CycleCapacitySizePrecise", "CapacitySizePrecise")
        total_remain += remain
        total_size += size
        cycle = a.get("CycleEndTime")
        items.append({
            "PackageName": a.get("PackageName"),
            "CapacityRemainPrecise": remain,
            "CapacitySizePrecise": size,
            "CycleCapacityRemainPrecise": remain,
            "CycleCapacitySizePrecise": size,
            "CycleEndTime": str(cycle) if cycle is not None else None,
        })
    usage_ratio = ((total_size - total_remain) / total_size) if total_size > 0 else 0.0
    usage_ratio = max(0.0, min(1.0, usage_ratio))
    return {
        "accounts": items,
        "total_remain": total_remain,
        "total_size": total_size,
        "usage_ratio": round(usage_ratio, 4),
    }


async def _fetch_credits(state: ProxyState) -> dict[str, Any]:
    """调用计费接口；403（国内 code 10085）或网络错误时返回 unavailable 结果。

    国内版必须走 https://www.codebuddy.cn/billing/meter/get-user-resource 的
    /v2 前缀（/v2/billing/meter/get-user-resource），且缺 User-Agent:
    CodeBuddy/... + X-Client-Platform: web 时上游会返回 403 code 10085 / 401。
    """
    fetched_at = int(time.time())
    pool = getattr(state, "pool", None)
    # 多账号模式下，state.client 可能只是旧的默认 session（重新登录后已失效）；
    # 优先取号池里第一个启用的账号，并先非交互式刷新/校验该账号 token。
    auth_acc = None
    if pool is not None:
        for acc in (getattr(pool, "accounts", None) or []):
            c = getattr(acc, "client", None)
            if c is not None and getattr(acc, "enabled", True):
                auth_acc = acc
                break
    if auth_acc is not None:
        try:
            await asyncio.to_thread(pool._ensure_client_auth, auth_acc)
            auth_client = auth_acc.client
        except Exception as exc:
            return {"available": False, "status": "unavailable",
                    "error": f"auth_failed: {exc}"[:200], "fetched_at": fetched_at}
    else:
        try:
            if state.mock_dir is None:
                await asyncio.to_thread(state.client.ensure_authenticated, open_browser=False)
            auth_client = state.client
        except Exception as exc:
            return {"available": False, "status": "unavailable",
                    "error": f"auth_failed: {exc}"[:200], "fetched_at": fetched_at}
    realm = getattr(pool, "realm", None)
    endpoint = str(getattr(auth_client, "endpoint", "") or "")
    platform = str(getattr(auth_client, "platform", "") or "")
    if realm not in ("cn", "globe"):
        realm = "globe" if ("workbuddy.ai" in endpoint or platform == "workbuddy-ai") else "cn"
    if realm == "cn":
        cfg = getattr(pool, "cfg", None) or {}
        base = str(cfg.get("billing_base") or "https://www.codebuddy.cn").rstrip("/")
        url = base + "/v2/billing/meter/get-user-resource"
        headers = {**auth_client.auth_headers(), "Content-Type": "application/json",
                   "Accept": "application/json", "User-Agent": "CodeBuddy/1.0.0",
                   "X-Client-Platform": "web"}
    else:
        url = auth_client.endpoint + "/billing/meter/get-user-resource"
        headers = {**auth_client.auth_headers(), "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=30.0), trust_env=False) as client:
            resp = await client.post(url, headers=headers, json={})
    except httpx.HTTPError as exc:
        return {"available": False, "status": "unavailable", "error": str(exc)[:200],
                "fetched_at": fetched_at}
    text = resp.text[:500]
    if resp.status_code != 200:
        return {"available": False, "status": "unavailable", "http_status": resp.status_code,
                "detail": text, "fetched_at": fetched_at}
    try:
        payload = resp.json()
    except ValueError:
        return {"available": False, "status": "unavailable", "http_status": resp.status_code,
                "detail": text, "fetched_at": fetched_at}
    parsed = _parse_credits_payload(payload)
    if parsed is None:
        return {"available": False, "status": "unavailable", "http_status": resp.status_code,
                "detail": text, "fetched_at": fetched_at}
    return {"available": True, "status": "ok", **parsed, "fetched_at": fetched_at}


@app.get("/v1/credits")
async def get_credits(refresh: int = 0):
    """额度查询：结果缓存 60 秒（避免频繁打计费接口触发风控），?refresh=1 强制刷新。"""
    state = get_state()

    now = time.time()
    cached = state._credits_cache
    if not refresh and cached and (now - cached["fetched_at"]) < 60:
        data = dict(cached["payload"])
        from_cache = True
    else:
        data = await _fetch_credits(state)
        state._credits_cache = {"fetched_at": now, "payload": data}
        from_cache = False
        if data.get("available") and data.get("total_remain") is not None:
            state._credits_total_remain = float(data["total_remain"])

    data = dict(data)
    data["cached"] = from_cache

    # 消耗速率告警（实时计算；只告警不拒绝）。
    # 有 credits 数据时按 credits 与 total_remain 比较，否则按 tokens 与兜底阈值比较，
    # 两个单位不能混。
    window_tokens, window_credits = state.burn_window()
    if data.get("available") and data.get("total_remain") is not None and window_credits > 0:
        window = window_credits
        threshold = float(data["total_remain"]) * state.credit_burn_threshold
        unit = "credits"
    else:
        window = window_tokens
        threshold = float(BURN_FALLBACK_TOKENS)
        unit = "tokens"
    data["burn_warning"] = window > threshold
    data["burn_unit"] = unit

    if not data.get("available"):
        # 国内端点 403 等场景：只返回本地已知信息并标注 unavailable
        data["local"] = {
            "endpoint": state.client.endpoint,
            "platform": state.client.platform,
            "window_burn_tokens": window_tokens,
            "window_burn_credits": round(window_credits, 3),
            "burn_unit": unit,
            "burn_threshold": threshold,
            "credit_burn_threshold": state.credit_burn_threshold,
            "window_seconds": 600,
        }
    return data


# ============================================================================
# 端点：/v1/chat/completions
# ============================================================================

def _request_session_key(request: Request) -> str | None:
    """客户端显式会话标识（仅使用会话级 header，不把用户级 user_id 当会话）。"""
    for key in ("x-session-id", "session_id", "x-conversation-id",
                "x-client-session-id", "x-claude-code-session-id"):
        value = (request.headers.get(key) or "").strip()
        if value:
            return value[:200]
    return None


async def _read_json_object(request: Request) -> dict[str, Any]:
    """读取 JSON 对象请求体，非法 JSON / 非对象统一返回 400 而不是 500。"""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail={
            "error": {"message": "请求体必须是合法 JSON", "type": "invalid_request"}})
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail={
            "error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request"}})
    return payload


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = get_state()
    body = await _read_json_object(request)
    
    log_client_request("POST", "/v1/chat/completions", body)
    diagnostic("request", protocol="openai", **body_summary(body))
    
    return await forward_chat(body, "openai", session_key=_request_session_key(request))


# ============================================================================
# 端点：/v1/responses
# ============================================================================

@app.post("/v1/responses")
async def create_response(request: Request):
    state = get_state()
    body = await _read_json_object(request)

    # 调试：CODEBUDDY_DUMP_REQ=1 时把客户端原始请求体落盘，用于定位
    # "Codex 走 responses 必失败 / 手动复现却成功" 这类请求体差异问题。
    if os.getenv("CODEBUDDY_DUMP_REQ"):
        try:
            dump_dir = pathlib.Path("logs/req-dump")
            dump_dir.mkdir(parents=True, exist_ok=True)
            (dump_dir / f"req-{int(time.time()*1000)}.json").write_text(
                json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # 落盘失败不能影响正常请求
            diagnostic("req_dump_failed", error=str(exc))

    log_client_request("POST", "/v1/responses", body)
    
    # 转换 Responses → Chat
    chat_body = responses_request_to_chat(body)
    
    # 消息压缩优化（如果启用）
    if state.enable_optimize_context and HAS_PROJECTION:
        chat_body, proj_stats = project_responses_chat_body(chat_body)
        diagnostic("projection_applied", protocol="responses", **proj_stats)
    
    diagnostic("request", protocol="responses", **body_summary(chat_body))
    
    return await forward_chat(chat_body, "responses", original=body, session_key=_request_session_key(request))


# ============================================================================
# 端点：/v1/messages
# ============================================================================

@app.post("/v1/messages")
async def create_message(request: Request):
    state = get_state()
    body = await _read_json_object(request)
    
    log_client_request("POST", "/v1/messages", body)
    
    # 转换 Anthropic → Chat
    chat_body = anthropic_to_chat(body)
    diagnostic("request", protocol="anthropic", **body_summary(chat_body))
    
    return await forward_chat(chat_body, "anthropic", original=body, session_key=_request_session_key(request))


# ============================================================================
# 核心：转发请求到上游
# ============================================================================

def _try_recover_session(state: "ProxyState", account: Any) -> bool:
    """会话被上游撤销后，尝试用 refreshToken 自动救回。

    ## 为什么值得一试

    上游的 refreshToken 是**一次性**的：一次成功刷新就轮换出新的 RT。
    这带来一个反直觉的局面 —— 上游撤销的往往只是**accessToken 所在的
    那次会话**，而 refreshToken 可能仍然是好的（比如同一账号在别处登录，
    旧会话被踢掉，但轮换出去的 RT 尚未被用掉）。此时自动 refresh 就能救回，
    不必让用户重新走浏览器授权。

    refresh 失败（12153 / invalid_grant）才说明 RT 也被作废了 —— 那才需要
    重新授权。

    返回 True 表示已刷新成功（token 已换新），调用方可以重试请求。
    """
    client = getattr(account, "client", None)
    if client is None:
        return False
    refresh = getattr(client, "refresh", None)
    if not callable(refresh):
        return False
    try:
        ok = bool(refresh())
    except Exception as exc:
        diagnostic("session_recover_failed", account_id=getattr(account, "id", ""),
                   error=str(exc)[:200])
        return False
    if ok:
        diagnostic("session_recovered", account_id=getattr(account, "id", ""))
    return ok


def _build_upstream_headers(
    state: "ProxyState",
    client: Any,
    upstream_body: dict[str, Any],
    conv_id: str,
) -> tuple[str, dict[str, str]]:
    """按选中的账号客户端构造上游 URL 与请求头。"""
    url = client.endpoint + "/v2/chat/completions"
    model = upstream_body.get("model", "")
    finger_headers = official_ide_headers(
        model, conv_id, client.platform, device_token=state.device_token or ""
    )
    msg_id = _hex32()
    req_id = _hex32()
    trace_id = state.get_trace_id(conv_id)
    span_id = _hex16()

    if client.platform == "workbuddy-ai":
        # 国际版：对齐官方 chat 抓包指纹（WorkBuddy/5.5.2，2026-09-25 两次实测）
        client_headers = {
            "user-agent": INTL_CLIENT_UA,
            "x-ide-name": "WorkBuddy",
            "x-ide-type": "WorkBuddy",
            "x-ide-version": INTL_IDE_VERSION,
            "x-agent-intent": "craft",
            "x-agent-purpose": "conversation",
            "x-agent-type": "main",
            "x-private-data": "true",
            "x-codebuddy-request": "1",
            "x-product": "SaaS",
            "x-conversation-id": conv_id,
            "accept": "application/json",
        }
    else:
        # 国内：CodeBuddyIDE/4.12.0 指纹（不引入行为变化）
        client_headers = {
            "user-agent": f"CodeBuddyIDE/{OFFICIAL_IDE_VERSION} CodeBuddy/{OFFICIAL_IDE_VERSION}",
            "x-ide-name": "CodeBuddyIDE",
            "x-ide-type": "CodeBuddyIDE",
            "x-ide-version": OFFICIAL_IDE_VERSION,
            "x-product": "SaaS",
            "x-product-code": "codebuddy",
            "x-product-version": OFFICIAL_IDE_VERSION,
            "x-env-id": "production",
            "x-agent-intent": "craft",
            "x-model-id": model,
            "x-conversation-id": conv_id,
        }

    base_headers = {
        **client.auth_headers(),
        "Content-Type": "application/json",
        **client_headers,
        "x-conversation-message-id": msg_id,
        "x-conversation-request-id": req_id,
        # 会话级 X-Session-ID（官方 genie 扩展的做法）：取会话标识去掉连字符。
        # ⚠️ 必须是**会话级**而非账号级 —— 官方每次会话新生成；用账号级常量
        # 会让一个账号的所有会话共用同一个 session id，反而更异常。
        "x-session-id": session_id_header_value(conv_id),
        # 官方国际版 chat：X-Request-ID 与 X-Conversation-Message-ID 同值；
        # 国内版：X-Request-ID 与 X-Conversation-Request-ID 同值。按平台对齐。
        "x-request-id": msg_id if client.platform == "workbuddy-ai" else req_id,
        "x-b3-traceid": trace_id,
        "x-b3-spanid": span_id,
        "x-b3-parentspanid": state.get_parent_span_id(conv_id, span_id),
        "x-b3-sampled": "1",
        "b3": f"{trace_id}-{span_id}-1",
        "x-trace-id": trace_id,
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "x-root-request-id": req_id,
        "x-requested-with": "XMLHttpRequest",
    }
    if client.platform != "workbuddy-ai":
        # 国内独有头（国际版官方 chat 不带这些，不加）
        base_headers["accept"] = "*/*"
        base_headers["sec-fetch-mode"] = "cors"
        base_headers["monitor_httpsendtime"] = str(int(time.time() * 1000))
        base_headers["x-request-trace-id"] = str(uuid.uuid4())
    # 合并指纹 headers：跳过与 base_headers 大小写冲突的键（避免 httpx 双发拼接）
    base_keys_lower = {k.lower() for k in base_headers}
    for k, v in finger_headers.items():
        if k.lower() not in base_keys_lower:
            base_headers[k] = v
    return url, base_headers


async def forward_chat(
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None = None,
    session_key: str | None = None,
) -> StreamingResponse | JSONResponse:
    """转发 chat 请求到 CodeBuddy 上游，支持流式和非流式（多账号池调度）。"""
    state = get_state()
    
    # 用原始请求的 stream 意图（协议适配器可能改写 stream 字段，
    # 但客户端的真实意图永远以 original 为准；openai 协议 original 为 None，退回 body）
    source = original if original is not None else body
    stream = bool(source.get("stream"))
    upstream_body = dict(body)
    # 客户端可能把 /v1/models 里带倍率后缀的 id 原样回传（"fast-model (x0.34)"），
    # 也可能带 [1M] 上下文标记；转发前统一还原成上游真 id。
    if "model" in upstream_body:
        raw_model = upstream_body.get("model")
        normalized = _normalize_model_id(raw_model)
        if normalized != raw_model:
            diagnostic("model_id_normalized", protocol=protocol,
                       from_model=raw_model, to_model=normalized)
            upstream_body["model"] = normalized
    conv_id = state.get_conversation_id(upstream_body, raw_body=source, session_key=session_key)
    
    diagnostic("upstream_request", protocol=protocol, conv_id=conv_id, **body_summary(body))
    
    # 多账号池：按会话粘性 + 轮询选账号，自动跳过停用 / 冷却 / 超过自定义限额的账号
    model = upstream_body.get("model", "") or ""
    account, client = await asyncio.to_thread(state.acquire_account, conv_id, model)
    
    # P2 熔断（默认关闭）：开启时冷却期内快速失败，不打上游
    tripped, remaining = state.breaker_check(client.endpoint, model)
    if tripped:
        seconds = max(1, math.ceil(remaining))
        diagnostic("circuit_breaker_reject", endpoint=client.endpoint, model=model,
                   remaining_seconds=round(remaining, 1))
        raise HTTPException(
            status_code=429,
            detail={
                "error": {
                    "message": f"熔断中，剩余 {seconds}s（上游限频），请稍后重试或切换模型",
                    "type": "circuit_breaker",
                    "retry_after": seconds,
                }
            },
            headers={"Retry-After": str(seconds)},
        )
    
    # 海外 WorkBuddy AI 要求首条消息必须是 system prompt
    endpoint = client.endpoint.lower()
    overseas = (
        "workbuddy" in endpoint
        or "codebuddy.ai" in endpoint
        or "workbuddy.ai" in endpoint
        or client.platform.lower() == "workbuddy-ai"
    )
    if overseas:
        messages = upstream_body.get("messages") or []
        if not messages or messages[0].get("role") != "system":
            upstream_body["messages"] = [
                {"role": "system", "content": "You are a helpful assistant."},
                *messages,
            ]
    
    # 限制 tools 数量防止上游拒绝 (CodeBuddy 限制约 30-50 个工具)
    original_tool_count = len(upstream_body.get("tools", []))
    MAX_TOOLS = 30
    if original_tool_count > MAX_TOOLS:
        upstream_body["tools"] = upstream_body["tools"][:MAX_TOOLS]
        diagnostic("tools_truncated", 
                  original_count=original_tool_count,
                  truncated_count=MAX_TOOLS,
                  reason="Upstream API tool limit")
    
    # 官方 IDE 默认 max_tokens（客户端未指定时）
    if not upstream_body.get("max_tokens"):
        upstream_body["max_tokens"] = 393216
    
    # glm-5.1 必须显式携带 reasoning_effort，否则上游返回
    # code 11150 "the reasoning effort value is not supported by the current model"。
    if upstream_body.get("model") == "glm-5.1":
        upstream_body.setdefault("reasoning_effort", "medium")
    
    # 应用脱敏处理
    if state.enable_desensitize:
        upstream_body = desensitize_body(upstream_body, compact_harness=True)
    
    # 始终以流式方式请求上游（聚合或转发）
    upstream_body["stream"] = True
    upstream_body.setdefault("stream_options", {"include_usage": True})
    
    # previous_response_id 会话延续：客户端未显式指定时，链式传递上一轮上游响应 id
    prev_resp_id = state.peek_previous_response_id(conv_id)
    if prev_resp_id and not upstream_body.get("previous_response_id"):
        upstream_body["previous_response_id"] = prev_resp_id
    
    
    url, headers = _build_upstream_headers(state, client, upstream_body, conv_id)
    
    # P2 全局限速 + 随机抖动：排队等待而非拒绝（发起上游请求前）
    await state.rate_limiter.acquire()
    
    if stream:
        # 流式：直接转发（账号已在入口选定；限频/失败会在该账号上标记冷却）
        return StreamingResponse(
            stream_upstream(url, headers, upstream_body, protocol, original,
                            client=client, account=account,
                            failover={"state": state, "conv_id": conv_id,
                                      "tried_accounts": {account.id}}),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "close"}
        )
    else:
        # 非流式：聚合后返回。两类重试：
        # 1) 账号被上游限频（6004/429）→ 换下一个账号（多账号池）
        # 2) 瞬时拒绝（HTTP 200 但一帧都没给）→ 换模型重试一次（复用同一会话身份）
        tried_accounts = {account.id}
        model_retry_left = 1
        while True:
            try:
                collected = await collect_upstream(url, headers, upstream_body, protocol,
                                                   client=client, account=account)
            except HTTPException as exc:
                msg = _http_exception_message(exc)
                # 可换号重试的三类：
                #   * 上游限频（6004/429）
                #   * 账号被封（403 + code 11140）—— collect_upstream 里已把它
                #     统一转成 429 + type=account_banned
                #   * 会话被撤销（401 + Session has been revoked）
                retry_with_other_account = (
                    is_rate_limit_error(msg)
                    or is_account_banned(msg)
                    or is_session_revoked(msg)
                    or (isinstance(exc.detail, dict)
                        and (exc.detail.get("error") or {}).get("type")
                        in ("account_banned", "session_revoked"))
                )
                if retry_with_other_account and len(tried_accounts) < max(1, len(state.pool.accounts)):
                    nxt = await asyncio.to_thread(
                        state.pool.acquire_excluding, tried_accounts, conv_id=conv_id, model=model)
                    if nxt is not None:
                        account, client = nxt
                        tried_accounts.add(account.id)
                        url, headers = _build_upstream_headers(state, client, upstream_body, conv_id)
                        diagnostic("account_failover_retry", protocol=protocol,
                                   account_id=account.id, model=model)
                        continue
                raise
            frames = int(collected.pop("_upstream_frames", 0) or 0)
            alt = _pick_retry_model(state, upstream_body.get("model", "")) if (frames == 0 and model_retry_left > 0) else None
            if frames > 0 or not alt:
                # 内部字段不外泄
                collected.pop("_upstream_frames", None)
                return JSONResponse(content=convert_nonstream(collected, protocol, original))
            model_retry_left -= 1
            diagnostic("upstream_transient_reject_retry",
                       protocol=protocol, from_model=upstream_body.get("model", ""), to_model=alt)
            upstream_body["model"] = alt
            # x-model-id 仅国内版存在，随模型同步
            if "x-model-id" in headers:
                headers["x-model-id"] = alt
            # 上游拒收时不要留上一轮的 previous_response_id（否则换模型也会被拒）
            upstream_body.pop("previous_response_id", None)

# ============================================================================
# 异步流式转发（核心改进）
# ============================================================================

# 流式防护上限。
#
# 超时策略：header 超时管连接/TLS/首字节，idle 超时管「每次读之间」，
# **故意不设总时长和 chunk 数上限**——数据在流就不杀，静默才杀。
# httpx 的 read=300s 正是「每次读之间」的语义，即 idle 超时。
#
# 我们曾反过来做错过：加过 600s 总时长 + 500 连续空 chunk 上限，结果把
# reasoning_effort=high 的长思考阶段（实测 500+ chunk 只流 reasoning_content）
# 误判为上游卡死并掐断，直接造成「对话一半失败」。故这里只留资源护栏，
# 不用来判断「流是否健康」。
STREAM_MAX_BUFFERED_BYTES = 64 * 1024 * 1024   # 单条流累计行字节上限（内存护栏）
STREAM_IDLE_READ_S = 300.0                     # 每次读之间的超时（= httpx read）

# 消耗速率告警的兜底阈值（单位：tokens / 10 分钟）。
# 仅在拿不到上游 credits 时使用（国内计费接口 403 code 10085）。
# 定这个值的依据：AI 编码会话单次请求常见 1~5 万 token（大 system prompt +
# 代码上下文），10 分钟窗口内几十次请求约几十万 token。1,000,000 之上才算
# 异常（比如死循环重试、忘记截断的上下文）。
# 曾经这里是 500 —— 一次真实请求就爆表，用户误以为网关"过于保守"。
BURN_FALLBACK_TOKENS = 1_000_000


class StreamWatchdogError(Exception):
    """流式防护触发：单条流占用资源超限。"""


async def stream_upstream(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None,
    client: Any = None,
    account: Any = None,
    failover: dict[str, Any] | None = None,
):
    """异步流式转发上游响应到客户端。
    
    关键改进：
    1. 使用 httpx.AsyncClient 异步请求
    2. aiter_lines() 自动处理行分割和超时
    3. 记录流开始/进度/完成日志
    """
    state = get_state()
    client = client or state.client
    stream_start_time = time.time()
    conv_id = (headers or {}).get("x-conversation-id") or ""
    
    # 【日志】流开始
    state.write_log("stream_started", protocol=protocol, timestamp=stream_start_time)
    diagnostic("stream_started", protocol=protocol)
    
    
    response_id = "resp_" + uuid.uuid4().hex
    anthropic_state = AnthropicStreamConverter(
        (original or {}).get("model", "default")
    ) if protocol == "anthropic" and AnthropicStreamConverter else None
    
    # Responses 协议转换器
    responses_state = ResponsesStreamConverter(
        model=body.get("model", "auto")
    ) if protocol == "responses" and ResponsesStreamConverter else None
    
    # DSML 缓冲区（用于处理可能的文本标记格式工具调用）
    dsml_buffer = DSMLStreamBuffer()
    
    emitted_response_created = False
    response_text = ""
    response_text_started = False
    # 协议结束事件（response.completed / message_stop）是否已下发，防止重复收尾
    finish_emitted = False
    chunk_count = 0
    done_seen = False
    upstream_response_id: str | None = None
    upstream_usage: dict[str, Any] | None = None
    raw_chunks: list[bytes] = []
    last_progress_log = stream_start_time
    detected_tool_calls = []
    buffered_bytes = 0
    try:
        # 异步HTTP客户端：timeout=None 依赖TCP超时
        # 使用合理的超时配置：连接超时30s，读取超时300s
        timeout_config = httpx.Timeout(30.0, read=300.0)
        payload, extra_headers = _prepare_upstream_payload(body)
        async with httpx.AsyncClient(timeout=timeout_config, trust_env=False) as http_client:
            # 流式请求在返回首字节之前也可以做多账号 failover：
            # 首包前遇到 429/限频/5xx 时，在当前账号上标记并将请求重放到下一个账号，
            # 避免流式客户端因为恰好命中冷却账号而直接失败。
            while True:
                request_headers = {**headers, **extra_headers}
                upstream_request = _strip_http_framework_noise(
                    http_client.build_request("POST", url, headers=request_headers, content=payload),
                    client.platform,
                )
                # httpx 的 send() 是协程：await 后手动 aclose（stream=True 必须关，
                # 否则连接与 SSE 缓冲区不会释放）。不能用 async with 包 send()。
                resp = await http_client.send(upstream_request, stream=True)
                if resp.status_code == 200:
                    break

                error_body = await resp.aread()
                error_text = error_body.decode("utf-8", "replace")
                endpoint = client.endpoint
                model = body.get("model", "")
                retry_after: int | None = None
                rate_limited = resp.status_code == 429 or is_rate_limit_error(error_text)
                if rate_limited:
                    # 上游限频不一定用 429：6004 有时夹在 400/403 响应里。
                    # 只要识别出限频文案就冷却该账号（多账号池会换号）。
                    reset_at = UpstreamCircuitBreaker.parse_reset_at(error_text)
                    state.breaker_trip(endpoint, model, reset_at, reason="upstream rate limit")
                    if account is not None:
                        state.pool.note_rate_limit(account.id, error_text)
                    if reset_at is None:
                        reset_at = time.time() + 300.0
                    retry_after = max(1, math.ceil(reset_at - time.time()))
                elif resp.status_code >= 500:
                    if account is not None:
                        state.pool.note_error(account.id, f"HTTP {resp.status_code}: {error_text[:200]}")
                    state.breaker_note_5xx(endpoint, model)
                elif resp.status_code == 401 and account is not None:
                    # 401 细分：会话被上游撤销 ≠ token 过期。
                    # 真正原因在 WWW-Authenticate 头：
                    #   error="invalid_token",
                    #   error_description="Session has been revoked, please login again"
                    #
                    # ⚠️ 单次 401 **不立刻判死**：可能是网关抖动，也可能是 token
                    # 轮换竞态。正确处置是「先试一次 refresh 救回」；救不回时
                    # 只累计连续失败计数，达阈值才标记需重新授权（社区实现
                    # patch 0024 auth-rejected-auto-disable 同口径）。
                    revoked_hint = (resp.headers.get("www-authenticate") or "")
                    probe = f"{revoked_hint} {error_text}"
                    if is_session_revoked(probe):
                        recovered = _try_recover_session(state, account)
                        if recovered:
                            diagnostic("upstream_session_recovered", protocol=protocol,
                                       account_id=account.id)
                            error_message = "会话已被撤销，已通过刷新令牌自动恢复"
                        else:
                            dead = state.pool.note_session_revoked(account.id, probe)
                            error_message = revoked_session_message(probe)
                            diagnostic("upstream_session_revoked", protocol=protocol,
                                       account_id=account.id, confirmed=dead)
                    else:
                        state.pool.note_error(account.id, f"HTTP 401: {revoked_hint or error_text[:200]}")
                        error_message = f"Upstream API error (HTTP 401): {error_text[:200]}"
                elif resp.status_code == 403 and account is not None:
                    # 403 + code 11140 = **账号被上游风控封禁**（不是请求问题）。
                    #
                    #   {"code":11140,"msg":"request illegal",
                    #    "displayMsg":{"zh":"账号存在异常行为，已被限制使用"}}
                    #
                    # 这类错误换请求没用、换模型没用，只有**换账号**有用。
                    # 线上事故（2026-12-29 12:14）：Globe 号池里 45cd4be4 被封、
                    # default 正常，但因为 403 不在 failover 触发条件里，
                    # 连发 8 次全部 403 —— 健康账号被白白浪费。
                    #
                    # 注意：11128（模型不存在 / 请求体不合法）也会带
                    # "request illegal" 措辞，但那是**请求级**错误，换账号
                    # 只会同样失败 —— 所以必须用 is_account_banned 精确判定，
                    # 不能只看 403 或只看 "request illegal"。
                    if is_account_banned(error_text):
                        state.pool.note_account_banned(account.id, error_text)
                        diagnostic("upstream_account_banned", protocol=protocol,
                                   account_id=account.id)
                        error_message = account_banned_message(error_text)
                    else:
                        state.pool.note_error(
                            account.id, f"HTTP {resp.status_code}: {error_text[:200]}")
                        error_message = f"Upstream API error (HTTP {resp.status_code}): {error_text[:200]}"
                elif account is not None:
                    state.pool.note_error(account.id, f"HTTP {resp.status_code}: {error_text[:200]}")

                diagnostic("upstream_error", protocol=protocol,
                    status=resp.status_code,
                    detail=error_text[:500])

                # 首包前可重试错误：换下一个账号再试。
                # 401 且会话被撤销时也要换号——被撤销的只是这一个账号的会话。
                # 403 且账号被封（11140）时同样要换号——被封的只是这一个账号。
                session_revoked = resp.status_code == 401 and is_session_revoked(
                    f"{resp.headers.get('www-authenticate') or ''} {error_text}")
                account_banned = resp.status_code == 403 and is_account_banned(error_text)
                if failover is not None and (rate_limited or resp.status_code >= 500
                                            or session_revoked or account_banned):
                    f_state = failover.get("state") or state
                    tried = failover.get("tried_accounts")
                    f_pool = getattr(f_state, "pool", None)
                    can_retry = tried is not None and f_pool is not None
                    if can_retry:
                        with f_pool._lock:
                            enabled_count = sum(1 for a in f_pool.accounts if a.enabled)
                        can_retry = len(tried) < max(1, enabled_count)
                    if can_retry:
                        try:
                            nxt = await asyncio.to_thread(
                                f_pool.acquire_excluding, tried,
                                conv_id=failover.get("conv_id"), model=model)
                        except Exception as exc:
                            diagnostic("account_failover_error", protocol=protocol, error=str(exc)[:200])
                            nxt = None
                        if nxt is not None:
                            await resp.aclose()
                            account, client = nxt
                            tried.add(account.id)
                            url, headers = _build_upstream_headers(
                                f_state, client, body, failover.get("conv_id") or "")
                            diagnostic("account_failover_retry", protocol=protocol,
                                       account_id=account.id, model=model)
                            continue

                # 没有可用备用账号：按协议返回结构化错误
                if not session_revoked:
                    error_message = f"Upstream API error (HTTP {resp.status_code}): {error_text[:200]}"
                if protocol == "responses":
                    error_event = {
                        "type": "error",
                        "error": {
                            "type": "server_error",
                            "message": error_message,
                            "code": resp.status_code,
                            "details": error_text[:500],
                        },
                    }
                    if retry_after is not None:
                        error_event["error"]["retry_after"] = retry_after
                    yield f"event: error\ndata: {json.dumps(error_event, ensure_ascii=False)}\n\n".encode()
                elif protocol == "anthropic":
                    error_event = {
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": error_message,
                        },
                    }
                    if retry_after is not None:
                        error_event["error"]["retry_after"] = retry_after
                    yield f"event: error\ndata: {json.dumps(error_event, ensure_ascii=False)}\n\n".encode()
                else:
                    error_chunk = {
                        "error": {
                            "message": error_message,
                            "type": "session_revoked" if session_revoked else "upstream_error",
                            "code": resp.status_code,
                            "details": error_text[:500],
                        }
                    }
                    if retry_after is not None:
                        error_chunk["error"]["retry_after"] = retry_after
                    if session_revoked:
                        error_chunk["error"]["needs_reauth"] = True
                    yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n".encode()
                return

            try:
                if account is not None:
                    state.pool.note_success(account.id)
                state.breaker_note_success(client.endpoint, body.get("model", ""))
                diagnostic("upstream_response", protocol=protocol, status=resp.status_code)
                
                # 异步迭代行（自动处理超时和分块）
                async for line in resp.aiter_lines():
                    # 【日志】进度记录
                    if chunk_count > 0 and chunk_count % 10 == 0:
                        now = time.time()
                        if now - last_progress_log >= 5:
                            diagnostic("stream_progress", protocol=protocol,
                                chunks=chunk_count,
                                elapsed=round(now - stream_start_time, 2))
                            last_progress_log = now

                    # 【资源护栏】只防内存失控，不用来判断流是否健康。
                    # 上游只要持续吐字节就算健康（无总时长 / 无 chunk 数上限）；
                    # 真正静默时由 httpx read 超时兜底。
                    if buffered_bytes > STREAM_MAX_BUFFERED_BYTES:
                        raise StreamWatchdogError(
                            f"stream exceeded {STREAM_MAX_BUFFERED_BYTES // 1024 // 1024}MB "
                            f"buffered after {chunk_count} chunks"
                        )

                    line = line.strip()
                    # raw_chunks 仅在 --verbose-llm 下才用得到，无条件累积会让
                    # 长流白白吃掉几十 MB 内存。
                    if state.verbose_llm:
                        raw_chunks.append(line.encode("utf-8"))
                    buffered_bytes += len(line)
                    
                    if not line.startswith("data:"):
                        continue
                    
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done_seen = True
                        break
                    
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    # 上游可能在 SSE 流内（HTTP 200 之后）返回错误对象。
                    # 不检查就会静默吞掉，客户端只看到一个空回复——线上
                    # "对话一半卡住"的怀疑原因之一。
                    if isinstance(chunk.get("error"), dict):
                        done_seen = True
                        err_text = _upstream_error_text(chunk["error"])
                        if account is not None and is_rate_limit_error(err_text):
                            state.pool.note_rate_limit(account.id, err_text)
                        yield _upstream_stream_error_frame(
                            chunk["error"], protocol,
                            responses_state, anthropic_state)
                        return

                    chunk_count += 1
                    rid = _extract_upstream_response_id(chunk)
                    if rid:
                        upstream_response_id = rid
                    # P2 消耗监控：include_usage 的末尾 chunk 携带 usage，顺带提取不额外缓冲
                    if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                        upstream_usage = chunk["usage"]
                    
                    # 根据协议转换事件
                    if protocol == "openai":
                        # 提取 content 并通过 DSML 缓冲区处理
                        chunk_content = str(
                            ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                        )
                        
                        if chunk_content:
                            # 使用 DSML 缓冲区处理（清理标记，检测工具调用）
                            cleaned_content, chunk_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 累积清理后的文本
                            if cleaned_content:
                                response_text += cleaned_content
                            
                            # 记录检测到的工具调用（parse_tool_calls 返回 OpenAI 格式：
                            # {"id", "type", "function": {"name", "arguments"}}）
                            if chunk_tool_calls and "choices" in chunk and chunk["choices"]:
                                start_idx = len(detected_tool_calls)
                                detected_tool_calls.extend(chunk_tool_calls)
                                choice = chunk["choices"][0]
                                if not isinstance(choice.get("delta"), dict):
                                    choice["delta"] = {}
                                choice["finish_reason"] = "tool_calls"
                                choice["delta"]["tool_calls"] = [
                                    {
                                        "index": start_idx + idx,
                                        "id": call.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                                        "type": "function",
                                        "function": {
                                            "name": call["function"]["name"],
                                            "arguments": call["function"].get("arguments", "{}")
                                            if isinstance(call["function"].get("arguments"), str)
                                            else json.dumps(call["function"].get("arguments", {}), ensure_ascii=False),
                                        },
                                    }
                                    for idx, call in enumerate(chunk_tool_calls)
                                ]
                            
                            # 修改 chunk 中的 content 为清理后的内容
                            if "choices" in chunk and len(chunk["choices"]) > 0:
                                if "delta" not in chunk["choices"][0]:
                                    chunk["choices"][0]["delta"] = {}
                                chunk["choices"][0]["delta"]["content"] = cleaned_content
                        
                        # 已检测到 DSML 工具调用时，若上游最终给出 stop，改成 tool_calls；
                        # 不在后续 chunk 里重复附带 tool_calls（避免重复调用和新 id）。
                        if detected_tool_calls and chunk.get("choices"):
                            choice = chunk["choices"][0]
                            if choice.get("finish_reason"):
                                choice["finish_reason"] = "tool_calls"
                        
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                    
                    elif protocol == "responses" and responses_state:
                        # 使用 ResponsesStreamConverter 转换事件
                        events = responses_state.feed_chunk(chunk)
                        for event_name, event_data in events:
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    elif protocol == "anthropic" and anthropic_state:
                        # 提取 content 并通过 DSML 缓冲区处理
                        chunk_content = str(
                            ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                        )
                        
                        if chunk_content:
                            # 使用 DSML 缓冲区处理（清理标记，检测工具调用）
                            cleaned_content, chunk_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 累积清理后的文本
                            if cleaned_content:
                                response_text += cleaned_content
                            
                            # 记录检测到的工具调用
                            if chunk_tool_calls:
                                detected_tool_calls.extend(chunk_tool_calls)
                            
                            # ✅ 关键修复：在传递给 AnthropicStreamConverter 之前，先修改 chunk
                            if "choices" in chunk and len(chunk["choices"]) > 0:
                                if "delta" not in chunk["choices"][0]:
                                    chunk["choices"][0]["delta"] = {}
                                # 使用清理后的内容替换原始内容
                                chunk["choices"][0]["delta"]["content"] = cleaned_content
                            
                            # 如果检测到工具调用，添加 tool_calls 字段
                            if chunk_tool_calls and dsml_buffer.should_emit_tool_calls():
                                if "choices" in chunk and len(chunk["choices"]) > 0:
                                    chunk["choices"][0]["finish_reason"] = "tool_calls"
                                    chunk["choices"][0]["delta"]["tool_calls"] = [
                                        {
                                            "index": idx,
                                            "id": call.get("id", f"call_{uuid.uuid4().hex[:24]}"),
                                            "type": "function",
                                            "function": {
                                                "name": call["function"]["name"],
                                                "arguments": call["function"]["arguments"]
                                            }
                                        }
                                        for idx, call in enumerate(chunk_tool_calls)
                                    ]
                        
                        # 转换为 Anthropic 事件（此时 chunk 已经被清理）
                        events = anthropic_state.feed_chunk(chunk)
                        for event_name, event_data in events:
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                
                # 把 DSML 缓冲区里滞留的内容补发出去。
                # 缓冲区为了等完整的工具调用标签会扣住末尾内容，流结束时若不
                # flush，这些内容（未闭合标签、代码里的 '<' 之后的文本）就永久
                # 丢失——表现为「长任务输出被截断」，且每个客户端都会中招。
                tail_text = dsml_buffer.flush()
                if tail_text:
                    response_text += tail_text
                    if protocol == "openai":
                        chunk = {
                            "id": "chatcmpl-" + uuid.uuid4().hex,
                            "object": "chat.completion.chunk",
                            "created": now_s(),
                            "model": body.get("model", ""),
                            "choices": [{"index": 0, "delta": {"content": tail_text},
                                         "finish_reason": None}],
                        }
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                    elif protocol == "anthropic" and anthropic_state:
                        for event_name, event_data in anthropic_state.feed_chunk({
                            "choices": [{"index": 0, "delta": {"content": tail_text},
                                         "finish_reason": None}]
                        }):
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    elif protocol == "responses" and responses_state:
                        for event_name, event_data in responses_state.feed_chunk({
                            "choices": [{"index": 0, "delta": {"content": tail_text},
                                         "finish_reason": None}]
                        }):
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()

                # 发送结束事件。finish_emitted 保证整个流只结束一次：
                # 正常路径结束后若 aclose()/尾部读取再抛 TransportError，
                # 下面的恢复分支不会重复补发 completed（ResponsesStreamConverter
                # .finish() 自身不是幂等的）。
                if protocol == "responses" and responses_state:
                    if not finish_emitted:
                        finish_emitted = True
                        for event_name, event_data in responses_state.finish():
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()

                elif protocol == "anthropic" and anthropic_state:
                    if not finish_emitted:
                        finish_emitted = True
                        for event_name, event_data in anthropic_state.finish():
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()

                elif protocol == "openai":
                    yield b"data: [DONE]\n\n"

            finally:
                await resp.aclose()

    except StreamWatchdogError as exc:
        # 上游流无法正常结束：主动掐断。若已产出内容，按协议补发结束事件让客户端
        # 正常收尾（内容截断但流程完整）；一帧都没有才回退到结构化错误。
        diagnostic("stream_watchdog_tripped", protocol=protocol, chunks=chunk_count,
            reason=str(exc), elapsed=round(time.time() - stream_start_time, 2))
        state.write_log("stream_watchdog_tripped", protocol=protocol,
            chunks=chunk_count, reason=str(exc))
        state.breaker_note_5xx(client.endpoint, body.get("model", ""))

        message = f"upstream stream stalled: {exc}"
        if protocol == "responses" and responses_state and not finish_emitted:
            if done_seen or getattr(responses_state, "started", False) or responses_state.text:
                finish_emitted = True
                try:
                    for event_name, event_data in responses_state.finish():
                        yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                except Exception as fin_exc:
                    diagnostic("finish_reemit_error", protocol="responses", error=str(fin_exc))
                return
            err_event = {"type": "error", "error": {"type": "server_error", "message": message}}
            yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode()
        elif protocol == "anthropic" and anthropic_state and not finish_emitted:
            if done_seen or getattr(anthropic_state, "text", ""):
                finish_emitted = True
                try:
                    for event_name, event_data in anthropic_state.finish():
                        yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                except Exception as fin_exc:
                    diagnostic("finish_reemit_error", protocol="anthropic", error=str(fin_exc))
                return
            err_event = {"type": "error", "error": {"type": "api_error", "message": message}}
            yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode()
        elif protocol == "openai":
            if response_text:
                yield b"data: [DONE]\n\n"
            else:
                error_chunk = {"error": {"message": message, "type": "upstream_error"}}
                yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n".encode()

    except httpx.TimeoutException as exc:
        # 【日志】超时
        diagnostic("stream_timeout", protocol=protocol, chunks=chunk_count,
            elapsed=round(time.time() - stream_start_time, 2), error=str(exc))
        state.write_log("stream_timeout", protocol=protocol, chunks=chunk_count, error=str(exc))
        yield _upstream_stream_error_frame(
            {"message": f"stream timeout after {chunk_count} chunks", "type": "timeout_error"},
            protocol, responses_state, anthropic_state)

    except httpx.TransportError as exc:
        # 上游传输层中断：连接被重置 / SSE 流意外关闭 / 分块解码失败等。
        # 通常是瞬时网络抖动。两种情形：
        #   1) done_seen=True：尾部 [DONE] 之后连接才关，主体已完整，补发协议级
        #      结束事件静默收尾（否则 Responses 流会被 422 打断）。
        #   2) 中途断裂（incomplete chunked read）：上游在内容发完前就掐断。
        #      若已收到部分内容，最佳努力把已累积的内容作为完整响应补发结束事件
        #      （Responses 返回截断文本但流程正常完成，避免 422）；只有当一帧都没
        #      收到（无可用内容）时才回退到结构化 upstream_error。
        diagnostic("stream_transport_error", protocol=protocol, chunks=chunk_count,
            exc_type=type(exc).__name__, error=str(exc), done_seen=done_seen,
            elapsed=round(time.time() - stream_start_time, 2))
        state.write_log("stream_transport_error", protocol=protocol, chunks=chunk_count,
            exc_type=type(exc).__name__, error=str(exc), done_seen=done_seen)
        if protocol == "responses" and responses_state and not finish_emitted:
            # 已在处理中（收到过文本或已 started）：把已累积内容作为完整响应收尾。
            # 中途断裂时文本是截断的，但比直接 422 更可用，且客户端不会中断。
            if done_seen or getattr(responses_state, "started", False) or responses_state.text:
                finish_emitted = True
                try:
                    for event_name, event_data in responses_state.finish():
                        yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                except Exception as fin_exc:
                    diagnostic("finish_reemit_error", protocol=protocol, error=str(fin_exc))
                return
        elif protocol == "anthropic" and anthropic_state and not finish_emitted:
            if done_seen or getattr(anthropic_state, "text", ""):
                finish_emitted = True
                try:
                    for event_name, event_data in anthropic_state.finish():
                        yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                except Exception as fin_exc:
                    diagnostic("finish_reemit_error", protocol=protocol, error=str(fin_exc))
                return
        # 无可用内容：回退到结构化错误。
        # 必须按协议正确定帧：Responses/Anthropic 用 `event: error` 帧，否则客户端
        # 收到裸 `data:` 会触发 422 格式转换错误（本次报错的根因）。openai 用裸 data。
        message = f"upstream stream interrupted: {type(exc).__name__}: {exc}"
        if protocol == "responses":
            err_event = {
                "type": "error",
                "error": {"type": "server_error", "message": message},
            }
            yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode()
        elif protocol == "anthropic":
            err_event = {
                "type": "error",
                "error": {"type": "api_error", "message": message},
            }
            yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode()
        else:
            error_chunk = {
                "error": {
                    "message": message,
                    "type": "upstream_error",
                }
            }
            yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n".encode()

    except Exception as exc:
        # 【日志】其他错误：保留异常类型与堆栈，便于定位（此前只记 str(exc)，
        # 当异常 __str__ 为空时无从判断根因）。
        import traceback as _tb
        tb_text = _tb.format_exc()
        diagnostic("stream_error", protocol=protocol, chunks=chunk_count,
            exc_type=type(exc).__name__, error=str(exc),
            elapsed=round(time.time() - stream_start_time, 2))
        state.write_log("stream_error", protocol=protocol, chunks=chunk_count,
            exc_type=type(exc).__name__, error=str(exc), traceback=tb_text)
        error_chunk = {
            "error": {
                "message": f"stream error: {type(exc).__name__}: {exc}",
                "type": "internal_error"
            }
        }
        if protocol == "responses":
            yield f"event: error\ndata: {json.dumps(error_chunk, ensure_ascii=False)}\n\n".encode()
        elif protocol == "anthropic":
            err_event = {"type": "error", "error": {"type": "api_error", "message": error_chunk["error"]["message"]}}
            yield f"event: error\ndata: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode()
        else:
            yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n".encode()
    
    finally:
        # previous_response_id 会话延续：仅流正常结束（upstream_done）时记录
        if done_seen and upstream_response_id and conv_id:
            state.record_response_id(conv_id, upstream_response_id)
        
        # P2 消耗监控：流正常结束才计入滑动窗口
        if done_seen and upstream_usage:
            state.record_burn(body.get("model", ""), upstream_usage)
            if account is not None:
                state.pool.record_usage(account.id, upstream_usage)
        
        # 【日志】流完成
        if state.verbose_llm:
            raw_response = b"\n".join(raw_chunks)
            state.write_body_log("upstream_response", raw_response, protocol=protocol,
                                status=200, method="POST", path="/v2/chat/completions")
        
        logged_text = anthropic_state.text if anthropic_state else response_text
        stream_duration = round(time.time() - stream_start_time, 2)
        
        log_upstream_response(protocol, logged_text, stream=True,
                            chunk_count=chunk_count, duration=stream_duration,
                            upstream_done=done_seen)


# ============================================================================
# 异步聚合流式响应
# ============================================================================

async def collect_upstream(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    protocol: str,
    client: Any = None,
    account: Any = None,
) -> dict[str, Any]:
    """聚合上游流式响应为单个 JSON 对象（非流式场景）。"""
    state = get_state()
    client = client or state.client
    conv_id = (headers or {}).get("x-conversation-id") or ""
    
    usage = None
    finish_reason = None
    content = ""
    reasoning_text = ""  # 累积的思考过程（reasoning_content）
    upstream_response_id: str | None = None
    tool_calls_dict: dict[int, dict] = {}  # 使用 dict 按 index 累加
    frame_count = 0  # 实际收到的 data: 帧数（0 = 上游一帧都没给）
    # DSML 缓冲区
    dsml_buffer = DSMLStreamBuffer()
    stream_start_time = time.time()
    
    try:
        # 使用合理的超时配置：连接超时30s，读取超时300s
        timeout_config = httpx.Timeout(30.0, read=300.0)
        payload, extra_headers = _prepare_upstream_payload(body)
        request_headers = {**headers, **extra_headers}
        async with httpx.AsyncClient(timeout=timeout_config, trust_env=False) as http_client:
            upstream_request = _strip_http_framework_noise(
                http_client.build_request("POST", url, headers=request_headers, content=payload),
                client.platform,
            )
            resp = await http_client.send(upstream_request, stream=True)
            try:
                if resp.status_code != 200:
                    error_body = await resp.aread()
                    error_text = error_body.decode("utf-8", "replace")
                    endpoint = client.endpoint
                    model = body.get("model", "")
                    if resp.status_code == 429 or is_rate_limit_error(error_text):
                        # 限频可能以 400/403 夹带 6004 文案出现。统一按 429 抛出，
                        # 让 forward_chat 的多账号 failover 能换下一个账号重试。
                        reset_at = UpstreamCircuitBreaker.parse_reset_at(error_text)
                        state.breaker_trip(endpoint, model, reset_at, reason="upstream rate limit")
                        if account is not None:
                            state.pool.note_rate_limit(account.id, error_text)
                        if reset_at is None:
                            reset_at = time.time() + 300.0
                        raise HTTPException(status_code=429, detail={"error": {
                            "message": error_text[:500] or "upstream rate limited",
                            "type": "upstream_error",
                            "code": 429,
                            "retry_after": max(1, math.ceil(reset_at - time.time())),
                        }})
                    if resp.status_code >= 500:
                        if account is not None:
                            state.pool.note_error(account.id, f"HTTP {resp.status_code}: {error_text[:200]}")
                        state.breaker_note_5xx(endpoint, model)
                    elif resp.status_code == 401 and account is not None:
                        # 401 细分：上游撤销了会话（不是 token 过期，也不是限频）。
                        # 上游用 APISIX 拦截，正文是 HTML 错误页，真正原因在
                        # WWW-Authenticate 头里：
                        #   error="invalid_token",
                        #   error_description="Session has been revoked, please login again"
                        #
                        # ⚠️ 先试一次 refresh 救回（上游撤销的常常只是 accessToken
                        # 那次会话，RT 可能还好好的）；救不回才累计连续失败计数，
                        # 达阈值才标记需重新授权。单次就判死会误杀偶发抖动。
                        revoked_hint = (resp.headers.get("www-authenticate") or "")
                        probe = f"{revoked_hint} {error_text}"
                        if is_session_revoked(probe):
                            recovered = _try_recover_session(state, account)
                            if recovered:
                                diagnostic("upstream_session_recovered", protocol=protocol,
                                           account_id=account.id)
                                raise HTTPException(status_code=401, detail={"error": {
                                    "message": "会话已被撤销，已通过刷新令牌自动恢复，请重试",
                                    "type": "session_recovered",
                                    "code": 401,
                                    "retryable": True,
                                }})
                            dead = state.pool.note_session_revoked(account.id, probe)
                            raise HTTPException(status_code=401, detail={"error": {
                                "message": revoked_session_message(probe),
                                "type": "session_revoked",
                                "code": 401,
                                "needs_reauth": bool(dead),
                            }})
                        state.pool.note_error(account.id, f"HTTP 401: {revoked_hint or error_text[:200]}")
                    elif resp.status_code == 403 and account is not None:
                        # 403 + code 11140 = 账号被上游风控封禁（账号级，非请求级）。
                        # 换请求/换模型都没用，只有换账号有用 —— 所以抛 429 让
                        # forward_chat 的 failover 逻辑换号（和限频同一条路径）。
                        if is_account_banned(error_text):
                            state.pool.note_account_banned(account.id, error_text)
                            diagnostic("upstream_account_banned", protocol=protocol,
                                       account_id=account.id)
                            raise HTTPException(status_code=429, detail={"error": {
                                "message": account_banned_message(error_text),
                                "type": "account_banned",
                                "code": 403,
                                "retryable": True,
                            }})
                        state.pool.note_error(
                            account.id, f"HTTP {resp.status_code}: {error_text[:200]}")
                    elif account is not None:
                        state.pool.note_error(account.id, f"HTTP {resp.status_code}: {error_text[:200]}")
                    raise HTTPException(
                        status_code=resp.status_code,
                        detail={"error": {"message": error_text[:500], "type": "upstream_error"}}
                    )
                
                if account is not None:
                    state.pool.note_success(account.id)
                state.breaker_note_success(client.endpoint, body.get("model", ""))
                
                # 非 SSE 兜底：上游对 stream:false 可能直接回普通 JSON（content-type 非
                # text/event-stream）。此时逐行等 data: 永远等不到，会以 chunk_count=0
                # 的空响应收尾，客户端报 "HTTP 200 but empty/malformed response"。
                # 故先按 content-type 判定，JSON 响应直接整体读入解析。
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype and ctype != "text/event-stream":
                    raw = await resp.aread()
                    try:
                        parsed = json.loads(raw)
                    except json.JSONDecodeError:
                        raise HTTPException(
                            status_code=502,
                            detail={"error": {
                                "message": f"upstream returned {ctype} for a non-streaming request "
                                           f"(unparseable): {raw[:200]!r}",
                                "type": "upstream_error",
                            }},
                        )
                    diagnostic("upstream_nonstream_body", protocol=protocol, content_type=ctype)
                    _msg = (parsed.get("choices") or [{}])[0].get("message") or {}
                    content = _msg.get("content") or ""
                    reasoning_text = _msg.get("reasoning_content") or ""
                    tool_calls_raw = _msg.get("tool_calls")
                    tool_calls = [
                        {
                            "id": tc.get("id", ""),
                            "type": tc.get("type", "function"),
                            "function": {
                                "name": (tc.get("function") or {}).get("name", ""),
                                "arguments": (tc.get("function") or {}).get("arguments", ""),
                            },
                        }
                        for tc in (tool_calls_raw or [])
                        if (tc.get("function") or {}).get("name")
                    ]
                    finish_reason = ((parsed.get("choices") or [{}])[0]).get("finish_reason") or "stop"
                    usage = parsed.get("usage") or usage
                    upstream_response_id = _extract_upstream_response_id(parsed)
                    if upstream_response_id and conv_id:
                        state.record_response_id(conv_id, upstream_response_id)
                    if usage:
                        state.record_burn(body.get("model", ""), usage)
                        if account is not None:
                            state.pool.record_usage(account.id, usage)
                    log_upstream_response(protocol, content, stream=False)
                    return {
                        "id": parsed.get("id") or "chatcmpl-" + uuid.uuid4().hex,
                        "object": "chat.completion",
                        "created": now_s(),
                        "model": body.get("model", "auto"),
                        # 上游确实答复了（哪怕不是 SSE），记 1 帧，避免被当作瞬时拒绝
                        "_upstream_frames": 1,
                        "choices": [{
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": content,
                                "tool_calls": tool_calls if tool_calls else None,
                                **({"reasoning_content": reasoning_text} if reasoning_text else {}),
                            },
                            "finish_reason": finish_reason,
                        }],
                        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    }

                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue

                    data = line[5:].strip()
                    if data == "[DONE]":
                        break

                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    # 上游可能在流内返回错误对象（HTTP 200 之后）。
                    # 不检查就静默吞掉，最终返回空响应。
                    if isinstance(chunk.get("error"), dict):
                        err_text = _upstream_error_text(chunk["error"])
                        if account is not None and is_rate_limit_error(err_text):
                            state.pool.note_rate_limit(account.id, err_text)
                        raise HTTPException(status_code=502, detail={"error": {
                            "message": err_text,
                            "type": "upstream_error",
                        }})

                    frame_count += 1
                    rid = _extract_upstream_response_id(chunk)
                    if rid:
                        upstream_response_id = rid
                    
                    usage = chunk.get("usage") or usage
                    
                    for choice in chunk.get("choices") or []:
                        finish_reason = choice.get("finish_reason") or finish_reason
                        delta = choice.get("delta") or {}

                        # 思考过程：累积下来随响应一起返回。非流式路径此前整体
                        # 丢弃 reasoning_content，max_tokens 被推理吃满时客户端
                        # 只能拿到空 content，无从判断发生了什么。
                        reasoning = delta.get("reasoning_content")
                        if isinstance(reasoning, str) and reasoning:
                            reasoning_text += reasoning

                        # 处理 content（可能包含 DSML）
                        if delta.get("content"):
                            chunk_content = delta["content"]
                            
                            # 使用 DSML 缓冲区处理
                            cleaned_content, detected_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 调试日志：记录 DSML 解析结果
                            if detected_tool_calls:
                                diagnostic("dsml_detected", 
                                          tool_count=len(detected_tool_calls),
                                          tools=[tc["function"]["name"] for tc in detected_tool_calls])
                            
                            # 累积清理后的 content
                            if cleaned_content:
                                content += cleaned_content
                            
                            # 如果检测到 tool_calls，添加到 dict 中
                            if detected_tool_calls:
                                for detected_call in detected_tool_calls:
                                    # 找到下一个可用的 index
                                    next_idx = len(tool_calls_dict)
                                    tool_calls_dict[next_idx] = detected_call
                        
                        # 处理原生 tool_calls（使用 dict 累加，避免预填充）
                        if delta.get("tool_calls"):
                            for tc in delta["tool_calls"]:
                                idx = tc.get("index", 0)
                                if idx not in tool_calls_dict:
                                    tool_calls_dict[idx] = {
                                        "id": "", 
                                        "type": "function", 
                                        "function": {"name": "", "arguments": ""}
                                    }
                                
                                if tc.get("id"):
                                    tool_calls_dict[idx]["id"] = tc["id"]
                                if tc.get("function", {}).get("name"):
                                    tool_calls_dict[idx]["function"]["name"] = tc["function"]["name"]
                                if tc.get("function", {}).get("arguments"):
                                    tool_calls_dict[idx]["function"]["arguments"] += tc.get("function", {}).get("arguments")

                # 缓冲区滞留内容（未闭合标签、代码里的 '<' 之后的文本）
                # 必须补回来，否则非流式响应会丢尾巴。只能在整条流结束后 flush 一次；
                # 之前误缩进到 for choice 循环里，导致每个 chunk 都提前清空 buffer，
                # 跨 chunk 的 DSML 工具调用被拆散并泄露为普通文本。
                tail_text = dsml_buffer.flush()
                if tail_text:
                    content += tail_text

            finally:
                await resp.aclose()

    except StreamWatchdogError as exc:
        diagnostic("stream_watchdog_tripped", protocol=protocol, frames=frame_count,
            reason=str(exc), elapsed=round(time.time() - stream_start_time, 2))
        state.write_log("stream_watchdog_tripped", protocol=protocol,
            frames=frame_count, reason=str(exc))
        state.breaker_note_5xx(client.endpoint, body.get("model", ""))
        raise HTTPException(
            status_code=504,
            detail={"error": {
                "message": f"upstream stream stalled: {exc}",
                "type": "timeout_error",
            }},
        )

    except httpx.HTTPError as exc:
        diagnostic("upstream_error", protocol=protocol, error=str(exc))
        raise HTTPException(status_code=502, detail={"error": {"message": f"upstream error: {exc}", "type": "upstream_error"}})
    
    # 转换为 list 并过滤掉无效的 tool_calls（name 为空的）
    tool_calls = [
        v for k, v in sorted(tool_calls_dict.items()) 
        if v["function"]["name"]
    ]
    
    # 如果检测到 DSML tool_calls，修改 finish_reason
    if tool_calls and dsml_buffer.should_emit_tool_calls():
        finish_reason = "tool_calls"
    
    
    # previous_response_id 会话延续：流正常聚合完成（无上游异常）时记录
    if upstream_response_id and conv_id:
        state.record_response_id(conv_id, upstream_response_id)
    
    # P2 消耗监控：成功聚合后计入滑动窗口
    if usage:
        state.record_burn(body.get("model", ""), usage)
        if account is not None:
            state.pool.record_usage(account.id, usage)
    
    # 【日志】收集完成
    if state.verbose_llm:
        # collect_upstream 没有保存原始响应，只记录聚合后的内容
        pass
    
    log_upstream_response(protocol, content, stream=False)
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content,
        "tool_calls": tool_calls if tool_calls else None,
    }
    # 思考过程随响应返回。空 content 但有 reasoning 时（max_tokens 被推理吃满），
    # 客户端至少能看到思考内容，而不是一个完全空的回复。
    if reasoning_text:
        message["reasoning_content"] = reasoning_text
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex,
        "object": "chat.completion",
        "created": now_s(),
        "model": body.get("model", "auto"),
        # 内部字段：本次上游流实际收到的 data: 帧数（仅本地判定用，对外会被
        # convert_nonstream / OpenAI 客户端忽略）。0 = 上游一帧都没给。
        "_upstream_frames": frame_count,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason or "stop"
        }],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    }


# ============================================================================
# 协议转换
# ============================================================================

def convert_nonstream(data: dict[str, Any], protocol: str, original: dict[str, Any] | None) -> dict[str, Any]:
    """将聚合的 OpenAI 格式转换为目标协议格式。"""
    if protocol == "openai":
        return data
    
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content", "")
    
    if protocol == "anthropic":
        content_blocks = []
        if content:
            content_blocks.append({"type": "text", "text": content})
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                arguments = json.loads(fn.get("arguments", "{}"))
            except json.JSONDecodeError:
                arguments = fn.get("arguments", "")
            content_blocks.append({
                "type": "tool_use",
                "id": call.get("id", ""),
                "name": fn.get("name", ""),
                "input": arguments
            })
        stop_reason_map = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}
        stop_reason = stop_reason_map.get(choice.get("finish_reason") or "")
        if not stop_reason:
            stop_reason = "tool_use" if message.get("tool_calls") else "end_turn"
        return {
            "id": "msg_" + uuid.uuid4().hex,
            "type": "message",
            "role": "assistant",
            "model": (original or {}).get("model", data.get("model", "default")),
            "content": content_blocks,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": (data.get("usage") or {}).get("prompt_tokens", 0),
                "output_tokens": (data.get("usage") or {}).get("completion_tokens", 0)
            }
        }
    
    elif protocol == "responses":
        # Responses 的 output 是 item 列表：message 与 function_call 平级，
        # function_call.arguments 必须是 JSON 字符串（不是解析后的 dict）。
        output_items: list[dict[str, Any]] = []
        if content:
            output_items.append({
                "id": "msg_" + uuid.uuid4().hex,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": content, "annotations": []}],
            })
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            raw_arguments = fn.get("arguments", "{}")
            if not isinstance(raw_arguments, str):
                raw_arguments = json.dumps(raw_arguments, ensure_ascii=False)
            item_id = call.get("id") or ("fc_" + uuid.uuid4().hex[:24])
            output_items.append({
                "id": item_id,
                "type": "function_call",
                "call_id": item_id,
                "name": fn.get("name", ""),
                "arguments": raw_arguments,
                "status": "completed",
            })
        usage = data.get("usage") or {}
        return {
            "id": "resp_" + uuid.uuid4().hex,
            "object": "response",
            "created_at": now_s(),
            "status": "completed",
            "output": output_items,
            "usage": {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            },
        }
    
    return data


# ============================================================================
# 启动
# ============================================================================

# ============================================================================
# Web Console（多账号 / 签到 / 限额 / 日志）
# ============================================================================

WEB_DIR = pathlib.Path(__file__).resolve().parent / "web"
CONSOLE_HTML = WEB_DIR / "console.html"

_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[(\w+)\] ([^:]+): (.*)$")


def _pool_error(exc: AccountPoolError) -> HTTPException:
    detail: dict[str, Any] = {"message": str(exc), "type": exc.error_type}
    # session_revoked：上游撤销了登录会话，客户端需要重新授权才能恢复
    if exc.extra.get("needs_reauth"):
        detail["needs_reauth"] = True
    return HTTPException(status_code=exc.status_code, detail={"error": detail})


@app.get("/", response_class=HTMLResponse)
@app.get("/console", response_class=HTMLResponse)
async def console_page():
    try:
        return HTMLResponse(CONSOLE_HTML.read_text(encoding="utf-8"))
    except OSError as exc:
        return HTMLResponse(f"<h1>控制台文件缺失</h1><p>{exc}</p>", status_code=500)


@app.get("/api/overview")
async def api_overview():
    state = get_state()
    pool = state.pool
    data = pool.overview()
    data.update({
        "uptime_seconds": int(time.time() - state.started_at),
        "breaker_enabled": state.breaker_enabled,
        "breaker_count": len(state.breaker.snapshot()),
        "rate_limiter": state.rate_limiter.status(),
        "platform": state.client.platform,
        "log_file": str(state.log_file) if state.log_file else None,
        "checkin_status": pool.checkin_status(),
    })
    return data


@app.get("/api/accounts")
async def api_accounts():
    state = get_state()
    return {
        "realm": state.pool.realm,
        "realm_label": state.pool.cfg["label"],
        "accounts": state.pool.public_accounts(),
    }


@app.get("/api/credits")
async def api_credits(refresh: int = 0):
    """每个账号的余额（积分）。结果在账号池内缓存 120 秒，?refresh=1 强制刷新。"""
    state = get_state()
    return await asyncio.to_thread(state.pool.fetch_all_credits, refresh=bool(refresh))


@app.post("/api/accounts")
async def api_add_account(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, detail={"error": {"message": "请求体必须是合法 JSON", "type": "invalid_request"}})
    if not isinstance(payload, dict):
        raise HTTPException(400, detail={"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request"}})
    state = get_state()
    try:
        if isinstance(payload.get("session"), dict):
            session_data = payload["session"]
            label = payload.get("label")
        elif isinstance(payload.get("auth"), dict) or payload.get("accessToken"):
            session_data = payload
            label = payload.get("label")
        else:
            raise AccountPoolError("请粘贴 session JSON（包含 auth.accessToken）", status_code=400,
                                   error_type="invalid_request")
        account = state.pool.add_from_session(session_data, label=label)
        return {"ok": True, "account": account}
    except AccountPoolError as exc:
        raise _pool_error(exc) from exc


@app.post("/api/accounts/login")
async def api_login_start(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        return await asyncio.to_thread(get_state().pool.start_login, payload.get("platform"))
    except AccountPoolError as exc:
        raise _pool_error(exc) from exc


@app.get("/api/accounts/login/{login_state}")
async def api_login_status(login_state: str):
    return get_state().pool.login_status(login_state)


@app.patch("/api/accounts/{acc_id}")
async def api_update_account(acc_id: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, detail={"error": {"message": "请求体必须是合法 JSON", "type": "invalid_request"}})
    if not isinstance(payload, dict):
        raise HTTPException(400, detail={"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request"}})
    try:
        account = get_state().pool.update_account(acc_id, payload)
        return {"ok": True, "account": account}
    except AccountPoolError as exc:
        raise _pool_error(exc) from exc


@app.delete("/api/accounts/{acc_id}")
async def api_delete_account(acc_id: str):
    if not get_state().pool.delete_account(acc_id):
        raise HTTPException(404, detail={"error": {"message": "账号不存在", "type": "not_found"}})
    return {"ok": True}


@app.post("/api/accounts/checkin-all")
async def api_checkin_all():
    state = get_state()
    pool = state.pool
    before = {a.id: pool.cached_credit_remain(a.id) for a in pool.accounts}
    results = await asyncio.to_thread(pool.checkin_all, "manual")
    if any(r.get("ok") for r in results):
        state._credits_cache = None
        # 对本次签到涉及的账号立刻等积分入账并刷新缓存，避免控制台读旧缓存
        for r in results:
            if r.get("ok"):
                acc_id = str(r.get("account_id") or "")
                try:
                    await asyncio.to_thread(
                        pool.refresh_credits_after_checkin, acc_id,
                        str(r.get("state") or "checked"), before.get(acc_id),
                    )
                except Exception:
                    pass
    return {"ok": all(r.get("ok") for r in results), "results": results}


@app.post("/api/accounts/{acc_id}/checkin")
async def api_checkin_account(acc_id: str):
    state = get_state()
    pool = state.pool
    before_remain = pool.cached_credit_remain(acc_id)
    result = await asyncio.to_thread(pool.checkin, acc_id, "manual")
    if result.get("ok"):
        state._credits_cache = None
        try:
            await asyncio.to_thread(
                pool.refresh_credits_after_checkin, acc_id,
                str(result.get("state") or "checked"), before_remain,
            )
        except Exception:
            pass
    return {"ok": bool(result.get("ok")), "result": result}


@app.get("/api/checkin")
async def api_checkin_status():
    return get_state().pool.checkin_status()


@app.post("/api/checkin/settings")
async def api_checkin_settings(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, detail={"error": {"message": "请求体必须是合法 JSON", "type": "invalid_request"}})
    if not isinstance(payload, dict):
        raise HTTPException(400, detail={"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request"}})
    try:
        settings = get_state().pool.save_settings(payload)
        return {"ok": True, "settings": settings,
                "status": get_state().pool.checkin_status()}
    except AccountPoolError as exc:
        raise _pool_error(exc) from exc


@app.get("/api/logs")
async def api_logs(lines: int = 80):
    state = get_state()
    path = state.log_file
    lines = max(1, min(int(lines or 80), 300))
    if not path:
        return {"lines": []}
    p = pathlib.Path(path)
    if not p.exists():
        return {"lines": []}
    try:
        with p.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 192 * 1024))
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return {"lines": []}
    out = []
    for line in raw.splitlines()[-lines:]:
        m = _LOG_LINE_RE.match(line)
        if not m:
            if line.strip():
                out.append({"time": "", "level": "", "event": "raw", "summary": line[:300]})
            continue
        ts, level, event, rest = m.groups()
        detail: dict[str, Any] = {}
        try:
            parsed = json.loads(rest)
            if isinstance(parsed, dict):
                detail = parsed
            else:
                detail = {"value": parsed}
        except (json.JSONDecodeError, ValueError):
            detail = {"value": rest[:300]}
        keys = ("protocol", "model", "status", "error", "detail", "reason", "message",
                "error_type", "account_id", "from_model", "to_model", "remaining_seconds",
                "content_length", "chunks", "duration", "safety_message_detected", "conv_id")
        summary_parts = []
        for k in keys:
            v = detail.get(k)
            if v in (None, "", False):
                continue
            sv = str(v)
            if k == "detail":
                sv = sv[:160]
            summary_parts.append(f"{k}={sv}")
        out.append({
            "time": ts,
            "level": level,
            "event": event,
            "summary": " ".join(summary_parts)[:500],
        })
    return {"lines": out}


def main():
    global proxy_state
    
    parser = argparse.ArgumentParser(description="CodeBuddy local API proxy")
    parser.add_argument("--host", default=os.getenv("CODEBUDDY_PROXY_HOST", "127.0.0.1"),
                        help="监听地址")
    parser.add_argument("--port", type=int, default=int(os.getenv("CODEBUDDY_PROXY_PORT", "8787")),
                        help="监听端口")
    parser.add_argument("--endpoint", default=os.getenv("CODEBUDDY_ENDPOINT", "https://copilot.tencent.com"),
                        help="CodeBuddy/WorkBuddy 后端地址")
    parser.add_argument("--platform", default=os.getenv("CODEBUDDY_PLATFORM", "VSCode"),
                        help="认证 platform 标识（国内 CodeBuddy 用 VSCode，海外 WorkBuddy AI 用 workbuddy-ai）")
    parser.add_argument("--session-file", type=pathlib.Path,
                        help="会话文件路径")
    parser.add_argument("--mock-dir", type=pathlib.Path,
                        help="只使用指定目录中的真实响应 fixture，不访问 CodeBuddy 后端")
    parser.add_argument("--log-file", type=pathlib.Path,
                        default=pathlib.Path(os.getenv("CODEBUDDY_PROXY_LOG_FILE", "logs/codebuddy-proxy.jsonl")),
                        help="记录完整请求/响应的 JSONL 文件（默认 logs/codebuddy-proxy.jsonl）")
    parser.add_argument("--desensitize", action="store_true",
                        help="启用脱敏处理，对 system 消息中的敏感词插入零宽空格（缓解审核误拦）")
    parser.add_argument("--optimize-context", action="store_true",
                        help="启用消息压缩优化（仅 /v1/responses），大幅减少 token 使用（适用于 Codex CLI 等长上下文场景）")
    parser.add_argument("--login", action="store_true",
                        help="启动时执行浏览器登录/账户查询")
    parser.add_argument("--no-browser", action="store_true",
                        help="登录时不自动打开浏览器")
    parser.add_argument("--verbose-llm", action="store_true",
                        help="log full LLM request/response content (default: summary only, saves 98%% space)")
    parser.add_argument("--device-token", default=None,
                        help="x-device-token：裸 token 值、JSON 文件（extract_device_token.py --output）"
                             "或其路径；也可用 CODEBUDDY_DEVICE_TOKEN 环境变量。"
                             "缺省时尝试自动发现（官方 IDE 下大概率找不到，见 extract 脚本注释）")
    parser.add_argument("--accounts-file", type=pathlib.Path, default=None,
                        help="多账号池文件（默认 ~/.workbuddy2api/<realm>/accounts.json）；"
                             "首次启动自动把 --session-file 导入为 default 账号")
    parser.add_argument("--enable-breaker", action="store_true",
                        help="启用上游熔断（默认关闭，避免上游限频把整个网关卡死）")
    parser.add_argument("--no-auto-checkin", action="store_true",
                        help="不启动每日自动签到调度线程（默认启动，可在控制台开关）")
    parser.add_argument("--rate-qps", type=float, default=0.0,
                        help="全局限速：持续 QPS（令牌桶补充速率，默认 0 = 不限速）")
    parser.add_argument("--rate-burst", type=int, default=10,
                        help="全局限速：突发容量（默认 10，超出部分排队等待）")
    parser.add_argument("--rate-jitter", type=float, default=0.0,
                        help="每请求随机抖动上限（秒，默认 0 关闭）")
    parser.add_argument("--credit-burn-threshold", type=float, default=0.3,
                        help="消耗速率告警阈值：10 分钟窗口消耗占剩余额度比例（默认 0.3）。"
                             "拿不到上游 credits 时改用 token 兜底阈值 "
                             f"{BURN_FALLBACK_TOKENS} tokens/10min")
    parser.add_argument("--api-key", default=None,
                        help="可选 API Key：配置后 /v1/* 需要 Authorization: Bearer <key> 或 X-API-Key；"
                             "绑定非回环地址时强制要求此参数或 CODEBUDDY_API_KEY 环境变量")
    args = parser.parse_args()

    api_key = (args.api_key or os.getenv("CODEBUDDY_API_KEY") or "").strip() or None
    if args.host not in LOOPBACK_HOSTS and not api_key:
        parser.error("监听非回环地址（--host %s）时必须配置 --api-key 或 CODEBUDDY_API_KEY" % args.host)
    configure_security(args.host, api_key)
    
    # 设置日志
    log_dir = args.log_file.parent if args.log_file else pathlib.Path("logs")
    logger = setup_logging(log_dir, getattr(args, "port", None))
    
    # 解析 x-device-token：CLI > 环境变量 > 自动发现
    device_token, token_source = resolve_device_token(args.device_token)
    if device_token:
        logger.info(f"x-device-token loaded from {token_source} (len={len(device_token)})")
        print(f"x-device-token loaded from {token_source}")
    else:
        logger.warning(
            "x-device-token not found; X-Device-Token header will be omitted. "
            "Runtime-generated by @tencent/turing-shield-sdk (see server/extract_device_token.py). "
            "Capture via mitmproxy then: export CODEBUDDY_DEVICE_TOKEN=... or --device-token <file>"
        )
        print("WARNING: x-device-token not found; header omitted (see logs / extract_device_token.py)")
    
    # 初始化客户端
    client = CodeBuddyClient(args.endpoint, platform=args.platform, session_file=args.session_file)
    
    # 处理登录
    if args.login:
        client.login(open_browser=not args.no_browser)
    
    # 创建全局状态
    proxy_state = ProxyState(
        client=client,
        mock_dir=args.mock_dir,
        log_file=args.log_file,
        enable_desensitize=args.desensitize,
        enable_optimize_context=args.optimize_context,
        verbose_llm=args.verbose_llm,
        logger=logger,
        device_token=device_token,
        rate_qps=args.rate_qps,
        rate_burst=args.rate_burst,
        rate_jitter=args.rate_jitter,
        credit_burn_threshold=args.credit_burn_threshold,
        breaker_enabled=args.enable_breaker,
        accounts_file=args.accounts_file,
    )
    
    # 自动签到调度线程（持久化账号池 + 非 mock 模式）
    if args.mock_dir is None and not args.no_auto_checkin:
        proxy_state.pool.start_scheduler()
    
    # 启动信息输出到 stdout
    print(f"CodeBuddy proxy listening on http://{args.host}:{args.port}")
    print(f"Console:   http://{args.host}:{args.port}/  (realm={proxy_state.pool.realm}, "
          f"accounts={len(proxy_state.pool.accounts)})")
    print("Endpoints: / /console /v1/models /v1/chat/completions /v1/responses /v1/messages /v1/credits /v1/breaker /health /api/*")
    
    # 同时记录到日志
    logger.info(f"CodeBuddy proxy listening on http://{args.host}:{args.port}")
    logger.info(f"Console: http://{args.host}:{args.port}/ (realm={proxy_state.pool.realm}, "
                f"accounts={len(proxy_state.pool.accounts)})")
    logger.info("Endpoints: / /console /v1/models /v1/chat/completions /v1/responses /v1/messages /v1/credits /v1/breaker /health /api/*")
    
    # 启动 uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")

if __name__ == "__main__":
    main()
