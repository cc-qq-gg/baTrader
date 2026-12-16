"""纸面执行引擎：按 bar 推进，幂等、可回放、带停机和陈旧数据保护。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from ..config import AppConfig
from ..data.pipeline import load_panel
from ..data.validate import interval_ms, is_on_grid
from ..logging_setup import AuditLog, utc_now_iso
from ..notify import hooks
from ..strategy.momentum import compute_momentum, compute_weights
from .broker import Fill, PaperBroker
from .state import PaperState, append_journal, load_state, save_state


@dataclass
class StepResult:
    processed: int = 0
    fills: list[dict] = field(default_factory=list)
    equity: float | None = None
    skipped: bool = False
    reason: str | None = None

    def to_dict(self) -> dict:
        return {
            "processed": self.processed,
            "fills": len(self.fills),
            "equity": self.equity,
            "skipped": self.skipped,
            "reason": self.reason,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class PaperEngine:
    def __init__(self, cfg: AppConfig, audit: AuditLog | None = None, *, fee_bps: float | None = None,
                 slippage_bps: float | None = None):
        self.cfg = cfg
        self.audit = audit
        self.state_path = Path(cfg.data.state_dir) / "paper_state.json"
        self.journal_path = Path(cfg.data.state_dir) / "journal.jsonl"
        self.equity_path = Path(cfg.data.state_dir) / "equity.jsonl"
        self.kill_path = Path(cfg.data.state_dir) / "KILL"
        self.heartbeat_path = Path(cfg.data.state_dir) / "heartbeat.json"
        # 独占锁的粒度：纸面和实盘各写各的 state，只有同类会互相踩
        self.lock_kind = "paper"
        self.fee_bps = cfg.execution.paper_fee_bps if fee_bps is None else fee_bps
        self.slippage_bps = cfg.execution.paper_slippage_bps if slippage_bps is None else slippage_bps
        self._durable = True
        # 全量回放时关掉：那是上万根历史 bar，一封都不该发
        self.notify_enabled = True

    # ---------- state ----------

    def load(self) -> PaperState | None:
        return load_state(self.state_path, on_recover=self._state_recovered)

    def _state_recovered(self, detail: str) -> None:
        if self.audit:
            self.audit.event("execution", "state_recovered", detail=detail)

    def save(self, st: PaperState) -> None:
        save_state(self.state_path, st)

    def reset(self) -> PaperState:
        st = PaperState(cash=self.cfg.execution.paper_capital, capital=self.cfg.execution.paper_capital)
        self.save(st)
        if self.audit:
            self.audit.event("execution", "reset", capital=st.cash)
        return st

    def is_killed(self) -> tuple[bool, str | None]:
        if self.kill_path.exists():
            try:
                return True, json.loads(self.kill_path.read_text(encoding="utf-8")).get("reason", "kill")
            except (json.JSONDecodeError, OSError):
                return True, "kill"
        return False, None

    # ---------- core ----------

    def step(self, panel: pd.DataFrame | None = None, *, now: datetime | None = None,
             bootstrap: str = "latest", check_staleness: bool = True,
             limit_pending: bool = True) -> StepResult:
        """处理 last_bar 之后的新 bar。bootstrap=latest 表示首次启动只处理最新一根。"""
        killed, reason = self.is_killed()
        if killed:
            self._audit("execution", "skip", reason="kill_switch", detail=reason)
            if self.notify_enabled:
                hooks.alert(self.cfg, mode=self.cfg.execution.mode, reason="kill_switch", detail=reason or "kill")
            return StepResult(skipped=True, reason=f"kill_switch:{reason}")

        now = now or _now()
        if getattr(now, "tzinfo", None) is not None:
            now = now.replace(tzinfo=None)

        panel = panel if panel is not None else load_panel(self.cfg)
        if panel.empty:
            if self.notify_enabled:
                hooks.alert(self.cfg, mode=self.cfg.execution.mode, reason="no_data",
                            detail="本地 K 线面板为空，无法生成信号")
            return StepResult(skipped=True, reason="no_data")
        panel = panel.sort_index()

        last_bar = panel.index[-1]
        if check_staleness:
            # 从 bar 收盘时刻算起：末根 bar 收盘后才算“可交易的最新数据”
            close_at = last_bar.to_pydatetime() + timedelta(milliseconds=interval_ms(self.cfg.strategy.interval))
            age_h = (now - close_at).total_seconds() / 3600
            if age_h > self.cfg.data.max_staleness_hours:
                self._audit("execution", "skip", reason="stale_data", last_bar=str(last_bar), age_hours=round(age_h, 2))
                if self.notify_enabled:
                    hooks.alert(
                        self.cfg, mode=self.cfg.execution.mode, reason="stale_data",
                        detail=f"末根已收盘 bar {last_bar}，距今 {age_h:.1f}h，"
                               f"超过阈值 {self.cfg.data.max_staleness_hours}h，本次不调仓",
                    )
                return StepResult(skipped=True, reason=f"stale_data:{age_h:.1f}h")

        st = self.load()
        fresh = st is None
        if st is None:
            st = PaperState(cash=self.cfg.execution.paper_capital, capital=self.cfg.execution.paper_capital)
        if st.last_bar is None and bootstrap == "latest":
            # 首次启动 / 刚 reset：只从最新一根开始，不回放历史
            if len(panel) > 1:
                st.last_bar = str(panel.index[-2])
            self.save(st)
            self._audit("execution", "bootstrap", capital=st.cash, last_bar=st.last_bar, fresh=fresh)
        elif fresh:
            self.save(st)
            self._audit("execution", "bootstrap", capital=st.cash, last_bar=st.last_bar, fresh=fresh)

        momentum = compute_momentum(panel, self.cfg.strategy.n)
        weights = compute_weights(
            momentum, top_k=self.cfg.strategy.top_k, entry=self.cfg.strategy.entry, exit=self.cfg.strategy.exit
        )

        last_ts = pd.Timestamp(st.last_bar) if st.last_bar else None
        if last_ts is not None and not is_on_grid(last_ts, interval_ms(self.cfg.strategy.interval)):
            # 状态来自另一个周期（如 4h 切 6h）：补跑会误回放旧网格，拒绝推进等人工 reset
            self._audit("execution", "skip", reason="state_interval_mismatch", last_bar=st.last_bar,
                        interval=self.cfg.strategy.interval)
            if self.notify_enabled:
                hooks.alert(
                    self.cfg, mode=self.cfg.execution.mode, reason="state_interval_mismatch",
                    detail=f"纸面状态 last_bar={st.last_bar} 不在 {self.cfg.strategy.interval} 网格上，"
                           "确认后运行 batrader paper --reset",
                )
            return StepResult(skipped=True, reason="state_interval_mismatch")
        pending = weights.index if last_ts is None else weights.index[weights.index > last_ts]
        if limit_pending and len(pending) > self.cfg.execution.catchup_limit:
            self._audit(
                "execution", "catchup_trim", pending=int(len(pending)), limit=self.cfg.execution.catchup_limit
            )
            pending = pending[-self.cfg.execution.catchup_limit:]

        if len(pending) == 0:
            return StepResult(processed=0, equity=st.equity(self._prices(panel, panel.index[-1])))

        broker = PaperBroker(st.cash, self.fee_bps, self.slippage_bps)
        broker.positions = dict(st.positions)
        result = StepResult()
        prices: dict[str, float] = {}
        # 一次 step 一封信：跨多根 bar 补跑时把成交攒起来，末尾统一 flush
        batch = hooks.Batch(
            self.cfg, mode=self.cfg.execution.mode, journal=self.journal_path, measured=False,
            counters=lambda: {"trades": st.trades, "fees_paid": st.fees_paid},
            enabled=self.notify_enabled,
        )

        try:
            for bar in pending:
                prices = {s: float(panel.at[bar, s]) for s in panel.columns if pd.notna(panel.at[bar, s])}
                row = weights.loc[bar]
                target = {s: float(w) for s, w in row.items() if w > 0 and s in prices}
                target_set = sorted(target)
                changed = target_set != sorted(st.last_target)
                snapshot = _bar_snapshot(momentum, weights, bar, self.cfg)

                self._audit("signal", "bar_snapshot", previous=sorted(st.last_target), **snapshot)
                if changed:
                    self._audit(
                        "signal", "bar_decision", bar=str(bar), target=target_set or ["USDT"],
                        previous=sorted(st.last_target),
                        momentum={s: round(float(momentum.at[bar, s]), 6) for s in target if pd.notna(momentum.at[bar, s])},
                    )

                equity_before = broker.equity(prices)
                if changed:
                    batch.note_signal(
                        bar=bar, previous=sorted(st.last_target), target=target_set,
                        rows=snapshot["rows"],
                        momentum={s: float(momentum.at[bar, s]) for s in target if pd.notna(momentum.at[bar, s])},
                        prices=prices, equity=equity_before,
                    )
                if target_set or st.positions:
                    fills = broker.rebalance(target, prices)
                    equity_after = broker.equity(prices)
                    payloads = self._apply_fills(
                        st, fills, bar, equity_after,
                        prices=prices, target=target_set, equity_before=equity_before,
                    )
                    result.fills.extend(payloads)
                    if payloads:
                        batch.add_fills(payloads, equity_before=equity_before, equity_after=equity_after)

                st.last_bar = str(bar)
                st.last_target = target_set
                st.cash = broker.cash
                st.positions = dict(broker.positions)
                eq = broker.equity(prices)
                _push_equity(st, str(bar), eq)
                _append_equity(self.equity_path, st, bar, prices, eq, durable=self._durable)
                save_state(self.state_path, st)
                result.processed += 1
        finally:
            batch.flush()

        result.equity = broker.equity(prices) if prices else st.equity(self._prices(panel, panel.index[-1]))
        self._reconcile(st, broker, prices)
        return result

    def replay(self, panel: pd.DataFrame | None = None, *, now: datetime | None = None) -> StepResult:
        """从第一根 bar 全量回放（会重置纸面账户），用于与回测对拍。"""
        self.reset()
        st = self.load()
        assert st is not None
        st.last_bar = None
        self.save(st)
        # 全量回放会写上万行日志/权益流水，逐行 fsync 过慢；仍逐行 flush，进程内可读
        self._durable = False
        self.notify_enabled = False
        try:
            return self.step(panel, now=now, bootstrap="first", check_staleness=False, limit_pending=False)
        finally:
            self._durable = True
            self.notify_enabled = True

    # ---------- helpers ----------

    def _prices(self, panel: pd.DataFrame, bar) -> dict[str, float]:
        return {s: float(panel.at[bar, s]) for s in panel.columns if pd.notna(panel.at[bar, s])}

    def _apply_fills(self, st: PaperState, fills: list[Fill], bar, equity_after: float, *,
                     prices: dict[str, float], target: list[str], equity_before: float) -> list[dict]:
        payloads = []
        for f in fills:
            st.apply_fill(f.symbol, f.side, f.qty, f.price)
            signal_close = prices.get(f.symbol)
            slip = _slippage_bps(f.side, f.price, signal_close)
            rec = {
                "ts": utc_now_iso(),
                "bar": str(bar),
                "signal_bar": str(bar),
                "signal_close": round(signal_close, 10) if signal_close else None,
                "slippage_bps": slip,
                "target_after": sorted(target),
                "equity_before": round(equity_before, 6),
                "order_id": _order_id(bar, f),
                **f.to_dict(),
                "equity_after": round(equity_after, 6),
            }
            append_journal(self.journal_path, rec, durable=self._durable)
            st.trades += 1
            st.fees_paid += f.fee
            self._audit("order", "fill", **rec)
            payloads.append({**f.to_dict(), "bar": str(bar), "ts": rec["ts"],
                             "slippage_bps": slip, "signal_price": signal_close})
        return payloads

    def _reconcile(self, st: PaperState, broker: PaperBroker, prices: dict[str, float]) -> None:
        persisted = st.equity(prices) if prices else None
        live = broker.equity(prices) if prices else None
        drift = None
        if persisted is not None and live is not None:
            drift = abs(persisted - live)
        ok = st.cash >= -1e-6 and all(q >= 0 for q in st.positions.values()) and (drift is None or drift < 1e-6)
        self._audit(
            "reconcile",
            "ok" if ok else "drift",
            cash=round(st.cash, 6),
            positions={k: round(v, 10) for k, v in st.positions.items()},
            equity=round(live, 6) if live is not None else None,
            drift=drift,
            last_bar=st.last_bar,
        )

    def _audit(self, stage: str, event: str, **payload) -> None:
        if self.audit:
            self.audit.event(stage, event, durable=self._durable, **payload)


def _order_id(bar, f: Fill) -> str:
    raw = f"{bar}|{f.symbol}|{f.side}|{f.qty:.12f}|{f.price:.8f}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _push_equity(st: PaperState, bar: str, equity: float) -> None:
    st.equity_curve.append({"t": bar, "v": round(equity, 6)})
    if len(st.equity_curve) > 5000:
        st.equity_curve = st.equity_curve[::2]


def _slippage_bps(side: str, fill_price: float, signal_price: float | None) -> float | None:
    """成交价相对信号收盘价的不利滑点，正数表示吃亏。"""
    if not signal_price or not fill_price:
        return None
    diff = fill_price / signal_price - 1
    if side == "sell":
        diff = -diff
    return round(diff * 1e4, 4)


def _bar_snapshot(momentum: pd.DataFrame, weights: pd.DataFrame, bar, cfg: AppConfig) -> dict:
    """每根已处理 bar 的全标的信号快照，供盘后复盘裁决依据。"""
    rows = []
    for sym in momentum.columns:
        m = momentum.at[bar, sym]
        w = weights.at[bar, sym] if sym in weights.columns else 0.0
        rows.append({
            "symbol": sym,
            "momentum": round(float(m), 6) if pd.notna(m) else None,
            "weight": round(float(w), 6) if pd.notna(w) else 0.0,
        })
    ranked = sorted(rows, key=lambda r: (r["momentum"] is None, -(r["momentum"] or 0.0)))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i if r["momentum"] is not None else None
    target = sorted(r["symbol"] for r in rows if r["weight"] > 0)
    return {
        "bar": str(bar),
        "rows": rows,
        "target": target or ["USDT"],
        "entry": cfg.strategy.entry,
        "exit": cfg.strategy.exit,
        "top_k": cfg.strategy.top_k,
    }


def _append_equity(path: Path, st: PaperState, bar, prices: dict[str, float], equity: float, *,
                   durable: bool = True) -> None:
    """逐 bar 的不删档权益流水；state.equity_curve 有 5000 点上限，长期回放靠这份文件。"""
    weights = st.weights(prices)
    append_journal(path, {
        "ts": utc_now_iso(),
        "bar": str(bar),
        "equity": round(float(equity), 6),
        "cash": round(float(st.cash), 6),
        "positions": {k: round(float(v), 10) for k, v in st.positions.items()},
        "exposure": round(sum(weights.values()), 6),
    }, durable=durable)
