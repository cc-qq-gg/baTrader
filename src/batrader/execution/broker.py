"""纸面撮合：按目标权重在给定价格上买卖，收取手续费与滑点。"""

from __future__ import annotations

from dataclasses import dataclass, asdict

MIN_TRADE_NOTIONAL = 1.0


@dataclass
class Fill:
    symbol: str
    side: str
    qty: float
    price: float
    notional: float
    fee: float

    def to_dict(self) -> dict:
        return asdict(self)


class PaperBroker:
    """单账户纸面撮合器。金额单位 USDT，数量为标的数量（允许小数）。"""

    def __init__(self, cash: float, fee_bps: float, slippage_bps: float = 0.0):
        self.cash = float(cash)
        self.positions: dict[str, float] = {}
        self.fee_rate = fee_bps / 1e4
        self.slip_rate = slippage_bps / 1e4

    def equity(self, prices: dict[str, float]) -> float:
        total = self.cash
        for sym, qty in self.positions.items():
            px = prices.get(sym)
            if px is not None:
                total += qty * float(px)
        return total

    def buy(self, symbol: str, quote_amount: float, price: float) -> Fill | None:
        """用 quote_amount 现金买入；手续费从该金额中扣除。"""
        quote_amount = min(float(quote_amount), self.cash)
        if quote_amount < MIN_TRADE_NOTIONAL or price <= 0:
            return None
        fill_price = price * (1.0 + self.slip_rate)
        fee = quote_amount * self.fee_rate
        qty = (quote_amount - fee) / fill_price
        if qty <= 0:
            return None
        self.cash -= quote_amount
        self.positions[symbol] = self.positions.get(symbol, 0.0) + qty
        return Fill(symbol, "buy", qty, fill_price, quote_amount, fee)

    def sell(self, symbol: str, qty: float, price: float) -> Fill | None:
        held = self.positions.get(symbol, 0.0)
        qty = min(float(qty), held)
        if qty <= 0 or price <= 0:
            return None
        fill_price = price * (1.0 - self.slip_rate)
        notional = qty * fill_price
        if notional < MIN_TRADE_NOTIONAL:
            return None
        fee = notional * self.fee_rate
        self.cash += notional - fee
        left = held - qty
        if left <= 1e-12:
            self.positions.pop(symbol, None)
        else:
            self.positions[symbol] = left
        return Fill(symbol, "sell", qty, fill_price, notional, fee)

    def rebalance(self, target_weights: dict[str, float], prices: dict[str, float]) -> list[Fill]:
        """先卖出非目标，再按目标权重补足/减仓。"""
        fills: list[Fill] = []
        equity = self.equity(prices)
        if equity <= 0:
            return fills

        # 1) 清掉不在目标里的持仓
        for sym in list(self.positions):
            if target_weights.get(sym, 0.0) <= 0 and sym in prices:
                f = self.sell(sym, self.positions[sym], float(prices[sym]))
                if f:
                    fills.append(f)

        # 2) 调整目标持仓
        for sym, weight in target_weights.items():
            if weight <= 0:
                continue
            price = prices.get(sym)
            if price is None or price <= 0:
                continue
            target_value = equity * float(weight)
            current_value = self.positions.get(sym, 0.0) * float(price)
            delta = target_value - current_value
            if delta > MIN_TRADE_NOTIONAL:
                f = self.buy(sym, min(delta, self.cash), float(price))
                if f:
                    fills.append(f)
            elif delta < -MIN_TRADE_NOTIONAL:
                qty = min(self.positions.get(sym, 0.0), -delta / float(price))
                f = self.sell(sym, qty, float(price))
                if f:
                    fills.append(f)
        return fills
