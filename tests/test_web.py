from __future__ import annotations

import json
from base64 import b64encode
from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from batrader.config import load_config
from batrader.execution.state import PaperState, save_state
from batrader.strategy.backtest import run_and_save
from batrader.web import app as appmod
from batrader.web import auth as authmod
from batrader.web.app import create_app

TOML = """
[strategy]
name = "demo"
universe = ["BTCUSDT", "ETHUSDT"]
interval = "4h"
momentum = "px_ma"
n = 20
entry = 0.03
exit = 0.0
top_k = 1
cost_bps = 10.0
cost_bps_stress = 20.0
start = "2020-01-01"
oos_start = "2020-02-01"

[data]
raw_dir = "data/raw"
klines_dir = "data/klines"
manifest_dir = "data/manifests"
backtest_dir = "data/backtest"
state_dir = "data/state"

[execution]
mode = "paper"

[web]
host = "127.0.0.1"
port = 8779

[web.auth]
user = "admin"

[logging]
dir = "logs"
"""

PW = "dash-test-口令"
_HASH = authmod.hash_password(PW)
_BASIC = "Basic " + b64encode(f"admin:{PW}".encode("utf-8")).decode("ascii")


def _client(cfg, *, password=PW, allow_fetch=None):
    """带凭据的客户端：既有的渲染测试顺便证明「加了认证也不影响页面」。

    allow_fetch 显式给 True 才允许 POST /api/refresh 起子进程——默认关闭是硬要求，
    需要测刷新路径的用例必须自己打开，避免测试悄悄依赖网络。
    """
    if allow_fetch is not None:
        cfg = replace(cfg, web=replace(cfg.web, allow_fetch=allow_fetch))
    header = _BASIC if password == PW else "Basic " + b64encode(
        f"admin:{password}".encode("utf-8")).decode("ascii")
    return TestClient(create_app(cfg, secrets={"web": {"password_hash": _HASH}}),
                      headers={"Authorization": header})


def _cfg(tmp_path):
    (tmp_path / "config").mkdir()
    p = tmp_path / "config" / "strategy.toml"
    p.write_text(TOML, encoding="utf-8")
    return load_config(p)


def _panel() -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=400, freq="4h")
    t = np.arange(len(idx))
    a = 100 * np.exp(0.001 * t + 0.05 * np.sin(t / 7))
    b = 100 * np.exp(0.0006 * t + 0.05 * np.cos(t / 11))
    return pd.DataFrame({"BTCUSDT": a, "ETHUSDT": b}, index=idx)


def test_dashboard_renders_with_result(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _panel()
    run_and_save(cfg, panel)
    client = _client(cfg)
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.text
    assert "demo" in body
    assert "净值曲线" in body
    assert "10bp" in body and "20bp" in body
    assert client.get("/api/health").json()["ok"] is True
    assert "main" in client.get("/api/result").json()


def test_api_momentum_payload(tmp_path):
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    client = _client(cfg)
    resp = client.get("/api/momentum")
    assert resp.headers["cache-control"] == "no-cache", "要能回源校验，no-store 会让 gzip 白做"
    data = resp.json()
    assert data["nav"], "应返回净值点位"
    assert data["nav"][0]["t"] > 1_000_000_000_000, "时间戳应为毫秒"
    assert [row["years"] for row in data["spans"]] == [1, 3, 5, 0]
    assert data["spans"][-1]["total"] is not None
    assert data["meta"]["name"] == "demo"
    assert isinstance(data["episodes"], list)
    assert isinstance(data["assets"], list)
    assert data["signal"]["bar_time"], "应带信号快照"


def test_api_momentum_signal_uses_latest_klines(tmp_path):
    """fetch 后未重跑回测时，页面信号仍按最新 K 线实时计算。"""
    from batrader.data.store import COLUMNS, atomic_write_csv

    cfg = _cfg(tmp_path)
    panel = _panel()
    run_and_save(cfg, panel)

    extra_idx = pd.date_range(panel.index[-1] + pd.Timedelta(hours=4), periods=8, freq="4h")
    full = panel.reindex(panel.index.append(extra_idx)).ffill()
    assert full.index[-1] == extra_idx[-1]
    for sym in panel.columns:
        close = full[sym].astype(float)
        df = pd.DataFrame({
            "candle_begin_time": full.index,
            "open": close.to_numpy(),
            "high": close.to_numpy(),
            "low": close.to_numpy(),
            "close": close.to_numpy(),
            "volume": 1.0,
        })[COLUMNS]
        atomic_write_csv(df, cfg.data.klines_path(sym))

    data = _client(cfg).get("/api/momentum").json()
    assert data["data_last"] == str(extra_idx[-1])
    assert data["signal"]["bar_time"] == str(extra_idx[-1])


def test_static_lightweight_charts_served(tmp_path):
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    resp = client.get("/static/vendor/lightweight-charts.standalone.production.js")
    assert resp.status_code == 200
    assert "LightweightCharts" in resp.text


def test_dashboard_without_result(tmp_path):
    cfg = _cfg(tmp_path)
    resp = _client(cfg).get("/")
    assert resp.status_code == 200
    assert "尚无回测结果" in resp.text


def test_dashboard_renders_live_state(tmp_path):
    from batrader.execution.state import PaperState, save_state

    cfg = _cfg(tmp_path)
    st = PaperState(cash=12.5, capital=10000.0, last_bar="2024-01-01 00:00:00")
    st.positions = {"BTCUSDT": 0.25}
    st.last_target = ["BTCUSDT"]
    st.pending_orders = [{
        "client_order_id": "bt1234567890", "symbol": "BTCUSDT", "side": "buy",
        "qty": 0.25, "status": "open", "attempts": 0,
    }]
    st.last_reconcile = {"pct": 0.3, "blocked": False, "ts": "2024-01-01T00:00:00"}
    save_state(cfg.data.state_dir / "live_state.json", st)

    body = _client(cfg).get("/").text
    assert "实盘账户" in body
    assert "bt1234567890" in body
    assert "待确认订单" in body
    assert "对账漂移" in body


def _trend_panel(n: int = 300) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=n, freq="4h")
    t = np.arange(n)
    a = 100 * np.exp(0.004 * t)
    b = 100 * np.exp(-0.004 * t)
    return pd.DataFrame({"BTCUSDT": a, "ETHUSDT": b}, index=idx)


def _seed_klines(cfg, panel: pd.DataFrame) -> None:
    from batrader.data.store import COLUMNS, atomic_write_csv

    for sym in panel.columns:
        close = panel[sym].astype(float)
        df = pd.DataFrame({
            "candle_begin_time": panel.index,
            "open": close.to_numpy(),
            "high": close.to_numpy(),
            "low": close.to_numpy(),
            "close": close.to_numpy(),
            "volume": 1.0,
        })[COLUMNS]
        atomic_write_csv(df, cfg.data.klines_path(sym))


def test_api_momentum_open_episode_has_prices(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    run_and_save(cfg, panel)

    data = _client(cfg).get("/api/momentum").json()
    opened = [e for e in data["episodes"] if e["open"]]
    assert opened, "趋势面板末根应仍持仓，应留有一个开放交易段"
    ep = opened[-1]
    entry_px = float(panel["BTCUSDT"].loc[pd.to_datetime(ep["entry_ms"], unit="ms")])
    mark_px = float(panel["BTCUSDT"].iloc[-1])
    assert ep["entry_price"] == pytest.approx(entry_px, rel=1e-9)
    assert ep["mark_price"] == pytest.approx(mark_px, rel=1e-9)
    assert ep["mark_time"] == data["data_last"]
    assert ep["return"] == pytest.approx(mark_px / entry_px - 1, rel=1e-6)

    closed = [e for e in data["episodes"] if not e["open"]]
    if closed:
        assert closed[0]["entry_price"] and closed[0]["exit_price"], "已平仓段也应有参考价"


def test_dashboard_shows_positions_detail(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    st = PaperState(cash=1000.0, capital=10000.0, last_bar=str(panel.index[-2]))
    st.positions = {"BTCUSDT": 0.5}
    st.avg_cost = {"BTCUSDT": float(panel["BTCUSDT"].iloc[-1]) * 0.8}
    save_state(cfg.data.state_dir / "paper_state.json", st)

    body = _client(cfg).get("/").text
    assert "持仓明细" in body
    assert "成本" in body and "现价" in body and "浮动盈亏" in body
    assert "25.00%" in body  # 最新价 / 成本价 - 1


def test_dashboard_positions_detail_tolerates_missing_cost(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    st = PaperState(cash=1000.0, capital=10000.0)
    st.positions = {"BTCUSDT": 0.1}
    save_state(cfg.data.state_dir / "paper_state.json", st)

    body = _client(cfg).get("/").text
    assert "持仓明细" in body
    assert "—" in body, "没有成本价时应显示占位而不是报错"


# ---------- 刷新按钮：补最新 bar + 重算回测（子进程，不给交易进程添负载） ----------

def _append_klines(cfg, panel: pd.DataFrame, extra: int = 2) -> pd.DatetimeIndex:
    """在已有 klines 后面追加几根已收盘 bar，模拟 fetch 之后数据比 result.json 新。"""
    from batrader.data.store import COLUMNS, atomic_write_csv

    idx = pd.date_range(panel.index[-1] + pd.Timedelta(hours=4), periods=extra, freq="4h")
    full = panel.reindex(panel.index.append(idx)).ffill()
    for sym in panel.columns:
        close = full[sym].astype(float)
        df = pd.DataFrame({
            "candle_begin_time": full.index,
            "open": close.to_numpy(), "high": close.to_numpy(),
            "low": close.to_numpy(), "close": close.to_numpy(), "volume": 1.0,
        })[COLUMNS]
        atomic_write_csv(df, cfg.data.klines_path(sym))
    return idx


def test_refresh_run_recomputes_nav_from_latest_klines(tmp_path, monkeypatch):
    import json

    from batrader.web import refresh

    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    run_and_save(cfg, panel)
    idx = _append_klines(cfg, panel, extra=2)

    monkeypatch.setattr(refresh, "fetch_recent", lambda *a, **k: {"BTCUSDT": {"ok": True}})
    assert refresh.run(cfg.path) == 0

    result = json.loads((cfg.data.backtest_dir / "result.json").read_text(encoding="utf-8"))
    assert result["main"]["last"] == str(idx[-1]), "净值应追平到最新已收盘 bar"
    lock = json.loads(refresh.lock_path(cfg).read_text(encoding="utf-8"))
    assert lock["status"] == "ok"
    assert lock["finished_at"]


def test_refresh_run_keeps_result_when_fetch_fails(tmp_path, monkeypatch):
    import json

    from batrader.web import refresh

    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    run_and_save(cfg, panel)
    idx = _append_klines(cfg, panel, extra=1)

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(refresh, "fetch_recent", boom)
    assert refresh.run(cfg.path) == 0, "补数失败也要用现有数据重算"

    result = json.loads((cfg.data.backtest_dir / "result.json").read_text(encoding="utf-8"))
    assert result["main"]["last"] == str(idx[-1])
    lock = json.loads(refresh.lock_path(cfg).read_text(encoding="utf-8"))
    assert lock["status"] == "ok" and "补数失败" in lock["fetch_error"]


def test_refresh_start_spawns_one_child_only(tmp_path, monkeypatch):
    from batrader.web import refresh

    cfg = _cfg(tmp_path)
    calls: list[list[str]] = []

    class FakeProc:
        pid = 424242

        def __init__(self, cmd, **kwargs):
            calls.append(list(cmd))

    monkeypatch.setattr(refresh.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(refresh, "_pid_alive", lambda pid: True)

    out = refresh.start(cfg)
    assert out["ok"] is True and out["pid"] == 424242
    assert calls[0][:3] == [refresh.sys.executable, "-m", "batrader.web.refresh"]
    assert str(cfg.path) in calls[0]

    again = refresh.start(cfg)
    assert again == {"ok": False, "reason": "already_running", "pid": 424242}
    assert len(calls) == 1, "重复点击不能堆第二个重算进程"


def test_refresh_status_reclaims_dead_or_stale_lock(tmp_path, monkeypatch):
    from batrader.web import refresh

    cfg = _cfg(tmp_path)
    refresh._write_lock(cfg, status="running", pid=999999, started_at=refresh._now())
    monkeypatch.setattr(refresh.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    assert refresh.status(cfg)["running"] is False

    calls: list[list[str]] = []

    class FakeProc:
        pid = 515151

        def __init__(self, cmd, **kwargs):
            calls.append(list(cmd))

    monkeypatch.setattr(refresh.subprocess, "Popen", FakeProc)
    assert refresh.start(cfg)["ok"] is True, "子进程已死的锁应被回收"

    old = datetime.now(timezone.utc).timestamp() - refresh.STALE_SECONDS - 10
    refresh._write_lock(cfg, status="running", pid=515151,
                        started_at=datetime.fromtimestamp(old, timezone.utc).isoformat(timespec="seconds"))
    monkeypatch.setattr(refresh, "_pid_alive", lambda pid: True)
    assert refresh.status(cfg)["running"] is False, "超过 STALE_SECONDS 视为卡死"


def test_api_momentum_reports_nav_lag(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    run_and_save(cfg, panel)

    data = _client(cfg).get("/api/momentum").json()
    assert data["meta"]["nav_lag_bars"] == 0

    idx = _append_klines(cfg, panel, extra=2)
    data = _client(cfg).get("/api/momentum").json()
    assert data["data_last"] == str(idx[-1])
    assert data["meta"]["nav_lag_bars"] == 2, "净值落后于数据的 bar 数要能被前端看到"


def test_dashboard_badge_warns_about_nav_lag(tmp_path):
    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    run_and_save(cfg, panel)
    body = _client(cfg).get("/").text
    assert "净值落后" not in body

    _append_klines(cfg, panel, extra=2)
    body = _client(cfg).get("/").text
    assert "净值落后 2 根 bar" in body


def test_dashboard_is_read_only_by_default(tmp_path):
    """看板默认不触发服务端取数：POST 直接 403，页面上也不该出现会失败的那个按钮。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    client = _client(cfg)

    resp = client.post("/api/refresh")
    assert resp.status_code == 403
    assert resp.json()["reason"] == "web_fetch_disabled"
    assert "batrader fetch" in resp.json()["hint"]

    body = client.get("/").text
    assert 'id="refresh"' not in body, "只读模式不该渲染刷新按钮"
    assert "点「刷新」" not in body, "提示语不能指挥用户去点一个不存在的按钮"
    assert "batrader fetch" in body


def test_refresh_button_and_post_only_when_allowed(tmp_path, monkeypatch):
    from batrader.web import refresh

    calls: list[list[str]] = []

    class FakeProc:
        pid = 707071

        def __init__(self, cmd, **kwargs):
            calls.append(list(cmd))

    monkeypatch.setattr(refresh.subprocess, "Popen", FakeProc)
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    client = _client(cfg, allow_fetch=True)

    assert 'id="refresh"' in client.get("/").text
    assert client.post("/api/refresh").status_code == 200
    assert len(calls) == 1, "打开开关后才允许起补数子进程"


def test_refresh_api_endpoints(tmp_path, monkeypatch):
    from batrader.web import refresh

    cfg = _cfg(tmp_path)

    class FakeProc:
        pid = 707070

        def __init__(self, cmd, **kwargs):
            pass

    monkeypatch.setattr(refresh.subprocess, "Popen", FakeProc)
    client = _client(cfg, allow_fetch=True)

    started = client.post("/api/refresh")
    assert started.status_code == 200
    assert started.json()["ok"] is True and started.json()["pid"] == 707070

    st = client.get("/api/refresh").json()
    assert st["status"] == "running" and st["pid"] == 707070


# ---------- 传输体积：gzip + ETag 复用，别把 500KB 净值天天重发 ----------

def test_momentum_is_gzipped_when_accepted(tmp_path):
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    client = _client(cfg)
    plain = client.get("/api/momentum", headers={"Accept-Encoding": "identity"})
    packed = client.get("/api/momentum", headers={"Accept-Encoding": "gzip"})
    assert packed.headers["content-encoding"] == "gzip"
    assert int(packed.headers["content-length"]) < len(plain.content)
    assert packed.json() == plain.json(), "解压后必须逐字段等价，压缩不能改数据"


def test_small_payloads_are_left_alone(tmp_path):
    """几十个字节的响应压了反而多花 CPU。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    resp = _client(cfg).get("/api/health", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in resp.headers


def test_momentum_revalidates_with_etag(tmp_path):
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    client = _client(cfg)
    first = client.get("/api/momentum", headers={"Accept-Encoding": "gzip"})
    assert first.headers["cache-control"] == "no-cache", "必须回源校验，但不该禁止复用"
    assert not first.headers["etag"].startswith("W/"), (
        "同一版本键的响应字节是确定的，用强 ETag：Chrome 对只有弱校验器的 no-cache 响应不入缓存")
    assert "last-modified" in first.headers
    assert first.headers["last-modified"].endswith(" GMT"), "HTTP 日期只认 GMT，+0000 会让浏览器不缓存"
    etag = first.headers["etag"]
    again = client.get("/api/momentum", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == etag
    assert client.get("/api/momentum", headers={
        "If-Modified-Since": first.headers["last-modified"]}).status_code == 304, "没有 ETag 时还能按时间校验"


def test_etag_follows_new_klines(tmp_path):
    """只 fetch 不重算时信号也会变：K 线必须进版本键。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    run_and_save(cfg, panel)
    client = _client(cfg)
    before = client.get("/api/momentum").headers["etag"]
    _append_klines(cfg, panel, extra=3)
    after = client.get("/api/momentum")
    assert after.headers["etag"] != before
    assert after.status_code == 200


def test_result_endpoint_revalidates_too(tmp_path):
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    client = _client(cfg)
    etag = client.get("/api/result").headers["etag"]
    assert client.get("/api/result", headers={"If-None-Match": etag}).status_code == 304


def test_page_stays_uncachable(tmp_path):
    """首页带「计算于 …」的挂钟时间，缓存了会显示假新鲜，只走 gzip。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    resp = _client(cfg).get("/")
    assert resp.headers["cache-control"] == "no-store"
    assert "etag" not in resp.headers


def test_episodes_carry_only_ms_timestamps(tmp_path):
    """entry/exit 的 ISO 串和 entry_ms/exit_ms 是同一件事，留一个，格式化交给前端。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    data = _client(cfg).get("/api/momentum").json()
    assert data["episodes"], "样本里应有交易段"
    for e in data["episodes"]:
        assert "entry" not in e and "exit" not in e
        assert isinstance(e["entry_ms"], int)
        assert e["exit_ms"] is None or isinstance(e["exit_ms"], int)


def test_audit_limit_is_clamped(tmp_path):
    """limit=100000 会把整段审计流水塞进响应；limit=0 更是全量倒出。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    cfg.logging.dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"ts": f"2026-12-08T00:{i % 60:02d}:00", "stage": "probe", "event": f"e{i}"})
             for i in range(600)]
    (cfg.logging.dir / "audit-20261208.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    client = _client(cfg)
    assert len(client.get("/api/audit?limit=100000").json()["events"]) == 500
    assert len(client.get("/api/audit?limit=0").json()["events"]) == 1, "0 要落到下限，不能全量倒出"
    assert len(client.get("/api/audit?limit=-5").json()["events"]) == 1
    assert len(client.get("/api/audit?limit=5").json()["events"]) == 5


def test_static_assets_revalidate_instead_of_refill(tmp_path):
    """196KB 的图表库没必要每次全量重发，但内容换了必须立刻生效，所以用 no-cache 而不是长 max-age。"""
    cfg = _cfg(tmp_path)
    client = _client(cfg)
    first = client.get("/static/vendor/lightweight-charts.standalone.production.js")
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-cache"
    again = client.get("/static/vendor/lightweight-charts.standalone.production.js",
                       headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304



# ---------- 信号重算：一次页面访问要过首页渲染 + /api/momentum 两遍，185ms 不该花两次 ----------

def _counting_momentum(monkeypatch):
    """数 compute_momentum 被调了几次——缓存有没有生效只能看调用次数，光比结果比不出来。"""
    calls = {"n": 0}
    real = appmod.compute_momentum

    def spy(panel, n):
        calls["n"] += 1
        return real(panel, n)

    monkeypatch.setattr(appmod, "compute_momentum", spy)
    return calls


def test_current_signal_is_not_recomputed_for_the_same_bar(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    panel = _panel()
    calls = _counting_momentum(monkeypatch)
    first = appmod.current_signal(cfg, panel)
    second = appmod.current_signal(cfg, panel)
    assert calls["n"] == 1, "最后一根 bar 没变就该复用信号"
    assert second == first


def test_signal_cache_follows_the_latest_bar(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    panel = _panel()
    calls = _counting_momentum(monkeypatch)
    appmod.current_signal(cfg, panel)
    appmod.current_signal(cfg, panel.iloc[:-1])
    assert calls["n"] == 2, "K 线短了一根，信号就是上一根 bar 的，不能用缓存"


def test_signal_cache_follows_strategy_params(tmp_path, monkeypatch):
    """改 n / 阈值 / 币种池都可能不落盘地重跑（--config 指向别处），键里必须带参数。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    calls = _counting_momentum(monkeypatch)
    appmod.current_signal(cfg, panel)
    appmod.current_signal(replace(cfg, strategy=replace(cfg.strategy, n=cfg.strategy.n + 1)), panel)
    assert calls["n"] == 2
    appmod.current_signal(
        replace(cfg, strategy=replace(cfg.strategy, universe=["BTCUSDT"])), panel)
    assert calls["n"] == 3


def test_cached_signal_is_a_fresh_copy_each_time(tmp_path):
    """首页渲染会往 rows 里塞 mom_pct/bar_pct 这些显示字段，缓存必须发副本。"""
    cfg = _cfg(tmp_path)
    panel = _panel()
    first = appmod.current_signal(cfg, panel)
    for row in first["rows"]:
        row["mom_pct"] = "污染"
    second = appmod.current_signal(cfg, panel)
    assert all("mom_pct" not in row for row in second["rows"])
    assert [row["symbol"] for row in second["rows"]] == [row["symbol"] for row in first["rows"]]


def test_dashboard_still_renders_after_the_cache_warms(tmp_path):
    """第二次渲染不能因为副本/缓存丢内容：动量行与目标持仓要在。"""
    cfg = _cfg(tmp_path)
    panel = _trend_panel()
    _seed_klines(cfg, panel)
    run_and_save(cfg, panel)
    client = _client(cfg)
    first = client.get("/").text
    second = client.get("/").text
    assert "动量" in second
    assert first.count("class=\"pill tgt\"") == second.count("class=\"pill tgt\"") or "目标" in second


def test_page_lets_the_browser_revalidate_momentum(tmp_path):
    """客户端 cache:'no-store' 会把服务端的 ETag/304 全部作废：117KB 每次导航全量重发。"""
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())          # 图表脚本整段在 {% if has_result %} 里，没数据渲染不出
    html = _client(cfg).get("/").text
    line = next(l for l in html.splitlines() if "fetch('api/momentum'" in l)
    assert "no-store" not in line, "这里要允许浏览器带 If-None-Match 回源校验"


def test_dashboard_survives_an_unreadable_account_state(tmp_path):
    """两份 state 都坏时交易进程该停，但看板要继续画净值，并把读不出账户的原因摊在脸上。

    静默显示「尚无账户」更糟：那会被读成账户真的空了。
    """
    cfg = _cfg(tmp_path)
    run_and_save(cfg, _panel())
    for name in ("paper_state.json", "live_state.json"):
        path = cfg.data.state_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"cash": 1, "posi', encoding="utf-8")
        path.with_name(name + ".bak").write_text("{坏", encoding="utf-8")

    page = _client(cfg).get("/").text
    assert "净值曲线" in page, "账户读不出不能连累净值曲线"
    assert page.count("都读不出账户状态") == 2, "纸面和实盘各报一条，指明是哪个文件"
