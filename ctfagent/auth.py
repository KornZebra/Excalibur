"""登录鉴权：密码哈希校验、内存会话与登录失败限流。

设计要点（本机单用户工具，不引入额外依赖）：

- 会话保存在进程内存（重启即失效），浏览器侧只持有 ``HttpOnly + SameSite=Lax`` Cookie；
- ``auth.password`` 支持两种写法：明文（便于手工写 config.yaml）与
  ``pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>``（首次初始化管理员时自动写入哈希）；
- ``auth.enabled=True`` 且 ``password`` 为空时进入「初始化管理员」模式：
  仅放行 ``POST /api/auth/setup`` 设置首个密码，其余接口一律要求登录；
- 登录失败按「来源地址 + 用户名」计数，达到上限后在锁定时长内拒绝登录（防暴力猜测）。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .config import AuthConfig

logger = logging.getLogger(__name__)

#: 会话 Cookie 名
COOKIE_NAME = "excalibur_session"
#: 哈希写法前缀
HASH_PREFIX = "pbkdf2_sha256"
#: PBKDF2 迭代次数（OWASP 2023 对 PBKDF2-HMAC-SHA256 的建议量级）
PBKDF2_ITERATIONS = 310_000
_SALT_BYTES = 16
#: 管理员密码最短长度
MIN_PASSWORD_LENGTH = 8
#: 失败计数的滑动窗口（秒）：超过窗口的旧失败不再计入
_FAILURE_WINDOW_SECONDS = 3600.0


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """把明文密码编码为 ``pbkdf2_sha256$iterations$salt$hash``（每次随机盐）。"""
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{HASH_PREFIX}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """校验明文密码与配置值是否一致（支持 pbkdf2 哈希与明文两种写法）。"""
    if not stored:
        return False
    if stored.startswith(HASH_PREFIX + "$"):
        parts = stored.split("$")
        if len(parts) != 4:
            return False
        try:
            iterations = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
        except ValueError:
            return False
        if iterations <= 0 or not salt or not expected:
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(digest, expected)
    return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))


@dataclass
class Session:
    """一条已登录会话。"""

    token: str
    username: str
    created_at: float
    expires_at: float


class AuthError(Exception):
    """登录 / 初始化失败，携带面向用户的提示与建议的 HTTP 状态码。"""

    def __init__(self, message: str, *, status_code: int = 401, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


class AuthManager:
    """鉴权状态机：配置校验 + 会话表 + 失败限流（线程安全）。"""

    def __init__(self, config: AuthConfig, *, clock: Callable[[], float] = time.time) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        #: key = "client|username" → 失败时间戳列表（滑动窗口内）
        self._failures: dict[str, list[float]] = {}
        #: key = "client|username" → 锁定截止时间戳
        self._locked_until: dict[str, float] = {}

    # -- 配置 -------------------------------------------------------------
    @property
    def config(self) -> AuthConfig:
        return self._config

    def update_config(self, config: AuthConfig) -> None:
        self._config = config

    @property
    def enabled(self) -> bool:
        return bool(self._config.enabled)

    def needs_bootstrap(self) -> bool:
        """是否处于「尚未设置管理员密码」的初始化模式。"""
        return self.enabled and not (self._config.password or "").strip()

    def ttl_seconds(self) -> float:
        return max(60.0, float(self._config.session_ttl_hours) * 3600.0)

    # -- 凭据校验 ---------------------------------------------------------
    def verify_credentials(self, username: str, password: str) -> bool:
        """同时校验用户名与密码（都走常量时间比较，避免按耗时猜用户名）。"""
        cfg = self._config
        user_ok = hmac.compare_digest(
            (username or "").strip().encode("utf-8"), (cfg.username or "").encode("utf-8")
        )
        pass_ok = verify_password(password or "", cfg.password or "")
        return bool(user_ok and pass_ok)

    # -- 失败限流 ---------------------------------------------------------
    @staticmethod
    def _throttle_key(username: str, client: str) -> str:
        return f"{(client or '').strip() or 'unknown'}|{(username or '').strip().lower()}"

    def locked_for(self, username: str, client: str = "") -> int:
        """剩余锁定秒数（向上取整）；0 表示未锁定。"""
        now = self._clock()
        key = self._throttle_key(username, client)
        with self._lock:
            until = self._locked_until.get(key, 0.0)
            if until <= now:
                if key in self._locked_until:
                    self._locked_until.pop(key, None)
                return 0
            return int(math.ceil(until - now))

    def _record_failure(self, username: str, client: str) -> None:
        now = self._clock()
        key = self._throttle_key(username, client)
        cfg = self._config
        limit = max(1, int(cfg.max_failed_attempts or 1))
        lock_seconds = max(1.0, float(cfg.lockout_minutes or 1) * 60.0)
        with self._lock:
            stamps = [t for t in self._failures.get(key, []) if now - t < _FAILURE_WINDOW_SECONDS]
            stamps.append(now)
            if len(stamps) >= limit:
                self._locked_until[key] = now + lock_seconds
                self._failures.pop(key, None)
                logger.warning("登录失败次数过多，已锁定 %s（%.0f 秒）", key, lock_seconds)
            else:
                self._failures[key] = stamps

    def _clear_failures(self, username: str, client: str) -> None:
        key = self._throttle_key(username, client)
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    # -- 登录 / 初始化 ----------------------------------------------------
    def login(self, username: str, password: str, *, client: str = "") -> Session:
        """校验账号密码并签发会话；失败抛 :class:`AuthError`。"""
        if not self.enabled:
            return self.create_session(self._config.username or "admin")
        if self.needs_bootstrap():
            raise AuthError("尚未初始化管理员密码，请先完成初始化", status_code=409)
        username = (username or "").strip()
        remaining = self.locked_for(username, client)
        if remaining > 0:
            minutes = max(1, int(math.ceil(remaining / 60.0)))
            raise AuthError(
                f"登录失败次数过多，该账号已暂时锁定，请 {minutes} 分钟后再试",
                status_code=429,
                retry_after=remaining,
            )
        if not self.verify_credentials(username, password):
            self._record_failure(username, client)
            remaining = self.locked_for(username, client)
            if remaining > 0:
                minutes = max(1, int(math.ceil(remaining / 60.0)))
                raise AuthError(
                    f"登录失败次数过多，该账号已暂时锁定，请 {minutes} 分钟后再试",
                    status_code=429,
                    retry_after=remaining,
                )
            raise AuthError("用户名或密码错误", status_code=401)
        self._clear_failures(username, client)
        logger.info("用户 %s 登录成功", username)
        return self.create_session(username)

    def setup(self, username: str, password: str) -> tuple[AuthConfig, Session]:
        """首次初始化管理员：设置用户名与密码并签发会话。

        仅当 ``enabled=True`` 且尚未设置密码时允许；密码只以 PBKDF2 哈希形式返回给
        调用方落盘，明文不进入配置对象。
        """
        if not self.enabled:
            raise AuthError("当前未启用登录鉴权，无需初始化", status_code=409)
        if not self.needs_bootstrap():
            raise AuthError("管理员已初始化，请直接登录", status_code=409)
        username = (username or self._config.username or "admin").strip()
        if not username or len(username) > 64:
            raise AuthError("用户名长度需在 1 到 64 个字符之间", status_code=422)
        password = password or ""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise AuthError(f"密码至少需要 {MIN_PASSWORD_LENGTH} 位", status_code=422)
        if len(password) > 256:
            raise AuthError("密码过长（最多 256 位）", status_code=422)
        updated = self._config.model_copy(update={"username": username, "password": hash_password(password)})
        self.update_config(updated)
        logger.info("管理员账号已初始化：%s", username)
        return updated, self.create_session(username)

    # -- 会话 -------------------------------------------------------------
    def create_session(self, username: str) -> Session:
        now = self._clock()
        token = secrets.token_urlsafe(32)
        session = Session(token=token, username=username, created_at=now, expires_at=now + self.ttl_seconds())
        with self._lock:
            self._purge_expired(now)
            self._sessions[token] = session
        return session

    def get_session(self, token: str | None) -> Session | None:
        if not token:
            return None
        now = self._clock()
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                return None
            if session.expires_at <= now:
                self._sessions.pop(token, None)
                return None
            return session

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def revoke_all(self) -> None:
        with self._lock:
            self._sessions.clear()

    def session_count(self) -> int:
        now = self._clock()
        with self._lock:
            self._purge_expired(now)
            return len(self._sessions)

    def _purge_expired(self, now: float) -> None:
        expired = [token for token, session in self._sessions.items() if session.expires_at <= now]
        for token in expired:
            self._sessions.pop(token, None)


__all__ = [
    "COOKIE_NAME",
    "MIN_PASSWORD_LENGTH",
    "AuthError",
    "AuthManager",
    "Session",
    "hash_password",
    "verify_password",
]
