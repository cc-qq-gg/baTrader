"""Web 前台认证：HTTP Basic + 三次失败锁定一小时。

口令只以 scrypt 哈希形式存在 config/secrets.toml（该文件已被 git 忽略），
锁定计数落盘，所以 `pm2 restart` 或误杀进程都不能绕过锁定。
"""
from __future__ import annotations

import base64
import json
import time

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from batrader.config import ConfigError, load_config
from batrader.strategy.backtest import run_and_save
from batrader.web import auth as authmod
from batrader.web.app import create_app

USER = "admin"
PW = "trading-桌01"

BASE_TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 20
entry = 0.03
exit = 0.0
top_k = 1
cost_bps = 10.0
cost_bps_stress = 20.0
start = "2020-01-01"
oos_start = "2020-02-01"

[data]
raw_dir = "data/raw"
klines_dir = "data/klines"
manifest_dir = "data/manifests"
backtest_dir = "data/backtest"
state_dir = "data/state"

[execution]
mode = "paper"

[web]
host = "127.0.0.1"
port = 8779
{auth}

[logging]
dir = "logs"
"""

AUTH_ON = f"""
[web.auth]
user = "{USER}"
max_failures = 3
lock_seconds = 3600
"""


def _cfg(tmp_path, *, auth=AUTH_ON):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(BASE_TOML.format(auth=auth), encoding="utf-8")
    return load_config(p)


def _secrets(password=PW):
    return {"web": {"password_hash": authmod.hash_password(password)}}


def _panel() -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=400, freq="4h")
    t = np.arange(len(idx))
    return pd.DataFrame({
        "BTCUSDT": 100 * np.exp(0.001 * t + 0.05 * np.sin(t / 7)),
        "ETHUSDT": 100 * np.exp(0.0006 * t + 0.05 * np.cos(t / 11)),
    }, index=idx)


def _app(tmp_path, *, password=PW, auth=AUTH_ON):
    cfg = _cfg(tmp_path, auth=auth)
    run_and_save(cfg, _panel())
    secrets = _secrets(password) if password else {"web": {}}
    return cfg, create_app(cfg, secrets=secrets)


def _basic(user, password):
    raw = f"{user}:{password}".encode("utf-8")
    return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}


# ---------- 哈希本身 ----------

def test_hash_password_embeds_params_and_verifies():
    stored = authmod.hash_password(PW)
    assert stored.startswith("scrypt$")
    assert PW not in stored
    assert authmod.verify_password(PW, stored) is True
    assert authmod.verify_password(PW + "x", stored) is False


def test_hash_password_salt_is_random():
    assert authmod.hash_password(PW) != authmod.hash_password(PW)


def test_verify_password_rejects_garbage():
    for bad in ("", "scrypt$", "scrypt$1$2$3", "plain-text-password", None):
        assert authmod.verify_password(PW, bad) is False


# ---------- 配置解析 ----------

def test_resolve_requires_hash_when_enabled(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(ConfigError):
        authmod.resolve_web_auth(cfg, {"web": {}})


def test_resolve_none_when_disabled(tmp_path):
    cfg = _cfg(tmp_path, auth="\n[web.auth]\nenabled = false\n")
    assert authmod.resolve_web_auth(cfg, {"web": {}}) is None


@pytest.mark.parametrize("auth_block", [
    '\n[web.auth]\nuser = "admin"\nmax_failures = 0\n',   # 0 次锁定等于没有锁定
    '\n[web.auth]\nuser = "admin"\nlock_seconds = 0\n',   # 0 秒锁定等于爆破者不限次
    '\ntls = "yes"\n',                                    # 拼错的取值会静默退化成明文，必须拦
])
def test_invalid_web_settings_are_rejected_at_load(tmp_path, auth_block):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(BASE_TOML.format(auth=auth_block), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_secrets_are_read_next_to_the_config_file(tmp_path):
    """--config 指到别处时哈希要跟着走，否则部署机会读到仓库里那份 secrets.toml。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    other = "配置目录-口令"
    (tmp_path / "config" / "secrets.toml").write_text(
        f'[web]\npassword_hash = "{authmod.hash_password(other)}"\n', encoding="utf-8")
    client = TestClient(create_app(cfg))
    assert client.get("/api/health", headers=_basic(USER, other)).status_code == 200
    assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 401


# ---------- Basic 质询 ----------

def test_missing_credentials_get_challenge(tmp_path):
    _, app = _app(tmp_path)
    resp = TestClient(app).get("/")
    assert resp.status_code == 401
    assert "Basic" in resp.headers.get("www-authenticate", "")
    assert "baTrader" in resp.headers.get("www-authenticate", "")


def test_wrong_password_rejected_right_one_accepted(tmp_path):
    _, app = _app(tmp_path)
    client = TestClient(app)
    assert client.get("/", headers=_basic(USER, "nope")).status_code == 401
    ok = client.get("/", headers=_basic(USER, PW))
    assert ok.status_code == 200
    assert "净值曲线" in ok.text


def test_wrong_user_rejected(tmp_path):
    _, app = _app(tmp_path)
    assert TestClient(app).get("/", headers=_basic("root", PW)).status_code == 401


def test_password_with_colon_and_unicode(tmp_path):
    weird = "pa:ss:word/桌=元"
    _, app = _app(tmp_path, password=weird)
    assert TestClient(app).get("/api/health", headers=_basic(USER, weird)).status_code == 200


@pytest.mark.parametrize("header", [
    "Basic", "Basic not-base64!!", "Bearer abc",
    "Basic " + base64.b64encode(b"onlyuser").decode(),
    "Basic " + base64.b64encode("冒号:冒号".encode()).decode(),
])
def test_malformed_header_is_401_not_500(tmp_path, header):
    _, app = _app(tmp_path)
    resp = TestClient(app).get("/api/health", headers={"Authorization": header})
    assert resp.status_code == 401


def test_every_data_endpoint_is_guarded(tmp_path):
    _, app = _app(tmp_path)
    client = TestClient(app)
    for path in ("/", "/api/health", "/api/result", "/api/momentum", "/api/audit", "/api/refresh"):
        assert client.get(path).status_code == 401, path


def test_static_assets_stay_open(tmp_path):
    _, app = _app(tmp_path)
    resp = TestClient(app).get("/static/vendor/lightweight-charts.standalone.production.js")
    assert resp.status_code == 200


# ---------- 失败锁定 ----------

def _state_path(cfg):
    from pathlib import Path
    return Path(cfg.data.state_dir) / "web_auth.json"


def _read_state(cfg):
    """没有失败记录时文件根本不会写（避免每个请求都落盘），按零值读。"""
    path = _state_path(cfg)
    if not path.exists():
        return {"failures": 0, "locked_until": 0.0}
    return json.loads(path.read_text(encoding="utf-8"))


def _fail_n(client, app_cfg, n, *, password="wrong"):
    for _ in range(n):
        assert client.get("/api/health", headers=_basic(USER, password)).status_code == 401


def test_three_failures_lock_for_an_hour(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    _fail_n(client, cfg, 2)
    assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 200, "第三次前仍能登录"

    _fail_n(client, cfg, 3)
    locked = client.get("/api/health", headers=_basic(USER, PW))
    assert locked.status_code == 401, "锁定期内正确口令也必须拒绝"
    assert "www-authenticate" not in {k.lower() for k in locked.headers}, "锁定期不该再弹框"
    retry = int(locked.headers["retry-after"])
    assert 3500 < retry <= 3600
    st = _read_state(cfg)
    assert st["locked_until"] > time.time()


def test_lock_survives_process_restart(tmp_path):
    cfg, app = _app(tmp_path)
    _fail_n(TestClient(app), cfg, 3)
    # 重新装配 app，等价于 serve 重启：内存清零但落盘计数还在
    app2 = create_app(cfg, secrets=_secrets())
    assert TestClient(app2).get("/api/health", headers=_basic(USER, PW)).status_code == 401


def test_lock_expires_and_allows_login(tmp_path):
    cfg, app = _app(tmp_path)
    _fail_n(TestClient(app), cfg, 3)
    path = _state_path(cfg)
    st = json.loads(path.read_text(encoding="utf-8"))
    st["locked_until"] = time.time() - 1
    path.write_text(json.dumps(st), encoding="utf-8")
    client = TestClient(create_app(cfg, secrets=_secrets()))
    assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 200


def test_success_resets_failure_counter(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    _fail_n(client, cfg, 2)
    assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 200
    assert _read_state(cfg)["failures"] == 0
    _fail_n(client, cfg, 2)
    assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 200, "2+2 次失败不该触发锁定"


def test_unknown_user_locks_after_same_count(tmp_path):
    """用户名不存在也要计数并走同样的哈希路径，否则计时差能枚举用户名。"""
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    _fail_n(client, cfg, 3, password="whatever")
    st = _read_state(cfg)
    assert st["failures"] == 0 and st["locked_until"] > time.time()


def test_correct_password_does_not_count_failures(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    for _ in range(5):
        assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 200
    assert _read_state(cfg)["failures"] == 0


def test_lockout_state_file_corruption_does_not_open_the_door(tmp_path):
    cfg, app = _app(tmp_path)
    _fail_n(TestClient(app), cfg, 3)
    _state_path(cfg).write_text("{ not json", encoding="utf-8")
    # 读不出锁定状态时按「仍在锁定」处理，宁拒不放
    assert TestClient(create_app(cfg, secrets=_secrets())).get(
        "/api/health", headers=_basic(USER, PW)).status_code == 401


def test_web_passwd_roundtrip(tmp_path, capsys):
    stored = authmod.hash_password("hunter2")
    assert authmod.verify_password("hunter2", stored)
    out = authmod.render_hash_hint(stored)
    assert "password_hash" in out and stored in out


# ---------- 会话 cookie（登录一次 30 天免重新输入） ----------

def _login(client, *, password=PW, next_path="/", username=USER):
    return client.post("/login", data={"username": username, "password": password, "next": next_path},
                       follow_redirects=False)


def test_session_days_default_30_and_must_be_positive(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg.web.auth_session_days == 30
    web_auth = authmod.resolve_web_auth(cfg, _secrets())
    assert web_auth.session_seconds == 30 * 86400
    bad = tmp_path / "config" / "bad.toml"
    bad.write_text(BASE_TOML.format(auth='\n[web.auth]\nuser = "admin"\nsession_days = 0\n'), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)


def test_login_sets_30_day_http_only_cookie_and_skips_basic(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/login")
    assert page.status_code == 200 and "登录" in page.text and "30 天" in page.text

    resp = _login(client)
    assert resp.status_code == 303 and resp.headers["location"] == "/"
    cookie = resp.headers["set-cookie"].lower()
    assert authmod.SESSION_COOKIE in cookie
    assert "max-age=2592000" in cookie
    assert "httponly" in cookie and "samesite=lax" in cookie

    # 不再携带 Authorization 也能访问（浏览器场景）
    assert client.get("/api/health").status_code == 200
    # 会话有效时访问登录页直接回首页
    back = client.get("/login", follow_redirects=False)
    assert back.status_code == 303 and back.headers["location"] == "/"


def test_basic_success_also_issues_session_cookie(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    resp = client.get("/api/health", headers=_basic(USER, PW))
    assert resp.status_code == 200
    cookie = resp.headers.get("set-cookie", "").lower()
    assert authmod.SESSION_COOKIE in cookie and "max-age=2592000" in cookie
    assert client.get("/api/health").status_code == 200, "Basic 成功后应记住登录，后续免带凭据头"


def test_expired_cookie_is_rejected(tmp_path):
    cfg, app = _app(tmp_path)
    web_auth = authmod.resolve_web_auth(cfg, _secrets())
    expired = authmod.issue_session(web_auth, now=time.time() - 31 * 86400)
    client = TestClient(app)
    client.cookies.set(authmod.SESSION_COOKIE, expired)
    assert client.get("/api/health").status_code == 401


def test_tampered_cookie_is_rejected(tmp_path):
    cfg, app = _app(tmp_path)
    web_auth = authmod.resolve_web_auth(cfg, _secrets())
    token = authmod.issue_session(web_auth)
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    client = TestClient(app)
    client.cookies.set(authmod.SESSION_COOKIE, tampered)
    assert client.get("/api/health").status_code == 401
    assert client.get("/api/health", headers=_basic(USER, PW)).status_code == 200, "基本认证仍可用"


def test_session_cookie_cannot_be_replayed_after_password_change(tmp_path):
    cfg, app = _app(tmp_path)
    web_auth = authmod.resolve_web_auth(cfg, _secrets())
    token = authmod.issue_session(web_auth)
    app2 = create_app(cfg, secrets=_secrets("new-password-999"))
    client = TestClient(app2)
    client.cookies.set(authmod.SESSION_COOKIE, token)
    assert client.get("/api/health").status_code == 401, "改口令必须让旧会话全部失效"


def test_logout_clears_cookie(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    _login(client)
    assert client.get("/api/health").status_code == 200
    out = client.get("/logout", follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == "/login"
    assert client.get("/api/health").status_code == 401


def test_login_form_shares_lockout(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    for _ in range(3):
        resp = _login(client, password="wrong")
        assert resp.status_code == 401
    locked = _login(client, password=PW)
    assert locked.status_code == 401, "表单登录也必须受同一套失败锁定约束"
    assert "锁定" in locked.text
    assert "retry-after" in {k.lower() for k in locked.headers}


def test_unauthenticated_browser_gets_login_page_redirect(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    resp = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
    # API 请求仍保持 401 + Basic 质询（兼容 curl / 旧脚本）
    api = client.get("/api/health", headers={"accept": "application/json"})
    assert api.status_code == 401 and "www-authenticate" in {k.lower() for k in api.headers}


def test_login_redirects_back_only_to_local_paths(tmp_path):
    cfg, app = _app(tmp_path)
    client = TestClient(app)
    resp = _login(client, next_path="https://evil.example/x")
    assert resp.status_code == 303 and resp.headers["location"] == "/"


def test_dashboard_renders_logout_link_when_auth_enabled(tmp_path):
    cfg, app = _app(tmp_path)
    body = TestClient(app).get("/", headers=_basic(USER, PW)).text
    assert 'href="/logout"' in body
