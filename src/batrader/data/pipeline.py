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
from .validate import interval_ms, validate_klines


def _rest_frame(rows: list[list]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=vision.COLUMNS)
    df = pd.DataFrame([r[:6] for r in rows], columns=["ts", "open", "high", "low", "close", "volume"])
    for col in vision.COLUMNS[1:]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["candle_begin_time"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_localize(None)
    df = df.dropna(subset=["open", "high", "low", "close"])
    return df[vision.COLUMNS].reset_index(drop=True)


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
    base = (cfg.execution.data_api_base or "https://data-api.binance.vision").rstrip("/")
    report: dict[str, dict] = {}

    try:
        for symbol in universe:
            path = cfg.data.klines_path(symbol)
            existing = read_klines_csv(path)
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

            new = new[(new["candle_begin_time"] + step) <= pd.Timestamp(now)]
            if not existing.empty:
                new = new[new["candle_begin_time"] > existing["candle_begin_time"].max()]
            if new.empty:
                report[symbol] = {
                    "ok": True,
                    "rest_rows": 0,
                    "rows": int(len(existing)),
                    "first": str(existing["candle_begin_time"].min()) if not existing.empty else None,
                    "last": str(existing["candle_begin_time"].max()) if not existing.empty else None,
                }
                continue

            merged = pd.concat([existing, new], ignore_index=True)
            merged = merged.drop_duplicates(subset=["candle_begin_time"], keep="last")
            merged = merged.sort_values("candle_begin_time").reset_index(drop=True)
            atomic_write_csv(merged, path)

            prev = read_json(cfg.data.manifest_path(symbol), default={}) or {}
            manifest = build_manifest(merged, path, symbol, cfg.strategy.interval)
            for key in ("source", "fetch_months", "fetch_days", "missing_days", "failed_days", "new_rows"):
                if key in prev:
                    manifest[key] = prev[key]
            manifest["source"] = cfg.data.source
            manifest["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            manifest["rest_rows"] = int(len(new))
            manifest["rest_last"] = str(new["candle_begin_time"].max())
            write_json(cfg.data.manifest_path(symbol), manifest)
            audit.event("fetch", "recent", symbol=symbol, rest_rows=int(len(new)), last=manifest["last"])
            report[symbol] = {"ok": True, "rest_rows": int(len(new)), **manifest}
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

    try:
        for symbol in universe:
            path = cfg.data.klines_path(symbol)
            existing = pd.DataFrame()
            start = date.fromisoformat(cfg.strategy.start)
            if not full and path.exists():
                existing = read_klines_csv(path)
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
            manifest = build_manifest(merged, path, symbol, cfg.strategy.interval)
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


def load_panel(cfg: AppConfig, *, limit_ffill: int = 6) -> pd.DataFrame:
    """加载各标的收盘价，按时间外连接并对短缺口前向填充。"""
    closes = {}
    for symbol in cfg.strategy.universe:
        df = read_klines_csv(cfg.data.klines_path(symbol))
        if df.empty:
            continue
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
