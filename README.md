# baTrader

Binance 现货动量轮动策略的自动化回测与执行系统（独立项目）。

策略：4h K 线，`px_ma` 动量 = `close / SMA(120) - 1`；只持动量排名第 1 的标的，
动量 > 5% 才开仓、动量 < 0% 或失去第 1 名即平仓；不满足条件时 100% 持 USDT。

## 快速开始

```bash
uv sync
uv run batrader doctor            # 检查配置/密钥/数据
uv run batrader fetch             # 从 Binance Vision 下载并增量合并 4h K 线
uv run batrader validate          # 完整性校验（网格、缺口、OHLC、时效）
uv run batrader backtest          # 跑 10bp/20bp 两档回测，落盘 data/backtest/
uv run batrader signal            # 打印最后一根已收盘 bar 的信号
uv run batrader serve             # http://127.0.0.1:8770/ 本地看板
```

数据全部落为 CSV：原始归档在 `data/raw/`，合并后的 K 线在 `data/klines/`，
每个标的配一份 `data/manifests/*.json`（行数、首末时间、sha256、缺口）。

## 当前边界（L1）

- 只做历史数据 + 回测 + 只读看板；**不发出任何真实订单**。
- 数据源为 Binance Vision 归档（免密钥）。日包次日发布，因此最后一根通常滞后
  1 天以内；`max_staleness_hours = 30` 是与之匹配的阈值。L2 接入 ccxt 实时行情后收紧。
- 与 bigA 的卡片口径不同：卡片是 OKX 5m 重采样，本项目是 Binance 4h。
  量级与行为应一致（10bp：约 578× / CAGR 180% / MDD −59% / OOS 2.9×），
  但不应逐位对比。

## 目录

```
config/strategy.toml        策略/数据/执行/Web 配置
config/secrets.example.toml 密钥模板（复制为 secrets.toml，已 gitignore）
src/batrader/
  config.py                 配置与密钥加载
  logging_setup.py          滚动日志 + JSONL 审计流水
  data/vision.py            Binance Vision 下载与解析
  data/store.py             CSV 原子写、清单、sha256
  data/validate.py          完整性校验
  data/pipeline.py          抓取→合并→清单→校验→价格面板
  strategy/momentum.py      动量、排名、滞回状态机
  strategy/backtest.py      回测引擎与指标
  web/app.py + templates/   本地看板
  cli.py                    命令行入口
tests/                      pytest（信号/回测/校验/解析/页面）
```

## 审计

每个环节都写 JSONL（`logs/audit-YYYYMMDD.jsonl`，含 `run_id` 与递增 `seq`）：
`fetch`（start/progress/done）、`clean`（merged）、`validate`（result）、
`signal`（panel_ready/backtest_done/snapshot）、后续 L2 的 `order/fill/reconcile`。
应用日志在 `logs/batrader.log`（滚动 5×5MB）。

## 密钥

`config/secrets.toml`（不入库，建议 `chmod 600`）：

```toml
[binance]
api_key = "..."
secret = "..."
```

L1 回测不需要密钥。实盘相关改动在 L2/L3 才启用，当前默认 `mode = "paper"`。

## 路线

- **L2**：纸面执行器 + 4h 调度 + 状态机 + 幂等 + 对账 + kill switch。
- **L3**：实盘 Binance 执行硬化（ccxt、交易对精度、重试、部分成交、余额校验、
  启动对账、testnet 演练）。
