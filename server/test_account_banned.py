"""账号被上游风控封禁（403 / code 11140）的识别与自动降级。

线上事故（2026-12-29 12:14~12:18）：Globe 号池两个账号，其中
`45cd4be4`（zysgm123@gmail.com）被上游封禁，chat 返回：

    HTTP 403
    {"code":11140,"msg":"request illegal",
     "displayMsg":{"en":"Your account has been restricted due to unusual activity",
                   "zh":"账号存在异常行为，已被限制使用"},
     "displayTips":{"zh":"系统检测到该账号存在异常使用行为，如需申诉请提交反馈"}}

而另一个账号 `default`（altvateremanuelson@gmail.com）**完全正常**。

问题不在于「有一个号被封」（那是上游行为，改不了），而在于我们的 gateway
**不把它当回事**：

  1. 403 不在 failover 触发条件里（原来只有 429/限频、5xx、401-会话撤销），
     于是请求直接失败，健康的备用账号白白浪费 —— 实测连发 8 次，**8 次全 403**。
  2. 封禁账号没有冷却/拉黑，仍留在轮询池里被反复选中。
  3. 会话粘性（conv_id → account_id）把同一个 conv_id 钉死在坏账号上，
     即使轮询本可以选到好账号。

修复：识别 11140/账号被限制类错误 → 记为账号级封禁 → 冷却 + 拉黑该账号
→ failover 换下一个账号。

同时要确保 **不能**把「模型不存在」「请求体不合法」这类请求级错误误判成
账号封禁 —— 那会导致好账号被无谓拉黑。
"""

from __future__ import annotations

import pytest

from account_pool import (
    Account,
    AccountPool,
    is_account_banned,
)


# ---------------------------------------------------------------------------
# 识别函数
# ---------------------------------------------------------------------------

def test_detects_code_11140():
    assert is_account_banned('{"code":11140,"msg":"request illegal"}') is True


def test_detects_chinese_restriction_text():
    assert is_account_banned("账号存在异常行为，已被限制使用") is True


def test_detects_english_restriction_text():
    assert is_account_banned(
        "Your account has been restricted due to unusual activity") is True


def test_detects_restriction_code_in_detail():
    assert is_account_banned(
        'Your account has been restricted due to unusual activity '
        '{"code":11140,"msg":"request illegal"}') is True


def test_model_not_found_is_not_ban():
    """模型不存在是**请求级**错误，不能误判成账号封禁。"""
    assert is_account_banned(
        '{"code":11102,"msg":"model [gpt-5.2] service info not found"}') is False


def test_missing_system_prompt_is_not_ban():
    """请求体不合法也是请求级错误。"""
    assert is_account_banned(
        '{"code":11128,"msg":"first message is not system prompt"}') is False


def test_request_illegal_alone_is_not_ban():
    """光有 "request illegal" 说明不了是账号被封（11128 也是这句）。"""
    assert is_account_banned('{"code":11128,"msg":"request illegal"}') is False


def test_rate_limit_is_not_ban():
    assert is_account_banned("code 6004 usage exceeds frequency limit") is False


def test_empty_is_not_ban():
    assert is_account_banned("") is False
    assert is_account_banned(None) is False


# ---------------------------------------------------------------------------
# 号池：封禁账号应被冷却并拉黑
# ---------------------------------------------------------------------------

class _FakeClient:
    """最小可用的假 client：带一个未过期的 JWT access token。

    `_ensure_client_auth` 会检查 token 是否过期（从 JWT 的 exp claim 解析），
    所以这里必须给一个真的、还没过期的 token，否则号池会认为凭证已死。
    """

    def __init__(self):
        import base64
        import json
        import time

        def seg(obj):
            return base64.urlsafe_b64encode(
                json.dumps(obj).encode()).decode().rstrip("=")

        exp = int(time.time()) + 3600
        token = f"{seg({'alg': 'none'})}.{seg({'exp': exp, 'sub': 'u'})}.sig"
        self.session = {"auth": {"accessToken": token, "refreshToken": "rt"},
                        "account": {"uid": "u"}}
        self.endpoint = "https://www.workbuddy.ai"
        self.platform = "workbuddy-ai"

    def auth_headers(self):
        return {"Authorization": "Bearer " + self.session["auth"]["accessToken"]}

    def refresh(self):
        return True


def _make_pool(tmp_path, monkeypatch, account_ids):
    """造一个带 N 个账号的号池（不碰真实网络）。"""
    import account_pool as ap

    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text("{}", encoding="utf-8")

    pool = ap.AccountPool(
        path=accounts_file,
        realm="globe",
        client_factory=None,
        persist=False,
    )
    # 直接注入账号对象，绕开 client 工厂
    made = []
    for acc_id in account_ids:
        acc = ap.Account({
            "id": acc_id,
            "label": acc_id,
            "realm": "globe",
            "session_file": str(tmp_path / "sessions" / f"{acc_id}.json"),
            "enabled": True,
        })
        acc.client = _FakeClient()
        pool.accounts.append(acc)
        made.append(acc)
    return pool, made


def test_ban_marks_account_and_blocks_it(tmp_path, monkeypatch):
    pool, (good, bad) = _make_pool(tmp_path, monkeypatch, ["good", "bad"])

    assert pool.note_account_banned("bad", '{"code":11140,"msg":"request illegal"}') is True

    # 被封账号必须冷却（不再是「新鲜」账号）
    assert bad.cooldown_until > 0
    # 控制台能看到原因
    assert "11140" in (bad.last_error or "") or "限制" in (bad.last_error or "")
    # 健康账号不受影响
    assert good.cooldown_until == 0


def test_banned_account_is_skipped_by_acquire(tmp_path, monkeypatch):
    pool, (good, bad) = _make_pool(tmp_path, monkeypatch, ["good", "bad"])

    pool.note_account_banned("bad", '{"code":11140,"msg":"request illegal"}')

    # 连续取号（用不同 conv_id 避免会话粘性干扰），
    # 每次都必须落到 good 上
    picked = []
    for i in range(5):
        acc, _client = pool.acquire(conv_id=f"conv-{i}")
        picked.append(acc.id)
    assert set(picked) == {"good"}, f"被封账号仍被选中: {picked}"


def test_ban_is_recorded_with_reason(tmp_path, monkeypatch):
    pool, (_good, bad) = _make_pool(tmp_path, monkeypatch, ["good", "bad"])

    pool.note_account_banned("bad", '{"code":11140,"msg":"request illegal"}')

    # 封禁是**账号级**的持久状态：重启后仍应保留（否则每次重启都重新踩坑）
    assert bad.needs_reauth is False  # 不是会话撤销，不需要重新授权
    assert bad.auth_fail_count == 0
    # 但必须有明确错误信息
    assert bad.last_error
    assert bad.last_error_at


def test_ban_repeated_does_not_break(tmp_path, monkeypatch):
    """重复命中封禁不应抛异常，也不该把冷却时间算错。"""
    pool, (_good, bad) = _make_pool(tmp_path, monkeypatch, ["good", "bad"])

    first = pool.note_account_banned("bad", '{"code":11140}')
    cooldown_first = bad.cooldown_until
    second = pool.note_account_banned("bad", '{"code":11140}')

    assert first is True
    assert second is True
    assert bad.cooldown_until >= cooldown_first


def test_affinity_does_not_pin_to_cooled_account(tmp_path, monkeypatch):
    """会话粘性不能把 conv_id 钉在冷却中的（被封）账号上。

    这是线上 8/8 全 403 的直接原因之一：粘性优先权无视了冷却状态，
    于是被封账号每次都抢到第一顺位。
    """
    pool, (good, bad) = _make_pool(tmp_path, monkeypatch, ["good", "bad"])

    # 先让 conv-x 粘到 bad 上
    acc, _ = pool.acquire(conv_id="conv-x")
    assert acc.id in ("good", "bad")
    pool._affinity["conv-x"] = "bad"

    # bad 被封 → 进入冷却
    pool.note_account_banned("bad", '{"code":11140}')

    # 同一个 conv_id 再取号，必须落到 good
    acc2, _ = pool.acquire(conv_id="conv-x")
    assert acc2.id == "good", f"仍被钉在冷却账号上: {acc2.id}"


def test_banned_account_released_from_affinity(tmp_path, monkeypatch):
    """封禁账号应立刻从粘性表里摘掉。"""
    pool, (good, bad) = _make_pool(tmp_path, monkeypatch, ["good", "bad"])
    pool._affinity["conv-a"] = "bad"
    pool._affinity["conv-b"] = "bad"
    pool._affinity["conv-c"] = "good"

    pool.note_account_banned("bad", '{"code":11140}')

    assert "conv-a" not in pool._affinity
    assert "conv-b" not in pool._affinity
    assert pool._affinity["conv-c"] == "good"
