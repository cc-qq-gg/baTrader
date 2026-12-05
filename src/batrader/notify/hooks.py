"""发信触发点：把执行事件翻译成信件，再交给 outbox 队列。

这里的函数必须永远「哑」：磁盘满、配置坏、队列异常都只能记日志、返回 None，
绝不能把异常抛回 `step()`——发信是旁路，交易路径不能因为它停下来。

`Batch` 是一次 step 的攒批器：跨多根 bar 补跑时把成交合成一封，有成交就不再多发
信号信（两封信说同一件事就是刷屏），没成交才兜一封简版信号信。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from ..config import AppConfig
from . import ledger, letters, mail, outbox

MODE_TAG = letters.MODE_TAG
ALERT_COOLDOWN_SECONDS = 3600.0   # 同一个故障一小时内只报一次：调度器每 300s 醒一次，否则会被刷爆


def _tag(mode: str | None) -> str:
    return letters.tag(mode)


def _enqueue(cfg: AppConfig, kind: str, letter: letters.Letter) -> Path | None:
    try:
        path = outbox.enqueue(cfg, kind, letter.subject, letter.body, letter.html)
    except Exception as exc:  # noqa: BLE001 —— 发信旁路：任何异常都不能回到交易路径
        mail.write_log(cfg, "enqueue_error", letter.subject, f"{type(exc).__name__}: {exc}")
        return None
    if path is not None:
        try:
            outbox.spawn_drain(cfg)
        except Exception as exc:  # noqa: BLE001
            mail.write_log(cfg, "drain_spawn_error", letter.subject, f"{type(exc).__name__}: {exc}")
    return path


def signal_change(cfg: AppConfig, *, mode: str | None, bar, previous: list[str], target: list[str],
                  momentum: dict[str, float] | None = None, prices: dict[str, float] | None = None,
                  equity: float | None = None, reason: str = "") -> Path | None:
    """目标变了却没成交时的兜底信：只给结论与处理，细节留给成交信。"""
    letter = letters.signal(cfg, mode=mode, bar=bar, previous=previous, target=target,
                            momentum=momentum, prices=prices, equity=equity, reason=reason)
    return _enqueue(cfg, "signal", letter)


def fills(cfg: AppConfig, *, mode: str | None, bar, fills: list[dict],
          equity_before: float | None = None, equity_after: float | None = None,
          signal: dict | None = None, measured: bool | None = None,
          journal=None, counters: dict | None = None) -> Path | None:
    """成交信：主题给结论，正文写信号依据、成交价 vs 信号价、最近十笔与累计磨损。"""
    if measured is None:
        measured = str(mode) == "live"
    interval = cfg.strategy.interval
    if journal:
        book = ledger.read_legs(journal, interval=interval)
        legs, open_lots = book["legs"], book["open"]
    else:
        legs, open_lots = [], []
    letter = letters.trade(
        cfg, mode=mode, bar=bar, fills=fills, signal=signal,
        equity_before=equity_before, equity_after=equity_after, measured=measured,
        legs=legs, open_lots=open_lots,
        stats=ledger.summarize(legs) if legs else None,
        counters=counters, prices=(signal or {}).get("prices"),
    )
    return _enqueue(cfg, "trade", letter)


def alert(cfg: AppConfig, *, mode: str | None = None, reason: str, detail: str = "",
          cooldown: float = ALERT_COOLDOWN_SECONDS) -> Path | None:
    subject = f"{_tag(mode)} 告警 {letters.reason_text(reason)[0]}"
    state = _read_cooldown(cfg)
    now = time.time()
    if now - float(state.get(reason, 0.0)) < cooldown:
        mail.write_log(cfg, "skipped_cooldown", subject)
        return None
    try:
        letter = letters.alert(cfg, mode=mode, reason=reason, detail=detail)
    except Exception as exc:  # noqa: BLE001
        mail.write_log(cfg, "enqueue_error", subject, f"{type(exc).__name__}: {exc}")
        return None
    path = _enqueue(cfg, "risk", letter)
    if path is not None:
        _write_cooldown(cfg, reason, now, state)
    return path


class Batch:
    """一次 step 的信件攒批器：成交合并成一封，无成交才降级为简版信号信。"""

    def __init__(self, cfg: AppConfig, *, mode: str | None = None, journal=None,
                 measured: bool | None = None, counters=None, enabled: bool = True):
        self.cfg = cfg
        self.mode = mode
        self.journal = journal
        self.measured = measured
        self.counters = counters
        self.enabled = enabled
        self._sent = False
        self.fill_rows: list[dict] = []
        self.signal_ctx: dict | None = None
        self.equity_before: float | None = None
        self.equity_after: float | None = None
        self.last_bar = None

    def note_signal(self, *, bar, previous, target, rows=None, momentum=None, prices=None,
                    equity=None, reason: str = "") -> None:
        strategy = self.cfg.strategy
        self.last_bar = bar
        self.signal_ctx = {
            "bar": str(bar), "previous": list(previous or []), "target": list(target or []),
            "rows": rows or [], "momentum": momentum or {}, "prices": prices or {},
            "equity": equity, "reason": reason,
            "entry": strategy.entry, "exit": strategy.exit,
            "top_k": strategy.top_k, "n": strategy.n, "cost_bps": strategy.cost_bps,
        }

    def add_fills(self, fills: list[dict], *, equity_before: float | None = None,
                  equity_after: float | None = None) -> None:
        bar = (self.signal_ctx or {}).get("bar") or str(self.last_bar or "")
        for fill in fills:
            fill.setdefault("bar", bar)
            # 主题取最后一笔所在的 bar；正文里每笔各自带自己的时间
            self.last_bar = fill["bar"]
        self.fill_rows.extend(fills)
        if equity_before is not None and self.equity_before is None:
            self.equity_before = equity_before
        if equity_after is not None:
            self.equity_after = equity_after

    def flush(self) -> None:
        """落信；这一步在 step 的 finally 里调用，任何异常都只记日志。"""
        if not self.enabled or self._sent:
            return
        self._sent = True
        try:
            if self.fill_rows:
                try:
                    counters = self.counters() if callable(self.counters) else self.counters
                except Exception:  # noqa: BLE001 —— 累计数字取不到也不该吃掉这封成交信
                    counters = None
                fills(self.cfg, mode=self.mode, bar=self.last_bar, fills=self.fill_rows,
                      equity_before=self.equity_before, equity_after=self.equity_after,
                      signal=self.signal_ctx, measured=self.measured,
                      journal=self.journal, counters=counters)
            elif self.signal_ctx:
                ctx = self.signal_ctx
                signal_change(self.cfg, mode=self.mode, bar=ctx["bar"], previous=ctx["previous"],
                              target=ctx["target"], momentum=ctx["momentum"],
                              prices=ctx["prices"], equity=ctx["equity"], reason=ctx["reason"])
        except Exception as exc:  # noqa: BLE001 —— 攒批发信也不能回到交易路径
            mail.write_log(self.cfg, "notify_error", str(self.last_bar or ""),
                           f"{type(exc).__name__}: {exc}")
        self.fill_rows = []


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _cooldown_path(cfg: AppConfig) -> Path:
    return Path(cfg.logging.dir) / "mail_alerts.json"


def _read_cooldown(cfg: AppConfig) -> dict:
    try:
        return json.loads(_cooldown_path(cfg).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write_cooldown(cfg: AppConfig, reason: str, now: float, state: dict | None = None) -> None:
    state = dict(state or _read_cooldown(cfg))
    state[reason] = now
    path = _cooldown_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    Path(tmp).replace(path)
