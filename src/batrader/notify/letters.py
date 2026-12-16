"""信件正文：主题自带中文结论，成交信做重，信号/告警从简。

口径抄 quantauto/astock/daily.py：纯文本按全角宽度对齐（终端、桌面客户端），
HTML 给手机邮箱（480px、系统字体、行内 nowrap），两版共用同一批数字，
避免出现「纯文本一套、HTML 一套」的漂移。
"""

from __future__ import annotations

import html as html_lib
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

MODE_TAG = {"paper": "纸面", "live": "实盘"}

FONT = ("-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB',"
        "'Microsoft YaHei',sans-serif")
GREY = "#8b949e"
INK2 = "#57606a"
RULE = "#eaeef2"
UP = "#1a7f37"
DOWN = "#cf222e"

# reason 码 → (主题短语, 一句中文说明, 下一步做什么)。抄 quantauto 的 REASON_TEXT：
# 沉默会被读成「没有信号」，所以告警必须能一眼看懂该干什么，而不是一串内部码。
REASON_TEXT = {
    "kill_switch": ("已停机", "停机开关生效，暂停调仓，持仓不变", "`batrader resume` 解除；确认要动手前先 `batrader state`"),
    "no_data": ("行情为空", "本地与交易所都没有可用 K 线，无法生成信号", "`batrader fetch` 补数据；仍为空查 data-api.binance.vision 连通性"),
    "no_closed_bar": ("没有已收盘 bar", "当前 bar 还在进行中，本次不调仓", "等下一根 bar 收盘即可，无需处理"),
    "data_only": ("数据模式", "未配置交易密钥，只拉取公共行情，不触发任何交易",
                  "配置 config/secrets.toml 的 Binance 密钥后重启，即恢复正常交易"),
    "stale_data": ("纸面数据过期", "本地 K 线落后超过阈值，本次不撮合", "`batrader fetch` 后重跑；持续过期查本机时钟与网络"),
    "stale_live_data": ("数据过期", "末根已收盘 bar 超过实盘时效阈值，本轮不调仓", "`batrader fetch` 后重跑；持续过期查 data-api.binance.vision 连通性"),
    "exchange_panel_error": ("行情接口异常", "交易所行情取不到，已退回本地面板估值", "查 api.binance.com 连通性；只影响估值，不影响信号口径"),
    "exchange_account_error": ("余额接口异常", "读不到交易所账户，本轮不下单", "`batrader doctor` 查密钥权限，再 `batrader live --reconcile`"),
    "exchange_error": ("下单接口异常", "下单阶段抛错，本轮未完成调仓", "`batrader state` 先查有没有已存在的单子，切勿手工补单"),
    "reconcile_drift": ("对账漂移", "本地账本与交易所余额不一致，已停止调仓", "`batrader live --reconcile` 复核；确认后 `batrader live --sync` 采纳交易所余额"),
    "reconcile_error": ("对账报错", "对账过程本身抛错，仓位状态未知", "`batrader live --reconcile` 手跑一次看具体接口报错"),
    "pending_order": ("订单未确认", "有订单还没查到最终状态，本轮不下新单",
                      "下一轮按 clientOrderId 查回；超过宽限期会自动放弃并跳过该 bar"),
    "order_unconfirmed": ("订单未确认已放弃", "宽限期内仍未查到成交结果，已跳过该 bar",
                          "去交易所核对这笔 cid 是否成交，再 `batrader live --sync` 采纳真实余额"),
    "order_rejected": ("订单被拒", "交易所拒单，仓位没按信号调整",
                       "本轮已跳过该 bar；查数量精度与最小名义额，必要时 `batrader kill --reason rejected` 停手"),
    "order_unknown": ("下单结果未知", "下单接口异常，单子可能已经在交易所活着", "下一轮自动查回；确认前不要手工平仓"),
    "scheduler_exception": ("调度异常", "调度器本轮抛错", "看调度日志与 `batrader mail --check` 的队列状态"),
    "state_interval_mismatch": ("状态周期不匹配", "纸面状态来自旧 K 线周期，已拒绝推进以免误回放",
                                "确认后运行 `batrader paper --reset` 从最新 bar 重新开始"),
    "account_check": ("账户体检异常", "交易账户没通过只读检查，实盘可能已经跑不动",
                      "`batrader account` 重跑一次看全部项，逐条处理见详情"),
}
DEFAULT_REASON = ("运行异常", "执行链路抛错，本轮状态未知", "`batrader mail --check` 看队列，`batrader state` 看账户")


@dataclass(frozen=True)
class Letter:
    subject: str
    body: str
    html: str


# ---------- 数值与排版小工具 ----------

def tag(mode) -> str:
    return MODE_TAG.get(mode or "", mode or "系统")


def short(symbol) -> str:
    text = str(symbol or "")
    return text[:-4] if text.endswith("USDT") and len(text) > 4 else text


def _width(text: str) -> int:
    """显示宽度：全角占 2 格，纯文本用 len() 会把中文列排歪。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(text))


def _pad(text: str, width: int, *, right: bool = False) -> str:
    gap = " " * max(0, width - _width(text))
    return gap + text if right else text + gap


def _table(rows: list[list[str]], *, right_cols: tuple[int, ...] = ()) -> list[str]:
    if not rows:
        return []
    widths = [max(_width(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  " + "  ".join(
        _pad(cell, widths[i], right=i in right_cols) for i, cell in enumerate(row)
    ).rstrip() for row in rows]


def num(value, digits: int = 2) -> str:
    try:
        text = f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"
    return text.rstrip("0").rstrip(".") if "." in text else text


def money(value) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def signed_pct(value, digits: int = 2) -> str:
    try:
        return f"{float(value) * 100:+.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def pct(value, digits: int = 2) -> str:
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def esc(value) -> str:
    return html_lib.escape(str(value), quote=True)


def _bar_time(bar) -> datetime | None:
    try:
        return datetime.fromisoformat(str(bar)[:19])
    except (TypeError, ValueError):
        return None


def stamp(bar, *, full: bool = False) -> str:
    moment = _bar_time(bar)
    if moment is None:
        return str(bar or "—")
    return moment.strftime("%Y-%m-%d %H:%M" if full else "%m-%d %H:%M")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


def _flow(previous: list[str], target: list[str]) -> str:
    left = "→".join(short(s) for s in previous) or "空仓"
    right = "→".join(short(s) for s in target) or "空仓"
    return f"{left}→{right}"


def _delay(fill: dict) -> str:
    """信号 bar 收盘 → 交易所回执的间隔，用来说明滑点从哪来。"""
    ts, bar = fill.get("ts"), fill.get("bar")
    moment, base = _bar_time(ts), _bar_time(bar)
    if moment is None:
        return ""
    try:
        aware = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    seconds = (aware.astimezone(timezone.utc).replace(tzinfo=None) - base).total_seconds() if base else None
    if seconds is None or seconds < 0 or seconds > 86400:
        return ""
    return f"延迟 {seconds:.0f}s" if seconds < 60 else f"延迟 {seconds / 60:.1f}min"


def _page(title: str, subtitle: str, blocks: list[str], footnotes: list[str]) -> str:
    """手机优先的信封：480px、系统字体、灰字副标题、脚注压到最后。"""
    return (
        f'<div style="font:14px/1.65 {FONT};color:#1f2328;max-width:480px">'
        f'<div style="font-size:17px;font-weight:600">{esc(title)}</div>'
        f'<div style="color:{GREY};font-size:12px;margin-top:2px">{esc(subtitle)}</div>'
        + "".join(blocks)
        + f'<div style="margin-top:16px;color:{GREY};font-size:12px;line-height:1.7">'
        + "<br>".join(esc(text) for text in footnotes) + "</div></div>"
    )


def _section(title: str, subtitle: str, inner: str) -> str:
    return (f'<div style="margin-top:20px;font-weight:600">{esc(title)}</div>'
            + (f'<div style="color:{GREY};font-size:12px">{esc(subtitle)}</div>' if subtitle else "")
            + f'<div style="margin-top:4px">{inner}</div>')


def _kv_table(rows: list[tuple[str, str, str, str]]) -> str:
    """rows = (主文字, 灰字, 右列, 右列颜色)"""
    body = "".join(
        f'<tr><td style="padding:6px 0;white-space:nowrap">{esc(left)}'
        + (f'<span style="color:{GREY};font-weight:400;margin-left:6px">{esc(ghost)}</span>' if ghost else "")
        + f'</td><td align="right" style="padding:6px 0;font-weight:600;'
        f'white-space:nowrap{f";color={color}" if color else ""}">{esc(right)}</td></tr>'
        for left, ghost, right, color in rows
    )
    return f'<table width="100%" style="border-collapse:collapse;font-size:14px">{body}</table>'


def _result_color(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return INK2
    return UP if number > 0 else DOWN if number < 0 else INK2


# ---------- 成交信（做重） ----------

def _fill_rows(fills: list[dict], *, multi_bar: bool) -> tuple[list[list[str]], list[dict]]:
    rows, cards = [], []
    for fill in fills:
        slip = fill.get("slippage_bps")
        signal_price = fill.get("signal_price") or fill.get("signal_close")
        cells = [
            f"{fill.get('symbol')} {fill.get('side')}",
            f"{num(fill.get('qty'), 8)} @ {num(fill.get('price'), 6)}",
            f"信号 {num(signal_price, 6)}" if signal_price else "信号 —",
            f"滑点 {num(slip)}bp" if slip is not None else "滑点 —",
            f"费 {money(fill.get('fee'))}",
        ]
        delay = _delay(fill)
        if delay:
            cells.append(delay)
        if multi_bar:
            cells.append(f"bar {stamp(fill.get('bar') or '', full=True)}")
        rows.append(cells)
        cards.append({
            "main": cells[0],
            "detail": " · ".join(cells[1:]),
            "slip": slip,
        })
    return rows, cards


def _closed_legs(legs: list[dict], fills: list[dict]) -> list[dict]:
    """本批卖出对应的那条已平仓腿：用来在主题与结论里给出费后结果。"""
    keys = {(str(fill.get("symbol")), str(fill.get("bar"))) for fill in fills if fill.get("side") == "sell"}
    if not keys:
        return []
    return [leg for leg in legs or [] if (str(leg["symbol"]), str(leg["close_bar"])) in keys]


def _combined_return(legs: list[dict]) -> float | None:
    values = [leg["return"] for leg in legs if leg.get("return") is not None]
    if not values:
        return None
    product = 1.0
    for value in values:
        product *= 1.0 + value
    return product - 1.0 if len(values) == len(legs) else None


def _avg(values) -> float | None:
    picked = [float(value) for value in values if value is not None]
    return sum(picked) / len(picked) if picked else None


def trade(cfg, *, mode, bar, fills, signal=None, equity_before=None, equity_after=None,
          measured=False, legs=None, open_lots=None, stats=None, counters=None, prices=None) -> Letter:
    interval = cfg.strategy.interval
    signal = signal or {}
    previous = [str(s) for s in (signal.get("previous") or [])]
    target = [str(s) for s in (signal.get("target") or [])]
    flow = _flow(previous, target)
    closed = _closed_legs(legs or [], fills)
    result = _combined_return(closed)
    result_part = f" {signed_pct(result)}" if result is not None else ""
    slips = [fill.get("slippage_bps") for fill in fills]
    avg_slip = _avg(slips)
    label = "实测" if measured else "设定"

    subject = f"{tag(mode)} {interval} 成交 {flow}{result_part} · {stamp(bar)}"
    if avg_slip is not None:
        subject += f" · 滑点 {avg_slip:.1f}bp"

    # 结论。target 里的 "USDT" 是 bar_snapshot 用来表示「空仓」的占位，不是持仓标的
    names = "、".join(short(f.get("symbol")) for f in fills if f.get("symbol")) or flow
    held_before = [s for s in previous if s != "USDT"]
    held_after = [s for s in target if s != "USDT"]
    if held_before and held_after:
        verdict = f"平仓 {short(held_before[-1])} → 建仓 {short(held_after[0])}"
    elif held_after:
        verdict = f"建仓 {short(held_after[0])}（此前空仓）"
    elif held_before:
        verdict = f"平仓 {short(held_before[0])}，回到 USDT"
    else:
        verdict = f"按信号成交 {names}"
    lines = [f"{cfg.strategy.name} · {interval} · {stamp(bar, full=True)} UTC · {tag(mode)}", "",
             f"结论  {verdict}，本批成交 {len(fills)} 笔"
             + (f"，费后 {signed_pct(result)}" if result is not None else "")]

    # 依据：动量排名与距开/平仓线的位置
    entry = signal.get("entry", cfg.strategy.entry)
    exit_line = signal.get("exit", cfg.strategy.exit)
    top_k = signal.get("top_k", cfg.strategy.top_k)
    window = signal.get("n", cfg.strategy.n)
    rows = signal.get("rows") or []
    if rows:
        table, cards_rows = [], []
        for row in rows:
            symbol = str(row.get("symbol"))
            weight = float(row.get("weight") or 0.0)
            note = (f"目标 {pct(weight, 1)}" if weight > 0
                    else "已平仓" if symbol in previous else "观望")
            rank = row.get("rank")
            table.append([short(symbol), signed_pct(row.get("momentum")),
                          f"第 {rank}" if rank else "—", note])
            cards_rows.append((short(symbol), signed_pct(row.get("momentum")), note,
                               _result_color(row.get("momentum"))))
        lines += ["", f"依据  {window} 根动量（开仓 {pct(entry)} / 平仓 {pct(exit_line)} / 只持第 {top_k}）"]
        lines += _table(table, right_cols=(1,))

    # 成交明细：真实成交价 vs 信号收盘价
    multi_bar = len({str(fill.get("bar") or bar) for fill in fills}) > 1
    fill_rows, fill_cards = _fill_rows(fills, multi_bar=multi_bar)
    lines += ["", f"成交  成交价 vs 信号 bar 收盘价（滑点{label}）"]
    lines += _table(fill_rows, right_cols=(1, 2, 3, 4))
    if equity_before is not None and equity_after is not None:
        lines.append(f"权益  {money(equity_before)} → {money(equity_after)} USDT")

    # 最近十笔（费后，新→旧）
    leg_cards = []
    if legs:
        lines.append("")
        lines.append("最近十笔（费后，新→旧）")
        for leg in legs:
            bars = leg.get("bars")
            span = f"{stamp(leg['open_bar'])} → {stamp(leg['close_bar'])}"
            lines.append(f"  {short(leg['symbol'])}  {signed_pct(leg['return'])}  {span}"
                         f"  {bars if bars is not None else '—'} 根"
                         f"  费 {money(leg['fee'])}"
                         + (f"  滑点 {num(leg['slippage_bps'])}bp" if leg.get("slippage_bps") is not None else ""))
            leg_cards.append((short(leg["symbol"]), signed_pct(leg["return"]), span,
                              _result_color(leg["return"])))
        for lot in (open_lots or [])[:3]:
            mark = (prices or {}).get(lot["symbol"])
            cost = lot.get("entry_price")
            if mark and cost:
                lines.append(f"  持仓中  {short(lot['symbol'])}  {signed_pct(mark / cost - 1)}"
                             f"  自 {stamp(lot.get('open_bar'))}  成本 {num(cost)}")
                leg_cards.append((f"持仓中 {short(lot['symbol'])}", signed_pct(mark / cost - 1),
                                  f"自 {stamp(lot.get('open_bar'))}", _result_color(mark / cost - 1)))

    # 累计磨损
    total = counters or {}
    wear = []
    if total.get("trades") is not None:
        wear.append(f"成交 {int(total['trades'])} 笔")
    if total.get("fees_paid") is not None:
        wear.append(f"费用 {money(total['fees_paid'])} USDT")
    if stats and stats.get("count"):
        wear.append(f"近 {stats['count']} 笔 {stats['wins']}/{stats['count']} 胜")
        if stats.get("avg_slippage_bps") is not None:
            wear.append(f"平均滑点 {num(stats['avg_slippage_bps'])}bp")
        if stats.get("avg_bars") is not None:
            wear.append(f"平均持有 {num(stats['avg_bars'])} 根")
    if wear:
        lines += ["", "累计  " + " · ".join(wear)]

    cost_bps = signal.get("cost_bps", cfg.strategy.cost_bps)
    lines += ["", f"参数  窗口 {window} 根 / 开仓 {pct(entry)} / 平仓 {pct(exit_line)}"
                  f" / 只持 {top_k} / 单边 {cost_bps:g}bp"]
    if measured:
        lines.append("说明  成交价是交易所回填均价，滑点相对信号 bar 收盘价为实测；本信在下单之后生成。")
    else:
        lines.append("说明  纸面按 paper_slippage_bps 的设定值撮合，滑点不是交易所实测；权益为本地估值。")

    blocks = [f'<div style="margin-top:18px;font-size:20px;font-weight:600;line-height:1.35">'
              f'{esc(verdict)}</div>',
              f'<div style="color:{INK2};font-size:13px;margin-top:2px">成交 {len(fills)} 笔'
              + (f' · 费后 <span style="color:{_result_color(result)};font-weight:600">'
                 f'{esc(signed_pct(result))}</span>' if result is not None else '')
              + f' · 滑点{label}</div>']
    if rows:
        blocks.append(_section(f"{window} 根动量",
                              f"开仓线 {pct(entry)} · 平仓线 {pct(exit_line)} · 只持第 {top_k}",
                              _kv_table(cards_rows)))
    blocks.append(_section("成交明细", f"成交价 vs 信号 bar 收盘价（滑点{label}）",
                           "".join(
                               f'<div style="border-bottom:1px solid {RULE};padding:6px 0">'
                               f'<div style="font-weight:600;white-space:nowrap">{esc(card["main"])}</div>'
                               f'<div style="color:{GREY};font-size:12px">{esc(card["detail"])}</div></div>'
                               for card in fill_cards)))
    if equity_before is not None and equity_after is not None:
        blocks.append(f'<div style="color:{INK2};font-size:13px;margin-top:8px">权益 '
                      f'{esc(money(equity_before))} → {esc(money(equity_after))} USDT</div>')
    if leg_cards:
        blocks.append(_section("最近十笔（费后，新→旧）", "价格为信号 bar 收盘价",
                              _kv_table(leg_cards)))
    if wear:
        blocks.append(f'<div style="margin-top:16px;font-size:13px;color:{INK2}">{esc("累计  " + " · ".join(wear))}</div>')

    html_body = _page(f"{cfg.strategy.name} · {interval} · {stamp(bar, full=True)} UTC",
                      f"{tag(mode)} · 信号 bar 已收盘 · 滑点{label}", blocks,
                      [f"参数  窗口 {window} 根 / 开仓 {pct(entry)} / 平仓 {pct(exit_line)}"
                       f" / 只持 {top_k} / 单边 {cost_bps:g}bp",
                       "成交价是交易所回填均价，滑点相对信号 bar 收盘价"
                       + ("（实测）。" if measured else "（纸面为 paper_slippage_bps 设定值，非实测）。")])
    return Letter(subject=subject, body="\n".join(lines), html=html_body)


# ---------- 信号信（未成交兜底，从简） ----------

def signal(cfg, *, mode, bar, previous, target, momentum=None, prices=None,
           equity=None, reason="") -> Letter:
    interval = cfg.strategy.interval
    flow = _flow([str(s) for s in (previous or [])], [str(s) for s in (target or [])])
    subject = f"{tag(mode)} {interval} 换仓信号 {flow} · {stamp(bar)}（未成交）"

    bits = []
    for symbol in (target or []):
        mom = (momentum or {}).get(symbol)
        price = (prices or {}).get(symbol)
        text = f"{short(symbol)} {signed_pct(mom)}" if mom is not None else short(symbol)
        if price:
            text += f"（价 {num(price)}）"
        bits.append(text)
    if equity is not None:
        bits.append(f"权益 {money(equity)} USDT")

    lines = [f"{cfg.strategy.name} · {interval} · {stamp(bar, full=True)} UTC · {tag(mode)}",
             f"结论  目标仓位 {flow}，本轮没有成交"]
    if bits:
        lines.append("动量  " + " · ".join(bits))
    lines.append(f"原因  {reason or '本轮没有可成交的调仓'}")
    lines.append("处理  下一根 bar 自动重试；先 `batrader state` 看待确认订单")

    html_body = _page(f"{cfg.strategy.name} · {interval} · {stamp(bar, full=True)} UTC",
                      f"{tag(mode)} · 换仓信号未成交",
                      [f'<div style="margin-top:18px;font-size:20px;font-weight:600">'
                       f'目标仓位 {esc(flow)}</div>',
                       f'<div style="color:{INK2};font-size:13px;margin-top:2px">'
                       f'{esc(" · ".join(bits))}</div>' if bits else "",
                       f'<div style="margin-top:12px;font-size:13px">原因 '
                       f'{esc(reason or "本轮没有可成交的调仓")}</div>'],
                      ["下一根 bar 自动重试；先 `batrader state` 看待确认订单。"])
    return Letter(subject=subject, body="\n".join(lines), html=html_body)


# ---------- 告警信（从简） ----------

def reason_text(reason: str) -> tuple[str, str, str]:
    code = str(reason or "").split(":", 1)[0]
    return REASON_TEXT.get(code, (code or DEFAULT_REASON[0], *DEFAULT_REASON[1:]))


def alert(cfg, *, mode, reason, detail="", when=None) -> Letter:
    phrase, explain, action = reason_text(reason)
    moment = when or _now()
    subject = f"{tag(mode)} 告警 {phrase} · {stamp(moment) if _bar_time(moment) else moment}"
    lines = [f"{cfg.strategy.name} · {tag(mode)} · {_now()} UTC",
             f"原因  {explain or phrase}",
             f"处理  {action}"]
    if detail:
        # 体检类告警的详情是多行清单：首行挂「详情」标签，续行缩进对齐，别把纯文本排歪
        rows = str(detail).splitlines()
        lines[2:2] = [f"详情  {rows[0]}"] + [f"      {row}" for row in rows[1:]]
    lines.append(f"内部码  {reason}")

    blocks = [f'<div style="margin-top:18px;font-size:20px;font-weight:600;color:{DOWN}">'
              f'{esc(phrase)}</div>',
              f'<div style="color:{INK2};font-size:13px;margin-top:2px">{esc(explain or "")}</div>']
    if detail:
        blocks.append(f'<div style="margin-top:12px;font-size:13px;white-space:pre-wrap">'
                      f'{esc(detail)}</div>')
    html_body = _page(f"{cfg.strategy.name} · {tag(mode)} 告警", _now() + " UTC", blocks,
                      [f"处理  {action}", f"内部码  {reason}"])
    return Letter(subject=subject, body="\n".join(lines), html=html_body)
