"""会话被上游撤销（Session has been revoked）的处理与回归测试。

线上事故：CN bridge 突然所有请求 401，错误页是 APISIX/openresty 的 HTML。
抓响应头发现真正原因在 WWW-Authenticate 里：

    WWW-Authenticate: Bearer realm="copilot", error="invalid_token",
                      error_description="Session has been revoked, please login again"

这不是 token 过期（JWT 的 exp 还剩 23 天），而是上游主动撤销了登录会话。
常见触发：同一账号在官方 IDE / 其他客户端上重新登录，上游单点登录策略把
旧会话挤掉；上游同时把 refresh token 也作废（invalid_grant: refresh token
revoked），所以**自动 refresh 救不回来**，只能重新授权。

修复：
- 识别这类错误（is_session_revoked），不再当成普通 401 抛 HTML
- 把账号标记为 needs_reauth，控制台可见，请求时跳过该账号
- 多账号池允许 failover 到其他账号；全部被撤销时返回 401 + 可读提示
"""

from __future__ import annotations

import json

import pytest

from account_pool import (
    Account,
    AccountPool,
    AccountPoolError,
    is_session_revoked,
    revoked_session_message,
)


# ---------------------------------------------------------------------------
# 识别函数
# ---------------------------------------------------------------------------

def test_detects_www_authenticate_revoked_marker():
    header = ('Bearer realm="copilot", error="invalid_token", '
              'error_description="Session has been revoked, please login again"')
    assert is_session_revoked(header) is True


def test_detects_refresh_token_revoked():
    assert is_session_revoked(
        "12153:refresh token failed:idsvc token: invalid_grant: refresh token revoked (http 401)"
    ) is True


def test_detects_chinese_marker():
    assert is_session_revoked("会话已被撤销，请重新登录") is True


def test_plain_401_html_is_not_revoked():
    """普通 401（HTML 错误页）不能误判成会话撤销，否则会误标账号。"""
    html = ("<html><head><title>401 Authorization Required</title></head>"
            "<body><center><h1>401 Authorization Required</h1></center>"
            "<hr><center>openresty</center></body></html>")
    assert is_session_revoked(html) is False


def test_rate_limit_is_not_revoked():
    assert is_session_revoked("code 6004 usage exceeds frequency limit") is False
    assert is_session_revoked("HTTP 429 too many requests") is False


def test_empty_text_is_not_revoked():
    assert is_session_revoked("") is False
    assert is_session_revoked(None) is False


def test_revoked_message_mentions_relogin():
    msg = revoked_session_message("Session has been revoked")
    assert "重新授权" in msg or "重新登录" in msg
    assert "Session has been revoked" in msg


# ---------------------------------------------------------------------------
# 号池行为
# ---------------------------------------------------------------------------

class _FakeClient:
    def __init__(self, session=None):
        self.session = session or {"auth": {"accessToken": "t", "refreshToken": "r"},
                                   "account": {"uid": "u1"}}
        self.refreshed = False

    def refresh(self) -> bool:
        self.refreshed = True
        return True


def _make_pool(tmp_path, count=1):
    """构造一个不落盘的号池，并塞入 count 个带 client 的账号。"""
    pool = AccountPool(path=None, realm="cn", persist=False)
    for i in range(count):
        acc = Account({
            "id": f"a{i}",
            "label": f"账号{i}",
            "enabled": True,
        })
        acc.client = _FakeClient({"auth": {"accessToken": "t", "refreshToken": "r"},
                                  "account": {"uid": f"uid{i}"}})
        pool.accounts.append(acc)
    return pool


def test_note_session_revoked_counts_before_flagging(tmp_path):
    """单次会话撤销**不**立刻判死 —— 只累计连续失败计数。

    为什么：单次 401 可能是网关抖动或 token 轮换竞态，一次误判就是永久
    杀号（账号从此不出池）。社区实现（patch 0024）对「12153 session dead」
    与「纯 401」用同一套连续计数，阈值取 2。
    """
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    assert acc.needs_reauth is False

    dead = pool.note_session_revoked(acc.id, "Session has been revoked")

    assert dead is False
    assert acc.needs_reauth is False
    assert acc.auth_fail_count == 1
    assert "撤销" in (acc.last_error or "") or "401" in (acc.last_error or "")


def test_note_session_revoked_flags_after_threshold(tmp_path):
    """连续失败达阈值 → 判定凭证真死，标记需要重新授权。"""
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]

    pool.note_session_revoked(acc.id, "Session has been revoked")
    dead = pool.note_session_revoked(acc.id, "Session has been revoked")

    assert dead is True
    assert acc.needs_reauth is True
    assert "撤销" in (acc.last_error or "") or "revoked" in (acc.last_error or "")


def test_note_success_clears_fail_count(tmp_path):
    """成功即清零连续失败计数：偶发抖动不该一直累积。"""
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    pool.note_session_revoked(acc.id, "Session has been revoked")
    assert acc.auth_fail_count == 1

    pool.note_success(acc.id)

    assert acc.auth_fail_count == 0
    assert acc.needs_reauth is False


def test_note_success_clears_needs_reauth(tmp_path):
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    acc.needs_reauth = True
    pool.note_success(acc.id)
    assert acc.needs_reauth is False


def test_clear_needs_reauth(tmp_path):
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    acc.needs_reauth = True
    pool.clear_needs_reauth(acc.id)
    assert acc.needs_reauth is False
    assert acc.auth_fail_count == 0


def test_acquire_skips_revoked_account_when_others_available(tmp_path):
    """多账号池：被撤销的账号应被跳过，用别的账号顶上。"""
    pool = _make_pool(tmp_path, count=2)
    bad = pool.accounts[0]
    good = pool.accounts[1]
    bad.needs_reauth = True

    acc, _client = pool.acquire()
    assert acc.id == good.id


def test_acquire_raises_session_revoked_when_all_revoked(tmp_path):
    """全部账号都被撤销 → 抛 401 session_revoked，而不是笼统的 503。"""
    pool = _make_pool(tmp_path, count=2)
    for acc in pool.accounts:
        acc.needs_reauth = True

    with pytest.raises(AccountPoolError) as exc:
        pool.acquire()

    assert exc.value.status_code == 401
    assert exc.value.error_type == "session_revoked"
    assert exc.value.extra.get("needs_reauth") is True
    assert "撤销" in str(exc.value)


def test_public_account_available_excludes_needs_reauth(tmp_path):
    """`available` 必须把 `needs_reauth` 算进去。

    ## 为什么

    `needs_reauth` 的账号会被 `acquire()` **跳过**（拿不到号）。若 `available`
    不把它算进去，控制台会显示「可用」，但实际请求永远轮不到它 —— 看起来
    像号池空了，却没人被跳过，很难排查。
    """
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    assert pool.public_account(acc)["available"] is True

    acc.needs_reauth = True
    info = pool.public_account(acc)
    assert info["available"] is False, (
        "needs_reauth 的账号不在池的可用名单里，available 必须为 False")
    assert info["needs_reauth"] is True


def test_keepalive_12153_goes_through_fail_counter(tmp_path):
    """保活刷新撞 12153 时，必须走**同一套连续计数**。

    ## 为什么

    保活是唯一会**主动**发 refresh 的路径。若它撞 12153（RT 被上游作废）
    却只记一条普通错误，不计入连续失败计数，账号就永远不会进入
    `needs_reauth` 状态 → 控制台看不出这个号已经死了 → 请求时才 401。

    两条路径（上游 401 / 保活 refresh 被拒）共用计数器，阈值都是 2。
    """
    class _KeepaliveClient(_FakeClient):
        def keepalive_due(self, **kwargs) -> bool:
            return True

        def refresh(self) -> bool:
            self.refreshed = True
            raise RuntimeError(
                'HTTP 401 /v2/plugin/auth/token/refresh: {"code":12153,'
                '"msg":"12153:refresh token failed:idsvc token: invalid_grant:'
                ' refresh token revoked (http 401)"}')

    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    acc.client = _KeepaliveClient()

    pool._maybe_keepalive()

    # 单次 → 只计数，不杀号
    assert acc.auth_fail_count == 1, "保活的 12153 必须计入连续失败计数"
    assert acc.needs_reauth is False, "单次不杀号"

    # 第二次 → 判死
    pool._maybe_keepalive()
    assert acc.auth_fail_count == 2
    assert acc.needs_reauth is True, "连续两次后必须标记需重新授权"


def test_keepalive_zero_request_when_not_due(tmp_path):
    """保活绝大多数轮次应当**零请求**。

    否则保活本身变成持续暴露在风控下的流量 —— 而且每次 refresh 都会轮换
    RT，反而增加凭证作废的风险。
    """
    class _NotDueClient(_FakeClient):
        def keepalive_due(self, **kwargs) -> bool:
            return False

    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    acc.client = _NotDueClient()

    pool._maybe_keepalive()

    assert acc.client.refreshed is False, "不需要保活时不得发 refresh"
    summary = pool._last_keepalive_summary or []
    assert summary == [], f"零请求时摘要应为空，实际: {summary}"


def test_public_account_exposes_needs_reauth(tmp_path):
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    pool.note_session_revoked(acc.id, "Session has been revoked")
    pool.note_session_revoked(acc.id, "Session has been revoked")
    info = pool.public_account(acc)
    assert info["needs_reauth"] is True


def test_add_from_session_clears_needs_reauth(tmp_path):
    """重新授权（粘贴新 session）后应清掉需重新授权标记。"""
    pool = _make_pool(tmp_path)
    acc = pool.accounts[0]
    acc.needs_reauth = True

    session = {
        "auth": {"accessToken": "newtoken", "refreshToken": "r", "domain": "www.codebuddy.cn"},
        "account": {"uid": "u0", "nickname": "n"},
    }
    # 池里账号 uid 需与 session 一致才会命中同一账号
    pool.accounts[0].client.session = {"auth": session["auth"], "account": session["account"]}
    pool.add_from_session(session)

    assert pool.accounts[0].needs_reauth is False


# ---------------------------------------------------------------------------
# 端到端：真实 401 响应体 → 账号被标记 + 可读错误
# ---------------------------------------------------------------------------

def test_upstream_401_revoked_is_reported_as_needs_reauth(tmp_path):
    """模拟上游返回 401 + WWW-Authenticate revoked 头时的行为契约。

    这里不启动 HTTP 服务，而是直接验证判定链路：
    header + body → is_session_revoked → note_session_revoked → 账号被跳过。

    连续两次才判死：单次可能是抖动（见 test_note_session_revoked_counts_before_flagging）。
    """
    header = ('Bearer realm="copilot", error="invalid_token", '
              'error_description="Session has been revoked, please login again"')
    body = ("<html><head><title>401 Authorization Required</title></head>"
            "<body><center><h1>401 Authorization Required</h1></center></body></html>")

    pool = _make_pool(tmp_path, count=1)
    acc = pool.accounts[0]

    for _ in range(2):
        if is_session_revoked(f"{header} {body}"):
            pool.note_session_revoked(acc.id, f"{header} {body}")

    assert acc.needs_reauth is True
    with pytest.raises(AccountPoolError) as exc:
        pool.acquire()
    assert exc.value.status_code == 401
    assert exc.value.error_type == "session_revoked"
