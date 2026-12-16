from __future__ import annotations

from datetime import datetime

import pandas as pd

from batrader.data.validate import interval_ms, validate_klines


def _df(periods=6, start="2024-01-01", freq="4h") -> pd.DataFrame:
    idx = pd.date_range(start, periods=periods, freq=freq)
    return pd.DataFrame(
        {
            "candle_begin_time": idx,
            "open": [1.0] * periods,
            "high": [1.1] * periods,
            "low": [0.9] * periods,
            "close": [1.0] * periods,
            "volume": [1.0] * periods,
        }
    )


NOW = datetime(2024, 1, 1, 20, 0)


def test_clean_data_ok():
    r = validate_klines(_df(), "4h", now=NOW, max_staleness_hours=9)
    assert r["ok"]
    assert r["rows"] == 6
    assert not r["issues"]


def test_duplicate_detected():
    df = _df()
    df = pd.concat([df, df.iloc[[2]]], ignore_index=True).sort_values("candle_begin_time")
    r = validate_klines(df, "4h", now=NOW)
    assert not r["ok"]
    assert any(i["code"] == "duplicate_timestamps" for i in r["issues"])


def test_gap_warned_but_ok():
    df = _df()
    df = df.drop(index=[2, 3]).reset_index(drop=True)
    r = validate_klines(df, "4h", now=NOW)
    assert r["ok"]
    assert r["gap_count"] == 1
    assert any(i["code"] == "gaps" for i in r["issues"])


def test_stale_warned():
    r = validate_klines(_df(), "4h", now=datetime(2024, 1, 5), max_staleness_hours=9)
    assert r["ok"]
    assert any(i["code"] == "stale" for i in r["issues"])


def test_ohlc_inconsistent_error():
    df = _df()
    df.loc[0, "high"] = 0.5
    r = validate_klines(df, "4h", now=NOW)
    assert not r["ok"]
    assert any(i["code"] == "ohlc_inconsistent" for i in r["issues"])


def test_off_grid_error():
    df = _df()
    df.loc[1, "candle_begin_time"] = df.loc[1, "candle_begin_time"] + pd.Timedelta(minutes=7)
    r = validate_klines(df, "4h", now=NOW)
    assert not r["ok"]
    assert any(i["code"] == "off_grid" for i in r["issues"])


def test_empty():
    r = validate_klines(pd.DataFrame(), "4h", now=NOW)
    assert not r["ok"]
    assert r["issues"][0]["code"] == "empty"


def test_six_hour_and_derived_intervals_supported():
    assert interval_ms("6h") == 6 * 60 * 60_000
    assert interval_ms("8h") == 8 * 60 * 60_000
    assert interval_ms("12h") == 12 * 60 * 60_000
    df = _df(periods=5, freq="6h")
    r = validate_klines(df, "6h", now=datetime(2024, 1, 2, 2, 0), max_staleness_hours=9)
    assert r["ok"]
    assert not any(i["code"] == "wrong_mode_interval" for i in r["issues"])
