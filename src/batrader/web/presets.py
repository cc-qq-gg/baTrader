"""页面「纯前端回测」下拉里的五组参数。

先用 bigA 三标的 20bp 全周期扫描筛出候选，再在 baTrader 自身 6h 归档与
2020-10-01 起点口径下复算，兼顾总收益、Calmar、样本外与回撤后保留五组
互不重复的组合（当前策略 6h N150 8%/5% 单独作为默认项，不占这五个名额）。
"""

from __future__ import annotations

PRESETS: list[dict] = [
    {
        "id": "6h_150_5_3",
        "label": "6h · N150 · 5% / 3%",
        "note": "同周期更宽滞回，样本外 +131.8%",
        "interval": "6h",
        "n": 150,
        "entry": 0.05,
        "exit": 0.03,
        "top_k": 1,
    },
    {
        "id": "6h_150_10_5",
        "label": "6h · N150 · 10% / 5%",
        "note": "更高开仓线，回撤 -56.5%、Calmar 3.60",
        "interval": "6h",
        "n": 150,
        "entry": 0.10,
        "exit": 0.05,
        "top_k": 1,
    },
    {
        "id": "1d_40_8_0",
        "label": "1d · N40 · 8% / 0%",
        "note": "低回撤 -49.9%、Calmar 4.11",
        "interval": "1d",
        "n": 40,
        "entry": 0.08,
        "exit": 0.00,
        "top_k": 1,
    },
    {
        "id": "1d_40_8_m1",
        "label": "1d · N40 · 8% / -1%",
        "note": "总收益与低回撤兼顾",
        "interval": "1d",
        "n": 40,
        "entry": 0.08,
        "exit": -0.01,
        "top_k": 1,
    },
    {
        "id": "1d_40_5_3",
        "label": "1d · N40 · 5% / 3%",
        "note": "样本外 +140.5% 最强",
        "interval": "1d",
        "n": 40,
        "entry": 0.05,
        "exit": 0.03,
        "top_k": 1,
    },
]
