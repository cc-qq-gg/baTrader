"""回撤加仓阶梯：净值回撤超过 -25% 后，每再深 k 个百分点追加投入 2%，回到 -25% 以内停止。

模型（全部因果，与回测引擎同口径）：
- 基线净值 nav（10bp/20bp）逐 bar 已知；加仓只是把新的外部资金按当时净值买入同一条收益流，
  不加杠杆、不改变策略自身每单位收益率 → 时间加权收益 = 基线，差别全在资金加权收益（MWR/IRR）。
- 阶梯：本轮 depth = -回撤，第 n 档触发条件 depth >= 25% + n*k（n=1,2,...），每档投 2%；
  回到 -25% 以内时该轮结束、档位计数清零。基准取「初始本金」或「当时账户净值」两种都算。
- 变体 A「只加不减」：加仓腿持有到样本末。
- 变体 B「回到 -25% 结算」：每轮结束时把该轮加仓按当时净值赎回成 USDT 闲置（网格止盈）。

用法：.venv/bin/python scripts/analyze_drawdown_addon.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from batrader.config import load_config  # noqa: E402
from batrader.data.pipeline import load_panel  # noqa: E402
from batrader.strategy.backtest import _drawdown, run_backtest  # noqa: E402

CAPITAL = 10000.0
LEVEL = 0.25


def build_ladder(nav: pd.Series, dd: pd.Series, k: float, add: float = 0.02, base: str = "initial"):
    """返回 [{ts, amt, depth, rnd, rnd_end}]，amt 以「初始本金 = 1」为单位。"""
    runs: list[dict] = []
    rung = 0
    rid = 0
    for i, ts in enumerate(nav.index):
        depth = float(-dd.iloc[i])
        if depth < LEVEL:
            if runs and runs[-1]["rnd_end"] is None and runs[-1]["rnd"] == rid:
                runs[-1]["rnd_end"] = ts  # 本轮在此回到 -25% 以内，停止
            rung = 0
            continue
        if rung == 0:
            rid += 1
        n_now = int(np.floor((depth - LEVEL) / k)) + 1
        while rung < n_now:
            runs.append({
                "ts": ts,
                "amt": add if base == "initial" else add * float(nav.iloc[i]),
                "depth": depth,
                "rnd": rid,
                "rnd_end": None,
            })
            rung += 1
    return runs


def group_rounds(runs):
    groups: dict[int, list[dict]] = {}
    for r in runs:
        groups.setdefault(r["rnd"], []).append(r)
    return list(groups.values())


def irr_annual(index, flows):
    """把各笔现金流复利到最后一期为零的年化利率（二分）。"""
    t_end = index[-1]
    yrs = [(t_end - t).total_seconds() / (365.25 * 86400) for t in index]
    yrs = [-y for y in yrs]  # 距终止年的时间（负数=越早）

    def npv(r):
        return sum(f * (1.0 + r) ** (-y) for f, y in zip(flows, yrs))

    lo, hi = -0.9999, 2000.0
    f_lo, f_hi = npv(lo), npv(hi)
    if not np.isfinite(f_lo) or not np.isfinite(f_hi) or f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        v = npv(mid)
        if abs(v) < 1e-9:
            return mid
        if v * f_lo > 0:
            lo, f_lo = mid, v
        else:
            hi, f_hi = mid, v
    return (lo + hi) / 2


def evaluate(nav, dd, runs, variant="A"):
    nav_T = float(nav.iloc[-1])
    injected = sum(r["amt"] for r in runs)
    groups = group_rounds(runs)
    ends = {g[-1]["rnd"]: g[-1]["rnd_end"] for g in groups}
    legs, redeemed = [], 0.0
    for r in runs:
        exit_ts = ends.get(r["rnd"]) if variant == "B" else None
        m = float(nav[exit_ts or nav.index[-1]]) / float(nav[r["ts"]])
        legs.append((r, m))
        if variant == "B" and exit_ts is not None:
            redeemed += r["amt"] * m
    held = sum(r["amt"] * m for r, m in legs if not (variant == "B" and ends.get(r["rnd"]) is not None))
    terminal = nav_T + held + redeemed
    mults = [m for _, m in legs]
    idx = [nav.index[0]] + [r["ts"] for r in runs] + [nav.index[-1]]
    flows = [-1.0] + [-r["amt"] for r in runs] + [terminal]
    return {
        "terminal": terminal,
        "injected": injected,
        "profit": terminal - 1.0 - injected,
        "legs": len(runs),
        "rounds": len(groups),
        "max_legs": max((len(g) for g in groups), default=0),
        "deepest": max((r["depth"] for r in runs), default=0.0),
        "mwr": irr_annual(idx, flows),
        "mult_med": float(np.median(mults)) if mults else None,
        "mult_min": float(np.min(mults)) if mults else None,
        "groups": groups,
    }


def peak_need(dd, runs):
    """单轮累计追加的最大值 = 需要预留的资金预算（每轮回到 -25% 后清零）。"""
    return max((sum(r["amt"] for r in g) for g in group_rounds(runs)), default=0.0)


def main():
    cfg = load_config(ROOT / "config" / "strategy.toml")
    panel = load_panel(cfg)
    print(f"面板 {panel.index[0]} → {panel.index[-1]}  {len(panel)} bars  本金 {CAPITAL:,.0f} USDT")

    for tier in (int(cfg.strategy.cost_bps), int(cfg.strategy.cost_bps_stress)):
        nav = run_backtest(panel, cfg.strategy, cost_bps=tier).nav
        dd = _drawdown(nav)
        base_t = float(nav.iloc[-1])
        yrs = (nav.index[-1] - nav.index[0]).days / 365.25
        cagr = base_t ** (1 / yrs) - 1
        print("\n" + "=" * 124)
        print(f"{tier}bp 基线：终值 {base_t:,.1f}×  TWR {cagr*100:.1f}%/年  MDD {float(dd.min())*100:.1f}%  "
              f"处于 -25% 以下的 bar 占比 {float((dd < -LEVEL).mean())*100:.1f}%")
        print("=" * 124)
        for base, label in (("initial", "A 只加不减｜每档 2% × 初始本金"),
                            ("current", "A2 只加不减｜每档 2% × 当时账户净值"),
                            ("B", "B 回到 -25% 赎回本轮加仓｜每档 2% × 初始本金")):
            print(label)
            for k in (1.0, 2.0, 3.0, 5.0, 10.0):
                if base == "B":
                    runs = build_ladder(nav, dd, k / 100, 0.02, "initial")
                    r = evaluate(nav, dd, runs, "B")
                else:
                    runs = build_ladder(nav, dd, k / 100, 0.02, base)
                    r = evaluate(nav, dd, runs, "A")
                mwr = "—" if r["mwr"] is None else f"{r['mwr']*100:.1f}%"
                mm = "—" if r["mult_min"] is None else f"{r['mult_min']:.2f}×"
                md = "—" if r["mult_med"] is None else f"{r['mult_med']:.1f}×"
                print(f"    k={k:<4.0f}% 档 {r['legs']:>3}（{r['rounds']:>2} 轮，单轮最多 {r['max_legs']:>2} 档，"
                      f"最深 {r['deepest']*100:.0f}%）  追加 {r['injected']*100:>6.0f}% 本金"
                      f"={r['injected']*CAPITAL:>12,.0f}  峰值需求 {peak_need(dd, runs)*100:>4.0f}%"
                      f"  终值 {r['terminal']:>10,.1f}×={r['terminal']*CAPITAL:>16,.0f}"
                      f"  净收益 {r['profit']*CAPITAL:>14,.0f}  MWR {mwr:>8}  中位腿 {md:>6}  最差腿 {mm:>6}")
        if tier == int(cfg.strategy.cost_bps):
            runs = build_ladder(nav, dd, 0.05, 0.02, "initial")
            print("\n" + "-" * 124)
            print(f"明细（10bp，k=5%，每档 2% 本金，共 {len(runs)} 档 / {len(group_rounds(runs))} 轮）")
            print("-" * 124)
            for grp in group_rounds(runs):
                amt = sum(g["amt"] for g in grp)
                back = [t for t in nav.index[nav.index > grp[-1]["ts"]] if float(-dd.loc[t]) < LEVEL]
                end = back[0] if back else nav.index[-1]
                got = sum(g["amt"] * float(nav[end]) / float(nav[g["ts"]]) for g in grp)
                avg = amt / sum(g["amt"] / float(nav[g["ts"]]) for g in grp)
                print(f"    {str(grp[0]['ts'])[:10]} → {str(end)[:10]}{'（未恢复）' if not back else ''}"
                      f"  {len(grp):>2} 档  最深 {grp[-1]['depth']*100:>5.1f}%  均价 {avg:>8.2f}"
                      f"  追加 {amt*100:>4.0f}%={amt*CAPITAL:>8,.0f}  轮末价值 {got*100:>5.0f}%"
                      f"  该轮盈亏 {(got-amt)*CAPITAL:>+11,.0f}")
            print("\n    加仓时点回撤分布：" + ", ".join(
                f"{g['depth']*100:.0f}%" for g in runs[:40]) + (" …" if len(runs) > 40 else ""))


if __name__ == "__main__":
    main()
