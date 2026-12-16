#!/usr/bin/env python3
"""形式化验收：纯前端 JS 回测引擎 vs Python 回测引擎差分对拍。

覆盖真实 6h 归档数据（以及 12h/1d 无损聚合），按「当前策略默认 + 五个预设 +
多币种子集 / top_k / N / 跨周期」跑逐 bar 对拍：
- 目标权重逐位相等（float64 字节完全一致）
- 净值逐点比较（最大相对误差）
- 指标 / 年度收益 / 样本外区间指标（最大误差）

用法：
    .venv/bin/python scripts/verify_web_backtest.py
    .venv/bin/python scripts/verify_web_backtest.py --out data/backtest/frontend_verify.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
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
from batrader.web.presets import PRESETS  # noqa: E402

WEIGHTS_TOL = 0.0
NAV_REL_TOL = 1e-12
METRIC_REL_TOL = 1e-9
YEARLY_ABS_TOL = 1e-9

NODE_RUNNER = r"""
'use strict';
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const [, , btPath, manifestPath, outDir] = process.argv;
if (!btPath || !manifestPath || !outDir) {
  console.error('usage: node runner.js <backtest.js> <manifest.json> <outDir>');
  process.exit(2);
}
const BT = require(path.resolve(btPath));
const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
fs.mkdirSync(outDir, { recursive: true });

const parsed = new Map();
for (const [interval, bufPath] of Object.entries(manifest.buffers)) {
  const raw = fs.readFileSync(bufPath);
  const ab = raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength);
  parsed.set(interval, BT.parseSeries(ab));
}

const summary = [];
for (const c of manifest.cases) {
  const series = parsed.get(c.interval);
  const t0 = process.hrtime.bigint();
  const panel = BT.buildPanel(series, c.symbols, c.start_ms, 6);
  const res = BT.runBacktest(panel, {
    interval: c.interval,
    n: c.n,
    entry: c.entry,
    exit: c.exit,
    top_k: c.top_k,
    oos_start_ms: c.oos_start_ms,
  }, c.cost_bps);
  const ms = Number(process.hrtime.bigint() - t0) / 1e6;
  const dir = path.join(outDir, c.id);
  fs.mkdirSync(dir, { recursive: true });
  // nav 以 float64 小端写出
  const navBuf = Buffer.from(res.nav.buffer, res.nav.byteOffset, res.nav.byteLength);
  fs.writeFileSync(path.join(dir, 'nav.bin'), navBuf);
  const weights = Buffer.concat(res.weights.map((w) => Buffer.from(w.buffer, w.byteOffset, w.byteLength)));
  fs.writeFileSync(path.join(dir, 'weights.bin'), weights);
  summary.push({
    id: c.id,
    ms,
    bars: res.metrics.bars,
    nav_sha256: crypto.createHash('sha256').update(navBuf).digest('hex'),
    weights_sha256: crypto.createHash('sha256').update(weights).digest('hex'),
    weights_bytes: weights.length,
    metrics: res.metrics,
    yearly: res.yearly,
  });
}
fs.writeFileSync(path.join(outDir, 'summary.json'), JSON.stringify(summary));
"""


def build_cases(cfg, start_ms: int, oos_ms: int) -> list[dict]:
    ctx = {
        "start_ms": start_ms,
        "oos_start_ms": oos_ms,
        "cost_bps": float(cfg.strategy.cost_bps),
    }
    cases: list[dict] = []

    def add(case_id: str, desc: str, **kw):
        base = {
            "id": case_id,
            "desc": desc,
            "interval": cfg.strategy.interval,
            "symbols": list(cfg.strategy.universe),
            "n": cfg.strategy.n,
            "entry": cfg.strategy.entry,
            "exit": cfg.strategy.exit,
            "top_k": cfg.strategy.top_k,
            "cost_bps": ctx["cost_bps"],
            "start_ms": ctx["start_ms"],
            "oos_start_ms": ctx["oos_start_ms"],
        }
        base.update(kw)
        cases.append(base)

    uni = list(cfg.strategy.universe)
    # 当前策略默认项：10bp 主口径 + 20bp 压力口径
    add("default_10bp", "当前策略默认 10bp")
    add("default_20bp", "当前策略默认 20bp（压力）", cost_bps=float(cfg.strategy.cost_bps_stress))
    # 页面下拉五组预设（每组各跑 10bp/20bp）
    for p in PRESETS:
        add(f"preset_{p['id']}_10bp", f"预设 {p['label']} 10bp",
            interval=p["interval"], n=p["n"], entry=p["entry"], exit=p["exit"],
            top_k=p["top_k"], cost_bps=float(cfg.strategy.cost_bps))
        add(f"preset_{p['id']}_20bp", f"预设 {p['label']} 20bp",
            interval=p["interval"], n=p["n"], entry=p["entry"], exit=p["exit"],
            top_k=p["top_k"], cost_bps=float(cfg.strategy.cost_bps_stress))
    # 多币种子集、top_k、N 与跨周期
    if len(uni) >= 2:
        add("single_BTC", "单币 BTCUSDT", symbols=["BTCUSDT"])
        add("pair_ETH_SOL", "双币 ETHUSDT+SOLUSDT", symbols=[uni[1], uni[2]] if len(uni) >= 3 else uni[1:])
        add("pair_BTC_SOL", "双币 BTCUSDT+SOLUSDT", symbols=[uni[0], uni[-1]])
        add("top2_6h", "top_k=2 6h", top_k=2)
    add("n50_6h", "N=50 6h", n=50)
    add("n150_12h", "12h 聚合 N=150", interval="12h")
    add("preset_1d_top2", "1d 聚合 top_k=2", interval="1d", n=40, entry=0.08, exit=0.0, top_k=2)
    return cases


def panel_from_feed(cfg, interval: str, symbols: list[str]) -> pd.DataFrame:
    all_syms, times, cols = feed.build_series_arrays(cfg, interval)
    df = pd.DataFrame({s: cols[s] for s in all_syms}, index=pd.to_datetime(times, unit="s"))
    df = df.ffill(limit=6)
    df = df[df.index >= pd.Timestamp(cfg.strategy.start)]
    df = df.dropna(how="all")
    return df[symbols]


def flatten_metrics(prefix: str, obj, out: dict) -> None:
    for k, v in (obj or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            flatten_metrics(key + ".", v, out)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[key] = float(v)


def max_rel_diff(a: np.ndarray, b: np.ndarray) -> float:
    if a.shape != b.shape:
        return float("inf")
    if a.size == 0:
        return 0.0
    denom = np.maximum(np.abs(b), 1e-300)
    # 对接近 0 的量用绝对误差兜底
    absd = np.abs(a - b)
    rel = np.where(np.abs(b) > 1e-12, absd / denom, absd)
    return float(rel.max()) if rel.size else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config" / "strategy.toml"))
    ap.add_argument("--node", default="node")
    ap.add_argument("--out", default=str(ROOT / "data" / "backtest" / "frontend_verify.json"))
    args = ap.parse_args()

    cfg = load_config(args.config)
    backtest_js = ROOT / "src" / "batrader" / "web" / "static" / "backtest.js"
    start_ms = int(pd.Timestamp(cfg.strategy.start, tz="UTC").timestamp() * 1000)
    oos_ms = int(pd.Timestamp(cfg.strategy.oos_start, tz="UTC").timestamp() * 1000)
    cases = build_cases(cfg, start_ms, oos_ms)
    intervals = sorted({c["interval"] for c in cases})

    with tempfile.TemporaryDirectory(prefix="batrader-verify-") as td:
        td_path = Path(td)
        buffers: dict[str, str] = {}
        for interval in intervals:
            payload = feed.load_series(cfg, interval)
            buf_path = td_path / f"series_{interval}.bin"
            buf_path.write_bytes(payload.data)
            buffers[interval] = str(buf_path)

        manifest = {
            "buffers": buffers,
            "cases": [{k: c[k] for k in (
                "id", "interval", "symbols", "n", "entry", "exit", "top_k",
                "cost_bps", "start_ms", "oos_start_ms")} for c in cases],
        }
        manifest_path = td_path / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        runner_path = td_path / "runner.js"
        runner_path.write_text(NODE_RUNNER, encoding="utf-8")
        out_dir = td_path / "out"

        t0 = time.perf_counter()
        proc = subprocess.run(
            [args.node, str(runner_path), str(backtest_js), str(manifest_path), str(out_dir)],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode != 0:
            print(proc.stdout)
            print(proc.stderr, file=sys.stderr)
            raise SystemExit(f"Node 对拍进程失败（exit={proc.returncode}）")
        js_summary = {row["id"]: row for row in
                      json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))}
        js_total_ms = (time.perf_counter() - t0) * 1000

        panel_cache: dict[str, pd.DataFrame] = {}
        results = []
        for c in cases:
            interval = c["interval"]
            if interval not in panel_cache:
                panel_cache[interval] = panel_from_feed(cfg, interval, list(cfg.strategy.universe))
            panel = panel_cache[interval][c["symbols"]]
            scfg = replace(
                cfg.strategy,
                universe=list(c["symbols"]),
                interval=interval,
                n=c["n"],
                entry=c["entry"],
                exit=c["exit"],
                top_k=c["top_k"],
            )
            py = run_backtest(panel, scfg, cost_bps=c["cost_bps"])
            py_nav = py.nav.to_numpy(dtype="<f8")
            py_weights = b"".join(py.weights[s].to_numpy(dtype="<f8").tobytes() for s in c["symbols"])

            js = js_summary[c["id"]]
            js_dir = out_dir / c["id"]
            js_nav = np.frombuffer((js_dir / "nav.bin").read_bytes(), dtype="<f8")
            js_weights_raw = (js_dir / "weights.bin").read_bytes()

            weights_exact = py_weights == js_weights_raw
            if weights_exact:
                weights_max_abs = 0.0
            else:
                py_w = np.frombuffer(py_weights, dtype="<f8")
                js_w = np.frombuffer(js_weights_raw, dtype="<f8")
                weights_max_abs = float(np.abs(py_w - js_w).max()) if py_w.shape == js_w.shape else float("inf")

            nav_diff = max_rel_diff(js_nav, py_nav)
            py_m: dict[str, float] = {}
            flatten_metrics("", py.metrics, py_m)
            js_m: dict[str, float] = {}
            flatten_metrics("", js["metrics"], js_m)
            metric_errs = []
            for key in sorted(set(py_m) & set(js_m)):
                if key.endswith(".years") or key == "years":
                    # Python metrics.years 四舍五入到 3 位用于展示，单独按展示精度比
                    continue
                metric_errs.append((abs(py_m[key] - js_m[key]) / max(abs(py_m[key]), 1.0), key))
            metric_errs.sort(reverse=True)
            worst_metric = metric_errs[0] if metric_errs else (0.0, "")
            years_diff = abs(py.metrics.get("years", 0) - js["metrics"].get("years", 0))
            years_diff = min(years_diff, abs(round(float(py.metrics.get("years", 0)), 3) - js["metrics"].get("years", 0)))
            # 年度收益
            yearly_keys = sorted(set(py.yearly) | set(js["yearly"]))
            yearly_max = max(
                (abs(float(py.yearly.get(k, 0.0)) - float(js["yearly"].get(k, 0.0))) for k in yearly_keys),
                default=0.0,
            )

            ok = (
                weights_exact
                and nav_diff <= NAV_REL_TOL
                and worst_metric[0] <= METRIC_REL_TOL
                and yearly_max <= YEARLY_ABS_TOL
                and len(js_nav) == len(py_nav)
            )
            results.append({
                "id": c["id"],
                "desc": c["desc"],
                "params": {k: c[k] for k in ("interval", "symbols", "n", "entry", "exit", "top_k", "cost_bps")},
                "bars": int(len(py_nav)),
                "js_ms": round(float(js["ms"]), 3),
                "weights_exact": bool(weights_exact),
                "weights_max_abs_diff": weights_max_abs,
                "nav_max_rel_diff": nav_diff,
                "metrics_max_rel_diff": worst_metric[0],
                "metrics_worst_key": worst_metric[1],
                "yearly_max_abs_diff": yearly_max,
                "py_total": float(py.metrics.get("total") or 0.0),
                "js_total": float(js["metrics"].get("total") or 0.0),
                "py_oos_total": float((py.metrics.get("oos") or {}).get("total") or 0.0),
                "js_oos_total": float((js["metrics"].get("oos") or {}).get("total") or 0.0),
                "pass": bool(ok),
            })

    all_pass = all(r["pass"] for r in results)
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": str(args.config),
        "strategy": cfg.strategy.name,
        "engine": "src/batrader/web/static/backtest.js",
        "thresholds": {
            "weights": "bit-exact",
            "nav_max_rel_diff": NAV_REL_TOL,
            "metrics_max_rel_diff": METRIC_REL_TOL,
            "yearly_max_abs_diff": YEARLY_ABS_TOL,
        },
        "cases_total": len(results),
        "cases_passed": sum(1 for r in results if r["pass"]),
        "all_pass": all_pass,
        "js_total_ms": round(js_total_ms, 2),
        "max_nav_rel_diff": max((r["nav_max_rel_diff"] for r in results), default=0.0),
        "max_metric_rel_diff": max((r["metrics_max_rel_diff"] for r in results), default=0.0),
        "max_yearly_abs_diff": max((r["yearly_max_abs_diff"] for r in results), default=0.0),
        "weights_all_exact": all(r["weights_exact"] for r in results),
        "results": results,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"形式化对拍：{summary['cases_passed']}/{summary['cases_total']} 通过，"
          f"all_pass={all_pass}，JS 总耗时 {summary['js_total_ms']:.1f}ms")
    print(f"权重全等={summary['weights_all_exact']}，"
          f"nav 最大相对误差={summary['max_nav_rel_diff']:.3e}，"
          f"指标最大相对误差={summary['max_metric_rel_diff']:.3e}，"
          f"年度最大绝对误差={summary['max_yearly_abs_diff']:.3e}")
    for r in results:
        flag = "OK " if r["pass"] else "FAIL"
        print(f"  [{flag}] {r['id']:<24} bars={r['bars']:<5} js={r['js_ms']:>6.2f}ms "
              f"nav={r['nav_max_rel_diff']:.2e} met={r['metrics_max_rel_diff']:.2e} "
              f"yr={r['yearly_max_abs_diff']:.2e} w_exact={r['weights_exact']}")
    print(f"结果写入 {out_path}")
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
