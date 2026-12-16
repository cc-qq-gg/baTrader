"""数据流水线：抓取 → 合并落盘 → 清单 → 校验 → 关闭价面板。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from ..config import AppConfig
from ..logging_setup import AuditLog
from . import vision
from .store import (
    atomic_write_csv,
    build_manifest,
    ensure_dirs,
    read_json,
    read_klines_csv,
    write_json,
)
from .validate import interval_mismatch_ms, interval_ms, validate_klines


_REST_COLUMNS = ["ts", "open", "high", "low", "close", "volume", "close_time"]


def _interval_mismatch(df: pd.DataFrame, expected_ms: int) -> int | None:
    if df.empty or len(df) < 2:
        return None
    return interval_mismatch_ms(df["candle_begin_time"], expected_ms)


def _interval_mismatch_error(symbol: str, actual_ms: int | None, cfg: AppConfig) -> str:
    expected_ms = interval_ms(cfg.strategy.interval)
    return (f"interval_mismatch: {symbol} 现有 K 线周期 {actual_ms}ms ≠ 配置 "
            f"{cfg.strategy.interval}（{expected_ms}ms），先运行 batrader fetch --full")


def _rest_frame(rows: list[list]) -> pd.DataFrame:
    """REST klines → DataFrame；保留第 7 列 closeTime 用于判断是否已收盘。"""
    if not rows:
        return pd.DataFrame(columns=[*vision.COLUMNS, "close_time"])
    df = pd.DataFrame([r[:7] for r in rows], columns=_REST_COLUMNS)
    for col in ("open", "high", "low", "close", "volume", "close_time"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["candle_begin_time"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_localize(None)
    df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True).dt.tz_localize(None)
    df = df.dropna(subset=["open", "high", "low", "close"])
    return df[[*vision.COLUMNS, "close_time"]].reset_index(drop=True)


def _server_time_ms(client, base: str) -> int | None:
    """交易所服务器时间（毫秒）；失败返回 None，由调用方退回本机时钟。"""
    try:
        resp = client.get(f"{base}/api/v3/time")
        resp.raise_for_status()
        return int(resp.json()["serverTime"])
    except Exception:
        return None


def fetch_recent(
    cfg: AppConfig,
    audit: AuditLog,
    *,
    symbols: list[str] | None = None,
    limit: int = 500,
    client=None,
    now: datetime | None = None,
) -> dict:
    """从 Binance 公共 REST 补最新已收盘 bar。

    Vision 日包次日才发布（最坏滞后近 28h），页面/回测在发布前会落后一到两根 bar；
    这里用同一个公共域 /api/v3/klines 取已收盘 bar，只追加比本地更新的时间戳，
    不重写归档历史（Vision 后续发布时仍以归档为准）。
    """
    universe = symbols or cfg.strategy.universe
    ensure_dirs(cfg.data.klines_dir, cfg.data.manifest_dir)
    own_client = client is None
    client = client or vision.build_client(proxy=cfg.execution.proxy)
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    step = pd.Timedelta(milliseconds=interval_ms(cfg.strategy.interval))
    expected_ms = interval_ms(cfg.strategy.interval)
    base = (cfg.execution.data_api_base or "https://data-api.binance.vision").rstrip("/")
    report: dict[str, dict] = {}

    try:
        # 交易所时钟可用时按 closeTime 精确过滤；不可用时丢弃最新一根（进行中）。
        # 两种路径都不把未收盘 bar 当收盘，时钟误差最多退化为晚一根。
        server_ms = _server_time_ms(client, base)
        asof: pd.Timestamp | None
        if server_ms is not None:
            asof = pd.Timestamp(server_ms, unit="ms")
            local_ts = pd.Timestamp(now)
            local_ms = int((local_ts.tz_localize("UTC") if local_ts.tzinfo is None else local_ts).timestamp() * 1000)
            audit.event("fetch", "clock", server_time=str(asof), offset_ms=int(server_ms - local_ms))
        else:
            asof = None
            audit.event("fetch", "drop_last", reason="server_time_unavailable")
        clock_mode = "server" if asof is not None else "drop_last"

        for symbol in universe:
            path = cfg.data.klines_path(symbol)
            existing = read_klines_csv(path)
            mismatch = _interval_mismatch(existing, expected_ms)
            if mismatch is not None:
                msg = _interval_mismatch_error(symbol, mismatch, cfg)
                audit.error("fetch", msg, symbol=symbol)
                report[symbol] = {"ok": False, "error": msg, "reason": "interval_mismatch"}
                continue
            try:
                resp = client.get(
                    f"{base}/api/v3/klines",
                    params={"symbol": symbol, "interval": cfg.strategy.interval, "limit": limit},
                )
                resp.raise_for_status()
                new = _rest_frame(resp.json())
            except Exception as exc:
                audit.error("fetch", f"{symbol} REST 补数失败: {exc}", symbol=symbol)
                report[symbol] = {"ok": False, "error": str(exc)}
                continue

            if asof is not None:
                # closeTime 缺失时用 open+step-1ms 兜底；严格小于服务器时间才算收盘
                close_ts = new["close_time"].fillna(
                    new["candle_begin_time"] + step - pd.Timedelta(milliseconds=1)
                )
                new = new[close_ts < asof]
            else:
                new = new.iloc[:-1]
            if not existing.empty:
                new = new[new["candle_begin_time"] > existing["candle_begin_time"].max()]
            if new.empty:
                report[symbol] = {
                    "ok": True,
                    "rest_rows": 0,
                    "rows": int(len(existing)),
                    "asof": str(asof) if asof is not None else None,
                    "clock": clock_mode,
                    "first": str(existing["candle_begin_time"].min()) if not existing.empty else None,
                    "last": str(existing["candle_begin_time"].max()) if not existing.empty else None,
                }
                continue

            new = new[vision.COLUMNS]
            merged = pd.concat([existing, new], ignore_index=True)
            merged = merged.drop_duplicates(subset=["candle_begin_time"], keep="last")
            merged = merged.sort_values("candle_begin_time").reset_index(drop=True)
            atomic_write_csv(merged, path)

            prev = read_json(cfg.data.manifest_path(symbol), default={}) or {}
            manifest = build_manifest(merged, path, symbol, cfg.strategy.interval, root=cfg.data.root)
            for key in ("source", "fetch_months", "fetch_days", "missing_days", "failed_days", "new_rows"):
                if key in prev:
                    manifest[key] = prev[key]
            manifest["source"] = cfg.data.source
            manifest["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            manifest["rest_rows"] = int(len(new))
            manifest["rest_last"] = str(new["candle_begin_time"].max())
            manifest["rest_asof"] = str(asof) if asof is not None else None
            write_json(cfg.data.manifest_path(symbol), manifest)
            audit.event("fetch", "recent", symbol=symbol, rest_rows=int(len(new)), last=manifest["last"])
            report[symbol] = {
                "ok": True, "rest_rows": int(len(new)), "asof": str(asof) if asof is not None else None,
                "clock": clock_mode, **manifest,
            }
    finally:
        if own_client:
            client.close()
    return report


def fetch_all(
    cfg: AppConfig,
    audit: AuditLog,
    *,
    full: bool = False,
    symbols: list[str] | None = None,
    client=None,
    recent: bool = True,
) -> dict:
    universe = symbols or cfg.strategy.universe
    ensure_dirs(cfg.data.raw_dir, cfg.data.klines_dir, cfg.data.manifest_dir)
    own_client = client is None
    client = client or vision.build_client(proxy=cfg.execution.proxy)
    today = datetime.now(timezone.utc).date()
    end = today + timedelta(days=1)
    report: dict[str, dict] = {}
    expected_ms = interval_ms(cfg.strategy.interval)

    try:
        for symbol in universe:
            path = cfg.data.klines_path(symbol)
            existing = pd.DataFrame()
            start = date.fromisoformat(cfg.strategy.start)
            if not full and path.exists():
                existing = read_klines_csv(path)
                mismatch = _interval_mismatch(existing, expected_ms)
                if mismatch is not None:
                    msg = _interval_mismatch_error(symbol, mismatch, cfg)
                    audit.error("fetch", msg, symbol=symbol)
                    report[symbol] = {"ok": False, "error": msg, "reason": "interval_mismatch"}
                    continue
                if not existing.empty:
                    last = existing["candle_begin_time"].max()
                    # 回溯一个月，覆盖月包晚发布/边界修正
                    start = max(start, (last - pd.Timedelta(days=45)).date())

            audit.event(
                "fetch",
                "start",
                symbol=symbol,
                interval=cfg.strategy.interval,
                start=str(start),
                end=str(end),
                full=full,
            )
            try:
                new_df, stats = vision.fetch_symbol(
                    client,
                    base=cfg.data.vision_base,
                    symbol=symbol,
                    interval=cfg.strategy.interval,
                    start=start,
                    end=end,
                    raw_dir=cfg.data.raw_dir,
                    log=lambda m: audit.event("fetch", "progress", message=m),
                    today=today,
                )
            except Exception as exc:
                audit.error("fetch", f"{symbol} 抓取失败: {exc}", symbol=symbol)
                report[symbol] = {"ok": False, "error": str(exc)}
                continue

            if existing.empty:
                merged = new_df
            else:
                merged = pd.concat([existing, new_df], ignore_index=True)
                merged = merged.drop_duplicates(subset=["candle_begin_time"], keep="last")
                merged = merged[merged["candle_begin_time"] >= pd.Timestamp(cfg.strategy.start)]
                merged = merged.sort_values("candle_begin_time").reset_index(drop=True)

            atomic_write_csv(merged, path)
            manifest = build_manifest(merged, path, symbol, cfg.strategy.interval, root=cfg.data.root)
            manifest.update(
                {
                    "source": cfg.data.source,
                    "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "fetch_months": stats["months"],
                    "fetch_days": stats["days"],
                    "missing_days": stats["missing_days"][-10:],
                    "failed_days": stats["failed_days"][-10:],
                    "new_rows": int(len(new_df)),
                }
            )
            write_json(cfg.data.manifest_path(symbol), manifest)
            audit.event("clean", "merged", **manifest)
            report[symbol] = {"ok": True, **manifest}

        if recent:
            top = fetch_recent(cfg, audit, symbols=universe, client=client)
            for sym, r in top.items():
                if sym not in report:
                    continue
                report[sym]["rest_rows"] = r.get("rest_rows", 0)
                if r.get("ok") and r.get("last"):
                    report[sym]["last"] = r.get("last")
                elif not r.get("ok"):
                    report[sym]["rest_error"] = r.get("error")
    finally:
        if own_client:
            client.close()

    audit.event("fetch", "done", symbols=universe, report={k: {"ok": v.get("ok"), "rows": v.get("rows")} for k, v in report.items()})
    return report


def validate_all(cfg: AppConfig, audit: AuditLog, *, now: datetime | None = None) -> dict:
    report: dict[str, dict] = {}
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    for symbol in cfg.strategy.universe:
        path = cfg.data.klines_path(symbol)
        df = read_klines_csv(path)
        res = validate_klines(
            df,
            cfg.strategy.interval,
            now=now,
            max_gap_multiplier=cfg.data.max_gap_multiplier,
            max_staleness_hours=cfg.data.max_staleness_hours,
            expected_start=cfg.strategy.start,
        )
        report[symbol] = res
        audit.event("validate", "result", symbol=symbol, **res)
    out_path = cfg.data.manifest_dir / "validation.json"
    write_json(
        out_path,
        {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "symbols": report},
    )
    return report


def load_panel(cfg: AppConfig, *, limit_ffill: int = 6,
               last_times: dict[str, pd.Timestamp] | None = None) -> pd.DataFrame:
    """加载各标的收盘价，按时间外连接并对短缺口前向填充。

    last_times 非空时回填每个标的**填充前**的最后一根实际 bar：ffill 会把旧价
    延续到更新的时间戳，单看 panel 无法判断某个标的其实已经掉队。
    """
    closes = {}
    expected_ms = interval_ms(cfg.strategy.interval)
    for symbol in cfg.strategy.universe:
        df = read_klines_csv(cfg.data.klines_path(symbol))
        if df.empty:
            continue
        mismatch = _interval_mismatch(df, expected_ms)
        if mismatch is not None:
            raise RuntimeError(_interval_mismatch_error(symbol, mismatch, cfg))
        if last_times is not None:
            last_times[symbol] = pd.Timestamp(df["candle_begin_time"].max())
        s = df.set_index("candle_begin_time")["close"].astype(float)
        s = s[~s.index.duplicated(keep="last")].sort_index()
        closes[symbol] = s

    if not closes:
        raise RuntimeError("没有任何本地 K 线，先运行 batrader fetch")

    panel = pd.DataFrame(closes).sort_index()
    panel = panel.ffill(limit=limit_ffill)
    panel = panel[panel.index >= pd.Timestamp(cfg.strategy.start)]
    # 去掉所有标的同时缺失的行
    panel = panel.dropna(how="all")
    return panel


def data_status(cfg: AppConfig) -> list[dict]:
    rows = []
    for symbol in cfg.strategy.universe:
        m = read_json(cfg.data.manifest_path(symbol), default={}) or {}
        rows.append({"symbol": symbol, **m})
    return rows
