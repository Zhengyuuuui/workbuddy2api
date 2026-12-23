"""Code Review 修复项的回归测试（协议适配、安全中间件、DSML 流式工具调用）。"""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import codebuddy_proxy as proxy
from account_pool import AccountPool
from anthropic_adapter import AnthropicStreamConverter, anthropic_request_to_chat
from responses_adapter import ResponsesStreamConverter, _extract_text, responses_request_to_chat


# ---------------------------------------------------------------------------
# Responses 适配器
# ---------------------------------------------------------------------------

def test_extract_text_supports_output_text_and_refusal():
    value = [
        {"type": "output_text", "text": "assistant hi"},
        {"type": "refusal", "refusal": "no"},
    ]
    assert _extract_text(value) == "assistant hino"


def test_responses_stream_text_and_tool_have_unique_output_index():
    c = ResponsesStreamConverter("m")
    events = []
    events += c.feed_chunk({"choices": [{"index": 0, "delta": {"content": "先看下"}}]})
    events += c.feed_chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
        "index": 0, "id": "call_1", "type": "function",
        "function": {"name": "read_file", "arguments": '{"p":"a"}'},
    }]}, "finish_reason": "tool_calls"}]})
    events += c.finish()

    added = [d for n, d in events if n == "response.output_item.added"]
    indices = [d["output_index"] for d in added]
    assert len(indices) == 2 and len(set(indices)) == 2

    completed = [d for n, d in events if n == "response.completed"][0]
    output = completed["response"]["output"]
    assert [item["type"] for item in output] == ["message", "function_call"]
    assert output[1]["arguments"] == '{"p":"a"}'


def test_responses_request_output_text_input():
    chat = responses_request_to_chat({
        "model": "m",
        "input": [{"type": "message", "role": "user", "content": [
            {"type": "output_text", "text": "hello"},
        ]}],
    })
    assert any("hello" in str(m.get("content")) for m in chat["messages"])


def test_convert_nonstream_responses_function_call_item():
    data = {
        "choices": [{
            "message": {
                "content": "hi",
                "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "bash", "arguments": '{"cmd":"ls"}'},
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    out = proxy.convert_nonstream(data, "responses", {"model": "m"})
    assert [i["type"] for i in out["output"]] == ["message", "function_call"]
    fc = out["output"][1]
    assert isinstance(fc["arguments"], str) and fc["arguments"] == '{"cmd":"ls"}'
    assert fc["call_id"] == "call_1"
    assert out["output"][0]["content"][0]["type"] == "output_text"


def test_convert_nonstream_anthropic_stop_reason_length():
    data = {
        "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2},
    }
    out = proxy.convert_nonstream(data, "anthropic", {"model": "claude"})
    assert out["stop_reason"] == "max_tokens"


# ---------------------------------------------------------------------------
# Anthropic 适配器
# ---------------------------------------------------------------------------

def test_anthropic_blocks_strictly_close_before_next_open():
    c = AnthropicStreamConverter("claude-x")
    events = []
    events += c.feed_chunk({"choices": [{"delta": {"reasoning_content": "想"}}]})
    events += c.feed_chunk({"choices": [{"delta": {"tool_calls": [{
        "index": 0, "id": "call_1", "type": "function",
        "function": {"name": "read_file", "arguments": '{"p":"a"}'},
    }]}}]})
    events += c.finish()

    open_idx = None
    for name, data in events:
        if name == "content_block_start":
            assert open_idx is None, f"块 {open_idx} 未关闭就打开了 {data['index']}"
            open_idx = data["index"]
        elif name == "content_block_stop":
            assert open_idx == data["index"]
            open_idx = None
    assert open_idx is None


def test_anthropic_tool_result_before_text_and_stop_sequences():
    chat = anthropic_request_to_chat({
        "model": "claude-x",
        "max_tokens": 128,
        "stop_sequences": ["END", "STOP"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "接下来呢"},
                {"type": "tool_result", "tool_use_id": "call_1", "content": "done"},
            ],
        }],
    })
    assert chat["messages"][0]["role"] == "tool"
    assert chat["messages"][0]["tool_call_id"] == "call_1"
    assert chat["messages"][1] == {"role": "user", "content": "接下来呢"}
    assert chat["stop"] == ["END", "STOP"]


# ---------------------------------------------------------------------------
# 安全中间件
# ---------------------------------------------------------------------------

def test_security_middleware_origin_host_csrf_and_api_key(monkeypatch):
    for env in ("CODEBUDDY_ALLOWED_ORIGINS", "CODEBUDDY_ALLOWED_HOSTS", "CODEBUDDY_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    proxy.configure_security("127.0.0.1", "secret")
    try:
        client = TestClient(proxy.app)
        # 非白名单 Origin（含其他 localhost 端口）被拒
        assert client.options("/v1/chat/completions", headers={
            "Origin": "http://localhost:9999",
            "Access-Control-Request-Method": "POST",
        }).status_code == 403
        # 合法来源预检返回精确 CORS 头
        pre = client.options("/v1/chat/completions", headers={
            "Origin": "http://127.0.0.1:8787",
            "Access-Control-Request-Method": "POST",
        })
        assert pre.status_code == 204
        assert pre.headers["access-control-allow-origin"] == "http://127.0.0.1:8787"
        # 伪造 Host 被拒
        assert client.get("/health", headers={"Host": "evil.example"}).status_code == 403
        # /v1 无 API Key 拒绝，带 key 才进入路由
        assert client.get("/v1/models").status_code == 401
        ok = client.get("/v1/models", headers={"X-API-Key": "secret"})
        assert ok.status_code != 401
        # CSRF: 非 JSON Content-Type 的 /api POST 拒绝
        csrf = client.post("/api/accounts", content="x=1", headers={
            "Content-Type": "text/plain",
            "Origin": "http://127.0.0.1:8787",
        })
        assert csrf.status_code == 415
    finally:
        proxy.configure_security("127.0.0.1", None)


# ---------------------------------------------------------------------------
# 账号池余额缓存失效
# ---------------------------------------------------------------------------

def test_invalidate_credits_bumps_generation_and_clears_cache():
    pool = AccountPool(path=None, persist=False)
    pool._credits_cache = {"a": {"remain": 100}}
    pool._credits_fetched_at = 123.0
    gen = pool._credits_generation
    pool.invalidate_credits("a")
    assert pool._credits_cache == {}
    assert pool._credits_fetched_at == 0.0
    assert pool._credits_generation == gen + 1


# ---------------------------------------------------------------------------
# DSML 流式工具调用（此前 KeyError: 'name'）
# ---------------------------------------------------------------------------

class _FakeResponse:
    status_code = 200
    headers = {"content-type": "text/event-stream"}

    def __init__(self, lines):
        self._lines = lines
        self.closed = False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b""

    async def aclose(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeClient:
    responses = []

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def build_request(self, method, url, **kw):
        return object()

    async def send(self, request, **kw):
        return _FakeClient.responses.pop(0)


class _StubClient:
    endpoint = "https://copilot.tencent.com"
    platform = "VSCode"

    @staticmethod
    def auth_headers():
        return {}


class _StubState:
    verbose_llm = False
    logger = None
    device_token = None
    enable_desensitize = False
    client = _StubClient()

    def __init__(self):
        self.logs = []

    def write_log(self, *a, **kw):
        self.logs.append(a)

    def write_body_log(self, *a, **kw):
        pass

    def breaker_note_success(self, *a, **kw):
        pass

    def breaker_note_5xx(self, *a, **kw):
        return False, 0.0

    def breaker_trip(self, *a, **kw):
        pass

    def record_response_id(self, *a, **kw):
        pass

    def record_burn(self, *a, **kw):
        pass

    def peek_previous_response_id(self, conv_id):
        return None

    def get_conversation_id(self, *args, **kwargs):
        return "conv"


def _chunk(delta, finish=None):
    return "data: " + json.dumps({"id": "cmb-x", "choices": [{
        "index": 0, "delta": delta, "finish_reason": finish,
    }]}, ensure_ascii=False)


def test_stream_dsml_tool_call_does_not_raise_and_emits_once(monkeypatch):
    dsml = '<||DSML||invoke name="bash"><||DSML||parameter name="command" string="true">ls</||DSML||parameter></||DSML||invoke>'
    lines = [
        _chunk({"content": dsml[:20]}),
        _chunk({"content": dsml[20:]}),
        _chunk({"content": ""}, finish="stop"),
        "data: [DONE]",
    ]
    _FakeClient.responses = [_FakeResponse(lines)]
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    state = _StubState()
    monkeypatch.setattr(proxy, "get_state", lambda: state)

    async def go():
        agen = proxy.stream_upstream(
            "https://copilot.tencent.com/v2/chat/completions", {},
            {"model": "m", "messages": [], "stream": True}, "openai", None,
            client=_StubClient(),
        )
        out = []
        async for item in agen:
            out.append(item.decode())
        return out

    chunks = asyncio.run(go())
    joined = "\n".join(chunks)
    assert "stream error" not in joined
    payloads = []
    for line in joined.splitlines():
        if line.startswith("data: ") and line[6:].strip() not in ("", "[DONE]"):
            payloads.append(json.loads(line[6:]))
    tool_chunks = [p for p in payloads if (p.get("choices") or [{}])[0].get("delta", {}).get("tool_calls")]
    assert len(tool_chunks) == 1
    call = tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]
    assert call["function"]["name"] == "bash"
    assert "ls" in call["function"]["arguments"]


# ---------------------------------------------------------------------------
# 流式 failover：首个账号 429 时重放到下一个账号
# ---------------------------------------------------------------------------

class _Acc:
    def __init__(self, acc_id):
        self.id = acc_id
        self.enabled = True


class _StubPool:
    def __init__(self):
        import threading
        self._lock = threading.RLock()
        self.accounts = [_Acc("a1"), _Acc("a2")]
        self.a2_client = _StubClient()
        self.rate_limited = []

    def acquire_excluding(self, tried, conv_id=None, model=None):
        assert "a1" in tried
        return self.accounts[1], self.a2_client

    def note_rate_limit(self, acc_id, text):
        self.rate_limited.append(acc_id)
        return 300.0

    def note_error(self, *a, **kw):
        pass

    def note_success(self, acc_id):
        pass


class _FailoverState(_StubState):
    def __init__(self):
        super().__init__()
        self.pool = _StubPool()

    def breaker_trip(self, *a, **kw):
        pass

    def get_trace_id(self, conv_id):
        return "0" * 32

    def get_parent_span_id(self, conv_id, span_id):
        return "0" * 16


def test_stream_failover_429_switches_to_second_account(monkeypatch):
    class _Resp429(_FakeResponse):
        status_code = 429
        headers = {"content-type": "application/json"}

        async def aread(self):
            return b'{"error":"rate limit"}'

    first = _Resp429([])
    second = _FakeResponse([
        _chunk({"content": "from second"}),
        _chunk({}, finish="stop"),
        "data: [DONE]",
    ])
    _FakeClient.responses = [first, second]
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    state = _FailoverState()
    monkeypatch.setattr(proxy, "get_state", lambda: state)

    async def go():
        agen = proxy.stream_upstream(
            "https://copilot.tencent.com/v2/chat/completions", {},
            {"model": "m", "messages": [], "stream": True}, "openai", None,
            client=_StubClient(), account=_Acc("a1"),
            failover={"state": state, "conv_id": "conv", "tried_accounts": {"a1"}},
        )
        return [item.decode() async for item in agen]

    joined = "".join(asyncio.run(go()))
    assert "from second" in joined
    assert "Upstream API error" not in joined
    assert state.pool.rate_limited == ["a1"]
    assert first.closed, "first response should be closed before retry"
