"""配置加载：策略参数、数据路径、执行参数与密钥分离。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

DEFAULT_CONFIG = ROOT / "config" / "strategy.toml"
DEFAULT_SECRETS = ROOT / "config" / "secrets.toml"


class ConfigError(RuntimeError):
    """配置缺失或非法。"""


@dataclass(frozen=True)
class StrategyConfig:
    name: str
    universe: list[str]
    interval: str
    momentum: str
    n: int
    entry: float
    exit: float
    top_k: int
    cost_bps: float
    cost_bps_stress: float
    start: str
    oos_start: str

    def __post_init__(self) -> None:
        if not self.universe:
            raise ConfigError("strategy.universe 不能为空")
        if self.momentum not in ("px_ma",):
            raise ConfigError(f"暂不支持的动量口径: {self.momentum}")
        if self.n <= 0:
            raise ConfigError("strategy.n 必须为正整数")
        if self.top_k <= 0:
            raise ConfigError("strategy.top_k 必须为正整数")
        if self.top_k > len(self.universe):
            raise ConfigError("strategy.top_k 不能大于标的数量")


@dataclass(frozen=True)
class DataConfig:
    root: Path
    source: str
    vision_base: str
    raw_dir: Path
    klines_dir: Path
    manifest_dir: Path
    backtest_dir: Path
    state_dir: Path
    max_gap_multiplier: float
    max_staleness_hours: float

    def klines_path(self, symbol: str) -> Path:
        return self.klines_dir / f"{symbol}.csv"

    def manifest_path(self, symbol: str) -> Path:
        return self.manifest_dir / f"{symbol}.json"


@dataclass(frozen=True)
class ExecutionConfig:
    mode: str
    testnet: bool
    proxy: str
    quote_currency: str
    paper_capital: float
    max_slippage_bps: int
    order_type: str
    paper_fee_bps: float = 10.0
    paper_slippage_bps: float = 0.0
    catchup_limit: int = 2000
    poll_seconds: int = 300
    live_max_staleness_hours: float = 9.0
    # 边界后交易所行情未必立刻出齐：短睡重试，避免晚发布几秒就丢掉一整轮
    live_freshness_retry_seconds: int = 30
    live_freshness_retries: int = 3
    live_order_timeout_seconds: int = 45
    live_order_poll_seconds: float = 2.0
    live_max_retries: int = 3
    live_reconcile_tolerance_pct: float = 1.0
    live_min_rebalance_notional: float = 5.0
    live_fee_buffer: float = 0.002
    # 待确认订单的宽限上限：从 bar 收盘算起，超过仍未查清就放弃并跳过该 bar，
    # 否则一笔查不回来的单会把引擎永久卡住
    live_pending_timeout_seconds: float = 900.0
    live_max_clock_skew_seconds: float = 5.0
    data_api_base: str = "https://data-api.binance.vision"
    # 缺密钥时默认只关交易、照常拉行情；true 则坚持拒绝启动（老部署的显式保险）
    require_keys: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("paper", "live"):
            raise ConfigError(f"execution.mode 只能是 paper/live，当前 {self.mode}")
        if self.live_order_timeout_seconds <= 0 or self.live_order_poll_seconds <= 0:
            raise ConfigError("execution.live_order_timeout_seconds / live_order_poll_seconds 必须为正")
        if self.live_max_retries < 1:
            raise ConfigError("execution.live_max_retries 至少为 1")
        if self.live_freshness_retry_seconds < 0 or self.live_freshness_retries < 0:
            raise ConfigError("execution.live_freshness_retry_seconds / live_freshness_retries 不能为负")
        if self.live_max_clock_skew_seconds <= 0:
            raise ConfigError("execution.live_max_clock_skew_seconds 必须为正")
        if not 0 <= self.live_fee_buffer < 0.05:
            raise ConfigError("execution.live_fee_buffer 应在 [0, 0.05) 内")
        if self.live_pending_timeout_seconds <= 0:
            raise ConfigError("execution.live_pending_timeout_seconds 必须为正")


@dataclass(frozen=True)
class WebConfig:
    host: str
    port: int
    allow_fetch: bool = False
    auth_enabled: bool = True
    auth_user: str = ""
    auth_max_failures: int = 3
    auth_lock_seconds: int = 3600
    auth_session_days: int = 30
    # tls = "auto" 时缺证书会自动自签；"off" 只在回环地址下允许
    tls: str = "auto"
    tls_dir: Path | None = None
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = None
    tls_hostnames: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.tls not in ("auto", "off", "manual"):
            raise ConfigError(f"web.tls 只能是 auto/off/manual，当前 {self.tls}")
        if self.auth_max_failures < 1:
            raise ConfigError("web.auth.max_failures 至少为 1")
        if self.auth_lock_seconds < 1:
            raise ConfigError("web.auth.lock_seconds 必须为正")
        if self.auth_session_days < 1:
            raise ConfigError("web.auth.session_days 必须为正")


@dataclass(frozen=True)
class LoggingConfig:
    dir: Path
    level: str


@dataclass(frozen=True)
class AppConfig:
    root: Path
    path: Path
    strategy: StrategyConfig
    data: DataConfig
    execution: ExecutionConfig
    web: WebConfig
    logging: LoggingConfig


def _pick(section: dict, key: str, default=None):
    if key in section:
        return section[key]
    if default is not None:
        return default
    raise ConfigError(f"缺少配置项: {key}")


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path) if path else DEFAULT_CONFIG
    if not cfg_path.exists():
        raise ConfigError(f"配置文件不存在: {cfg_path}")
    root = cfg_path.resolve().parents[1]
    with cfg_path.open("rb") as fh:
        raw = tomllib.load(fh)

    st = raw.get("strategy", {})
    dc = raw.get("data", {})
    ex = raw.get("execution", {})
    wb = raw.get("web", {})
    lg = raw.get("logging", {})

    data = DataConfig(
        root=root,
        source=dc.get("source", "vision"),
        vision_base=dc.get("vision_base", "https://data.binance.vision"),
        raw_dir=root / dc.get("raw_dir", "data/raw"),
        klines_dir=root / dc.get("klines_dir", "data/klines"),
        manifest_dir=root / dc.get("manifest_dir", "data/manifests"),
        backtest_dir=root / dc.get("backtest_dir", "data/backtest"),
        state_dir=root / dc.get("state_dir", "data/state"),
        max_gap_multiplier=float(dc.get("max_gap_multiplier", 1.5)),
        max_staleness_hours=float(dc.get("max_staleness_hours", 9)),
    )

    return AppConfig(
        root=root,
        path=cfg_path,
        strategy=StrategyConfig(
            name=st.get("name", "top1_pxma120"),
            universe=list(st.get("universe", ["BTCUSDT"])),
            interval=st.get("interval", "6h"),
            momentum=st.get("momentum", "px_ma"),
            n=int(st.get("n", 120)),
            entry=float(st.get("entry", 0.05)),
            exit=float(st.get("exit", 0.0)),
            top_k=int(st.get("top_k", 1)),
            cost_bps=float(st.get("cost_bps", 10.0)),
            cost_bps_stress=float(st.get("cost_bps_stress", 20.0)),
            start=st.get("start", "2020-10-01"),
            oos_start=st.get("oos_start", "2024-01-01"),
        ),
        data=data,
        execution=ExecutionConfig(
            mode=ex.get("mode", "paper"),
            testnet=bool(ex.get("testnet", True)),
            proxy=ex.get("proxy", ""),
            quote_currency=ex.get("quote_currency", "USDT"),
            paper_capital=float(ex.get("paper_capital", 10000.0)),
            max_slippage_bps=int(ex.get("max_slippage_bps", 30)),
            order_type=ex.get("order_type", "market"),
            paper_fee_bps=float(ex.get("paper_fee_bps", 10.0)),
            paper_slippage_bps=float(ex.get("paper_slippage_bps", 0.0)),
            catchup_limit=int(ex.get("catchup_limit", 2000)),
            poll_seconds=int(ex.get("poll_seconds", 300)),
            live_max_staleness_hours=float(ex.get("live_max_staleness_hours", 9.0)),
            live_freshness_retry_seconds=int(ex.get("live_freshness_retry_seconds", 30)),
            live_freshness_retries=int(ex.get("live_freshness_retries", 3)),
            live_order_timeout_seconds=int(ex.get("live_order_timeout_seconds", 45)),
            live_order_poll_seconds=float(ex.get("live_order_poll_seconds", 2.0)),
            live_max_retries=int(ex.get("live_max_retries", 3)),
            live_reconcile_tolerance_pct=float(ex.get("live_reconcile_tolerance_pct", 1.0)),
            live_min_rebalance_notional=float(ex.get("live_min_rebalance_notional", 5.0)),
            live_fee_buffer=float(ex.get("live_fee_buffer", 0.002)),
            live_max_clock_skew_seconds=float(ex.get("live_max_clock_skew_seconds", 5.0)),
            data_api_base=ex.get("data_api_base", "https://data-api.binance.vision"),
            require_keys=bool(ex.get("require_keys", False)),
        ),
        web=WebConfig(
            host=wb.get("host", "127.0.0.1"),
            port=int(wb.get("port", 8770)),
            allow_fetch=bool(wb.get("allow_fetch", False)),
            auth_enabled=bool(wb.get("auth", {}).get("enabled", True)),
            auth_user=str(wb.get("auth", {}).get("user", "") or ""),
            auth_max_failures=int(wb.get("auth", {}).get("max_failures", 3)),
            auth_lock_seconds=int(wb.get("auth", {}).get("lock_seconds", 3600)),
            auth_session_days=int(wb.get("auth", {}).get("session_days", 30)),
            tls=str(wb.get("tls", "auto")).lower(),
            tls_dir=root / wb.get("tls_dir", "certs"),
            tls_certfile=root / wb["tls_certfile"] if wb.get("tls_certfile") else None,
            tls_keyfile=root / wb["tls_keyfile"] if wb.get("tls_keyfile") else None,
            tls_hostnames=tuple(wb.get("tls_hostnames", []) or ()),
        ),
        logging=LoggingConfig(dir=root / lg.get("dir", "logs"), level=lg.get("level", "INFO")),
    )


def load_secrets(path: str | Path | None = None) -> dict:
    """读取密钥文件；缺失时返回空配置（L1 回测不需要密钥）。"""
    p = Path(path) if path else DEFAULT_SECRETS
    if not p.exists():
        return {}
    with p.open("rb") as fh:
        return tomllib.load(fh)


def has_binance_credentials(secrets: dict) -> bool:
    b = secrets.get("binance", {})
    key = str(b.get("api_key", "")).strip()
    secret = str(b.get("secret", "")).strip()
    return bool(key and secret and key != "REPLACE_ME" and secret != "REPLACE_ME")
