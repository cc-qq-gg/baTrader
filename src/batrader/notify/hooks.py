"""发信触发点：把执行事件翻译成信件，再交给 outbox 队列。

这里的函数必须永远「哑」：磁盘满、配置坏、队列异常都只能记日志、返回 None，
绝不能把异常抛回 `step()`——发信是旁路，交易路径不能因为它停下来。
"""

from __future__ import annotations

import html as html_lib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from ..config import AppConfig
from . import mail, outbox

MODE_TAG = {"paper": "纸面", "live": "实盘"}
ALERT_COOLDOWN_SECONDS = 3600.0   # 同一个故障一小时内只报一次：调度器每 300s 醒一次，否则会被刷爆


def _tag(mode: str | None) -> str:
    return MODE_TAG.get(mode or "", mode or "系统")


def _num(value, digits: int = 2) -> str:
    """去掉尾随零的千分位数字：0.50000 → 0.5，3000 → 3,000（用于数量与价格）。"""
    try:
        text = f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _money(value) -> str:
    """金额固定两位小数，不做尾随零裁剪：手续费 5.70 写成 5.7 会读成另一个数。"""
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _pct(value, digits: int = 2) -> str:
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def _render(rows: list[tuple[str, str]]) -> tuple[str, str]:
    """信件正文：纯文本用「键  值」两空格对齐，HTML 用等宽字体保排版；键为空即整行文本。"""
    text = "\n".join(v if not k else f"{k}  {v}" for k, v in rows)
    parts = [html_lib.escape(str(v)) if not k else f"{html_lib.escape(str(k))}　{html_lib.escape(str(v))}"
             for k, v in rows]
    return text, f'<div style="font-family:Menlo,Consolas,monospace;font-size:13px">{"<br>".join(parts)}</div>'


def _enqueue(cfg: AppConfig, kind: str, subject: str, rows: list[tuple[str, str]], detail: str = "") -> Path | None:
    body, html_body = _render(rows)
    if detail:
        body = f"{detail}\n\n{body}"
        html_body = f"<div>{html_lib.escape(detail)}</div>{html_body}"
    try:
        path = outbox.enqueue(cfg, kind, subject, body, html_body)
    except Exception as exc:  # noqa: BLE001 —— 发信旁路：任何异常都不能回到交易路径
        mail.write_log(cfg, "enqueue_error", subject, f"{type(exc).__name__}: {exc}")
        return None
    if path is not None:
        try:
            outbox.spawn_drain(cfg)
        except Exception as exc:  # noqa: BLE001
            mail.write_log(cfg, "drain_spawn_error", subject, f"{type(exc).__name__}: {exc}")
    return path


def signal_change(cfg: AppConfig, *, mode: str | None, bar, previous: list[str], target: list[str],
                  momentum: dict[str, float] | None = None, prices: dict[str, float] | None = None,
                  equity: float | None = None) -> Path | None:
    prev = " → ".join(previous) if previous else "空仓"
    new = " → ".join(target) if target else "空仓持 USDT"
    bar_text = str(bar)[:16]
    rows: list[tuple[str, str]] = [("bar", bar_text), ("变更", f"{prev} → {new}")]
    for sym in target or previous:
        m = (momentum or {}).get(sym)
        p = (prices or {}).get(sym)
        rows.append((sym, f"动量 {_pct(m)}" + (f" · 价 {_num(p, 6)}" if p is not None else "")))
    if equity is not None:
        rows.append(("权益", f"{_money(equity)} USDT"))
    return _enqueue(cfg, "signal", f"{_tag(mode)} 调仓 {bar_text} · {prev} → {new}", rows)


def fills(cfg: AppConfig, *, mode: str | None, bar, fills: list[dict],
          equity_before: float | None = None, equity_after: float | None = None) -> Path | None:
    bar_text = str(bar)[:16]
    rows: list[tuple[str, str]] = []
    fee_total = 0.0
    for f in fills:
        fee = f.get("fee") or 0.0
        fee_total += float(fee)
        slip = f.get("slippage_bps")
        leg = (f"{f.get('symbol')} {f.get('side')} {_num(f.get('qty'), 8)}"
               f" @ {_num(f.get('price'), 6)} · 费 {_money(fee)}")
        if slip is not None:
            leg += f" · 滑点 {_num(slip)}bp"
        rows.append(("", leg))
    if equity_before is not None and equity_after is not None:
        rows.append(("权益", f"{_money(equity_before)} → {_money(equity_after)} USDT"))
    rows.append(("手续费合计", _money(fee_total)))
    n = len(fills)
    symbols = " + ".join(str(f.get("symbol")) for f in fills if f.get("symbol")) or f"{n} 笔"
    return _enqueue(cfg, "trade", f"{_tag(mode)} 成交 {bar_text} · {symbols}", rows)


def alert(cfg: AppConfig, *, mode: str | None = None, reason: str, detail: str = "",
          cooldown: float = ALERT_COOLDOWN_SECONDS) -> Path | None:
    subject = f"{_tag(mode)} 告警 {reason}"
    state = _read_cooldown(cfg)
    now = time.time()
    if now - float(state.get(reason, 0.0)) < cooldown:
        mail.write_log(cfg, "skipped_cooldown", subject)
        return None
    path = _enqueue(cfg, "risk", subject, _alert_rows(reason, detail), detail=detail)
    if path is not None:
        _write_cooldown(cfg, reason, now, state)
    return path


def _alert_rows(reason: str, detail: str) -> list[tuple[str, str]]:
    return [("原因", reason), ("时间", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))]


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
