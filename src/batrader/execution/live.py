"""实盘执行引擎：ccxt 行情、幂等下单、部分成交恢复、余额对账与漂移拦截。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

import pandas as pd

from ..config import AppConfig
from ..data import build
from ..data.pipeline import load_panel
from ..data.validate import interval_ms
from ..logging_setup import AuditLog, utc_now_iso
from ..notify import hooks
from ..strategy.momentum import compute_momentum, compute_weights
from .broker import PaperBroker
from .engine import StepResult, _append_equity, _bar_snapshot, _now, _push_equity, _slippage_bps
from .exchange import (
    BinanceExchange,
    ExchangeError,
    OrderRejected,
    OrderResult,
    client_order_id,
)
from .health import balance_equity
from .state import PaperState, append_journal, load_state, save_state


class Outcome(str, Enum):
    """一轮调仓的结局：决定 bar 能不能推进。"""

    DONE = "done"        # 目标已达成
    BLOCKED = "blocked"  # 结果未知，bar 不推进，下一轮先恢复


class _BarSkipped(RuntimeError):
    """本轮调仓被明确拒绝：原地重试永远是同一个结果，必须跳过这根 bar。"""


class LiveEngine:
    """信号按策略周期的收盘价计算；实盘只处理最近一根已收盘 bar，不补历史信号。"""

    def __init__(
        self,
        cfg: AppConfig,
        exchange: BinanceExchange | None = None,
        audit: AuditLog | None = None,
        *,
        dry_run: bool = False,
        data_only: bool = False,
    ):
        self.cfg = cfg
        self.audit = audit
        self.exchange = exchange
        self.dry_run = dry_run
        self.data_only = data_only
        suffix = ".dryrun" if dry_run else ""
        self.state_path = Path(cfg.data.state_dir) / f"live_state{suffix}.json"
        self.journal_path = Path(cfg.data.state_dir) / f"live_journal{suffix}.jsonl"
        self.equity_path = Path(cfg.data.state_dir) / f"equity-live{suffix}.jsonl"
        self.heartbeat_path = Path(cfg.data.state_dir) / f"heartbeat-live{suffix}.json"
        self.kill_path = Path(cfg.data.state_dir) / "KILL"
        self.lock_kind = "live-dryrun" if dry_run else "live"
        self.quote = cfg.execution.quote_currency
        # 邮件前缀：跑 live 命令时即使配置仍写 paper，告警也必须标实盘，否则会被读成纸面账户
        if data_only:
            self.notify_mode = "数据模式"
        else:
            self.notify_mode = "纸面演练" if dry_run else "live"
        self.notify_enabled = True
        # 由 _fetch_panel 回填：填充前的逐标的末根，注入 panel 时为 None
        self._raw_last: dict[str, pd.Timestamp | None] | None = None
        # 由 _fetch_panel 回填：供页面归档的原始 OHLCV 帧（已剔除全局最新一根）
        self._frames: dict[str, pd.DataFrame] | None = None
        self.symbol_last: dict[str, str | None] = {}
        self._broker = PaperBroker(
            cfg.execution.paper_capital,
            cfg.execution.paper_fee_bps,
            cfg.execution.paper_slippage_bps,
        )

    # ---------- state ----------

    def load(self) -> PaperState | None:
        return load_state(self.state_path, on_recover=self._state_recovered)

    def _state_recovered(self, detail: str) -> None:
        # 从 .bak 顶上来意味着这份快照可能落后于最后一次成交，必须留痕才好对账
        self._audit("execution", "state_recovered", detail=detail)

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
        """把发信攒成一次 step 一封：有成交只发成交信，没成交才兜一封简版信号信。"""
        batch = hooks.Batch(self.cfg, mode=self.notify_mode, journal=self.journal_path,
                            measured=not self.dry_run, enabled=self.notify_enabled)
        try:
            return self._step(panel, now=now, check_staleness=check_staleness, batch=batch)
        finally:
            batch.flush()

    def _step(self, panel: pd.DataFrame | None = None, *, now: datetime | None = None,
              check_staleness: bool = True, batch: hooks.Batch) -> StepResult:
        # 心跳每轮都读它：先清空，抓数失败/被 kill 时绝不能把上一轮的末根冒充成本轮
        self.symbol_last = {}
        killed, reason = self.is_killed()
        if killed:
            self._audit("execution", "skip", reason="kill_switch", detail=reason)
            self._alert("kill_switch", reason or "kill")
            return StepResult(skipped=True, reason=f"kill_switch:{reason}")

        now = now or self._clock()
        if getattr(now, "tzinfo", None) is not None:
            now = now.replace(tzinfo=None)
        injected = panel is not None
        if injected:
            self._raw_last = None
            self._frames = None
        try:
            panel = panel if panel is not None else self._fetch_panel()
        except ExchangeError as exc:
            self._audit("exchange", "panel_error", error=str(exc))
            self._alert("exchange_panel_error", str(exc))
            return StepResult(skipped=True, reason="exchange_panel_error")

        if panel is None or panel.empty:
            self._alert("no_data", "交易所行情与本地面板合并后仍为空，无法生成信号")
            return StepResult(skipped=True, reason="no_data")
        panel = panel.sort_index()
        if injected:
            # 内部抓取已在 _fetch_panel 丢弃进行中 bar；再叠时钟过滤会在钟慢时多丢一根
            panel = self._closed_only(panel, now)
        if panel.empty:
            self._alert("no_closed_bar", f"截至 {now:%Y-%m-%d %H:%M} 没有已收盘的 bar，本次不调仓")
            return StepResult(skipped=True, reason="no_closed_bar")

        # 数据模式和正常模式都要落逐标的末根：心跳据此解释「谁已收盘、谁还落后」
        lasts = self._symbol_last(panel)
        self.symbol_last = {s: (str(v) if v is not None else None) for s, v in lasts.items()}

        if self.data_only:
            # 没有交易密钥：行情照抓，但状态、信号、下单一步都不进入，绝不产生纸面成交
            self._audit("execution", "data_only", last_bar=str(panel.index[-1]), bars=int(len(panel)))
            return StepResult(skipped=True, reason="data_only")

        last_bar = panel.index[-1]
        close_at = last_bar.to_pydatetime() + timedelta(milliseconds=interval_ms(self.cfg.strategy.interval))
        age_h = (now - close_at).total_seconds() / 3600
        if check_staleness and age_h > self.cfg.execution.live_max_staleness_hours:
            self._audit("execution", "skip", reason="stale_live_data", last_bar=str(last_bar),
                        age_hours=round(age_h, 2))
            self._alert(
                "stale_live_data",
                f"末根已收盘 bar {last_bar}，距今 {age_h:.1f}h，"
                f"超过阈值 {self.cfg.execution.live_max_staleness_hours}h，本次不调仓",
            )
            return StepResult(skipped=True, reason=f"stale_live_data:{age_h:.1f}h")

        # ffill 会把落后标的伪装成"最新"，只比全局末根不够；逐标的核对全市场 bar 齐了才交易
        expected = self._expected_bar(now)
        missing = [s for s in self.cfg.strategy.universe
                   if lasts.get(s) is None or lasts[s] < expected]
        if missing:
            detail = "，".join(f"{s} 末根 {lasts.get(s) or '无'}" for s in missing)
            self._audit("execution", "skip", reason="symbol_not_ready",
                        expected=str(expected), missing=missing, symbol_last=self.symbol_last)
            self._alert("symbol_not_ready", f"应收盘 bar {expected}：{detail}；本轮不交易")
            return StepResult(skipped=True, reason="symbol_not_ready:" + ",".join(missing))

        st = self.load()
        prices = self._prices(panel, panel.index[-1])
        batch.counters = lambda: {"trades": st.trades, "fees_paid": st.fees_paid}
        try:
            if st is None:
                st = self._bootstrap(panel, prices)
            else:
                if not self.dry_run:
                    drift = self._check_drift(st, prices, allow=bool(st.pending_orders))
                    if drift["blocked"]:
                        self._alert(
                            "reconcile_drift",
                            f"本地与交易所权益漂移 {drift['pct']:.2f}%，超过容差 "
                            f"{self.cfg.execution.live_reconcile_tolerance_pct}%：已停止调仓，"
                            f"核对后可用 live --sync 采纳交易所余额",
                        )
                        return StepResult(skipped=True, reason=f"reconcile_drift:{drift['pct']:.2f}%",
                                          equity=drift["exchange_equity"])
                    if not self._resolve_pending(st, now=now, batch=batch):
                        cids = [p["client_order_id"] for p in st.pending_orders]
                        self._alert("pending_order",
                                    f"{len(cids)} 笔订单仍未确认 {cids}，本轮不下新单")
                        return StepResult(skipped=True, reason="pending_order",
                                          equity=self._local_equity(st, prices))
                    self._sync_balances(st, prices)
                    self.save(st)
        except ExchangeError as exc:
            self._audit("exchange", "account_error", error=str(exc))
            self._alert("exchange_account_error", str(exc))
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
            snapshot = _bar_snapshot(momentum, weights, bar, self.cfg)
            self._audit("signal", "bar_snapshot", previous=sorted(st.last_target), **snapshot)
            if target_set != sorted(st.last_target):
                self._audit(
                    "signal", "bar_decision", bar=str(bar), target=target_set or ["USDT"],
                    previous=sorted(st.last_target),
                    momentum={s: round(float(momentum.at[bar, s]), 6) for s in target
                              if pd.notna(momentum.at[bar, s])},
                )
                batch.note_signal(
                    bar=bar, previous=sorted(st.last_target), target=target_set,
                    rows=snapshot["rows"],
                    momentum={s: float(momentum.at[bar, s]) for s in target
                              if pd.notna(momentum.at[bar, s])},
                    prices=bar_prices, equity=self._local_equity(st, bar_prices),
                )

            rejected = False
            if self.dry_run:
                fills = self._dry_run_rebalance(st, target, bar_prices, bar, batch=batch)
                result.fills.extend(fills)
            else:
                try:
                    outcome = self._execute_target(st, target, bar_prices, bar, batch=batch)
                    if outcome is Outcome.BLOCKED:
                        self.save(st)
                        cids = [p["client_order_id"] for p in st.pending_orders]
                        self._alert("pending_order",
                                    f"{len(cids)} 笔订单仍未确认 {cids}，本轮不下新单")
                        return StepResult(processed=result.processed, fills=result.fills, skipped=True,
                                          reason="pending_order", equity=self._local_equity(st, bar_prices))
                    self._sync_balances(st, bar_prices)
                except _BarSkipped as exc:
                    # 确定性失败（拒单/参数/余额）：推进 bar 交给下一根信号，不原地循环
                    self._audit("order", "bar_skipped", bar=str(bar), reason=str(exc))
                    self.save(st)
                    rejected = True
                except ExchangeError as exc:
                    self._audit("exchange", "execution_error", bar=str(bar), error=str(exc))
                    self.save(st)
                    self._alert("exchange_error", f"bar {bar} 下单阶段异常：{exc}")
                    return StepResult(processed=result.processed, fills=result.fills, skipped=True,
                                      reason="exchange_error", equity=self._local_equity(st, bar_prices))

            st.last_bar = str(bar)
            if rejected:
                # 目标没达成就不能改 last_target，否则下一根不会重新发信号
                result.skipped = True
                result.reason = "order_rejected"
            else:
                st.last_target = target_set
                equity = self._local_equity(st, bar_prices)
                _push_equity(st, str(bar), equity)
                _append_equity(self.equity_path, st, bar, bar_prices, equity)
                result.equity = equity
            self.save(st)
            result.processed += 1

        if result.equity is None:
            result.equity = self._local_equity(st, prices)
        if not self.dry_run:
            try:
                self._reconcile_state(st, prices)
            except ExchangeError as exc:
                self._audit("exchange", "reconcile_error", error=str(exc))
                self._alert("reconcile_error", str(exc))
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

    def _execute_target(self, st: PaperState, target: dict[str, float], prices: dict[str, float], bar,
                        *, batch: hooks.Batch | None = None) -> Outcome:
        """先卖后买；任一单未确认即返回 BLOCKED，last_bar 不推进，下轮先恢复。

        确定性拒单会以 _BarSkipped 上抛，由调用方推进 bar（否则同一根 bar 会永远重试）。
        """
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
            res = self._place(st, sym, "sell", qty, cid, price, equity, bar, target=sorted(target), batch=batch)
            if res is None or not res.done:
                return Outcome.BLOCKED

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
            res = self._place(st, sym, "buy", qty, cid, price, equity, bar, target=sorted(target), batch=batch)
            if res is None or not res.done:
                return Outcome.BLOCKED
            free[self.quote] = max(0.0, free.get(self.quote, 0.0) - res.notional - res.fee_quote)
        return Outcome.DONE

    def _place(self, st: PaperState, symbol: str, side: str, qty: float, cid: str,
               price: float, equity: float, bar, *, target: list[str],
               batch: hooks.Batch | None = None) -> OrderResult | None:
        self._audit("order", "submitted", bar=str(bar), symbol=symbol, side=side, qty=qty,
                    cid=cid, price=price, target_after=target, dry_run=self.dry_run)
        try:
            res = self.exchange.place_and_wait(symbol, side, qty, cid, price_hint=price)
        except OrderRejected as exc:
            # 官方口径：-1013 请求没到撮合引擎，或 -2010 余额不足/过滤器失败——
            # 原地重试是同一个结果，进 pending 只会把引擎锁死
            self._audit("order", "rejected", bar=str(bar), symbol=symbol, side=side, qty=qty,
                        cid=cid, error=str(exc))
            self._alert("order_rejected",
                        f"{symbol} {side} {qty} 被交易所拒绝（cid {cid}）：{exc}\n"
                        f"本轮跳过该 bar，目标 {sorted(target)} 未执行")
            raise _BarSkipped(f"{symbol} {side} rejected: {exc}") from exc
        except ExchangeError as exc:
            # 网络/超时后订单可能已存在，记入 pending，由下一轮按 clientOrderId 查回
            st.pending_orders.append({
                "client_order_id": cid, "symbol": symbol, "side": side, "qty": qty,
                "bar": str(bar), "attempts": 0, "status": "unknown",
                "applied_filled": 0.0, "applied_fee": 0.0,
                "signal_close": price, "target_after": target,
            })
            self._audit("order", "unknown", symbol=symbol, side=side, cid=cid, error=str(exc))
            self._alert("order_unknown",
                        f"{symbol} {side} {qty} 下单结果未知（cid {cid}）：{exc}\n"
                        f"已记入待确认，下一轮按 clientOrderId 查回")
            return None
        self._record_order(st, res, equity, bar, signal_price=price, target=target, batch=batch)
        return res

    def _record_order(self, st: PaperState, res: OrderResult, equity: float, bar, *,
                      signal_price: float, target: list[str],
                      batch: hooks.Batch | None = None) -> None:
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
            self._report_fills(st, batch, [{
                "symbol": res.symbol, "side": res.side, "qty": res.filled_qty,
                "price": res.avg_price, "fee": res.fee_quote, "slippage_bps": slip,
                "signal_price": signal_price, "bar": str(bar), "ts": rec["ts"],
            }], bar=bar)
        if res.done:
            st.pending_orders = [p for p in st.pending_orders if p["client_order_id"] != res.client_order_id]
        elif res.failed:
            st.pending_orders = [p for p in st.pending_orders if p["client_order_id"] != res.client_order_id]
            self._audit("order", "rejected", **rec)
            # 单子被拒意味着仓位没按信号调整，属于必须立刻知道的故障
            self._alert("order_rejected",
                        f"{res.symbol} {res.side} 请求 {res.requested_qty} 被拒："
                        f"状态 {res.status}，目标 {sorted(target)}")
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

    @staticmethod
    def _bar_ts(p: dict) -> pd.Timestamp | None:
        bar = p.get("bar") or p.get("signal_bar")
        if not bar:
            return None
        try:
            return pd.Timestamp(bar)
        except (TypeError, ValueError):
            return None

    def _pending_deadline(self, p: dict, *, step: pd.Timedelta,
                          timeout: pd.Timedelta) -> pd.Timestamp | None:
        """deadline 挂在 bar 上而不是首次见到的时间：同一根 bar 反复重下单不会续命。"""
        bar = self._bar_ts(p)
        return None if bar is None else bar + step + timeout

    def _give_up(self, p: dict, *, reason: str, detail: str = "") -> None:
        """放弃一笔无法确认的订单：清掉阻塞并留下一封必须人工核对的信。"""
        self._audit("order", "pending_abandoned", cid=p.get("client_order_id"),
                    symbol=p.get("symbol"), side=p.get("side"), qty=p.get("qty"),
                    bar=p.get("bar"), reason=reason, detail=detail or None,
                    applied_filled=p.get("applied_filled"), applied_fee=p.get("applied_fee"))
        self._alert(
            "order_unconfirmed",
            f"{p.get('symbol')} {p.get('side')} {p.get('qty')} 结果未能确认"
            f"（cid {p.get('client_order_id')}，{reason}），本轮已放弃并跳过该 bar。"
            f"请核对交易所成交后执行 live --sync。",
        )

    def _resolve_pending(self, st: PaperState, *, now: datetime | None = None,
                         batch: hooks.Batch | None = None) -> bool:
        """把待确认订单推向终态：有成交就入账，明确失败或超过 deadline 就放弃。

        返回 True 只代表「没有结果未知的单」；超时放弃同样算终结，会另行告警。
        """
        if not st.pending_orders:
            return True
        now = now or _now()
        step = pd.Timedelta(milliseconds=interval_ms(self.cfg.strategy.interval))
        timeout = pd.Timedelta(seconds=float(self.cfg.execution.live_pending_timeout_seconds))
        remaining: list[dict] = []
        abandoned: list[dict] = []
        for p in st.pending_orders:
            cid = p["client_order_id"]
            deadline = self._pending_deadline(p, step=step, timeout=timeout)
            expired = deadline is not None and pd.Timestamp(now) >= deadline

            try:
                raw = self.exchange.fetch_by_cid(p["symbol"], cid)
            except ExchangeError as exc:  # 查不动 ≠ 没有这笔单
                p["attempts"] = int(p.get("attempts", 0)) + 1
                p["last_error"] = str(exc)
                self._audit("order", "pending_unresolved", cid=cid, attempts=p["attempts"],
                            deadline=None if deadline is None else str(deadline), error=str(exc))
                if expired:
                    self._give_up(p, reason="query_failed", detail=str(exc))
                    abandoned.append(p)
                    continue
                remaining.append(p)
                continue

            if raw is None:
                # 交易所明确回答「没有这笔单」：没进撮合，或者 90 天后已归档
                p["attempts"] = int(p.get("attempts", 0)) + 1
                self._audit("order", "pending_absent", cid=cid, attempts=p["attempts"],
                            deadline=None if deadline is None else str(deadline))
                if expired:
                    self._give_up(p, reason="not_found")
                    abandoned.append(p)
                    continue
                remaining.append(p)
                continue

            res = self.exchange.result_from_raw(
                raw, p["symbol"], p["side"], cid, float(p["qty"])
            )
            new_filled = max(0.0, res.filled_qty - float(p.get("applied_filled", 0.0)))
            new_fee = max(0.0, res.fee_quote - float(p.get("applied_fee", 0.0)))
            if new_filled > 0:
                st.apply_fill(p["symbol"], p["side"], new_filled, res.avg_price)
                st.trades += 1
                st.fees_paid += new_fee
                signal_close = p.get("signal_close")
                slip = _slippage_bps(res.side, res.avg_price, signal_close)
                ts = utc_now_iso()
                append_journal(self.journal_path, {
                    "ts": ts,
                    "bar": p.get("bar"),
                    "signal_bar": p.get("bar"),
                    "signal_close": signal_close,
                    "slippage_bps": slip,
                    "target_after": p.get("target_after") or [],
                    "recovered": True,
                    # 写本轮增量而不是订单累计值：ledger 逐行累加，写累计会重复计量
                    **{**res.to_dict(), "qty": new_filled, "filled_qty": new_filled,
                       "notional": new_filled * res.avg_price, "fee": new_fee},
                })
                self._audit("order", "recovered_fill", **res.to_dict())
                self._report_fills(st, batch, [{
                    "symbol": res.symbol, "side": res.side, "qty": new_filled,
                    "price": res.avg_price, "fee": new_fee, "slippage_bps": slip,
                    "signal_price": signal_close, "bar": str(p.get("bar") or ""), "ts": ts,
                }], bar=p.get("bar"))
            if res.failed:
                self._audit("order", "rejected", **res.to_dict())
                continue
            if res.done:
                if new_filled <= 0:
                    self._audit("order", "empty_fill", **res.to_dict())
                continue
            p["applied_filled"] = max(float(p.get("applied_filled", 0.0)), res.filled_qty)
            p["applied_fee"] = max(float(p.get("applied_fee", 0.0)), res.fee_quote)
            p["status"] = res.status
            if expired:
                self._give_up(p, reason="still_open")
                abandoned.append(p)
                continue
            remaining.append(p)
        st.pending_orders = remaining
        bars = [b for b in (self._bar_ts(p) for p in abandoned) if b is not None]
        if bars:
            latest = max(bars)
            if st.last_bar is None or pd.Timestamp(st.last_bar) < latest:
                # 放弃的 bar 必须视为已处理：否则下一轮会重新生成同一根 bar 的信号，
                # 查不回来的单每分钟重下一次，引擎永远回不到正常节奏
                self._audit("execution", "bar_abandoned", bar=str(latest),
                            bars=[str(b) for b in bars])
                st.last_bar = str(latest)
        self.save(st)
        return not remaining

    def _dry_run_rebalance(self, st: PaperState, target: dict[str, float], prices: dict[str, float],
                           bar, *, batch: hooks.Batch | None = None) -> list[dict]:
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
        if out:
            self._report_fills(st, batch, out, bar=bar,
                               equity_before=equity_before, equity_after=equity)
        return out

    def _report_fills(self, st: PaperState, batch, fills: list[dict], *, bar,
                      equity_before: float | None = None, equity_after: float | None = None) -> None:
        """有批就入批（一次 step 一封成交信）；没批说明是手工恢复，直接发。"""
        if batch is not None:
            batch.add_fills(fills, equity_before=equity_before, equity_after=equity_after)
            return
        if not self.notify_enabled or not fills:
            return
        hooks.fills(self.cfg, mode=self.notify_mode, bar=bar, fills=fills,
                    equity_before=equity_before, equity_after=equity_after,
                    measured=not self.dry_run, journal=self.journal_path,
                    counters={"trades": st.trades, "fees_paid": st.fees_paid})

    # ---------- helpers ----------

    def _fetch_panel(self) -> pd.DataFrame:
        if self.exchange is None:
            raise ExchangeError("缺少交易所客户端，无法获取行情")
        limit = max(400, self.cfg.strategy.n * 3)
        fetch_frames = getattr(self.exchange, "fetch_panel_with_frames", None)
        if callable(fetch_frames):
            # 面板与原始帧来自同一次抓取：交易用前者，页面归档用后者
            recent, frames, dropped = fetch_frames(self.cfg.strategy.universe, limit=limit)
        else:
            recent = self.exchange.fetch_panel(self.cfg.strategy.universe, limit=limit)
            frames = None
            # 交易所每次最多只多给一根「进行中」的末行：丢弃它即得最后一根已收盘 bar，
            # 不依赖任何时钟（钟差只退化为最多晚一根）。
            dropped = recent.index[-1] if len(recent) else None
            if dropped is not None:
                recent = recent.iloc[:-1]
        local_last: dict[str, pd.Timestamp] = {}
        try:
            local = load_panel(self.cfg, last_times=local_last)
        except RuntimeError:
            local = None
        raw: dict[str, pd.Timestamp | None] = {}
        for s in self.cfg.strategy.universe:
            cands = []
            if local_last.get(s) is not None:
                cands.append(local_last[s])
            if s in recent.columns:
                seen = recent[s].last_valid_index()
                if seen is not None:
                    cands.append(pd.Timestamp(seen))
            raw[s] = max(cands) if cands else None
        self._raw_last = raw
        self._frames = {s: f for s, f in (frames or {}).items() if f is not None and not f.empty} or None
        if local is None or local.empty:
            merged = recent
        else:
            merged = pd.concat([local, recent])
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        if dropped is not None:
            self._audit("fetch", "drop_last", bar=str(dropped), remaining=int(len(merged)))
        if self._frames:
            try:
                build.after_fetch(self.cfg, self._frames, local_last=local_last,
                                  dropped=dropped, audit=self.audit)
            except Exception as exc:  # noqa: BLE001 —— 页面合成失败绝不能拖住交易
                self._audit("build", "handoff_error", error=f"{type(exc).__name__}: {exc}")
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

    def _expected_bar(self, now: datetime) -> pd.Timestamp:
        """按交易所时钟，此刻本应已收盘的最后一根 bar（整点对齐，向前退一格）。"""
        step = pd.Timedelta(milliseconds=interval_ms(self.cfg.strategy.interval))
        epoch = (pd.Timestamp(now) - pd.Timestamp("1970-01-01")) // step
        return pd.Timestamp("1970-01-01") + (epoch - 1) * step

    def _symbol_last(self, panel: pd.DataFrame) -> dict[str, pd.Timestamp | None]:
        if self._raw_last is not None:
            return {s: self._raw_last.get(s) for s in self.cfg.strategy.universe}
        out: dict[str, pd.Timestamp | None] = {}
        for s in self.cfg.strategy.universe:
            col = panel[s] if s in panel.columns else None
            out[s] = col.last_valid_index() if col is not None else None
        return out

    def _prices(self, panel: pd.DataFrame, bar) -> dict[str, float]:
        return {s: float(panel.at[bar, s]) for s in panel.columns if pd.notna(panel.at[bar, s])}

    def _balance_equity(self, free: dict[str, float], total: dict[str, float], prices: dict[str, float]) -> float:
        return balance_equity(free, total, quote=self.quote,
                              universe=self.cfg.strategy.universe, prices=prices)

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

    def _alert(self, reason: str, detail: str = "") -> None:
        """风险类事件统一走冷却发信：实盘每 300s 醒一次，不去重的话同一故障会刷爆邮箱。"""
        if self.notify_enabled:
            hooks.alert(self.cfg, mode=self.notify_mode, reason=reason, detail=detail)

    def _audit(self, stage: str, event: str, **payload) -> None:
        if self.audit:
            self.audit.event(stage, event, **payload)
