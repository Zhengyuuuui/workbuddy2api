"""保活 / refresh 单飞 / 设备身份 的回归测试。

这些机制对应的问题（都是实测踩过的）：

  1. **refreshToken 是一次性的** —— 同账号并发 refresh 会把同一个 RT 送
     上游两次，第二次必然撞 12153（invalid_grant: refresh token revoked），
     整条 RT 链作废 → 账号恒 401，只能人工重登。这是「随机掉登录」的根因。
  2. **跨进程竞态** —— 同一账号的凭证可能同时被两个进程读到；失败时要能
     回读磁盘、采纳别人已经换好的 token。
  3. **保活** —— RT 长期不轮换会自行过期；accessToken 还剩 28 天不代表 RT
     还活着。
  4. **设备身份** —— chat 侧是**会话级** X-Session-ID（官方做法），
     billing 侧是**账号级**设备标识（社区做法）。两者语义不同，不能混用。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import codebuddy_client_demo  # noqa: E402
import device_identity  # noqa: E402
import session_sync  # noqa: E402


# ── 设备身份 ────────────────────────────────────────────────


def test_billing_device_headers_are_account_stable():
    """billing 侧设备标识：同账号恒定、账号间互异、uid 为空不注入。"""
    a = device_identity.billing_device_headers("uid-1")
    b = device_identity.billing_device_headers("uid-1")
    c = device_identity.billing_device_headers("uid-2")

    assert a == b, "同一账号必须得到同一组设备头（跨重启恒定）"
    assert a != c, "不同账号必须得到不同设备头"
    assert set(a) == {"X-Machine-ID", "X-Session-ID"}
    assert device_identity.billing_device_headers("") == {}
    assert device_identity.billing_device_headers(None) == {}


def test_billing_device_header_matches_reference_derivation():
    """派生规则必须与社区实现逐字一致（固定盐 "wb2a:"、截 18 字节 hex）。

    两边派生出的值不同 = 同一个账号在两条路上被判成两台设备。
    """
    import hashlib

    uid = "896d09c3-081a-4ca1-86b0-416a953c94c9"
    expected = hashlib.sha256(f"wb2a:machine:{uid}".encode()).hexdigest()[:36]
    assert device_identity.derive_account_stable_id(uid, "machine") == expected


def test_session_id_header_value_strips_separators():
    """官方做法：session id 去掉连字符（uuid 形态）。"""
    assert device_identity.session_id_header_value("a1b2-c3d4-e5f6") == "a1b2c3d4e5f6"
    assert device_identity.session_id_header_value("") == ""
    assert device_identity.session_id_header_value(None) == ""


def test_chat_headers_do_not_carry_account_level_device_headers(tmp_path):
    """chat 链路**不能**带账号级 X-Machine-ID。

    官方 chat 请求根本不发 X-Machine-ID；X-Session-ID 必须是会话级的。
    带账号级常量会让一个账号的所有会话共用同一个 session id —— 更异常。
    """
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com",
        session_file=tmp_path / "never-written.json",
    )
    client.session = {"auth": {"accessToken": "at"}, "account": {"uid": "uid-x"}}
    headers = client.auth_headers()

    assert "X-Machine-ID" not in headers
    assert "X-Session-ID" not in headers


# ── refresh 单飞 ────────────────────────────────────────────


def _write_session(path: pathlib.Path, uid: str = "uid-1",
                   refresh_token: str = "rt-0") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "auth": {"accessToken": "at-0", "refreshToken": refresh_token,
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")


def test_refresh_is_serialized_per_account(tmp_path):
    """同账号并发 refresh 必须串行 —— 并发会把同一个 RT 送上游两次。"""
    sess = tmp_path / "s.json"
    _write_session(sess)
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=sess)

    guard = threading.Lock()
    state = {"calls": 0, "concurrent": 0, "max_concurrent": 0}

    def _fake_request(method, path, *, headers=None, body=None, timeout=30):
        with guard:
            state["calls"] += 1
            state["concurrent"] += 1
            state["max_concurrent"] = max(state["max_concurrent"], state["concurrent"])
        try:
            time.sleep(0.05)
            return {"accessToken": "at-new", "refreshToken": "rt-new", "expiresIn": 3600}
        finally:
            with guard:
                state["concurrent"] -= 1

    client._request = _fake_request  # type: ignore[assignment]

    results: list[bool] = []
    threads = [
        threading.Thread(target=lambda: results.append(client.refresh()))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(results) == 4
    assert all(results), "四次 refresh 都应成功"
    assert state["max_concurrent"] == 1, (
        f"同账号 refresh 必须串行，实际最大并发 {state['max_concurrent']}")


def test_refresh_failure_adopts_newer_tokens_from_disk(tmp_path):
    """refresh 撞 12153 时回读磁盘，采纳别人换好的 token 重试。

    场景：另一个进程刚刷新了这个账号并写回磁盘；我们内存里这份 RT 已作废。

    同时验证**只重试一次**：再多试就是把同一个 RT 反复送上游 —— 正是把
    账号作废的原因。
    """
    sess = tmp_path / "s.json"
    _write_session(sess)
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=sess)

    calls = {"n": 0}

    def _fake_request(method, path, *, headers=None, body=None, timeout=30):
        calls["n"] += 1
        if calls["n"] == 1:
            # 第一次：用内存里那份（已作废的）RT → 上游拒绝。
            # 同时模拟「另一个进程已刷新并写回磁盘」。
            _write_session(sess, refresh_token="rt-disk")
            raise codebuddy_client_demo.CodeBuddyError(
                'HTTP 401 /v2/plugin/auth/token/refresh: {"code":12153,'
                '"msg":"refresh token revoked"}')
        # 第二次：用磁盘上的 rt-disk 成功
        return {"accessToken": "at-disk", "refreshToken": "rt-disk", "expiresIn": 3600}

    client._request = _fake_request  # type: ignore[assignment]

    assert client.refresh() is True
    assert calls["n"] == 2, "第一次失败后应采纳磁盘 token 重试一次，且只重试一次"

    saved = json.loads(sess.read_text())
    assert saved["auth"]["refreshToken"] == "rt-disk"
    assert saved["auth"]["accessToken"] == "at-disk"


def test_refresh_does_not_retry_on_unrelated_error(tmp_path):
    """非 12153 类错误不该触发「采纳磁盘 token」重试（避免无谓的二次请求）。"""
    sess = tmp_path / "s.json"
    _write_session(sess)
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=sess)

    calls = {"n": 0}

    def _fake_request(method, path, *, headers=None, body=None, timeout=30):
        calls["n"] += 1
        raise codebuddy_client_demo.CodeBuddyError("HTTP 500 /v2/plugin: upstream boom")

    client._request = _fake_request  # type: ignore[assignment]

    with pytest.raises(codebuddy_client_demo.CodeBuddyError):
        client.refresh()
    assert calls["n"] == 1


def test_adopt_newer_tokens_from_disk_detects_change(tmp_path):
    sess = tmp_path / "s.json"
    _write_session(sess)
    current = {"auth": {"refreshToken": "rt-0"}}

    # 磁盘与内存一致 → 不采纳
    assert session_sync.adopt_newer_tokens_from_disk(sess, current) is None

    # 磁盘换新 → 采纳
    disk = json.loads(sess.read_text())
    disk["auth"]["refreshToken"] = "rt-new"
    sess.write_text(json.dumps(disk), encoding="utf-8")
    adopted = session_sync.adopt_newer_tokens_from_disk(sess, current)
    assert adopted is not None
    assert adopted["auth"]["refreshToken"] == "rt-new"


def test_session_file_lock_is_reentrant_and_cross_thread_safe(tmp_path):
    """文件锁要能重入（同线程嵌套），且跨线程互斥。

    重入是**必须的**：flock 的锁挂在打开文件描述上，同线程第二次 open
    同一锁文件再 LOCK_EX 会永久阻塞（死等自己解锁）。refresh 失败后回读
    磁盘 → 写回 → 又要拿同一把锁，这条嵌套路径真实存在。
    """
    sess = tmp_path / "s.json"
    sess.write_text("{}", encoding="utf-8")

    with session_sync.session_file_lock(sess):
        with session_sync.session_file_lock(sess):
            with session_sync.session_file_lock(sess):
                pass

    order: list[str] = []
    barrier = threading.Event()

    def _worker(tag: str):
        with session_sync.session_file_lock(sess):
            order.append(f"{tag}-in")
            barrier.wait(timeout=5)
            order.append(f"{tag}-out")

    t1 = threading.Thread(target=_worker, args=("a",))
    t2 = threading.Thread(target=_worker, args=("b",))
    t1.start()
    time.sleep(0.1)
    t2.start()
    time.sleep(0.3)
    barrier.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    # 两段临界区不能交错
    assert order in (["a-in", "a-out", "b-in", "b-out"],
                     ["b-in", "b-out", "a-in", "a-out"]), order


def test_session_file_lock_reentrancy_does_not_deadlock(tmp_path):
    """重入必须在有限时间内返回（回归：曾经会永久阻塞）。"""
    sess = tmp_path / "s.json"
    sess.write_text("{}", encoding="utf-8")

    done = threading.Event()

    def _worker():
        with session_sync.session_file_lock(sess):
            with session_sync.session_file_lock(sess):
                pass
        done.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    assert done.wait(timeout=10), "重入获取锁必须能完成（不能死锁）"


# ── 保活判定 ────────────────────────────────────────────────


def _client_with(tmp_path, *, access_exp_ms=None, last_refresh_ms=None,
                 has_rt=True):
    sess = tmp_path / "k.json"
    sess.write_text(json.dumps({
        "auth": {"accessToken": "at", "domain": "www.codebuddy.cn"},
        "account": {"uid": "uid-1"},
    }), encoding="utf-8")
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=sess)
    auth = {"accessToken": "at"}
    if has_rt:
        auth["refreshToken"] = "rt"
    if access_exp_ms is not None:
        auth["expiresAt"] = access_exp_ms
    if last_refresh_ms is not None:
        auth["lastRefreshTime"] = last_refresh_ms
    client.session = {"auth": auth, "account": {"uid": "uid-1"}}
    return client, sess


def test_keepalive_not_due_when_token_fresh(tmp_path):
    """AT 还很久 → 不该发请求（保活不是无条件轮询）。"""
    now = int(time.time() * 1000)
    client, _ = _client_with(tmp_path, access_exp_ms=now + 30 * 24 * 3600 * 1000)
    assert client.keepalive_due(now_ms=now) is False


def test_keepalive_due_when_token_near_expiry(tmp_path):
    """AT 剩余不足 72 小时 → 该刷新。"""
    now = int(time.time() * 1000)
    client, _ = _client_with(tmp_path, access_exp_ms=now + 24 * 3600 * 1000)
    assert client.keepalive_due(now_ms=now) is True


def test_keepalive_due_when_session_file_stale(tmp_path):
    """auth 文件超 14 天没写过 → 强制刷新（RT 会自行过期）。

    这是最容易被忽略的一条：AT 还剩 59 天看着很健康，但 RT 可能已经死了。
    """
    now = int(time.time() * 1000)
    client, sess = _client_with(tmp_path, access_exp_ms=now + 59 * 24 * 3600 * 1000)
    # 把文件 mtime 拨到 15 天前
    old = time.time() - 15 * 24 * 3600
    os.utime(sess, (old, old))
    assert client.keepalive_due(now_ms=now) is True


def test_keepalive_not_due_without_refresh_token(tmp_path):
    """没有 refreshToken → 保活无从谈起，不该触发。"""
    now = int(time.time() * 1000)
    client, _ = _client_with(tmp_path, access_exp_ms=now - 1000, has_rt=False)
    assert client.keepalive_due(now_ms=now) is False


def test_keepalive_unknown_expiry_uses_daily_gap(tmp_path):
    """到期未知 → 按兜底间隔判断；否则每轮都刷，闸门失效。"""
    now = int(time.time() * 1000)
    client, sess = _client_with(tmp_path)
    # 文件刚写过 → 不该刷
    assert client.keepalive_due(now_ms=now) is False
    # 拨到 25 小时前 → 该刷
    old = time.time() - 25 * 3600
    os.utime(sess, (old, old))
    assert client.keepalive_due(now_ms=now) is True


# ── refresh 落盘元数据 ─────────────────────────────────────


# ── chat 链路请求头 ─────────────────────────────────────────


def test_chat_headers_include_session_level_session_id(tmp_path):
    """chat 链路必须带**会话级** X-Session-ID（官方 genie 扩展的做法）。

    取值 = 会话标识去掉连字符；同一会话内保持一致，不同会话不同。
    """
    import codebuddy_proxy
    from codebuddy_proxy import _build_upstream_headers, ProxyState

    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=tmp_path / "s.json")
    client.session = {"auth": {"accessToken": "AT", "domain": "www.codebuddy.cn"},
                      "account": {"uid": "uid-1"}}

    # ⚠️ 必须显式指定 accounts_file：ProxyState 会建号池，不传的话会写
    # **真实的** ~/.workbuddy2api/cn/accounts.json（曾污染过真实号池）。
    state = ProxyState(client=client, mock_dir=None, log_file=None,
                       accounts_file=tmp_path / "accounts.json")
    _, headers = _build_upstream_headers(
        state, client, {"model": "deepseek-v4.1-flash"}, "conv-1234-abcd")

    assert "x-session-id" in headers
    # 去连字符
    assert "-" not in headers["x-session-id"]
    assert headers["x-session-id"]
    # 账号级设备头**不能**出现在 chat 链路
    assert "x-machine-id" not in headers


def test_billing_headers_use_account_device_identity(tmp_path):
    """billing 链路用**账号级**设备标识（与 chat 语义不同，不能混用）。"""
    import account_pool

    pool = account_pool.AccountPool(path=tmp_path / "a.json", realm="cn", persist=False)
    acc = account_pool.Account({
        "id": "x", "label": "L", "session_file": str(tmp_path / "sess.json"),
        "enabled": True,
    })

    class _C:
        session = {"auth": {"accessToken": "AT", "domain": "www.codebuddy.cn"},
                   "account": {"uid": "uid-1"}}
    acc.client = _C()
    pool.accounts = [acc]

    headers = pool._checkin_headers(acc)
    assert headers["X-Machine-ID"] == device_identity.derive_account_stable_id("uid-1", "machine")
    assert headers["X-Session-ID"] == device_identity.derive_account_stable_id("uid-1", "session")


# ── 单一凭证源（12153 根因）─────────────────────────────────


def test_default_client_is_repointed_to_pool_session(tmp_path):
    """主 session 与号池 session 是同一 uid 时，必须**共用一份凭证**。

    ## 为什么这是 12153 的根因

    refreshToken 是**一次性**的：每次 refresh 成功都轮换出新的 RT，旧的立即
    作废。若主 session 文件与号池 session 文件各自持有**同一个** RT
    （两份独立文件、同一份凭证），那么：

        任一处刷新 → 轮换出新 RT → 另一份持有的旧 RT 立刻作废
        → 两边互相把对方的凭证作废 → 账号恒 401（12153）

    正确处置是把主 client 重定向到号池账号的 session 文件（单一凭证源）：
    refresh 单飞按 uid 加锁覆盖两者，写回由文件锁保护，只有一份文件不会分叉。
    """
    import account_pool

    uid = "uid-shared"
    pool_sess = tmp_path / "pool" / "9ff304df.json"
    main_sess = tmp_path / "main.json"
    for path in (pool_sess, main_sess):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "auth": {"accessToken": "at", "refreshToken": "rt",
                     "domain": "www.codebuddy.cn"},
            "account": {"uid": uid, "nickname": "n"},
        }), encoding="utf-8")

    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "9ff304df",
            "label": "pooled",
            "session_file": str(pool_sess),
            "enabled": True,
        }],
    }), encoding="utf-8")

    main_client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=main_sess)
    pool = account_pool.AccountPool.for_client(
        main_client, accounts_file=accounts_file)

    # 不应因为 uid 重复而多出一个账号
    assert len(pool.accounts) == 1, "同一 uid 不应产生两个号池账号"

    # 主 client 必须被重定向到号池的 session 文件
    assert str(main_client.session_file) == str(pool_sess), (
        "主 client 应重定向到号池 session 文件（单一凭证源）")
    assert main_client.session.get("account", {}).get("uid") == uid


def _make_jwt(iat: int, jti: str = "x") -> str:
    """造一个带 iat claim 的假 JWT（只用于测签发时间比较）。"""
    import base64

    def seg(obj):
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'iat': iat, 'jti': jti})}.sig"


def test_subsecond_mtime_jitter_must_not_flip_decision(tmp_path):
    """**亚秒级**的 mtime 抖动不能翻转「谁更新鲜」的结论。

    ## 这是真实事故的最后一环

    现实里主 session 文件的 mtime 是亚秒精度（`…6820ms`），而号池的
    `imported_at_ms` 多半来自 JWT `iat`（**秒级**，`.000`）—— 两份**同一个**
    凭证在两处的记录最多差 999ms。

    若直接比 `main_mtime > pool_imported_at`，就会因为这 820ms 的假差值判定
    「主 session 更新鲜」→ 把**旧的死凭证**覆盖回号池 → 刚登录好的账号立刻
    又掉登录（重启网关必现）。

    修法：① 优先用凭证自身的签发时间（权威）；② 兜底比时间戳时加宽限窗口。
    """
    import account_pool

    uid = "uid-shared"
    pool_sess = tmp_path / "pool" / "9ff304df.json"
    main_sess = tmp_path / "main.json"
    pool_sess.parent.mkdir(parents=True, exist_ok=True)
    # 两份是**同一个**凭证（iat 完全相同）
    same = _make_jwt(2000, "same-rt")
    pool_sess.write_text(json.dumps({
        "auth": {"accessToken": _make_jwt(2000, "same-at"),
                 "refreshToken": same, "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")
    main_sess.write_text(json.dumps({
        "auth": {"accessToken": _make_jwt(2000, "same-at"),
                 "refreshToken": same, "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")

    # 主 session 的 mtime 比号池的 imported_at 晚 **820ms**（亚秒精度假差值）
    import time as _time
    pool_ms = 1798378346000  # 秒级：iat * 1000
    main_ms = pool_ms + 820   # 亚秒精度 → 看起来"更新"
    os.utime(main_sess, (main_ms / 1000, main_ms / 1000))

    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "9ff304df", "label": "pooled",
            "session_file": str(pool_sess), "enabled": True,
            "imported_at": "2026-12-27 21:32:26",
            "imported_at_ms": pool_ms,
        }],
    }), encoding="utf-8")

    main_client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=main_sess)
    pool = account_pool.AccountPool.for_client(
        main_client, accounts_file=accounts_file)

    acc = pool.accounts[0]
    # 签发时间完全相同 → 谁也不比谁更新 → 不覆盖
    assert pool._main_session_is_newer(main_client, acc, str(main_sess)) is False, (
        "同一份凭证不得因为 mtime 的亚秒抖动而被判成「主 session 更新鲜」")


def test_main_client_and_pool_share_one_client_object(tmp_path):
    """主 client 与号池账号必须**共用同一个 client 对象**。

    ## 为什么要共用对象（而不只是共用文件）

    只共用文件时两边各持一份**内存快照**。重新授权后号池那份是新凭证，
    主 client 那份仍是旧的（已作废的 RT）—— 若主 client 之后触发 refresh，
    它会把**作废的 RT** 送上游，再把结果写回同一个文件 → 刚登录好的账号
    **又被作废一次**。

    共用对象后，两边看到的永远是同一份内存状态。
    """
    import account_pool

    main_sess = tmp_path / "main.json"
    pool_sess = tmp_path / "pool" / "9ff304df.json"
    pool_sess.parent.mkdir(parents=True, exist_ok=True)
    for path in (main_sess, pool_sess):
        path.write_text(json.dumps({
            "auth": {"accessToken": "at-old", "refreshToken": "rt-old",
                     "domain": "www.codebuddy.cn"},
            "account": {"uid": "uid-1", "nickname": "n"},
        }), encoding="utf-8")

    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "9ff304df", "label": "pooled",
            "session_file": str(pool_sess), "enabled": True,
        }],
    }), encoding="utf-8")

    main_client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=main_sess)
    pool = account_pool.AccountPool.for_client(main_client, accounts_file=accounts_file)

    acc = pool.accounts[0]
    assert acc.client is main_client, (
        "主 client 与号池账号必须共用同一个 client 对象，否则内存里会分叉")

    # 重新授权 → 新凭证必须同时出现在两边
    pool.add_from_session({
        "auth": {"accessToken": "at-new", "refreshToken": "rt-new",
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": "uid-1", "nickname": "n"},
    })

    main_rt = (main_client.session.get("auth") or {}).get("refreshToken")
    pool_rt = (acc.client.session.get("auth") or {}).get("refreshToken")
    disk_rt = json.loads(pool_sess.read_text())["auth"]["refreshToken"]
    assert main_rt == "rt-new", "主 client 必须看到新凭证"
    assert pool_rt == "rt-new", "号池 client 必须看到新凭证"
    assert disk_rt == "rt-new", "session 文件必须写入新凭证"


def test_account_has_import_timestamp(tmp_path):
    """每个账号都要有**导入时间戳**（ISO + 毫秒），落盘并可读回。"""
    import account_pool

    sess = tmp_path / "s.json"
    sess.write_text(json.dumps({
        "auth": {"accessToken": "at", "refreshToken": "rt"},
        "account": {"uid": "uid-1"},
    }), encoding="utf-8")
    accounts_file = tmp_path / "accounts.json"

    pool = account_pool.AccountPool.for_client(
        codebuddy_client_demo.CodeBuddyClient(
            "https://copilot.tencent.com", session_file=sess),
        accounts_file=accounts_file)

    acc = pool.accounts[0]
    assert acc.imported_at, "账号必须有导入时间"
    assert acc.imported_at_ms > 0, "账号必须有毫秒级导入时间戳"

    saved = json.loads(accounts_file.read_text())
    row = saved["accounts"][0]
    assert row.get("imported_at")
    assert row.get("imported_at_ms", 0) > 0


def test_legacy_account_without_import_timestamp_gets_fallback(tmp_path):
    """存量账号（没有该字段）也要有时间戳 —— 用 created_at 兜底。"""
    import account_pool

    sess = tmp_path / "s.json"
    sess.write_text(json.dumps({
        "auth": {"accessToken": "at", "refreshToken": "rt"},
        "account": {"uid": "uid-1"},
    }), encoding="utf-8")
    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "old", "label": "legacy",
            "session_file": str(sess), "enabled": True,
            "created_at": "2026-12-01 10:00:00",
        }],
    }), encoding="utf-8")

    pool = account_pool.AccountPool.for_client(
        codebuddy_client_demo.CodeBuddyClient(
            "https://copilot.tencent.com", session_file=sess),
        accounts_file=accounts_file)

    acc = next(a for a in pool.accounts if a.id == "old")
    assert acc.imported_at == "2026-12-01 10:00:00"
    assert acc.imported_at_ms > 0


def test_reauth_refreshes_import_timestamp(tmp_path):
    """重新授权（导入新凭证）后，导入时间戳要刷新到「现在」。"""
    import account_pool

    sess = tmp_path / "s.json"
    sess.write_text(json.dumps({
        "auth": {"accessToken": "at", "refreshToken": "rt"},
        "account": {"uid": "uid-1"},
    }), encoding="utf-8")
    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "old", "label": "legacy",
            "session_file": str(sess), "enabled": True,
            "created_at": "2026-01-01 00:00:00",
            "imported_at": "2026-01-01 00:00:00",
            "imported_at_ms": 1767225600000,
        }],
    }), encoding="utf-8")

    pool = account_pool.AccountPool.for_client(
        codebuddy_client_demo.CodeBuddyClient(
            "https://copilot.tencent.com", session_file=sess),
        accounts_file=accounts_file)

    acc = next(a for a in pool.accounts if a.id == "old")
    before = acc.imported_at_ms

    pool.add_from_session({
        "auth": {"accessToken": "at2", "refreshToken": "rt2",
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": "uid-1", "nickname": "n"},
    })

    assert acc.imported_at_ms > before, "重新授权后导入时间戳必须刷新"
    assert acc.imported_at_ms > 1767225600000


def test_stale_main_session_must_not_overwrite_fresh_pool(tmp_path):
    """**主 session 陈旧**时，不能把它的旧凭证覆盖回号池。

    ## 这是踩过的真实坑

    用户在控制台重新授权 → 新的、活的 RT 写进**号池**文件；主 session 文件
    还是几个月前的老拷贝。重启网关时若把主 session 当成「更新鲜」的那份 →
    把**旧的死凭证**覆盖回号池 → 刚登录好的账号立刻又掉登录（实测必现）。

    判据是**导入时间戳**（号池的 imported_at_ms vs 主 session 文件 mtime），
    与凭证内容无关。
    """
    import account_pool
    import time as _time

    uid = "uid-shared"
    pool_sess = tmp_path / "pool" / "9ff304df.json"
    main_sess = tmp_path / "main.json"
    pool_sess.parent.mkdir(parents=True, exist_ok=True)
    pool_sess.write_text(json.dumps({
        "auth": {"accessToken": "at-new", "refreshToken": "rt-new",
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")
    main_sess.write_text(json.dumps({
        "auth": {"accessToken": "at-old", "refreshToken": "rt-old",
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")

    # 主 session 文件的 mtime 拨到很久前（陈旧）
    old = _time.time() - 30 * 24 * 3600
    os.utime(main_sess, (old, old))

    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "9ff304df", "label": "pooled",
            "session_file": str(pool_sess), "enabled": True,
            # 号池的导入时间 = 现在（刚登录导入的）
            "imported_at": "2026-12-29 09:56:27",
            "imported_at_ms": int(_time.time() * 1000),
        }],
    }), encoding="utf-8")

    main_client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=main_sess)
    pool = account_pool.AccountPool.for_client(
        main_client, accounts_file=accounts_file)

    assert len(pool.accounts) == 1
    assert str(main_client.session_file) == str(pool_sess)
    saved = json.loads(pool_sess.read_text())
    assert saved["auth"]["refreshToken"] == "rt-new", (
        "号池里的新凭证不得被主 session 的陈旧凭证覆盖")
    assert saved["auth"]["accessToken"] == "at-new"


def test_fresh_main_session_wins_over_stale_pool(tmp_path):
    """**主 session 更新**时（重新登录写进主文件），它要覆盖号池的旧凭证。

    与上一个测试互为镜像：两个方向都要对。
    """
    import account_pool
    import time as _time

    uid = "uid-shared"
    pool_sess = tmp_path / "pool" / "9ff304df.json"
    main_sess = tmp_path / "main.json"
    pool_sess.parent.mkdir(parents=True, exist_ok=True)
    pool_sess.write_text(json.dumps({
        "auth": {"accessToken": "at-old", "refreshToken": "rt-old",
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")
    main_sess.write_text(json.dumps({
        "auth": {"accessToken": "at-new", "refreshToken": "rt-new",
                 "domain": "www.codebuddy.cn"},
        "account": {"uid": uid, "nickname": "n"},
    }), encoding="utf-8")

    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({
        "settings": {},
        "accounts": [{
            "id": "9ff304df", "label": "pooled",
            "session_file": str(pool_sess), "enabled": True,
            # 号池的导入时间 = 很久前（陈旧）
            "imported_at": "2026-01-01 00:00:00",
            "imported_at_ms": 1767225600000,
        }],
    }), encoding="utf-8")

    # 主 session 文件刚被写过（mtime = 现在）→ 更新鲜
    now = _time.time()
    os.utime(main_sess, (now, now))

    main_client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=main_sess)
    pool = account_pool.AccountPool.for_client(
        main_client, accounts_file=accounts_file)

    saved = json.loads(pool_sess.read_text())
    assert saved["auth"]["refreshToken"] == "rt-new", (
        "主 session 是重新登录后的新凭证，必须覆盖号池里的旧 RT")
    assert saved["auth"]["accessToken"] == "at-new"


def test_refresh_writes_expiry_metadata(tmp_path):
    """refresh 后落盘 expiresAt / lastRefreshTime。

    没有这些字段就无法判断「RT 是否该轮换」，也无法在控制台显示有效期
    （官方 IDE 的 auth JSON 里就有这几个字段）。
    """
    sess = tmp_path / "m.json"
    _write_session(sess)
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=sess)

    def _fake_request(method, path, *, headers=None, body=None, timeout=30):
        return {"accessToken": "at-new", "refreshToken": "rt-new", "expiresIn": 3600}

    client._request = _fake_request  # type: ignore[assignment]
    assert client.refresh() is True

    saved = json.loads(sess.read_text())
    auth = saved["auth"]
    assert auth["accessToken"] == "at-new"
    assert auth["refreshToken"] == "rt-new"
    assert auth["expiresAt"] > int(time.time() * 1000)
    assert auth["lastRefreshTime"] > 0


def test_refresh_keeps_domain_and_adds_no_expiry_when_upstream_omits(tmp_path):
    """上游不返回 expiresAt 时：保留 domain 等旧字段，不写假的 expiresAt。"""
    sess = tmp_path / "m2.json"
    _write_session(sess)
    client = codebuddy_client_demo.CodeBuddyClient(
        "https://copilot.tencent.com", session_file=sess)

    def _fake_request(method, path, *, headers=None, body=None, timeout=30):
        return {"accessToken": "at-new", "refreshToken": "rt-new"}

    client._request = _fake_request  # type: ignore[assignment]
    assert client.refresh() is True

    saved = json.loads(sess.read_text())
    assert saved["auth"]["domain"] == "www.codebuddy.cn"
    # AT 不是 JWT → 解析不出 exp → 不写 expiresAt（避免写一个错的）
    assert "expiresAt" not in saved["auth"]
