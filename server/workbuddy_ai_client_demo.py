#!/usr/bin/env python3
"""Minimal WorkBuddy AI (overseas) external-link-v2 client demo.

The protocol is identical to Tencent Cloud CodeBuddy's external-link-v2
(cli-external-link).  This is a copy of codebuddy_client_demo.py pointed at the
overseas WorkBuddy AI backend.

Runtime backend endpoint for the overseas build is resolved via `/v3/config`
and lands on https://www.codebuddy.ai (see externalDomain in product.json).
Also exposes the SMH session host and the model API host for reference.

This demo uses only the Python standard library and stores the session locally
with 0600 permissions.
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
import ssl
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Iterator

try:
    import certifi
    _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL_CONTEXT = ssl.create_default_context()

# Overseas WorkBuddy AI runtime values (from app.asar cli/product.json + /v3/config)
PROD_ENDPOINT = "https://www.codebuddy.ai"
PROD_ENDPOINT_ALIAS = "https://www.workbuddy.ai"
STAGING_ENDPOINT = "https://staging-codebuddy.tencent.com"
SMH_HOST_OVERSEAS = "https://smh38ewydmp37j7v.ap-singapore.api.tencentsmh.com"
MODEL_API_HOST = "https://api.lkeap.cloud.tencent.com"
AUTH_PLATFORM = "workbuddy-ai"  # product.json authentication.attributes.platform

# 官方 WorkBuddy AI 客户端指纹 UA（2026-10-09 本机 WorkBuddyAI.exe 5.7.6 抓包，
# 见 wb/capture/chat2_dump.jsonl）。服务端 /v3/config 会校验 UA 中的 coding
# copilot 版本号（"check ua, get coding copilot version error"），必须带真实版本。
INTL_IDE_VERSION = "5.7.6"
INTL_CLI_VERSION = "2.156.0"
WORKBUDDY_AI_UA = (
    f"workbuddy-ai/{INTL_IDE_VERSION} workbuddy-ai/{INTL_IDE_VERSION} CLI/{INTL_CLI_VERSION}"
)


class WorkBuddyAIError(RuntimeError):
    pass


class WorkBuddyAIClient:
    def __init__(
        self,
        endpoint: str = PROD_ENDPOINT,
        platform: str = AUTH_PLATFORM,
        session_file: pathlib.Path | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.platform = platform
        self.prefix = "/plugin"
        self.session_file = session_file or pathlib.Path.home() / ".workbuddy-ai-session.json"
        self.session: dict[str, Any] = self._load_session()

    def _load_session(self) -> dict[str, Any]:
        try:
            return json.loads(self.session_file.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkBuddyAIError(f"无法读取 session 文件: {self.session_file}: {exc}") from exc

    def _save_session(self, session: dict[str, Any]) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：先写同目录临时文件再 os.replace，避免进程并发/异常退出时
        # 留下截断的 session JSON 导致登录态丢失。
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
        request_headers = {"User-Agent": WORKBUDDY_AI_UA}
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
            with urllib.request.urlopen(request, timeout=timeout, context=_SSL_CONTEXT) as response:
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise WorkBuddyAIError(f"HTTP {exc.code} {path}: {detail[:1000]}") from exc
        except urllib.error.URLError as exc:
            raise WorkBuddyAIError(f"请求失败 {path}: {exc.reason}") from exc
        if "json" not in content_type and not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise WorkBuddyAIError(f"{path} 返回的不是 JSON: {raw[:300]!r}") from exc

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
            headers["X-Domain"] = str(auth["domain"])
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
            raise WorkBuddyAIError(f"登录状态响应缺少 authUrl: {state_payload!r}")
        auth_url = str(state_payload["authUrl"])
        state = state_payload.get("state")
        if not state:
            raise WorkBuddyAIError("登录状态响应缺少 state")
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
            except WorkBuddyAIError:
                continue
            if isinstance(token, dict) and token.get("accessToken"):
                account = self._unwrap(
                    self._request(
                        "GET",
                        f"/v2{self.prefix}/login/account?state={urllib.parse.quote(str(state))}",
                        headers={
                            "X-No-User-Id": "true",
                            "X-No-Enterprise-Id": "true",
                            "X-No-Department-Info": "true",
                            **self._token_headers(token),
                        },
                    )
                )
                if not isinstance(account, dict):
                    raise WorkBuddyAIError(f"登录账户响应格式异常: {account!r}")
                self._save_session({"auth": token, "account": account})
                print(f"登录成功，用户: {account.get('nickname') or account.get('uid', '<unknown>')}")
                return
        raise WorkBuddyAIError("登录超时")

    @staticmethod
    def _token_headers(token: dict[str, Any]) -> dict[str, str]:
        headers: dict[str, str] = {}
        if token.get("accessToken"):
            headers["Authorization"] = f"Bearer {token['accessToken']}"
        if token.get("domain"):
            headers["X-Domain"] = str(token["domain"])
        return headers

    def refresh(self) -> bool:
        auth = self.session.get("auth") or {}
        refresh_token = auth.get("refreshToken")
        if not refresh_token:
            return False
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
        # 刷新响应可能不返回 refreshToken/domain，不能整体替换丢掉旧字段；
        # 若响应没有 expiresAt 则移除旧值，交给 JWT exp 判断真实过期时间。
        merged = {**auth, **payload}
        if not payload.get("expiresAt"):
            merged.pop("expiresAt", None)
        self._save_session({**self.session, "auth": merged})
        return True

    @staticmethod
    def _token_exp_ms(token: Any) -> int:
        """从 JWT 的 exp claim 解析过期时间（epoch 毫秒），解析不出返回 0。

        上游刷新响应不返回 expiresAt 字段，不能因「字段缺失」就认为永不过期。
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
        # 那会导致 token 过期后仍继续使用，被网关以 401 拒绝，且现象是
        # 「突然全部不可用」。兜底从 JWT 的 exp claim 解析真实过期时间。
        if not expires_at:
            expires_at = self._token_exp_ms(auth.get("accessToken"))
        if auth.get("accessToken") and expires_at > now_ms + 60_000:
            return
        if self.refresh():
            print("access token 已刷新")
            return
        self.login(open_browser=open_browser)

    def fetch_cloud_config(self) -> dict[str, Any]:
        """拉取 /v3/config?repos= 云端产品配置（含 endpoint / models）。"""
        self.ensure_authenticated()
        # 上游会校验 IDE 指纹，缺失时返回 400 code 12403 check ua。
        headers = {
            "User-Agent": "CodeBuddyIDE/4.10.33259736",
            "X-Product": "SaaS",
            "X-IDE-Type": "VSCode",
            "X-IDE-Name": "VSCode",
            "X-IDE-Version": "1.70.2",
            "X-Product-Version": "4.10.33259736",
            **self.auth_headers(),
        }
        payload = self._request(
            "GET",
            "/v3/config?repos=",
            headers=headers,
            timeout=30,
        )
        return self._unwrap(payload) if isinstance(payload, dict) else payload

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
            "messages": [{"role": "system", "content": "You are a helpful assistant."},
                         {"role": "user", "content": prompt}],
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
            response = urllib.request.urlopen(request, timeout=180, context=_SSL_CONTEXT)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code == 401 and self.refresh():
                yield from self.stream_chat(
                    prompt, model=model, temperature=temperature, max_tokens=max_tokens
                )
                return
            raise WorkBuddyAIError(f"聊天请求 HTTP {exc.code}: {detail[:1000]}") from exc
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
    parser = argparse.ArgumentParser(description="WorkBuddy AI login/refresh/chat demo")
    parser.add_argument("prompt", nargs="?", help="要发送的问题")
    parser.add_argument("--endpoint", default=os.getenv("WORKBUDDY_AI_ENDPOINT", PROD_ENDPOINT))
    parser.add_argument("--staging", action="store_true", help="使用 staging endpoint")
    parser.add_argument("--model", default=os.getenv("WORKBUDDY_AI_MODEL", "default"))
    parser.add_argument("--session-file", type=pathlib.Path)
    parser.add_argument("--no-browser", action="store_true", help="只打印登录 URL，不自动打开浏览器")
    parser.add_argument("--login", action="store_true", help="强制重新登录")
    parser.add_argument("--config", action="store_true", help="拉取 /v3/config 云端配置")
    args = parser.parse_args()
    if args.staging:
        args.endpoint = STAGING_ENDPOINT
    client = WorkBuddyAIClient(args.endpoint, session_file=args.session_file)
    try:
        if args.config:
            config = client.fetch_cloud_config()
            ep = config.get("endpoint") or args.endpoint
            print(f"endpoint: {ep}")
            print(f"smhHost: {config.get('smhHost')}")
            print("models:")
            for m in config.get("models", []) or []:
                if isinstance(m, dict):
                    print("  ", m.get("id"), "|", m.get("name", ""))
            return 0
        if args.login:
            client.login(open_browser=not args.no_browser)
        prompt = args.prompt or input("Prompt: ")
        for text in client.stream_chat(prompt, model=args.model):
            print(text, end="", flush=True)
        print()
        return 0
    except (WorkBuddyAIError, KeyboardInterrupt) as exc:
        print(f"\n错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
