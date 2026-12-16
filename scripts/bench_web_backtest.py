#!/usr/bin/env python3
"""性能基准：纯前端 JS 回测引擎 vs Python 回测引擎，以及 BTRD 数据传输体积。

用法：
    .venv/bin/python scripts/bench_web_backtest.py
    .venv/bin/python scripts/bench_web_backtest.py --out data/backtest/benchmark.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from batrader.config import load_config  # noqa: E402
from batrader.strategy.backtest import run_backtest  # noqa: E402
from batrader.web import feed  # noqa: E402

NODE_BENCH = r"""
'use strict';
const fs = require('fs');
const path = require('path');
const [, , btPath, jobPath, outPath] = process.argv;
const BT = require(path.resolve(btPath));
const job = JSON.parse(fs.readFileSync(jobPath, 'utf8'));

function stats(arr) {
  arr = arr.slice().sort((a, b) => a - b);
  const sum = arr.reduce((a, b) => a + b, 0);
  return {
    n: arr.length,
    min: +arr[0].toFixed(3),
    p50: +arr[Math.floor(arr.length / 2)].toFixed(3),
    mean: +(sum / arr.length).toFixed(3),
    max: +arr[arr.length - 1].toFixed(3),
  };
}

function medianTime(fn, iters) {
  fn(); // warmup
  const times = [];
  for (let i = 0; i < iters; i += 1) {
    const t0 = process.hrtime.bigint();
    fn(i);
    times.push(Number(process.hrtime.bigint() - t0) / 1e6);
  }
  return times;
}

const out = {};
for (const [interval, bufPath] of Object.entries(job.buffers)) {
  const raw = fs.readFileSync(bufPath);
  const ab = raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength);

  const parseTimes = medianTime(() => BT.parseSeries(ab), job.iters);
  const series = BT.parseSeries(ab);

  const panelTimes = medianTime(() => BT.buildPanel(series, job.symbols, job.start_ms, 6), job.iters);
  const panel = BT.buildPanel(series, job.symbols, job.start_ms, 6);

  const cfg = {
    interval,
    n: job.n,
    entry: job.entry,
    exit: job.exit,
    top_k: job.top_k,
    oos_start_ms: job.oos_start_ms,
  };
  const engineTimes = medianTime(() => BT.runBacktest(panel, cfg, job.cost_bps), job.iters);
  const firstRunTimes = medianTime(
    () => BT.runBacktest(BT.buildPanel(series, job.symbols, job.start_ms, 6), cfg, job.cost_bps),
    job.iters,
  );
  out[interval] = {
    parse_series_ms: stats(parseTimes),
    build_panel_ms: stats(panelTimes),
    run_backtest_ms: stats(engineTimes),
    first_run_build_and_engine_ms: stats(firstRunTimes),
  };
}
fs.writeFileSync(outPath, JSON.stringify(out, null, 2));
"""


def panel_from_feed(cfg, interval: str) -> pd.DataFrame:
    all_syms, times, cols = feed.build_series_arrays(cfg, interval)
    df = pd.DataFrame({s: cols[s] for s in all_syms}, index=pd.to_datetime(times, unit="s"))
    df = df.ffill(limit=6)
    df = df[df.index >= pd.Timestamp(cfg.strategy.start)]
    df = df.dropna(how="all")
    return df[list(cfg.strategy.universe)]


def stats(times: list[float]) -> dict:
    t = sorted(times)
    return {
        "n": len(t),
        "min": round(t[0], 3),
        "p50": round(statistics.median(t), 3),
        "mean": round(statistics.fmean(t), 3),
        "max": round(t[-1], 3),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config" / "strategy.toml"))
    ap.add_argument("--node", default="node")
    ap.add_argument("--iters", type=int, default=30)
    ap.add_argument("--out", default=str(ROOT / "data" / "backtest" / "benchmark.json"))
    args = ap.parse_args()

    cfg = load_config(args.config)
    intervals = feed.supported_intervals(cfg)
    backtest_js = ROOT / "src" / "batrader" / "web" / "static" / "backtest.js"
    start_ms = int(pd.Timestamp(cfg.strategy.start, tz="UTC").timestamp() * 1000)
    oos_ms = int(pd.Timestamp(cfg.strategy.oos_start, tz="UTC").timestamp() * 1000)

    delivery = {}
    with tempfile.TemporaryDirectory(prefix="batrader-bench-") as td:
        td_path = Path(td)
        buffers = {}
        for interval in intervals:
            payload = feed.load_series(cfg, interval)
            buf_path = td_path / f"series_{interval}.bin"
            buf_path.write_bytes(payload.data)
            buffers[interval] = str(buf_path)
            delivery[interval] = {
                "rows": payload.meta["rows"],
                "symbols": len(cfg.strategy.universe),
                "interval_ms": payload.meta["interval_ms"],
                "btrd_bytes": len(payload.data),
                "gzip_bytes": len(gzip.compress(payload.data, compresslevel=6)),
            }

        job = {
            "buffers": buffers,
            "symbols": list(cfg.strategy.universe),
            "start_ms": start_ms,
            "oos_start_ms": oos_ms,
            "n": cfg.strategy.n,
            "entry": cfg.strategy.entry,
            "exit": cfg.strategy.exit,
            "top_k": cfg.strategy.top_k,
            "cost_bps": float(cfg.strategy.cost_bps),
            "iters": args.iters,
        }
        job_path = td_path / "job.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        runner_path = td_path / "bench.js"
        runner_path.write_text(NODE_BENCH, encoding="utf-8")
        js_out = td_path / "js.json"
        proc = subprocess.run(
            [args.node, str(runner_path), str(backtest_js), str(job_path), str(js_out)],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode != 0:
            print(proc.stdout)
            print(proc.stderr, file=sys.stderr)
            raise SystemExit(f"Node 基准进程失败（exit={proc.returncode}）")
        js_bench = json.loads(js_out.read_text(encoding="utf-8"))

    py_bench = {}
    for interval in intervals:
        panel = panel_from_feed(cfg, interval)
        scfg = replace(cfg.strategy, interval=interval, universe=list(cfg.strategy.universe))
        run_backtest(panel, scfg)  # warmup
        times = []
        for _ in range(args.iters):
            t0 = time.perf_counter()
            run_backtest(panel, scfg)
            times.append((time.perf_counter() - t0) * 1000)
        py_bench[interval] = {"bars": int(len(panel)), "run_backtest_ms": stats(times)}

    speedup = {}
    for interval in intervals:
        p = py_bench[interval]["run_backtest_ms"]["p50"]
        j = js_bench[interval]["run_backtest_ms"]["p50"]
        speedup[interval] = round(p / j, 2) if j > 0 else None

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "strategy": cfg.strategy.name,
        "iters": args.iters,
        "platform": {
            "python": sys.version.split()[0],
            "pandas": pd.__version__,
            "numpy": np.__version__,
        },
        "delivery": delivery,
        "js": js_bench,
        "python": py_bench,
        "speedup_p50_python_over_js": speedup,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"性能基准（每项 {args.iters} 次，单位 ms）")
    for iv in intervals:
        d = delivery[iv]
        j = js_bench[iv]
        p = py_bench[iv]
        print(
            f"  {iv}: rows={d['rows']} BTRD={d['btrd_bytes']}B gzip={d['gzip_bytes']}B | "
            f"JS engine p50={j['run_backtest_ms']['p50']}ms (build panel {j['build_panel_ms']['p50']}ms, "
            f"首次 {j['first_run_build_and_engine_ms']['p50']}ms) | "
            f"Python p50={p['run_backtest_ms']['p50']}ms | 加速 {speedup[iv]}×"
        )
    print(f"结果写入 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
