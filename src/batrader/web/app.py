"""本地只读看板：策略参数、回测指标、净值、数据健康与审计流水。"""

from __future__ import annotations

import hashlib
import math
import threading
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote

import pandas as pd
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Undefined
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response

from ..config import AppConfig, load_config, load_secrets
from ..data import build
from ..data.pipeline import data_status, load_panel
from ..data.store import read_json
from ..data.validate import interval_ms
from ..execution.state import PaperState, StateCorrupt, load_state
from ..logging_setup import tail_audit
from ..strategy.momentum import compute_momentum, compute_weights, momentum_snapshot
from . import auth, feed, refresh, tls
from .presets import PRESETS

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

AUDIT_LIMIT_MAX = 500
# 低于这个长度不值得压：gzip 头就占几十字节，小响应压了反而变大
GZIP_MIN_BYTES = 2048

# 只留一份信号快照（键里已带最后一根 bar 与参数），看板进程重启即清空
_SIGNAL_LOCK = threading.Lock()
_SIGNAL_CACHE: tuple[tuple, dict] | None = None


def _safe_next(raw: str | None) -> str:
    """登录后跳转只接受站内相对路径，防 open redirect（//evil 也不行）。"""
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return "/"
    return raw


def _validators(paths) -> tuple[str, str | None]:
    """把数据文件的 stat 指纹当校验器：只 stat 不读内容，500KB 净值没变就不用重新序列化。

    同一版本键的响应字节是确定的，所以用强 ETag——只有弱校验器的 no-cache 响应
    Chrome 不入缓存，实测每次导航都全量重发 117KB。
    """
    h = hashlib.sha1()
    newest = 0
    for raw in paths:
        path = Path(raw)
        try:
            st = path.stat()
        except OSError:
            h.update(f"{path.name}:missing".encode())
            continue
        h.update(f"{path.name}:{st.st_mtime_ns}:{st.st_size}".encode())
        newest = max(newest, int(st.st_mtime))
    # usegmt=True 才能出 "GMT" 后缀：HTTP 日期只认 GMT，写成 +0000 浏览器可能干脆不缓存
    modified = (format_datetime(datetime.fromtimestamp(newest, tz=timezone.utc), usegmt=True)
                if newest else None)
    return f'"{h.hexdigest()[:20]}"', modified


def _account_state(path, errors: list) -> PaperState | None:
    """看板只读：账户状态读不出就把原因摊到页面上，别让整页 500 连净值曲线都看不见。"""
    try:
        return load_state(path)
    except StateCorrupt as exc:
        errors.append(str(exc))
        return None


def _etag_matches(header: str, etag: str) -> bool:
    """If-None-Match 用弱比较：W/ 前缀不参与，某些代理会改写校验器。"""
    want = etag.removeprefix("W/")
    return any(item.strip().removeprefix("W/") == want for item in header.split(","))


def _not_modified_since(header: str, modified: str) -> bool:
    try:
        since = parsedate_to_datetime(header)
        last = parsedate_to_datetime(modified)
    except (TypeError, ValueError):
        return False
    if since is None or last is None:
        return False
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return last <= since


def _fmt_pct(v, digits: int = 1) -> str:
    try:
        if v is None or isinstance(v, Undefined):
            return "—"
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_num(v, digits: int = 2) -> str:
    try:
        if v is None or isinstance(v, Undefined):
            return "—"
        return f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_mult(v) -> str:
    try:
        if v is None or isinstance(v, Undefined):
            return "—"
        return f"{float(v):,.1f}×"
    except (TypeError, ValueError):
        return "—"


def _to_ms(value) -> int | None:
    """bar 时间（UTC，naive 字符串）→ 毫秒。前端 lightweight-charts 用秒，传 ms 便于统一。"""
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.timestamp() * 1000)


def _points(nav: list[dict]) -> list[dict]:
    out = []
    for row in nav or []:
        ms = _to_ms(row.get("t"))
        value = row.get("v")
        if ms is None or value is None:
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if value > 0 and math.isfinite(value):
            out.append({"t": ms, "v": value})
    return out


def _span(nav: list[dict], years: float) -> dict:
    """按最近 N 年截断，返回该区间的策略总收益（0 = 全部）。"""
    if not nav:
        return {"years": years, "total": None, "first": None, "last": None}
    last_t = nav[-1]["t"]
    if years:
        cut = last_t - int(years * 365.25 * 86_400_000)
        rows = [p for p in nav if p["t"] >= cut]
        if not rows:
            rows = nav[-1:]
    else:
        rows = nav
    first, last = rows[0], rows[-1]
    total = last["v"] / first["v"] - 1 if first["v"] else None
    return {"years": years, "total": total, "first": first["t"], "last": last["t"]}


def _asset_points(panel: pd.DataFrame | None, universe: list[str]) -> list[dict]:
    if panel is None or panel.empty:
        return []
    out = []
    for symbol in universe:
        if symbol not in panel.columns:
            continue
        series = panel[symbol].dropna()
        if series.empty:
            continue
        daily = series.resample("1D").last().dropna()
        points = [
            {"t": _to_ms(ts), "v": round(float(value), 8)}
            for ts, value in daily.items()
            if value and math.isfinite(float(value))
        ]
        out.append({"code": symbol, "points": points})
    return out


def load_panel_or_none(cfg: AppConfig) -> pd.DataFrame | None:
    try:
        return load_panel(cfg)
    except (RuntimeError, FileNotFoundError):
        return None


def health_snapshot(cfg: AppConfig, *, result: dict | None = None) -> dict:
    """只读 state 文件回答三件事：调度还活着吗、页面数据合成到哪、结果是否冻结。

    `ok` 表示服务本身能应答；数据是否新鲜归 `healthy`/`problems`，二者不能混，
    否则健康检查一报错就把整页监控看成服务挂了。
    """
    now = datetime.now(timezone.utc)
    problems: list[str] = []
    messages: list[str] = []

    # live 写 heartbeat-live*.json，纸面写 heartbeat.json：多份并存时以 ts 最新的一份为准。
    # 只按 mode/文件名挑会踩到遗留的旧文件（如配置仍是 paper，但部署跑的是 live --loop），
    # 看板会拿几个月前的纸面心跳误报「数据不会自动更新」。
    names = ("heartbeat-live.json", "heartbeat.json", "heartbeat-live.dryrun.json")
    candidates: list[tuple[datetime | None, str, dict]] = []
    for name in names:
        path = Path(cfg.data.state_dir) / name
        if not path.exists():
            continue
        raw = read_json(path, default=None)
        if not isinstance(raw, dict):
            continue
        try:
            ts = datetime.fromisoformat(str(raw.get("ts")))
        except (TypeError, ValueError):
            ts = None
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        candidates.append((ts, name, raw))
    latest = max(candidates, key=lambda c: (c[0] is not None, c[0] or datetime.min.replace(tzinfo=timezone.utc)),
                 default=None)
    beat_name, raw_beat = (latest[1], latest[2]) if latest else (None, None)
    heartbeat = None
    if raw_beat:
        beat_ts = latest[0]
        age = (now - beat_ts).total_seconds() if beat_ts is not None else None
        # 循环每 poll_seconds 醒一次；3 倍还没心跳就按掉线算，不等到下一根 bar 才报警
        stale_after = max(600, 3 * int(cfg.execution.poll_seconds))
        stale = age is None or age > stale_after
        heartbeat = {**raw_beat,
                     "source": beat_name,
                     "age_seconds": None if age is None else round(age, 1),
                     "stale": stale,
                     "stale_after_seconds": stale_after}
        if stale:
            problems.append("heartbeat_stale")
            mins = "未知" if age is None else int(age // 60)
            messages.append(
                f"调度心跳已 {mins} 分钟未更新（最后 {raw_beat.get('ts')}，"
                f"状态 {raw_beat.get('status')}）：数据不会自动更新"
            )
        elif str(raw_beat.get("status")) in ("error", "exception"):
            problems.append("heartbeat_error")
            messages.append(
                f"调度器最近一次 tick {raw_beat.get('status')}：{raw_beat.get('detail') or '无详情'}"
            )
    else:
        problems.append("heartbeat_missing")
        messages.append("调度器从未心跳：数据不会自动更新，请确认 live 进程在运行（pm2 list）")

    built = read_json(cfg.data.state_dir / build.STATUS_NAME, default=None)
    if built and str(built.get("status")) in ("blocked", "error"):
        problems.append("build_blocked")
        detail = built.get("reason") or built.get("error") or "未知原因"
        extra = (built.get("validation_errors") or built.get("unaligned")
                 or built.get("missing") or built.get("mismatched"))
        if extra:
            detail = f"{detail}（{', '.join(str(x) for x in extra)}）"
        hints = {"interval_mismatch": "CSV 周期与 strategy.interval 不一致：换回原周期或清理归档后重抓"}
        if built.get("reason") in hints:
            detail = f"{detail}；{hints[built['reason']]}"
        messages.append(
            f"页面数据合成未完成（{built.get('status')} / {detail}）：页面可能落后于最新行情"
        )

    result = result if result is not None else (read_json(
        cfg.data.backtest_dir / "result.json", default={}) or {})
    # 改完 strategy.toml 但还没重算时，页面会一本正经地展示旧参数的结果，必须点破
    archived = result.get("strategy") or {}
    stale_params = [key for key in ("name", "universe", "interval", "momentum", "n",
                                    "entry", "exit", "top_k", "cost_bps", "start", "oos_start")
                    if key in archived and archived[key] != getattr(cfg.strategy, key, None)]
    if stale_params:
        problems.append("result_stale_config")
        messages.append(
            "回测结果不是当前策略参数生成的（"
            + "、".join(stale_params)
            + " 已变）：等 live 抓完重算，或手动执行 batrader build"
        )

    result_last = (result.get("main") or {}).get("last")
    # 合成状态里的 last 才是已合并数据的末根；没有它时退回归档结果，不误报
    data_last = (built or {}).get("last") or result_last
    behind = False
    if result_last and data_last:
        try:
            behind = pd.Timestamp(data_last) > pd.Timestamp(result_last)
        except (TypeError, ValueError):
            behind = False
    if behind:
        problems.append("result_behind")
        messages.append(
            f"回测结果落后最新行情（结果 {result_last} < 数据 {data_last}）：数据合成未跑完"
        )

    return {
        "healthy": not problems,
        "heartbeat": heartbeat,
        "build": built,
        "data": {"data_last": data_last, "result_last": result_last, "behind": behind},
        "problems": problems,
        "messages": messages,
    }


def _copy_signal(snapshot: dict) -> dict:
    """缓存发副本：首页渲染会往 rows 里塞 mom_pct/bar_pct/in_target，直接返回缓存对象会互相污染。"""
    return {**snapshot,
            "rows": [dict(row) for row in snapshot.get("rows") or []],
            "target": list(snapshot.get("target") or [])}


def current_signal(cfg: AppConfig, panel: pd.DataFrame | None, fallback: dict | None = None) -> dict:
    """用当前 K 线实时算最后收盘 bar 的信号；数据缺失时退回回测落盘快照。

    一次页面访问要算两遍（首页渲染 + /api/momentum），实测 185ms 一遍，所以按
    「最后一根 bar + 参数」缓存一份：bar 不动就不重算，动了立刻失效。
    """
    global _SIGNAL_CACHE
    if panel is None or panel.empty:
        return fallback or {}
    key = (str(cfg.path), tuple(cfg.strategy.universe), cfg.strategy.momentum,
           cfg.strategy.n, cfg.strategy.entry, cfg.strategy.exit, cfg.strategy.top_k,
           str(panel.index[-1]), tuple(panel.columns), panel.shape[0])
    with _SIGNAL_LOCK:
        cached = _SIGNAL_CACHE
    if cached is not None and cached[0] == key:
        return _copy_signal(cached[1])

    momentum = compute_momentum(panel, cfg.strategy.n)
    weights = compute_weights(
        momentum,
        top_k=cfg.strategy.top_k,
        entry=cfg.strategy.entry,
        exit=cfg.strategy.exit,
    )
    snapshot = momentum_snapshot(momentum, weights)
    with _SIGNAL_LOCK:
        _SIGNAL_CACHE = (key, snapshot)
    return _copy_signal(snapshot)


def _positions_detail(st, prices: dict[str, float]) -> list[dict]:
    """按最新收盘价给账户持仓估值；没有成本价时对应字段留空，由页面显示占位。"""
    rows = []
    for sym, qty in (st.positions or {}).items():
        price = prices.get(sym)
        cost = (st.avg_cost or {}).get(sym)
        value = qty * price if price is not None else None
        pnl = (price - cost) * qty if price is not None and cost else None
        pnl_pct = price / cost - 1 if price is not None and cost else None
        rows.append({
            "symbol": sym,
            "qty": qty,
            "avg_cost": cost,
            "price": price,
            "value": value,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
        })
    return rows


def _panel_price(panel: pd.DataFrame | None, symbol: str | None,
                 ts) -> float | None:
    if panel is None or panel.empty or not symbol or symbol not in panel.columns or ts is None:
        return None
    try:
        t = pd.Timestamp(ts)
    except (TypeError, ValueError):
        return None
    if t not in panel.index:
        pos = panel.index.searchsorted(t, side="right") - 1
        if pos < 0:
            return None
        t = panel.index[pos]
    value = panel.at[t, symbol]
    return round(float(value), 10) if pd.notna(value) else None


def nav_lag_bars(cfg: AppConfig, result: dict, panel: pd.DataFrame | None) -> int:
    """净值快照落后于本地 K 线多少根 bar：>0 说明 result.json 需要重算。"""
    if panel is None or panel.empty:
        return 0
    last = (result.get("main") or {}).get("last")
    if not last:
        return 0
    step = pd.Timedelta(milliseconds=interval_ms(cfg.strategy.interval))
    return max(int(round((panel.index[-1] - pd.Timestamp(last)) / step)), 0)


def build_momentum_payload(cfg: AppConfig, result: dict, panel: pd.DataFrame | None = None) -> dict:
    if panel is None:
        panel = load_panel_or_none(cfg)
    nav10 = _points(result.get("nav") or [])
    nav20 = _points(result.get("nav_stress") or [])
    mark_ts = panel.index[-1] if panel is not None and not panel.empty else None
    episodes = []
    for e in result.get("episodes") or []:
        symbol = e.get("symbol")
        open_ = bool(e.get("open"))
        entry_price = _panel_price(panel, symbol, e.get("entry_time"))
        exit_price = _panel_price(panel, symbol, e.get("exit_time")) if e.get("exit_time") else None
        mark_price = _panel_price(panel, symbol, mark_ts) if open_ else exit_price
        episodes.append(
            {
                "symbol": symbol,
                "entry_ms": _to_ms(e.get("entry_time")),
                "exit_ms": _to_ms(e.get("exit_time")) if e.get("exit_time") else None,
                "days": e.get("days"),
                "return": e.get("return"),
                "open": open_,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "mark_price": mark_price,
                "mark_time": str(mark_ts) if open_ and mark_ts is not None else None,
            }
        )
    main = result.get("main") or {}
    stress = result.get("stress") or {}
    data_last = str(panel.index[-1]) if panel is not None and not panel.empty else main.get("last")
    return {
        "generated_at": result.get("generated_at"),
        "data_source": result.get("data_source"),
        "strategy": result.get("strategy") or {},
        "meta": {
            "name": cfg.strategy.name,
            "universe": cfg.strategy.universe,
            "interval": cfg.strategy.interval,
            "n": cfg.strategy.n,
            "momentum": cfg.strategy.momentum,
            "entry": cfg.strategy.entry,
            "exit": cfg.strategy.exit,
            "top_k": cfg.strategy.top_k,
            "cost_bps": cfg.strategy.cost_bps,
            "cost_bps_stress": cfg.strategy.cost_bps_stress,
            "oos_start": cfg.strategy.oos_start,
            "start": main.get("first"),
            "end": main.get("last"),
            "years": main.get("years"),
            "exposure": main.get("exposure"),
            "turnover_annual": main.get("turnover_annual"),
            "switches": main.get("switches"),
            "trade_stats": main.get("trade_stats"),
            "oos": main.get("oos"),
            "total": main.get("total"),
            "cagr": main.get("cagr"),
            "mdd": main.get("mdd"),
            "sharpe": main.get("sharpe"),
            "calmar": main.get("calmar"),
            "wealth": main.get("wealth"),
            "wealth_stress": stress.get("wealth"),
            "nav_lag_bars": nav_lag_bars(cfg, result, panel),
        },
        "spans": [
            {**_span(nav10, y), "total_stress": _span(nav20, y)["total"]}
            for y in (1, 3, 5, 0)
        ],
        "nav": nav10,
        "nav_stress": nav20,
        "assets": _asset_points(panel, cfg.strategy.universe),
        "episodes": episodes,
        "signal": current_signal(cfg, panel, result.get("signal")),
        "data_last": data_last,
    }


class _RevalidatingStatic(StaticFiles):
    """starlette 1.10 的 StaticFiles 去掉了 headers 参数。它自己已经会 ETag→304，
    缺的是 Cache-Control：没有它浏览器只能按 Last-Modified 猜新鲜度。
    显式 no-cache + 304，把 196KB 图表库的重复下载变成一次空包往返。"""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


def create_app(cfg: AppConfig | None = None, *, secrets: dict | None = None) -> FastAPI:
    cfg = cfg or load_config()
    if secrets is None:
        # 哈希跟着 --config 走，不按包安装位置找仓库里那份
        secrets = load_secrets(cfg.path.parent / "secrets.toml")
    app = FastAPI(title="baTrader", docs_url=None, redoc_url=None)
    # 加在认证中间件之前 → 认证成为外层，未通过的请求连压缩都不用做
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MIN_BYTES)
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters["pct"] = _fmt_pct
    templates.env.filters["num"] = _fmt_num
    templates.env.filters["mult"] = _fmt_mult
    if STATIC_DIR.exists():
        app.mount("/static", _RevalidatingStatic(directory=str(STATIC_DIR)), name="static")

    web_auth = auth.resolve_web_auth(cfg, secrets)
    if web_auth is not None:
        guard = auth.LoginGuard(auth.auth_state_path(cfg), web_auth)

        def _set_session_cookie(response: Response, request: Request) -> None:
            """登录态写进 HttpOnly cookie：Max-Age 为 session_days 天，HTTPS 下加 Secure。"""
            response.set_cookie(
                auth.SESSION_COOKIE,
                auth.issue_session(web_auth),
                max_age=web_auth.session_seconds,
                httponly=True,
                samesite="lax",
                secure=request.url.scheme == "https",
                path="/",
            )

        def _render_login(request: Request, *, next_path: str, error: str,
                          username: str = "", status_code: int = 200, headers=None):
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "next": next_path,
                    "error": error,
                    "username": username,
                    "session_days": web_auth.session_seconds // 86400,
                    "max_failures": web_auth.max_failures,
                },
                status_code=status_code,
                headers=headers,
            )

        @app.middleware("http")
        async def require_basic_auth(request: Request, call_next):
            """scrypt 每次质询要跑几十毫秒，放线程池里，别把事件循环钉住。

            显式带 Authorization 就按 Basic 校验（脚本/curl 兼容，也不会被残留 cookie
            绕过错口令）；没带先认会话 cookie；都没有时 HTML 页面导航重定向到 /login
            表单，API 仍回 401 + WWW-Authenticate 质询。
            """
            if auth.is_open_path(request.url.path):
                return await call_next(request)
            header = request.headers.get("authorization")
            if header:
                denied = await run_in_threadpool(auth.authorize, web_auth, guard, header)
                if denied is not None:
                    return denied
                response = await call_next(request)
                if not auth.verify_session(web_auth, request.cookies.get(auth.SESSION_COOKIE)):
                    _set_session_cookie(response, request)
                return response
            if auth.verify_session(web_auth, request.cookies.get(auth.SESSION_COOKIE)):
                return await call_next(request)
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                return RedirectResponse(url=f"/login?next={quote(request.url.path)}", status_code=303)
            return await run_in_threadpool(auth.authorize, web_auth, guard, None)

        @app.get("/login")
        def login_page(request: Request):
            next_path = _safe_next(request.query_params.get("next"))
            if auth.verify_session(web_auth, request.cookies.get(auth.SESSION_COOKIE)):
                return RedirectResponse(url=next_path, status_code=303)
            return _render_login(request, next_path=next_path, error="")

        @app.post("/login")
        async def login_submit(request: Request):
            body = (await request.body()).decode("utf-8", errors="replace")
            form = parse_qs(body)
            username = (form.get("username") or [""])[0].strip()
            password = (form.get("password") or [""])[0]
            next_path = _safe_next((form.get("next") or ["/"])[0])
            ok, message, retry_after = await run_in_threadpool(
                auth.authenticate, web_auth, guard, username, password
            )
            if not ok:
                headers = {"Retry-After": str(retry_after)} if retry_after else None
                return _render_login(request, next_path=next_path, error=message,
                                     username=username, status_code=401, headers=headers)
            response = RedirectResponse(url=next_path, status_code=303)
            _set_session_cookie(response, request)
            return response

        @app.get("/logout")
        def logout():
            response = RedirectResponse(url="/login", status_code=303)
            response.delete_cookie(auth.SESSION_COOKIE, path="/")
            return response

    def load_result() -> dict:
        return read_json(cfg.data.backtest_dir / "result.json", default={}) or {}

    def cached_json(request: Request, paths, build):
        """指纹没变就 304 短路——省掉的是整段读文件 + 序列化，不只是下行字节。"""
        etag, modified = _validators(paths)
        headers = {"ETag": etag, "Cache-Control": "no-cache"}
        if modified:
            headers["Last-Modified"] = modified
        inm = request.headers.get("if-none-match")
        if inm and _etag_matches(inm, etag):
            return Response(status_code=304, headers=headers)
        ims = request.headers.get("if-modified-since")
        if not inm and ims and modified and _not_modified_since(ims, modified):
            return Response(status_code=304, headers=headers)
        return JSONResponse(build(), headers=headers)

    @app.get("/api/health")
    def health():
        return {"ok": True, "mode": cfg.execution.mode, "strategy": cfg.strategy.name,
                **health_snapshot(cfg)}

    @app.get("/api/result")
    def api_result(request: Request):
        result_path = cfg.data.backtest_dir / "result.json"
        return cached_json(request, [result_path], load_result)

    @app.get("/api/momentum")
    def api_momentum(request: Request):
        paths = [cfg.path, cfg.data.backtest_dir / "result.json"]
        paths.extend(cfg.data.klines_path(sym) for sym in cfg.strategy.universe)

        def build():
            return build_momentum_payload(cfg, load_result())

        return cached_json(request, paths, build)

    @app.get("/api/audit")
    def api_audit(limit: int = 100):
        # 上限必须夹住：tail_audit 把整个目录解析完才切片，limit=0 会返回全量
        return {"events": tail_audit(cfg.logging.dir, limit=max(1, min(limit, AUDIT_LIMIT_MAX)))}

    @app.get("/api/backtest-data")
    def api_backtest_data(request: Request, interval: str | None = None):
        """纯前端回测的价格序列（BTRD 二进制）：gzip + 强 ETag/304 + 服务端按文件指纹缓存。"""
        wanted = interval or cfg.strategy.interval
        supported = feed.supported_intervals(cfg)
        if wanted not in supported:
            return JSONResponse(
                {"ok": False, "error": "unsupported_interval",
                 "detail": f"周期 {wanted} 不可用（当前可由 {cfg.strategy.interval} 无损聚合："
                           f"{', '.join(supported)}）",
                 "intervals": supported},
                status_code=400, headers={"Cache-Control": "no-store"},
            )
        try:
            payload = feed.load_series(cfg, wanted)
        except feed.FeedError as exc:
            return JSONResponse(
                {"ok": False, "error": "data_unavailable", "detail": str(exc)},
                status_code=404, headers={"Cache-Control": "no-store"},
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": "bad_interval", "detail": str(exc)},
                status_code=400, headers={"Cache-Control": "no-store"},
            )
        headers = {"ETag": payload.etag, "Cache-Control": "no-cache"}
        if payload.modified:
            headers["Last-Modified"] = payload.modified
        inm = request.headers.get("if-none-match")
        if inm and _etag_matches(inm, payload.etag):
            return Response(status_code=304, headers=headers)
        ims = request.headers.get("if-modified-since")
        if not inm and ims and payload.modified and _not_modified_since(ims, payload.modified):
            return Response(status_code=304, headers=headers)
        headers["X-Backtest-Rows"] = str(payload.meta["rows"])
        headers["X-Backtest-Interval-Ms"] = str(payload.meta["interval_ms"])
        return Response(payload.data, media_type="application/octet-stream", headers=headers)

    @app.post("/api/refresh")
    def api_refresh_start():
        """默认关闭：看板是只读的，取数与重算归 CLI/cron，避免和交易进程抢同一批 CSV。"""
        if not cfg.web.allow_fetch:
            return JSONResponse(
                {"ok": False, "reason": "web_fetch_disabled",
                 "hint": "看板只返回已有数据；更新请用 `batrader fetch && batrader backtest`，"
                         "或在 config/strategy.toml 里把 [web] allow_fetch 置 true"},
                status_code=403, headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(refresh.start(cfg), headers={"Cache-Control": "no-store"})

    @app.get("/api/refresh")
    def api_refresh_status():
        return JSONResponse(refresh.status(cfg), headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        result = load_result()
        validation = read_json(cfg.data.manifest_dir / "validation.json", default={}) or {}
        status = data_status(cfg)
        audit = tail_audit(cfg.logging.dir, limit=40)[::-1]
        panel = load_panel_or_none(cfg)

        main = result.get("main") or {}
        stress = result.get("stress") or {}

        signal = current_signal(cfg, panel, result.get("signal"))
        target = set(signal.get("target") or [])
        rows = signal.get("rows") or []
        max_abs = max((abs(r.get("momentum") or 0) for r in rows), default=0.0) or 1.0
        for r in rows:
            r["mom_pct"] = _fmt_pct(r.get("momentum"), 2)
            r["bar_pct"] = abs(r.get("momentum") or 0) / max_abs * 100
            r["in_target"] = r.get("symbol") in target

        account_errors: list[str] = []
        paper = _account_state(cfg.data.state_dir / "paper_state.json", account_errors)
        last_prices = {}
        if panel is not None and not panel.empty:
            last = panel.index[-1]
            last_prices = {s: float(panel.at[last, s]) for s in panel.columns}
        paper_view = None
        if paper is not None:
            equity = paper.equity(last_prices) if last_prices else paper.cash
            paper_view = {
                "capital": paper.capital,
                "equity": equity,
                "cash": paper.cash,
                "ret": equity / paper.capital - 1 if paper.capital else 0,
                "positions": paper.positions,
                "positions_detail": _positions_detail(paper, last_prices),
                "trades": paper.trades,
                "fees": paper.fees_paid,
                "last_bar": paper.last_bar,
                "last_target": paper.last_target,
                "updated_at": paper.updated_at,
            }

        live = _account_state(cfg.data.state_dir / "live_state.json", account_errors)
        live_view = None
        if live is not None:
            equity = live.equity(last_prices) if last_prices else live.cash
            drift = live.last_reconcile or {}
            live_view = {
                "capital": live.capital,
                "equity": equity,
                "cash": live.cash,
                "ret": equity / live.capital - 1 if live.capital else 0,
                "positions": live.positions,
                "positions_detail": _positions_detail(live, last_prices),
                "trades": live.trades,
                "fees": live.fees_paid,
                "last_bar": live.last_bar,
                "last_target": live.last_target,
                "pending": live.pending_orders,
                "drift_pct": drift.get("pct"),
                "drift_blocked": drift.get("blocked"),
                "drift_ts": drift.get("ts"),
                "updated_at": live.updated_at,
            }
        kill_path = cfg.data.state_dir / "KILL"
        kill = read_json(kill_path, default=None) if kill_path.exists() else None
        heartbeat = read_json(cfg.data.state_dir / "heartbeat.json", default=None)
        health = health_snapshot(cfg, result=result)
        backtest_cfg = {
            "defaults": {
                "interval": cfg.strategy.interval,
                "universe": list(cfg.strategy.universe),
                "n": cfg.strategy.n,
                "entry": cfg.strategy.entry,
                "exit": cfg.strategy.exit,
                "top_k": cfg.strategy.top_k,
                "cost_bps": cfg.strategy.cost_bps,
                "cost_bps_stress": cfg.strategy.cost_bps_stress,
                "start": cfg.strategy.start,
                "oos_start": cfg.strategy.oos_start,
                "start_ms": _to_ms(cfg.strategy.start),
                "oos_start_ms": _to_ms(cfg.strategy.oos_start),
            },
            "presets": PRESETS,
            "intervals": feed.supported_intervals(cfg),
        }

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "cfg": cfg,
                "result": result,
                "has_result": bool(result),
                "main": main,
                "stress": stress,
                "status": status,
                "validation": (validation.get("symbols") or {}),
                "validation_at": validation.get("generated_at"),
                "audit": audit,
                "signal": signal,
                "paper": paper_view,
                "live": live_view,
                "account_errors": account_errors,
                "kill": kill,
                "heartbeat": heartbeat,
                "health": health,
                "allow_fetch": cfg.web.allow_fetch,
                "data_last": str(panel.index[-1]) if panel is not None and not panel.empty else None,
                "nav_lag": nav_lag_bars(cfg, result, panel),
                "backtest_cfg": backtest_cfg,
                "now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            },
            headers={"Cache-Control": "no-store"},
        )

    return app


def serve(cfg: AppConfig | None = None, *, logger=None) -> None:
    import uvicorn

    cfg = cfg or load_config()
    tls_kwargs = tls.uvicorn_kwargs(cfg)   # 明文绑公网地址这类组合在这里就拒绝启动
    scheme = "https" if tls_kwargs else "http"
    if logger is not None:
        logger.info("web 启动 %s://%s:%s", scheme, cfg.web.host, cfg.web.port)
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.web.host, port=cfg.web.port, log_level="info", **tls_kwargs)
