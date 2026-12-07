"""账户体检：有交易密钥时逐项验证账户是否可用，异常交给邮件告警。

只读：本模块只会查余额、挂单、交易规则与时钟，任何时候都不会下单。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from ..config import AppConfig, has_binance_credentials, load_secrets
from ..logging_setup import AuditLog
from ..notify import hooks
from .exchange import CredentialsMissing, BinanceExchange, ExchangeError
from .state import PaperState

ERROR = "error"
WARN = "warn"

# 检查码 → (中文短语, 下一步)。告警要能照着做，而不是让人反过来查代码里的内部码。
CHECK_TEXT = {
    "key_missing": ("密钥未配置", "把 [binance] 填进 config/secrets.toml 后重跑 `batrader account`"),
    "key_rejected": ("密钥被拒", "查密钥有效期、现货交易权限与 IP 白名单"),
    "timestamp_rejected": ("签名时间戳被拒", "先校时；仍失败再查代理有没有改本机时钟"),
    "endpoint_unreachable": ("交易接口不可达", "设 [execution].proxy 后重试；行情域通不代表交易域通"),
    "account_unreadable": ("余额读不出", "`batrader live --reconcile` 看原始报错"),
    "balance_negative": ("余额出现负数", "先 `batrader kill`，核对交易所余额页再恢复"),
    "balance_empty": ("可用 USDT 为零", "充值，或确认密钥指向的是目标账户"),
    "orders_stuck": ("有未完成订单", "`batrader live-state` 查单，确认前不要手工补单"),
    "orders_unreadable": ("挂单查不到", "只影响体检项；实盘仍会按 clientOrderId 找回"),
    "symbol_unavailable": ("交易对不可交易", "确认已上架，或把它换出 universe"),
    "account_drift": ("账本与交易所不一致", "`batrader live --reconcile` 复核，确认后 --sync"),
    "prices_unavailable": ("行情取不到", "查 data-api.binance.vision 连通性"),
    "state_missing": ("本地账本还没有", "首次运行正常，跑过 `batrader live` 后出现"),
    "clock_skew": ("本机与交易所时钟有偏差", "校时；偏差过大会让签名被拒"),
}

# 这些是「现在还能跑，但需要知道」的状态，不该占用告警额度。
_WARN_CODES = {"key_missing", "balance_empty", "orders_unreadable", "state_missing", "clock_skew"}

_TS_MARKS = ("-1021", "-1022", "timestamp for this request", "past server time", "future window")
_AUTH_MARKS = ("-2014", "-2015", "-2016", "invalid api-key", "invalid apikey", "api-key format",
               "ip is not whitelisted", "not permitted", "unauthorized", "forbidden", "need role",
               "missing permissions")
_NET_MARKS = ("connection", "timed out", "timeout", "reset by peer", "unreachable", "getaddrinfo",
              "name resolution", "ssl", "proxy", "network", "temporarily unavailable", "econn",
              "-1001", "-1003")
_SECRET_ASSIGN = re.compile(
    r"(?i)\b(api[-_]?key|apikey|secret|password|passwd|token|signature)\b\s*[=:]\s*\S+"
)


def classify_error(text) -> str:
    """把接口报错分成「密钥坏了 / 时钟不对 / 网络不通 / 说不清」，别把断网报成密钥失效。"""
    low = str(text or "").lower()
    if any(m in low for m in _TS_MARKS):
        return "timestamp_rejected"
    if any(m in low for m in _AUTH_MARKS):
        return "key_rejected"
    # ccxt 的请求级失败只会带上被请求的 URL，业务错误则一定是 {"code":...} 的 JSON。
    # 本机 api.binance.com 被墙时看到的就是 "binance GET https://api.binance.com/...?signature=..."，
    # 没有任何 network 字样，所以只能靠「有 URL 但没有 code」判定为传输失败。
    if any(m in low for m in _NET_MARKS) or ("http" in low and '"code"' not in low):
        return "endpoint_unreachable"
    return "account_unreadable"


def _secret_values(node, out: list[str]) -> list[str]:
    if isinstance(node, dict):
        for value in node.values():
            _secret_values(value, out)
    elif isinstance(node, (list, tuple)):
        for value in node:
            _secret_values(value, out)
    elif isinstance(node, str) and len(node.strip()) >= 6:
        out.append(node.strip())
    return out


def scrub(text, secrets: dict | None = None, limit: int = 200) -> str:
    """交易所原始报错要进日志和邮件，先把任何密钥类字面量抹掉再截断。"""
    flat = " ".join(str(text or "").split())
    for value in sorted(set(_secret_values(secrets or {}, [])), key=len, reverse=True):
        flat = flat.replace(value, "***")
    flat = _SECRET_ASSIGN.sub(lambda m: f"{m.group(1)}=***", flat)
    return flat[:limit] + "…" if len(flat) > limit else flat


def base_of(symbol: str, quote: str) -> str:
    if symbol.endswith(quote) and len(symbol) > len(quote):
        return symbol[: -len(quote)]
    return symbol


def balance_equity(free: dict, total: dict, *, quote: str, universe: list[str],
                   prices: dict[str, float]) -> float:
    """交易账户权益：可用计价币 + 各标的持仓市值。"""
    equity = _amount(free, quote)
    for sym in universe:
        qty = _amount(total, base_of(sym, quote))
        price = prices.get(sym)
        if qty > 0 and price is not None:
            equity += qty * float(price)
    return equity


def _amount(book: dict | None, asset: str) -> float:
    try:
        return float((book or {}).get(asset) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _naive(value) -> datetime:
    now = value or datetime.now(timezone.utc).replace(tzinfo=None)
    if isinstance(now, str):
        now = pd.Timestamp(now).to_pydatetime()
    return now.replace(tzinfo=None) if now.tzinfo is not None else now


@dataclass(frozen=True)
class Finding:
    code: str
    level: str = ERROR
    detail: str = ""

    @property
    def phrase(self) -> str:
        return CHECK_TEXT.get(self.code, (self.code, ""))[0]

    @property
    def action(self) -> str:
        return CHECK_TEXT.get(self.code, ("", ""))[1]

    def line(self) -> str:
        text = self.phrase + (f"：{self.detail}" if self.detail else "")
        return f"· {text} → {self.action}" if self.action else f"· {text}"


def _finding(code: str, detail: str = "") -> Finding:
    return Finding(code, WARN if code in _WARN_CODES else ERROR, detail)


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    equity: float | None = None
    testnet: bool = True
    quote: str = "USDT"
    checked_at: str = ""
    mailed: Path | None = None

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.level != ERROR]

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def reason(self) -> str:
        """同因 1 小时内只发一封；异常组合一变就重新提醒。"""
        return "account_check:" + "+".join(f.code for f in self.errors)

    def detail_text(self, limit: int = 4) -> str:
        return detail_text(self.findings, limit=limit, equity=self.equity, quote=self.quote)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "testnet": self.testnet,
            "equity": None if self.equity is None else round(self.equity, 6),
            "checked_at": self.checked_at,
            "mailed": None if self.mailed is None else str(self.mailed),
            "findings": [{"code": f.code, "level": f.level, "detail": f.detail}
                         for f in self.findings],
        }


def detail_text(findings: list[Finding], *, limit: int = 4, equity: float | None = None,
                quote: str = "USDT") -> str:
    errors = [f for f in findings if f.level == ERROR]
    lines = [f.line() for f in errors[:limit]]
    if len(errors) > limit:
        lines.append(f"…另有 {len(errors) - limit} 项")
    for item in findings:
        if item.level != ERROR and len(lines) < limit:
            lines.append(item.line())
    if equity is not None:
        lines.append(f"权益 {equity:,.2f} {quote}")
    return "\n".join(lines)


def check_account(cfg: AppConfig, exchange, *, secrets: dict | None = None,
                  state: PaperState | None = None, prices: dict[str, float] | None = None,
                  when=None) -> Report:
    execution = cfg.execution
    quote = execution.quote_currency
    universe = list(cfg.strategy.universe)
    when = _naive(when)
    stamp = when.isoformat(timespec="seconds")
    secrets = load_secrets() if secrets is None else secrets

    if not has_binance_credentials(secrets):
        # 没密钥时 cron 每天都会跑到这里：只记录，不发信，否则邮箱会被没配置的账户刷爆。
        return Report([_finding("key_missing", "config/secrets.toml 无 [binance]，交易域检查已跳过")],
                      testnet=execution.testnet, quote=quote, checked_at=stamp)

    try:
        free, total = exchange.balances()
    except ExchangeError as exc:
        if isinstance(exc, CredentialsMissing):
            return Report([_finding("key_missing", scrub(exc, secrets))],
                          testnet=execution.testnet, quote=quote, checked_at=stamp)
        code = classify_error(exc)
        return Report([Finding(code, WARN if code in _WARN_CODES else ERROR, scrub(exc, secrets))],
                      testnet=execution.testnet, quote=quote, checked_at=stamp)

    equity = balance_equity(free, total, quote=quote, universe=universe, prices=prices or {})
    findings: list[Finding] = []

    negatives = []
    for tag, book in (("可用", free), ("总额", total)):
        for asset in (book or {}):
            value = _amount(book, asset)
            if value < 0:
                negatives.append(f"{tag}.{asset}={value:g}")
    if negatives:
        findings.append(_finding("balance_negative", "、".join(negatives[:4])))
    elif _amount(free, quote) <= 0 and all(_amount(total, base_of(s, quote)) <= 0 for s in universe):
        findings.append(_finding("balance_empty", f"可用 {quote}={_amount(free, quote):g}"))

    if prices is None:
        findings.append(_finding("prices_unavailable", "末根已收盘价格拿不到，无法估值对账"))

    stuck: list[str] = []
    for sym in universe:
        try:
            rows = exchange.open_orders(sym) or []
        except ExchangeError as exc:
            findings.append(_finding("orders_unreadable", scrub(exc, secrets)))
            break
        for row in rows:
            ident = str(row.get("clientOrderId") or row.get("id") or "?")
            stuck.append(f"{sym} {row.get('side') or '?'} {ident}")
    for row in (state.pending_orders if state is not None else []):
        ident = str(row.get("client_order_id") or "?")
        stuck.append(f"本地待确认 {row.get('symbol') or '?'} {row.get('side') or '?'} {ident}")
    if stuck:
        tail = f" 等 {len(stuck)} 笔" if len(stuck) > 3 else ""
        findings.append(_finding("orders_stuck", "；".join(stuck[:3]) + tail))

    blocked: list[str] = []
    for sym in universe:
        try:
            active = bool(exchange.market_active(sym))
            step = float(exchange.filters(sym).step_size)
        except (ExchangeError, AttributeError) as exc:
            blocked.append(f"{sym} 交易规则读不出（{scrub(exc, secrets, limit=60)}）")
            continue
        if not active:
            blocked.append(f"{sym} 不在交易状态")
        elif step <= 0:
            blocked.append(f"{sym} 数量步长无效")
    if blocked:
        findings.append(_finding("symbol_unavailable", "；".join(blocked[:3])))

    try:
        server = _naive(exchange.server_now())
    except Exception:  # noqa: BLE001 - 时钟探针失败不能污染体检结论
        server = None
    if server is not None:
        skew = abs((when - server).total_seconds())
        if skew > execution.live_max_clock_skew_seconds:
            speed = "快" if when > server else "慢"
            findings.append(_finding("clock_skew", f"本机比交易所{speed} {skew:.0f}s"))

    if state is None:
        findings.append(_finding("state_missing"))
    elif prices:
        tolerance = execution.live_reconcile_tolerance_pct
        local_equity = float(state.equity(prices))
        pct = abs(equity - local_equity) / equity * 100 if equity > 0 else 0.0
        budget = equity * tolerance / 100 if equity > 0 else 0.0
        drifted = []
        for sym in universe:
            diff = abs(_amount(total, base_of(sym, quote)) - float(state.positions.get(sym, 0.0)))
            if budget > 0 and diff * float(prices.get(sym, 0.0) or 0.0) > budget:
                drifted.append(f"{sym} 交易所 {_amount(total, base_of(sym, quote)):g} "
                               f"vs 本地 {state.positions.get(sym, 0.0):g}")
        if pct > tolerance or drifted:
            bits = [f"权益 {equity:,.2f} vs 本地 {local_equity:,.2f}（{pct:.2f}%）"] + drifted[:2]
            findings.append(_finding("account_drift", "；".join(bits)))

    return Report(findings, equity=equity, testnet=execution.testnet, quote=quote,
                  checked_at=stamp)


def run_account_check(cfg: AppConfig, *, secrets: dict | None = None, exchange=None,
                      audit: AuditLog | None = None, mail: bool = True, state=None,
                      panel=None, prices: dict[str, float] | None = None, when=None) -> Report:
    """串起交易所客户端、本地账本与告警通道；返回的 Report 就是 CLI 的输出。"""
    secrets = load_secrets() if secrets is None else secrets
    if exchange is None:
        exchange = BinanceExchange(cfg, secrets, audit)
    when = _naive(when)

    if has_binance_credentials(secrets):
        if prices is None:
            try:
                source = panel if panel is not None else exchange.fetch_panel(
                    cfg.strategy.universe, limit=cfg.strategy.n + 3)
                prices = _last_prices(source)
            except ExchangeError:
                prices = None
        if state is None:
            from .live import LiveEngine

            state = LiveEngine(cfg).load()

    report = check_account(cfg, exchange, secrets=secrets, state=state, prices=prices, when=when)
    report.testnet = cfg.execution.testnet
    if audit:
        audit.event("health", "account_check", ok=report.ok,
                    codes=[f.code for f in report.findings],
                    equity=None if report.equity is None else round(report.equity, 6),
                    testnet=cfg.execution.testnet)
    if mail and report.errors:
        report.mailed = hooks.alert(cfg, mode="测试网" if cfg.execution.testnet else "实盘",
                                    reason=report.reason, detail=report.detail_text())
    return report


def _last_prices(panel) -> dict[str, float] | None:
    if panel is None or len(panel) == 0:
        return None
    bar = panel.index[-1]
    return {str(s): float(panel.at[bar, s]) for s in panel.columns if pd.notna(panel.at[bar, s])}
