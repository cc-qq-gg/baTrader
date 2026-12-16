"""纯前端回测：BTRD 二进制供给、ETag/304/gzip、页面入口与 JS/Python 差分验收。"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from batrader.config import load_config
from batrader.data.store import COLUMNS, atomic_write_csv
from batrader.web import feed
from batrader.web.app import create_app
from batrader.web.presets import PRESETS

ROOT = Path(__file__).resolve().parents[1]

TOML = """
[strategy]
name = "demo6h"
universe = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
interval = "6h"
momentum = "px_ma"
n = 20
entry = 0.05
exit = 0.02
top_k = 1
cost_bps = 10.0
cost_bps_stress = 20.0
start = "2020-01-01"
oos_start = "2020-03-01"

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

[web.auth]
enabled = false

[logging]
dir = "logs"
"""


def _cfg(base: Path):
    config_dir = base / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "strategy.toml"
    path.write_text(TOML, encoding="utf-8")
    return load_config(path)


def _seed(cfg, periods: int = 800) -> pd.DatetimeIndex:
    idx = pd.date_range("2020-01-01", periods=periods, freq="6h")
    t = np.arange(periods, dtype=float)
    for i, sym in enumerate(cfg.strategy.universe):
        close = 100.0 * np.exp(0.001 * t + 0.22 * np.sin(t / 55 + i * 1.7) + 0.08 * np.sin(t / 18 + i))
        close = np.maximum(close, 1.0)
        df = pd.DataFrame({
            "candle_begin_time": idx,
            "open": close,
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": 1.0,
        })[COLUMNS]
        atomic_write_csv(df, cfg.data.klines_path(sym))
    return idx


def _parse_btrd(data: bytes) -> dict:
    magic, version, nsym, _reserved, nrows, interval_sec = struct.unpack_from("<4sBBHII", data, 0)
    symbols = []
    for i in range(nsym):
        raw = data[16 + i * 16: 16 + (i + 1) * 16]
        symbols.append(raw.split(b"\x00", 1)[0].decode("ascii"))
    times_off = 16 + nsym * 16
    times = np.frombuffer(data, dtype="<u4", count=nrows, offset=times_off)
    values_off = ((times_off + nrows * 4 + 7) // 8) * 8
    columns = {}
    for j, sym in enumerate(symbols):
        off = values_off + j * nrows * 8
        columns[sym] = np.frombuffer(data, dtype="<f8", count=nrows, offset=off)
    return {
        "magic": magic,
        "version": version,
        "n_rows": nrows,
        "interval_sec": interval_sec,
        "symbols": symbols,
        "times": times,
        "columns": columns,
        "values_off": values_off,
    }


def _client(cfg) -> TestClient:
    return TestClient(create_app(cfg, secrets={}))


# ---------- 数据格式与聚合 ----------

def test_supported_intervals_and_resample_matches_pandas(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg)
    assert feed.supported_intervals(cfg) == ["6h", "12h", "1d"]

    for target, freq in (("12h", "12h"), ("1d", "1D")):
        symbols, times, cols = feed.build_series_arrays(cfg, target)
        assert symbols == cfg.strategy.universe
        for sym in symbols:
            df = pd.read_csv(cfg.data.klines_path(sym))
            s = pd.Series(
                pd.to_numeric(df["close"]).to_numpy(),
                index=pd.to_datetime(df["candle_begin_time"]),
            )
            expected = s.resample(freq).last().dropna()
            assert len(times) == len(expected)
            assert np.array_equal(pd.to_datetime(times, unit="s").to_numpy(), expected.index.to_numpy())
            assert np.array_equal(cols[sym], expected.to_numpy())


def test_encode_layout_and_cache_follow_file_stat(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, periods=64)
    first = feed.load_series(cfg, "6h")
    parsed = _parse_btrd(first.data)
    n = 64
    assert parsed["magic"] == b"BTRD" and parsed["version"] == 1
    assert parsed["interval_sec"] == 6 * 3600
    assert parsed["n_rows"] == n
    assert parsed["symbols"] == cfg.strategy.universe
    assert parsed["values_off"] % 8 == 0
    expected_bytes = parsed["values_off"] + len(parsed["symbols"]) * n * 8
    assert len(first.data) == expected_bytes
    # 同一份数据：ETag 命中缓存，直接复用同一个对象
    assert feed.load_series(cfg, "6h") is first

    _seed(cfg, periods=68)
    second = feed.load_series(cfg, "6h")
    assert second.etag != first.etag
    assert _parse_btrd(second.data)["n_rows"] == 68


def test_feed_rejects_unsupported_interval_and_missing_klines(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(feed.FeedError):
        feed.load_series(cfg, "6h")  # 还没抓数据
    _seed(cfg, periods=32)
    with pytest.raises(feed.FeedError):
        feed.load_series(cfg, "4h")  # 6h 无法无损聚合成 4h


# ---------- /api/backtest-data ----------

def test_api_backtest_data_binary_etag_gzip_and_304(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, periods=800)
    client = _client(cfg)

    plain = client.get("/api/backtest-data", headers={"Accept-Encoding": "identity"})
    assert plain.status_code == 200
    assert plain.headers["content-type"] == "application/octet-stream"
    assert plain.headers["cache-control"] == "no-cache"
    etag = plain.headers["etag"]
    assert etag.startswith('"') and not etag.startswith("W/")
    assert plain.headers["last-modified"].endswith(" GMT")
    assert plain.headers["x-backtest-rows"] == "800"
    assert plain.headers["x-backtest-interval-ms"] == str(6 * 3600_000)

    parsed = _parse_btrd(plain.content)
    assert parsed["n_rows"] == 800
    assert parsed["symbols"] == cfg.strategy.universe
    assert int(parsed["times"][0]) == int(pd.Timestamp("2020-01-01", tz="UTC").timestamp())
    assert int(parsed["times"][-1]) == int(pd.Timestamp("2020-01-01", tz="UTC").timestamp()) + 799 * 6 * 3600
    assert all(np.isfinite(parsed["columns"][s]).all() for s in parsed["symbols"])

    again = client.get("/api/backtest-data", headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b""
    assert again.headers["etag"] == etag and again.headers["cache-control"] == "no-cache"
    ims = client.get("/api/backtest-data", headers={"If-Modified-Since": plain.headers["last-modified"]})
    assert ims.status_code == 304

    packed = client.get("/api/backtest-data", headers={"Accept-Encoding": "gzip"})
    assert packed.headers["content-encoding"] == "gzip"
    assert int(packed.headers["content-length"]) < len(plain.content)
    assert packed.content == plain.content

    daily = client.get("/api/backtest-data?interval=1d")
    assert daily.status_code == 200
    assert daily.headers["x-backtest-interval-ms"] == str(24 * 3600_000)
    day_parsed = _parse_btrd(daily.content)
    assert day_parsed["interval_sec"] == 24 * 3600
    assert day_parsed["n_rows"] == 200
    assert int(day_parsed["times"][0]) % 86400 == 0

    bad = client.get("/api/backtest-data?interval=4h")
    assert bad.status_code == 400
    assert bad.json()["error"] == "unsupported_interval"
    assert "6h" in bad.json()["intervals"]
    assert bad.headers["cache-control"] == "no-store"


def test_api_backtest_data_404_when_klines_missing(tmp_path):
    cfg = _cfg(tmp_path)
    resp = _client(cfg).get("/api/backtest-data")
    assert resp.status_code == 404
    assert resp.json()["error"] == "data_unavailable"
    assert resp.headers["cache-control"] == "no-store"


def test_api_backtest_data_etag_follows_new_klines(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, periods=64)
    client = _client(cfg)
    before = client.get("/api/backtest-data").headers["etag"]
    _seed(cfg, periods=68)
    after = client.get("/api/backtest-data", headers={"If-None-Match": before})
    assert after.status_code == 200
    assert after.headers["etag"] != before
    assert _parse_btrd(after.content)["n_rows"] == 68


# ---------- 页面与预设 ----------

def test_dashboard_embeds_frontend_backtest_without_result(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, periods=64)
    resp = _client(cfg).get("/")
    assert resp.status_code == 200
    body = resp.text
    assert "纯前端回测" in body
    assert "window.BA_BACKTEST" in body
    assert "/static/backtest.js" in body and "/static/backtest_ui.js" in body
    assert "当前策略" in body
    for p in PRESETS:
        assert p["label"] in body
    assert "Binance Vision 6h 现货" in body
    assert "Binance Vision 4h" not in body
    assert 'value="6h"' in body and 'value="12h"' in body and 'value="1d"' in body
    assert 'id="btSymbols"' in body and 'value="BTCUSDT"' in body

    js = _client(cfg).get("/static/backtest.js")
    assert js.status_code == 200 and "runBacktest" in js.text
    ui = _client(cfg).get("/static/backtest_ui.js")
    assert ui.status_code == 200 and "indexedDB" in ui.text and "If-None-Match" in ui.text


def test_five_presets_are_well_formed():
    assert len(PRESETS) == 5
    ids = [p["id"] for p in PRESETS]
    assert len(set(ids)) == 5
    assert all(p["interval"] in ("6h", "12h", "1d") for p in PRESETS)
    assert all(p["n"] >= 2 and p["top_k"] >= 1 for p in PRESETS)
    assert all(p["exit"] <= p["entry"] for p in PRESETS)
    assert all(p["label"] and p["note"] for p in PRESETS)


# ---------- 形式化对拍（合成数据 + 真实 Node 执行 engine） ----------

@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 执行 JS 引擎对拍")
def test_js_engine_matches_python_engine_formally(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, periods=720)
    out = tmp_path / "verify.json"
    script = ROOT / "scripts" / "verify_web_backtest.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--config", str(cfg.path), "--out", str(out)],
        capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["cases_total"] == 19
    assert report["cases_passed"] == 19
    assert report["all_pass"] is True
    assert report["weights_all_exact"] is True
    assert report["max_nav_rel_diff"] <= 1e-12
    assert report["max_metric_rel_diff"] <= 1e-9
    assert report["max_yearly_abs_diff"] <= 1e-9
