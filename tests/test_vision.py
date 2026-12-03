from __future__ import annotations

import zipfile
from io import BytesIO

import pandas as pd

from batrader.data.vision import monthly_url, parse_klines_zip


def _zip(csv_text: str) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SYM-4h-2024-01.csv", csv_text)
    return buf.getvalue()


def test_parse_without_header():
    csv = "1704067200000,42000.0,42500.0,41800.0,42300.0,12.5,0,0,0,0,0,0\n"
    df = parse_klines_zip(_zip(csv))
    assert list(df.columns) == ["candle_begin_time", "open", "high", "low", "close", "volume"]
    assert len(df) == 1
    assert str(df["candle_begin_time"].iloc[0]) == "2024-01-01 00:00:00"
    assert df["close"].iloc[0] == 42300.0


def test_parse_with_header_and_microseconds():
    csv = (
        "open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume,"
        "taker_buy_quote_volume,ignore\n"
        "1704067200000000,1.0,2.0,0.5,1.5,10,0,0,0,0,0,0\n"
    )
    df = parse_klines_zip(_zip(csv))
    assert len(df) == 1
    assert str(df["candle_begin_time"].iloc[0]) == "2024-01-01 00:00:00"


def test_parse_empty():
    df = parse_klines_zip(_zip("open_time,open,high,low,close,volume\n"))
    assert df.empty


def test_monthly_url():
    url = monthly_url("https://data.binance.vision", "BTCUSDT", "4h", 2024, 3)
    assert url.endswith("/data/spot/monthly/klines/BTCUSDT/4h/BTCUSDT-4h-2024-03.zip")
