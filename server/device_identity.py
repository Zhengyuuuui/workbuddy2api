"""请求头里的设备 / 会话标识。

## 为什么要区分「账号级」和「会话级」

这个模块最初照搬社区实现，把 `X-Machine-ID` / `X-Session-ID` 都当**账号级**
设备指纹注入 chat 链路。核对官方 CodeBuddy 客户端的实现后发现那是错的：

  * 官方 chat 请求**根本不发 `X-Machine-ID`** —— 翻遍官方 IDE 的
    `genie` 扩展与 `codebuddyNativeChatWorker`，`X-Machine-ID` 只出现在
    与 chat 无关的另一条链路上（且拼写是 `MachineID`，无 `X-` 前缀）。
    往 chat 加一个官方不发的头 = 制造「形态不像官方客户端」的流量。
  * 官方 `X-Session-ID` 是**会话级**的：取自
    `clientInfoProvider.get().sessionId` 并**去掉连字符**，每次会话生成
    新值 —— 它和 `X-Conversation-ID` / `X-Conversation-Request-ID` /
    `X-Conversation-Message-ID` 是同一族请求级标识。

所以正确做法分两路：

  * **chat 链路**：只发官方的 `X-Session-ID`，且必须是**会话级**值
    （同一会话内保持一致，不同会话不同）—— 不能是账号级常量，
    否则一个账号的所有会话共用同一个 session id，反而更异常。
  * **billing 链路**（签到 / 积分 / trial）：官方客户端在这条链路上确实
    带账号级设备标识，社区实现也为此引入了 `deriveAccountStableID`
    （`sha256("wb2a:" + purpose + ":" + uid)` 前 18 字节 hex）。这里沿用
    社区的派生规则，让 billing 侧的设备身份**跨重启恒定、账号间互异**。

## 为什么 billing 侧要用账号级而不是随机值

随机 UUID 每次请求都变 —— 那恰恰是「设备指纹漂移」，比不带更糟。
随机值适合的是**请求级**标识（x-request-id / trace id），我们已经在用。
"""

from __future__ import annotations

import hashlib
import re

# 派生用的固定盐。与社区实现逐字一致：两边派生出的值必须相同，否则同一个
# 账号在「官方客户端」与「bridge」两条路上会被判成两台设备，反而制造出
# 可被关联的异常。
_SALT = "wb2a:"

# 派生结果长度：sha256 hex 的前 18 字节 = 36 字符。
_HEX_LEN = 36

# 官方 session id 是 uuid 去连字符的形式（32 位 hex）。
_SESSION_ID_RE = re.compile(r"[^0-9a-zA-Z]")


def derive_account_stable_id(uid: str | None, purpose: str) -> str:
    """按账号稳定派生一个设备 ID（billing 链路用）。

    uid 为空返回空串（匿名请求没有设备可言，上游也是这个语义）。
    """
    u = str(uid or "").strip()
    if not u:
        return ""
    digest = hashlib.sha256(f"{_SALT}{purpose}:{u}".encode()).hexdigest()
    return digest[:_HEX_LEN]


def billing_device_headers(uid: str | None) -> dict[str, str]:
    """billing 链路的账号级设备身份头。

    官方客户端在这条链路上带账号级设备标识；派生规则与社区实现一致，
    保证同一个账号在 chat 与 billing 两条路上呈现为**同一台设备**。
    """
    u = str(uid or "").strip()
    if not u:
        return {}
    return {
        "X-Machine-ID": derive_account_stable_id(u, "machine"),
        "X-Session-ID": derive_account_stable_id(u, "session"),
    }


def session_id_header_value(session_id: str | None) -> str:
    """把会话 id 规整成官方形态：去掉所有非字母数字字符。

    官方做法是 `sessionId.replace(/-/g, "")`（uuid 去连字符）。
    """
    raw = str(session_id or "").strip()
    if not raw:
        return ""
    return _SESSION_ID_RE.sub("", raw)
