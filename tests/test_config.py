from __future__ import annotations

import pytest

from batrader.config import ConfigError, has_binance_credentials, load_config, load_secrets

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 120
entry = 0.05
exit = 0.0
top_k = 1
cost_bps = 10.0
cost_bps_stress = 20.0
start = "2020-10-01"
oos_start = "2024-01-01"

[data]
raw_dir = "data/raw"
klines_dir = "data/klines"

[execution]
mode = "paper"
"""


def _write(tmp_path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    p = cfg_dir / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return p


def test_load_config(tmp_path):
    cfg = load_config(_write(tmp_path))
    assert cfg.strategy.name == "demo"
    assert cfg.strategy.universe == ["BTCUSDT", "ETHUSDT"]
    assert cfg.data.klines_path("BTCUSDT") == tmp_path / "data/klines/BTCUSDT.csv"
    assert cfg.execution.mode == "paper"
    assert cfg.web.port == 8770


def test_invalid_mode(tmp_path):
    p = _write(tmp_path)
    p.write_text(TOML.replace('mode = "paper"', 'mode = "yolo"'), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_top_k_over_universe(tmp_path):
    p = _write(tmp_path)
    p.write_text(TOML.replace("top_k = 1", "top_k = 5"), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_missing_secrets_returns_empty(tmp_path):
    assert load_secrets(tmp_path / "nope.toml") == {}


def test_credentials_placeholder_detected(tmp_path):
    p = tmp_path / "secrets.toml"
    p.write_text('[binance]\napi_key = "REPLACE_ME"\nsecret = "REPLACE_ME"\n', encoding="utf-8")
    assert not has_binance_credentials(load_secrets(p))
    p.write_text('[binance]\napi_key = "abc"\nsecret = "def"\n', encoding="utf-8")
    assert has_binance_credentials(load_secrets(p))
