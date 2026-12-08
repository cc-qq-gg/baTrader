"""CSV 落盘：原子写、清单（sha256/行数/首末时间/缺口）。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pandas as pd

COLUMNS = ["candle_begin_time", "open", "high", "low", "close", "volume"]


def ensure_dirs(*paths: Path) -> None:
    for p in paths:
        Path(p).mkdir(parents=True, exist_ok=True)


def atomic_write_csv(df: pd.DataFrame, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, path)


def read_klines_csv(path: Path) -> pd.DataFrame:
    path = Path(path)
    if not path.exists():
        return pd.DataFrame(columns=COLUMNS)
    df = pd.read_csv(path)
    df["candle_begin_time"] = pd.to_datetime(df["candle_begin_time"])
    return df


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, obj: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def display_path(path: Path, root: Path | None = None) -> str:
    """清单与审计里只写项目内相对路径，避免泄露本机绝对路径。"""
    path = Path(path)
    if root is not None:
        try:
            return path.resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            pass
    return str(path)


def build_manifest(df: pd.DataFrame, path: Path, symbol: str, interval: str,
                   root: Path | None = None) -> dict:
    if df.empty:
        return {
            "symbol": symbol,
            "interval": interval,
            "rows": 0,
            "first": None,
            "last": None,
            "sha256": None,
        }
    times = pd.to_datetime(df["candle_begin_time"])
    diffs = times.diff().dropna()
    mode_gap = int(diffs.value_counts().idxmax().value // 1_000_000) if not diffs.empty else None
    return {
        "symbol": symbol,
        "interval": interval,
        "path": display_path(path, root),
        "rows": int(len(df)),
        "first": times.min().isoformat(),
        "last": times.max().isoformat(),
        "mode_gap_ms": mode_gap,
        "sha256": sha256_file(path),
    }
