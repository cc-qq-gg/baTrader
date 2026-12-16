"""Binance 现货执行适配：ccxt 封装、交易规则取整、幂等 clientOrderId 与成交确认。"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Callable

import pandas as pd

from ..config import AppConfig, has_binance_credentials
from ..logging_setup import AuditLog


class ExchangeError(RuntimeError):
    """交易所调用失败。消息中不包含密钥。"""


class CredentialsMissing(ExchangeError):
    pass


class OrderStatusUnknown(ExchangeError):
    """下单结果未知：可能已成交，也可能没到撮合引擎。必须按 clientOrderId 查回。"""


class OrderRejected(ExchangeError):
    """请求被明确拒绝（未进撮合/过滤器/权限）：重试不会成功，不能进待确认。"""


@dataclass(frozen=True)
class MarketFilters:
    symbol: str
    step_size: float
    min_qty: float
    min_notional: float
    tick_size: float

    @classmethod
    def from_market(cls, symbol: str, market: dict) -> "MarketFilters":
        limits = market.get("limits") or {}
        amount = limits.get("amount") or {}
        cost = limits.get("cost") or {}
        price = limits.get("price") or {}
        precision = market.get("precision") or {}

        step = _positive(amount.get("step")) or _pow10(precision.get("amount"))
        tick = _positive(price.get("min")) or _pow10(precision.get("price"))
        min_qty = _positive(amount.get("min")) or step
        min_notional = _positive(cost.get("min")) or 0.0
        return cls(
            symbol=symbol,
            step_size=step,
            min_qty=min_qty,
            min_notional=min_notional,
            tick_size=tick,
        )


def _positive(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v if v > 0 else 0.0


def _pow10(precision) -> float:
    try:
        return 10.0 ** (-int(precision))
    except (TypeError, ValueError):
        return 0.0


def floor_to_step(value: float, step: float) -> float:
    if step <= 0:
        return float(value)
    d = Decimal(str(value))
    s = Decimal(str(step))
    return float((d / s).to_integral_value(rounding=ROUND_DOWN) * s)


def round_to_tick(value: float, tick: float) -> float:
    if tick <= 0:
        return float(value)
    d = Decimal(str(value))
    t = Decimal(str(tick))
    return float((d / t).to_integral_value() * t)


def client_order_id(bar, symbol: str, side: str) -> str:
    """同一根 bar 同一标的同一方向只有一个 clientOrderId，重试/重启不会重复下单。"""
    raw = f"bt|{bar}|{symbol}|{side}"
    return "bt" + hashlib.sha1(raw.encode()).hexdigest()[:24]


@dataclass
class OrderResult:
    symbol: str
    side: str
    client_order_id: str
    order_id: str | None = None
    status: str = "unknown"
    requested_qty: float = 0.0
    filled_qty: float = 0.0
    avg_price: float = 0.0
    fee_quote: float = 0.0
    raw: dict = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.status in ("closed", "filled")

    @property
    def failed(self) -> bool:
        return self.status in ("canceled", "cancelled", "expired", "rejected")

    @property
    def notional(self) -> float:
        return self.filled_qty * self.avg_price

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "client_order_id": self.client_order_id,
            "order_id": self.order_id,
            "status": self.status,
            "qty": self.requested_qty,
            "filled_qty": self.filled_qty,
            "avg_price": self.avg_price,
            "notional": self.notional,
            "fee": self.fee_quote,
        }


class BinanceExchange:
    """ccxt 现货适配。配置里的符号写法是 BTCUSDT，内部转成 ccxt 的 BTC/USDT。"""

    def __init__(
        self,
        cfg: AppConfig,
        secrets: dict | None = None,
        audit: AuditLog | None = None,
        *,
        client=None,
        data_client=None,
        testnet: bool | None = None,
        dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cfg = cfg
        self.secrets = secrets or {}
        self.audit = audit
        self.testnet = cfg.execution.testnet if testnet is None else testnet
        self.dry_run = dry_run
        self.client = client
        self.data_client = data_client or client
        self.sleep = sleep
        self._markets: dict | None = None
        self._filters: dict[str, MarketFilters] = {}

    # ---------- clients ----------

    def _build_client(self, with_keys: bool):
        try:
            import ccxt
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确提示
            raise ExchangeError("缺少 ccxt，请运行 uv sync") from exc

        params: dict = {
            "enableRateLimit": True,
            "timeout": 20_000,
            # ccxt 默认同时拉 spot/linear/inverse，合约域在部分地区不可达；本策略只做现货
            "options": {
                "defaultType": "spot",
                "adjustForTimeDifference": True,
                "fetchMarkets": ["spot"],
                # RESULT 不含 fills，现货订单的手续费只能从 FULL 的成交明细里拿到；
                # 用默认值会让每笔实盘成交的费用恒记为 0
                "newOrderRespType": "FULL",
            },
        }
        if self.cfg.execution.proxy:
            params["proxies"] = {"http": self.cfg.execution.proxy, "https": self.cfg.execution.proxy}
        if with_keys:
            if not has_binance_credentials(self.secrets):
                raise CredentialsMissing(
                    "未配置 Binance 密钥：复制 config/secrets.example.toml 为 config/secrets.toml 后填入"
                )
            b = self.secrets["binance"]
            params["apiKey"] = str(b["api_key"]).strip()
            params["secret"] = str(b["secret"]).strip()
        client = ccxt.binance(params)
        if with_keys and self.testnet:
            client.set_sandbox_mode(True)
        if not with_keys and self.cfg.execution.data_api_base:
            # 官方公共行情域：不受 api.binance.com 地区限制，只读、免密钥
            base = self.cfg.execution.data_api_base.rstrip("/")
            client.urls["api"]["public"] = f"{base}/api/v3"
            client.urls["api"]["v1"] = f"{base}/api/v1"
        return client

    def _ensure_trade(self):
        if self.client is None:
            if self.dry_run:
                raise ExchangeError("dry-run 不访问交易账户")
            self.client = self._build_client(with_keys=True)
            if self.audit:
                self.audit.event("exchange", "client_ready", testnet=self.testnet)
        return self.client

    def _ensure_data(self):
        if self.data_client is None:
            self.data_client = self._build_client(with_keys=False)
        return self.data_client

    # ---------- symbols & filters ----------

    def to_ccxt(self, symbol: str) -> str:
        if "/" in symbol:
            return symbol
        quote = self.cfg.execution.quote_currency
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return f"{symbol[: -len(quote)]}/{quote}"
        return symbol

    def load_markets(self) -> dict:
        if self._markets is None:
            client = self._ensure_data()
            try:
                self._markets = self._retry(lambda: client.load_markets(), "load_markets")
            except Exception as exc:
                raise ExchangeError(f"加载交易规则失败: {exc}") from exc
        return self._markets

    def filters(self, symbol: str) -> MarketFilters:
        if symbol not in self._filters:
            markets = self.load_markets()
            unified = self.to_ccxt(symbol)
            market = markets.get(unified)
            if market is None:
                raise ExchangeError(f"交易所无此交易对: {unified}")
            self._filters[symbol] = MarketFilters.from_market(symbol, market)
        return self._filters[symbol]

    def quantize_qty(self, symbol: str, qty: float) -> float:
        return floor_to_step(qty, self.filters(symbol).step_size)

    # ---------- data ----------

    def fetch_ohlcv_frame(self, symbol: str, limit: int = 500) -> pd.DataFrame:
        """原始 OHLCV 帧（未丢弃进行中 bar）；合并落盘与信号面板共用同一次抓取。"""
        client = self._ensure_data()
        rows = self._retry(
            lambda: client.fetch_ohlcv(self.to_ccxt(symbol), self.cfg.strategy.interval, limit=limit),
            f"fetch_ohlcv:{symbol}",
        )
        if not rows:
            return pd.DataFrame(columns=["candle_begin_time", "open", "high", "low", "close", "volume"])
        frame = pd.DataFrame([r[:6] for r in rows],
                             columns=["ts", "open", "high", "low", "close", "volume"])
        frame["candle_begin_time"] = pd.to_datetime(frame["ts"], unit="ms", utc=True).dt.tz_localize(None)
        for col in ("open", "high", "low", "close", "volume"):
            frame[col] = pd.to_numeric(frame[col], errors="coerce").astype(float)
        frame = frame.drop(columns=["ts"])
        frame = frame.drop_duplicates(subset=["candle_begin_time"], keep="last")
        return frame.sort_values("candle_begin_time").reset_index(drop=True)

    def fetch_ohlcv_series(self, symbol: str, limit: int = 500) -> pd.Series:
        frame = self.fetch_ohlcv_frame(symbol, limit=limit)
        if frame.empty:
            return pd.Series(dtype="float64", name=symbol)
        return pd.Series(frame["close"].to_numpy(),
                         index=pd.DatetimeIndex(frame["candle_begin_time"]), name=symbol)

    def fetch_panel(self, symbols: list[str], limit: int = 500) -> pd.DataFrame:
        series = [self.fetch_ohlcv_series(s, limit=limit) for s in symbols]
        panel = pd.concat(series, axis=1).sort_index()
        panel = panel[~panel.index.duplicated(keep="last")]
        return panel

    def fetch_panel_with_frames(
        self, symbols: list[str], limit: int = 500
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame], pd.Timestamp | None]:
        """收盘面板 + 逐标的原始帧：只丢全局最新一根，落后标的的已收盘 bar 不跟着丢。

        返回 (panel, frames, dropped)。panel 与 frames 都已剔除 dropped；调用方
        无需再判断收盘。frames 保留 OHLCV，供抓取结束后落盘归档。
        """
        frames = {s: self.fetch_ohlcv_frame(s, limit=limit) for s in symbols}
        nonempty = [f for f in frames.values() if not f.empty]
        if not nonempty:
            return pd.DataFrame(), frames, None
        times = pd.Index(sorted({t for f in nonempty for t in f["candle_begin_time"]}))
        dropped = pd.Timestamp(times[-1])
        closed = {s: f[f["candle_begin_time"] < dropped].reset_index(drop=True)
                  for s, f in frames.items()}
        series = []
        for symbol, frame in closed.items():
            if frame.empty:
                continue
            series.append(frame.set_index("candle_begin_time")["close"].rename(symbol))
        panel = pd.concat(series, axis=1).sort_index() if series else pd.DataFrame()
        if not panel.empty:
            panel = panel[~panel.index.duplicated(keep="last")]
        return panel, closed, dropped

    def server_now(self) -> datetime:
        """交易所服务器时间（UTC naive）。本地时钟可能快于交易所，收盘判定必须用它。"""
        local = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            client = self._ensure_data()
            fetch_time = getattr(client, "fetch_time", None)
            if fetch_time is None:
                return local
            ms = self._retry(fetch_time, "fetch_time")
            return pd.Timestamp(int(ms), unit="ms").to_pydatetime()
        except Exception as exc:  # noqa: BLE001 - 时间接口失败不应阻断交易，退回本机时钟
            if self.audit:
                self.audit.event("exchange", "clock_fallback", error=str(exc))
            return local

    # ---------- account & orders ----------

    def balances(self) -> tuple[dict[str, float], dict[str, float]]:
        client = self._ensure_trade()
        raw = self._retry(lambda: client.fetch_balance(), "fetch_balance")
        free = {k: float(v or 0.0) for k, v in (raw.get("free") or {}).items()}
        total = {k: float(v or 0.0) for k, v in (raw.get("total") or {}).items()}
        return free, total

    def place_and_wait(
        self,
        symbol: str,
        side: str,
        qty: float,
        cid: str,
        *,
        price_hint: float = 0.0,
    ) -> OrderResult:
        qty = self.quantize_qty(symbol, qty)
        if qty <= 0:
            # 取整后为 0 是确定性失败：重试和进待确认都不会改变结果
            raise OrderRejected(f"下单数量取整后为 0: {symbol} {side}")

        raw = self._create(symbol, side, qty, cid)
        result = self._to_result(raw, symbol, side, cid, qty, price_hint)
        if self.audit:
            self.audit.event("exchange", "order_created", **result.to_dict(), testnet=self.testnet)

        deadline = time.monotonic() + float(self.cfg.execution.live_order_timeout_seconds)
        poll = float(self.cfg.execution.live_order_poll_seconds)
        while not result.done and not result.failed:
            if time.monotonic() >= deadline:
                if self.audit:
                    self.audit.event("exchange", "order_timeout", **result.to_dict())
                return result
            self.sleep(poll)
            # 有 orderId 才走 orderId；只有 clientOrderId 时必须显式说明，否则会被当成 orderId 解析
            raw = self._retry(
                lambda: self._ensure_trade().fetch_order(
                    result.order_id or cid,
                    self.to_ccxt(symbol),
                    {} if result.order_id else {"origClientOrderId": cid},
                ),
                f"fetch_order:{symbol}",
            )
            result = self._to_result(raw, symbol, side, cid, qty, price_hint, order_id=result.order_id)
        if self.audit:
            self.audit.event("exchange", "order_settled", **result.to_dict(), testnet=self.testnet)
        return result

    def fetch_by_cid(self, symbol: str, cid: str) -> dict | None:
        """按 clientOrderId 查单。返回 None 表示交易所明确回答「没有这笔单」。

        ccxt 只有 params 里带 origClientOrderId 时才按客户单号查；只传 id 会变成
        orderId=<字符串>，现货接口按 LONG 解析必然报错，于是「查不到」和「查询失败」
        被混成同一个结果，待确认订单永远无法收敛。
        """
        try:
            return self._ensure_trade().fetch_order(
                cid, self.to_ccxt(symbol), {"origClientOrderId": cid}
            )
        except Exception as exc:  # noqa: BLE001 - 需要区分「不存在」与「查不动」
            if _order_absent(exc):
                return None
            raise OrderStatusUnknown(f"查询订单失败 {symbol} {cid}: {exc}") from exc

    def _find_order(self, symbol: str, cid: str) -> dict | None:
        """下单一侧的查回：查不动就当没查到，由调用方按错误类型继续判断。"""
        try:
            return self.fetch_by_cid(symbol, cid)
        except OrderStatusUnknown:
            return None

    def open_orders(self, symbol: str) -> list[dict]:
        """只读：查该标的当前未完成订单。账户体检用，不参与下单流程。"""
        client = self._ensure_trade()
        rows = self._retry(
            lambda: client.fetch_open_orders(self.to_ccxt(symbol)),
            f"fetch_open_orders:{symbol}",
        )
        return rows or []

    def market_active(self, symbol: str) -> bool:
        market = self.load_markets().get(self.to_ccxt(symbol))
        if market is None:
            return False
        if "active" in market:
            return bool(market.get("active"))
        return str(market.get("status", "")).upper() == "TRADING"

    def result_from_raw(
        self, raw: dict, symbol: str, side: str, cid: str, requested_qty: float, price_hint: float = 0.0
    ) -> OrderResult:
        return self._to_result(raw, symbol, side, cid, requested_qty, price_hint)

    # ---------- internals ----------

    def _create(self, symbol: str, side: str, qty: float, cid: str) -> dict:
        client = self._ensure_trade()
        params = {"newClientOrderId": cid}
        attempts = max(1, int(self.cfg.execution.live_max_retries))
        last_exc: Exception | None = None
        for i in range(attempts):
            try:
                return client.create_order(self.to_ccxt(symbol), "market", side, qty, None, params)
            except Exception as exc:  # noqa: BLE001 - 需要按错误类型分流
                last_exc = exc
                found = self._find_order(symbol, cid)
                if found is not None:
                    if self.audit:
                        self.audit.event("exchange", "order_recovered", symbol=symbol, side=side, cid=cid)
                    return found
                if _is_duplicate(exc):
                    # 原单确实存在，但这一轮查不动：只能如实上报未知，不能当失败重下
                    raise OrderStatusUnknown(f"clientOrderId 冲突且未查到订单: {cid}") from exc
                if _definite_reject(exc):
                    # 官方明确「没到撮合引擎」/ 余额不足 / 过滤器失败：重试不会成功
                    raise OrderRejected(f"下单被拒 {symbol} {side} {qty}: {exc}") from exc
                if i == attempts - 1:
                    break
                self.sleep(1.0 * (i + 1))
                if self.audit:
                    self.audit.event("exchange", "order_retry", symbol=symbol, side=side, attempt=i + 1,
                                     error=type(exc).__name__)
        raise OrderStatusUnknown(f"下单结果未知 {symbol} {side} {qty}: {last_exc}") from last_exc

    def _to_result(
        self,
        raw: dict,
        symbol: str,
        side: str,
        cid: str,
        requested_qty: float,
        price_hint: float,
        order_id: str | None = None,
    ) -> OrderResult:
        filled = float(raw.get("filled") or 0.0)
        cost = float(raw.get("cost") or 0.0)
        avg = float(raw.get("average") or 0.0) or (cost / filled if filled > 0 else 0.0) or float(price_hint)
        fee_quote = 0.0
        fees = raw.get("fees") or ([raw["fee"]] if raw.get("fee") else [])
        base = self.to_ccxt(symbol).split("/")[0]
        for fee in fees:
            if not isinstance(fee, dict):
                continue
            c = float(fee.get("cost") or 0.0)
            fee_quote += c * avg if fee.get("currency") == base else c
        status = str(raw.get("status") or ("closed" if filled >= requested_qty > 0 else "open"))
        return OrderResult(
            symbol=symbol,
            side=side,
            client_order_id=str(raw.get("clientOrderId") or cid),
            order_id=str(raw.get("id") or order_id) if (raw.get("id") or order_id) else None,
            status=status,
            requested_qty=requested_qty,
            filled_qty=filled,
            avg_price=avg,
            fee_quote=fee_quote,
            raw=raw,
        )

    def _retry(self, fn, what: str):
        attempts = max(1, int(self.cfg.execution.live_max_retries))
        last_exc: Exception | None = None
        for i in range(attempts):
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001 - 网络类错误重试，其余上抛
                last_exc = exc
                if not _retryable(exc) or i == attempts - 1:
                    break
                self.sleep(1.0 * (i + 1))
                if self.audit:
                    self.audit.event("exchange", "retry", what=what, attempt=i + 1, error=type(exc).__name__)
        raise ExchangeError(f"{what} 失败: {last_exc}") from last_exc


def _retryable(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    marks = ("network", "timeout", "unavailable", "ratelimit", "ddos", "requesttimeout", "connection")
    return any(m in name for m in marks) or any(m in text for m in ("timeout", "temporarily unavailable"))


# 官方 errors 文档的口径：
# -1006/-1007 明确写 execution status unknown；-1013 明确写请求没到撮合引擎；
# -2013/-2026 是查询接口的「订单不存在」。其余按「可能已成交」保守处理。
_CODE_RE = re.compile(r'"code"\s*:\s*(-?\d+)')
_MSG_RE = re.compile(r'"msg"\s*:\s*"([^"]*)"')

_ABSENT_CODES = frozenset({"-2013", "-2026"})
# 这些错误码表示请求在 API 层就被拒了，订单不可能存在
_DEFINITE_REJECT_CODES = frozenset({
    "-1013",  # INVALID_MESSAGE: 请求没到撮合引擎
    "-1014", "-1015", "-1016",
    "-1100", "-1102", "-1111", "-1118", "-1130",
    "-1021", "-1022",
    "-2010",  # NEW_ORDER_REJECTED（duplicate 由 _is_duplicate 先分流）
    "-2011", "-2015",
})
_DEFINITE_REJECT_CLASSES = (
    "invalidorder", "badrequest", "authenticationerror", "permissiondenied",
    "insufficientfunds", "argumentsrequired", "badsymbol", "notsupported",
)


def _error_code(exc: Exception) -> str | None:
    match = _CODE_RE.search(str(exc))
    return match.group(1) if match else None


def _is_duplicate(exc: Exception) -> bool:
    """-2010 + Duplicate order sent.：同一 clientOrderId 的原单还挂着，应当查回而不是重下。"""
    text = (str(exc) + " " + (_MSG_RE.search(str(exc)).group(1) if _MSG_RE.search(str(exc)) else "")).lower()
    return "duplicate" in text or "clientorderid is not correct" in text


def _definite_reject(exc: Exception) -> bool:
    """订单确定不存在：可以安全放弃，不需要进待确认。"""
    code = _error_code(exc)
    if code is not None:
        return code in _DEFINITE_REJECT_CODES
    return type(exc).__name__.lower() in _DEFINITE_REJECT_CLASSES


def _order_absent(exc: Exception) -> bool:
    """查询结果：交易所明确说这笔单不存在（含 90 天后归档）。"""
    code = _error_code(exc)
    if code is not None:
        return code in _ABSENT_CODES
    return type(exc).__name__.lower() in ("ordernotfound", "invalidorder")
