"""K 线完整性校验：时间网格、缺口、重复、OHLC 合法性、时效性。"""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd

INTERVAL_MS = {
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "6h": 6 * 60 * 60_000,
    "8h": 8 * 60 * 60_000,
    "12h": 12 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}


def interval_ms(interval: str) -> int:
    if interval not in INTERVAL_MS:
        raise ValueError(f"未知 K 线周期: {interval}")
    return INTERVAL_MS[interval]


def mode_gap_ms(times) -> int | None:
    """相邻时间戳的正间隔众数（毫秒）；不足两根返回 None。"""
    s = pd.Series(pd.to_datetime(times)).reset_index(drop=True)
    diffs = s.diff().dropna()
    positive = diffs[diffs > pd.Timedelta(0)]
    return int(positive.mode().iloc[0].value // 1_000_000) if not positive.empty else None


def interval_mismatch_ms(times, expected_ms: int) -> int | None:
    """时间序列与期望周期不一致时返回检测到的间隔，否则 None。

    同时核对众数间隔与 epoch 对齐：换周期后残留的旧周期行既可能间隔不同，
    也可能落在新周期的非整点位置（如 6h 网格上的 16:00/20:00）。
    """
    actual = mode_gap_ms(times)
    if actual is not None and actual != expected_ms:
        return actual
    epoch_ms = pd.Series(pd.to_datetime(times)).astype("datetime64[ms]").astype("int64")
    if bool((epoch_ms % expected_ms != 0).any()):
        # 众数间隔恰好等于期望时仍可能有部分旧周期行落在网格外；用 -1 表示非等距偏移
        return actual if actual is not None and actual != expected_ms else -1
    return None


def is_on_grid(ts, step_ms: int) -> bool:
    """单个时间戳是否落在 epoch 对齐的当前周期网格上。"""
    epoch_ms = int(pd.Timestamp(ts).value // 1_000_000)
    return epoch_ms % step_ms == 0


def validate_klines(
    df: pd.DataFrame,
    interval: str,
    *,
    now: datetime | None = None,
    max_gap_multiplier: float = 1.5,
    max_staleness_hours: float = 9.0,
    expected_start: str | None = None,
) -> dict:
    """返回 {ok, rows, first, last, issues:[{severity,code,detail}], gaps, staleness_hours}."""
    step = interval_ms(interval)
    issues: list[dict] = []
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)

    if df is None or df.empty:
        return {
            "ok": False,
            "rows": 0,
            "first": None,
            "last": None,
            "issues": [{"severity": "error", "code": "empty", "detail": "无数据"}],
            "gaps": [],
            "staleness_hours": None,
        }

    times = pd.to_datetime(df["candle_begin_time"]).reset_index(drop=True)

    dup = int(times.duplicated().sum())
    if dup:
        issues.append({"severity": "error", "code": "duplicate_timestamps", "detail": f"{dup} 个重复时间戳"})

    if not times.is_monotonic_increasing:
        issues.append({"severity": "error", "code": "not_monotonic", "detail": "时间戳非递增"})

    # 时间网格对齐（统一到毫秒，避免 pandas 时间精度差异）
    epoch_ms = times.astype("datetime64[ms]").astype("int64")
    off_grid = int((epoch_ms % step != 0).sum())
    if off_grid:
        issues.append({"severity": "error", "code": "off_grid", "detail": f"{off_grid} 根不在 {interval} 网格上"})

    diffs = times.diff().dropna()
    positive = diffs[diffs > pd.Timedelta(0)]
    if not positive.empty:
        mode = positive.mode().iloc[0]
        if mode != pd.Timedelta(milliseconds=step):
            issues.append(
                {
                    "severity": "error",
                    "code": "wrong_mode_interval",
                    "detail": f"众数间隔 {mode}，期望 {step} ms",
                }
            )

    gap_limit = pd.Timedelta(milliseconds=step * max_gap_multiplier)
    gaps = []
    for i, d in enumerate(diffs):
        if d > gap_limit:
            gaps.append(
                {
                    "after": str(times.iloc[i]),
                    "before": str(times.iloc[i + 1]),
                    "gap_hours": round(d.total_seconds() / 3600, 2),
                }
            )
    if gaps:
        issues.append({"severity": "warn", "code": "gaps", "detail": f"{len(gaps)} 处缺口（> {gap_limit}）"})

    # OHLC 合法性
    o, h, l, c = (pd.to_numeric(df[k], errors="coerce") for k in ("open", "high", "low", "close"))
    bad_px = int(((o <= 0) | (h <= 0) | (l <= 0) | (c <= 0)).sum())
    if bad_px:
        issues.append({"severity": "error", "code": "non_positive_price", "detail": f"{bad_px} 行价格 <= 0"})
    bad_hl = int(((h < l) | (h < o) | (h < c) | (l > o) | (l > c)).sum())
    if bad_hl:
        issues.append({"severity": "error", "code": "ohlc_inconsistent", "detail": f"{bad_hl} 行 OHLC 不自洽"})
    if "volume" in df:
        bad_vol = int((pd.to_numeric(df["volume"], errors="coerce") < 0).sum())
        if bad_vol:
            issues.append({"severity": "warn", "code": "negative_volume", "detail": f"{bad_vol} 行成交量为负"})
    nan_rows = int(pd.to_numeric(df["close"], errors="coerce").isna().sum())
    if nan_rows:
        issues.append({"severity": "error", "code": "nan_close", "detail": f"{nan_rows} 行收盘价缺失"})

    # 时效性
    last = times.iloc[-1].to_pydatetime()
    staleness_hours = (now - last).total_seconds() / 3600
    if staleness_hours > max_staleness_hours:
        issues.append(
            {
                "severity": "warn",
                "code": "stale",
                "detail": f"末根距今 {staleness_hours:.1f}h > {max_staleness_hours}h",
            }
        )

    # 覆盖率（可选）
    if expected_start:
        exp_start = pd.Timestamp(expected_start)
        if times.iloc[0] > exp_start + pd.Timedelta(milliseconds=step):
            issues.append(
                {
                    "severity": "warn",
                    "code": "late_start",
                    "detail": f"首根 {times.iloc[0]} 晚于配置起点 {exp_start}",
                }
            )

    errors = [i for i in issues if i["severity"] == "error"]
    return {
        "ok": not errors,
        "rows": int(len(df)),
        "first": str(times.iloc[0]),
        "last": str(times.iloc[-1]),
        "mode_gap_ms": int(positive.mode().iloc[0].value // 1_000_000) if not positive.empty else None,
        "gaps": gaps[:50],
        "gap_count": len(gaps),
        "staleness_hours": round(staleness_hours, 2),
        "issues": issues,
    }
