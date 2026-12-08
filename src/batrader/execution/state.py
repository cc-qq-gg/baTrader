"""纸面账户状态：原子持久化 + 追加式日志（WAL 语义）。"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

STATE_VERSION = 3
BACKUP_SUFFIX = ".bak"


class StateCorrupt(RuntimeError):
    """状态文件读不出来。宁可停机，也不能让它被读成「还没有账户」。"""


def _backup_path(path: Path) -> Path:
    return path.with_name(path.name + BACKUP_SUFFIX)


def _fsync_dir(directory: Path) -> None:
    """rename 这一步也得落盘，否则掉电后目录项丢失，读到的还是老文件。"""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    """临时名必须每次唯一：固定 .tmp 时两个写者会踩同一个文件，rename 出去的就是半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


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


def _parse(text: str) -> dict | None:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_state(path: Path, *, on_recover=None) -> PaperState | None:
    """主文件坏了就退到 .bak，两份都坏才报错。

    不返回 None：调用方把 None 当「还没有账户」，实盘会照交易所余额重建持仓，
    等于把一次坏盘读成一次满仓。on_recover 让调用方（引擎）把回退记进审计日志，
    静默恢复会被读成「账户一直是最新的」。
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = _parse(path.read_text(encoding="utf-8"))
    except OSError:
        data = None
    if data is not None:
        return PaperState.from_dict(data)

    backup = _backup_path(path)
    try:
        fallback = _parse(backup.read_text(encoding="utf-8"))
    except OSError:
        fallback = None
    if fallback is not None:
        if on_recover is not None:
            on_recover(f"{path.name} 读不出（截断或非法 JSON），已回退到 {backup.name}；"
                       f"这份快照可能落后于最后一次成交")
        return PaperState.from_dict(fallback)

    raise StateCorrupt(
        f"{path.name} 与 {backup.name} 都读不出账户状态，拒绝按「空账户」启动；"
        f"先核对交易所持仓，再决定是修 JSON 还是删掉这两个文件重新建仓")


def save_state(path: Path, st: PaperState) -> None:
    path = Path(path)
    st.updated_at = _now()
    text = json.dumps(st.to_dict(), ensure_ascii=False, indent=2)
    _atomic_write(path, text)
    _atomic_write(_backup_path(path), text)


def append_journal(path: Path, rec: dict, *, durable: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        fh.flush()
        if durable:
            os.fsync(fh.fileno())
