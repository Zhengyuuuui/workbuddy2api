#!/usr/bin/env python3
"""Minimal CodeBuddy external-link-v2 client demo.

The protocol is extracted from Tencent Cloud CodeBuddy's VSIX.  This demo
uses only the Python standard library and stores the session locally with
0600 permissions.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import uuid
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Iterator

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from session_sync import (  # noqa: E402
    adopt_newer_tokens_from_disk,
    refresh_single_flight,
    session_file_lock,
)


class CodeBuddyError(RuntimeError):
    pass


NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 官方 CodeBuddy 桌面端的真实 UA（服务端会校验 UA 里的版本号）。
OFFICIAL_UA = "CodeBuddyIDE/4.12.0 CodeBuddy/4.12.0"

# 登录 / 刷新接口用的 UA：官方客户端在这两类接口上用单段 CodeBuddy/<ver>。
AUTH_UA = "CodeBuddy/1.0.0"


class CodeBuddyClient:
    def __init__(
        self,
        endpoint: str = "https://copilot.tencent.com",
        platform: str = "VSCode",
        session_file: pathlib.Path | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.platform = platform
        self.prefix = "/plugin"
        self.session_file = session_file or pathlib.Path.home() / ".codebuddy-session.json"
        self.session: dict[str, Any] = self._load_session()

    def _load_session(self) -> dict[str, Any]:
        try:
            return json.loads(self.session_file.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise CodeBuddyError(f"无法读取 session 文件: {self.session_file}: {exc}") from exc

    def _save_session(self, session: dict[str, Any]) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：先写同目录临时文件再 os.replace，避免进程并发/异常退出时
        # 留下截断的 session JSON 导致登录态丢失。
        #
        # 外层再套一把跨进程文件锁：这个 session 文件的写者不止一个
        # （本进程、号池里的另一个 client、另一个网关进程、甚至手动跑的
        # demo）。原子替换只保证「文件不会写坏」，不保证「更新不会丢」——
        # 两个写者各自拿着旧快照做「读—改—写」时，后写者会用旧 token
        # 覆盖刚换新的那份，把账号直接作废（详见 session_sync 模块说明）。
        with session_file_lock(self.session_file):
            tmp = self.session_file.with_name(
                f".{self.session_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            fd = os.open(tmp, flags, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(session, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, self.session_file)
                try:
                    os.chmod(self.session_file, 0o600)
                except OSError:
                    pass
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
        self.session = session

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        # CodeBuddy responses observed in the extension use {data: {data: ...}}.
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            nested = payload["data"]
            if "data" in nested:
                return nested["data"]
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout: float = 30,
    ) -> Any:
        request_headers = {
            "User-Agent": AUTH_UA,
            # 官方客户端风控闸门头：所有 API 请求必带。缺失时这次请求在
            # 上游侧就是「形态不像官方客户端」的流量。
            "X-CodeBuddy-Request": "1",
            "Accept-Language": "zh-CN",
            "Accept": "application/json",
        }
        request_headers.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            urllib.parse.urljoin(self.endpoint + "/", path.lstrip("/")),
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            # 使用无代理 opener，避免系统代理（如 mitmproxy）影响本服务
            with NO_PROXY_OPENER.open(request, timeout=timeout) as response:
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise CodeBuddyError(f"HTTP {exc.code} {path}: {detail[:1000]}") from exc
        except urllib.error.URLError as exc:
            raise CodeBuddyError(f"请求失败 {path}: {exc.reason}") from exc
        if "json" not in content_type and not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise CodeBuddyError(f"{path} 返回的不是 JSON: {raw[:300]!r}") from exc

    def auth_headers(self, *, access: bool = True, refresh: bool = False) -> dict[str, str]:
        account = self.session.get("account") or {}
        auth = self.session.get("auth") or {}
        headers: dict[str, str] = {}
        if account.get("uid"):
            headers["X-User-Id"] = str(account["uid"])
        if access and auth.get("accessToken"):
            headers["Authorization"] = f"Bearer {auth['accessToken']}"
        if refresh and auth.get("refreshToken"):
            headers["X-Refresh-Token"] = str(auth["refreshToken"])
        if account.get("enterpriseId"):
            headers["X-Enterprise-Id"] = str(account["enterpriseId"])
            headers["X-Tenant-Id"] = str(account["enterpriseId"])
        if auth.get("domain"):
            # The extension calls this the domain header.  The server accepts
            # X-Domain for the plugin protocol.
            headers["X-Domain"] = str(auth["domain"])
        # ⚠️ 这里**不**注入 X-Machine-ID / X-Session-ID：
        # 核对官方客户端实现，chat 链路根本不发 X-Machine-ID；而官方
        # X-Session-ID 是**会话级**的（每次会话新生成），不是账号级常量。
        # 放在这里会让所有请求共用一个账号级 session id —— 反而制造出
        # 可被关联的异常。chat 侧的会话级 X-Session-ID 由代理层按会话注入，
        # billing 侧的账号级设备身份见 account_pool.billing_device_headers。
        return headers

    def login(self, *, open_browser: bool = True, timeout: int = 300) -> None:
        no_auth = {
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        }
        state_payload = self._unwrap(
            self._request(
                "POST",
                f"/v2{self.prefix}/auth/state?platform={urllib.parse.quote(self.platform)}",
                headers=no_auth,
                body={},
            )
        )
        if not isinstance(state_payload, dict) or not state_payload.get("authUrl"):
            raise CodeBuddyError(f"登录状态响应缺少 authUrl: {state_payload!r}")
        auth_url = str(state_payload["authUrl"])
        state = state_payload.get("state")
        if not state:
            raise CodeBuddyError("登录状态响应缺少 state")
        print(f"请在浏览器中完成登录：\n{auth_url}")
        if open_browser:
            webbrowser.open(auth_url)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(1)
            try:
                token = self._unwrap(
                    self._request(
                        "GET",
                        f"/v2{self.prefix}/auth/token?state={urllib.parse.quote(str(state))}",
                        headers=no_auth,
                    )
                )
            except CodeBuddyError:
                continue
            if isinstance(token, dict) and token.get("accessToken"):
                account = self._unwrap(
                    self._request(
                        "GET",
                        f"/v2{self.prefix}/login/account?state={urllib.parse.quote(str(state))}",
                        headers={
                            # The extension sends the bearer token here, but
                            # only suppresses user/enterprise/department
                            # headers; X-No-Authorization is not combined
                            # with Authorization on this request.
                            "X-No-User-Id": "true",
                            "X-No-Enterprise-Id": "true",
                            "X-No-Department-Info": "true",
                            **self._token_headers(token),
                        },
                    )
                )
                if not isinstance(account, dict):
                    raise CodeBuddyError(f"登录账户响应格式异常: {account!r}")
                self._save_session({"auth": token, "account": account})
                print(f"登录成功，用户: {account.get('nickname') or account.get('uid', '<unknown>')}")
                return
        raise CodeBuddyError("登录超时")

    @staticmethod
    def _token_headers(token: dict[str, Any]) -> dict[str, str]:
        headers: dict[str, str] = {}
        if token.get("accessToken"):
            headers["Authorization"] = f"Bearer {token['accessToken']}"
        if token.get("domain"):
            headers["X-Domain"] = str(token["domain"])
        return headers

    def refresh(self) -> bool:
        """用 refreshToken 换新 accessToken。

        ## 为什么要这么绕

        上游的 refreshToken 是**一次性**的：每次 refresh 成功都会轮换出新的
        RT，旧的立即作废。于是有一条极凶险的规则：

            同一个账号的 RT 被用掉两次 → 第二次必然撞 12153
            （invalid_grant: refresh token revoked）→ 整条 RT 链作废
            → 该账号从此恒 401，只能人工重新登录。

        所以 refresh 必须做到：
          1. **同账号串行**（进程内按 uid 加锁）——并发 refresh 会把同一个
             RT 送上游两次；
          2. **跨进程兜底**——失败若是「会话已死」（12153），先回读磁盘
             session 文件：若磁盘上的 RT 与内存快照不同，说明另一个进程
             已经刷新并写回了，**磁盘那份才是有效的**，采纳它重试一次；
          3. **写回加文件锁**——避免两个写者用旧快照互相覆盖。

        这三条对应社区实现 workbuddy-manager 的 patch 0073。
        """
        account = self.session.get("account") or {}
        uid = str(account.get("uid") or "").strip()
        # uid 缺失时退化为按 session 文件去重（仍保证同一份凭证串行）。
        lock_key = uid or str(self.session_file)
        with refresh_single_flight(lock_key):
            return self._refresh_locked()

    def _refresh_locked(self) -> bool:
        auth = self.session.get("auth") or {}
        refresh_token = auth.get("refreshToken")
        if not refresh_token:
            return False
        try:
            payload = self._unwrap(
                self._request(
                    "POST",
                    f"/v2{self.prefix}/auth/token/refresh",
                    headers={
                        **self.auth_headers(access=False, refresh=True),
                        "X-Auth-Refresh-Source": "plugin",
                    },
                    body={},
                )
            )
        except CodeBuddyError as exc:
            # 失败时先问一句「磁盘上是不是已经有别人换好的 token 了」。
            if not self._adopt_disk_tokens_if_newer(exc):
                raise
            # 磁盘上的 RT 才是有效的（内存这份已被别的进程轮换作废），
            # 用它**再试一次**。注意这里只试一次 —— 再多试就是把同一个
            # RT 反复送上游，正是把账号作废的原因。
            payload = self._unwrap(
                self._request(
                    "POST",
                    f"/v2{self.prefix}/auth/token/refresh",
                    headers={
                        **self.auth_headers(access=False, refresh=True),
                        "X-Auth-Refresh-Source": "plugin",
                    },
                    body={},
                )
            )
        if not isinstance(payload, dict) or not payload.get("accessToken"):
            return False
        # ⚠️ 这里要**重新读** auth：上面可能已采纳了磁盘上的新 token（内存里
        # 那份 RT 已被轮换作废）。用旧快照合并会把作废的 RT 写回磁盘。
        auth = self.session.get("auth") or {}
        # 刷新响应可能不返回 refreshToken/domain，不能整体替换丢掉旧字段；
        # 若响应没有 expiresAt 则移除旧值，交给 JWT exp 判断真实过期时间。
        merged = {**auth, **payload}
        if not payload.get("expiresAt"):
            merged.pop("expiresAt", None)
        # 落盘元数据：官方 IDE 的 auth JSON 里有这几个字段，我们此前没有，
        # 导致「无法判断 RT 是否该轮换、无法显示有效期」。
        now_ms = int(time.time() * 1000)
        merged["lastRefreshTime"] = now_ms
        expires_in = payload.get("expiresIn")
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            merged["expiresAt"] = now_ms + int(expires_in) * 1000
        elif self._token_exp_ms(merged.get("accessToken")):
            merged["expiresAt"] = self._token_exp_ms(merged.get("accessToken"))
        self._save_session({**self.session, "auth": merged})
        return True

    def _adopt_disk_tokens_if_newer(self, exc: Exception) -> bool:
        """refresh 失败后回读磁盘 session，若磁盘 token 更新就采纳它。

        返回 True 表示「已采纳磁盘上的 token，可以重试」。
        """
        text = str(exc)
        if not ("12153" in text or "invalid_grant" in text or "revoked" in text):
            return False
        disk = adopt_newer_tokens_from_disk(self.session_file, self.session)
        if disk is None:
            return False
        # 采纳磁盘版本（另一进程已刷新写回，内存这份的 RT 已作废）。
        # 用合并而非整体替换：保留 session 文件里 auth/account 之外的顶层字段。
        self.session = {**self.session, **disk}
        return True

    @staticmethod
    def _token_exp_ms(token: Any) -> int:
        """从 JWT 的 exp claim 解析过期时间（epoch 毫秒），解析不出返回 0。

        上游 /auth/token/refresh 的响应**不返回 expiresAt 字段**（只有 expiresIn
        这类相对值），所以不能依赖它来判断过期。JWT 自带 exp，是最可靠的来源。
        """
        if not isinstance(token, str):
            return 0
        parts = token.split(".")
        if len(parts) != 3:
            return 0
        try:
            payload = parts[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            exp = claims.get("exp")
            return int(exp * 1000) if isinstance(exp, (int, float)) else 0
        except (ValueError, TypeError, KeyError):
            return 0

    def ensure_authenticated(self, *, open_browser: bool = True) -> None:
        auth = self.session.get("auth") or {}
        now_ms = int(time.time() * 1000)
        expires_at = int(auth.get("expiresAt") or 0)
        # ⚠️ 上游刷新响应不含 expiresAt，绝不能因为「字段缺失」就认为永不过期——
        # 那会导致 token 过期后仍继续使用，被网关（APISIX/openresty）以 401
        # Authorization Required 拒绝，且现象是「突然全部不可用」。
        # 兜底从 JWT 的 exp claim 解析真实过期时间。
        if not expires_at:
            expires_at = self._token_exp_ms(auth.get("accessToken"))
        if auth.get("accessToken") and expires_at > now_ms + 60_000:
            return
        if self.refresh():
            print("access token 已刷新")
            return
        self.login(open_browser=open_browser)

    # ------------------------------------------------------------------ 保活

    # 保活刷新窗口：AT 剩余有效期小于该值才需要主动轮换。
    # 取 72 小时（社区实现 keepaliveRefreshWindow 同值）：临近到期的号每天
    # 最多刷一次，减少无谓的 token 轮换与上游限流/风控暴露。
    KEEPALIVE_WINDOW_MS = 72 * 3600 * 1000

    # 保活最长间隔：即使 AT 还很久，也至少每 14 天刷新一次。
    #
    # 为什么必须留这条：refreshToken 是**一次性**的 —— 每次 refresh 都会轮换
    # 出新的 RT，旧的作废。若长期不刷新，RT 会在无人察觉的情况下自行过期
    # / 被上游作废，届时账号只能人工重新登录。这正是「随机掉登录」的另一半
    # 原因（另一半是并发 refresh 撞 12153）。
    KEEPALIVE_MAX_AGE_MS = 14 * 24 * 3600 * 1000

    # 到期未知（expiresAt 缺失且 JWT 解析不出）的存量号兜底间隔。
    KEEPALIVE_UNKNOWN_GAP_MS = 24 * 3600 * 1000

    def keepalive_due(self, *, now_ms: int | None = None) -> bool:
        """判断这个账号现在是否需要做一次保活刷新。

        返回 False 表示「不需要发请求」——保活不是无条件轮询，绝大多数轮次
        应该零请求，否则反而增加风控暴露面。
        """
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        auth = self.session.get("auth") or {}
        if not auth.get("refreshToken"):
            return False
        # 条件一：AT 剩余有效期不足窗口 → 需要轮换
        expires_at = int(auth.get("expiresAt") or 0) or self._token_exp_ms(auth.get("accessToken"))
        if expires_at:
            if expires_at <= now_ms:
                return True
            if (expires_at - now_ms) <= self.KEEPALIVE_WINDOW_MS:
                return True
        else:
            # 条件二：到期未知 → 按兜底间隔判断（否则每轮都会刷，闸门失效）
            last = int(auth.get("lastRefreshTime") or 0)
            if not last:
                last = self._session_file_mtime_ms()
            if last and (now_ms - last) > self.KEEPALIVE_UNKNOWN_GAP_MS:
                return True
            return False
        # 条件三：auth 文件很久没被写过 → RT 可能已自行过期，强制轮换
        last_write = self._session_file_mtime_ms()
        if last_write and (now_ms - last_write) > self.KEEPALIVE_MAX_AGE_MS:
            return True
        return False

    def _session_file_mtime_ms(self) -> int:
        """session 文件的最后写入时间（epoch 毫秒），读不到返回 0。"""
        try:
            return int(self.session_file.stat().st_mtime * 1000)
        except OSError:
            return 0

    def keepalive_refresh(self) -> bool:
        """做一次保活刷新。返回是否真的换了新 token。"""
        try:
            return self.refresh()
        except CodeBuddyError:
            return False

    def stream_chat(
        self,
        prompt: str,
        *,
        model: str = "default",
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> Iterator[str]:
        self.ensure_authenticated()
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        request = urllib.request.Request(
            f"{self.endpoint}/v2/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                **self.auth_headers(),
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            method="POST",
        )
        try:
            # 使用无代理 opener，避免系统代理（如 mitmproxy）影响本服务
            response = NO_PROXY_OPENER.open(request, timeout=180)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code == 401 and self.refresh():
                yield from self.stream_chat(
                    prompt, model=model, temperature=temperature, max_tokens=max_tokens
                )
                return
            raise CodeBuddyError(f"聊天请求 HTTP {exc.code}: {detail[:1000]}") from exc
        with response:
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                for choice in chunk.get("choices", []):
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if content:
                        yield str(content)


def main() -> int:
    parser = argparse.ArgumentParser(description="CodeBuddy login/refresh/chat demo")
    parser.add_argument("prompt", nargs="?", help="要发送的问题")
    parser.add_argument("--endpoint", default=os.getenv("CODEBUDDY_ENDPOINT", "https://copilot.tencent.com"))
    parser.add_argument("--model", default=os.getenv("CODEBUDDY_MODEL", "default"))
    parser.add_argument("--session-file", type=pathlib.Path)
    parser.add_argument("--no-browser", action="store_true", help="只打印登录 URL，不自动打开浏览器")
    parser.add_argument("--login", action="store_true", help="强制重新登录")
    args = parser.parse_args()
    client = CodeBuddyClient(args.endpoint, session_file=args.session_file)
    try:
        if args.login:
            client.login(open_browser=not args.no_browser)
        prompt = args.prompt or input("Prompt: ")
        for text in client.stream_chat(prompt, model=args.model):
            print(text, end="", flush=True)
        print()
        return 0
    except (CodeBuddyError, KeyboardInterrupt) as exc:
        print(f"\n错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
