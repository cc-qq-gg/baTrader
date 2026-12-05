"""成交日志 → 交易腿：成交信里的「最近十笔」全部由这份只读推导出来。

日志本身是 append-only 的 jsonl，paper 与 live 各一份，字段口径还不一样
（纸面写 Fill 的 price/qty，实盘写 OrderResult 的 avg_price/filled_qty）。
这里统一成腿，并且只读尾部：全量回放后文件上万行，信件只需要最后十笔。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ..data.validate import interval_ms

MAX_TAIL_BYTES = 65536      # 尾部 64KB 足够覆盖几百条成交，且读取成本与文件大小无关
LEG_LIMIT = 10              # quantauto 的「最近十次交易」同一档
_EPS = 1e-12


def _tail_lines(path, max_bytes: int) -> list[str]:
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return []
    with path.open("rb") as fh:
        fh.seek(max(0, size - max_bytes))
        blob = fh.read()
    if size > max_bytes:
        # 切片可能落在某一行的中间，丢掉第一段
        cut = blob.find(b"\n")
        blob = blob[cut + 1:] if cut >= 0 else b""
    return [line for line in blob.decode("utf-8", "replace").splitlines() if line.strip()]


def _bar_time(text) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text)[:19])
    except (TypeError, ValueError):
        return None


def _fill(rec: dict) -> dict | None:
    """把一行日志规整成一笔成交；口径不齐、数量为 0（拒单）的行直接丢掉。"""
    symbol = rec.get("symbol")
    side = rec.get("side")
    if not symbol or side not in ("buy", "sell"):
        return None
    qty = rec["filled_qty"] if "filled_qty" in rec else rec.get("qty")
    price = rec["avg_price"] if "avg_price" in rec else rec.get("price")
    try:
        qty, price, fee = float(qty or 0), float(price or 0), float(rec.get("fee") or 0)
    except (TypeError, ValueError):
        return None
    if qty <= _EPS or price <= 0:
        return None
    slip = rec.get("slippage_bps")
    try:
        slip = float(slip) if slip is not None else None
    except (TypeError, ValueError):
        slip = None
    return {"symbol": str(symbol), "side": side, "qty": qty, "price": price,
            "fee": fee, "slip": slip, "bar": rec.get("bar")}


def _leg(lot: dict, sell: dict, matched: float) -> dict:
    """按成交量比例分摊手续费：部分卖出时只算卖掉那一份的费用。"""
    buy_fee = lot["fee"] / lot["qty"]          # lot["qty"] 始终是这笔开仓的原始成交数量
    sell_fee = sell["fee"] / sell["qty"]
    cost = lot["price"] + buy_fee              # 买入付出 = 成交价 + 按比例分摊的手续费
    proceeds = sell["price"] - sell_fee        # 卖出到手 = 成交价 - 手续费
    slips = [value for value in (lot["slip"], sell["slip"]) if value is not None]
    return {
        "symbol": sell["symbol"],
        "open_bar": lot["bar"],
        "close_bar": sell["bar"],
        "entry_price": lot["price"],
        "exit_price": sell["price"],
        "qty": matched,
        "fee": round((buy_fee + sell_fee) * matched, 6),
        "slippage_bps": round(sum(slips), 4) if slips else None,
        "return": proceeds / cost - 1 if cost > 0 else None,
        "bars": None,
    }


def _bars_between(open_bar, close_bar, step_seconds: float) -> int | None:
    start, end = _bar_time(open_bar), _bar_time(close_bar)
    if start is None or end is None or step_seconds <= 0:
        return None
    return int(round((end - start).total_seconds() / step_seconds))


def read_legs(path, *, interval: str = "4h", limit: int = LEG_LIMIT,
              max_bytes: int = MAX_TAIL_BYTES) -> dict:
    """返回 {"legs": 已平仓腿（新→旧）, "open": 仍在持仓的开仓}，任何异常都退化成空。"""
    step_seconds = interval_ms(interval) / 1000.0
    lots: dict[str, list[dict]] = {}
    legs: list[dict] = []
    for line in _tail_lines(path, max_bytes):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        fill = _fill(rec)
        if fill is None:
            continue
        symbol = fill["symbol"]
        if fill["side"] == "buy":
            lots.setdefault(symbol, []).append(dict(fill, qty_left=fill["qty"]))
            continue
        remaining = fill["qty"]
        queue = lots.get(symbol, [])
        while remaining > _EPS and queue:
            lot = queue[0]
            matched = min(remaining, lot["qty_left"])
            leg = _leg(lot, fill, matched)
            leg["bars"] = _bars_between(lot["bar"], fill["bar"], step_seconds)
            legs.append(leg)
            lot["qty_left"] -= matched
            remaining -= matched
            if lot["qty_left"] <= _EPS:
                queue.pop(0)
    open_lots = [
        {"symbol": symbol, "open_bar": lot["bar"], "entry_price": lot["price"],
         "qty": lot["qty_left"], "fee": lot["fee"] / lot["qty"] * lot["qty_left"],
         "slippage_bps": lot["slip"]}
        for symbol, queue in lots.items() for lot in queue if lot["qty_left"] > _EPS
    ]
    legs.reverse()
    return {"legs": legs[:limit], "open": open_lots}


def summarize(legs: list[dict]) -> dict:
    """近几笔的磨损统计：腿数、盈利笔数、合计费用、平均滑点与平均持有时长。"""
    slips = [leg["slippage_bps"] for leg in legs if leg.get("slippage_bps") is not None]
    bars = [leg["bars"] for leg in legs if leg.get("bars") is not None]
    returns = [leg["return"] for leg in legs if leg.get("return") is not None]
    return {
        "count": len(legs),
        "wins": sum(1 for value in returns if value > 0),
        "fee": round(sum(leg.get("fee") or 0.0 for leg in legs), 6),
        "avg_slippage_bps": round(sum(slips) / len(slips), 2) if slips else None,
        "avg_bars": round(sum(bars) / len(bars), 1) if bars else None,
    }
