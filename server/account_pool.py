"""多账号池：账号管理、每日签到、每账号 Bridge 限额（每日 token / 请求上限）。

按本仓库的轻量单文件风格实现：

- 账号凭证按账号分文件存放（0600），账号元数据集中在 accounts.json。
- 首次启动自动把旧的单账号 session 导入为 default 账号，不破坏既有用法。
- 请求路由：会话粘性（同一 conversation 优先同一账号）→ 轮询；
  某账号被上游限频（6004/429）时冷却并自动换下一个账号；冷却期只是
  优先避开，若所有账号都在冷却仍会尝试（不做保守拦截）。
- 每账号可设「每日 Token 上限」「每日请求上限」（0 = 不限），达到上限后
  该账号不再被选中；所有账号都达上限才拒绝请求。
- 每日签到：国内版 / 海外版共用 `/v2/billing/meter/daily-checkin`，
  后台调度线程在配置的整点（默认 09:00 / 21:00）自动为未签到账号签到，
  控制台也可手动单号 / 全部签到。
"""

from __future__ import annotations

import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
import pathlib
import random
import re
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from device_identity import billing_device_headers  # noqa: E402

# ============================================================================
# 区域配置
# ============================================================================

REALM_CONFIGS: dict[str, dict[str, str]] = {
    "cn": {
        "label": "国内版 CodeBuddy",
        "short": "CN",
        "endpoint": "https://copilot.tencent.com",
        "platform": "VSCode",
        "billing_base": "https://www.codebuddy.cn",
        "domain": "www.codebuddy.cn",
        "origin": "https://www.codebuddy.cn",
        "desktop_version": "5.13.1",
        "accept_language": "zh-CN",
        "client_product": "WorkBuddy",
        "checkin_ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) WorkBuddy/5.13.1 Chrome/138.0.7204.251 "
            "Electron/37.10.3 Safari/537.36"
        ),
    },
    "globe": {
        "label": "海外版 WorkBuddy AI",
        "short": "Globe",
        "endpoint": "https://www.workbuddy.ai",
        "platform": "workbuddy-ai",
        "billing_base": "https://www.workbuddy.ai",
        "domain": "www.workbuddy.ai",
        "origin": "https://www.workbuddy.ai",
        "desktop_version": "5.12.5",
        "accept_language": "en-US",
        "client_product": "workbuddy-ai",
        "checkin_ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) WorkBuddyAI/5.12.5 workbuddy-ai/5.12.5 "
            "Chrome/138.0.7204.251 Electron/37.10.3 Safari/537.36"
        ),
    },
}

CHECKIN_PATH = "/v2/billing/meter/daily-checkin"
CHECKIN_STATUS_PATH = "/v2/billing/meter/checkin-activity-status"

_RESET_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}:\d{2}")


def detect_realm(endpoint: str | None, platform: str | None) -> str:
    ep = (endpoint or "").lower()
    pf = (platform or "").lower()
    if pf == "workbuddy-ai" or "workbuddy.ai" in ep or "codebuddy.ai" in ep:
        return "globe"
    return "cn"


def _client_platform() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _iso_to_ms(value: str | None) -> int:
    """把「YYYY-MM-DD HH:MM:SS」（本地时区）解析成 epoch 毫秒。

    解析不出来返回 0 —— 调用方据此知道「这个时间戳不可用」。
    """
    text = str(value or "").strip()
    if not text:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(time.mktime(time.strptime(text[:19], fmt)) * 1000)
        except (ValueError, OverflowError):
            continue
    return 0


def _atomic_write_json(path: pathlib.Path, payload: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _jwt_claims(token: Any) -> dict[str, Any]:
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _token_exp_ms(client: Any) -> int:
    """兼容两种客户端：优先用它们自带的 JWT 解析，否则自己解。"""
    auth = ((getattr(client, "session", None) or {}).get("auth") or {}) if client else {}
    token = auth.get("accessToken")
    fn = getattr(client, "_token_exp_ms", None)
    if callable(fn):
        try:
            ms = int(fn(token) or 0)
            if ms:
                return ms
        except Exception:
            pass
    claims = _jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)):
        return int(exp * 1000)
    try:
        return int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        return 0


def parse_reset_at(text: str | None, now: float | None = None) -> float | None:
    """从上游限频文案里解析重置时间（按 UTC+8 解释）。解析不出返回 None。"""
    if not text:
        return None
    m = _RESET_RE.search(str(text))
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


def is_rate_limit_error(text: str | None) -> bool:
    t = (text or "").lower()
    return any(k in t for k in (
        "6004", "429", "frequency limit", "rate limit", "too many requests",
        "usage exceeds", "限频", "频率", "请求过于频繁", "稍后重试",
    ))


# 会话被上游撤销的特征串。上游用 APISIX 拦截时返回的是 HTML 错误页，
# 真正的原因写在响应头 WWW-Authenticate 里：
#   Bearer realm="copilot", error="invalid_token",
#   error_description="Session has been revoked, please login again"
# 这类错误**不是** token 过期（JWT 的 exp 还没到），而是服务端主动把登录
# 会话踢掉了 —— 通常是同一账号在别处（官方 IDE / 另一个客户端）登录，
# 上游的单点登录策略把旧会话挤掉。此时自动 refresh 也会失败
# （invalid_grant: refresh token revoked），只能重新授权。
SESSION_REVOKED_MARKERS = (
    "session has been revoked",
    "invalid_token",
    "refresh token revoked",
    "invalid_grant",
    "session revoked",
    "please login again",
    "会话已被撤销",
    "重新登录",
)


def is_session_revoked(text: str | None) -> bool:
    """判断错误是否为「上游撤销了登录会话」（需要重新授权，不是过期）。"""
    t = (text or "").lower()
    if not t:
        return False
    return any(k in t for k in SESSION_REVOKED_MARKERS)


def revoked_session_message(text: str | None = None) -> str:
    """给用户看的可读提示：会话被撤销时告知如何恢复。"""
    return (
        "上游已撤销该账号的登录会话（Session has been revoked），"
        "通常是因为同一账号在官方 CodeBuddy/WorkBuddy 客户端或其他设备上"
        "重新登录，被上游的单点登录策略挤掉了。"
        "请到控制台「账号」页对该账号重新授权登录（浏览器授权），"
        "或先退出官方客户端再登录。原始错误: "
        + (text or "")[:200]
    )


# ============================================================================
# 账号被上游风控封禁（HTTP 403 / code 11140）
# ============================================================================
#
# 线上事故（2026-12-29 12:14）：Globe 号池的 45cd4be4 账号被上游封禁，chat 返回
#
#   HTTP 403
#   {"code":11140,"msg":"request illegal",
#    "displayMsg":{"zh":"账号存在异常行为，已被限制使用"},
#    "displayTips":{"zh":"系统检测到该账号存在异常使用行为，如需申诉请提交反馈"}}
#
# 另一个账号完全正常。我们的问题不在于「有一个号被封」（上游行为，改不了），
# 而在于 gateway **不把它当回事**：
#
#   1. 403 不在 failover 触发条件里 → 请求直接失败，健康的备用账号白白浪费。
#      实测连发 8 次，8 次全 403。
#   2. 封禁账号没有冷却，仍留在轮询池里被反复选中。
#   3. 会话粘性把 conv_id 钉死在坏账号上。
#
# ⚠️ 关键：不能把**请求级**错误误判成账号封禁，否则好账号会被无谓拉黑：
#   * 11102「model not found」= 模型名不对，换账号也没用
#   * 11128「first message is not system prompt」= 请求体不合法
#   * 11128 / 11101「request illegal」= 上游对请求本身的拒绝（措辞与封禁一样）
#
# 所以判定必须同时看**错误码**和**明确措辞**，不能只看 "request illegal"。

# 账号级封禁的特征码。上游用 code 11140 表达「账号因异常行为被限制」。
ACCOUNT_BANNED_CODES = (
    "11140",
)

# 账号级封禁的明确措辞（这些措辞只出现在账号封禁场景，不会用于请求级错误）。
ACCOUNT_BANNED_MARKERS = (
    "account has been restricted",
    "restricted due to unusual activity",
    "账号存在异常行为",
    "已被限制使用",
    "帳號存在異常行為",
    "已被限制",
    "submit feedback to appeal",
    "如需申诉请提交反馈",
    "detected unusual activity on this account",
)


def is_account_banned(text: str | None) -> bool:
    """判断错误是否为「账号被上游风控封禁」（需要换号，不是请求问题）。

    只在**明确**指向账号时才返回 True：命中错误码 11140，或命中账号封禁
    专属措辞。像 11102（模型不存在）、11128（请求体不合法）这类请求级错误
    必须返回 False —— 否则好账号会被无辜拉黑、整个号池逐渐饿死。
    """
    t = (text or "").lower()
    if not t:
        return False
    for code in ACCOUNT_BANNED_CODES:
        # 用 code 字段匹配，避免把无关数字误判（如 requestId 里的 11140）
        if f'"code":{code}' in t or f'"code": {code}' in t or f'code:{code}' in t:
            return True
    return any(k in t for k in ACCOUNT_BANNED_MARKERS)


def account_banned_message(text: str | None = None) -> str:
    """给用户看的可读提示：账号被上游风控限制。"""
    return (
        "该账号被上游限制使用（Your account has been restricted due to unusual "
        "activity / code 11140），属于账号级封禁，重试无用。"
        "该账号已被自动冷却并从轮询池中移出，请改用其他账号，"
        "或按上游提示提交申诉。原始错误: "
        + (text or "")[:200]
    )


# ============================================================================
# 账户余额（积分）
# ============================================================================

CREDITS_PATHS: dict[str, str] = {
    "cn": "/v2/billing/meter/get-user-resource",
    "globe": "/billing/meter/get-user-resource",
}


def parse_credits_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """解析 billing/meter/get-user-resource 响应 → 套餐明细 + 汇总；无 Accounts 返回 None。"""
    if not isinstance(payload, dict):
        return None
    accounts_raw = payload.get("Accounts")
    if accounts_raw is None and isinstance(payload.get("data"), dict):
        d = payload["data"]
        accounts_raw = d.get("Accounts")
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
        "total_remain": round(total_remain, 4),
        "total_size": round(total_size, 4),
        "used": round(total_size - total_remain, 4),
        "usage_ratio": round(usage_ratio, 4),
    }


def fetch_credits_for_client(client: Any, realm: str | None = None,
                             timeout: float = 15.0) -> dict[str, Any]:
    """同步拉取单个账号的余额（积分）。

    - 海外版：POST {billing_base}/billing/meter/get-user-resource（原先即可用）
    - 国内版：POST {billing_base}/v2/billing/meter/get-user-resource，且必须带
      User-Agent: CodeBuddy/1.0.0 + X-Client-Platform: web，否则 APISIX 会回
      403 code 10085 / 401。
    """
    fetched_at = int(time.time())
    session = (getattr(client, "session", None) or {}) if client else {}
    auth = session.get("auth") or {}
    if not auth.get("accessToken"):
        return {"available": False, "status": "unavailable", "error": "缺少 accessToken",
                "fetched_at": fetched_at}
    if realm not in REALM_CONFIGS:
        endpoint = str(getattr(client, "endpoint", "") or "")
        platform = str(getattr(client, "platform", "") or "")
        realm = "globe" if ("workbuddy.ai" in endpoint or platform == "workbuddy-ai") else "cn"
    cfg = REALM_CONFIGS[realm]
    url = cfg["billing_base"].rstrip("/") + CREDITS_PATHS.get(realm, CREDITS_PATHS["globe"])
    headers: dict[str, str] = {}
    auth_headers = getattr(client, "auth_headers", None)
    if callable(auth_headers):
        try:
            headers.update(auth_headers())
        except Exception:
            pass
    profile = session.get("account") or {}
    token = str(auth.get("accessToken") or "")
    headers.setdefault("Authorization", "Bearer " + token)
    if profile.get("uid"):
        headers.setdefault("X-User-Id", str(profile["uid"]))
    if auth.get("domain"):
        headers.setdefault("X-Domain", str(auth["domain"]))
    headers.update({
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    if realm == "cn":
        headers["User-Agent"] = "CodeBuddy/1.0.0"
        headers["X-Client-Platform"] = "web"
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout, read=timeout + 5), trust_env=False) as hc:
            resp = hc.post(url, headers=headers, json={})
    except Exception as exc:
        return {"available": False, "status": "unavailable",
                "error": f"{type(exc).__name__}: {exc}"[:200], "fetched_at": fetched_at}
    text = resp.text[:500]
    if resp.status_code != 200:
        return {"available": False, "status": "unavailable", "http_status": resp.status_code,
                "detail": text, "fetched_at": fetched_at}
    try:
        payload = resp.json()
    except ValueError:
        return {"available": False, "status": "unavailable", "http_status": resp.status_code,
                "detail": text, "fetched_at": fetched_at}
    parsed = parse_credits_payload(payload)
    if parsed is None:
        return {"available": False, "status": "unavailable", "http_status": resp.status_code,
                "detail": text, "fetched_at": fetched_at}
    return {"available": True, "status": "ok", **parsed, "fetched_at": fetched_at}


def classify_checkin(code: Any, msg: Any) -> str:
    """把签到回执归类为 checked / already / pending / failed。

    判定顺序：pending → failed → already → checked。
    - 「请求处理中 / 请勿重复操作」明确未签成（pending），不能写已签到。
    - 「签到失败」优先于「已签到」（如「签到失败，已签到天数不足 7 天」）。
    - code=0 + 「今天已签到」是 already 而不是本次成功。
    """
    text = str(msg or "")
    if any(k in text for k in ("处理中", "请勿重复操作", "稍后重试", "稍后再试",
                               "系统繁忙", "processing")):
        return "pending"
    if "失败" in text or "failed" in text.lower():
        return "failed"
    if any(k in text for k in ("已签到", "already")):
        return "already"
    try:
        if int(code) == 0:
            return "checked"
    except (TypeError, ValueError):
        pass
    return "failed"


# ============================================================================
# 账号
# ============================================================================

class Account:
    """单个账号的元数据 + 运行时状态。凭证本身在独立的 session 文件里。"""

    def __init__(self, data: dict[str, Any] | None = None):
        data = data or {}
        self.id = str(data.get("id") or uuid.uuid4().hex[:10])
        self.label = str(data.get("label") or "")
        self.session_file = str(data.get("session_file") or "")
        self.enabled = bool(data.get("enabled", True))
        try:
            self.daily_token_limit = max(0, int(data.get("daily_token_limit") or 0))
        except (TypeError, ValueError):
            self.daily_token_limit = 0
        try:
            self.daily_request_limit = max(0, int(data.get("daily_request_limit") or 0))
        except (TypeError, ValueError):
            self.daily_request_limit = 0
        # ── 签到专用账号（不参与 chat）────────────────────────────
        #
        # 有些账号只想用来**每日签到**领积分，不希望它被 chat 流量用到。
        # 理由有两个，都很实际：
        #
        #   1. **风控隔离**：上游的风控是按账号算的。chat 请求频率高、形态复杂，
        #      容易触发「异常行为」判定（实测 Globe 的 45cd4be4 就是被 403/11140
        #      封掉的）。签到是一天 2 次的低频请求，风控风险低得多。
        #   2. **保留独立会话**：签到专用号可以有自己的 session 文件，
        #      和主号池完全隔离 —— 主号掉登录不影响签到号。
        #
        # 置 True 后：该账号**不会**被 chat 的账号池选中，但**会**参与
        # 自动签到、余额查询、保活刷新。
        self.checkin_only = bool(data.get("checkin_only", False))
        self.created_at = str(data.get("created_at") or _now_iso())
        # ── 导入时间戳 ──────────────────────────────────────────────
        #
        # 记录「这份凭证是什么时候被导入这个号池的」。这是**唯一可靠**的
        # 「谁更新鲜」判据 —— 比「两份 RT 是否相同」可靠得多。
        #
        # ## 为什么必须有它
        #
        # 曾经用「两份 refreshToken 不同 ⇒ 新的那份更新鲜」当判据，方向会反：
        # 主 session 文件里躺着几个月前的老拷贝，号池文件里是用户刚登录的
        # 新凭证 —— 两份 RT「不同」成立，但「主 session 更新鲜」是错的 →
        # 把**死的旧凭证**覆盖回号池 → 刚登录好的账号立刻又掉登录。
        #
        # 有了导入时间，判据变成「哪份导入得更晚」，与 RT 内容无关，
        # 不会再因为「内容不同」而搞反方向。
        #
        # 两个字段：ISO 字符串（给人看）+ 毫秒整数（给机器比）。
        self.imported_at = str(data.get("imported_at") or "")
        try:
            self.imported_at_ms = int(data.get("imported_at_ms") or 0)
        except (TypeError, ValueError):
            self.imported_at_ms = 0
        if not self.imported_at:
            # 老数据没有这个字段 → 用 created_at 兜底，保证存量账号也有时间戳
            self.imported_at = self.created_at
        if not self.imported_at_ms:
            self.imported_at_ms = _iso_to_ms(self.imported_at)
        self.last_checkin = data.get("last_checkin") or None
        self.last_checkin_result = data.get("last_checkin_result") or None
        self.last_checkin_detail = data.get("last_checkin_detail") or None
        self.usage_date = data.get("usage_date") or None
        try:
            self.usage_tokens_today = int(data.get("usage_tokens_today") or 0)
        except (TypeError, ValueError):
            self.usage_tokens_today = 0
        try:
            self.usage_requests_today = int(data.get("usage_requests_today") or 0)
        except (TypeError, ValueError):
            self.usage_requests_today = 0
        self.last_error = data.get("last_error") or None
        self.last_error_at = data.get("last_error_at") or None
        # 上游撤销了登录会话时置位：需要用户重新授权，自动 refresh 救不回来
        self.needs_reauth = bool(data.get("needs_reauth", False))
        # 连续授权失败次数（401 / 会话撤销）。单次可能只是网关抖动或 token
        # 轮换竞态，**不能一次就永久杀号** —— 连续 N 次才判定凭证真死。
        try:
            self.auth_fail_count = max(0, int(data.get("auth_fail_count") or 0))
        except (TypeError, ValueError):
            self.auth_fail_count = 0
        # 运行时（不落盘）
        self.cooldown_until = 0.0
        self.last_used_at = 0.0
        self.client: Any = None
        self.load_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "session_file": self.session_file,
            "enabled": self.enabled,
            "daily_token_limit": self.daily_token_limit,
            "daily_request_limit": self.daily_request_limit,
            "checkin_only": self.checkin_only,
            "created_at": self.created_at,
            "imported_at": self.imported_at,
            "imported_at_ms": self.imported_at_ms,
            "last_checkin": self.last_checkin,
            "last_checkin_result": self.last_checkin_result,
            "last_checkin_detail": self.last_checkin_detail,
            "usage_date": self.usage_date,
            "usage_tokens_today": self.usage_tokens_today,
            "usage_requests_today": self.usage_requests_today,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "needs_reauth": self.needs_reauth,
            "auth_fail_count": self.auth_fail_count,
        }


class AccountPoolError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 429,
                 error_type: str = "account_limit", extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.extra = extra or {}


# ============================================================================
# 账号池
# ============================================================================

class AccountPool:
    # 连续授权失败（401 / 会话撤销）达多少次才判定凭证真死。
    #
    # 单次 401 不能直接杀号：可能只是网关抖动或 token 轮换竞态，一次误判
    # 就是永久出池。社区实现用同一套连续计数处理「12153 session dead」与
    # 「无 12153 的纯 401」，阈值取 2。
    AUTH_FAIL_THRESHOLD = 2

    # 浏览器授权的轮询窗口（秒）。
    #
    # 浏览器授权是**人工**操作 —— 用户可能要切窗口、过验证码、甚至中途
    # 被打断。窗口太短的话，用户点完授权发现什么也没发生（表现为「登录
    # 超时」），非常难排查。给足 30 分钟。
    LOGIN_POLL_TIMEOUT_S = 1800

    # 待登录记录在内存里的保留时长（秒）—— 应略大于轮询窗口。
    LOGIN_RECORD_TTL_S = LOGIN_POLL_TIMEOUT_S + 300

    def __init__(
        self,
        *,
        path: pathlib.Path | None = None,
        realm: str = "cn",
        client_factory: Callable[[str], Any] | None = None,
        persist: bool = True,
        device_token: str | None = None,
    ):
        self.path = pathlib.Path(path) if path else None
        self.sessions_dir = (self.path.parent / "sessions") if self.path else None
        self.realm = realm if realm in REALM_CONFIGS else "cn"
        self.cfg = REALM_CONFIGS[self.realm]
        self.client_factory = client_factory
        self.persist = persist
        self.device_token = device_token
        self.accounts: list[Account] = []
        self.settings: dict[str, Any] = {
            "checkin_enabled": True,
            "checkin_hours": [9, 21],
            # 保活刷新开关。默认开：refreshToken 是一次性的，长期不轮换会
            # 自行过期 / 被上游作废，届时账号只能人工重新登录。
            "keepalive_enabled": True,
        }
        self._lock = threading.RLock()
        self._checkin_lock = threading.Lock()
        self._rr = 0
        self._affinity: dict[str, str] = {}
        self._pending_logins: dict[str, dict[str, Any]] = {}
        self._auto_attempted: set[tuple[str, int, str]] = set()
        self._scheduler_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._last_scheduler_run: str | None = None
        self._last_scheduler_summary: list[dict[str, Any]] | None = None
        self._last_keepalive_run: str | None = None
        self._last_keepalive_summary: list[dict[str, Any]] | None = None
        self._credits_cache: dict[str, dict[str, Any]] = {}
        self._credits_fetched_at: float = 0.0
        self._credits_generation: int = 0
        self._credits_lock = threading.Lock()
        self._credits_fetch_lock = threading.Lock()
        self._refresh_locks: dict[str, threading.Lock] = {}
        self._save_dirty: bool = False
        self._last_save_at: float = 0.0
        self._save_timer: threading.Timer | None = None
        if persist and self.path is not None:
            self._load()

    # ------------------------------------------------------------------ 构造

    @classmethod
    def ephemeral(cls, client: Any) -> "AccountPool":
        """无盘账号池（测试 / mock 模式）：只包一个 client，不读写磁盘。"""
        realm = detect_realm(getattr(client, "endpoint", ""), getattr(client, "platform", ""))
        pool = cls(path=None, realm=realm, client_factory=None, persist=False)
        acc = Account({
            "id": "default",
            "label": _session_label(client) or "默认账号",
            "session_file": str(getattr(client, "session_file", "") or ""),
            "enabled": True,
        })
        acc.client = client
        pool.accounts = [acc]
        return pool

    @classmethod
    def for_client(
        cls,
        client: Any,
        *,
        accounts_file: pathlib.Path | None = None,
        device_token: str | None = None,
    ) -> "AccountPool":
        realm = detect_realm(getattr(client, "endpoint", ""), getattr(client, "platform", ""))
        if accounts_file is None:
            accounts_file = pathlib.Path.home() / ".workbuddy2api" / realm / "accounts.json"
        endpoint = client.endpoint
        platform = client.platform
        client_cls = type(client)

        def factory(session_file: str) -> Any:
            return client_cls(endpoint=endpoint, platform=platform,
                              session_file=pathlib.Path(session_file))

        pool = cls(path=accounts_file, realm=realm, client_factory=factory,
                   persist=True, device_token=device_token)
        pool._attach_default_client(client)
        return pool

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        settings = data.get("settings") if isinstance(data, dict) else None
        if isinstance(settings, dict):
            if "checkin_enabled" in settings:
                self.settings["checkin_enabled"] = bool(settings.get("checkin_enabled"))
            if "keepalive_enabled" in settings:
                self.settings["keepalive_enabled"] = bool(settings.get("keepalive_enabled"))
            hours = settings.get("checkin_hours")
            if isinstance(hours, list):
                clean = sorted({int(h) for h in hours if isinstance(h, int) and 0 <= h <= 23})
                if clean:
                    self.settings["checkin_hours"] = clean
        items = data.get("accounts") if isinstance(data, dict) else None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            acc = Account(item)
            acc.session_file = str(pathlib.Path(acc.session_file).expanduser()) if acc.session_file else ""
            acc.client = self._make_client(acc)
            self.accounts.append(acc)

    def _make_client(self, acc: Account) -> Any:
        if not self.client_factory or not acc.session_file:
            return None
        try:
            return self.client_factory(acc.session_file)
        except Exception as exc:  # session 文件损坏等：账号仍展示，请求时跳过
            acc.load_error = f"加载 session 失败: {exc}"
            acc.last_error = acc.load_error
            acc.last_error_at = _now_iso()
            return None

    def _attach_default_client(self, client: Any) -> None:
        legacy_raw = getattr(client, "session_file", None)
        legacy = ""
        if legacy_raw:
            try:
                legacy = str(pathlib.Path(legacy_raw).expanduser().resolve())
            except OSError:
                legacy = str(legacy_raw)
        existing = next((a for a in self.accounts if a.session_file == legacy), None)
        if existing is not None:
            existing.client = client
            existing.load_error = None
            existing.last_error = None
            # 旧 session 可能是唯一凭证：确保凭证路径可解析
            existing.session_file = legacy or existing.session_file
            return
        def _uid_of(c: Any) -> str:
            sess = getattr(c, "session", None) or {}
            prof = sess.get("account") or {}
            tok = (sess.get("auth") or {}).get("accessToken")
            return str(prof.get("uid") or _jwt_claims(tok).get("sub") or "").strip()

        session = getattr(client, "session", None) or {}
        token = (session.get("auth") or {}).get("accessToken")
        legacy_uid = _uid_of(client)
        # 同一 uid 已在号池里（例如重新登录后保存成独立账号），不要再用旧的
        # --session-file 重复导入一个 default 账号。
        #
        # ⚠️ 但这里不能只是「跳过」——主 session 文件与号池 session 文件是
        # **两份独立文件**，却持有**同一个 refreshToken**。而 refreshToken
        # 是一次性的：任一处刷新都会轮换出新的 RT，另一份立刻作废 →
        # 两边互相把对方的凭证作废，账号恒 401（12153）。
        #
        # 正确处置：把主 client 重定向到号池账号的那个 session 文件，让两者
        # **共用同一份凭证**（单一凭证源）。这样：
        #   * refresh 单飞（按 uid 加锁）覆盖两者；
        #   * 文件锁保证跨进程写回不互相覆盖；
        #   * 只有一份文件，不会分叉。
        if legacy_uid:
            for acc in self.accounts:
                if acc.client is not None and _uid_of(acc.client) == legacy_uid:
                    # ⚠️ 只有当主 session 的凭证**不比**号池里的旧 —— 也就是说
                    # 主 session 不是一份更新鲜的凭证 —— 才重定向。
                    #
                    # 反例：用户刚用 `--login` 重新授权过，凭证写进了主 session
                    # 文件（新的、活的 RT），而号池里那份的 RT 早就被作废了。
                    # 这时若把主 client 重定向到号池文件，等于把**刚拿到的活凭证
                    # 丢掉**、换回一份死凭证 —— 账号立刻又变成 401。
                    #
                    # 判据：主 session 文件的**最后写入时间** vs 号池账号的
                    # **导入时间戳** —— 都是「这份凭证什么时候到达这个位置」。
                    # 主 session 更晚 → 它才是活的那份，写回号池文件（以新
                    # 覆盖旧），再重定向；否则只重定向、不覆盖。
                    if self._main_session_is_newer(client, acc, legacy):
                        try:
                            self._write_session(acc, dict(getattr(client, "session", None) or {}))
                            # 覆盖后号池拿到的是新的那份 → 刷新导入时间戳
                            self._touch_imported_at(acc)
                        except Exception:
                            pass
                    self._repoint_client_session(client, acc.session_file)
                    # ⚠️ 主 client 与号池账号必须**共用同一个对象**，不只是共用
                    # 同一个文件。
                    #
                    # 只共用文件时，两边各持一份**内存快照**。重新授权后号池
                    # 那份是新的，主 client 那份仍是旧的（死 RT）—— 若主 client
                    # 之后触发 refresh，它会把**作废的 RT** 送上游，再把结果
                    # 写回同一个文件 → 刚登录好的账号又被作废一次。
                    #
                    # 共用对象后：任何一方 refresh / 重新授权，两边看到的是同一
                    # 份内存状态 → 单一凭证源在内存层面也成立。
                    self._share_client_with_account(client, acc)
                    return
        if token:
            acc_id = "default"
            suffix = 2
            while any(a.id == acc_id for a in self.accounts):
                acc_id = f"default{suffix}"
                suffix += 1
            acc = Account({
                "id": acc_id,
                "label": _session_label(client) or "默认账号",
                "session_file": legacy,
                "enabled": True,
            })
            acc.client = client
            self.accounts.append(acc)
            self._save()

    @staticmethod
    def _share_client_with_account(client: Any, acc: Account) -> None:
        """让主 client 与号池账号**共用同一个 client 对象**。

        ## 为什么不只是「共用同一个文件」

        只共用文件时，两边各持一份**内存快照**：

          * 重新授权 → 号池账号那份是新凭证，主 client 那份仍是旧的；
          * 主 client 之后若触发 refresh → 把**已作废的 RT** 送上游，
            再把结果写回同一个文件 → 刚登录好的账号**又被作废一次**。

        共用对象后，任何一方 refresh / 重新授权，两边看到的是同一份内存状态
        → 「单一凭证源」在内存层面也成立，不会再分叉。

        ## 为什么直接「号池改用主 client」

        号池自己创建的 client 实例（`acc.client`）可以整个丢弃 ——
        `_repoint_client_session()` 已经把主 client 的 session_file 指向了
        号池的 session 文件，两边本来就是同一份凭证，只是内存里各存了一份。
        保留一个对象就彻底消除分叉的可能。
        """
        try:
            acc.client = client
        except Exception:
            pass

    def _repoint_client_session(self, client: Any, session_file: str) -> None:
        """把一个 client 改绑到另一个 session 文件（共用同一份凭证）。

        用于「主 session 与号池账号是同一 uid」的情况 —— 让两者指向同一个
        文件，消除 refreshToken 分叉导致的互相作废。
        """
        if not session_file:
            return
        try:
            target = pathlib.Path(session_file).expanduser()
        except (OSError, TypeError):
            return
        try:
            setattr(client, "session_file", target)
        except Exception:
            return
        loader = getattr(client, "_load_session", None)
        if callable(loader):
            try:
                setattr(client, "session", loader())
            except Exception:
                pass

    @staticmethod
    def _session_issued_at(session: dict[str, Any] | None) -> int:
        """取一份凭证的**签发时间**（epoch 秒），取不到返回 0。

        来源优先级：
          1. refreshToken 的 JWT `iat` claim —— 最可靠，每份凭证都有；
          2. `lastRefreshTime`（我们落盘的毫秒时间戳）；
          3. accessToken 的 JWT `iat` claim。

        ## 为什么必须按签发时间比，而不是「两份 RT 是否不同」

        曾经用「RT 不同 ⇒ 主 session 更新鲜」当判据，这是**错的**：主 session
        文件可能是**上一份**陈旧拷贝（比如几个月前登录的），号池里那份才是
        用户刚刚重新登录写下的新凭证。此时「RT 不同」成立，但方向恰好相反 →
        把**旧的死凭证**覆盖回号池 → 刚登录好的账号立刻又 401。

        只有**签发时间**能无歧义地表达「哪份更晚」。
        """
        sess = session or {}
        auth = sess.get("auth") or {}
        rt_iat = _jwt_claims(auth.get("refreshToken")).get("iat")
        if isinstance(rt_iat, (int, float)) and not isinstance(rt_iat, bool):
            return int(rt_iat)
        last = auth.get("lastRefreshTime")
        if isinstance(last, (int, float)) and not isinstance(last, bool) and last > 0:
            # 毫秒 → 秒
            return int(last / 1000)
        at_iat = _jwt_claims(auth.get("accessToken")).get("iat")
        if isinstance(at_iat, (int, float)) and not isinstance(at_iat, bool):
            return int(at_iat)
        return 0

    # 时间戳兜底比较的宽限窗口（毫秒）。
    #
    # 为什么需要它：主 session 文件的 mtime 是**亚秒精度**，而号池的
    # `imported_at_ms` 多半是**秒级截断**的（JWT `iat` 只有秒）。同一个凭证
    # 在两处的记录最多差 999ms —— 直接比 `>` 会出现「主文件比号池新 820ms」
    # 的假象，进而把一份**更旧**的凭证覆盖回号池。
    #
    # 宽限窗口让这种亚秒抖动不足以翻转结论。
    _TIMESTAMP_GRACE_MS = 60_000

    @classmethod
    def _main_session_is_newer(cls, client: Any, acc: Account,
                               main_session_file: str = "") -> bool:
        """判断主 session 的凭证是否比号池里那份**更新鲜**。

        ## 判据（按优先级）

        1. **凭证签发时间**（首选，权威）：refreshToken 的 JWT `iat` claim。
           这是凭证**自身**的属性 —— 新凭证的 iat 必然更大，refresh 轮换后
           也一样。与「凭证存在哪个文件」无关，因此不会被写文件之类的动作
           干扰。
        2. **导入时间戳**（兜底）：主 session 文件的 mtime vs 号池账号的
           `imported_at_ms`，带 60s 宽限窗口（见 `_TIMESTAMP_GRACE_MS`）。

        ## 为什么不能只看「两份 RT 是否不同」

        那样方向会反：主 session 文件里躺着几个月前的老拷贝，号池文件里是
        用户刚登录的新凭证 —— 两份 RT「不同」成立，但「主 session 更新鲜」
        是错的 → 把**死的旧凭证**覆盖回号池 → 刚登录好的账号立刻又掉登录。
        （实测踩过：重启网关必现。）

        ## 为什么不能只看「谁更新鲜」就无条件覆盖

        覆盖是破坏性的 —— 用一份可能已作废的凭证替换一份活的。所以判据必须
        可靠；拿不到可比信息时保守返回 False（只重定向，不覆盖）。
        """
        main_iat = cls._session_issued_at(getattr(client, "session", None) or {})
        pool_iat = cls._session_issued_at(
            (getattr(acc.client, "session", None) or {}) if acc.client else {})
        if main_iat and pool_iat:
            # 两边都有签发时间 → 这是权威判据，直接用它，不看文件时间。
            # 相等时返回 False（保守：不覆盖）。
            return main_iat > pool_iat

        # 兜底：导入时间戳（带宽限窗口，避免亚秒抖动翻转结论）
        main_at = cls._file_mtime_ms(main_session_file)
        pool_at = int(acc.imported_at_ms or 0)
        if main_at and pool_at:
            return main_at > pool_at + cls._TIMESTAMP_GRACE_MS
        return False

    @staticmethod
    def _file_mtime_ms(path: str | None) -> int:
        """文件最后写入时间（epoch 毫秒），读不到返回 0。"""
        if not path:
            return 0
        try:
            return int(pathlib.Path(path).expanduser().stat().st_mtime * 1000)
        except OSError:
            return 0

    # ------------------------------------------------------------------ 持久化

    def _write_snapshot_locked(self) -> None:
        if not self.persist or self.path is None:
            return
        payload = {
            "version": 1,
            "realm": self.realm,
            "settings": self.settings,
            "accounts": [a.to_dict() for a in self.accounts],
        }
        try:
            _atomic_write_json(self.path, payload, mode=0o600)
            self._last_save_at = time.time()
            self._save_dirty = False
        except OSError:
            pass

    def _flush_dirty_save(self) -> None:
        with self._lock:
            self._save_timer = None
            if self._save_dirty:
                self._write_snapshot_locked()

    def _save(self, *, force: bool = True, min_interval: float = 2.0) -> None:
        """持久化账号状态。

        force=True 用于账号增删改 / 签到 / 设置等低频关键操作，立即落盘；
        force=False 用于请求热路径（acquire/usage/note_success 等），最多每
        min_interval 秒写一次，且写盘在延迟计时器里进行，避免每个请求在全局
        锁内同步 fsync 阻塞事件循环。
        """
        if not self.persist or self.path is None:
            return
        with self._lock:
            self._save_dirty = True
            now = time.time()
            if not force and (now - self._last_save_at) < min_interval:
                if self._save_timer is None:
                    delay = max(0.05, min_interval - (now - self._last_save_at))
                    timer = threading.Timer(delay, self._flush_dirty_save)
                    timer.daemon = True
                    self._save_timer = timer
                    timer.start()
                return
            self._write_snapshot_locked()

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "checkin_enabled" in patch:
                self.settings["checkin_enabled"] = bool(patch["checkin_enabled"])
            if "keepalive_enabled" in patch:
                self.settings["keepalive_enabled"] = bool(patch["keepalive_enabled"])
            if "checkin_hours" in patch:
                raw = patch["checkin_hours"]
                if isinstance(raw, str):
                    raw = [x.strip() for x in raw.split(",") if x.strip()]
                try:
                    hours = sorted({int(h) for h in (raw or []) if 0 <= int(h) <= 23})
                except (TypeError, ValueError):
                    hours = []
                if not hours:
                    raise AccountPoolError("checkin_hours 至少需要一个 0-23 的整点", status_code=400,
                                           error_type="invalid_request")
                self.settings["checkin_hours"] = hours
            self._save()
            return dict(self.settings)

    # ------------------------------------------------------------------ 账号信息

    def _reset_usage(self, acc: Account) -> None:
        today = _today()
        if acc.usage_date != today:
            acc.usage_date = today
            acc.usage_tokens_today = 0
            acc.usage_requests_today = 0

    def _reset_all_usage(self) -> None:
        for acc in self.accounts:
            self._reset_usage(acc)

    def blocked_reason(self, acc: Account) -> str | None:
        if acc.daily_token_limit > 0 and acc.usage_tokens_today >= acc.daily_token_limit:
            return "daily_token_limit"
        if acc.daily_request_limit > 0 and acc.usage_requests_today >= acc.daily_request_limit:
            return "daily_request_limit"
        return None

    def _session_info(self, acc: Account) -> dict[str, Any]:
        client = acc.client
        session = (getattr(client, "session", None) or {}) if client else {}
        auth = session.get("auth") or {}
        profile = session.get("account") or {}
        token = auth.get("accessToken")
        exp_ms = _token_exp_ms(client)
        now_ms = int(time.time() * 1000)
        return {
            "uid": profile.get("uid") or _jwt_claims(token).get("sub") or "",
            "nickname": profile.get("nickname") or "",
            "domain": auth.get("domain") or "",
            "has_access_token": bool(token),
            "has_refresh_token": bool(auth.get("refreshToken")),
            "token_expires_at": (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp_ms / 1000))
                                 if exp_ms else None),
            "token_expires_at_ms": exp_ms,
            "token_expires_in_seconds": (max(0, int((exp_ms - now_ms) / 1000)) if exp_ms else None),
            "token_valid": bool(token) and (not exp_ms or exp_ms > now_ms),
        }

    def public_account(self, acc: Account) -> dict[str, Any]:
        self._reset_usage(acc)
        info = self._session_info(acc)
        now = time.time()
        cooldown = max(0.0, acc.cooldown_until - now)
        blocked = self.blocked_reason(acc)
        session_file = acc.session_file
        try:
            home = str(pathlib.Path.home())
            if session_file.startswith(home):
                session_file = "~" + session_file[len(home):]
        except Exception:
            pass
        # ⚠️ needs_reauth 的账号**会被 acquire 跳过**（拿不到号），所以
        # 「available」必须把它算进去 —— 否则控制台显示「可用」但实际请求
        # 永远轮不到它，看起来像号池空了却没人被跳过。
        #
        # 同理，「仅签到」账号**不参与 chat**，但它对签到/余额是有用的，
        # 所以 available 也应为 True —— 只是要标明它不服务 chat。
        available = bool(acc.enabled and acc.client is not None and not blocked
                         and not acc.needs_reauth)
        return {
            "client_loaded": acc.client is not None,
            "id": acc.id,
            "label": acc.label or info.get("nickname") or acc.id,
            "realm": self.realm,
            "enabled": acc.enabled,
            "available": available,
            "blocked": bool(blocked),
            "blocked_reason": blocked,
            "checkin_only": acc.checkin_only,
            "daily_token_limit": acc.daily_token_limit,
            "daily_request_limit": acc.daily_request_limit,
            "usage": {
                "date": acc.usage_date,
                "tokens_today": acc.usage_tokens_today,
                "requests_today": acc.usage_requests_today,
            },
            "uid": info["uid"],
            "nickname": info["nickname"],
            "domain": info["domain"],
            "has_access_token": info["has_access_token"],
            "has_refresh_token": info["has_refresh_token"],
            "token_valid": info["token_valid"],
            "token_expires_at": info["token_expires_at"],
            "token_expires_in_seconds": info["token_expires_in_seconds"],
            "cooldown_remaining_seconds": round(cooldown, 1),
            "in_cooldown": cooldown > 0,
            "last_error": acc.last_error,
            "last_error_at": acc.last_error_at,
            "needs_reauth": acc.needs_reauth,
            # 连续授权失败次数：单次不算死，达阈值才标记需重新授权。
            "auth_fail_count": acc.auth_fail_count,
            "auth_fail_threshold": self.AUTH_FAIL_THRESHOLD,
            "last_checkin": acc.last_checkin,
            "last_checkin_result": acc.last_checkin_result,
            "last_checkin_detail": acc.last_checkin_detail,
            "checkin_checked_today": self._checked_today(acc),
            "credits": self._credits_cache.get(acc.id),
            "created_at": acc.created_at,
            # 导入时间戳：这份凭证是什么时候进号池的
            "imported_at": acc.imported_at,
            "imported_at_ms": acc.imported_at_ms,
            "session_file": session_file,
        }

    def public_accounts(self) -> list[dict[str, Any]]:
        with self._lock:
            self._reset_all_usage()
            return [self.public_account(a) for a in self.accounts]

    @staticmethod
    def _checked_today(acc: Account) -> bool:
        return bool(acc.last_checkin and str(acc.last_checkin).startswith(_today()))

    # ------------------------------------------------------------------ 账号增删改

    def _find(self, acc_id: str) -> Account | None:
        return next((a for a in self.accounts if a.id == acc_id), None)

    def update_account(self, acc_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                raise AccountPoolError(f"账号不存在: {acc_id}", status_code=404,
                                       error_type="not_found")
            if "label" in patch:
                acc.label = str(patch.get("label") or "").strip()[:80]
            if "enabled" in patch:
                acc.enabled = bool(patch.get("enabled"))
            if "checkin_only" in patch:
                # 「仅签到」：不参与 chat 轮询，但照常签到 / 查余额 / 保活。
                acc.checkin_only = bool(patch.get("checkin_only"))
            for key in ("daily_token_limit", "daily_request_limit"):
                if key in patch:
                    raw = patch.get(key)
                    try:
                        val = 0 if raw in (None, "") else int(raw)
                    except (TypeError, ValueError):
                        raise AccountPoolError(f"{key} 必须是非负整数", status_code=400,
                                               error_type="invalid_request")
                    if val < 0:
                        raise AccountPoolError(f"{key} 必须是非负整数", status_code=400,
                                               error_type="invalid_request")
                    setattr(acc, key, val)
            self._save()
            return self.public_account(acc)

    def delete_account(self, acc_id: str) -> bool:
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return False
            self.accounts = [a for a in self.accounts if a.id != acc_id]
            self._affinity = {k: v for k, v in self._affinity.items() if v != acc_id}
            path = pathlib.Path(acc.session_file) if acc.session_file else None
            try:
                if path and self.sessions_dir and path.exists():
                    resolved = path.resolve()
                    sessions_root = self.sessions_dir.resolve()
                    # 用 is_relative_to 代替字符串前缀判断，避免 /sessions-evil 绕过
                    if resolved.is_relative_to(sessions_root) and resolved != sessions_root:
                        resolved.unlink()
            except OSError:
                pass
            self._refresh_locks.pop(acc_id, None)
            self._auto_attempted = {k for k in self._auto_attempted if k[0] != acc_id}
            self._credits_cache.pop(acc_id, None)
            self._credits_fetched_at = 0.0
            self._save()
            return True

    def add_from_session(self, data: dict[str, Any], label: str | None = None) -> dict[str, Any]:
        """从 session JSON（{auth, account} 或仅有 auth 对象）添加 / 更新账号。"""
        if not isinstance(data, dict):
            raise AccountPoolError("session JSON 必须是对象", status_code=400,
                                   error_type="invalid_request")
        if isinstance(data.get("auth"), dict):
            session = {"auth": dict(data["auth"]), "account": dict(data.get("account") or {})}
        elif data.get("accessToken"):
            session = {"auth": dict(data), "account": {}}
        else:
            raise AccountPoolError("session JSON 缺少 auth.accessToken", status_code=400,
                                   error_type="invalid_request")
        auth = session["auth"]
        token = auth.get("accessToken")
        if not isinstance(token, str) or not token.strip():
            raise AccountPoolError("session JSON 缺少有效的 accessToken", status_code=400,
                                   error_type="invalid_request")
        profile = session.get("account") or {}
        uid = str(profile.get("uid") or _jwt_claims(token).get("sub") or "").strip()
        nickname = str(profile.get("nickname") or "").strip()
        with self._lock:
            existing = None
            if uid:
                for acc in self.accounts:
                    info = self._session_info(acc)
                    if info.get("uid") == uid:
                        existing = acc
                        break
            if existing is not None:
                target = existing
                if label:
                    target.label = label.strip()[:80]
                elif not target.label and nickname:
                    target.label = nickname
                self._write_session(target, session)
                target.enabled = True
                target.last_error = None
                target.last_error_at = None
                # 重新授权成功 → 会话已恢复，清掉「需重新授权」标记
                target.needs_reauth = False
                # 重新授权 = 导入了一份**新**凭证 → 刷新导入时间戳。
                # 这是「谁更新鲜」的唯一可靠判据（见 Account.imported_at）。
                self._touch_imported_at(target)
                self._save()
                return self.public_account(target)
            acc_id = hashlib.sha1(f"{self.realm}:{uid or token[:40]}".encode()).hexdigest()[:8]
            while any(a.id == acc_id for a in self.accounts):
                acc_id = uuid.uuid4().hex[:8]
            if self.sessions_dir is None:
                # 无盘池（仅测试）：直接建一个内存账号
                session_file = ""
            else:
                self.sessions_dir.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(self.sessions_dir, 0o700)
                except OSError:
                    pass
                session_file = str(self.sessions_dir / f"{acc_id}.json")
            acc = Account({
                "id": acc_id,
                "label": (label or nickname or f"账号 {acc_id[:4]}").strip()[:80],
                "session_file": session_file,
                "enabled": True,
            })
            # 新导入 → 记录导入时间戳
            self._touch_imported_at(acc)
            if self.client_factory and session_file:
                try:
                    acc.client = self.client_factory(session_file)
                except Exception:
                    acc.client = None
            else:
                # 无盘池需要显式传入的 client 无法克隆，这里不允许新增
                raise AccountPoolError("当前账号池不支持添加账号（测试模式）", status_code=400,
                                       error_type="invalid_request")
            self.accounts.append(acc)
            self._write_session(acc, session)
            self._save()
            return self.public_account(acc)

    @staticmethod
    def _touch_imported_at(acc: Account) -> None:
        """刷新账号的导入时间戳到「现在」。

        每次导入 / 重新授权一份新凭证时调用。判据是「哪份导入得更晚」，
        与凭证内容无关 —— 不会因为「两份 RT 不同」而把方向搞反。
        """
        acc.imported_at = _now_iso()
        acc.imported_at_ms = int(time.time() * 1000)

    def _write_session(self, acc: Account, session: dict[str, Any]) -> None:
        if acc.session_file:
            _atomic_write_json(pathlib.Path(acc.session_file), session, mode=0o600)
        if acc.client is not None:
            try:
                acc.client.session = session
            except Exception:
                pass
            if not acc.client.session:
                try:
                    acc.client._save_session(session)
                except Exception:
                    pass
        elif self.client_factory and acc.session_file:
            try:
                acc.client = self.client_factory(acc.session_file)
            except Exception as exc:
                acc.last_error = f"创建客户端失败: {exc}"
                acc.last_error_at = _now_iso()

    # ------------------------------------------------------------------ 登录（浏览器 OAuth）

    def start_login(self, platform: str | None = None) -> dict[str, Any]:
        if not self.client_factory or self.sessions_dir is None:
            raise AccountPoolError("当前账号池不支持登录", status_code=400,
                                   error_type="invalid_request")
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        pending_path = str(self.sessions_dir / f"pending-{uuid.uuid4().hex[:8]}.json")
        client = self.client_factory(pending_path)
        plat = platform or getattr(client, "platform", None) or self.cfg["platform"]
        no_auth = {
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        }
        try:
            state_payload = client._unwrap(client._request(
                "POST",
                f"/v2{client.prefix}/auth/state?platform={urllib.parse.quote(plat)}",
                headers=no_auth,
                body={},
            ))
        except Exception as exc:
            raise AccountPoolError(f"获取登录链接失败: {exc}", status_code=502,
                                   error_type="login_failed")
        if not isinstance(state_payload, dict) or not state_payload.get("authUrl") \
                or not state_payload.get("state"):
            raise AccountPoolError(f"登录状态响应异常: {state_payload!r}", status_code=502,
                                   error_type="login_failed")
        state = str(state_payload["state"])
        auth_url = str(state_payload["authUrl"])
        info = {
            "state": state,
            "auth_url": auth_url,
            "status": "pending",
            "created": time.time(),
            "platform": plat,
            "message": "等待浏览器完成登录…",
        }
        with self._lock:
            # 清理已超时的待登录记录，避免长期运行内存增长
            cutoff = time.time() - self.LOGIN_RECORD_TTL_S
            self._pending_logins = {
                k: v for k, v in self._pending_logins.items()
                if v.get("created", 0) >= cutoff
            }
            self._pending_logins[state] = info

        def _poll() -> None:
            # 轮询窗口给足 30 分钟。
            #
            # 为什么：浏览器授权是**人工**操作 —— 用户可能正在开会、切窗口、
            # 或者要过验证码。窗口太短（比如原来 600 秒）的话，授权还没完成
            # 轮询线程就退出了，用户明明点了授权却什么也没发生 —— 表现为
            # 「登录超时」，非常难排查。
            deadline = time.monotonic() + self.LOGIN_POLL_TIMEOUT_S
            last_err = ""
            while time.monotonic() < deadline:
                time.sleep(1.0)
                try:
                    token = client._unwrap(client._request(
                        "GET",
                        f"/v2{client.prefix}/auth/token?state={urllib.parse.quote(state)}",
                        headers=no_auth,
                    ))
                except Exception as exc:
                    last_err = str(exc)[:200]
                    continue
                if not (isinstance(token, dict) and token.get("accessToken")):
                    continue
                try:
                    account = client._unwrap(client._request(
                        "GET",
                        f"/v2{client.prefix}/login/account?state={urllib.parse.quote(state)}",
                        headers={
                            "X-No-User-Id": "true",
                            "X-No-Enterprise-Id": "true",
                            "X-No-Department-Info": "true",
                            **client._token_headers(token),
                        },
                    ))
                except Exception as exc:
                    last_err = f"获取账号信息失败: {exc}"[:200]
                    account = {}
                session = {"auth": token, "account": account if isinstance(account, dict) else {}}
                try:
                    pub = self.add_from_session(session)
                except Exception as exc:
                    with self._lock:
                        info.update(status="error", message=f"保存账号失败: {exc}")
                    return
                with self._lock:
                    info.update(status="success", message="登录成功",
                                account_id=pub["id"], uid=pub.get("uid"),
                                nickname=pub.get("nickname"))
                return
            with self._lock:
                info.update(status="error",
                            message=f"登录超时{'：' + last_err if last_err else ''}")

        threading.Thread(target=_poll, daemon=True, name="wb-account-login").start()
        try:
            webbrowser.open(auth_url)
        except Exception:
            pass
        return {"state": state, "auth_url": auth_url, "status": "pending"}

    def login_status(self, state: str) -> dict[str, Any]:
        with self._lock:
            info = self._pending_logins.get(str(state or ""))
            if not info:
                return {"status": "unknown", "message": "state 不存在或已过期"}
            if info.get("status") == "pending" and \
                    time.time() - info.get("created", 0) > self.LOGIN_RECORD_TTL_S:
                return {"status": "unknown", "message": "state 不存在或已过期"}
            return {k: v for k, v in info.items() if k != "created"}

    # ------------------------------------------------------------------ 认证 / 选择 / 限额

    def _ensure_client_auth(self, acc: Account) -> None:
        """非交互式确保 token 可用：过期则尝试 refresh，失败抛异常（不弹浏览器登录）。

        每个账号单独加刷新锁：并发请求同时发现 token 过期时只允许一个线程
        调用上游 refresh，其他请求等待后复用新 token，避免 refresh token 竞争。
        """
        with self._lock:
            lock = self._refresh_locks.setdefault(acc.id, threading.Lock())
        with lock:
            client = acc.client
            if client is None:
                raise RuntimeError(acc.load_error or "客户端未初始化")
            auth = ((getattr(client, "session", None) or {}).get("auth") or {})
            token = auth.get("accessToken")
            exp_ms = _token_exp_ms(client)
            now_ms = int(time.time() * 1000)
            if token and (not exp_ms or exp_ms > now_ms + 60_000):
                return
            if not auth.get("refreshToken"):
                raise RuntimeError("access token 已过期且没有 refreshToken，请重新登录")
            refresh = getattr(client, "refresh", None)
            if not callable(refresh):
                raise RuntimeError("access token 已过期，客户端不支持 refresh")
            ok = refresh()
            if not ok:
                raise RuntimeError("refresh token 刷新失败，请重新登录")
            # refresh 成功后会写入 session 文件并更新 client.session

    def mark_error(self, acc_id: str, message: str) -> None:
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return
            acc.last_error = str(message)[:500]
            acc.last_error_at = _now_iso()
            self._save(force=False)

    def note_success(self, acc_id: str) -> None:
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return
            changed = False
            if acc.last_error:
                acc.last_error = None
                acc.last_error_at = None
                changed = True
            if acc.cooldown_until:
                acc.cooldown_until = 0.0
                changed = True
            # 请求成功说明会话已恢复可用（用户重新授权过），清掉需重新授权标记
            if acc.needs_reauth:
                acc.needs_reauth = False
                changed = True
            # 成功即清零连续失败计数：偶发抖动不该一直累积
            if acc.auth_fail_count:
                acc.auth_fail_count = 0
                changed = True
            if changed:
                self._save(force=False)

    def note_rate_limit(self, acc_id: str, text: str | None) -> float:
        """记录某账号被上游限频，冷却到上游给的 reset 时间（解析不出默认 300s）。"""
        reset_at = parse_reset_at(text) or (time.time() + 300.0)
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return 0.0
            acc.cooldown_until = max(acc.cooldown_until, reset_at)
            acc.last_error = f"上游限频: {(text or '')[:300]}"
            acc.last_error_at = _now_iso()
            self._save(force=False)
            return max(0.0, acc.cooldown_until - time.time())

    def note_error(self, acc_id: str, text: str | None) -> None:
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return
            acc.last_error = str(text or "")[:500]
            acc.last_error_at = _now_iso()
            self._save(force=False)

    # 被上游封禁账号的冷却时长。
    #
    # 封禁不是抖动，短时间内重试只会继续撞墙，还会白白消耗号池容量。
    # 但也不能永久拉黑 —— 上游封禁有时会在几小时后自动解除，所以给一个
    # 较长的冷却（6 小时），到期自动回到池里再试。
    ACCOUNT_BANNED_COOLDOWN_S = 6 * 3600

    def note_account_banned(self, acc_id: str, text: str | None = None) -> bool:
        """记录一次「账号被上游风控封禁」，把该账号冷却并移出轮询。

        与 `note_session_revoked` 的区别（很重要）：

          * **会话撤销**（401 + Session has been revoked）= 凭证死了，
            需要用户重新授权 → 标记 `needs_reauth`。
          * **账号封禁**（403 + code 11140）= 凭证是好的，但这个账号被上游
            限制使用 → 凭证本身**不需要**重新授权，只需把这个号挪出池子，
            让号池里其他账号顶上。

        所以这里**不动** `needs_reauth` / `auth_fail_count` —— 否则控制台会
        误导用户去重新授权一个根本不需要授权的账号。

        返回 True 表示「该账号已被判定封禁」。
        """
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return False
            acc.cooldown_until = max(
                acc.cooldown_until, time.time() + self.ACCOUNT_BANNED_COOLDOWN_S)
            acc.last_error = account_banned_message(text)
            acc.last_error_at = _now_iso()
            # 封禁的账号不该继续占着会话粘性，否则同一个 conv_id 会一直被
            # 钉在这个坏账号上（哪怕它已被冷却）。
            if acc_id in self._affinity.values():
                self._affinity = {k: v for k, v in self._affinity.items()
                                  if v != acc_id}
            self._save(force=False)
            return True

    def note_session_revoked(self, acc_id: str, text: str | None = None) -> bool:
        """记录一次「上游撤销了登录会话」，累计连续失败次数。

        ## 为什么是连续计数而不是一次就标记

        单次 401 可能只是**网关抖动**或**token 轮换竞态** —— 一次误判就是
        永久杀号（账号从此不出池）。社区实现（workbuddy-manager 的 patch
        0024 auth-rejected-auto-disable）明确把「无 12153 的纯 401」和
        「12153 session dead」并到同一套连续计数上：

          * 单次命中 → 只计数，不动账号状态（下次请求照常选它）；
          * 连续命中达阈值 → 判定凭证真死，标记需要重新授权。

        两次形态共用一个计数器：同一账号先撞 12153 再撞纯 401，本来就说明
        凭证状态不会自己好转。

        返回 True 表示本次命中后判定账号已死（需要重新授权）。
        """
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return False
            acc.auth_fail_count = int(acc.auth_fail_count or 0) + 1
            count = acc.auth_fail_count
            if count >= self.AUTH_FAIL_THRESHOLD:
                acc.needs_reauth = True
                acc.last_error = revoked_session_message(text)
                acc.last_error_at = _now_iso()
                self._save(force=False)
                return True
            # 未达阈值：先不清 needs_reauth（可能之前误标过），但记录错误
            acc.last_error = (
                f"上游返回 401（会话可能已被撤销），连续失败 {count}/"
                f"{self.AUTH_FAIL_THRESHOLD} 次：{(text or '')[:160]}"
            )
            acc.last_error_at = _now_iso()
            self._save(force=False)
            return False

    def clear_needs_reauth(self, acc_id: str) -> None:
        """重新授权成功后清除标记与失败计数。"""
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return
            changed = False
            if acc.needs_reauth:
                acc.needs_reauth = False
                changed = True
            if acc.auth_fail_count:
                acc.auth_fail_count = 0
                changed = True
            if changed:
                self._save(force=False)

    def record_usage(self, acc_id: str, usage: dict[str, Any] | None) -> None:
        if not isinstance(usage, dict):
            return
        try:
            tokens = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0
        try:
            tokens = tokens or int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            pass
        if tokens <= 0:
            return
        with self._lock:
            acc = self._find(acc_id)
            if acc is None:
                return
            self._reset_usage(acc)
            acc.usage_tokens_today += tokens
            self._save(force=False)

    def acquire(self, conv_id: str | None = None, model: str | None = None,
                exclude_ids: set[str] | None = None) -> tuple[Account, Any]:
        """选一个可用账号并确保其 token 可用。返回 (account, client)。

        异常：AccountPoolError（无账号 / 全部达到自定义限额 / 认证全部失败）。
        """
        with self._lock:
            self._reset_all_usage()
            exclude = set(exclude_ids or ())
            enabled = [a for a in self.accounts
                       if a.enabled and a.id not in exclude and a.client is not None]
            # 签到专用账号不参与 chat：把它排除在 chat 候选之外，
            # 但**不**算进「没有账号」的判定（它只是不服务 chat，
            # 仍然服务签到 / 余额查询 / 保活）。
            chat_enabled = [a for a in enabled if not a.checkin_only]
            if not enabled:
                raise AccountPoolError("没有可用账号：请先在控制台添加并启用账号",
                                       status_code=503, error_type="no_account")
            if not chat_enabled:
                raise AccountPoolError(
                    "没有可用于对话的账号：所有账号都被设为「仅签到」。"
                    "请在控制台「账号」页关闭某个账号的「仅签到」开关，"
                    "或先添加一个普通账号。",
                    status_code=503, error_type="no_account")
            enabled = chat_enabled
            allowed: list[Account] = []
            blocked: list[tuple[Account, str]] = []
            revoked: list[Account] = []
            for acc in enabled:
                if acc.needs_reauth:
                    # 上游已撤销该账号会话，自动 refresh 也救不回来。
                    # 先跳过，让多账号池用别的账号顶上；全都这样才报错。
                    revoked.append(acc)
                    continue
                reason = self.blocked_reason(acc)
                if reason:
                    blocked.append((acc, reason))
                else:
                    allowed.append(acc)
            if not allowed:
                if revoked and len(revoked) == len(enabled):
                    raise AccountPoolError(
                        revoked_session_message(
                            "所有账号的登录会话都已被上游撤销（Session has been revoked）"),
                        status_code=401, error_type="session_revoked",
                        extra={"needs_reauth": True})
                if len(blocked) == len(enabled):
                    raise AccountPoolError(
                        "所有账号均已达到自定义每日额度上限（Bridge Limit），"
                        "请调整限额或等待次日重置",
                        status_code=429, error_type="account_limit")
                raise AccountPoolError("没有可用账号", status_code=503, error_type="no_account")
            now = time.time()
            fresh = [a for a in allowed if a.cooldown_until <= now]
            cooling = sorted([a for a in allowed if a.cooldown_until > now],
                             key=lambda a: a.cooldown_until)
            # 有新鲜账号就只用新鲜的；全部冷却时按最早解冷却的顺序尝试（不做保守拦截）
            order = fresh + cooling if fresh else cooling
            # 会话粘性：优先该会话上次使用的账号
            #
            # ⚠️ 只有**新鲜**（未冷却）账号才配享有粘性优先权。原因：
            # 账号被封（code 11140）后会进入冷却，但如果这里仍允许它抢到
            # 第一顺位，那冷却就形同虚设 —— 实测 8 次请求全部打到被封账号。
            # 只有当池里**一个**新鲜账号都没有时，才退而使用最早解冷却的账号。
            aff_id = self._affinity.get(conv_id) if conv_id else None
            if aff_id:
                aff = next((a for a in order if a.id == aff_id), None)
                if aff is not None and (aff in fresh or not fresh):
                    order = [aff] + [a for a in order if a.id != aff_id]
                else:
                    # 粘性账号不在名单里（或已被冷却）：对 fresh 轮询
                    if fresh:
                        idx = self._rr % len(fresh)
                        self._rr += 1
                        order = [fresh[idx]] + [a for a in order if a.id != fresh[idx].id]
            elif len(order) > 1 and fresh:
                idx = self._rr % len(fresh)
                self._rr += 1
                picked = fresh[idx]
                order = [picked] + [a for a in order if a.id != picked.id]

        last_exc: Exception | None = None
        for acc in order:
            try:
                self._ensure_client_auth(acc)
            except Exception as exc:
                last_exc = exc
                self.mark_error(acc.id, f"认证失败: {exc}")
                continue
            with self._lock:
                self._reset_usage(acc)
                acc.usage_requests_today += 1
                acc.last_used_at = time.time()
                if conv_id:
                    self._affinity[conv_id] = acc.id
                    if len(self._affinity) > 512:
                        # 简单清理最旧的键
                        for k in list(self._affinity)[:128]:
                            self._affinity.pop(k, None)
                self._save(force=False)
                return acc, acc.client
        raise AccountPoolError(
            f"所有账号认证失败：{last_exc or '未知错误'}（请检查登录态）",
            status_code=401, error_type="auth_failed")

    def acquire_excluding(self, exclude_ids: set[str], conv_id: str | None = None,
                          model: str | None = None) -> tuple[Account, Any] | None:
        try:
            return self.acquire(conv_id=conv_id, model=model, exclude_ids=exclude_ids)
        except AccountPoolError as exc:
            if exc.error_type in ("no_account",):
                return None
            raise

    # ------------------------------------------------------------------ 签到

    def _checkin_headers(self, acc: Account) -> dict[str, str]:
        client = acc.client
        session = (getattr(client, "session", None) or {}) if client else {}
        auth = session.get("auth") or {}
        profile = session.get("account") or {}
        token = str(auth.get("accessToken") or "")
        uid = str(profile.get("uid") or _jwt_claims(token).get("sub") or "")
        cfg = self.cfg
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": cfg["checkin_ua"],
            "Origin": cfg["origin"],
            "Referer": cfg["origin"] + "/",
            "Authorization": "Bearer " + token,
            "X-User-Id": uid,
            "X-Domain": str(auth.get("domain") or cfg["domain"]),
            "X-CodeBuddy-Request": "1",
            "X-Request-ID": uuid.uuid4().hex,
            # 账号级稳定设备身份（billing 域）：官方客户端在这条链路上带账号级
            # 设备标识，派生规则与社区实现一致 —— 跨重启恒定、账号间互异。
            # ⚠️ 与 chat 链路的 X-Session-ID 语义不同：那边是**会话级**的
            # （官方每次会话新生成），这边是**账号级**的设备标识。
            **billing_device_headers(uid),
            "X-No-Enterprise-Id": "1",
            "X-Product": "SaaS",
            "X-Client-Version": cfg["desktop_version"],
            "X-Client-Platform": _client_platform(),
            "X-Client-Product": cfg["client_product"],
        }
        if profile.get("enterpriseId"):
            headers["X-Enterprise-Id"] = str(profile["enterpriseId"])
            headers["X-Tenant-Id"] = str(profile["enterpriseId"])
        if self.realm == "cn" and self.device_token:
            headers["X-Device-Token"] = self.device_token
        return headers

    def _fetch_checkin_status(self, acc: Account) -> dict[str, Any] | None:
        """查询上游今日签到状态（checkin-activity-status），用于确认是否真的领到分。"""
        try:
            url = self.cfg["endpoint"].rstrip("/") + CHECKIN_STATUS_PATH
            headers = self._checkin_headers(acc)
            with httpx.Client(timeout=httpx.Timeout(10.0, read=15.0), trust_env=False) as hc:
                resp = hc.post(url, headers=headers, json={})
            text = resp.text or ""
            if not ("json" in (resp.headers.get("content-type") or "").lower() or text.lstrip().startswith("{")):
                return None
            payload = resp.json()
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                return payload["data"]
        except Exception:
            return None
        return None

    @staticmethod
    def _is_transient_checkin_result(result: dict[str, Any]) -> bool:
        """瞬时失败（DNS/TLS/超时/429/上游处理中）允许短暂退避后重试一次。"""
        if result.get("ok"):
            return False
        status = result.get("http_status")
        if status in (429, 500, 502, 503, 504):
            return True
        text = " ".join(str(result.get(k) or "") for k in ("error", "msg", "state"))
        keywords = (
            "ConnectError", "Timeout", "timeout", "超时", "Temporary failure",
            "nodename nor servname", "Name or service not known", "NameResolutionError",
            "DNS", "Connection", "SSL", "EOF", "429", "请求处理中", "请勿重复操作",
            "稍后重试", "稍后再试", "系统繁忙", "processing", "pending",
        )
        return any(k in text for k in keywords)

    def checkin(self, acc_id: str, trigger: str = "manual") -> dict[str, Any]:
        with self._checkin_lock:
            with self._lock:
                acc = self._find(acc_id)
            if acc is None:
                return {"account_id": acc_id, "ok": False, "state": "failed",
                        "error": "账号不存在"}
            if not acc.enabled:
                return {"account_id": acc_id, "ok": False, "state": "failed",
                        "error": "账号已停用"}
            try:
                self._ensure_client_auth(acc)
            except Exception as exc:
                result = {"account_id": acc_id, "ok": False, "state": "failed",
                          "error": f"认证失败: {exc}"}
                self._record_checkin(acc, result, trigger)
                return result
            url = self.cfg["billing_base"].rstrip("/") + CHECKIN_PATH
            result: dict[str, Any] = {"account_id": acc_id, "ok": False, "state": "failed"}
            resp = None
            last_exc: Exception | None = None
            # 与上游 http_json 一致：网络抖动 / TLS EOF / DNS / 429 / 5xx 重试 3 次。
            for attempt in range(1, 4):
                headers = self._checkin_headers(acc)
                try:
                    with httpx.Client(timeout=httpx.Timeout(15.0, read=20.0), trust_env=False) as hc:
                        r = hc.post(url, headers=headers, json={})
                    if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                        time.sleep(0.8 * attempt)
                        continue
                    resp = r
                    break
                except httpx.TransportError as exc:
                    last_exc = exc
                    if attempt < 3:
                        time.sleep(0.8 * attempt)
                        continue
                except Exception as exc:
                    last_exc = exc
                    break
            if resp is None:
                err = last_exc or RuntimeError("unknown error")
                # 请求可能在网关超时/断连前已被上游处理；查一次今日签到状态，
                # 避免把「其实已经签到成功并到账」误记成失败。
                st = self._fetch_checkin_status(acc)
                if st and st.get("today_checked_in"):
                    credit = st.get("today_credit")
                    msg = f"今日已签到（今日 +{credit} 积分）" if credit else "今日已签到"
                    result.update({
                        "ok": True, "state": "already", "code": None, "msg": msg,
                        "data": st,
                    })
                    self._record_checkin(acc, result, trigger)
                    return result
                result.update({"ok": False, "state": "failed",
                               "error": f"{type(err).__name__}: {err}"[:300]})
                self._record_checkin(acc, result, trigger)
                return result
            try:
                text = resp.text or ""
                try:
                    payload = resp.json() if "json" in (resp.headers.get("content-type") or "").lower() or text.lstrip().startswith("{") else None
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    code = payload.get("code")
                    msg = payload.get("msg") or payload.get("message") or ""
                    state = classify_checkin(code, msg)
                    ok = state in ("checked", "already")
                    result.update({
                        "ok": ok, "state": state, "code": code, "msg": msg,
                        "data": payload.get("data"),
                        "http_status": resp.status_code,
                    })
                    if not ok and not msg:
                        result["error"] = f"HTTP {resp.status_code}"
                else:
                    snippet = re.sub(r"<[^>]+>", " ", text)
                    snippet = re.sub(r"\s+", " ", snippet).strip()[:160]
                    result.update({
                        "ok": False, "state": "failed", "http_status": resp.status_code,
                        "error": f"HTTP {resp.status_code}: {snippet or '非 JSON 响应'}",
                    })
            except Exception as exc:
                result.update({"ok": False, "state": "failed",
                               "error": f"{type(exc).__name__}: {exc}"[:300]})
            self._record_checkin(acc, result, trigger)
            return result

    def _record_checkin(self, acc: Account, result: dict[str, Any], trigger: str) -> None:
        with self._lock:
            acc = self._find(acc.id)
            if acc is None:
                return
            state = result.get("state") or "failed"
            today = _today()
            ok = bool(result.get("ok")) and state in ("checked", "already")
            # 当天已经成功签到过：之后手动重复点击/调度返回 already 或失败（网络
            # 抖动）都不能把 UI 上的成功状态覆盖成失败/待处理。
            already_ok_today = bool(
                acc.last_checkin and str(acc.last_checkin).startswith(today)
                and acc.last_checkin_result in ("checked", "already")
            )
            if already_ok_today and not ok:
                return
            if ok:
                # 与上游一致：already 只在当天还没有记录时才补写，保留当天真实
                # 签到成功时间，不被之后重复点击覆盖成点击时刻。
                if state == "checked" or not (acc.last_checkin and str(acc.last_checkin).startswith(today)):
                    acc.last_checkin = _now_iso()
            acc.last_checkin_result = state
            detail = result.get("msg") or result.get("error") or ""
            if result.get("code") is not None:
                detail = f"code={result.get('code')} {detail}".strip()
            if trigger:
                detail = f"[{trigger}] {detail}".strip()
            acc.last_checkin_detail = detail[:400]
            if not ok and result.get("error"):
                acc.last_error = f"签到失败: {result['error']}"[:500]
                acc.last_error_at = _now_iso()
            self._save()
            invalidate_credits = ok
        if invalidate_credits:
            self.invalidate_credits()

    def cached_credit_remain(self, acc_id: str) -> float | None:
        """返回缓存中的账号余额 total_remain（无缓存/不可用返回 None）。"""
        with self._credits_lock:
            item = self._credits_cache.get(acc_id)
        if isinstance(item, dict) and item.get("available"):
            try:
                return float(item.get("total_remain"))
            except (TypeError, ValueError):
                return None
        return None

    def refresh_credits_after_checkin(
        self,
        acc_id: str,
        state: str = "checked",
        before_remain: float | None = None,
        poll_attempts: int = 4,
        poll_interval: float = 0.35,
    ) -> None:
        """签到成功/已签到后立刻把新积分拉回缓存，缩短控制台余额刷新延迟。

        上游签到接口成功与积分入账偶尔有几百毫秒延迟：当有签到前的余额基准时，
        短暂轮询直到 total_remain 增加，再刷新整池余额缓存；若始终未增长则保持
        缓存失效，避免把旧余额又缓存 120 秒。state=already 时直接强制刷新一次。
        """
        if state not in ("checked", "already"):
            return
        with self._lock:
            acc = self._find(acc_id)
        if acc is None:
            return
        # 先清掉签到前缓存（checkin 内部 _record_checkin 已清过一次，这里保证幂等）
        self.invalidate_credits(acc_id)
        if acc.client is None:
            return
        if state == "checked":
            if before_remain is None:
                # 没有基准余额时稍等入账，再以第一次成功结果为准
                time.sleep(min(max(poll_interval, 0.0), 0.35))
                settled = True
            else:
                settled = False
                for i in range(max(1, poll_attempts)):
                    if i:
                        time.sleep(max(0.0, poll_interval))
                    try:
                        res = fetch_credits_for_client(acc.client, self.realm)
                    except Exception:
                        continue
                    if not isinstance(res, dict) or not res.get("available"):
                        continue
                    try:
                        remain = float(res.get("total_remain") or 0)
                    except (TypeError, ValueError):
                        continue
                    if remain > before_remain + 1e-6:
                        settled = True
                        break
                if not settled:
                    # 仍未见入账：不要缓存旧值，保留失效状态供下一次请求重试
                    self.invalidate_credits(acc_id)
                    return
        # 刷新整池缓存（包含所有账号，保证 /api/credits 能命中完整新鲜快照）
        try:
            self.fetch_all_credits(refresh=True)
        except Exception:
            self.invalidate_credits(acc_id)

    def invalidate_credits(self, acc_id: str | None = None) -> None:
        """清空余额缓存；签到成功/账号变更后调用，避免控制台继续显示旧余额。"""
        with self._credits_lock:
            self._credits_generation += 1
            if acc_id is None:
                self._credits_cache = {}
                self._credits_fetched_at = 0.0
            else:
                self._credits_cache.pop(acc_id, None)
                self._credits_fetched_at = 0.0

    def checkin_all(self, trigger: str = "manual") -> list[dict[str, Any]]:
        with self._lock:
            ids = [a.id for a in self.accounts if a.enabled]
        results = []
        for i, acc_id in enumerate(ids):
            if i:
                time.sleep(0.3)  # 账号间轻微错峰，避免同秒打上游
            results.append(self.checkin(acc_id, trigger=trigger))
        return results

    def checkin_status(self) -> dict[str, Any]:
        with self._lock:
            self._reset_all_usage()
            accounts = [{
                "id": a.id,
                "label": a.label or self._session_info(a).get("nickname") or a.id,
                "enabled": a.enabled,
                "last_checkin": a.last_checkin,
                "last_checkin_result": a.last_checkin_result,
                "last_checkin_detail": a.last_checkin_detail,
                "checked_today": self._checked_today(a),
            } for a in self.accounts]
            return {
                "enabled": bool(self.settings.get("checkin_enabled", True)),
                "hours": list(self.settings.get("checkin_hours") or [9, 21]),
                "scheduler_running": bool(self._scheduler_thread and self._scheduler_thread.is_alive()),
                "last_run": self._last_scheduler_run,
                "last_summary": self._last_scheduler_summary or [],
                "accounts": accounts,
                # 保活状态：让控制台能显示「保活开关 + 是否在跑」。
                "keepalive_enabled": bool(self.settings.get("keepalive_enabled", True)),
                "keepalive_running": bool(self._scheduler_thread and self._scheduler_thread.is_alive()),
                "keepalive_last_run": self._last_keepalive_run,
                "keepalive_summary": self._last_keepalive_summary or [],
            }

    # ------------------------------------------------------------------ 自动签到调度

    def start_scheduler(self, poll_interval: float = 30.0) -> threading.Thread | None:
        if not self.persist:
            return None
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return self._scheduler_thread
        self._stop_event.clear()
        t = threading.Thread(target=self._scheduler_loop, args=(poll_interval,),
                             daemon=True, name=f"wb-checkin-{self.realm}")
        t.start()
        self._scheduler_thread = t
        return t

    def stop_scheduler(self) -> None:
        self._stop_event.set()

    def _scheduler_loop(self, poll_interval: float) -> None:
        while not self._stop_event.wait(poll_interval):
            try:
                self._maybe_auto_checkin()
            except Exception:
                pass
            try:
                self._maybe_keepalive()
            except Exception:
                pass

    # ------------------------------------------------------------------ 保活调度

    def _maybe_keepalive(self) -> None:
        """保活：定期把「快到期 / 太久没刷新」的账号的 token 轮换一次。

        ## 为什么必须有这一步

        上游的 refreshToken 是**一次性**的：每次 refresh 成功都会轮换出新的
        RT，旧的立即作废。也就是说 —— **长期不刷新，RT 会自行过期或被上游
        作废，届时账号只能人工重新登录**。这不是「token 过期了自动刷新一下」
        能覆盖的场景：accessToken 还能用 28 天，但 RT 可能已经死了。

        社区实现（workbuddy-manager 的 patch 0058 keepalive）给出的三条规则：

          * AT 剩余有效期 < 72 小时 → 刷新（临近到期的号每天最多刷一次，
            减少无谓的 token 轮换与上游限流/风控暴露）；
          * auth 文件超过 14 天没被写过 → **强制刷新**（AT 还剩 59 天也要刷，
            因为「旧『每天全刷』顺带完成的轮换不能丢」）；
          * expiresAt 未知（到期信息缺失）的存量号 → 24 小时兜底一次
            （否则每轮都刷，闸门失效）。

        ## 频率

        保活不是无条件轮询。绝大多数轮次应当**零请求**（keepalive_due 返回
        False），只有真正该轮换时才发一次 refresh —— 否则保活本身会变成
        持续暴露在风控下的流量。
        """
        if not self.settings.get("keepalive_enabled", True):
            return
        with self._lock:
            candidates = [a for a in self.accounts
                          if a.enabled and a.client is not None and not a.needs_reauth]
        summary: list[dict[str, Any]] = []
        for acc in candidates:
            client = acc.client
            due = getattr(client, "keepalive_due", None)
            if not callable(due):
                continue
            try:
                if not due():
                    continue
            except Exception:
                continue
            refresh = getattr(client, "refresh", None)
            if not callable(refresh):
                continue
            entry: dict[str, Any] = {
                "id": acc.id,
                "label": acc.label or acc.id,
                "realm": self.realm,
                "ok": False,
                "detail": "",
            }
            try:
                ok = bool(refresh())
            except Exception as exc:
                text = str(exc)
                entry["detail"] = text[:160]
                # refresh 被拒（12153 / invalid_grant / revoked）= RT 已被上游
                # 作废，和上游 401 是同一类「凭证真死」。走同一套连续计数，
                # 单次只计数不杀号。
                if is_session_revoked(text):
                    dead = self.note_session_revoked(acc.id, text)
                    entry["detail"] = revoked_session_message(text)
                    entry["needs_reauth"] = bool(dead)
                else:
                    self.mark_error(acc.id, f"保活刷新失败: {text[:160]}")
                summary.append(entry)
                continue
            if ok:
                self.note_success(acc.id)
                entry["ok"] = True
                entry["detail"] = "已刷新"
                diagnostic("keepalive_refreshed", account_id=acc.id, realm=self.realm)
            else:
                self.mark_error(acc.id, "保活刷新未成功")
                entry["detail"] = "刷新未成功"
            summary.append(entry)
        self._last_keepalive_run = _now_iso()
        self._last_keepalive_summary = summary

    def _maybe_auto_checkin(self) -> None:
        if not self.settings.get("checkin_enabled", True):
            return
        lt = time.localtime()
        try:
            hours = [int(h) for h in (self.settings.get("checkin_hours") or [])]
        except (TypeError, ValueError):
            hours = []
        if lt.tm_hour not in hours:
            return
        today = time.strftime("%Y-%m-%d", lt)
        with self._lock:
            pending = []
            for acc in self.accounts:
                if not acc.enabled or self._checked_today(acc):
                    continue
                key = (today, lt.tm_hour, acc.id)
                if key in self._auto_attempted:
                    continue
                pending.append((acc.id, key))
        if not pending:
            return
        results = []
        for acc_id, key in pending:
            self._auto_attempted.add(key)
            res = self.checkin(acc_id, trigger="scheduler")
            # 上游同款：定时签到遇到瞬时错误（DNS/断连/超时/429/请求处理中）
            # 退避 5~10 秒后重试一次，避免一次网络抖动直接丢掉当天 100 积分。
            if self._is_transient_checkin_result(res):
                time.sleep(random.uniform(5.0, 10.0))
                res = self.checkin(acc_id, trigger="scheduler")
            results.append(res)
        with self._lock:
            self._last_scheduler_run = _now_iso()
            self._last_scheduler_summary = [
                {
                    "account_id": r.get("account_id"),
                    "ok": r.get("ok"),
                    "state": r.get("state"),
                    "msg": r.get("msg") or r.get("error") or "",
                    "at": _now_iso(),
                }
                for r in results
            ]

    # ------------------------------------------------------------------ 每个账号余额

    def fetch_all_credits(self, *, refresh: bool = False, ttl: float = 120.0) -> dict[str, Any]:
        """并发拉取所有账号余额；结果缓存 ttl 秒，refresh=True 强制刷新。

        网络请求不持有 `_credits_lock`（否则拉取期间所有读缓存的请求都会被
        阻塞）；用独立的 `_credits_fetch_lock` 串行化刷新，并用 generation
        防止「刷新开始后签到成功清缓存」被旧结果写回。
        """
        with self._credits_fetch_lock:
            now = time.time()
            with self._credits_lock:
                if (not refresh and self._credits_cache
                        and (now - self._credits_fetched_at) < ttl):
                    return {
                        "realm": self.realm,
                        "credits": {k: dict(v) for k, v in self._credits_cache.items()},
                        "fetched_at": int(self._credits_fetched_at),
                        "cached": True,
                    }
                generation = self._credits_generation
            with self._lock:
                items = list(self.accounts)
            results: dict[str, dict[str, Any]] = {}
            futures = {}
            with ThreadPoolExecutor(max_workers=min(4, max(1, len(items)))) as ex:
                for acc in items:
                    aid = acc.id
                    if acc.client is None:
                        results[aid] = {"available": False, "status": "unavailable",
                                        "error": "客户端未加载", "fetched_at": int(now)}
                        continue
                    try:
                        self._ensure_client_auth(acc)
                    except Exception as exc:
                        results[aid] = {"available": False, "status": "unavailable",
                                        "error": f"auth_failed: {exc}"[:200],
                                        "fetched_at": int(now)}
                        continue
                    futures[ex.submit(fetch_credits_for_client, acc.client, self.realm)] = aid
                for fut, aid in futures.items():
                    try:
                        results[aid] = fut.result()
                    except Exception as exc:
                        results[aid] = {"available": False, "status": "unavailable",
                                        "error": f"{type(exc).__name__}: {exc}"[:200],
                                        "fetched_at": int(time.time())}
            fetched_at = time.time()
            with self._credits_lock:
                if self._credits_generation == generation:
                    self._credits_cache = results
                    self._credits_fetched_at = fetched_at
                else:
                    # 拉取过程中发生过缓存失效（例如签到成功），不把旧余额写回缓存
                    self._credits_fetched_at = 0.0
            return {
                "realm": self.realm,
                "credits": {k: dict(v) for k, v in results.items()},
                "fetched_at": int(fetched_at),
                "cached": False,
            }

    # ------------------------------------------------------------------ 汇总

    def overview(self) -> dict[str, Any]:
        with self._lock:
            self._reset_all_usage()
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.enabled)
            blocked = sum(1 for a in self.accounts if a.enabled and self.blocked_reason(a))
            cooling = sum(1 for a in self.accounts
                          if a.enabled and a.cooldown_until > time.time())
            available = sum(1 for a in self.accounts
                            if a.enabled and a.client is not None and not self.blocked_reason(a))
            tokens = sum(a.usage_tokens_today for a in self.accounts)
            requests = sum(a.usage_requests_today for a in self.accounts)
            checked = sum(1 for a in self.accounts if self._checked_today(a))
            return {
                "realm": self.realm,
                "realm_label": self.cfg["label"],
                "realm_short": self.cfg["short"],
                "endpoint": self.cfg["endpoint"],
                "billing_base": self.cfg["billing_base"],
                "accounts_total": total,
                "accounts_enabled": enabled,
                "accounts_available": available,
                "accounts_blocked": blocked,
                "accounts_cooling": cooling,
                "usage_today": {"date": _today(), "tokens": tokens, "requests": requests},
                "checkin": {
                    "enabled": bool(self.settings.get("checkin_enabled", True)),
                    "hours": list(self.settings.get("checkin_hours") or [9, 21]),
                    "checked_today": checked,
                    "total": total,
                },
            }


def _session_label(client: Any) -> str:
    session = getattr(client, "session", None) or {}
    profile = session.get("account") or {}
    return str(profile.get("nickname") or profile.get("uid") or "").strip()