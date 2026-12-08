"""应用内自签 TLS：看板搬到服务器上也要走 HTTPS，但不假设你有域名或 CA。

测试只覆盖决策逻辑（签什么、什么时候拒启动、什么时候补签）；
真握手用 `curl --cacert https://...` 在实测阶段验证，不在单测里起服务器。
"""
from __future__ import annotations

import socket
import ssl
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from fastapi.testclient import TestClient

from batrader.config import ConfigError, load_config
from batrader.web import tls as tm
from batrader.web.app import create_app, serve

BASE_TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT"]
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
host = "{host}"
port = 8779
tls = "{tls}"
{extra}

[web.auth]
enabled = false

[logging]
dir = "logs"
"""


def _cfg(tmp_path, *, host="127.0.0.1", tls="auto", extra=""):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(BASE_TOML.format(host=host, tls=tls, extra=extra), encoding="utf-8")
    return load_config(p)


def _cert(cfg) -> x509.Certificate:
    cert_path, _ = tm.cert_paths(cfg)
    return x509.load_pem_x509_certificate(cert_path.read_bytes())


def _san(cfg):
    ext = _cert(cfg).extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns = set(ext.get_values_for_type(x509.DNSName))
    ip = {str(v) for v in ext.get_values_for_type(x509.IPAddress)}
    return dns, ip


# ---------- 自签内容 ----------

def test_ensure_signed_writes_pair(tmp_path):
    cfg = _cfg(tmp_path)
    cert_path, key_path = tm.ensure_signed(cfg)
    assert "BEGIN CERTIFICATE" in cert_path.read_text(encoding="utf-8")
    assert "PRIVATE KEY" in key_path.read_text(encoding="utf-8")


def test_private_key_is_owner_only(tmp_path):
    _, key_path = tm.ensure_signed(_cfg(tmp_path))
    assert (key_path.stat().st_mode & 0o777) == 0o600


def test_cert_and_key_form_one_pair(tmp_path):
    cfg = _cfg(tmp_path)
    cert_path, key_path = tm.ensure_signed(cfg)
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    key = load_pem_private_key(key_path.read_bytes(), password=None)
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()


def test_key_is_ecdsa_p256(tmp_path):
    cfg = _cfg(tmp_path)
    _, key_path = tm.ensure_signed(cfg)
    key = load_pem_private_key(key_path.read_bytes(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    assert key.curve.name == "secp256r1"


def test_server_can_load_the_pair(tmp_path):
    """uvicorn 只会做这一步；能 load_cert_chain 才算证书真的可用。"""
    cfg = _cfg(tmp_path)
    cert_path, key_path = tm.ensure_signed(cfg)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))


def test_san_covers_loopback_and_configured_names(tmp_path):
    cfg = _cfg(tmp_path, extra='tls_hostnames = ["bt.example.com", "192.168.1.20"]')
    tm.ensure_signed(cfg)
    dns, ip = _san(cfg)
    assert {"localhost", "bt.example.com", socket.gethostname()} <= dns
    assert {"127.0.0.1", "::1", "192.168.1.20"} <= ip


def test_validity_is_capped_at_825_days(tmp_path):
    """Apple/Chrome 拒绝信任有效期超过 825 天的证书，签长了等于白签。"""
    cfg = _cfg(tmp_path)
    tm.ensure_signed(cfg)
    cert = _cert(cfg)
    days = (cert.not_valid_after_utc - cert.not_valid_before_utc).days
    assert 820 <= days <= 825
    assert cert.not_valid_after_utc > datetime.now(timezone.utc)


def test_common_name_is_one_of_the_san_names(tmp_path):
    """客户端只认 SAN，CN 纯粹给人读的；至少别签出一个 SAN 里没有的名字。"""
    cfg = _cfg(tmp_path, extra='tls_hostnames = ["bt.example.com"]')
    tm.ensure_signed(cfg)
    cn = _cert(cfg).subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)[0].value
    dns, ip = _san(cfg)
    assert cn in dns | ip


def test_ensure_signed_keeps_a_valid_cert(tmp_path):
    cfg = _cfg(tmp_path)
    cert_path, _ = tm.ensure_signed(cfg)
    before = cert_path.read_bytes()
    tm.ensure_signed(cfg)
    assert cert_path.read_bytes() == before, "已有有效证书不该重签"


# ---------- 启动策略 ----------

def test_auto_signs_when_cert_missing(tmp_path):
    cfg = _cfg(tmp_path, host="0.0.0.0")
    kwargs = tm.uvicorn_kwargs(cfg)
    assert Path(kwargs["ssl_certfile"]).exists()
    assert Path(kwargs["ssl_keyfile"]).exists()


def test_auto_stays_plain_on_loopback(tmp_path):
    """只监听 127.0.0.1 时流量不出网卡，别用一次证书告警换零收益。"""
    cfg = _cfg(tmp_path)
    assert tm.uvicorn_kwargs(cfg) == {}
    assert not tm.cert_paths(cfg)[0].exists(), "不该顺手签证书"


def test_auto_renews_before_expiry(tmp_path):
    cfg = _cfg(tmp_path, host="0.0.0.0")
    tm.ensure_signed(cfg, days=3)
    old = tm.cert_paths(cfg)[0].read_bytes()
    kwargs = tm.uvicorn_kwargs(cfg)
    assert tm.cert_paths(cfg)[0].read_bytes() != old, "只剩 3 天有效期该补签"
    cert = x509.load_pem_x509_certificate(Path(kwargs["ssl_certfile"]).read_bytes())
    assert (cert.not_valid_after_utc - datetime.now(timezone.utc)).days > 300


def test_off_is_allowed_on_loopback(tmp_path):
    assert tm.uvicorn_kwargs(_cfg(tmp_path, tls="off")) == {}


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "10.0.0.5"])
def test_off_is_refused_on_public_bind(tmp_path, host):
    with pytest.raises(ConfigError, match="明文"):
        tm.uvicorn_kwargs(_cfg(tmp_path, host=host, tls="off"))


def test_manual_requires_existing_files(tmp_path):
    with pytest.raises(ConfigError, match="manual"):
        tm.uvicorn_kwargs(_cfg(tmp_path, tls="manual"))


def test_manual_uses_given_paths_without_signing(tmp_path):
    src = _cfg(tmp_path)
    cert, key = tm.ensure_signed(src)
    cfg = _cfg(tmp_path / "external", tls="manual",
              extra=f'tls_certfile = "{cert}"\ntls_keyfile = "{key}"')
    kwargs = tm.uvicorn_kwargs(cfg)
    assert Path(kwargs["ssl_certfile"]) == cert
    assert tm.cert_paths(cfg) == (cert, key)


def test_unknown_tls_value_is_rejected_at_load(tmp_path):
    with pytest.raises(ConfigError):
        _cfg(tmp_path, tls="yes")


# ---------- serve 接线 ----------

def test_serve_passes_tls_to_uvicorn(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: captured.update(kwargs))
    serve(_cfg(tmp_path, host="0.0.0.0"))
    assert Path(captured["ssl_certfile"]).exists()
    assert captured["host"] == "0.0.0.0"


def test_serve_keeps_plaintext_on_loopback(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: captured.update(kwargs))
    for tls_mode in ("auto", "off"):
        captured.clear()
        serve(_cfg(tmp_path, tls=tls_mode))
        assert "ssl_certfile" not in captured, tls_mode


def test_serve_refuses_plaintext_public_bind(tmp_path, monkeypatch):
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("不该启动服务器"))
    for tls_mode in ("off", "manual"):
        with pytest.raises(ConfigError):
            serve(_cfg(tmp_path, host="0.0.0.0", tls=tls_mode))


def test_web_cert_cli_prints_paths_but_not_the_key(tmp_path, capsys):
    """`batrader web-cert` 只报路径/到期/SAN，私钥内容绝不进终端回显。"""
    import argparse

    from batrader.cli import cmd_web_cert

    cfg = _cfg(tmp_path)
    assert cmd_web_cert(argparse.Namespace(config=str(cfg.path), force=False)) == 0
    out = capsys.readouterr().out
    assert "cert.pem" in out and "key.pem" in out
    assert "PRIVATE KEY" not in out
    assert tm.cert_paths(cfg)[0].exists()


def test_serve_logs_the_scheme_it_actually_serves(tmp_path, monkeypatch):
    """日志里的 https:// 不能靠 tls 配置猜：auto + 回环实际跑的是 http。"""
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: None)

    class Log:
        def __init__(self):
            self.lines = []

        def info(self, fmt, *args):
            self.lines.append(fmt % args)

    tls_log, plain_log = Log(), Log()
    serve(_cfg(tmp_path, host="0.0.0.0"), logger=tls_log)
    serve(_cfg(tmp_path), logger=plain_log)
    assert any("https://0.0.0.0" in line for line in tls_log.lines)
    assert any(line.startswith("web 启动 http://127.0.0.1") for line in plain_log.lines)


def test_tls_does_not_touch_page_logic(tmp_path):
    cfg = _cfg(tmp_path, tls="off")
    assert TestClient(create_app(cfg)).get("/api/health").status_code == 200
