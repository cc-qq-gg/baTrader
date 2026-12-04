"""纸面账户状态：原子持久化 + 追加式日志（WAL 语义）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

STATE_VERSION = 3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class PaperState:
    cash: float
    positions: dict[str, float] = field(default_factory=dict)
    last_bar: str | None = None
    last_target: list[str] = field(default_factory=list)
    trades: int = 0
    fees_paid: float = 0.0
    equity_curve: list[dict] = field(default_factory=list)
    capital: float = 0.0
    pending_orders: list[dict] = field(default_factory=list)
    last_reconcile: dict | None = None
    avg_cost: dict[str, float] = field(default_factory=dict)
    updated_at: str = field(default_factory=_now)
    version: int = STATE_VERSION

    def equity(self, prices: dict[str, float]) -> float:
        total = self.cash
        for sym, qty in self.positions.items():
            px = prices.get(sym)
            if px is None or qty == 0:
                continue
            total += qty * float(px)
        return total

    def apply_fill(self, symbol: str, side: str, qty: float, price: float) -> None:
        """按成交维护持仓数量与加权平均成本；部分卖出不改变成本，清仓即删除成本。"""
        qty = float(qty)
        price = float(price)
        if qty <= 0 or price <= 0:
            return
        held = float(self.positions.get(symbol, 0.0))
        if side == "buy":
            new_qty = held + qty
            prev_cost = float(self.avg_cost.get(symbol, 0.0))
            self.avg_cost[symbol] = (prev_cost * held + qty * price) / new_qty
            self.positions[symbol] = new_qty
        else:
            remaining = held - qty
            if remaining <= 1e-12:
                self.positions.pop(symbol, None)
                self.avg_cost.pop(symbol, None)
            else:
                self.positions[symbol] = remaining

    def weights(self, prices: dict[str, float]) -> dict[str, float]:
        eq = self.equity(prices)
        if eq <= 0:
            return {}
        return {s: q * prices.get(s, 0.0) / eq for s, q in self.positions.items() if q > 0}

    def prune_dust(self, prices: dict[str, float], min_notional: float = 0.01) -> None:
        for sym in list(self.positions):
            qty = self.positions[sym]
            if qty <= 0 or qty * prices.get(sym, 0.0) < min_notional:
                self.positions.pop(sym, None)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "capital": self.capital,
            "cash": self.cash,
            "positions": self.positions,
            "last_bar": self.last_bar,
            "last_target": self.last_target,
            "trades": self.trades,
            "fees_paid": self.fees_paid,
            "equity_curve": self.equity_curve,
            "pending_orders": self.pending_orders,
            "last_reconcile": self.last_reconcile,
            "avg_cost": self.avg_cost,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PaperState":
        return cls(
            cash=float(d.get("cash", 0.0)),
            positions={k: float(v) for k, v in (d.get("positions") or {}).items()},
            last_bar=d.get("last_bar"),
            last_target=list(d.get("last_target") or []),
            trades=int(d.get("trades", 0)),
            fees_paid=float(d.get("fees_paid", 0.0)),
            equity_curve=list(d.get("equity_curve") or []),
            capital=float(d.get("capital", 0.0)),
            pending_orders=list(d.get("pending_orders") or []),
            last_reconcile=d.get("last_reconcile"),
            avg_cost={k: float(v) for k, v in (d.get("avg_cost") or {}).items()},
            updated_at=d.get("updated_at") or _now(),
            version=int(d.get("version", STATE_VERSION)),
        )


def load_state(path: Path) -> PaperState | None:
    path = Path(path)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return PaperState.from_dict(data)


def save_state(path: Path, st: PaperState) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    st.updated_at = _now()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(st.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def append_journal(path: Path, rec: dict, *, durable: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        fh.flush()
        if durable:
            os.fsync(fh.fileno())
