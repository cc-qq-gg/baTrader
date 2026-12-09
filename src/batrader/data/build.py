"""live 抓完后的异步合成：原始 REST 行 → 合并 CSV → 校验 → 重算回测产物。

为什么不是 live 里顺手做完：合并要整文件重写、校验要读全量、回测要算几年净值，
这些放进每 300s 醒一次的交易进程会直接吃掉调仓窗口。这里只做两件轻活——
把原始行落成交接文件、起一个 detached 子进程，剩下全在子进程里跑。

交接文件只放**未填充的原始行**：页面的 K 线必须能追溯到交易所原始数据，
ffill 是回测面板的内部处理，绝不能写进归档 CSV。合并是整文件重排而不是追加，
同一时间戳以最新抓取值为准，但绝不会因为 REST 只返回尾部就把历史砍掉。

子进程单飞靠 `build.marker`（pid + started_at，TTL 900s）。起不来、合并失败、
校验不过都只写状态，绝不回传交易引擎。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from ..config import AppConfig, load_config
from ..logging_setup import AuditLog
from ..strategy.backtest import run_and_save
from .pipeline import load_panel, validate_all
from .validate import interval_ms
from .store import atomic_write_csv, build_manifest, read_json, read_klines_csv, write_json

HANDOFF_NAME = "build_handoff.json"
STATUS_NAME = "build_status.json"
MARKER_NAME = "build.marker"
MARKER_TTL_SECONDS = 900.0
COLUMNS = ["candle_begin_time", "open", "high", "low", "close", "volume"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def handoff_path(cfg: AppConfig) -> Path:
    return Path(cfg.data.state_dir) / HANDOFF_NAME


def status_path(cfg: AppConfig) -> Path:
    return Path(cfg.data.state_dir) / STATUS_NAME


def marker_path(cfg: AppConfig) -> Path:
    return Path(cfg.data.state_dir) / MARKER_NAME


def config_fingerprint(cfg: AppConfig) -> str:
    """策略/数据口径的稳定指纹：配置一改，页面就能看出这份结果是旧口径算的。"""
    st, dc = cfg.strategy, cfg.data
    payload = {
        "strategy": {
            key: getattr(st, key)
            for key in ("name", "universe", "interval", "momentum", "n", "entry", "exit",
                        "top_k", "cost_bps", "cost_bps_stress", "start", "oos_start")
        },
        "data": {
            "max_gap_multiplier": dc.max_gap_multiplier,
            "max_staleness_hours": dc.max_staleness_hours,
            "source": dc.source,
        },
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, TypeError, ValueError):
        return False
    except PermissionError:
        return True
    return True


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    df = frame[COLUMNS].copy()
    df["candle_begin_time"] = pd.to_datetime(df["candle_begin_time"])
    for col in COLUMNS[1:]:
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df.drop_duplicates(subset=["candle_begin_time"], keep="last")
    return df.sort_values("candle_begin_time").reset_index(drop=True)


def _frame_records(frame: pd.DataFrame) -> list[dict]:
    out = []
    for t, o, h, l, c, v in _normalize(frame)[COLUMNS].itertuples(index=False):
        out.append({"t": pd.Timestamp(t).isoformat(), "o": float(o), "h": float(h),
                    "l": float(l), "c": float(c), "v": float(v)})
    return out


def write_handoff(cfg: AppConfig, frames: dict[str, pd.DataFrame], *,
                  dropped: pd.Timestamp | None = None) -> Path:
    payload = {
        "generated_at": _now_iso(),
        "fingerprint": config_fingerprint(cfg),
        "dropped": str(dropped) if dropped is not None else None,
        "frames": {s: _frame_records(f) for s, f in frames.items() if f is not None and not f.empty},
    }
    path = handoff_path(cfg)
    write_json(path, payload)
    return path


def load_handoff(cfg: AppConfig) -> dict | None:
    return read_json(handoff_path(cfg), default=None)


def frames_from_handoff(handoff: dict | None) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for symbol, rows in ((handoff or {}).get("frames") or {}).items():
        if not rows:
            continue
        df = pd.DataFrame(rows).rename(
            columns={"t": "candle_begin_time", "o": "open", "h": "high",
                     "l": "low", "c": "close", "v": "volume"}
        )
        df["candle_begin_time"] = pd.to_datetime(df["candle_begin_time"])
        out[symbol] = _normalize(df)
    return out


def _mode_gap_ms(times) -> int | None:
    diffs = pd.to_datetime(times).diff().dropna()
    positive = diffs[diffs > pd.Timedelta(0)]
    return int(positive.mode().iloc[0].value // 1_000_000) if not positive.empty else None


def merge_into_klines(cfg: AppConfig, frames: dict[str, pd.DataFrame],
                      *, audit: AuditLog | None = None) -> dict[str, dict]:
    """把交接的原始行并进归档 CSV；只动交接里出现的标的，缺的标的原样保留。

    合并前先核对周期：配置改了 interval 时旧 CSV 和新行不是同一条时间网格，
    混进去会让校验/回测全部失真，所以宁可整轮拒写并标成不可修复。
    """
    report: dict[str, dict] = {}
    start = pd.Timestamp(cfg.strategy.start)
    expected_ms = interval_ms(cfg.strategy.interval)
    for symbol in cfg.strategy.universe:
        frame = frames.get(symbol)
        if frame is None or frame.empty:
            report[symbol] = {"ok": False, "error": "missing"}
            continue
        path = cfg.data.klines_path(symbol)
        existing = read_klines_csv(path)
        incoming = _normalize(frame)
        existing_gap = _mode_gap_ms(existing["candle_begin_time"]) if not existing.empty else None
        incoming_gap = _mode_gap_ms(incoming["candle_begin_time"])
        actual_gap = next((g for g in (existing_gap, incoming_gap)
                           if g is not None and g != expected_ms), None)
        if actual_gap is not None:
            report[symbol] = {"ok": False, "error": "interval_mismatch",
                              "expected_ms": expected_ms, "actual_ms": actual_gap}
            if audit:
                audit.error("build", f"{symbol} 周期 {actual_gap}ms ≠ 配置 {expected_ms}ms，拒绝合并",
                            symbol=symbol)
            continue
        known = set(existing["candle_begin_time"]) if not existing.empty else set()
        new_rows = int(sum(1 for t in incoming["candle_begin_time"] if t not in known))

        if existing.empty:
            merged = incoming
        else:
            merged = pd.concat([existing, incoming], ignore_index=True)
            merged = merged.drop_duplicates(subset=["candle_begin_time"], keep="last")
            merged = merged.sort_values("candle_begin_time").reset_index(drop=True)
        merged = merged[merged["candle_begin_time"] >= start].reset_index(drop=True)

        if existing.empty or not merged.equals(existing.reset_index(drop=True)):
            atomic_write_csv(merged, path)
            prev = read_json(cfg.data.manifest_path(symbol), default={}) or {}
            manifest = build_manifest(merged, path, symbol, cfg.strategy.interval, root=cfg.data.root)
            for key in ("source", "fetch_months", "fetch_days", "missing_days", "failed_days", "new_rows"):
                if key in prev:
                    manifest[key] = prev[key]
            manifest["source"] = cfg.data.source
            manifest["fetched_at"] = _now_iso()
            manifest["build_rows"] = new_rows
            write_json(cfg.data.manifest_path(symbol), manifest)
            if audit:
                audit.event("build", "merged", symbol=symbol, rows=int(len(merged)), new_rows=new_rows)
        report[symbol] = {
            "ok": True,
            "rows": int(len(merged)),
            "new_rows": new_rows,
            "last": merged["candle_begin_time"].max().isoformat() if not merged.empty else None,
        }
    return report


def _alignment(lasts: dict[str, str | None]) -> tuple[bool, list[str]]:
    parsed = {s: (pd.Timestamp(v) if v else None) for s, v in lasts.items()}
    missing = [s for s, v in parsed.items() if v is None]
    if missing:
        return False, missing
    newest = max(parsed.values())
    return all(v == newest for v in parsed.values()), [s for s, v in parsed.items() if v < newest]


def build_once(cfg: AppConfig, audit: AuditLog | None = None) -> dict:
    """同步执行一次合成；只返回状态，由 run/CLI 负责落盘。"""
    started = _now_iso()
    audit = audit or AuditLog(cfg.logging.dir)
    handoff = load_handoff(cfg)
    base = {"started_at": started, "finished_at": _now_iso(),
            "fingerprint": config_fingerprint(cfg)}
    if handoff is None:
        return {**base, "status": "skipped", "reason": "no_handoff"}

    frames = frames_from_handoff(handoff)
    merged = merge_into_klines(cfg, frames, audit=audit)
    missing = [s for s, r in merged.items() if r.get("error") == "missing"]
    mismatched = [s for s, r in merged.items() if r.get("error") == "interval_mismatch"]
    if mismatched:
        # 周期对不上不是这轮能修的：别跑校验/回测，也别让 after_fetch 每根 bar 再试一遍
        return {**base, "status": "blocked", "reason": "interval_mismatch",
                "retryable": False, "mismatched": mismatched, "merged": merged}
    validation = validate_all(cfg, audit)
    errors = {s: [i for i in v.get("issues", []) if i.get("severity") == "error"]
              for s, v in validation.items() if not v.get("ok")}
    lasts = {s: v.get("last") for s, v in validation.items()}
    aligned, unaligned = _alignment(lasts)
    payload = {
        **base,
        "handoff_sha": _sha(handoff_path(cfg)),
        "symbols_last": lasts,
        "missing": missing,
        "merged": merged,
    }
    if missing:
        return {**payload, "status": "blocked", "reason": "missing_symbol", "retryable": True}
    if errors:
        return {**payload, "status": "blocked", "reason": "validation",
                "validation_errors": errors, "retryable": True}
    if not aligned:
        return {**payload, "status": "blocked", "reason": "unaligned",
                "unaligned": unaligned, "retryable": True}

    try:
        result = run_and_save(cfg, load_panel(cfg))
    except Exception as exc:  # noqa: BLE001 —— 合成失败只落状态，不影响交易
        return {**payload, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
    main = result.get("main") or {}
    return {
        **payload,
        "status": "ok",
        "finished_at": _now_iso(),
        "last": main.get("last"),
        "bars": main.get("bars"),
        "total": main.get("total"),
    }


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def write_status(cfg: AppConfig, status: dict) -> Path:
    path = status_path(cfg)
    write_json(path, {**status, "written_at": _now_iso()})
    return path


def clear_marker(cfg: AppConfig, pid: int) -> None:
    marker = read_json(marker_path(cfg), default={}) or {}
    if marker.get("pid") == pid:
        marker_path(cfg).unlink(missing_ok=True)


def _should_spawn(cfg: AppConfig) -> bool:
    marker = read_json(marker_path(cfg), default={}) or {}
    pid = marker.get("pid")
    if pid is None or not _pid_alive(pid):
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(marker.get("started_at"))
    except (TypeError, ValueError):
        return True
    return age.total_seconds() > MARKER_TTL_SECONDS


def _spawn(cfg: AppConfig) -> dict:
    proc = subprocess.Popen(
        [sys.executable, "-m", "batrader.data.build", str(cfg.path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    started = _now_iso()
    write_json(marker_path(cfg), {"pid": proc.pid, "started_at": started})
    return {"pid": proc.pid, "started_at": started}


def _blocked_for_config(cfg: AppConfig) -> bool:
    """周期不匹配在配置指纹不变时不会自愈：退避，等人工换回周期或清理归档。"""
    status = read_json(status_path(cfg), default={}) or {}
    return (status.get("status") == "blocked"
            and status.get("reason") == "interval_mismatch"
            and status.get("fingerprint") == config_fingerprint(cfg))


def _has_new(frames: dict[str, pd.DataFrame], local_last: dict[str, pd.Timestamp] | None) -> bool:
    if local_last is None:
        return True
    for symbol, frame in frames.items():
        if frame is None or frame.empty:
            continue
        newest = pd.Timestamp(frame["candle_begin_time"].max())
        prev = local_last.get(symbol)
        if prev is None or newest > pd.Timestamp(prev):
            return True
    return False


def after_fetch(cfg: AppConfig, frames: dict[str, pd.DataFrame], *,
                local_last: dict[str, pd.Timestamp] | None = None,
                dropped: pd.Timestamp | None = None,
                audit: AuditLog | None = None) -> dict:
    """抓完后的交接点：没有新 bar 就不折腾，有就落交接并起子进程。永不抛。"""
    frames = {s: f for s, f in (frames or {}).items() if f is not None and not f.empty}
    if not frames:
        return {"ok": False, "reason": "no_frames"}
    if _blocked_for_config(cfg):
        if audit:
            audit.event("build", "skipped", reason="blocked_interval_mismatch")
        return {"ok": False, "reason": "blocked_interval_mismatch"}
    if not _has_new(frames, local_last):
        return {"ok": False, "reason": "no_new_rows"}
    if not _should_spawn(cfg):
        return {"ok": False, "reason": "already_running"}
    try:
        path = write_handoff(cfg, frames, dropped=dropped)
    except Exception as exc:  # noqa: BLE001
        if audit:
            audit.event("build", "handoff_error", error=f"{type(exc).__name__}: {exc}")
        return {"ok": False, "reason": "handoff_error", "error": str(exc)}
    try:
        spawned = _spawn(cfg)
    except Exception as exc:  # noqa: BLE001 —— 起不来也不能回传交易路径
        if audit:
            audit.event("build", "spawn_error", error=f"{type(exc).__name__}: {exc}")
        return {"ok": False, "reason": "spawn_error", "error": str(exc), "handoff": str(path)}
    if audit:
        audit.event("build", "spawned", pid=spawned["pid"], handoff=str(path.name))
    return {"ok": True, "handoff": str(path), **spawned}


def run(cfg_path) -> int:
    """子进程入口：`python -m batrader.data.build <config/strategy.toml>`。"""
    cfg = load_config(cfg_path)
    audit = AuditLog(cfg.logging.dir)
    try:
        status = build_once(cfg, audit)
    except Exception as exc:  # noqa: BLE001
        status = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    write_status(cfg, status)
    clear_marker(cfg, os.getpid())
    return 0 if status.get("status") in ("ok", "skipped") else 1


if __name__ == "__main__":
    raise SystemExit(run(Path(sys.argv[1])))
