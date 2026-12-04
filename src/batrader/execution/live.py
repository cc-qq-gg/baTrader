"""实盘执行引擎：ccxt 行情、幂等下单、部分成交恢复、余额对账与漂移拦截。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from ..config import AppConfig
from ..data.pipeline import load_panel
from ..data.validate import interval_ms
from ..logging_setup import AuditLog, utc_now_iso
from ..strategy.momentum import compute_momentum, compute_weights
from .broker import PaperBroker
from .engine import StepResult, _append_equity, _bar_snapshot, _now, _push_equity, _slippage_bps
from .exchange import BinanceExchange, ExchangeError, OrderResult, client_order_id
from .state import PaperState, append_journal, load_state, save_state


class LiveEngine:
    """信号仍按 4h 收盘计算；实盘只处理最近一根已收盘 bar，不补历史信号。"""

    def __init__(
        self,
        cfg: AppConfig,
        exchange: BinanceExchange | None = None,
        audit: AuditLog | None = None,
        *,
        dry_run: bool = False,
    ):
        self.cfg = cfg
        self.audit = audit
        self.exchange = exchange
        self.dry_run = dry_run
        suffix = ".dryrun" if dry_run else ""
        self.state_path = Path(cfg.data.state_dir) / f"live_state{suffix}.json"
        self.journal_path = Path(cfg.data.state_dir) / f"live_journal{suffix}.jsonl"
        self.equity_path = Path(cfg.data.state_dir) / f"equity-live{suffix}.jsonl"
        self.heartbeat_path = Path(cfg.data.state_dir) / f"heartbeat-live{suffix}.json"
        self.kill_path = Path(cfg.data.state_dir) / "KILL"
        self.quote = cfg.execution.quote_currency
        self._broker = PaperBroker(
            cfg.execution.paper_capital,
            cfg.execution.paper_fee_bps,
            cfg.execution.paper_slippage_bps,
        )

    # ---------- state ----------

    def load(self) -> PaperState | None:
        return load_state(self.state_path)

    def save(self, st: PaperState) -> None:
        save_state(self.state_path, st)

    def reset(self) -> None:
        if self.state_path.exists():
            self.state_path.unlink()
        self._audit("execution", "reset", dry_run=self.dry_run)

    def is_killed(self) -> tuple[bool, str | None]:
        if self.kill_path.exists():
            try:
                return True, json.loads(self.kill_path.read_text(encoding="utf-8")).get("reason", "kill")
            except (json.JSONDecodeError, OSError):
                return True, "kill"
        return False, None

    # ---------- core ----------

    def step(self, panel: pd.DataFrame | None = None, *, now: datetime | None = None,
             check_staleness: bool = True) -> StepResult:
        killed, reason = self.is_killed()
        if killed:
            self._audit("execution", "skip", reason="kill_switch", detail=reason)
            return StepResult(skipped=True, reason=f"kill_switch:{reason}")

        now = now or self._clock()
        if getattr(now, "tzinfo", None) is not None:
            now = now.replace(tzinfo=None)
        injected = panel is not None
        try:
            panel = panel if panel is not None else self._fetch_panel()
        except ExchangeError as exc:
            self._audit("exchange", "panel_error", error=str(exc))
            return StepResult(skipped=True, reason="exchange_panel_error")

        if panel is None or panel.empty:
            return StepResult(skipped=True, reason="no_data")
        panel = panel.sort_index()
        if injected:
            # 内部抓取已在 _fetch_panel 丢弃进行中 bar；再叠时钟过滤会在钟慢时多丢一根
            panel = self._closed_only(panel, now)
        if panel.empty:
            return StepResult(skipped=True, reason="no_closed_bar")

        last_bar = panel.index[-1]
        close_at = last_bar.to_pydatetime() + timedelta(milliseconds=interval_ms(self.cfg.strategy.interval))
        age_h = (now - close_at).total_seconds() / 3600
        if check_staleness and age_h > self.cfg.execution.live_max_staleness_hours:
            self._audit("execution", "skip", reason="stale_live_data", last_bar=str(last_bar),
                        age_hours=round(age_h, 2))
            return StepResult(skipped=True, reason=f"stale_live_data:{age_h:.1f}h")

        st = self.load()
        prices = self._prices(panel, panel.index[-1])
        try:
            if st is None:
                st = self._bootstrap(panel, prices)
            else:
                if not self.dry_run:
                    drift = self._check_drift(st, prices, allow=bool(st.pending_orders))
                    if drift["blocked"]:
                        return StepResult(skipped=True, reason=f"reconcile_drift:{drift['pct']:.2f}%",
                                          equity=drift["exchange_equity"])
                    if not self._resolve_pending(st):
                        return StepResult(skipped=True, reason="pending_order",
                                          equity=self._local_equity(st, prices))
                    self._sync_balances(st, prices)
                    self.save(st)
        except ExchangeError as exc:
            self._audit("exchange", "account_error", error=str(exc))
            return StepResult(skipped=True, reason="exchange_account_error")

        momentum = compute_momentum(panel, self.cfg.strategy.n)
        weights = compute_weights(
            momentum, top_k=self.cfg.strategy.top_k, entry=self.cfg.strategy.entry, exit=self.cfg.strategy.exit
        )

        last_ts = pd.Timestamp(st.last_bar) if st.last_bar else None
        pending = weights.index if last_ts is None else weights.index[weights.index > last_ts]
        if len(pending) > 1:
            self._audit("execution", "live_skip_bars", dropped=int(len(pending) - 1), last_bar=str(pending[-1]))
            pending = pending[-1:]

        if len(pending) == 0:
            return StepResult(processed=0, equity=self._local_equity(st, prices))

        result = StepResult()
        for bar in pending:
            bar_prices = self._prices(panel, bar)
            row = weights.loc[bar]
            target = {s: float(w) for s, w in row.items() if w > 0 and s in bar_prices}
            target_set = sorted(target)
            self._audit(
                "signal", "bar_snapshot", previous=sorted(st.last_target),
                **_bar_snapshot(momentum, weights, bar, self.cfg),
            )
            if target_set != sorted(st.last_target):
                self._audit(
                    "signal", "bar_decision", bar=str(bar), target=target_set or ["USDT"],
                    previous=sorted(st.last_target),
                    momentum={s: round(float(momentum.at[bar, s]), 6) for s in target
                              if pd.notna(momentum.at[bar, s])},
                )

            if self.dry_run:
                fills = self._dry_run_rebalance(st, target, bar_prices, bar)
                result.fills.extend(fills)
            else:
                try:
                    if not self._execute_target(st, target, bar_prices, bar):
                        self.save(st)
                        return StepResult(processed=result.processed, fills=result.fills, skipped=True,
                                          reason="pending_order", equity=self._local_equity(st, bar_prices))
                    self._sync_balances(st, bar_prices)
                except ExchangeError as exc:
                    self._audit("exchange", "execution_error", bar=str(bar), error=str(exc))
                    self.save(st)
                    return StepResult(processed=result.processed, fills=result.fills, skipped=True,
                                      reason="exchange_error", equity=self._local_equity(st, bar_prices))

            st.last_bar = str(bar)
            st.last_target = target_set
            equity = self._local_equity(st, bar_prices)
            _push_equity(st, str(bar), equity)
            _append_equity(self.equity_path, st, bar, bar_prices, equity)
            self.save(st)
            result.processed += 1
            result.equity = equity

        if result.equity is None:
            result.equity = self._local_equity(st, prices)
        if not self.dry_run:
            try:
                self._reconcile_state(st, prices)
            except ExchangeError as exc:
                self._audit("exchange", "reconcile_error", error=str(exc))
        return result

    # ---------- account ----------

    def reconcile(self) -> dict:
        st = self.load()
        panel = self._fetch_panel()
        if panel.empty:
            raise ExchangeError("无可用行情，无法估值对账")
        prices = self._prices(panel, panel.index[-1])
        if st is None:
            try:
                free, total = self.exchange.balances()
            except ExchangeError as exc:
                self._audit("exchange", "reconcile_error", error=str(exc))
                raise
            report = {
                "state": None,
                "cash": free.get(self.quote, 0.0),
                "positions": {s: total.get(self._base(s), 0.0) for s in self.cfg.strategy.universe
                              if total.get(self._base(s), 0.0) > 0},
                "exchange_equity": self._balance_equity(free, total, prices),
                "drift_pct": 0.0,
                "blocked": False,
            }
            return report
        drift = self._check_drift(st, prices)
        st.last_reconcile = drift
        self.save(st)
        return drift

    def sync(self) -> dict:
        panel = self._fetch_panel()
        if panel.empty:
            raise ExchangeError("无可用行情，无法估值同步")
        prices = self._prices(panel, panel.index[-1])
        st = self.load()
        if st is None:
            st = PaperState(cash=0.0, capital=0.0)
        st.pending_orders = []
        self._sync_balances(st, prices)
        if st.capital <= 0:
            st.capital = st.equity(prices)
        self._reconcile_state(st, prices)
        self.save(st)
        self._audit("reconcile", "sync", cash=round(st.cash, 6),
                    positions={k: round(v, 10) for k, v in st.positions.items()},
                    equity=round(st.equity(prices), 6))
        return {"cash": st.cash, "positions": dict(st.positions), "equity": st.equity(prices)}

    # ---------- execution ----------

    def _bootstrap(self, panel: pd.DataFrame, prices: dict[str, float]) -> PaperState:
        if self.dry_run:
            st = PaperState(cash=self.cfg.execution.paper_capital, capital=self.cfg.execution.paper_capital)
        else:
            free, total = self.exchange.balances()
            positions = {s: total.get(self._base(s), 0.0) for s in self.cfg.strategy.universe
                         if total.get(self._base(s), 0.0) > 0}
            st = PaperState(cash=free.get(self.quote, 0.0), positions=positions, capital=0.0)
            st.capital = st.equity(prices) or st.cash
        if len(panel) > 1:
            st.last_bar = str(panel.index[-2])
        self.save(st)
        self._audit("execution", "bootstrap", dry_run=self.dry_run, last_bar=st.last_bar,
                    cash=round(st.cash, 6),
                    positions={k: round(v, 10) for k, v in st.positions.items()})
        return st

    def _execute_target(self, st: PaperState, target: dict[str, float], prices: dict[str, float], bar) -> bool:
        """先卖后买；任一单未确认即返回 False，last_bar 不推进，下轮先恢复。"""
        min_notional = self.cfg.execution.live_min_rebalance_notional
        buffer = self.cfg.execution.live_fee_buffer

        free, total = self.exchange.balances()
        equity = self._balance_equity(free, total, prices)

        for sym in self.cfg.strategy.universe:
            qty = float(total.get(self._base(sym), 0.0))
            if qty <= 0 or sym in target:
                continue
            price = prices.get(sym)
            if price is None:
                self._audit("order", "skip", reason="no_price", symbol=sym, side="sell")
                continue
            notional = qty * price
            if notional < min_notional:
                self._audit("order", "skip", reason="dust", symbol=sym, side="sell", notional=round(notional, 6))
                continue
            cid = client_order_id(bar, sym, "sell")
            res = self._place(st, sym, "sell", qty, cid, price, equity, bar, target=sorted(target))
            if res is None or not res.done:
                return False

        free, total = self.exchange.balances()
        equity = self._balance_equity(free, total, prices)

        for sym, weight in target.items():
            price = prices.get(sym)
            if price is None or price <= 0:
                self._audit("order", "skip", reason="no_price", symbol=sym, side="buy")
                continue
            target_value = equity * float(weight) * (1.0 - buffer)
            current = float(total.get(self._base(sym), 0.0)) * price
            delta = target_value - current
            if delta < min_notional:
                continue
            budget = min(delta, max(0.0, free.get(self.quote, 0.0)) * (1.0 - buffer))
            qty = self.exchange.quantize_qty(sym, budget / price)
            filters = self.exchange.filters(sym)
            if qty <= 0 or qty < filters.min_qty:
                self._audit("order", "skip", reason="min_qty", symbol=sym, side="buy", qty=qty)
                continue
            if qty * price < max(min_notional, filters.min_notional):
                self._audit("order", "skip", reason="min_notional", symbol=sym, side="buy",
                            notional=round(qty * price, 6), min_notional=filters.min_notional)
                continue
            cid = client_order_id(bar, sym, "buy")
            res = self._place(st, sym, "buy", qty, cid, price, equity, bar, target=sorted(target))
            if res is None or not res.done:
                return False
            free[self.quote] = max(0.0, free.get(self.quote, 0.0) - res.notional - res.fee_quote)
        return True

    def _place(self, st: PaperState, symbol: str, side: str, qty: float, cid: str,
               price: float, equity: float, bar, *, target: list[str]) -> OrderResult | None:
        self._audit("order", "submitted", bar=str(bar), symbol=symbol, side=side, qty=qty,
                    cid=cid, price=price, target_after=target, dry_run=self.dry_run)
        try:
            res = self.exchange.place_and_wait(symbol, side, qty, cid, price_hint=price)
        except ExchangeError as exc:
            # 网络/超时后订单可能已存在，记入 pending，由下一轮按 clientOrderId 查回
            st.pending_orders.append({
                "client_order_id": cid, "symbol": symbol, "side": side, "qty": qty,
                "bar": str(bar), "attempts": 0, "status": "unknown",
                "signal_close": price, "target_after": target,
            })
            self._audit("order", "unknown", symbol=symbol, side=side, cid=cid, error=str(exc))
            return None
        self._record_order(st, res, equity, bar, signal_price=price, target=target)
        return res

    def _record_order(self, st: PaperState, res: OrderResult, equity: float, bar, *,
                      signal_price: float, target: list[str]) -> None:
        slip = _slippage_bps(res.side, res.avg_price, signal_price)
        rec = {
            "ts": utc_now_iso(),
            "bar": str(bar),
            "signal_bar": str(bar),
            "signal_close": round(signal_price, 10) if signal_price else None,
            "slippage_bps": slip,
            "target_after": sorted(target),
            "equity_before": round(equity, 6),
            **res.to_dict(),
            "equity_after": round(equity, 6),
            "dry_run": self.dry_run,
        }
        append_journal(self.journal_path, rec)
        if res.filled_qty > 0:
            st.apply_fill(res.symbol, res.side, res.filled_qty, res.avg_price)
            st.trades += 1
            st.fees_paid += res.fee_quote
            self._audit("order", "fill", **rec)
        if res.done:
            st.pending_orders = [p for p in st.pending_orders if p["client_order_id"] != res.client_order_id]
        elif res.failed:
            st.pending_orders = [p for p in st.pending_orders if p["client_order_id"] != res.client_order_id]
            self._audit("order", "rejected", **rec)
        else:
            if not any(p["client_order_id"] == res.client_order_id for p in st.pending_orders):
                st.pending_orders.append({
                    "client_order_id": res.client_order_id, "order_id": res.order_id,
                    "symbol": res.symbol, "side": res.side, "qty": res.requested_qty,
                    "bar": str(bar), "attempts": 0, "status": res.status,
                    "applied_filled": res.filled_qty, "applied_fee": res.fee_quote,
                    "signal_close": signal_price, "target_after": sorted(target),
                })
            self._audit("order", "pending", **rec)

    def _resolve_pending(self, st: PaperState) -> bool:
        if not st.pending_orders:
            return True
        remaining: list[dict] = []
        for p in st.pending_orders:
            raw = self.exchange.fetch_by_cid(p["symbol"], p["client_order_id"])
            if raw is None:
                p["attempts"] = int(p.get("attempts", 0)) + 1
                remaining.append(p)
                self._audit("order", "pending_unresolved", cid=p["client_order_id"], attempts=p["attempts"])
                continue
            res = self.exchange.result_from_raw(
                raw, p["symbol"], p["side"], p["client_order_id"], float(p["qty"])
            )
            new_filled = max(0.0, res.filled_qty - float(p.get("applied_filled", 0.0)))
            new_fee = max(0.0, res.fee_quote - float(p.get("applied_fee", 0.0)))
            if new_filled > 0:
                st.apply_fill(p["symbol"], p["side"], new_filled, res.avg_price)
                st.trades += 1
                st.fees_paid += new_fee
                signal_close = p.get("signal_close")
                append_journal(self.journal_path, {
                    "ts": utc_now_iso(),
                    "bar": p.get("bar"),
                    "signal_bar": p.get("bar"),
                    "signal_close": signal_close,
                    "slippage_bps": _slippage_bps(res.side, res.avg_price, signal_close),
                    "target_after": p.get("target_after") or [],
                    "recovered": True,
                    **res.to_dict(),
                })
                self._audit("order", "recovered_fill", **res.to_dict())
            if res.failed:
                self._audit("order", "rejected", **res.to_dict())
            elif res.done:
                if new_filled <= 0:
                    self._audit("order", "empty_fill", **res.to_dict())
            else:
                p["applied_filled"] = max(float(p.get("applied_filled", 0.0)), res.filled_qty)
                p["applied_fee"] = max(float(p.get("applied_fee", 0.0)), res.fee_quote)
                p["status"] = res.status
                remaining.append(p)
        st.pending_orders = remaining
        self.save(st)
        return not remaining

    def _dry_run_rebalance(self, st: PaperState, target: dict[str, float], prices: dict[str, float],
                           bar) -> list[dict]:
        self._broker.cash = st.cash
        self._broker.positions = dict(st.positions)
        equity_before = self._broker.equity(prices)
        fills = self._broker.rebalance(target, prices)
        equity = self._broker.equity(prices)
        out: list[dict] = []
        for f in fills:
            st.apply_fill(f.symbol, f.side, f.qty, f.price)
            signal_close = prices.get(f.symbol)
            rec = {
                "ts": utc_now_iso(),
                "bar": str(bar),
                "signal_bar": str(bar),
                "signal_close": round(signal_close, 10) if signal_close else None,
                "slippage_bps": _slippage_bps(f.side, f.price, signal_close),
                "target_after": sorted(target),
                "equity_before": round(equity_before, 6),
                "client_order_id": client_order_id(bar, f.symbol, f.side),
                **f.to_dict(),
                "equity_after": round(equity, 6),
                "dry_run": True,
            }
            append_journal(self.journal_path, rec)
            st.trades += 1
            st.fees_paid += f.fee
            self._audit("order", "dry_fill", **rec)
            out.append(rec)
        st.cash = self._broker.cash
        st.positions = dict(self._broker.positions)
        return out

    # ---------- helpers ----------

    def _fetch_panel(self) -> pd.DataFrame:
        if self.exchange is None:
            raise ExchangeError("缺少交易所客户端，无法获取行情")
        recent = self.exchange.fetch_panel(
            self.cfg.strategy.universe, limit=max(400, self.cfg.strategy.n * 3)
        )
        # 交易所每次最多只多给一根「进行中」的末行：丢弃它即得最后一根已收盘 bar，
        # 不依赖任何时钟（钟差只退化为最多晚一根）。
        dropped = recent.index[-1] if len(recent) else None
        if dropped is not None:
            recent = recent.iloc[:-1]
        try:
            local = load_panel(self.cfg)
        except RuntimeError:
            local = None
        if local is None or local.empty:
            merged = recent
        else:
            merged = pd.concat([local, recent])
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        if dropped is not None:
            self._audit("fetch", "drop_last", bar=str(dropped), remaining=int(len(merged)))
        return merged

    def _clock(self) -> datetime:
        """用于数据时效（staleness）的时钟；收盘判定已由 drop-last 完成，不依赖它。"""
        if self.exchange is not None:
            try:
                now = self.exchange.server_now()
                return now.replace(tzinfo=None) if now.tzinfo is not None else now
            except Exception as exc:  # noqa: BLE001 - 时钟接口异常不阻断主流程
                self._audit("execution", "clock_fallback", error=str(exc))
        return _now()

    def _closed_only(self, panel: pd.DataFrame, now: datetime) -> pd.DataFrame:
        """仅供外部注入的 panel（测试/手工回放）使用；内部抓取已由 drop-last 判定收盘。"""
        step = pd.Timedelta(milliseconds=interval_ms(self.cfg.strategy.interval))
        closed = (panel.index + step) <= pd.Timestamp(now)
        return panel[closed]

    def _prices(self, panel: pd.DataFrame, bar) -> dict[str, float]:
        return {s: float(panel.at[bar, s]) for s in panel.columns if pd.notna(panel.at[bar, s])}

    def _balance_equity(self, free: dict[str, float], total: dict[str, float], prices: dict[str, float]) -> float:
        equity = float(free.get(self.quote, 0.0))
        for sym in self.cfg.strategy.universe:
            qty = float(total.get(self._base(sym), 0.0))
            price = prices.get(sym)
            if qty > 0 and price is not None:
                equity += qty * price
        return equity

    def _local_equity(self, st: PaperState, prices: dict[str, float]) -> float:
        return st.equity(prices)

    def _base(self, symbol: str) -> str:
        quote = self.quote
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return symbol[: -len(quote)]
        return symbol

    def _sync_balances(self, st: PaperState, prices: dict[str, float]) -> None:
        free, total = self.exchange.balances()
        st.cash = float(free.get(self.quote, 0.0))
        st.positions = {s: float(total.get(self._base(s), 0.0)) for s in self.cfg.strategy.universe
                        if float(total.get(self._base(s), 0.0)) > 0}
        # 交易所余额是权威数量；成本价仅保留本进程能追踪的仓位
        st.avg_cost = {s: c for s, c in st.avg_cost.items() if s in st.positions}
        missing = [s for s in st.positions if s not in prices]
        if missing:
            self._audit("reconcile", "missing_price", symbols=missing)

    def _check_drift(self, st: PaperState, prices: dict[str, float], *, allow: bool = False) -> dict:
        free, total = self.exchange.balances()
        exch_positions = {s: float(total.get(self._base(s), 0.0)) for s in self.cfg.strategy.universe}
        exchange_equity = self._balance_equity(free, total, prices)
        local_equity = st.equity(prices)
        equity_drift = abs(exchange_equity - local_equity)
        equity_pct = equity_drift / exchange_equity * 100 if exchange_equity > 0 else 0.0

        max_pos_drift = 0.0
        for sym in self.cfg.strategy.universe:
            price = prices.get(sym, 0.0)
            diff = abs(exch_positions.get(sym, 0.0) - float(st.positions.get(sym, 0.0))) * price
            max_pos_drift = max(max_pos_drift, diff)
        pos_pct = max_pos_drift / exchange_equity * 100 if exchange_equity > 0 else 0.0

        tolerance = self.cfg.execution.live_reconcile_tolerance_pct
        pct = max(equity_pct, pos_pct)
        blocked = pct > tolerance and not allow
        report = {
            "exchange_equity": round(exchange_equity, 6),
            "local_equity": round(local_equity, 6),
            "equity_drift": round(equity_drift, 6),
            "position_drift": round(max_pos_drift, 6),
            "pct": round(pct, 4),
            "blocked": blocked,
            "pending": len(st.pending_orders),
            "ts": _now().isoformat(timespec="seconds"),
        }
        self._audit("reconcile", "blocked" if blocked else ("ok_pending" if pct > tolerance else "ok"), **report)
        st.last_reconcile = report
        return report

    def _reconcile_state(self, st: PaperState, prices: dict[str, float]) -> None:
        equity = st.equity(prices)
        self._audit(
            "reconcile", "state_ok",
            cash=round(st.cash, 6),
            positions={k: round(v, 10) for k, v in st.positions.items()},
            equity=round(equity, 6),
            pending=len(st.pending_orders),
            last_bar=st.last_bar,
        )

    def _audit(self, stage: str, event: str, **payload) -> None:
        if self.audit:
            self.audit.event(stage, event, **payload)
