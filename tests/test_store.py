from __future__ import annotations

import pandas as pd

from batrader.data.store import atomic_write_csv, build_manifest, read_klines_csv, read_json, sha256_file, write_json


def _df() -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=3, freq="4h")
    return pd.DataFrame(
        {
            "candle_begin_time": idx,
            "open": [1.0, 2.0, 3.0],
            "high": [2.0, 3.0, 4.0],
            "low": [0.5, 1.0, 2.0],
            "close": [1.5, 2.5, 3.5],
            "volume": [10.0, 11.0, 12.0],
        }
    )


def test_atomic_roundtrip(tmp_path):
    path = tmp_path / "sub" / "X.csv"
    atomic_write_csv(_df(), path)
    back = read_klines_csv(path)
    assert len(back) == 3
    assert not (tmp_path / "sub" / "X.csv.tmp").exists()


def test_manifest_fields(tmp_path):
    path = tmp_path / "X.csv"
    atomic_write_csv(_df(), path)
    m = build_manifest(_df(), path, "X", "4h")
    assert m["rows"] == 3
    assert m["first"] == "2024-01-01T00:00:00"
    assert m["mode_gap_ms"] == 4 * 3600 * 1000
    assert m["sha256"] == sha256_file(path)
    assert len(m["sha256"]) == 64


def test_json_roundtrip(tmp_path):
    p = tmp_path / "a" / "b.json"
    write_json(p, {"x": 1, "sym": "BTCUSDT"})
    assert read_json(p)["sym"] == "BTCUSDT"
    assert read_json(tmp_path / "missing.json", default={}) == {}
