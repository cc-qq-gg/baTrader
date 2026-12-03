"""动量信号：价格/MA(n) 动量、排名、滞回状态机。

规则（与 bigA 卡片一致）：
- 动量 px_ma = close / SMA(n) - 1
- 空仓时：动量排名前 top_k 且动量 > entry 的标的入选
- 持仓时：仅当仍在排名前 top_k 且动量 >= exit 才继续持有，否则移出
- 未满仓时按排名依次补位（补位同样要求动量 > entry）
- 其余时间持 USDT 现金
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def px_ma(close: pd.Series, n: int) -> pd.Series:
    ma = close.rolling(window=n, min_periods=n).mean()
    return close / ma - 1.0


def compute_momentum(panel: pd.DataFrame, n: int) -> pd.DataFrame:
    return pd.DataFrame({col: px_ma(panel[col].astype(float), n) for col in panel.columns}, index=panel.index)


def compute_weights(
    momentum: pd.DataFrame,
    *,
    top_k: int = 1,
    entry: float = 0.05,
    exit: float = 0.0,
) -> pd.DataFrame:
    """逐 bar 推演目标权重（信号在 bar 收盘产生，权重用于下一根）。"""
    cols = list(momentum.columns)
    weights = pd.DataFrame(0.0, index=momentum.index, columns=cols)
    ranks = momentum.rank(axis=1, ascending=False, method="first", na_option="bottom")

    held: list[str] = []
    mom_arr = momentum.to_numpy(dtype=float)
    rank_arr = ranks.to_numpy(dtype=float)
    col_idx = {c: i for i, c in enumerate(cols)}

    for t in range(len(momentum)):
        mom = mom_arr[t]
        rk = rank_arr[t]

        # 1) 已持仓：仍在 top_k 且动量 >= exit 才保留
        kept: list[str] = []
        for sym in held:
            j = col_idx[sym]
            m = mom[j]
            if np.isfinite(m) and rk[j] <= top_k and m >= exit:
                kept.append(sym)
        held = kept

        # 2) 补位：按排名依次挑选未持有、动量 > entry、排名 <= 可接受范围
        if len(held) < top_k:
            order = np.argsort(np.where(np.isfinite(mom), rk, np.inf))
            for j in order:
                if len(held) >= top_k:
                    break
                sym = cols[j]
                if sym in held:
                    continue
                if not np.isfinite(mom[j]):
                    continue
                if mom[j] > entry:
                    held.append(sym)

        if held:
            w = 1.0 / len(held)
            for sym in held:
                weights.iat[t, col_idx[sym]] = w

    return weights


def momentum_snapshot(momentum: pd.DataFrame, weights: pd.DataFrame, bar_time=None) -> dict:
    """最新一根 bar 的信号快照（给页面/执行器用）。"""
    if momentum.empty:
        return {"bar_time": None, "rows": []}
    t = momentum.index[-1] if bar_time is None else pd.Timestamp(bar_time)
    mom = momentum.loc[t]
    rk = mom.rank(ascending=False, method="first")
    rows = []
    for sym in momentum.columns:
        m = float(mom[sym]) if pd.notna(mom[sym]) else None
        rows.append(
            {
                "symbol": sym,
                "momentum": m,
                "rank": int(rk[sym]) if pd.notna(rk[sym]) else None,
                "weight": float(weights.loc[t, sym]) if t in weights.index else 0.0,
            }
        )
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] if r["rank"] is not None else 9e9))
    target = [r["symbol"] for r in rows if r["weight"] > 0]
    return {"bar_time": str(t), "rows": rows, "target": target}
