"""回测引擎：目标权重 → 次日收益 → 成本扣减 → 净值与指标。

口径（与卡片一致）：
- bar t 收盘用 t 及之前数据算出目标权重，权重在 t→t+1 区间生效
- 换手 cost = cost_bps/1e4 * Σ|Δw|，在调仓 bar 收取
- 现金收益按 0 处理（USDT）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import AppConfig, StrategyConfig
from ..data.store import atomic_write_csv, write_json
from .momentum import compute_momentum, compute_weights, momentum_snapshot

BARS_PER_YEAR = {
    "1h": 24 * 365,
    "4h": 6 * 365,
    "6h": 4 * 365,
    "8h": 3 * 365,
    "12h": 2 * 365,
    "1d": 365,
}


@dataclass
class BacktestResult:
    nav: pd.Series
    weights: pd.DataFrame
    returns: pd.Series
    metrics: dict
    yearly: dict
    episodes: list[dict]
    trade_stats: dict


def _drawdown(nav: pd.Series) -> pd.Series:
    return nav / nav.cummax() - 1.0


def _annualize(nav: pd.Series, interval: str) -> float:
    if len(nav) < 2:
        return 0.0
    years = (nav.index[-1] - nav.index[0]).total_seconds() / (365.25 * 86400)
    if years <= 0:
        return 0.0
    return float(nav.iloc[-1] ** (1.0 / years) - 1.0)


def _window_metrics(nav: pd.Series, interval: str) -> dict:
    if len(nav) < 2:
        return {k: None for k in ("total", "wealth", "cagr", "mdd", "calmar", "sharpe")}
    r = nav.pct_change().dropna()
    total = float(nav.iloc[-1] - 1.0)
    cagr = _annualize(nav, interval)
    mdd = float(_drawdown(nav).min())
    calmar = float(cagr / abs(mdd)) if mdd < 0 else None
    std = float(r.std(ddof=1))
    sharpe = float(r.mean() / std * np.sqrt(BARS_PER_YEAR.get(interval, 2190))) if std > 0 else None
    return {
        "total": total,
        "wealth": float(nav.iloc[-1]),
        "cagr": cagr,
        "mdd": mdd,
        "calmar": calmar,
        "sharpe": sharpe,
    }


def _yearly(nav: pd.Series) -> dict:
    if len(nav) < 2:
        return {}
    year_end = nav.resample("YE").last()
    out = {}
    prev = 1.0
    for ts, val in year_end.items():
        if pd.isna(val):
            continue
        out[str(ts.year)] = float(val / prev - 1.0)
        prev = val
    return out


def _episodes(panel: pd.DataFrame, weights: pd.DataFrame) -> list[dict]:
    """按标的切出持仓区间（0→正 进入，正→0 退出）。"""
    eps: list[dict] = []
    idx = weights.index
    for sym in weights.columns:
        w = weights[sym].to_numpy()
        price = panel[sym].reindex(idx).astype(float).to_numpy()
        in_pos = False
        start_i = 0
        for i in range(len(w)):
            positive = w[i] > 0
            if positive and not in_pos:
                in_pos, start_i = True, i
            elif not positive and in_pos:
                in_pos = False
                eps.append(_make_episode(sym, idx, price, start_i, i))
        if in_pos:
            eps.append(_make_episode(sym, idx, price, start_i, len(w) - 1, open_episode=True))
    eps.sort(key=lambda e: e["entry_time"])
    return eps


def _make_episode(sym, idx, price, i0, i1, open_episode=False) -> dict:
    p0, p1 = price[i0], price[i1]
    ret = float(p1 / p0 - 1.0) if np.isfinite(p0) and np.isfinite(p1) and p0 > 0 else None
    return {
        "symbol": sym,
        "entry_time": str(idx[i0]),
        "exit_time": str(idx[i1]),
        "bars": int(i1 - i0),
        "days": round((idx[i1] - idx[i0]).total_seconds() / 86400, 2),
        "return": ret,
        "open": open_episode,
    }


def _trade_stats(episodes: list[dict], closed_only_until=None) -> dict:
    closed = [e for e in episodes if not e["open"] and e["return"] is not None]
    if closed_only_until is not None:
        closed = [e for e in closed if pd.Timestamp(e["exit_time"]) < closed_only_until]
    if not closed:
        return {"count": 0}
    rets = np.array([e["return"] for e in closed], dtype=float)
    wins = rets[rets > 0]
    losses = rets[rets <= 0]
    gross_win = float(wins.sum())
    gross_loss = float(-losses.sum())
    return {
        "count": int(len(rets)),
        "win_rate": float((rets > 0).mean()),
        "avg": float(rets.mean()),
        "median": float(np.median(rets)),
        "best": float(rets.max()),
        "worst": float(rets.min()),
        "profit_factor": float(gross_win / gross_loss) if gross_loss > 0 else None,
        "avg_hold_days": float(np.mean([e["days"] for e in closed])),
        "median_hold_days": float(np.median([e["days"] for e in closed])),
        "gross_win": gross_win,
        "gross_loss": gross_loss,
    }


def run_backtest(panel: pd.DataFrame, cfg: StrategyConfig, *, cost_bps: float | None = None) -> BacktestResult:
    if panel.empty:
        raise RuntimeError("价格面板为空")
    momentum = compute_momentum(panel, cfg.n)
    weights = compute_weights(momentum, top_k=cfg.top_k, entry=cfg.entry, exit=cfg.exit)

    rets = panel.pct_change().fillna(0.0)
    gross = (weights.shift(1) * rets).sum(axis=1)
    turnover = weights.diff().abs().sum(axis=1)
    if len(weights):
        turnover.iloc[0] = float(weights.iloc[0].abs().sum())
    rate = (cfg.cost_bps if cost_bps is None else cost_bps) / 1e4
    cost = turnover * rate
    net = (1.0 + gross) * (1.0 - cost) - 1.0
    # 预热期（动量未满 n）净值保持 1
    nav = (1.0 + net).cumprod()

    full = _window_metrics(nav, cfg.interval)
    oos_nav = nav[nav.index >= pd.Timestamp(cfg.oos_start)]
    if not oos_nav.empty:
        oos_nav = oos_nav / oos_nav.iloc[0]
    oos = _window_metrics(oos_nav, cfg.interval) if len(oos_nav) > 1 else {}
    years = max((nav.index[-1] - nav.index[0]).total_seconds() / (365.25 * 86400), 1e-9)
    metrics = {
        **full,
        "bars": int(len(nav)),
        "first": str(nav.index[0]),
        "last": str(nav.index[-1]),
        "years": round(years, 3),
        "exposure": float((weights.sum(axis=1) > 0).mean()),
        "switches": int((turnover > 1e-12).sum()),
        "turnover_total": float(turnover.sum()),
        "turnover_annual": float(turnover.sum() / years),
        "cost_bps": cfg.cost_bps if cost_bps is None else cost_bps,
        "oos": oos,
    }
    episodes = _episodes(panel, weights)
    trade_stats = _trade_stats(episodes)
    oos_eps = [e for e in episodes if pd.Timestamp(e["entry_time"]) >= pd.Timestamp(cfg.oos_start)]
    trade_stats["oos"] = _trade_stats(oos_eps)
    return BacktestResult(
        nav=nav,
        weights=weights,
        returns=net,
        metrics=metrics,
        yearly=_yearly(nav),
        episodes=episodes,
        trade_stats=trade_stats,
    )


def _nav_points(nav: pd.Series, max_points: int = 1600) -> list[dict]:
    if len(nav) <= max_points:
        idx = np.linspace(0, len(nav) - 1, len(nav)).astype(int)
    else:
        idx = np.linspace(0, len(nav) - 1, max_points).astype(int)
    idx = np.unique(idx)
    return [{"t": str(nav.index[i]), "v": float(nav.iloc[i])} for i in idx]


def run_and_save(cfg: AppConfig, panel: pd.DataFrame, *, save: bool = True) -> dict:
    main = run_backtest(panel, cfg.strategy, cost_bps=cfg.strategy.cost_bps)
    stress = run_backtest(panel, cfg.strategy, cost_bps=cfg.strategy.cost_bps_stress)
    momentum = compute_momentum(panel, cfg.strategy.n)
    sig = momentum_snapshot(momentum, main.weights)

    payload = {
        "strategy": {
            "name": cfg.strategy.name,
            "universe": cfg.strategy.universe,
            "interval": cfg.strategy.interval,
            "momentum": cfg.strategy.momentum,
            "n": cfg.strategy.n,
            "entry": cfg.strategy.entry,
            "exit": cfg.strategy.exit,
            "top_k": cfg.strategy.top_k,
            "cost_bps": cfg.strategy.cost_bps,
            "cost_bps_stress": cfg.strategy.cost_bps_stress,
            "start": cfg.strategy.start,
            "oos_start": cfg.strategy.oos_start,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data_source": f"Binance Vision 现货 K 线（{cfg.strategy.interval}）",
        "main": {**main.metrics, "yearly": main.yearly, "trade_stats": main.trade_stats},
        "stress": {**stress.metrics, "yearly": stress.yearly, "trade_stats": stress.trade_stats},
        "nav": _nav_points(main.nav),
        "nav_stress": _nav_points(stress.nav),
        "episodes": main.episodes,
        "signal": sig,
    }

    if save:
        out_dir = Path(cfg.data.backtest_dir)
        nav_df = pd.DataFrame({"candle_begin_time": main.nav.index, "nav": main.nav.to_numpy()})
        for sym in main.weights.columns:
            nav_df[f"w_{sym}"] = main.weights[sym].to_numpy()
        atomic_write_csv(nav_df, out_dir / "nav.csv")
        write_json(out_dir / "result.json", payload)
        write_json(out_dir / "latest.json", payload)
    return payload
