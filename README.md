# baTrader

Binance 现货动量轮动策略的自动化回测与执行系统（独立项目）。

策略：4h K 线，`px_ma` 动量 = `close / SMA(120) - 1`；只持动量排名第 1 的标的，
动量 > 5% 才开仓、动量 < 0% 或失去第 1 名即平仓；不满足条件时 100% 持 USDT。

## 快速开始

```bash
uv sync
uv run batrader doctor            # 检查配置/密钥/数据
uv run batrader fetch             # Vision 归档 + 公共 REST 补最新已收盘 bar
uv run batrader fetch --only-rest # 只补最新 bar（Vision 日包滞后时刷新看板用）
uv run batrader validate          # 完整性校验（网格、缺口、OHLC、时效）
uv run batrader backtest          # 跑 10bp/20bp 两档回测，落盘 data/backtest/
uv run batrader signal            # 打印最后一根已收盘 bar 的信号
uv run batrader serve             # http://127.0.0.1:8770/ 本地看板
```

## 本地看板

`uv run batrader serve`（默认 `http://127.0.0.1:8770/`）是本地看板；除 `/api/refresh`
外全部只读，布局参考 quantauto 动量页：

- **区间切换**：`1 年 / 3 年 / 5 年 / 全部`，按钮内直接显示该区间收益；切换后指标卡、
  净值图、年度收益同步重算。全部区间使用 bar 级回测指标，子区间用采样净值重算。
- **指标卡**：默认收起（`<details>`），摘要行给 CAGR / 回撤 / Sharpe；展开看区间收益、
  Calmar、交易段、胜率、平均持有等。
- **交互净值图**：lightweight-charts（`static/vendor/`，随仓库分发，不走 CDN）；
  10bp / 20bp 策略净值 + 四个币种（区间起点归一）同图，主图对数价格轴，十字光标浮层。
  切区间后从区间起点重新归一；顶部固定显示当前持仓（按最新收盘 bar 的权重）。
- **回撤附图**：图下方第二个 pane 固定 100px，画 10bp 净值回撤（线性轴、红色填充），
  与主图共享时间轴和十字光标。
- **币种显隐**：点击图例中的币种切换该曲线显示/隐藏，切区间后保持。
- **数据新鲜度**：页面与 `/api/momentum` 均 `Cache-Control: no-store`；页面顶部标注
  最新 K 线时间与回测生成时间，信号按最新已收盘 bar 实时计算（无需重跑回测）。
  Binance Vision 日包次日才发布，`fetch` 默认用公共 REST 补最新已收盘 bar；
  只接收 `closeTime < 交易所 serverTime` 的 bar；取不到 `/time` 时丢弃 REST 返回的
  最新一根（必为进行中），不退回本机钟，清单里 `rest_asof` 为 `null`、`clock=drop_last`。
- **刷新按钮 = 补数 + 重算回测**：净值曲线读的是 `data/backtest/result.json`，只有
  `batrader backtest` 会写它，所以光刷新页面曲线不会往前走。现在页面顶部会显示
  `净值落后 N 根 bar`（`meta.nav_lag_bars` = 本地最后一根 K 线 − 净值最后一根），
  点「刷新」触发 `POST /api/refresh`：`batrader/web/refresh.py` 起一个**独立子进程**
  跑 `fetch_recent` + `run_and_save`，前端每 900ms 轮询 `GET /api/refresh`，完成后 reload。
  重算不放进 serve 进程，是为了不吃 GIL / 事件循环，不去碰 `paper/live --loop` 那条交易路径；
  `data/state/refresh.json` 做锁（pid 已死或超过 900s 视为卡死可重开），重复点击只会等不会堆进程；
  所有落盘走 tmp + `os.replace`，交易进程永远读不到半截文件；补数失败也照样用现有数据重算，
  旧 `result.json` 不会被坏数据覆盖，结果记进审计 `signal/refresh_done`。
- **年度收益**：右侧年度条，点年份展开该年交易段（入场/出场/标的/持有/收益）。
- **保留**：当前信号（动量排行条 + 目标仓位）、纸面账户、实盘账户（待确认订单、
  对账漂移）、数据健康与审计流水。

数据接口：`GET /api/momentum` 返回 `meta / spans / nav / nav_stress / assets / episodes / signal / data_last`，
时间戳统一为 UTC 毫秒，前端按区间切片。`signal` 按最新收盘 bar 实时计算，`data_last`
是本地 K 线最后一根的时间，`meta.nav_lag_bars` 是净值快照的落后根数。
`POST /api/refresh` 起子进程补数并重算，`GET /api/refresh` 返回锁状态（`running / status / last / bars`）。
图表库为 vendor 静态文件，`/static/vendor/...`。

非 debug 模式改模板需重启 `serve` 才生效。

## 纸面执行（L2）

```bash
uv run batrader paper --once        # 首次初始化：从最新一根 bar 开始，处理一次
uv run batrader paper --loop        # 常驻轮询（默认 300s；step 幂等，重复轮询不会重复成交）
                                    # 唤醒对齐收盘边界后 20s，缩短成交延迟
uv run batrader paper --replay      # 重置并从第一根 bar 全量回放，用于与回测对拍
uv run batrader state               # 查看纸面账户 JSON
uv run batrader kill --reason why   # 停机开关：只拒新交易，不改现有持仓
uv run batrader resume              # 解除停机
```

安全语义：

- **幂等**：状态里记录 `last_bar`，同一条 bar 只处理一次；进程崩溃后重启只补未处理的 bar。
- **补处理上限**：单次最多处理 `catchup_limit` 根，避免长时间停机后一次性刷出大量历史单。
- **停机开关**：`data/state/KILL` 存在时 `step` 直接跳过并写审计（`kill_switch:<reason>`）。
- **数据时效**：末根超过 `max_staleness_hours` 拒绝交易（`stale_data`）；全量回放显式绕过。
- **对账**：每个 step 结束核对 `cash/positions/equity` 与内存撮合器一致，写 `reconcile/ok|drift`。
- **WAL**：每笔成交先写 `data/state/journal.jsonl`（含 `order_id`、`ts`、信号 bar/收盘价、滑点、调仓前后权益），再落状态快照。
- **权益流水**：每处理一根 bar 追加 `data/state/equity.jsonl`（纸面）/ `equity-live*.jsonl`（实盘），不删档，避免 `equity_curve` 5000 点上限丢失长期曲线。
- **心跳**：`data/state/heartbeat.json` 记录调度轮次与状态，页面可见。

纸面撮合按成交额逐笔收费，与回测的 `Σ|Δw|` 口径存在二阶差异；
真实数据 6.2 年全量回放与 10bp 回测终值相差约 +0.03%（5,784,956 vs 5,783,113，初始 10,000），
属于费用扣减顺序差异，不是策略逻辑差异。

## 测试

```bash
uv run pytest                                            # 默认套件，不访问网络
BATRADER_NETWORK=1 uv run pytest tests/test_network.py   # 真实公共行情集成测试（只读、不下单）
```

## 实盘执行（L3）

```bash
uv run batrader live --dry-run        # 不连账户：ccxt 公共行情 + 纸面撮合，验证链路
uv run batrader live --reconcile      # 只对账，打印交易所权益/持仓与本地状态漂移
uv run batrader live --sync           # 采纳交易所余额到本地状态（人工核对后使用）
uv run batrader live --once           # 对 testnet（默认）执行一次
uv run batrader live --loop           # 常驻轮询，step 幂等
uv run batrader live-state            # 查看实盘本地状态 JSON
```

安全语义：

- **默认 testnet**：`execution.testnet = true`。主网必须显式 `--mainnet` 且设置
  `BATRADER_ALLOW_MAINNET=1`，否则拒绝启动。
- **密钥分离**：`config/secrets.toml` 不入库；缺密钥时非 dry-run 直接报配置错误。
- **只交易最近一根已收盘 bar**：未收盘 bar 丢弃；停机错过多个 bar 时只处理最新一根
  （`live_skip_bars` 审计），不补历史信号。
- **收盘判定用 drop-last**：交易所一次最多只多返回一根「进行中」的末行，实盘抓取无条件
  丢弃最新一行，剩下最后一根必为已收盘 bar（`drop_last` 审计）。不依赖任何时钟，钟差/重试
  延迟只退化为最多晚一根，不会把未收盘 bar 当收盘。合并本地 CSV 时若 API 少返回当前行，
  本地已收盘 bar 会补回，不丢数据。直连 REST 的 `fetch` 仍优先用 `closeTime < serverTime`
  精确过滤，`/time` 失败时同样退化为 drop-last。
- **边界后唤醒**：调度器把下一次唤醒压到收盘边界后 20s（同时不超过 `poll_seconds`），
  只用于缩短成交延迟；正确性由 drop-last 保证。
- **幂等下单**：`clientOrderId = bt + sha1(bar|symbol|side)[:24]`；重试/重启先按
  clientOrderId 查回已有订单，不重复下单。
- **成交确认与部分成交**：市价单轮询至 `closed` 或 `live_order_timeout_seconds`；
  未确认订单写入状态 `pending_orders`，`last_bar` 不推进，下一轮按 clientOrderId 恢复。
  页面会提示待确认订单，禁止手工重复下单。
- **交易规则取整**：按交易所 `stepSize / minQty / minNotional` 向下取整，过小调仓跳过
  （`min_qty / min_notional / dust` 审计），买入预留 `live_fee_buffer`。
- **启动/每轮对账**：交易所余额与本地 `cash/positions/equity` 逐项比对；权益或持仓漂移
  超过 `live_reconcile_tolerance_pct`（默认 1%）即拦截交易（`reconcile_drift`），
  需人工核对后用 `live --sync` 采纳。
- **数据时效**：实盘行情走 ccxt，最后收盘 bar 超过 `live_max_staleness_hours`（9h）
  拒绝交易。
- **公共行情域**：只读行情默认走官方 `https://data-api.binance.vision`（免密钥、
  不受 api.binance.com 地区限制），ccxt 只加载 spot 市场；可用 `execution.data_api_base`
  覆盖或置空回退默认域。带密钥的交易客户端仍走 testnet/主网交易域。
- **故障降级**：行情/余额失败写审计并跳过；下单异常记 `unknown` 订单，下轮查回，
  绝不盲目重发。

## 当前边界（L3）

- 数据层仍以 Binance Vision 归档为历史来源；实盘仅用 ccxt 公共行情补齐最近
  `max(400, n×3)` 根 bar，并与本地 CSV 合并（交易所数据优先）。
- 纸面执行仍是 bar 回放，不是逐笔撮合；实盘市价单的实际滑点只能事后对账。
- 实盘状态与纸面状态分文件：`data/state/live_state.json` 与 `paper_state.json`，
  dry-run 再用 `live_state.dryrun.json`，互不覆盖。
- 未接入：止损/风控覆盖层、多账户、订单簿/限价单、Web 手动下单。
- 与 bigA 的卡片口径不同：卡片是 OKX 5m 重采样，本项目是 Binance 4h。
  量级与行为应一致（10bp：约 578× / CAGR 180% / MDD −59% / OOS 2.9×），
  但不应逐位对比。

数据全部落为 CSV：原始归档在 `data/raw/`，合并后的 K 线在 `data/klines/`，
每个标的配一份 `data/manifests/*.json`（行数、首末时间、sha256、缺口）。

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
  execution/state.py        执行账户状态 + 原子快照 + journal + pending 订单
  execution/broker.py       纸面撮合（费用/滑点/最小成交额）
  execution/engine.py       纸面幂等 step、回放、停机与陈旧数据保护、对账
  execution/exchange.py     ccxt 适配、交易规则取整、幂等下单与成交确认
  execution/live.py         实盘引擎：最近收盘 bar、部分成交恢复、余额对账与漂移拦截
  execution/scheduler.py    轮询调度与心跳
  web/app.py + templates/   本地看板（标准页 + /api/momentum 数据接口）
  web/static/vendor/        lightweight-charts 静态分发
  cli.py                    命令行入口
tests/                      pytest（信号/回测/校验/解析/页面）
```

## 审计

每个环节都写 JSONL（`logs/audit-YYYYMMDD.jsonl`，含 `run_id` 与递增 `seq`）：
`fetch`（start/progress/done）、`clean`（merged）、`validate`（result）、
`signal`（panel_ready/backtest_done/snapshot/bar_decision/**bar_snapshot**）、
`order`（**submitted**/fill/pending/pending_unresolved/recovered_fill/rejected/skip/unknown）、
`reconcile`（ok/drift/state_ok/sync）、`execution`（bootstrap/skip/reset/catchup_trim/live_skip_bars）、
`exchange`（client_ready/order_created/order_settled/order_timeout/order_retry/retry/panel_error）、
`scheduler`（start/tick/stop/error）。
`bar_snapshot` 每根已处理 bar 都写，含全标的动量、排名、权重、目标与开平阈值，用于盘后复盘。
应用日志在 `logs/batrader.log`（滚动 5×5MB）。
成交流水另有 `data/state/journal.jsonl`（纸面）/ `live_journal*.jsonl`（实盘），
字段含 `clientOrderId`、成交价、费用、信号收盘价、滑点 bps、调仓前后权益。

## 密钥

`config/secrets.toml`（不入库，建议 `chmod 600`）：

```toml
[binance]
api_key = "..."
secret = "..."
```

L1 回测与 L2 纸面不需要密钥；L3 实盘（含 testnet）才读取。当前默认 `mode = "paper"`。

## 路线

- **L2（已完成）**：纸面执行器 + 4h 调度 + 状态机 + 幂等 + 对账 + kill switch。
- **L3（已完成）**：ccxt 实盘适配、交易规则取整、重试与幂等 clientOrderId、
  部分成交恢复、余额对账与漂移拦截、testnet 默认与主网显式确认、dry-run 演练。
- **后续**：实盘告警（Telegram/邮件）、订单簿/限价单、独立风控覆盖层、长跑对账报表。
