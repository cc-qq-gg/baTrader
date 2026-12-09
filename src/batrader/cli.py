"""命令行入口：fetch / validate / backtest / signal / serve / doctor / status。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path

import pandas as pd

from .config import ConfigError, has_binance_credentials, load_config, load_secrets
from .data.pipeline import data_status, fetch_all, fetch_recent, load_panel, validate_all
from .execution import proclock
from .execution.engine import PaperEngine
from .execution.exchange import BinanceExchange, ExchangeError
from .execution.health import run_account_check
from .execution.live import LiveEngine
from .execution.scheduler import run_loop
from .execution.state import StateCorrupt
from .logging_setup import AuditLog, setup_app_logger
from .notify import hooks, mail, outbox
from .strategy.backtest import run_and_save
from .strategy.momentum import compute_momentum, compute_weights, momentum_snapshot


def _ctx(args):
    cfg = load_config(args.config)
    logger = setup_app_logger(cfg.logging.dir, cfg.logging.level)
    audit = AuditLog(cfg.logging.dir, echo=logger)
    return cfg, logger, audit


def cmd_fetch(args) -> int:
    cfg, logger, audit = _ctx(args)
    symbols = [s.strip().upper() for s in args.symbols.split(",")] if args.symbols else None
    logger.info("抓取 %s %s，全量=%s，rest补数=%s", cfg.strategy.universe, cfg.strategy.interval,
                args.full, not args.no_rest)
    if args.only_rest:
        report = fetch_recent(cfg, audit, symbols=symbols)
    else:
        report = fetch_all(cfg, audit, full=args.full, symbols=symbols, recent=not args.no_rest)
    ok = True
    for sym, r in report.items():
        if r.get("ok"):
            rest = f"  +rest={r.get('rest_rows', 0)}" if "rest_rows" in r else ""
            print(f"  {sym:<9} rows={r.get('rows'):>7}  {r.get('first')} → {r.get('last')}  "
                  f"new={r.get('new_rows', 0)}{rest}")
            if r.get("rest_error"):
                print(f"      REST 补数失败：{r['rest_error']}")
        else:
            ok = False
            print(f"  {sym:<9} 失败: {r.get('error')}")
    return 0 if ok else 1


def cmd_validate(args) -> int:
    cfg, logger, audit = _ctx(args)
    report = validate_all(cfg, audit)
    bad = 0
    for sym, r in report.items():
        flag = "OK " if r["ok"] else "ERR"
        print(f"  {flag} {sym:<9} rows={r['rows']:>7} first={r['first']} last={r['last']} "
              f"stale={r['staleness_hours']}h gaps={r['gap_count']}")
        for issue in r["issues"]:
            print(f"      [{issue['severity']}] {issue['code']}: {issue['detail']}")
        bad += 0 if r["ok"] else 1
    return 0 if bad == 0 else 1


def cmd_backtest(args) -> int:
    cfg, logger, audit = _ctx(args)
    panel = load_panel(cfg)
    if panel.empty:
        print("没有可用数据，请先 batrader fetch", file=sys.stderr)
        return 1
    audit.event("signal", "panel_ready", rows=int(len(panel)), first=str(panel.index[0]), last=str(panel.index[-1]),
                symbols=list(panel.columns))
    payload = run_and_save(cfg, panel)
    audit.event("signal", "backtest_done",
                total=payload["main"]["total"], cagr=payload["main"]["cagr"],
                mdd=payload["main"]["mdd"], bars=payload["main"]["bars"])

    m, s = payload["main"], payload["stress"]
    print(f"样本区间 {m['first']} → {m['last']}  ({m['bars']} bars, {m['years']} 年)")
    for label, x in (("10bp", m), ("20bp", s)):
        oos = x.get("oos") or {}
        print(f"  {label}: 累计 {x['total']*100:,.1f}%  年化 {x['cagr']*100:.1f}%  "
              f"MDD {x['mdd']*100:.1f}%  Calmar {x['calmar']:.2f}  "
              f"OOS {oos.get('total') and oos['total']*100:,.1f}%")
    print(f"  持仓占比 {m['exposure']*100:.1f}%  换手 {m['turnover_annual']:.1f}×/年  调仓 {m['switches']} 次")
    ts = m.get("trade_stats") or {}
    print(f"  交易段 {ts.get('count')}  胜率 {ts.get('win_rate', 0)*100:.2f}%  PF {ts.get('profit_factor')}")
    sig = payload.get("signal") or {}
    target = sig.get("target") or []
    print(f"  当前 bar {sig.get('bar_time')}  目标 {'/'.join(target) if target else 'USDT 现金'}")
    print(f"  结果已写入 {cfg.data.backtest_dir}/result.json")
    return 0


def cmd_build(args) -> int:
    """手工触发一次 live 抓完后的合成：合并 CSV、校验、重算回测产物。"""
    from .data import build as build_mod

    cfg, logger, audit = _ctx(args)
    status = build_mod.build_once(cfg, audit)
    build_mod.write_status(cfg, status)
    build_mod.clear_marker(cfg, os.getpid())
    brief = {k: status.get(k) for k in ("status", "reason", "last", "bars", "total",
                                        "missing", "unaligned", "error") if status.get(k)}
    print(json.dumps(brief, ensure_ascii=False, default=str))
    return 0 if status.get("status") in ("ok", "skipped") else 1


def cmd_signal(args) -> int:
    cfg, logger, audit = _ctx(args)
    panel = load_panel(cfg)
    momentum = compute_momentum(panel, cfg.strategy.n)
    weights = compute_weights(momentum, top_k=cfg.strategy.top_k, entry=cfg.strategy.entry, exit=cfg.strategy.exit)
    snap = momentum_snapshot(momentum, weights)
    audit.event("signal", "snapshot", **snap)
    print(f"bar {snap['bar_time']}")
    for r in snap["rows"]:
        mom = "—" if r["momentum"] is None else f"{r['momentum']*100:+.2f}%"
        print(f"  #{r['rank'] if r['rank'] else '-'} {r['symbol']:<9} mom={mom:>9}  w={r['weight']*100:>5.1f}%")
    print(f"目标: {'/'.join(snap['target']) if snap['target'] else 'USDT 现金'}")
    return 0


def cmd_paper(args) -> int:
    cfg, logger, audit = _ctx(args)
    engine = PaperEngine(cfg, audit)

    if args.reset:
        engine.reset()

    if args.replay:
        panel = load_panel(cfg)
        res = engine.replay(panel)
        print(f"回放完成：处理 {res.processed} 根 bar，成交 {len(res.fills)} 笔，权益 {res.equity:,.2f}")
    elif args.loop:
        poll = args.poll if args.poll else cfg.execution.poll_seconds
        run_loop(engine, audit, poll_seconds=poll, max_iterations=args.iterations)
        return 0
    else:
        # 单步也常在 cron 里和 --loop 撞车，同样要在独占锁里跑
        with proclock.hold_for(engine):
            res = engine.step()
        if res.skipped:
            print(f"跳过：{res.reason}")
        else:
            print(f"处理 {res.processed} 根 bar，成交 {len(res.fills)} 笔")
        for f in res.fills:
            print(f"  {f['side']:<4} {f['symbol']:<9} qty={f['qty']:.8f} px={f['price']:.6g} "
                  f"notional={f['notional']:,.2f} fee={f['fee']:.4f}")

    st = engine.load()
    if st is not None:
        prices = {}
        try:
            panel = load_panel(cfg)
            if not panel.empty:
                last = panel.index[-1]
                prices = {s: float(panel.at[last, s]) for s in panel.columns if not pd.isna(panel.at[last, s])}
        except Exception:
            pass
        equity = st.equity(prices) if prices else st.cash
        ret = equity / st.capital - 1 if st.capital else 0.0
        print(f"账户：现金 {st.cash:,.2f} USDT，权益 {equity:,.2f}（{ret*100:+.2f}%），"
              f"成交 {st.trades} 笔，手续费 {st.fees_paid:,.2f}")
        print(f"持仓：{st.positions or '空仓'}  last_bar={st.last_bar}")
    return 0


def cmd_live(args) -> int:
    cfg, logger, audit = _ctx(args)
    secrets = load_secrets()
    has_keys = has_binance_credentials(secrets)
    # 缺密钥只关交易：live 同时是唯一的数据抓取者，整个进程罢工页面就永远停更
    data_only = not args.dry_run and not has_keys
    testnet = False if args.mainnet else cfg.execution.testnet
    if data_only and cfg.execution.require_keys:
        raise ConfigError("未配置 Binance 密钥且 require_keys=true：补齐 config/secrets.toml 后重启")
    if not data_only and not args.dry_run and not testnet and os.environ.get("BATRADER_ALLOW_MAINNET") != "1":
        raise ConfigError("主网实盘需设置 BATRADER_ALLOW_MAINNET=1 显式确认")
    if args.dry_run and (args.sync or args.reconcile):
        raise ConfigError("dry-run 不访问账户，--sync/--reconcile 需要真实密钥")
    if data_only and (args.sync or args.reconcile):
        raise ConfigError("未配置 Binance 密钥：--sync/--reconcile 需要交易账户")
    if data_only and args.reset:
        raise ConfigError("未配置 Binance 密钥：--reset 会删除实盘状态，数据模式不允许")

    exchange = BinanceExchange(cfg, secrets, audit, testnet=testnet,
                               dry_run=args.dry_run or data_only)
    engine = LiveEngine(cfg, exchange, audit, dry_run=args.dry_run, data_only=data_only)
    if data_only:
        audit.event("execution", "data_only", reason="missing_binance_credentials")
        hooks.alert(cfg, mode=engine.notify_mode, reason="data_only",
                    detail="未配置 Binance 密钥：本次只拉取公共行情供交易引擎与页面使用，"
                           "不触发任何交易；配置 config/secrets.toml 后重启即可恢复")

    if args.reset:
        engine.reset()
        print("已删除本地实盘状态；交易所仓位不变，下次运行会从余额重建（--dry-run 引用纸面状态）")
        if not (args.sync or args.reconcile or args.loop):
            return 0

    if args.sync:
        try:
            report = engine.sync()
        except ExchangeError as exc:
            print(f"同步失败: {exc}", file=sys.stderr)
            return 1
        print(f"已同步交易所余额：现金 {report['cash']:,.2f} USDT，权益 {report['equity']:,.2f}")
        print(f"持仓：{report['positions'] or '空仓'}")
        return 0

    if args.reconcile:
        try:
            report = engine.reconcile()
        except ExchangeError as exc:
            print(f"对账失败: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        if report.get("blocked"):
            print("对账漂移超限：已阻止交易；核对后可用 live --sync 采纳交易所余额", file=sys.stderr)
            return 1
        return 0

    if args.loop:
        poll = args.poll if args.poll else cfg.execution.poll_seconds
        run_loop(engine, audit, poll_seconds=poll, max_iterations=args.iterations)
        return 0

    with proclock.hold_for(engine):
        res = engine.step()
    if res.skipped:
        print(f"跳过：{res.reason}")
    else:
        print(f"处理 {res.processed} 根 bar，成交 {len(res.fills)} 笔")
    for f in res.fills:
        print(f"  {f['side']:<4} {f['symbol']:<9} qty={f['qty']:.8f} px={f['price']:.6g} "
              f"notional={f['notional']:,.2f} fee={f['fee']:.4f}")

    st = engine.load()
    if st is not None:
        print(f"账户：现金 {st.cash:,.2f} USDT，持仓 {st.positions or '空仓'}，"
              f"成交 {st.trades} 笔，手续费 {st.fees_paid:,.2f}，待确认 {len(st.pending_orders)} 单")
        print(f"last_bar={st.last_bar}  对账={st.last_reconcile or '—'}")
    return 0


def cmd_live_state(args) -> int:
    cfg = load_config(args.config)
    st = LiveEngine(cfg).load()
    if st is None:
        print("尚无实盘状态，先运行 batrader live --once")
        return 1
    print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_state(args) -> int:
    cfg = load_config(args.config)
    st = PaperEngine(cfg).load()
    if st is None:
        print("尚无纸面账户，先运行 batrader paper")
        return 1
    print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_kill(args) -> int:
    cfg = load_config(args.config)
    path = Path(cfg.data.state_dir) / "KILL"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "reason": args.reason,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "by": "cli",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入 kill switch：{path}\n原因：{args.reason}")
    return 0


def cmd_resume(args) -> int:
    cfg = load_config(args.config)
    path = Path(cfg.data.state_dir) / "KILL"
    if not path.exists():
        print("kill switch 未启用")
        return 0
    path.unlink()
    print(f"已移除 {path}")
    return 0


def cmd_web_passwd(args) -> int:
    """生成看板口令哈希：口令只走 getpass，绝不进 argv（会留在 shell 历史和 ps 里）。"""
    import getpass

    from .web import auth

    first = getpass.getpass("看板口令（不会显示，也不会写进日志）: ")
    if not first:
        print("口令不能为空", file=sys.stderr)
        return 1
    if getpass.getpass("再输入一次确认: ") != first:
        print("两次输入不一致", file=sys.stderr)
        return 1
    user = str(getattr(args, "user", "") or "").strip()
    if not user:
        cfg = load_config(args.config)
        user = cfg.web.auth_user or "admin"
    stored = auth.hash_password(first)
    print(auth.render_hash_hint(stored))
    print(f"用户名 {user}（写在 config/strategy.toml 的 [web.auth] user，这不是秘密）")
    print("改完重启看板生效；忘记口令时重跑本命令覆盖 password_hash 即可，锁定计数在 "
          f"{auth.auth_state_path(load_config(args.config)).name} 里，删掉该文件即刻解锁。")
    return 0


def cmd_web_cert(args) -> int:
    """签发/查看看板自签证书：只报路径与指纹，私钥内容绝不打印。"""
    from .web import tls

    cfg = load_config(args.config)
    if cfg.web.tls == "off":
        print('提示：[web] tls = "off"，serve 不会用证书。要启用 HTTPS 把它改成 auto。')
    cert_path, _ = tls.ensure_signed(cfg, force=bool(getattr(args, "force", False)))
    print(tls.describe(cfg))
    print(f"  信任      把 {cert_path.name} 拷到设备上，macOS/iOS 在「钥匙串访问」里设为始终信任；"
          "Android 在安全设置里安装 CA 证书")
    return 0


def cmd_serve(args) -> int:
    from .web.app import serve

    cfg, logger, _ = _ctx(args)
    serve(cfg, logger=logger)   # 协议由 serve 按实际是否启用 TLS 打印
    return 0


def cmd_doctor(args) -> int:
    cfg = load_config(args.config)
    secrets = load_secrets()
    print(f"配置文件   {cfg.path}")
    print(f"项目根目录 {cfg.root}")
    print(f"策略       {cfg.strategy.name}  {cfg.strategy.universe} {cfg.strategy.interval} n={cfg.strategy.n}")
    print(f"执行模式   {cfg.execution.mode}  testnet={cfg.execution.testnet}")
    print(f"实盘保护   时效 {cfg.execution.live_max_staleness_hours}h  "
          f"对账容差 {cfg.execution.live_reconcile_tolerance_pct}%  "
          f"订单超时 {cfg.execution.live_order_timeout_seconds}s  "
          f"重试 {cfg.execution.live_max_retries} 次")
    print(f"Binance 密钥 {'已配置' if has_binance_credentials(secrets) else '未配置（回测/纸面不需要；实盘需 config/secrets.toml）'}")
    print(f"代理       {cfg.execution.proxy or '未设置'}")
    for sym in cfg.strategy.universe:
        p = cfg.data.klines_path(sym)
        print(f"  {sym:<9} {'存在' if p.exists() else '缺失'}  {p}")
    return 0


def cmd_account(args) -> int:
    """账户体检：只读查交易账户（余额/挂单/交易规则/时钟），异常走邮件告警，永不下单。"""
    cfg, logger, audit = _ctx(args)
    secrets = load_secrets()
    # 探针只读，单次失败即结论；沿用交易路径的 3 次重试会让被墙的域卡两分钟
    probe = replace(cfg, execution=replace(cfg.execution, live_max_retries=1))
    try:
        exchange = BinanceExchange(probe, secrets, audit, testnet=cfg.execution.testnet)
        report = run_account_check(probe, secrets=secrets, exchange=exchange, audit=audit,
                                   mail=not args.no_mail)
    except (ConfigError, ExchangeError) as exc:
        print(f"账户体检失败: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if report.ok else 1

    equity = "读不出" if report.equity is None else f"{report.equity:,.2f} {report.quote}"
    logger.info("账户体检 testnet=%s ok=%s codes=%s", report.testnet, report.ok,
                [f.code for f in report.findings])
    print(f"体检账户   {'测试网' if report.testnet else '主网'}  权益 {equity}  "
          f"检查于 {report.checked_at or '—'}")
    for finding in report.errors + report.warnings:
        print(f"  {finding.line()}")
    if not report.findings:
        print("  · 账户正常：余额、挂单、交易规则与时钟都通过检查")
    if report.mailed is not None:
        print(f"告警邮件   已入队 {report.mailed.name}")
    return 0 if report.ok else 1


def cmd_status(args) -> int:
    cfg = load_config(args.config)
    rows = data_status(cfg)
    print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_mail(args) -> int:
    """邮件通道自检与手工发信：真发只走一次前台投递，密码永远不打印。"""
    cfg = load_config(args.config)
    secrets = load_secrets()
    mc = mail.load_mail_config(secrets)
    queue = outbox.status(cfg)

    if args.test:
        if mc is None:
            print("邮箱未配置：复制 config/secrets.example.toml 为 config/secrets.toml 后填入 [email]",
                  file=sys.stderr)
            return 1
        subject = f"邮件通道测试 {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC"
        # 探针默认演练：邮箱不是测试资源，真要验通道得显式加 --real
        ok = mail.send(cfg, subject, "收到这封说明 config/secrets.toml 的 [email] 与 SMTP 通道都是通的。",
                       secrets=secrets, dry_run=not args.real)
        if not args.real:
            print(f"探针 → {mc.receiver}：演练模式未投递（一封都没出网），"
                  f"MIME 原文已存 {mail.dryrun_dir(cfg)}")
            print("           确认要真发这封信再加：batrader mail --test --real")
            return 0 if ok else 1
        print(f"探针 → {mc.receiver}：{'已送达' if ok else '失败，详见 ' + str(mail.log_path(cfg))}")
        return 0 if ok else 1

    if args.send:
        path = outbox.enqueue(cfg, "manual", args.send, args.body, secrets=secrets)
        if path is None:
            print("邮箱未配置，信件没进队列（原因见 logs/mail.log）", file=sys.stderr)
            return 1
        print(f"已入队 {path.name}")
        args.drain = True

    if args.drain:
        counts = outbox.drain(cfg, secrets=secrets)
        rest = outbox.status(cfg)
        print(json.dumps({**counts, "pending": rest["pending"], "dead": rest["dead"]},
                         ensure_ascii=False))
        return 0 if counts["failed"] == 0 and counts["dead"] == 0 else 1

    if mc is None:
        print("邮箱未配置：复制 config/secrets.example.toml 为 config/secrets.toml 后填入 [email]"
              "（该文件已被 git 忽略）")
        return 1
    if mail.dry_run_enabled(secrets):
        print(f"投递模式    演练：一封都不出网，MIME 原文只落 {mail.dryrun_dir(cfg)}"
              f"（确认要真发用 `batrader mail --test --real`）")
    else:
        print(f"投递模式    真发：会投到 {mc.receiver}；跑测试/验收请先设 {mail.DRY_RUN_ENV}=1，"
              f"`mail --test` 本身默认演练")
    print(f"SMTP        {mc.server}:{mc.port}  超时 {mail.SMTP_TIMEOUT}s  重试 {mail.SMTP_ATTEMPTS} 次")
    print(f"发件 → 收件 {mc.username} → {mc.receiver}")
    print(f"发信日志    {mail.log_path(cfg)}")
    print(f"队列        待发 {queue['pending']}  发送中 {queue['sending']}  死信 {queue['dead']}  "
          f"排空进程 {'在跑' if queue['running'] else '空闲'}")
    print("触发点      调仓信号 / 成交 / 风险告警（同一原因一小时内只报一次）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="batrader", description="Binance 动量轮动策略回测/执行系统")
    p.add_argument("--config", default=None, help="配置文件路径，默认 config/strategy.toml")
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("fetch", help="抓取/增量更新 Binance Vision K 线")
    f.add_argument("--full", action="store_true", help="忽略本地数据，从策略起点全量重抓")
    f.add_argument("--symbols", default=None, help="逗号分隔，默认整个 universe")
    f.add_argument("--no-rest", action="store_true", help="只用 Vision 归档，不用公共 REST 补最新 bar")
    f.add_argument("--only-rest", action="store_true", help="跳过归档，只用公共 REST 补最新已收盘 bar")
    f.set_defaults(func=cmd_fetch)

    v = sub.add_parser("validate", help="完整性校验")
    v.set_defaults(func=cmd_validate)

    b = sub.add_parser("backtest", help="跑回测并落盘")
    b.set_defaults(func=cmd_backtest)

    bd = sub.add_parser("build", help="合并 live 交接的原始行情并重算页面产物")
    bd.set_defaults(func=cmd_build)

    s = sub.add_parser("signal", help="打印当前信号")
    s.set_defaults(func=cmd_signal)

    pa = sub.add_parser("paper", help="纸面执行（单次/循环/全量回放）")
    pa.add_argument("--once", action="store_true", help="只处理一次（默认）")
    pa.add_argument("--loop", action="store_true", help="持续轮询执行")
    pa.add_argument("--replay", action="store_true", help="重置账户并从第一根 bar 全量回放")
    pa.add_argument("--reset", action="store_true", help="先重置纸面账户")
    pa.add_argument("--poll", type=int, default=0, help="轮询秒数，默认取配置")
    pa.add_argument("--iterations", type=int, default=None, help="循环次数上限（调试用）")
    pa.set_defaults(func=cmd_paper)

    stt = sub.add_parser("state", help="查看纸面账户状态")
    stt.set_defaults(func=cmd_state)

    lv = sub.add_parser("live", help="Binance 实盘执行（默认 testnet；--dry-run 用纸面撮合）")
    lv.add_argument("--once", action="store_true", help="只处理一次（默认）")
    lv.add_argument("--loop", action="store_true", help="持续轮询执行")
    lv.add_argument("--dry-run", action="store_true", help="不连交易账户，用 ccxt 行情 + 纸面撮合")
    lv.add_argument("--mainnet", action="store_true", help="切到主网（需 BATRADER_ALLOW_MAINNET=1）")
    lv.add_argument("--reset", action="store_true", help="删除本地实盘状态（不动交易所仓位）")
    lv.add_argument("--sync", action="store_true", help="采纳交易所余额到本地状态")
    lv.add_argument("--reconcile", action="store_true", help="只对账，不下单")
    lv.add_argument("--poll", type=int, default=0, help="轮询秒数，默认取配置")
    lv.add_argument("--iterations", type=int, default=None, help="循环次数上限（调试用）")
    lv.set_defaults(func=cmd_live)

    lst = sub.add_parser("live-state", help="查看实盘状态")
    lst.set_defaults(func=cmd_live_state)

    k = sub.add_parser("kill", help="启用 kill switch（拒绝新开仓/调仓）")
    k.add_argument("--reason", default="manual", help="停机原因")
    k.set_defaults(func=cmd_kill)

    r = sub.add_parser("resume", help="移除 kill switch")
    r.set_defaults(func=cmd_resume)

    srv = sub.add_parser("serve", help="启动本地看板")
    srv.set_defaults(func=cmd_serve)

    wp = sub.add_parser("web-passwd", help="生成看板口令哈希（口令只走 getpass，不进 argv）")
    wp.add_argument("--user", default="", help="顺带打印用户名，默认取配置里的 [web.auth] user")
    wp.set_defaults(func=cmd_web_passwd)

    wc = sub.add_parser("web-cert", help="签发/查看看板自签 TLS 证书（只打印路径与指纹）")
    wc.add_argument("--force", action="store_true", help="即使证书还有效也重签")
    wc.set_defaults(func=cmd_web_cert)

    d = sub.add_parser("doctor", help="检查配置/密钥/数据")
    d.set_defaults(func=cmd_doctor)

    ac = sub.add_parser("account", help="账户体检：只读检查交易账户，异常发邮件告警（可进 cron）")
    ac.add_argument("--no-mail", action="store_true", help="只打印结果，不发异常告警邮件")
    ac.add_argument("--json", action="store_true", help="输出 JSON，方便脚本/监控消费")
    ac.set_defaults(func=cmd_account)

    m = sub.add_parser("mail", help="邮件通道自检 / 手工发信 / 排空队列（默认演练，不占邮箱）")
    m.add_argument("--check", action="store_true", help="只打印配置、投递模式与队列状态（默认行为）")
    m.add_argument("--test", action="store_true",
                   help="走一遍探针信；默认演练模式只落 MIME 原文，不投递")
    m.add_argument("--real", action="store_true",
                   help=f"配合 --test 强制真发，压过 {mail.DRY_RUN_ENV} 与 [email] dry_run")
    m.add_argument("--send", default=None, metavar="主题", help="入队一封手工信件并立即排空")
    m.add_argument("--body", default="", help="--send 的正文")
    m.add_argument("--drain", action="store_true", help="排空队列里积压的信件")
    m.set_defaults(func=cmd_mail)

    st = sub.add_parser("status", help="打印数据清单")
    st.set_defaults(func=cmd_status)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2
    except proclock.Busy as exc:
        # 非 0 退出让 pm2 看得见：它会重试，而重试期间前一个进程大概已经退出
        print(f"启动被拒: {exc}", file=sys.stderr)
        return 3
    except StateCorrupt as exc:
        print(f"账户状态不可读: {exc}", file=sys.stderr)
        return 4
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
