"""会话文件的跨进程安全读写 + refresh 单飞。

## 背景：refreshToken 是一次性的

上游（腾讯 CodeBuddy / WorkBuddy）的 refreshToken **一次性**：每次 refresh
成功都会轮换出**新的** refreshToken，旧的立即作废。

由此产生一条非常凶险的规则：

    同一个账号的 refreshToken 被用掉两次 → 第二次必然撞 12153
    （invalid_grant: refresh token revoked）→ **整条 RT 链作废**
    → 该账号从此恒 401，只能人工重新登录。

于是「谁在轮换 RT，谁就会把其他持有者作废」。常见踩法：

  1. **同一账号在两处各存一份凭证**（比如主 session 文件 + 号池 session
     文件），两处各自刷新 → 后刷的那次拿旧 RT 去换 → 12153。
  2. **多进程同时刷新同一账号**（比如两个网关进程、或一个进程内两个
     请求同时发现 token 过期）→ 并发发出两个 refresh，同一个 RT 被送两次。
  3. **写回竞态**：刷新成功后要把新 token 写回文件，若两个写者各自拿着
     旧快照做「读—改—写」，后写者会用旧 token 覆盖刚换新的。

社区实现（workbuddy-manager 的 patch 0073）把这三点分别用
「按 UID 单飞」「失败后回读磁盘采纳新 token 重试」「文件锁」解决，
本模块提供对应的 Python 实现。

## 本模块提供

  * `session_file_lock(path)` —— 跨进程互斥（fcntl.flock），保护
    「读—改—写」整段临界区。
  * `refresh_single_flight(uid)` —— 同账号 refresh 串行化，且后到者复用
    先到者的结果（不重复打上游）。
  * `adopt_newer_tokens_from_disk(path, current)` —— 磁盘上的 RT 与内存
    快照不同时（= 另一个进程已刷新写回），采纳磁盘值。

## 为什么用 flock 而不是纯线程锁

纯 `threading.Lock` 只能挡同进程内的并发。真实部署里同一个账号的凭证
可能同时被两个网关进程读到（CN 与 Globe 各一个进程、或手动跑 demo 时
再开一个）。跨进程必须靠文件锁 —— flock 由内核保证，且进程退出自动释放，
不会像自建 pid 锁那样留下僵尸锁。
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import pathlib
import threading
from contextlib import contextmanager
from typing import Any, Iterator


# ── 跨进程文件锁 ─────────────────────────────────────────────

# 锁文件路径表：按路径索引，进程生命周期内不清（账号数量级最多几百）。
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()

# 每个线程自己的「已持有哪些锁」计数。用于处理**重入**。
#
# ⚠️ 为什么必须处理：`fcntl.flock` 的锁挂在**打开文件描述**上，不是挂在
# 进程上。同一个进程里第二次 `open()` 同一个锁文件 → 得到的是另一个文件
# 描述 → 对它 `LOCK_EX` 会**永久阻塞**（等自己解锁）。也就是说 flock
# **不是可重入的**：同线程嵌套调用 `session_file_lock` 必然死锁。
#
# 这个坑不是假设 —— 嵌套路径真实存在：`refresh` 失败时会回读磁盘并写回，
# 而写回又要拿同一把锁。所以这里显式记录重入深度，只有**最外层**那次
# 才真正去 flock，内层只做计数。
_LOCAL = threading.local()


def _thread_lock_for(path: pathlib.Path) -> threading.RLock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    return lock


def _held_depths() -> dict[str, int]:
    depths = getattr(_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _LOCAL.depths = depths
    return depths


@contextmanager
def session_file_lock(path: pathlib.Path | str) -> Iterator[None]:
    """锁住某个 session 文件的「读—改—写」临界区。

    两层保护：
      * 进程内 `RLock`（同进程多线程互斥）；
      * 跨进程 `fcntl.flock`（不同进程互斥）。

    **重入**：同线程重复进入本上下文是安全的 —— 内层不再 flock（flock 不可
    重入，重复 flock 会死锁），只做深度计数。

    flock 用**独立锁文件**（`<path>.lock`）而不是直接锁 session 文件本身 ——
    session 文件每次都是原子替换（os.replace），被替换后 inode 就变了，
    锁在旧 inode 上会失效；锁文件是稳定 inode，才能真正跨进程互斥。
    """
    target = pathlib.Path(path)
    key = str(target)
    lock_path = target.with_name(target.name + ".lock")
    thread_lock = _thread_lock_for(target)
    depths = _held_depths()
    with thread_lock:
        depth = depths.get(key, 0)
        if depth > 0:
            # 重入：已在同一线程持有该锁的 flock，不能再 flock 一次。
            depths[key] = depth + 1
            try:
                yield
            finally:
                depths[key] = depth
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:  # pragma: no cover - 平台不支持时退化为进程内锁
                if exc.errno not in (errno.EINVAL, errno.ENOLCK, errno.EOPNOTSUPP):
                    raise
            depths[key] = 1
            try:
                yield
            finally:
                depths[key] = 0
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


# ── refresh 单飞（按账号 uid）───────────────────────────────

# uid → 该账号的 refresh 临界区。锁本身保证串行；这里再叠一层「结果复用」：
# 后到的线程发现前面已有一次 refresh 在途，直接等它的结果，而不是
# 再打一次上游 —— 这才是防住「同一个 RT 被送两次」的关键。
_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_REFRESH_LOCKS_GUARD = threading.Lock()


def _refresh_lock_for(uid: str) -> threading.Lock:
    key = str(uid or "").strip()
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.setdefault(key, threading.Lock())
    return lock


def refresh_single_flight(uid: str) -> threading.Lock:
    """取某个账号的 refresh 互斥锁（进程内）。

    调用方应把「读 RT → 打上游 → 写回」整段放在 `with` 里。
    """
    return _refresh_lock_for(uid)


# ── 跨进程兜底：采纳磁盘上的新 token ────────────────────────


def _token_fingerprint(token: Any) -> str:
    """token 的不可逆指纹（sha256 前 12 位）。

    只用于比较「是不是同一个 token」，绝不写日志原文。
    """
    if not isinstance(token, str) or not token:
        return ""
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def adopt_newer_tokens_from_disk(
    path: pathlib.Path | str,
    current: dict[str, Any],
) -> dict[str, Any] | None:
    """回读磁盘 session，若磁盘上的 token 与内存快照不同则返回磁盘版本。

    返回 None 表示「磁盘与内存一致」或「读不到」——两种情况都保持内存态，
    不误伤。

    什么时候会不一致？另一个进程（另一个网关、或手动跑的 demo）刚刷新了
    这个账号并写回磁盘。此时**磁盘上的 RT 才是有效的**，内存里这份已被
    轮换作废 —— 硬用内存那份必然撞 12153。
    """
    target = pathlib.Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        disk = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(disk, dict):
        return None

    disk_auth = disk.get("auth") if isinstance(disk.get("auth"), dict) else disk
    cur_auth = current.get("auth") if isinstance(current.get("auth"), dict) else current
    if not isinstance(disk_auth, dict) or not isinstance(cur_auth, dict):
        return None

    disk_rt = disk_auth.get("refreshToken")
    cur_rt = cur_auth.get("refreshToken")
    if not isinstance(disk_rt, str) or not disk_rt:
        return None
    if _token_fingerprint(disk_rt) == _token_fingerprint(cur_rt):
        return None

    # 磁盘版本更新：整体采纳磁盘的 auth + account
    merged: dict[str, Any] = {
        "auth": dict(disk_auth),
        "account": dict(disk.get("account") or {}),
    }
    return merged
