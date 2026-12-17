"""Web 前台认证：表单登录 + 30 天会话 cookie + HTTP Basic 兼容 + 失败锁定。

四条约束决定了这里的写法：
1. 口令只以 scrypt 哈希存 config/secrets.toml，配置里的 strategy.toml 会进 git，绝不放明文。
2. 用户名不存在时也要跑一次哈希校验（用位与而非 and），否则计时差能枚举用户名。
3. 失败计数落盘：pm2 autorestart / 误杀进程不能把锁定清零，否则锁定形同虚设。
4. 会话 cookie 用 HMAC-SHA256 签名，密钥直接取 password_hash：无服务端会话存储，
   pm2 重启不丢登录，改口令后旧 cookie 自动全部失效。

锁定期间的响应故意不带 WWW-Authenticate：浏览器收到质询头会立刻再弹一次登录框，
「已锁定，请 N 秒后再试」的提示会被弹框盖掉。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe

from starlette.responses import PlainTextResponse

REALM = "baTrader"
AUTH_STATE_NAME = "web_auth.json"
SESSION_COOKIE = "batrader_session"
DEFAULT_SESSION_DAYS = 30
# 每次质询都要跑一遍 KDF：Basic 没有会话，浏览器每个请求都带凭据。
# 32768 大约 50-80ms，相对单页 ~700ms 的渲染开销可以忽略；换来的是配置文件里读不出口令。
SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
LOCKFILE_MODE = 0o600

# 不锁的路径：登录页/登出本身不能要求已登录，静态资源必须在 401 页面也能加载。
OPEN_PREFIXES = ("/static/", "/favicon.ico")
OPEN_PATHS = ("/login", "/logout")


@dataclass(frozen=True)
class WebAuth:
    user: str
    password_hash: str
    max_failures: int = 3
    lock_seconds: int = 3600
    session_seconds: int = DEFAULT_SESSION_DAYS * 86400
    realm: str = REALM


@dataclass
class LockState:
    failures: int = 0
    locked_until: float = 0.0

    @property
    def locked(self) -> bool:
        return self.locked_until > time.time()

    def seconds_left(self) -> int:
        return max(0, int(self.locked_until - time.time()) + 1)

    def to_dict(self) -> dict:
        return {
            "failures": self.failures,
            "locked_until": round(self.locked_until, 3),
            "locked": self.locked,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }


# ---------- 口令哈希 ----------

def _scrypt(password: bytes, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    # OpenSSL 默认 maxmem 正好是 32MiB，而 n=32768/r=8 就要 32MiB，不显式放宽会直接
    # 报 "memory limit exceeded"，所以按实际用量留一倍余量。
    return hashlib.scrypt(password, salt=salt, n=n, r=r, p=p, dklen=dklen, maxmem=128 * r * n * 2)


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R,
                  p: int = SCRYPT_P) -> str:
    salt = os.urandom(16)
    digest = _scrypt(password.encode("utf-8"), salt, n, r, p, SCRYPT_DKLEN)
    return "scrypt${}${}${}${}${}".format(
        n, r, p, base64.b64encode(salt).decode("ascii"), base64.b64encode(digest).decode("ascii")
    )


def verify_password(password: str, stored: str | None) -> bool:
    """常数时间比较；格式非法或参数缺失一律 False，不抛异常（调用方在请求路径上）。"""
    if not stored or not password:
        return False
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        want = base64.b64decode(parts[5], validate=True)
        got = _scrypt(password.encode("utf-8"), salt, n, r, p, len(want))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(want, got)


def render_hash_hint(stored: str) -> str:
    return (
        "把下面两行写进 config/secrets.toml（该文件已被 git 忽略，建议 chmod 600）：\n\n"
        "[web]\n"
        f'password_hash = "{stored}"\n'
    )


# ---------- 配置 ----------

def resolve_web_auth(cfg, secrets: dict | None) -> WebAuth | None:
    """从 cfg.web 取用户名与锁定阈值，从 secrets 取哈希。auth 关闭时返回 None。"""
    web = cfg.web
    if not getattr(web, "auth_enabled", True):
        return None
    user = str(getattr(web, "auth_user", "") or "").strip()
    section = (secrets or {}).get("web") or {}
    stored = str(section.get("password_hash", "") or "").strip()
    if not user or not stored or "REPLACE_ME" in stored:
        from ..config import ConfigError

        raise ConfigError(
            "看板已启用认证但缺少用户名或口令哈希：\n"
            "  1) config/strategy.toml 的 [web.auth] 里写 user = \"admin\"\n"
            "  2) 跑 `batrader web-passwd` 生成哈希，写进 config/secrets.toml 的 [web] password_hash\n"
            "  本地调试可用 [web.auth] enabled = false 关掉认证"
        )
    session_days = int(getattr(web, "auth_session_days", DEFAULT_SESSION_DAYS))
    return WebAuth(
        user=user,
        password_hash=stored,
        max_failures=int(getattr(web, "auth_max_failures", 3)),
        lock_seconds=int(getattr(web, "auth_lock_seconds", 3600)),
        session_seconds=max(1, session_days) * 86400,
    )


# ---------- 失败锁定 ----------

def auth_state_path(cfg) -> Path:
    return Path(cfg.data.state_dir) / AUTH_STATE_NAME


class LoginGuard:
    """把失败计数写在磁盘上：进程重启不该重置锁定。"""

    def __init__(self, path: Path, auth: WebAuth, *, now=time.time):
        self.path = Path(path)
        self.auth = auth
        self._now = now

    def state(self) -> LockState:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return LockState()
        except OSError:
            # 读不出就当作锁着：宁可挡住主人，也不能把门敞开
            return LockState(failures=self.auth.max_failures, locked_until=self._now() + self.auth.lock_seconds)
        try:
            data = json.loads(raw)
            return LockState(int(data.get("failures", 0)), float(data.get("locked_until", 0.0)))
        except (ValueError, TypeError, OSError):
            return LockState(failures=self.auth.max_failures, locked_until=self._now() + self.auth.lock_seconds)

    def _save(self, st: LockState) -> None:
        from ..data.store import write_json

        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, st.to_dict())
        try:
            self.path.chmod(LOCKFILE_MODE)
        except OSError:
            pass

    def record_failure(self) -> LockState:
        st = self.state()
        if st.locked:
            return st
        st.failures += 1
        if st.failures >= self.auth.max_failures:
            st.locked_until = self._now() + self.auth.lock_seconds
            st.failures = 0  # 锁定期结束后重新计数，避免过期后一次误输就再次锁死
        self._save(st)
        return st

    def record_success(self) -> None:
        st = self.state()
        if st.failures or st.locked_until:
            self._save(LockState())


# ---------- Basic 质询 ----------

def parse_credentials(header: str | None) -> tuple[str, str] | None:
    """解析 `Authorization: Basic base64(user:pass)`；非法一律 None。

    base64 里先补 `=` 再解码，`validate=True` 拒绝含非法字符的串；
    user:pass 按 latin-1 解（RFC 7617 允许服务端自行决定字符集），
    口令按第一个冒号切分，所以口令里可以带冒号。
    """
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "basic" or not token.strip():
        return None
    try:
        decoded = base64.b64decode(token.strip(), validate=True)
        text = decoded.decode("utf-8", errors="replace")
    except Exception:
        return None
    user, sep, password = text.partition(":")
    if not sep or not user:
        return None
    return user, password


def challenge(message: str = "需要登录", *, realm: str = REALM,
              retry_after: int | None = None) -> PlainTextResponse:
    """retry_after 有值即处于锁定期：此时故意不发 WWW-Authenticate，
    否则浏览器会立刻再弹登录框，把「已锁定」的提示盖掉。"""
    if retry_after is None:
        return PlainTextResponse(message + "\n", status_code=401,
                                 headers={"WWW-Authenticate": f'Basic realm="{realm}", charset="UTF-8"'})
    return PlainTextResponse(message + "\n", status_code=401, headers={"Retry-After": str(retry_after)})


def verify(web_auth: WebAuth, user: str, password: str) -> bool:
    """用户名不匹配也执行一次 scrypt，返回值用位与避免短路。"""
    user_ok = hmac.compare_digest(user.encode("utf-8"), web_auth.user.encode("utf-8"))
    pass_ok = verify_password(password, web_auth.password_hash)
    return bool(user_ok & pass_ok)


def authorize(web_auth: WebAuth, guard: LoginGuard, header: str | None) -> PlainTextResponse | None:
    """通过返回 None；否则返回要直接发出的 401。含 scrypt，放线程池里调。"""
    st = guard.state()
    if st.locked:
        left = st.seconds_left()
        return challenge(f"失败次数过多，账户已锁定，请 {left} 秒后重试",
                         realm=web_auth.realm, retry_after=left)
    creds = parse_credentials(header)
    if creds is None:
        # 没有凭据（首次弹框、手滑取消）不计失败，否则正常打开页面就会被自己锁住
        return challenge(realm=web_auth.realm)
    user, password = creds
    if verify(web_auth, user, password):
        guard.record_success()
        return None
    st = guard.record_failure()
    if st.locked:
        left = st.seconds_left()
        return challenge(f"失败次数过多，账户已锁定，请 {left} 秒后重试",
                         realm=web_auth.realm, retry_after=left)
    left = max(0, web_auth.max_failures - st.failures)
    return challenge(f"用户名或口令不对，还能尝试 {left} 次", realm=web_auth.realm)


def is_open_path(path: str) -> bool:
    return path in OPEN_PATHS or any(path.startswith(prefix) for prefix in OPEN_PREFIXES)


# ---------- 会话 cookie ----------

def _session_sig(web_auth: WebAuth, exp: int, nonce: str) -> str:
    msg = f"{web_auth.user}\n{exp}\n{nonce}".encode("utf-8")
    digest = hmac.new(web_auth.password_hash.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def issue_session(web_auth: WebAuth, *, now: float | None = None) -> str:
    """签发无状态会话 token：`<exp>.<nonce>.<sig>`，密钥是口令哈希，改口令即失效。"""
    now = time.time() if now is None else now
    exp = int(now + web_auth.session_seconds)
    nonce = token_urlsafe(9)
    return f"{exp}.{nonce}.{_session_sig(web_auth, exp, nonce)}"


def verify_session(web_auth: WebAuth, token: str | None, *, now: float | None = None) -> bool:
    """签名对、未过期、用户名一致才通过；格式非法一律 False（不抛异常）。"""
    if not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_s, nonce, sig = parts
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    now = time.time() if now is None else now
    if exp <= now:
        return False
    return hmac.compare_digest(sig, _session_sig(web_auth, exp, nonce))


def authenticate(web_auth: WebAuth, guard: "LoginGuard", user: str, password: str) -> tuple[bool, str, int | None]:
    """表单登录校验：返回 (是否通过, 提示文案, 锁定剩余秒数或 None)。"""
    st = guard.state()
    if st.locked:
        left = st.seconds_left()
        return False, f"失败次数过多，账户已锁定，请 {left} 秒后重试", left
    if verify(web_auth, user, password):
        guard.record_success()
        return True, "", None
    st = guard.record_failure()
    if st.locked:
        left = st.seconds_left()
        return False, f"失败次数过多，账户已锁定，请 {left} 秒后重试", left
    left = max(0, web_auth.max_failures - st.failures)
    return False, f"用户名或口令不对，还能尝试 {left} 次", None
