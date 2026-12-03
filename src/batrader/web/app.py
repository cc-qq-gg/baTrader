"""本地只读看板：策略参数、回测指标、净值、数据健康与审计流水。"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from ..config import AppConfig, load_config
from ..data.pipeline import data_status
from ..data.store import read_json
from ..execution.state import load_state
from ..logging_setup import tail_audit

TEMPLATE_DIR = Path(__file__).parent / "templates"

CHART_W, CHART_H = 1120, 400
PAD_L, PAD_R, PAD_T, PAD_B = 62, 130, 22, 34
Y_TICKS = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000]


def build_chart_svg(nav: list[dict], nav_stress: list[dict]) -> str:
    if not nav and not nav_stress:
        return '<p class="muted">暂无净值数据，先运行 <code>batrader backtest</code>。</p>'
    pts_all = (nav or []) + (nav_stress or [])
    values = [p["v"] for p in pts_all if p["v"] and p["v"] > 0]
    if not values:
        return '<p class="muted">净值数据异常。</p>'
    vmax = max(values)
    vmin = min(values)
    vmin = max(min(vmin, 1.0), 1e-3)
    lo = math.log10(vmin) - 0.05
    hi = math.log10(vmax) + 0.05
    if hi - lo < 0.5:
        hi = lo + 0.5

    times = [p["t"] for p in pts_all]
    t0, t1 = min(times), max(times)
    ts0 = _ts(t0)
    ts1 = _ts(t1)
    span = max(ts1 - ts0, 1)

    def x(t: str) -> float:
        return PAD_L + (_ts(t) - ts0) / span * (CHART_W - PAD_L - PAD_R)

    def y(v: float) -> float:
        lv = math.log10(max(v, 1e-3))
        return PAD_T + (hi - lv) / (hi - lo) * (CHART_H - PAD_T - PAD_B)

    parts: list[str] = []
    parts.append(f'<svg viewBox="0 0 {CHART_W} {CHART_H}" class="chart" role="img" aria-label="策略净值（对数轴）">')
    for tick in Y_TICKS:
        if not (lo <= math.log10(tick) <= hi):
            continue
        yy = y(tick)
        parts.append(f'<line x1="{PAD_L}" y1="{yy:.1f}" x2="{CHART_W - PAD_R}" y2="{yy:.1f}" class="grid"/>')
        label = f"{tick}x" if tick > 1 else "1x"
        parts.append(f'<text x="{PAD_L - 8}" y="{yy + 4:.1f}" class="axis" text-anchor="end">{label}</text>')

    # x 轴年份刻度
    y0, y1 = _year(t0), _year(t1)
    for yr in range(y0, y1 + 1):
        t = f"{yr}-01-01"
        if _ts(t) < ts0 or _ts(t) > ts1:
            continue
        xx = x(t)
        parts.append(f'<line x1="{xx:.1f}" y1="{PAD_T}" x2="{xx:.1f}" y2="{CHART_H - PAD_B}" class="grid faint"/>')
        parts.append(f'<text x="{xx:.1f}" y="{CHART_H - PAD_B + 18}" class="axis" text-anchor="middle">{yr}</text>')

    def polyline(points: list[dict], cls: str) -> None:
        if len(points) < 2:
            return
        d = " ".join(f"{x(p['t']):.1f},{y(p['v']):.1f}" for p in points if p.get("v"))
        parts.append(f'<polyline points="{d}" class="{cls}"/>')

    polyline(nav_stress, "line stress")
    polyline(nav, "line main")

    # 图例
    lx = CHART_W - PAD_R + 14
    parts.append(f'<line x1="{lx}" y1="{PAD_T + 14}" x2="{lx + 22}" y2="{PAD_T + 14}" class="line main"/>')
    parts.append(f'<text x="{lx + 28}" y="{PAD_T + 18}" class="legend">10bp</text>')
    parts.append(f'<line x1="{lx}" y1="{PAD_T + 38}" x2="{lx + 22}" y2="{PAD_T + 38}" class="line stress"/>')
    parts.append(f'<text x="{lx + 28}" y="{PAD_T + 42}" class="legend">20bp</text>')
    parts.append(f'<text x="{lx}" y="{PAD_T + 66}" class="legend muted">对数轴</text>')
    parts.append("</svg>")
    return "".join(parts)


def _ts(t: str) -> float:
    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return datetime.fromisoformat(str(t)[:19]).timestamp()


def _year(t: str) -> int:
    return int(str(t)[:4])


def _fmt_pct(v, digits: int = 1) -> str:
    try:
        if v is None:
            return "—"
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_num(v, digits: int = 2) -> str:
    try:
        if v is None:
            return "—"
        return f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_mult(v) -> str:
    try:
        if v is None:
            return "—"
        return f"{float(v):,.1f}×"
    except (TypeError, ValueError):
        return "—"


def create_app(cfg: AppConfig | None = None) -> FastAPI:
    cfg = cfg or load_config()
    app = FastAPI(title="baTrader", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters["pct"] = _fmt_pct
    templates.env.filters["num"] = _fmt_num
    templates.env.filters["mult"] = _fmt_mult

    def load_result() -> dict:
        return read_json(cfg.data.backtest_dir / "result.json", default={}) or {}

    @app.get("/api/health")
    def health():
        return {"ok": True, "mode": cfg.execution.mode, "strategy": cfg.strategy.name}

    @app.get("/api/result")
    def api_result():
        return JSONResponse(load_result())

    @app.get("/api/audit")
    def api_audit(limit: int = 100):
        return {"events": tail_audit(cfg.logging.dir, limit=limit)}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        result = load_result()
        validation = read_json(cfg.data.manifest_dir / "validation.json", default={}) or {}
        status = data_status(cfg)
        audit = tail_audit(cfg.logging.dir, limit=40)[::-1]

        main = result.get("main") or {}
        stress = result.get("stress") or {}
        years = sorted(set((main.get("yearly") or {}).keys()) | set((stress.get("yearly") or {}).keys()))
        chart = build_chart_svg(result.get("nav") or [], result.get("nav_stress") or [])

        episodes = (result.get("episodes") or [])[::-1][:20]
        for e in episodes:
            e["return_pct"] = _fmt_pct(e.get("return"), 2)

        signal = result.get("signal") or {}
        for r in signal.get("rows", []):
            r["mom_pct"] = _fmt_pct(r.get("momentum"), 2)

        paper = load_state(cfg.data.state_dir / "paper_state.json")
        last_prices = {}
        try:
            from ..data.pipeline import load_panel

            panel = load_panel(cfg)
            if not panel.empty:
                last = panel.index[-1]
                last_prices = {s: float(panel.at[last, s]) for s in panel.columns}
        except Exception:
            pass
        paper_view = None
        if paper is not None:
            equity = paper.equity(last_prices) if last_prices else paper.cash
            paper_view = {
                "capital": paper.capital,
                "equity": equity,
                "cash": paper.cash,
                "ret": equity / paper.capital - 1 if paper.capital else 0,
                "positions": paper.positions,
                "trades": paper.trades,
                "fees": paper.fees_paid,
                "last_bar": paper.last_bar,
                "last_target": paper.last_target,
                "updated_at": paper.updated_at,
            }

        live = load_state(cfg.data.state_dir / "live_state.json")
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

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "cfg": cfg,
                "result": result,
                "has_result": bool(result),
                "main": main,
                "stress": stress,
                "years": years,
                "chart_svg": chart,
                "status": status,
                "validation": (validation.get("symbols") or {}),
                "validation_at": validation.get("generated_at"),
                "audit": audit,
                "episodes": episodes,
                "signal": signal,
                "paper": paper_view,
                "live": live_view,
                "kill": kill,
                "heartbeat": heartbeat,
                "now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            },
        )

    return app


def serve(cfg: AppConfig | None = None) -> None:
    import uvicorn

    cfg = cfg or load_config()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.web.host, port=cfg.web.port, log_level="info")
