"""前端纯本地回测的数据供给：本地 K 线 → 紧凑二进制价格序列。

只提供收盘价与时间戳（px_ma 回测只需 close），格式固定小端：
  magic "BTRD" | version u8 | n_symbols u8 | reserved u16
  n_rows u32 | interval_sec u32
  symbols: 每个 16 字节 ASCII（零填充）
  times: n_rows × uint32（UTC 秒）
  padding 到 8 字节边界
  values: n_symbols × n_rows × float64，按标的分列，缺失为 NaN

派生周期（如 6h→1d）按 UTC 桶取桶内最后一根收盘价，与 pandas
``series.resample(...).last()`` 对齐；前端拿到后再按 ``load_panel`` 的
``ffill(limit=6) + start 截断 + dropna(how="all")`` 还原面板。
"""

from __future__ import annotations

import hashlib
import struct
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import AppConfig
from ..data.store import read_klines_csv
from ..data.validate import interval_mismatch_ms, interval_ms

MAGIC = b"BTRD"
VERSION = 1
NAME_BYTES = 16
# 允许前端选择/聚合的周期；实际可用列表再按当前基础周期的整数倍过滤
ALL_INTERVALS = ("1h", "4h", "6h", "8h", "12h", "1d")

_LOCK = threading.Lock()
_CACHE: dict[tuple, "SeriesPayload"] = {}
_CACHE_MAX = 8


class FeedError(RuntimeError):
    """前端回测数据无法生成（缺 K 线、周期不支持等）。"""


@dataclass
class SeriesPayload:
    data: bytes
    etag: str
    modified: str | None
    meta: dict


def supported_intervals(cfg: AppConfig) -> list[str]:
    """当前策略周期的精确整数倍且能整除一天的周期（可由本地 K 线无损聚合）。"""
    base = interval_ms(cfg.strategy.interval)
    day = 24 * 60 * 60_000
    out = []
    for name in ALL_INTERVALS:
        step = interval_ms(name)
        if step >= base and step % base == 0 and day % step == 0:
            out.append(name)
    return out


def resample_closes(times_sec: np.ndarray, closes: np.ndarray, target_ms: int,
                    base_ms: int) -> tuple[np.ndarray, np.ndarray]:
    """把基础周期收盘序列聚合到 target_ms；桶时间戳为 UTC 桶起点（秒）。"""
    if target_ms == base_ms:
        return times_sec.astype(np.int64, copy=False), closes.astype(float, copy=False)
    target_sec = target_ms // 1000
    if target_sec <= 0:
        raise FeedError("非法目标周期")
    out_t: list[int] = []
    out_c: list[float] = []
    last_bucket = None
    for t, c in zip(times_sec.tolist(), closes.tolist()):
        bucket = (int(t) // target_sec) * target_sec
        if bucket != last_bucket:
            out_t.append(bucket)
            out_c.append(float(c))
            last_bucket = bucket
        else:
            out_c[-1] = float(c)
    return np.asarray(out_t, dtype=np.int64), np.asarray(out_c, dtype=np.float64)


def _symbol_series(cfg: AppConfig, symbol: str, interval: str) -> tuple[np.ndarray, np.ndarray]:
    path = cfg.data.klines_path(symbol)
    if not path.exists():
        raise FeedError(f"缺少 {symbol} K 线：{path.name}，先运行 batrader fetch")
    df = read_klines_csv(path)
    if df.empty:
        raise FeedError(f"{symbol} K 线为空，先运行 batrader fetch")
    base_ms = interval_ms(cfg.strategy.interval)
    mismatch = interval_mismatch_ms(df["candle_begin_time"], base_ms) if len(df) >= 2 else None
    if mismatch is not None:
        raise FeedError(
            f"{symbol} K 线周期 {mismatch}ms ≠ 配置 {cfg.strategy.interval}（{base_ms}ms），"
            "先运行 batrader fetch --full"
        )
    times = pd.to_datetime(df["candle_begin_time"]).astype("datetime64[s]").astype("int64").to_numpy()
    closes = pd.to_numeric(df["close"], errors="coerce").astype(float).to_numpy()
    order = np.argsort(times, kind="stable")
    times, closes = times[order], closes[order]
    # 同一时间戳保留最后一根（与 load_panel 的 keep="last" 一致）
    keep = np.ones(len(times), dtype=bool)
    if len(times) > 1:
        keep[:-1] = times[1:] != times[:-1]
    times, closes = times[keep], closes[keep]
    target_ms = interval_ms(interval)
    return resample_closes(times, closes, target_ms, base_ms)


def build_series_arrays(cfg: AppConfig, interval: str) -> tuple[list[str], np.ndarray, dict[str, np.ndarray]]:
    """返回 (symbols, 时间轴秒, 每标的对齐到时间轴的 close；缺失为 NaN)。"""
    supported = supported_intervals(cfg)
    if interval not in supported:
        raise FeedError(f"周期 {interval} 不可用（当前可由 {cfg.strategy.interval} 无损聚合：{', '.join(supported)}）")
    symbols = list(cfg.strategy.universe)
    series: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for sym in symbols:
        series[sym] = _symbol_series(cfg, sym, interval)
    union = np.unique(np.concatenate([t for t, _ in series.values()])) if series else np.empty(0, dtype=np.int64)
    idx_map = {int(t): i for i, t in enumerate(union.tolist())}
    cols: dict[str, np.ndarray] = {}
    for sym in symbols:
        t, c = series[sym]
        col = np.full(len(union), np.nan, dtype=np.float64)
        for ts, val in zip(t.tolist(), c.tolist()):
            col[idx_map[int(ts)]] = val
        cols[sym] = col
    return symbols, union.astype(np.int64), cols


def encode_series(interval_ms_value: int, symbols: list[str], times_sec: np.ndarray,
                  columns: dict[str, np.ndarray]) -> bytes:
    """编码为 BTRD v1 二进制（对齐 8 字节，浏览器可直接 new Float64Array）。"""
    n_rows = int(len(times_sec))
    nsym = len(symbols)
    if nsym > 255 or n_rows > 0xFFFFFFFF:
        raise FeedError("序列过大")
    head = bytearray(16 + NAME_BYTES * nsym)
    struct.pack_into("<4sBBHII", head, 0, MAGIC, VERSION, nsym, 0, n_rows, int(interval_ms_value // 1000))
    for i, sym in enumerate(symbols):
        raw = str(sym).encode("ascii", errors="strict")
        if len(raw) > NAME_BYTES:
            raise FeedError(f"标的代码过长: {sym}")
        src = 16 + i * NAME_BYTES
        head[src:src + len(raw)] = raw
    times = np.asarray(times_sec, dtype="<u4")
    if len(times) != n_rows:
        raise FeedError("时间轴长度不一致")
    body = bytearray(times.tobytes())
    pad = (-(len(head) + len(body))) % 8
    if pad:
        body.extend(b"\x00" * pad)
    vals = [np.ascontiguousarray(columns[sym], dtype="<f8") for sym in symbols]
    for col in vals:
        if len(col) != n_rows:
            raise FeedError("价格列长度不一致")
        body.extend(col.tobytes())
    return bytes(head) + bytes(body)


def _fingerprint(cfg: AppConfig, interval: str) -> tuple[str, str | None]:
    h = hashlib.sha1()
    newest = 0
    h.update(f"feed-v{VERSION}:{interval}:{cfg.strategy.interval}:".encode())
    for sym in cfg.strategy.universe:
        path = cfg.data.klines_path(sym)
        try:
            st = path.stat()
        except OSError:
            raise FeedError(f"缺少 {sym} K 线：{path.name}，先运行 batrader fetch") from None
        if st.st_size == 0:
            raise FeedError(f"{sym} K 线为空，先运行 batrader fetch")
        h.update(f"{path.name}:{st.st_mtime_ns}:{st.st_size};".encode())
        newest = max(newest, int(st.st_mtime))
    modified = (format_datetime(datetime.fromtimestamp(newest, tz=timezone.utc), usegmt=True)
                if newest else None)
    return f'"{h.hexdigest()[:20]}"', modified


def load_series(cfg: AppConfig, interval: str) -> SeriesPayload:
    """读取/构建二进制序列；按「文件 stat + 周期」缓存字节，ETag 没变不重建。"""
    etag, modified = _fingerprint(cfg, interval)
    key = (str(cfg.path), str(cfg.data.klines_dir), interval, etag)
    with _LOCK:
        hit = _CACHE.get(key)
    if hit is not None:
        return hit
    symbols, times, cols = build_series_arrays(cfg, interval)
    step_ms = interval_ms(interval)
    data = encode_series(step_ms, symbols, times, cols)
    meta = {
        "interval": interval,
        "interval_ms": step_ms,
        "symbols": symbols,
        "rows": int(len(times)),
        "first": datetime.fromtimestamp(int(times[0]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if len(times) else None,
        "last": datetime.fromtimestamp(int(times[-1]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if len(times) else None,
        "bytes": len(data),
    }
    payload = SeriesPayload(data=data, etag=etag, modified=modified, meta=meta)
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = payload
    return payload
