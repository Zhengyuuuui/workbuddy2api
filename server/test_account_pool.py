"""多账号池 / 自定义 Bridge 限额 / 每日签到 / 控制台 API 的测试。"""

import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

import account_pool as ap
from account_pool import AccountPool, AccountPoolError, classify_checkin, parse_reset_at
from codebuddy_client_demo import CodeBuddyClient
import codebuddy_proxy as proxy


def _make_jwt(exp_seconds: float, sub: str = "uid-1") -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": exp_seconds, "sub": sub}).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def _write_session(path, *, uid="uid-1", nickname="Tester", exp_days=10, token_extra=None):
    token = _make_jwt(time.time() + exp_days * 86400, sub=uid)
    session = {
        "auth": {
            "accessToken": token,
            "refreshToken": "refresh-" + uid,
            "domain": "www.workbuddy.ai",
            **(token_extra or {}),
        },
        "account": {"uid": uid, "nickname": nickname},
    }
    path.write_text(json.dumps(session), encoding="utf-8")
    return session


def _make_pool(tmp_path, *, realm="globe", name="session"):
    endpoint = "https://www.workbuddy.ai" if realm == "globe" else "https://copilot.tencent.com"
    platform = "workbuddy-ai" if realm == "globe" else "VSCode"
    session_file = tmp_path / f"{name}.json"
    _write_session(session_file)
    client = CodeBuddyClient(endpoint, platform=platform, session_file=session_file)
    return AccountPool.for_client(client, accounts_file=tmp_path / "accounts.json"), client


# ---------------------------------------------------------------------------
# 基础解析 / 归类
# ---------------------------------------------------------------------------

def test_parse_reset_at_utc8():
    text = "usage will reset at 2026-12-22 22:50:08 UTC+8"
    now = time.mktime(time.strptime("2026-12-22 20:00:00", "%Y-%m-%d %H:%M:%S"))
    # 用 UTC 计算期望 epoch：22:50:08 UTC+8 = 14:50:08 UTC
    import datetime as dt
    expected = dt.datetime(2026, 12, 22, 14, 50, 8, tzinfo=dt.timezone.utc).timestamp()
    got = parse_reset_at(text, now=now)
    assert got is not None
    assert abs(got - expected) < 1
    assert parse_reset_at("no time here", now=now) is None
    # 过去的时间不返回
    assert parse_reset_at("reset at 2000-01-01 00:00:00", now=time.time()) is None


@pytest.mark.parametrize("code,msg,state", [
    (0, "OK", "checked"),
    (0, "今天已签到", "already"),
    (0, "请求处理中，请勿重复操作", "pending"),
    (0, "系统繁忙，请稍后再试", "pending"),
    (0, "签到失败：已签到天数不足", "failed"),
    (1, "fail", "failed"),
    (None, "签到失败", "failed"),
])
def test_classify_checkin_cases(code, msg, state):
    assert classify_checkin(code, msg) == state


# ---------------------------------------------------------------------------
# 账号池基础
# ---------------------------------------------------------------------------

def test_ephemeral_pool_wraps_existing_client(tmp_path):
    client = CodeBuddyClient("https://upstream.test", platform="VSCode",
                             session_file=tmp_path / "s.json")
    client.session = {"auth": {"accessToken": "tok", "expiresAt": int(time.time() * 1000) + 3600_000},
                      "account": {"uid": "u1", "nickname": "Nick"}}
    pool = AccountPool.ephemeral(client)
    accs = pool.public_accounts()
    assert len(accs) == 1
    assert accs[0]["id"] == "default"
    account, c = pool.acquire()
    assert account.id == "default"
    assert c is client


def test_for_client_imports_legacy_session_as_default(tmp_path):
    pool, client = _make_pool(tmp_path)
    assert pool.path == tmp_path / "accounts.json"
    assert pool.path.exists()
    assert oct(pool.path.stat().st_mode & 0o777) == "0o600"
    accs = pool.public_accounts()
    assert len(accs) == 1
    assert accs[0]["id"] == "default"
    assert accs[0]["label"] == "Tester"
    assert accs[0]["uid"] == "uid-1"
    assert accs[0]["available"] is True
    assert accs[0]["has_refresh_token"] is True
    assert accs[0]["token_valid"] is True
    # 凭证不对外暴露
    assert "accessToken" not in json.dumps(accs)
    # 重新加载不会重复创建
    pool2 = AccountPool.for_client(client, accounts_file=tmp_path / "accounts.json")
    assert len(pool2.public_accounts()) == 1


def test_legacy_session_same_uid_not_imported_as_duplicate(tmp_path):
    """号池中已有同 uid 账号时，启动时旧的 --session-file 不能再导入成重复账号。"""
    pool, _ = _make_pool(tmp_path, realm="cn")
    assert len(pool.accounts) == 1  # uid-1 default
    # 重新登录后保存为独立账号（不同 uid：uid-2）
    session_file = tmp_path / "relogin.json"
    _write_session(session_file, uid="uid-2", nickname="Relogin")
    pool.add_from_session(json.loads(session_file.read_text()), label="relogin")
    assert len(pool.accounts) == 2

    # 用旧的 --session-file 启动一个 uid-2 的 client：不应再新增账号
    legacy_file = tmp_path / "legacy.json"
    _write_session(legacy_file, uid="uid-1", nickname="Legacy")
    legacy_client = CodeBuddyClient("https://copilot.tencent.com", platform="VSCode", session_file=legacy_file)
    pool.for_client(legacy_client, accounts_file=tmp_path / "accounts.json")
    assert len(pool.accounts) == 2

    # 但 uid-2 的旧 session 重复出现时不会再被导入
    legacy2 = tmp_path / "legacy2.json"
    _write_session(legacy2, uid="uid-2", nickname="OldRelogin")
    legacy_client2 = CodeBuddyClient("https://copilot.tencent.com", platform="VSCode", session_file=legacy2)
    pool.for_client(legacy_client2, accounts_file=tmp_path / "accounts.json")
    assert len(pool.accounts) == 2


def test_add_from_session_and_dedupe_by_uid(tmp_path):
    pool, _ = _make_pool(tmp_path)
    second_session_file = tmp_path / "second.json"
    session = _write_session(second_session_file, uid="uid-2", nickname="Second")
    acc = pool.add_from_session(session)
    assert acc["uid"] == "uid-2"
    assert acc["label"] == "Second"
    assert len(pool.public_accounts()) == 2
    # session 文件权限 0600
    created = next(a for a in pool.public_accounts() if a["id"] == acc["id"])
    assert "session_file" in created
    p = tmp_path / "sessions" / f"{acc['id']}.json"
    assert p.exists()
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    # 同 uid 再次添加 → 更新而非新增
    session["auth"]["accessToken"] = _make_jwt(time.time() + 20 * 86400, sub="uid-2")
    acc2 = pool.add_from_session(session, label="Renamed")
    assert acc2["id"] == acc["id"]
    assert acc2["label"] == "Renamed"
    assert len(pool.public_accounts()) == 2
    # 无效输入
    with pytest.raises(AccountPoolError):
        pool.add_from_session({})
    with pytest.raises(AccountPoolError):
        pool.add_from_session({"auth": {}})


def test_add_from_session_accepts_bare_auth(tmp_path):
    pool, _ = _make_pool(tmp_path)
    token = _make_jwt(time.time() + 86400, sub="uid-3")
    acc = pool.add_from_session({"accessToken": token, "refreshToken": "r"})
    assert acc["uid"] == "uid-3"
    assert acc["has_access_token"] is True


# ---------------------------------------------------------------------------
# 自定义 Bridge 限额
# ---------------------------------------------------------------------------

def test_daily_token_limit_blocks_account(tmp_path):
    pool, _ = _make_pool(tmp_path)
    acc_id = "default"
    pool.update_account(acc_id, {"daily_token_limit": 100})
    pool.record_usage(acc_id, {"prompt_tokens": 60, "completion_tokens": 30})
    pub = pool.public_accounts()[0]
    assert pub["usage"]["tokens_today"] == 90
    assert pub["blocked"] is False
    # 再加 20 → 110 >= 100
    pool.record_usage(acc_id, {"prompt_tokens": 20, "completion_tokens": 0})
    pub = pool.public_accounts()[0]
    assert pub["blocked"] is True
    assert pub["blocked_reason"] == "daily_token_limit"
    with pytest.raises(AccountPoolError) as exc:
        pool.acquire()
    assert exc.value.error_type == "account_limit"
    assert exc.value.status_code == 429


def test_daily_request_limit_is_custom_per_account(tmp_path):
    pool, _ = _make_pool(tmp_path)
    session = _write_session(tmp_path / "s2.json", uid="uid-2", nickname="Second")
    acc2 = pool.add_from_session(session)
    # 默认账号限 2 次请求；第二个账号不限
    pool.update_account("default", {"daily_request_limit": 2})
    for _ in range(2):
        pool.acquire(conv_id="c1")
    pub = {a["id"]: a for a in pool.public_accounts()}
    assert pub["default"]["usage"]["requests_today"] == 2
    assert pub["default"]["blocked"] is True
    assert pub["default"]["blocked_reason"] == "daily_request_limit"
    assert pub[acc2["id"]]["blocked"] is False
    # 仍能选到第二个账号
    account, _ = pool.acquire(conv_id="c1")
    assert account.id == acc2["id"]


def test_usage_resets_next_day(tmp_path):
    pool, _ = _make_pool(tmp_path)
    pool.update_account("default", {"daily_token_limit": 100})
    pool.record_usage("default", {"prompt_tokens": 200})
    assert pool.public_accounts()[0]["blocked"] is True
    # 模拟跨天
    pool.accounts[0].usage_date = "2000-01-01"
    pub = pool.public_accounts()[0]
    assert pub["blocked"] is False
    assert pub["usage"]["tokens_today"] == 0
    assert pub["usage"]["requests_today"] == 0
    account, _ = pool.acquire()
    assert account.id == "default"


def test_update_account_validates_limits(tmp_path):
    pool, _ = _make_pool(tmp_path)
    for bad in (-1, "abc"):
        with pytest.raises(AccountPoolError):
            pool.update_account("default", {"daily_token_limit": bad})
    with pytest.raises(AccountPoolError):
        pool.update_account("missing", {"enabled": False})
    acc = pool.update_account("default", {"enabled": False, "daily_token_limit": 0})
    assert acc["enabled"] is False
    with pytest.raises(AccountPoolError) as exc:
        pool.acquire()
    assert exc.value.error_type == "no_account"


# ---------------------------------------------------------------------------
# 选择：会话粘性 / 轮询 / 限频冷却
# ---------------------------------------------------------------------------

def test_affinity_and_round_robin(tmp_path):
    pool, _ = _make_pool(tmp_path)
    session = _write_session(tmp_path / "s2.json", uid="uid-2", nickname="Second")
    acc2 = pool.add_from_session(session)
    ids = [a["id"] for a in pool.public_accounts()]
    assert len(ids) == 2
    # 同一会话粘性：两次都落到同一账号
    a1, _ = pool.acquire(conv_id="conv-A")
    a2, _ = pool.acquire(conv_id="conv-A")
    assert a1.id == a2.id
    # 不同会话轮询：应覆盖到另一个账号
    seen = {pool.acquire(conv_id=f"conv-{i}")[0].id for i in range(4)}
    assert seen == set(ids)
    assert acc2["id"] in seen


def test_rate_limit_cooldown_rotates_and_fail_open(tmp_path):
    pool, _ = _make_pool(tmp_path)
    session = _write_session(tmp_path / "s2.json", uid="uid-2", nickname="Second")
    acc2 = pool.add_from_session(session)
    pool.note_rate_limit("default", "usage exceeds frequency limit")
    pub = {a["id"]: a for a in pool.public_accounts()}
    assert pub["default"]["in_cooldown"] is True
    assert pub["default"]["cooldown_remaining_seconds"] > 0
    # 另一个账号被选中
    for i in range(3):
        account, _ = pool.acquire(conv_id=f"c{i}")
        assert account.id == acc2["id"]
    # 两个账号都冷却：fail-open，仍会尝试最早解冷却的那个
    pool.note_rate_limit(acc2["id"], "usage exceeds frequency limit")
    account, _ = pool.acquire(conv_id="c9")
    assert account.id in ("default", acc2["id"])
    # 成功调用清除该账号冷却
    pool.note_success("default")
    assert pool.public_accounts()[0 if pool.accounts[0].id == "default" else 1]["in_cooldown"] is False


def test_rate_limit_parses_upstream_reset_time(tmp_path):
    pool, _ = _make_pool(tmp_path)
    import datetime as dt
    reset = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))) + dt.timedelta(hours=1)
    text = f"usage exceeds frequency limit, reset at {reset.strftime('%Y-%m-%d %H:%M:%S')} UTC+8"
    remaining = pool.note_rate_limit("default", text)
    assert 3500 < remaining <= 3700


# ---------------------------------------------------------------------------
# 签到
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=None, content_type="application/json"):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {}, ensure_ascii=False)
        self.headers = {"content-type": content_type}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeHttpxClient:
    response = _FakeResp(200, {"code": 0, "msg": "OK", "data": {"credit": 25}})
    calls = []

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        _FakeHttpxClient.calls.append({"url": url, "headers": headers, "json": json})
        return _FakeHttpxClient.response


def test_checkin_success_records_and_persists(tmp_path, monkeypatch):
    _FakeHttpxClient.calls = []
    _FakeHttpxClient.response = _FakeResp(200, {"code": 0, "msg": "OK", "data": {"credit": 25}})
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    pool, _ = _make_pool(tmp_path)
    result = pool.checkin("default")
    assert result["ok"] is True
    assert result["state"] == "checked"
    assert result["data"] == {"credit": 25}
    assert len(_FakeHttpxClient.calls) == 1
    call = _FakeHttpxClient.calls[0]
    assert call["url"] == "https://www.workbuddy.ai/v2/billing/meter/daily-checkin"
    assert call["headers"]["Authorization"].startswith("Bearer ")
    assert call["headers"]["X-User-Id"] == "uid-1"
    pub = pool.public_accounts()[0]
    assert pub["checkin_checked_today"] is True
    assert pub["last_checkin_result"] == "checked"
    assert "code=0" in (pub["last_checkin_detail"] or "")
    # 重新从磁盘加载仍保留签到状态
    pool2 = AccountPool.for_client(pool.accounts[0].client,
                                   accounts_file=tmp_path / "accounts.json")
    pub2 = pool2.public_accounts()[0]
    assert pub2["last_checkin_result"] == "checked"
    assert pub2["checkin_checked_today"] is True


def test_checkin_already_and_pending(tmp_path, monkeypatch):
    _FakeHttpxClient.calls = []
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    pool, _ = _make_pool(tmp_path)
    _FakeHttpxClient.response = _FakeResp(200, {"code": 0, "msg": "今天已签到"})
    r = pool.checkin("default")
    assert r["ok"] is True and r["state"] == "already"
    _FakeHttpxClient.response = _FakeResp(200, {"code": 0, "msg": "请求处理中，请勿重复操作"})
    r = pool.checkin("default")
    assert r["ok"] is False and r["state"] == "pending"
    pub = pool.public_accounts()[0]
    # 当天已经成功签到后，后续 pending/failed 尝试不能把成功状态覆盖掉
    assert pub["last_checkin_result"] == "already"


def test_checkin_already_keeps_original_checkin_time(tmp_path, monkeypatch):
    _FakeHttpxClient.calls = []
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    pool, _ = _make_pool(tmp_path)
    _FakeHttpxClient.response = _FakeResp(200, {"code": 0, "msg": "OK"})
    assert pool.checkin("default")["state"] == "checked"
    first_time = pool.accounts[0].last_checkin
    # 今天再次点击（HTTP 400 + code 10001 已签到）不应覆盖首次成功时间
    _FakeHttpxClient.response = _FakeResp(400, {"code": 10001, "msg": "今天已签到，请明天再来"})
    r = pool.checkin("default")
    assert r["ok"] is True and r["state"] == "already"
    assert pool.accounts[0].last_checkin == first_time
    assert pool.accounts[0].last_checkin_result == "already"
    assert pool.public_accounts()[0]["checkin_checked_today"] is True


def test_checkin_http_401_reports_failure(tmp_path, monkeypatch):
    _FakeHttpxClient.calls = []
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    _FakeHttpxClient.response = _FakeResp(
        401, payload=None,
        text="<html><head><title>401 Authorization Required</title></head><body>openresty</body></html>",
        content_type="text/html",
    )
    pool, _ = _make_pool(tmp_path, realm="cn", name="cn-session")
    r = pool.checkin("default")
    assert r["ok"] is False
    assert r["state"] == "failed"
    assert r["http_status"] == 401
    assert "401" in r["error"]
    pub = pool.public_accounts()[0]
    assert pub["last_checkin_result"] == "failed"
    assert pub["checkin_checked_today"] is False
    assert "签到失败" in (pub["last_error"] or "")


class _SeqHttpxClient:
    """按顺序返回响应/抛异常的假 httpx.Client，用于签到重试测试。"""
    events = []
    calls = []

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        _SeqHttpxClient.calls.append({"url": url, "headers": headers, "json": json})
        ev = _SeqHttpxClient.events.pop(0)
        if isinstance(ev, Exception):
            raise ev
        return ev


def test_checkin_retries_transient_connect_error(tmp_path, monkeypatch):
    """DNS/连接抖动时像上游 http_json 一样重试 3 次，而不是一次失败就记失败。"""
    import httpx as _httpx
    _SeqHttpxClient.calls = []
    _SeqHttpxClient.events = [
        _httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known"),
        _httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known"),
        _FakeResp(200, {"code": 0, "msg": "OK"}),
    ]
    monkeypatch.setattr(ap.httpx, "Client", _SeqHttpxClient)
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)
    pool, _ = _make_pool(tmp_path, realm="cn", name="cn-session")
    r = pool.checkin("default", trigger="scheduler")
    assert r["ok"] is True and r["state"] == "checked"
    assert len(_SeqHttpxClient.calls) == 3
    assert all(c["url"] == "https://www.codebuddy.cn/v2/billing/meter/daily-checkin" for c in _SeqHttpxClient.calls)
    assert pool.public_accounts()[0]["checkin_checked_today"] is True


def test_checkin_network_failure_verifies_upstream_status(tmp_path, monkeypatch):
    """请求全失败但上游状态显示今日已签 → 视为已签到，不误记失败。"""
    import httpx as _httpx
    _SeqHttpxClient.calls = []
    _SeqHttpxClient.events = [
        _httpx.ConnectError("boom"),
        _httpx.ConnectError("boom"),
        _httpx.ConnectError("boom"),
        _FakeResp(200, {"code": 0, "msg": "OK", "data": {
            "today_checked_in": True, "today_credit": 100, "streak_days": 6}}),
    ]
    monkeypatch.setattr(ap.httpx, "Client", _SeqHttpxClient)
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)
    pool, _ = _make_pool(tmp_path, realm="cn", name="cn-session")
    r = pool.checkin("default")
    assert r["ok"] is True and r["state"] == "already"
    assert "+100 积分" in r["msg"]
    assert len(_SeqHttpxClient.calls) == 4
    assert _SeqHttpxClient.calls[-1]["url"].endswith("/v2/billing/meter/checkin-activity-status")
    assert pool.public_accounts()[0]["checkin_checked_today"] is True


def test_scheduler_retries_once_on_transient_checkin_failure(tmp_path, monkeypatch):
    pool, _ = _make_pool(tmp_path, realm="cn", name="cn-session")
    hour = time.localtime().tm_hour
    pool.save_settings({"checkin_enabled": True, "checkin_hours": [hour]})
    calls = []
    results = [
        {"account_id": "default", "ok": False, "state": "failed",
         "error": "ConnectError: [Errno 8] nodename nor servname provided, or not known"},
        {"account_id": "default", "ok": True, "state": "checked", "code": 0, "msg": "OK"},
    ]

    def fake_checkin(acc_id, trigger="manual"):
        calls.append((acc_id, trigger))
        return results[len(calls) - 1]

    monkeypatch.setattr(pool, "checkin", fake_checkin)
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)
    pool._maybe_auto_checkin()
    assert calls == [("default", "scheduler"), ("default", "scheduler")]
    assert pool.checkin_status()["last_summary"][0]["ok"] is True


def test_checkin_all_handles_enabled_only(tmp_path, monkeypatch):
    _FakeHttpxClient.calls = []
    _FakeHttpxClient.response = _FakeResp(200, {"code": 0, "msg": "OK"})
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)
    pool, _ = _make_pool(tmp_path)
    acc2 = pool.add_from_session(_write_session(tmp_path / "s2.json", uid="uid-2"))
    pool.update_account(acc2["id"], {"enabled": False})
    results = pool.checkin_all()
    assert len(results) == 1
    assert results[0]["account_id"] == "default"
    assert results[0]["ok"] is True


def test_save_settings_validates_and_persists(tmp_path):
    pool, _ = _make_pool(tmp_path)
    s = pool.save_settings({"checkin_enabled": False, "checkin_hours": "8, 20"})
    assert s["checkin_enabled"] is False
    assert s["checkin_hours"] == [8, 20]
    with pytest.raises(AccountPoolError):
        pool.save_settings({"checkin_hours": []})
    with pytest.raises(AccountPoolError):
        pool.save_settings({"checkin_hours": "25"})
    data = json.loads((tmp_path / "accounts.json").read_text())
    assert data["settings"]["checkin_hours"] == [8, 20]
    assert data["settings"]["checkin_enabled"] is False


def test_scheduler_runs_once_per_hour_per_account(tmp_path, monkeypatch):
    pool, _ = _make_pool(tmp_path)
    hour = time.localtime().tm_hour
    pool.save_settings({"checkin_enabled": True, "checkin_hours": [hour]})
    calls = []

    def fake_checkin(acc_id, trigger="manual"):
        calls.append((acc_id, trigger))
        return {"account_id": acc_id, "ok": True, "state": "checked"}

    monkeypatch.setattr(pool, "checkin", fake_checkin)
    pool._maybe_auto_checkin()
    assert calls == [("default", "scheduler")]
    # 同一整点不重复触发
    pool._maybe_auto_checkin()
    assert calls == [("default", "scheduler")]
    # 今天已签到的账号不再触发
    pool.accounts[0].last_checkin = time.strftime("%Y-%m-%d 00:00:00")
    pool._auto_attempted.clear()
    pool._maybe_auto_checkin()
    assert calls == [("default", "scheduler")]
    # 关闭自动签到 → 不调用
    pool.accounts[0].last_checkin = None
    pool.save_settings({"checkin_enabled": False})
    pool._maybe_auto_checkin()
    assert calls == [("default", "scheduler")]


def test_public_accounts_never_leaks_tokens(tmp_path):
    pool, _ = _make_pool(tmp_path)
    text = json.dumps(pool.public_accounts(), ensure_ascii=False)
    session = json.loads((tmp_path / "session.json").read_text())
    assert session["auth"]["accessToken"] not in text
    assert session["auth"]["refreshToken"] not in text


# ---------------------------------------------------------------------------
# 代理集成：默认关闭熔断 / 控制台 API
# ---------------------------------------------------------------------------

@pytest.fixture
def harness(tmp_path, monkeypatch):
    """复用 test_p2_behavior 的 mock 夹具（httpx.AsyncClient.send 打桩）。"""
    import httpx
    from test_p2_behavior import Harness, _FakeResp, _FakeBillingResp

    h = Harness(tmp_path)

    async def _fake_send(self, request, *, stream=False, **kwargs):
        if h.script:
            cfg = h.script.pop(0)
        else:
            cfg = {"status": 200, "lines": [
                'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}',
                "data: [DONE]"]}
        h.captured.append({"method": request.method, "url": str(request.url),
                           "headers": request.headers, "content": request.content})
        return _FakeResp(lines=cfg.get("lines") or (), exc=cfg.get("exc"),
                         status_code=cfg.get("status", 200), body=cfg.get("body", b""))

    async def _fake_post(self, url, *args, **kwargs):
        h.billing_calls.append(str(url))
        cfg = h.billing
        if isinstance(cfg, Exception):
            raise cfg
        return _FakeBillingResp(status_code=cfg.get("status", 200),
                                json_data=cfg.get("json"), text=cfg.get("text"))

    monkeypatch.setattr(httpx.AsyncClient, "send", _fake_send)
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
    yield h
    proxy.proxy_state = None


def test_proxy_breaker_disabled_by_default(harness):
    """默认不熔断：429 之后第二次请求仍会打到上游，不再被快速失败拦截。"""
    from test_p2_behavior import _chat_body, _future_reset_str

    state = harness.make_state(breaker_enabled=False)
    harness.set_state(state)
    body = json.dumps({"error": {"message": f"usage will reset at {_future_reset_str(2.0)} UTC+8",
                                 "code": 6004}})
    harness.script = [
        {"status": 429, "body": body.encode()},
        {"status": 200, "lines": ['data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}', "data: [DONE]"]},
    ]
    r1 = harness.post(_chat_body("m-429-off"))
    assert r1.status_code == 429
    # 账号被记冷却（多账号轮换用），但网关不禁用请求
    r2 = harness.post(_chat_body("m-429-off"))
    assert r2.status_code == 200
    assert len(harness.captured) == 2
    assert state.breaker.check(state.client.endpoint, "m-429-off")[0] is False


def _console_state(tmp_path):
    pool, client = _make_pool(tmp_path)
    state = proxy.ProxyState(
        client=client,
        mock_dir=None,
        pool=pool,
        log_file=tmp_path / "proxy.log",
        enable_desensitize=False,
        enable_optimize_context=False,
        verbose_llm=False,
        logger=None,
        device_token=None,
    )
    proxy.proxy_state = state
    return state


def test_console_page_and_overview_api(tmp_path):
    _console_state(tmp_path)
    with TestClient(proxy.app) as tc:
        page = tc.get("/")
        assert page.status_code == 200
        assert "WorkBuddy Bridge" in page.text
        assert "多账号" in page.text
        assert tc.get("/console").status_code == 200
        data = tc.get("/api/overview").json()
        assert data["realm"] == "globe"
        assert data["accounts_total"] == 1
        assert data["accounts_available"] == 1
        assert data["breaker_enabled"] is False
        assert data["rate_limiter"]["rate_qps"] == 0.0
        accs = tc.get("/api/accounts").json()["accounts"]
        assert len(accs) == 1 and accs[0]["id"] == "default"


def test_console_account_crud_and_limits(tmp_path):
    _console_state(tmp_path)
    with TestClient(proxy.app) as tc:
        # 添加账号（粘贴 session）
        session = _write_session(tmp_path / "new.json", uid="uid-9", nickname="Newbie")
        r = tc.post("/api/accounts", json={"session": session, "label": "小号"})
        assert r.status_code == 200
        acc = r.json()["account"]
        assert acc["label"] == "小号" and acc["uid"] == "uid-9"
        acc_id = acc["id"]
        # 修改限额
        r = tc.patch(f"/api/accounts/{acc_id}", json={
            "daily_token_limit": 5000, "daily_request_limit": 20,
        })
        assert r.status_code == 200
        a = r.json()["account"]
        assert a["daily_token_limit"] == 5000
        assert a["daily_request_limit"] == 20
        # 停用
        r = tc.patch(f"/api/accounts/{acc_id}", json={"enabled": False})
        assert r.json()["account"]["enabled"] is False
        # 非法限额
        r = tc.patch(f"/api/accounts/{acc_id}", json={"daily_token_limit": -5})
        assert r.status_code == 400
        # 删除
        assert tc.delete(f"/api/accounts/{acc_id}").status_code == 200
        assert tc.delete(f"/api/accounts/{acc_id}").status_code == 404
        assert len(tc.get("/api/accounts").json()["accounts"]) == 1


def test_console_checkin_settings_and_logs_api(tmp_path, monkeypatch):
    state = _console_state(tmp_path)
    # 写几行日志
    (tmp_path / "proxy.log").write_text(
        '2026-12-22 20:00:00 [INFO] upstream_request: {"protocol": "openai", "model": "m1", "conv_id": "c1"}\n'
        '2026-12-22 20:00:01 [ERROR] upstream_error: {"protocol": "openai", "status": 429, "detail": "limit"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    _FakeHttpxClient.response = _FakeResp(200, {"code": 0, "msg": "OK", "data": {"credit": 25}})
    _FakeHttpxClient.calls = []
    with TestClient(proxy.app) as tc:
        r = tc.get("/api/checkin")
        assert r.status_code == 200
        assert r.json()["enabled"] is True
        # 设置
        r = tc.post("/api/checkin/settings", json={"checkin_enabled": False, "checkin_hours": [8, 20]})
        assert r.status_code == 200
        assert r.json()["settings"]["checkin_hours"] == [8, 20]
        # 单号签到
        r = tc.post("/api/accounts/default/checkin")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        # 批量签到
        r = tc.post("/api/accounts/checkin-all")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        # 日志
        logs = tc.get("/api/logs?lines=10").json()["lines"]
        assert len(logs) == 2
        assert logs[0]["event"] == "upstream_request"
        assert logs[1]["level"] == "ERROR"
        assert "status=429" in logs[1]["summary"]

# ---------------------------------------------------------------------------
# 余额（credits）
# ---------------------------------------------------------------------------

def test_parse_credits_payload_cn_and_globe():
    cn_payload = {"code": 0, "data": {"Response": {"Data": {"Accounts": [
        {"PackageName": "A", "CapacityRemainPrecise": "1500", "CapacitySizePrecise": "2000"},
        {"PackageName": "B", "CapacityRemainPrecise": "100", "CapacitySizePrecise": "100"},
    ]}}}}
    r = ap.parse_credits_payload(cn_payload)
    assert r["total_remain"] == 1600
    assert r["total_size"] == 2100
    assert r["used"] == 500
    assert abs(r["usage_ratio"] - 500 / 2100) < 1e-4
    assert len(r["accounts"]) == 2

    globe_payload = {"Accounts": [
        {"PackageName": "Free", "CapacityRemainPrecise": "100", "CapacitySizePrecise": "100"},
    ]}
    g = ap.parse_credits_payload(globe_payload)
    assert g["total_remain"] == 100 and g["used"] == 0

    # 国内版当前周期余额：CapacityRemainPrecise=500 但 CycleCapacityRemainPrecise=474.09
    cycle_payload = {"data": {"Response": {"Data": {"Accounts": [
        {"PackageName": "体验版", "CapacityRemainPrecise": 500, "CapacitySizePrecise": 500,
         "CapacityRemain": 500, "CapacitySize": 500,
         "CycleCapacityRemainPrecise": "474.09", "CycleCapacitySizePrecise": "500"},
    ]}}}}
    c = ap.parse_credits_payload(cycle_payload)
    assert c["total_remain"] == 474.09
    assert c["total_size"] == 500
    assert abs(c["used"] - 25.91) < 1e-6
    pc = proxy._parse_credits_payload(cycle_payload)
    assert pc["total_remain"] == 474.09 and pc["total_size"] == 500


def test_fetch_credits_for_client_cn_url_and_headers(tmp_path, monkeypatch):
    pool, client = _make_pool(tmp_path, realm="cn")
    monkeypatch.setattr(ap.httpx, "Client", _FakeHttpxClient)
    _FakeHttpxClient.calls = []
    _FakeHttpxClient.response = _FakeResp(200, {"data": {"Response": {"Data": {"Accounts": [
        {"PackageName": "P", "CapacityRemainPrecise": "2500", "CapacitySizePrecise": "2500"},
    ]}}}})
    res = ap.fetch_credits_for_client(client, "cn")
    assert res["available"] is True
    assert res["total_remain"] == 2500
    call = _FakeHttpxClient.calls[0]
    assert call["url"] == "https://www.codebuddy.cn/v2/billing/meter/get-user-resource"
    assert call["headers"]["X-Client-Platform"] == "web"
    assert call["headers"]["User-Agent"].startswith("CodeBuddy/")


def test_fetch_all_credits_caches_and_updates_public_account(tmp_path, monkeypatch):
    pool, _ = _make_pool(tmp_path)
    calls = []

    def fake_fetch(client, realm=None, timeout=15.0):
        calls.append(realm)
        return {"available": True, "status": "ok", "total_remain": 125, "total_size": 200,
                "used": 75, "usage_ratio": 0.375, "accounts": [], "fetched_at": int(time.time())}

    monkeypatch.setattr(ap, "fetch_credits_for_client", fake_fetch)
    first = pool.fetch_all_credits()
    assert first["cached"] is False and first["credits"]["default"]["total_remain"] == 125
    assert calls == ["globe"]
    # 缓存生效
    second = pool.fetch_all_credits()
    assert second["cached"] is True and len(calls) == 1
    # 强制刷新
    third = pool.fetch_all_credits(refresh=True)
    assert third["cached"] is False and len(calls) == 2
    acc = pool.public_accounts()[0]
    assert acc["credits"]["total_remain"] == 125


def test_refresh_credits_after_checkin_polls_until_settled(tmp_path, monkeypatch):
    pool, _ = _make_pool(tmp_path)
    seq = [
        {"available": True, "status": "ok", "total_remain": 100.0, "total_size": 100.0,
         "used": 0.0, "usage_ratio": 0.0, "accounts": [], "fetched_at": int(time.time())},
        {"available": True, "status": "ok", "total_remain": 125.0, "total_size": 125.0,
         "used": 0.0, "usage_ratio": 0.0, "accounts": [], "fetched_at": int(time.time())},
    ]
    calls = []

    def fake_fetch(client, realm=None, timeout=15.0):
        calls.append(1)
        return seq[0] if len(calls) == 1 else seq[1]

    monkeypatch.setattr(ap, "fetch_credits_for_client", fake_fetch)
    pool._credits_cache = {"default": seq[0]}
    pool.refresh_credits_after_checkin(
        "default", state="checked", before_remain=100.0,
        poll_attempts=3, poll_interval=0.0,
    )
    assert len(calls) >= 2
    assert pool._credits_cache["default"]["total_remain"] == 125.0


def test_refresh_credits_after_checkin_keeps_cache_invalid_if_not_settled(tmp_path, monkeypatch):
    pool, _ = _make_pool(tmp_path)
    stale = {"available": True, "status": "ok", "total_remain": 100.0, "total_size": 100.0,
             "used": 0.0, "usage_ratio": 0.0, "accounts": [], "fetched_at": int(time.time())}

    monkeypatch.setattr(ap, "fetch_credits_for_client", lambda *a, **kw: stale)
    pool._credits_cache = {"default": stale}
    pool.refresh_credits_after_checkin(
        "default", state="checked", before_remain=100.0,
        poll_attempts=2, poll_interval=0.0,
    )
    assert pool._credits_cache == {}
    assert pool._credits_fetched_at == 0.0


def test_api_credits_and_local_cors(tmp_path, monkeypatch):
    _console_state(tmp_path)

    def fake_fetch(client, realm=None, timeout=15.0):
        return {"available": True, "status": "ok", "total_remain": 125, "total_size": 200,
                "used": 75, "usage_ratio": 0.375, "accounts": [], "fetched_at": int(time.time())}

    monkeypatch.setattr(ap, "fetch_credits_for_client", fake_fetch)
    with TestClient(proxy.app) as tc:
        r = tc.get("/api/credits", headers={"Origin": "http://127.0.0.1:8787"})
        assert r.status_code == 200
        data = r.json()
        assert data["realm"] == "globe"
        assert data["credits"]["default"]["total_remain"] == 125
        # 只放行本机回环来源的 CORS
        assert r.headers.get("access-control-allow-origin") == "http://127.0.0.1:8787"
        r2 = tc.get("/api/credits", headers={"Origin": "https://evil.example"})
        assert r2.headers.get("access-control-allow-origin") is None
        # /api/accounts 也带上 credits
        acc = tc.get("/api/accounts").json()["accounts"][0]
        assert acc["credits"]["total_remain"] == 125
