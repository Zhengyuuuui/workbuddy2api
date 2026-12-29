"""「仅签到」账号模式：不参与对话请求，但仍参与签到 / 余额 / 保活。

## 为什么需要这个模式

上游的风控是**按账号**算的。chat 请求频率高、形态复杂，容易触发上游的
「异常行为」判定 —— 实测 Globe 的 45cd4be4 就是被 403/11140 封掉的。

有些账号用户只想用来**每日签到**领积分，不想让 chat 流量打到它身上：

  1. **风控隔离**：签到是一天 2 次的低频请求，风险低得多。
  2. **会话独立**：签到号可以有自己的 session 文件，主号掉登录不影响签到。

所以给账号加一个 `checkin_only` 开关：
  * True  → 不参与 chat 轮询，但照常签到 / 查余额 / 保活刷新。
  * False → 正常账号（原行为）。
"""

from __future__ import annotations

import json

import pytest

from account_pool import AccountPool, AccountPoolError


class _FakeClient:
    """最小可用的假 client：带一个未过期的 JWT access token。"""

    def __init__(self):
        import base64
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


def _pool(tmp_path, ids):
    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text("{}", encoding="utf-8")
    pool = AccountPool(path=accounts_file, realm="globe",
                       client_factory=None, persist=False)
    import account_pool as ap
    for acc_id in ids:
        acc = ap.Account({"id": acc_id, "label": acc_id, "realm": "globe",
                          "session_file": str(tmp_path / f"{acc_id}.json"),
                          "enabled": True})
        acc.client = _FakeClient()
        pool.accounts.append(acc)
    return pool


def test_checkin_only_account_is_skipped_by_chat(tmp_path):
    pool = _pool(tmp_path, ["normal", "signin"])
    pool.accounts[1].checkin_only = True

    for i in range(6):
        acc, _ = pool.acquire(conv_id=f"c{i}")
        assert acc.id == "normal", f"仅签到账号被 chat 选中了: {acc.id}"


def test_checkin_only_persists_in_snapshot(tmp_path):
    """开关必须落盘，否则重启后账号会重新进 chat 池。"""
    pool = _pool(tmp_path, ["normal", "signin"])
    pool.update_account("signin", {"checkin_only": True})

    acc = next(a for a in pool.accounts if a.id == "signin")
    assert acc.checkin_only is True

    snap = acc.to_dict()
    assert snap["checkin_only"] is True

    # 重新构造应恢复该字段
    import account_pool as ap
    restored = ap.Account(snap)
    assert restored.checkin_only is True


def test_update_account_toggles_checkin_only(tmp_path):
    pool = _pool(tmp_path, ["a"])
    pub = pool.update_account("a", {"checkin_only": True})
    assert pub["checkin_only"] is True

    pub = pool.update_account("a", {"checkin_only": False})
    assert pub["checkin_only"] is False


def test_public_account_exposes_checkin_only(tmp_path):
    pool = _pool(tmp_path, ["a"])
    pool.update_account("a", {"checkin_only": True})
    pub = pool.public_account(pool.accounts[0])
    assert pub["checkin_only"] is True
    # 仅签到账号对签到而言仍算「可用」，不该显示成不可用
    assert pub["available"] is True


def test_all_checkin_only_raises_clear_error(tmp_path):
    """池里全是「仅签到」账号时，chat 要给出**可读**提示而不是泛泛的 503。"""
    pool = _pool(tmp_path, ["a"])
    pool.update_account("a", {"checkin_only": True})

    with pytest.raises(AccountPoolError) as exc:
        pool.acquire(conv_id="c1")
    assert "仅签到" in str(exc.value)


def test_checkin_only_account_still_gets_checked_in(tmp_path):
    """「仅签到」账号必须仍然会被自动签到调度器处理。"""
    pool = _pool(tmp_path, ["normal", "signin"])
    pool.update_account("signin", {"checkin_only": True})

    called: list[str] = []

    def fake_checkin(acc_id, trigger="manual"):
        called.append(acc_id)
        return {"account_id": acc_id, "ok": True, "state": "checked"}

    pool.checkin = fake_checkin  # type: ignore[assignment]
    pool.settings["checkin_enabled"] = True
    pool.settings["checkin_hours"] = [__import__("time").localtime().tm_hour]

    pool._maybe_auto_checkin()

    assert "signin" in called, "仅签到账号没参与自动签到"


def test_checkin_only_account_not_in_chat_but_in_credits(tmp_path):
    """仅签到账号不服务 chat，但余额查询仍应覆盖它。"""
    pool = _pool(tmp_path, ["normal", "signin"])
    pool.update_account("signin", {"checkin_only": True})

    # fetch_all_credits 走 self.accounts（全部），不受 checkin_only 影响
    import account_pool as ap
    seen: list[str] = []

    def fake_fetch(client, realm=None, **kw):
        seen.append(client.session["account"].get("uid", ""))
        return {"available": True, "status": "ok", "accounts": []}

    ap.fetch_credits_for_client = fake_fetch  # type: ignore[assignment]
    pool.fetch_all_credits(refresh=True)

    assert len(seen) == 2, f"余额查询漏了账号: {seen}"
