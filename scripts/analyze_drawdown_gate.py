"""4h 动量策略「自身净值回撤门控」回测：回撤超阈值暂停（清仓持 USDT），恢复到阈值上方再运行。

口径（与回测引擎一致，全部因果）：
- shadow = 未加门控的策略净值（同一 cost 档）
- bar t 收盘计算 shadow 回撤 dd：dd < -pause → s=0（清仓），dd >= -resume → s=1（恢复）
- 门控权重 gw = weights * s，毛收益用 gw.shift(1)，成本用 |Δgw|（含清仓与再入场两笔）
- 现金收益按 0（USDT）

用法：.venv/bin/python scripts/analyze_drawdown_gate.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from batrader.config import load_config  # noqa: E402
from batrader.data.pipeline import load_panel  # noqa: E402
from batrader.strategy.backtest import _drawdown, _window_metrics, _yearly, run_backtest  # noqa: E402


def gate_state(shadow: pd.Series, pause: float, resume: float | None = None) -> tuple[pd.Series, list[dict]]:
    """按影子净值回撤生成 1/0 状态；pause/resume 用正数表示阈值（0.25 = -25%）。"""
    resume = pause if resume is None else resume
    dd = _drawdown(shadow).to_numpy()
    idx = shadow.index
    state = np.ones(len(dd), dtype=float)
    on = True
    spans: list[dict] = []
    start = None
    for i in range(len(dd)):
        if on and dd[i] < -pause:
            on, start = False, i
        elif not on and dd[i] >= -resume:
            on = True
            spans.append({"start": idx[start], "end": idx[i], "bars": i - start})
        state[i] = 1.0 if on else 0.0
    if not on:
        spans.append({"start": idx[start], "end": idx[-1], "bars": len(dd) - 1 - start, "open": True})
    return pd.Series(state, index=idx), spans


def run_gated(panel, weights, state, cost_bps):
    rets = panel.pct_change().fillna(0.0)
    gw = weights.mul(state, axis=0)
    gross = (gw.shift(1) * rets).sum(axis=1)
    turnover = gw.diff().abs().sum(axis=1)
    if len(gw):
        turnover.iloc[0] = float(gw.iloc[0].abs().sum())
    cost = turnover * (cost_bps / 1e4)
    net = (1.0 + gross) * (1.0 - cost) - 1.0
    nav = (1.0 + net).cumprod()
    years = max((nav.index[-1] - nav.index[0]).days / 365.25, 1e-9)
    m = _window_metrics(nav, "4h")
    m.update(
        exposure=float((gw.sum(axis=1) > 0).mean()),
        in_market=float(state.mean()),
        switches=int((turnover > 1e-12).sum()),
        turnover_annual=float(turnover.sum() / years),
    )
    return nav, m


def pause_report(spans, shadow, gate_nav_start) -> list[dict]:
    rows = []
    for i, sp in enumerate(spans, 1):
        s, e = sp["start"], sp["end"]
        missed = float(shadow.loc[e] / shadow.loc[s] - 1.0)
        peak = float(shadow.loc[s:e].cummax().iloc[-1])
        bottom = float(shadow.loc[s:e].min() / peak - 1.0)
        rows.append({
            "#": i,
            "起": str(s)[:16],
            "止": str(e)[:16] + ("" if not sp.get("open") else "（未恢复）"),
            "天数": round((e - s).total_seconds() / 86400, 1),
            "暂停期影子涨跌": f"{missed*100:+.1f}%",
            "暂停期影子最深回撤": f"{bottom*100:.1f}%",
        })
    return rows


def fmt(label, m, oos=None):
    in_market = m.get("in_market", m.get("exposure", float("nan")))
    return (f"{label:<26} 终值 {m['wealth']:>9,.1f}×  累计 {m['total']*100:>10,.1f}%  "
            f"CAGR {m['cagr']*100:>6.1f}%  MDD {m['mdd']*100:>6.1f}%  Calmar {m['calmar']:>5.2f}  "
            f"Sharpe {m['sharpe']:>4.2f}  在场 {in_market*100:>5.1f}%  调仓 {m['switches']:>4}  "
            f"换手 {m['turnover_annual']:>6.1f}×/年"
            + (f"  OOS {oos['total']*100:>8,.1f}% / MDD {oos['mdd']*100:>5.1f}%" if oos else ""))


def main():
    cfg = load_config(Path(__file__).resolve().parents[1] / "config" / "strategy.toml")
    panel = load_panel(cfg)
    print(f"面板 {panel.index[0]} → {panel.index[-1]}  {len(panel)} bars  {list(panel.columns)}\n")

    base = {}
    for tier in (cfg.strategy.cost_bps, cfg.strategy.cost_bps_stress):
        base[int(tier)] = run_backtest(panel, cfg.strategy, cost_bps=tier)
    weights = base[10].weights

    print("=" * 150)
    print("基线（无门控）")
    print("=" * 150)
    for tier in (10, 20):
        m = base[tier].metrics
        print(fmt(f"baseline {tier}bp", m, m.get("oos")))

    T = cfg.strategy.cost_bps
    S = cfg.strategy.cost_bps_stress
    shadow_T = base[T].nav
    state25, spans25 = gate_state(shadow_T, 0.25)
    nav25, mT = run_gated(panel, weights, state25, T)
    oos_nav = nav25[nav25.index >= pd.Timestamp(cfg.strategy.oos_start)]
    oos = _window_metrics(oos_nav / oos_nav.iloc[0], "4h")

    print("\n" + "=" * 150)
    print(f"用户口径：影子净值回撤 < -25% 暂停，回到 -25% 以上恢复（cost {T:.0f}bp）")
    print("=" * 150)
    print(fmt(f"gate 25% {T:.0f}bp", mT, oos))
    print(f"暂停段数 {len(spans25)}，最长 {max((s['bars']/6 for s in spans25), default=0):.0f} 天，"
          f"合计暂停 {sum(s['bars'] for s in spans25)/6:.0f} 天")
    print()
    rep = pause_report(spans25, shadow_T, nav25.index[0])
    if rep:
        w = [2, 17, 17, 7, 16, 18]
        head = list(rep[0].keys())
        print("  " + "".join(head[i].ljust(w[i]) for i in range(len(head))))
        for r in rep:
            print("  " + "".join(str(r[h]).ljust(w[i]) for i, h in enumerate(head)))

    yearly_base = _yearly(shadow_T)
    yearly_gate = _yearly(nav25)
    print("\n  年度收益对比（10bp，无门控 vs 门控）")
    print("  " + "".join(f"{y:>8}" for y in yearly_base))
    print("  " + "".join(f"{yearly_base[y]*100:>7.1f}%" for y in yearly_base) + f"   终值 {base[T].metrics['wealth']:,.1f}×")
    print("  " + "".join(f"{yearly_gate[y]*100:>7.1f}%" for y in yearly_gate) + f"   终值 {mT['wealth']:,.1f}×")

    print("\n" + "=" * 150)
    print("阈值敏感性（resume = pause，即用户口径的同一水位触发）")
    print("=" * 150)
    for tier, shadow in ((int(T), shadow_T), (int(S), base[S].nav)):
        for p in (0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50):
            st, sp = gate_state(shadow, p)
            _, m = run_gated(panel, weights, st, tier)
            tag = "影子=本档净值"
            print(fmt(f"{tier}bp 暂停@-{p*100:.0f}% {tag}", m))
        print()

    print("=" * 150)
    print("恢复水位敏感性（暂停阈值固定 -25%，10bp）：resume 越浅 = 要求影子净值反弹越多才恢复")
    print("=" * 150)
    for r in (0.25, 0.20, 0.15, 0.10, 0.05, 0.0):
        st, sp = gate_state(shadow_T, 0.25, r)
        _, m = run_gated(panel, weights, st, T)
        print(fmt(f"pause25/resume{r*100:.0f}%", m))

    print("\n" + "=" * 150)
    print("对照：直接按门控后自身净值回撤做门控（同一水位）——理论上是死锁，验证一下")
    print("=" * 150)
    nav, m = (None, None)
    cur = base[T].nav.copy()
    for _ in range(3):
        st, sp = gate_state(cur, 0.25)
        nav, m = run_gated(panel, weights, st, T)
        if np.allclose(nav.to_numpy(), cur.to_numpy()):
            break
        cur = nav
    last_trade = nav[(nav.pct_change().fillna(0) != 0)]
    print(fmt("actual-curve gate", m))
    print(f"  最后一次净值变动：{last_trade.index[-1] if len(last_trade) else '—'}，之后长期持币不动 → 证实不可实现")


if __name__ == "__main__":
    main()
