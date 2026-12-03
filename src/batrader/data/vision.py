"""Binance Vision 历史 K 线下载与解析（无需 API key）。

数据源：https://data.binance.vision/data/spot/{monthly|daily}/klines/{SYMBOL}/{INTERVAL}/
- 月包：{SYMBOL}-{INTERVAL}-{YYYY-MM}.zip
- 日包：{SYMBOL}-{INTERVAL}-{YYYY-MM-DD}.zip
压缩包内为单 CSV，早期带表头、后期无表头，open_time 单位通常是毫秒（个别为微秒）。
月包有发布延迟，缺失时自动回退到日包。
"""

from __future__ import annotations

import io
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd

COLUMNS = ["candle_begin_time", "open", "high", "low", "close", "volume"]
_RAW_KEEP = 6  # open_time + OHLCV


class VisionError(RuntimeError):
    """下载失败且无法降级。"""


def build_client(proxy: str = "", timeout: float = 20.0) -> httpx.Client:
    kwargs = {"timeout": timeout, "follow_redirects": True, "headers": {"User-Agent": "baTrader/0.1"}}
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


def monthly_url(base: str, symbol: str, interval: str, year: int, month: int) -> str:
    return f"{base.rstrip('/')}/data/spot/monthly/klines/{symbol}/{interval}/{symbol}-{interval}-{year:04d}-{month:02d}.zip"


def daily_url(base: str, symbol: str, interval: str, day: date) -> str:
    return (
        f"{base.rstrip('/')}/data/spot/daily/klines/{symbol}/{interval}/"
        f"{symbol}-{interval}-{day.isoformat()}.zip"
    )


def parse_klines_zip(payload: bytes) -> pd.DataFrame:
    """解析 Vision 压缩包为 DataFrame；自动识别表头与时间单位。"""
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            raise VisionError("压缩包内没有 CSV")
        text = zf.read(names[0]).decode("utf-8", errors="replace")

    df = pd.read_csv(io.StringIO(text), header=None, dtype=str)
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)

    # 判断首行是否为表头：open_time 必须可转成数字
    first = df.iloc[0, 0]
    if not _is_number(first):
        df = df.iloc[1:].reset_index(drop=True)
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)

    df = df.iloc[:, :_RAW_KEEP]
    df.columns = COLUMNS
    for col in COLUMNS[1:]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    ts = pd.to_numeric(df["candle_begin_time"], errors="coerce")
    df = df[ts.notna()].copy()
    ts = ts[ts.notna()].astype("int64")
    # 微秒 => 毫秒
    if not ts.empty and ts.abs().median() > 1e14:
        ts = ts // 1000
    df["candle_begin_time"] = pd.to_datetime(ts, unit="ms", utc=True).dt.tz_localize(None)
    df = df.dropna(subset=["open", "high", "low", "close"])
    return df.reset_index(drop=True)


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def _get(client: httpx.Client, url: str, cache_path: Path | None = None, retries: int = 4) -> bytes | None:
    """下载并缓存；404 返回 None（缺包/未发布）。包内容不可变，命中缓存直接复用。"""
    if cache_path is not None and cache_path.exists() and cache_path.stat().st_size > 0:
        return cache_path.read_bytes()

    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            resp = client.get(url)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.content
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_name(cache_path.name + ".tmp")
                tmp.write_bytes(data)
                tmp.replace(cache_path)
            return data
        except (httpx.HTTPError, OSError) as exc:
            last_exc = exc
            time.sleep(min(1.5 * (attempt + 1), 8))
    raise VisionError(f"下载失败 {url}: {last_exc}")


def _month_starts(start: date, end: date):
    cur = date(start.year, start.month, 1)
    while cur <= end:
        yield cur
        cur = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)


def _month_end(m: date) -> date:
    if m.month == 12:
        return date(m.year + 1, 1, 1)
    return date(m.year, m.month + 1, 1)


def fetch_symbol(
    client: httpx.Client,
    *,
    base: str,
    symbol: str,
    interval: str,
    start: date,
    end: date,
    raw_dir: Path,
    log=print,
    today: date | None = None,
) -> tuple[pd.DataFrame, dict]:
    """抓取 [start, end) 的 K 线；返回 (df, stats)。

    stats: months / missing_days / failed / rows
    """
    today = today or datetime.now(timezone.utc).date()
    frames: list[pd.DataFrame] = []
    missing_days: list[str] = []
    used_months = 0
    used_days = 0
    failed: list[str] = []

    raw_symbol_dir = Path(raw_dir) / symbol / interval
    for month_start in _month_starts(start, end):
        month_end = _month_end(month_start)
        overlap_lo = max(month_start, start)
        overlap_hi = min(month_end, end)
        if overlap_lo >= overlap_hi:
            continue

        is_complete_month = month_end <= today
        payload = None
        if is_complete_month:
            murl = monthly_url(base, symbol, interval, month_start.year, month_start.month)
            cache = raw_symbol_dir / f"{symbol}-{interval}-{month_start.year:04d}-{month_start.month:02d}.zip"
            payload = _get(client, murl, cache_path=cache)
            if payload is not None:
                try:
                    frames.append(_parse(payload=payload, symbol=symbol, day=None))
                    used_months += 1
                    continue
                except VisionError as exc:
                    log(f"  {symbol} {month_start:%Y-%m} 月包损坏，回退日包: {exc}")
                    payload = None

        if payload is None:
            day = overlap_lo
            while day < overlap_hi:
                durl = daily_url(base, symbol, interval, day)
                cache = raw_symbol_dir / "daily" / f"{symbol}-{interval}-{day.isoformat()}.zip"
                try:
                    dpayload = _get(client, durl, cache_path=cache)
                except VisionError as exc:
                    failed.append(day.isoformat())
                    log(f"  {symbol} {day} 日包失败: {exc}")
                    day += timedelta(days=1)
                    continue
                if dpayload is None:
                    missing_days.append(day.isoformat())
                else:
                    used_days += 1
                    frames.append(_parse(payload=dpayload, symbol=symbol, day=day))
                day += timedelta(days=1)
            continue

        frames.append(_parse(payload=payload, symbol=symbol, day=None))

    if not frames:
        df = pd.DataFrame(columns=COLUMNS)
    else:
        df = pd.concat(frames, ignore_index=True)
        df = df.drop_duplicates(subset=["candle_begin_time"], keep="last")
        df = df[(df["candle_begin_time"] >= pd.Timestamp(start)) & (df["candle_begin_time"] < pd.Timestamp(end))]
        df = df.sort_values("candle_begin_time").reset_index(drop=True)

    stats = {
        "months": used_months,
        "days": used_days,
        "missing_days": missing_days,
        "failed_days": failed,
        "rows": int(len(df)),
    }
    return df, stats


def _parse(payload: bytes, symbol: str, day: date | None) -> pd.DataFrame:
    try:
        return parse_klines_zip(payload)
    except Exception as exc:  # 单包坏掉不应该中断整段抓取
        raise VisionError(f"{symbol} {day or ''} 解析失败: {exc}") from exc
