# baTrader

Binance 现货动量轮动策略的自动化回测与执行系统（独立项目）。

策略：BTC/ETH/SOL 三币种 6h K 线，`px_ma` 动量 = `close / SMA(150) - 1`；只持动量排名第 1 的标的，
动量 > 8% 才开仓、动量 < 5% 或失去第 1 名即平仓；不满足条件时 100% 持 USDT。

## 快速开始

```bash
uv sync
uv run batrader doctor            # 检查配置/密钥/数据
uv run batrader fetch             # Vision 归档 + 公共 REST 补最新已收盘 bar
uv run batrader fetch --only-rest # 只补最新 bar（Vision 日包滞后时刷新看板用）
uv run batrader validate          # 完整性校验（网格、缺口、OHLC、时效）
uv run batrader backtest          # 跑 10bp/20bp 两档回测，落盘 data/backtest/
uv run batrader build             # 手动合成一次：合并 live 交接的原始行情并重算页面产物
uv run batrader signal            # 打印最后一根已收盘 bar 的信号
uv run batrader web-passwd        # 生成看板口令哈希（首次 serve 前跑一次）
uv run batrader web-cert          # 签发/查看看板自签证书（非回环监听时 serve 会自动签）
uv run batrader serve             # http://127.0.0.1:8770/ 本地看板，需 Basic 登录
pm2 start ecosystem.config.cjs     # 常驻：一行同时起看板与实盘循环（见「常驻部署」）
uv run batrader mail --check      # 投递模式（真发/演练）、邮箱配置与队列积压（不联网）
uv run batrader account           # 账户体检（只读，异常发邮件；配了密钥再跑，可进 cron）
```

## 本地看板

`uv run batrader serve`（默认 `http://127.0.0.1:8770/`）是本地看板。看板**默认只读且需要登录**：
只返回已落盘的 `result.json` / K 线，不触发服务端取数；除 `/static/` 外每个请求都要过 HTTP Basic。
布局参考 quantauto 动量页：

- **区间切换**：`1 年 / 3 年 / 5 年 / 全部`，按钮内直接显示该区间收益；切换后指标卡、
  净值图、年度收益同步重算。全部区间使用 bar 级回测指标，子区间用采样净值重算。
- **指标卡**：默认收起（`<details>`），摘要行给 CAGR / 回撤 / Sharpe；展开看区间收益、
  Calmar、交易段、胜率、平均持有等。
- **交互净值图**：lightweight-charts（`static/vendor/`，随仓库分发，不走 CDN）；
  10bp / 20bp 策略净值 + 策略币种（区间起点归一）同图，主图对数价格轴，十字光标浮层。
  切区间后从区间起点重新归一；顶部固定显示当前持仓（按最新收盘 bar 的权重）。
- **回撤附图**：图下方第二个 pane 固定 100px，画 10bp 净值回撤（线性轴、红色填充），
  与主图共享时间轴和十字光标。
- **币种显隐**：点击图例中的币种切换该曲线显示/隐藏，切区间后保持。
- **数据新鲜度**：页面与 `/api/momentum` 均 `Cache-Control: no-store`；页面顶部标注
  最新 K 线时间与回测生成时间，信号按最新已收盘 bar 实时计算（无需重跑回测）。
  Binance Vision 日包次日才发布，`fetch` 默认用公共 REST 补最新已收盘 bar；
  只接收 `closeTime < 交易所 serverTime` 的 bar；取不到 `/time` 时丢弃 REST 返回的
  最新一根（必为进行中），不退回本机钟，清单里 `rest_asof` 为 `null`、`clock=drop_last`。
- **刷新按钮 = 只重算，不取数（默认关闭）**：净值曲线读的是 `data/backtest/result.json`，只有
  `batrader backtest` / live 的异步合成会写它，所以光刷新页面曲线不会往前走。页面顶部显示
  `净值落后 N 根 bar`（`meta.nav_lag_bars` = 本地最后一根 K 线 − 净值最后一根）。
  默认 `[web] allow_fetch = false`：按钮位置渲染成「只读看板」，`POST /api/refresh` 直接 403
  （`reason = web_fetch_disabled`），既不读锁也不起子进程——看板被公网访问时不能成为取数入口。
  置 true 后点「刷新」触发 `batrader/web/refresh.py` 起一个**独立子进程**：有 live 交接就先合并
  再校验回测，没有交接就直接从已合并的 CSV 重算，**绝不连交易所**——取数始终只归 live 一个进程。
  前端每 900ms 轮询 `GET /api/refresh`，完成后 reload。重算不放进 serve 进程，是为了不吃
  GIL / 事件循环，不去碰 `paper/live --loop` 那条交易路径；`data/state/refresh.json` 做锁
  （pid 已死或超过 900s 视为卡死可重开），重复点击只会等不会堆进程；所有落盘走 tmp +
  `os.replace`，交易进程永远读不到半截文件；坏交接只落错误状态，旧 `result.json` 不会被覆盖，
  结果记进审计 `signal/refresh_done`。
- **年度收益**：右侧年度条，点年份展开该年交易段（入场/出场/标的/持有/收益）。
- **保留**：当前信号（动量排行条 + 目标仓位）、纸面账户、实盘账户（待确认订单、
  对账漂移）、数据健康与审计流水。

### 纯前端回测

看板内置「纯前端回测」卡片：不回传后端计算，浏览器本地完成选币种、周期、N、开/平仓阈值、
Top K 的全量回测（10bp / 20bp 双口径），默认载入当前 `config/strategy.toml` 策略，下拉另附
五个预设参数（6h 150/5/3、6h 150/10/5、1d 40/8/0、1d 40/8/-1、1d 40/5/3），改任意字段自动切「自定义」。

- **拉取体积**：`GET /api/backtest-data?interval=` 返回 BTRD v1 二进制（小端头 + 标的 ASCII 名 +
uint32 UTC 秒时间轴 + 按标的 float64 收盘价列，8 字节对齐，缺失 NaN）：6h 全量 9,065 根 3 标的
约 254KB，12h 约 127KB，1d 约 64KB；12h / 1d 由 6h 归档按 UTC 桶无损聚合（桶内最后一根收盘）。
  `GZipMiddleware` 压缩后更小，响应头带 `X-Backtest-Rows` / `X-Backtest-Interval-Ms`。
- **缓存与校验**：强 ETag（CSV 文件 mtime+size+interval 派生）+ `Cache-Control: no-cache` +
  `Last-Modified`，支持 `If-None-Match` / `If-Modified-Since` → 304 空响应。前端按 内存 →
  IndexedDB（`batrader-backtest/series`，存原始 BTRD buffer/ETag/字节数/行数）→ 网络 顺序取数，
  缓存命中即刻本地回测并后台用 `If-None-Match` 校验：304 标记「已校验 304」，200 更新缓存并静默
  重算；同时按 `interval|etag|币种|起点` 缓存构建好的价格面板（LRU 32），切参数毫秒级重算。
- **引擎**：`static/backtest.js` 纯 JS（Float64Array + Kahan 滑窗 SMA/动量 + 逐行滞回 +
  O(rows) 收益/换手/回撤/年度/样本外指标 + canvas 对数净值图），与 Python 回测口径一致。
- **形式化验收**：`scripts/verify_web_backtest.py`（可加 `--config` / `--out`）用 Node 执行真实 JS 引擎，
  按当前默认 + 五个预设 × 双成本 + 单/双币 + top_k + N + 6h/12h/1d 共 19 组合逐 bar 对拍：
  权重 float64 字节完全相等、净值最大相对误差 0、指标最大相对误差 ~1e-13、年度误差 0；
  结果落 `data/backtest/frontend_verify.json`，`tests/test_web_backtest.py` 在 pytest 中复跑合成数据对拍
  并校验 BTRD 布局、12h/1d 聚合、ETag/304/gzip、预设与页面注入。

```bash
uv run python scripts/verify_web_backtest.py --out data/backtest/frontend_verify.json
```

### 登录与锁定

用户名在 `config/strategy.toml` 的 `[web.auth] user`，口令只以 scrypt 哈希存在
`config/secrets.toml` 的 `[web] password_hash`（该文件已 gitignore，权限 600）。首次启动前跑：

```bash
uv run batrader web-passwd        # 交互输入两次口令，把打印的整行粘进 config/secrets.toml
```

没有哈希时 `serve` 直接拒绝启动，本地调试可用 `[web.auth] enabled = false` 关掉认证。
行为约定：缺凭据 → `401 + WWW-Authenticate`；连续错 `max_failures`（默认 3）次 → 锁定
`lock_seconds`（默认 3600s），期间即使口令正确也 401，且不再回 `WWW-Authenticate`（免得浏览器反复弹框），
只给 `Retry-After`。计数写 `data/state/web_auth.json`（0600），所以 `pm2 restart`、误杀进程都清不掉锁定；
忘记口令时重跑 `web-passwd` 覆盖哈希，删掉该文件即可解锁。用户名不存在同样计数并跑一次 scrypt，
避免用计时差枚举用户名。scrypt 质询走线程池，不钉事件循环。

### HTTPS 与证书信任

`[web] tls` 三档（`batrader web-cert` 签发/查看，只打印路径、到期与 SAN，绝不打印私钥）：

- `auto`（默认）：**非回环监听**时启用 HTTPS，证书缺失或剩余有效期不足 30 天自动补签
  （ECDSA P-256、SHA-256、有效期 ≤825 天，SAN = 配置域名 + 绑定地址 + `localhost` + 回环 + 主机名）。
  只监听 `127.0.0.1` 时保持 `http://`——回环流量不出网卡，自签只会换来浏览器一次告警。
- `off`：只在回环监听时被接受；`host = "0.0.0.0"`/局域网 IP 配 `off` 直接拒绝启动，
  免得 Basic 口令和整页数据裸奔上网。
- `manual`：证书由外部（真 CA 或反向代理）提供，`tls_certfile` / `tls_keyfile` 必须已存在，
  这里只校验不代签。

服务器上用 IP/域名访问前，把它写进 `[web] tls_hostnames = ["bt.example.com"]` 再重启（或 `web-cert --force` 重签），
否则浏览器报域名不匹配。首次访问需要信任自签证书：把 `certs/cert.pem` 拷到设备，
macOS/iOS 在「钥匙串访问」里设为始终信任，Android 在安全设置里安装 CA 证书。
`certs/` 已在 `.gitignore` 里，私钥落盘权限 0600。

数据接口：`GET /api/momentum` 返回 `meta / spans / nav / nav_stress / assets / episodes / signal / data_last`，
时间戳统一为 UTC 毫秒，前端按区间切片。`signal` 按最新收盘 bar 实时计算，`data_last`
是本地 K 线最后一根的时间，`meta.nav_lag_bars` 是净值快照的落后根数。
交易段只带 `entry_ms / exit_ms`（不再重复一份 ISO 字符串），显示用的 `12-31 16:00` 由前端格式化。
`POST /api/refresh` 起独立子进程只从本地行情重算（`allow_fetch = true` 时，不取数），
`GET /api/refresh` 返回锁状态（`running / status / last / bars`）。
`GET /api/health` 返回 `ok / mode / strategy / healthy / problems / messages`，以及
`heartbeat`（`status / mode / symbols / age_seconds / stale`）、`build`（最近一次合成状态）
和 `data`（`data_last / result_last / behind`）。`ok` 只表示服务能应答，数据是否新鲜看 `healthy`。
图表库为 vendor 静态文件，`/static/vendor/...`。

传输体积（实测 4 币种、1600 根净值、422 段交易）：

- **gzip**：`/api/momentum` 507,077 B → 117,280 B（4.3×），首页 14,530 B → 12,256 B，图表库 196,203 B → 61,553 B。
  小于 2KB 的响应不压（`/api/health`），压完反而更大。
- **ETag + 304**：`/api/momentum`、`/api/result` 按 `配置 + result.json + 各标的 K 线` 的 `mtime_ns:size`
  出指纹，命中就在校验阶段短路——472ms / 507KB 变成 **65ms / 0 字节**（剩下的主要是 scrypt 认证）。
  `Cache-Control: no-cache` 是"必须回源校验"而不是"不许复用"，所以数据一动就失效，不会看到旧曲线；
  首页仍 `no-store`（页面带挂钟时间，缓存了会显示假新鲜）。
  校验器必须是**强 ETag + `GMT` 后缀的 Last-Modified**，前端 `load()` 也不能带 `cache: 'no-store'`：
  三者齐了 Chrome 才会真的带 `If-None-Match`，实测一次导航的传输量 117,280 B → **300 B**（4–8ms）。
- **信号快照缓存**：`current_signal` 实测 185ms，一次导航要算两遍（首页渲染 + `/api/momentum`）。
  按「最后一根 bar + 参数 + 币种池」缓存一份并返回**副本**（首页会往 `rows` 里塞显示字段），
  实测 `/` 冷 379ms → 热 109–141ms，`/api/momentum` 472ms → 247ms。
  区间收益 `spans` 与百分比格式化留在服务端：实测 8 次 `_span` 只要 0.4ms，搬去前端省不了什么。
- `GET /api/audit?limit=` 夹在 `[1, 500]`：`tail_audit` 要解析整个目录才切片，`limit=0` 原本等于全量倒出。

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
- **心跳与健康**：`data/state/heartbeat.json` 记录 `ts / iteration / status / mode / detail`
  与逐标的末根 bar；`GET /api/health` 汇总心跳年龄、`build_status.json` 的合成状态、回测结果
  是否落后于已合并数据，给出 `healthy / problems / messages`。页面顶部有「数据健康」横幅：
  调度掉线/从未心跳、tick 异常、数据合成 `blocked|error`（周期不匹配会给清理/重抓提示）、
  结果冻结、以及**结果由旧策略参数生成**（`result_stale_config`）都会直接写出来。

纸面撮合按成交额逐笔收费，与回测的 `Σ|Δw|` 口径存在二阶差异（费用扣减顺序不同），
不是策略逻辑差异。

## 邮件告警

内核移植自 quantauto 的 `send_email.py`（显式 15s 建连超时 + 3 次退避重试 + 同主题限流 +
逐条投递日志），分三层，密钥只读 `config/secrets.toml` 的 `[email]`：

- `notify/mail.py` 投递：SMTP 失败默认不上抛，只写 `logs/mail.log`
  （`no_config / queued / skipped_rate_limit / sent / send_error / dry_run`），限流状态落
  `logs/mail_recent.json`（排空进程每次都是新解释器，内存缓存等于没有）。
- `notify/outbox.py` 队列：`data/state/outbox/{pending,sending,dead}`，
  认领靠 `os.rename` 的原子性，两个排空进程同时跑也不会重发；失败按 `attempts` 回队，
  5 次进死信；`sending/` 里超过 1800s 的残file由下次唤醒回收。
- `notify/ledger.py` 记账对照表：只读 `journal.jsonl` 尾部 64KB，按 FIFO 把买/卖腿配成
  一笔笔「费后收益 + 持有根数 + 费用 + 滑点」，给成交信当"最近十笔"。不改 journal 结构，
  坏行、老格式（没有 `slippage_bps`）一律跳过，读不出就退化成空。
- `notify/letters.py` 信件正文：主题自带中文结论与 bar 时间（`mail.py` 按主题限流 1800s，
  撞主题会吃掉第二封），正文纯文本按全角宽度对齐，同时挂一份 480px 手机优先的 HTML，
  两版共用同一批数字，避免"纯文本一套、HTML 一套"的漂移。
- `notify/hooks.py` 触发点：把执行事件翻译成信件，再入队并 `Popen` 一个
  `python -m batrader.notify.outbox <config>` 子进程排空。`hooks.Batch` 是一次 step 的攒批器，
  跨多根 bar 补跑时合成一封，不会让一次停机变成 N 封信。

**为什么不让引擎直接发信**：最坏 3×15s 超时 + 退避 ≈ 50s，会吃掉 6h 调仓窗口。
现在交易路径上只有一次本地写文件 + 一次 `Popen`，实测 **≈3ms/封**（含 64KB journal 尾读），
一次 step 只落一封 → 相对 141ms 的纸面 step 约 +3%，SMTP 的延迟与重试全部挡在子进程里；
`outbox/drainer.json` 保证同时只有一个排空进程。

两类信件，详略刻意不对称（成交才需要复盘，其余只要一眼看懂该干什么）：

| 类别 | 主题样式 | 内容 |
| --- | --- | --- |
| 成交（做重） | `纸面 6h 成交 SOL→USDT -11.83% · 12-05 12:00 · 滑点 6.0bp` | 结论 / 依据（N 根动量排名、开平仓线）/ 成交明细（成交价 vs 信号 bar 收盘价、滑点、费用、下单延迟）/ 最近十笔费后对比 + 持仓中浮盈 / 累计磨损 / 参数 |
| 换仓信号（兜底） | `实盘 6h 换仓信号 BTC→ETH · 12-05 12:00（未成交）` | 只在目标变了却没成交时发，≤5 行：结论 / 动量 / 原因 / 处理 |
| 风险/异常 | `实盘 告警 数据过期 · 12-05 12:00` | ≤5 行：结论 / 详情 / 处理（可直接复制的命令）/ 内部码 |

有成交就只发成交信（信号依据写在同一封里），没成交才兜一封简版信号信。
滑点必须区分来源：**实测** = 交易所回填均价（live），**设定** = `paper_slippage_bps`
（纸面与 `--dry-run` 走纸面撮合，写成实测就是把估算读成测量）。
告警主题里的中文短语来自 `letters.REASON_TEXT`（覆盖 kill switch、无数据/数据陈旧、行情或账户接口
异常、对账漂移、挂单未确认、下单结果未知、订单被拒、调度器 tick 异常），没进表的原因退回内部码。

告警按原因冷却 3600s（`logs/mail_alerts.json`）：调度器每 300s 醒一次，不去重会被同一故障刷爆。
`--dry-run` 演练发的信前缀是 `纸面演练`，`PaperEngine` 是 `纸面`，实盘是 `实盘`。
`backtest`/`paper --replay` 全程静默（上万根历史 bar 一封都不该发）。
发信是旁路：队列写失败（磁盘满、权限错）只记 `enqueue_error`/`notify_error`，绝不打断下单与落盘。

### 演练模式：跑测试和验收时一封都不出网

邮箱要留给真出事的时候。设 `BATRADER_MAIL_DRY_RUN=1`（或 secrets 里 `[email] dry_run = true`）后，
`mail._deliver` 一行都不走——渲染、入队、认领、同主题限流照真发的路数跑完，
完整 MIME 原文落 `logs/mail_dryrun/<时间>-<主题>.txt`（只留最近 20 封），`logs/mail.log` 记
`status=dry_run`，文件末尾附一段解好码的纯文本预览，读日志不用先解 base64。

- 判定优先级 **env > `[email] dry_run` > 默认真发**。默认是真发，这是有意的：
  演练开关把生产告警静音了，比多占一格邮箱严重得多。
- env 只要存在就生效（`=0`、`=false` 也算话），所以验收脚本既能强制演练，也能反过来强制真发。
- 分叉只有一处：`send()` 在 `_build` 之后、重试循环之前判断，两条路径共用渲染与 `_mark_sent`，
  所以演练时看到的发送条数跟生产口径一致。
- `mail --check` 第一行就打印当前投递模式；`mail --test` **默认演练**，确认要真发得显式加 `--real`
  （`--real` 压过 env 与密钥，真要验通道时拦不住）。
- pytest 另有一层兜底：`tests/conftest.py` 把 `smtplib.SMTP_SSL` 换成必抛断言的替身，
  忘装替身的测试会直接失败而不是发信——人工验收和子代理跑测试都受这层保护。

```bash
uv run batrader mail --check              # 投递模式 + 配置摘要 + 队列积压，不联网（默认动作）
uv run batrader mail --test               # 演练探针：只落 MIME 原文，不投递
uv run batrader mail --test --real        # 真发一封探针，验证 SMTP 通道（会占邮箱一格）
uv run batrader mail --send "标题" --body "正文"   # 入队一封手工信并立即排空
uv run batrader mail --drain              # 排空积压；有失败/死信返回非 0
BATRADER_MAIL_DRY_RUN=1 uv run batrader account    # 体检照跑，告警信只落盘不发
```

**未接**：进程心跳丢失的**邮件**告警。看板与 `/api/health` 已能显示心跳过期/从未心跳，
但调度器进程本身死了就没人写 `heartbeat.json`，也就没人发信；要主动推送仍需外部看门狗
（launchd/cron 检查心跳时间戳），留作后续。

## 账户体检

`execution/health.py` 把「交易账户到底还能不能用」变成一条可进 cron 的命令，异常直接走上面的告警通道。
**全程只读**：只查余额、挂单、交易规则、时钟，任何路径都不会下单。

```bash
uv run batrader account              # 人读输出；有异常返回非 0，方便 cron 判定
uv run batrader account --json       # 给监控消费
uv run batrader account --no-mail    # 只查不发信（排障时用）
```

检查项分两级，**只有 error 才发信**：

| error（账户已经跑不动） | warn（现在还能跑，但要知道） |
| --- | --- |
| `key_rejected` 密钥/权限/IP 白名单被拒、`timestamp_rejected` 签名时间戳出窗、`endpoint_unreachable` 交易域不可达、`account_unreadable` 余额读不出、`balance_negative` 余额出现负数、`orders_stuck` 交易所或本地有未完成单、`symbol_unavailable` 交易对不可交易或规则读不出、`account_drift` 账本与交易所权益/持仓超容差、`prices_unavailable` 估值价拿不到 | `key_missing` 没配密钥（跳过交易域，**永不发信**）、`balance_empty` 可用 USDT 为零、`clock_skew` 本机与交易所时钟偏差超 `live_max_clock_skew_seconds`、`orders_unreadable` 挂单查不到、`state_missing` 本地账本还没建 |

三条设计上的取舍：

- **没密钥绝不发信**：这命令按天/按小时跑，密钥没配就每天一封，邮箱会被"正常的未配置"刷爆。
  同理 `warn` 级只进输出和审计，不进告警额度。
- **断网不能报成密钥坏**：本机 `api.binance.com` 被重置、`testnet.binance.vision` 可达，
  两类必须分开，否则配了代理就再也看不出是真密钥问题。ccxt 的请求级失败只带被请求的 URL、
  业务错误一定带 `{"code":...}`，所以「有 URL 且没有 code」判传输失败。
  真机实测：假密钥打测试网 → `fetch_balance 失败: binance {"code":-2014,"msg":"API-key format invalid."}`
  正确归到 `key_rejected`；打被墙的主网域 → `endpoint_unreachable`。
- **一次体检最多一封信**：走 `hooks.alert`，`reason=account_check:码+码`。冷却键是整个 reason，
  所以同一组异常一小时内只报一次（实测第二次 `skipped_rate_limit`），异常组合一变就重新提醒；
  详情里 error 行在前、warn 行补齐到 4 行，再带一行账户权益。

接口报错原文要进日志和邮件，`health.scrub()` 先把 secrets 里任何 ≥6 字符的字符串值、
以及 `api_key/secret/password/token/signature=` 这类赋值抹成 `***` 再截断 200 字符。
这条是实测逼出来的：ccxt 的签名请求失败会把 `...&signature=8634ec23...` 整段带进报错文本。

计时（同机）：一次完整体检 ≈0.08s；交易域被墙时 ≈24s（体检客户端把 `live_max_retries` 压到 1，
否则 3 次重试 × 20s 超时会卡两分钟）。`_balance_equity` 已改为复用 `health.balance_equity`，
体检和实盘对账共用同一套权益口径。

体检不看调度器是否活着——那是心跳看门狗的活，见上面「未接」。

## 测试

```bash
uv run pytest                                            # 默认套件，不访问网络
BATRADER_NETWORK=1 uv run pytest tests/test_network.py   # 真实公共行情集成测试（只读、不下单）
```

默认套件永不发信：`tests/conftest.py` 把 `smtplib.SMTP_SSL` 换成必抛断言的替身，同时清掉外层
shell 残留的 `BATRADER_MAIL_DRY_RUN`，所以「默认真发」和「演练不发」两类用例都在自己
声明的口径下跑。要人工验收信件内容，按上面「演练模式」那节落 `logs/mail_dryrun/`，别真发。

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
- **缺密钥只关交易**：`config/secrets.toml` 不入库；非 dry-run 且没有密钥时自动进入
  **数据模式**——公共行情照常抓取（`live` 是唯一的数据来源），状态/信号/下单一步都不进入，
  heartbeat 标记 `data_only`，启动告警一次。需要老行为（没密钥就拒绝启动）时显式写
  `execution.require_keys = true`；数据模式同样拒绝 `--sync/--reconcile/--reset`。
- **单实例独占**：`live`/`paper` 的循环和单步都先抢 `data/state/{kind}.lock`
  （flock；`kind` = `paper` / `live` / `live-dryrun`，各写各的 state，所以能并存）。
  抢不到就以**退出码 3** 退出并写明占用者的 pid：pm2 autorestart 与新进程短暂重叠、
  或 cron 的 `--once` 撞上 `--loop`，最坏是这一轮不交易，而不是双倍下单。
  用 flock 而不是「锁文件 + pid 探活」：SIGKILL（pm2 delete / OOM）之后内核自动释放，
  不需要人工删锁；pid 会被复用，探活误判成「还活着」会把实盘永久锁在门外，那种故障更难发现。
  代价是只在本地文件系统可靠（NFS 上的 flock 语义不可信），跨机器互斥得换外部仲裁。
- **账户状态读写**：`save_state` 每次用唯一临时名 + `fsync` + 原子 rename + 目录 `fsync`，
  并留一份同名 `.bak`；`load_state` 遇到截断或非法 JSON 会退回 `.bak`，同时在审计里写
  `execution/state_recovered`——恢复了却不记录，事后就无从判断账户快照新不新。
  两份都读不出时抛 `StateCorrupt`、**退出码 4**，绝不返回「没有账户」：
  那会被实盘读成「照交易所余额重建持仓」，把一次坏盘读成一次满仓。
  状态文件权限随 `mkstemp` 变成 0600。看板读到坏状态不会整页 500：净值照常画，
  只在账户卡里把原因摊出来。
- **只交易最近一根已收盘 bar**：未收盘 bar 丢弃；停机错过多个 bar 时只处理最新一根
  （`live_skip_bars` 审计），不补历史信号。
- **收盘判定用 drop-last**：交易所一次最多只多返回一根「进行中」的末行，实盘抓取无条件
  丢弃最新一行，剩下最后一根必为已收盘 bar（`drop_last` 审计）。不依赖任何时钟，钟差/重试
  延迟只退化为最多晚一根，不会把未收盘 bar 当收盘。合并本地 CSV 时若 API 少返回当前行，
  本地已收盘 bar 会补回，不丢数据。直连 REST 的 `fetch` 仍优先用 `closeTime < serverTime`
  精确过滤，`/time` 失败时同样退化为 drop-last。
- **抓完异步合成页面数据**：live 的原始 OHLCV 与信号面板来自同一次请求；只有出现新 bar 时，
  才把**未填充的原始行**写进 `data/state/build_handoff.json`，并 detached 起一次 `batrader build`
  （`data/state/build.marker` 单飞，TTL 900s）。子进程把行**整文件合并**进 `data/klines/*.csv`
  （同一时间戳取最新值，不因 REST 只返回尾部而砍掉历史；ffill 绝不写进归档），跑 `validate`，
  只有校验通过且各标的末根对齐才重算 `data/backtest/result.json`，状态落
  `data/state/build_status.json`。合并/校验/回测失败、子进程起不来都只写状态和审计，
  绝不回传交易路径；需要人工补算时随时 `batrader build`。
  **周期不匹配先拦在合并前**：已有 CSV 或新行的众数间隔与 `strategy.interval` 不一致时，
  整轮拒写（一根都不并），状态标 `blocked / interval_mismatch` 且 `retryable = false`；
  `after_fetch` 在配置指纹不变时直接退避（`blocked_interval_mismatch`），不再每根 bar 白跑一次，
  换回原周期或清理归档后自动恢复。
- **边界后唤醒**：调度器把下一次唤醒压到收盘边界后 20s（同时不超过 `poll_seconds`），
  只用于缩短成交延迟；正确性由 drop-last 保证。
- **幂等下单**：`clientOrderId = bt + sha1(bar|symbol|side)[:24]`；重试/重启先按
  clientOrderId 查回已有订单（`fetch_order` 必须带 `origClientOrderId`，否则会被当成
  `orderId` 解析），不重复下单。
- **成交确认与部分成交**：市价单轮询至 `closed` 或 `live_order_timeout_seconds`；
  未确认订单写入状态 `pending_orders`，`last_bar` 不推进，下一轮按 clientOrderId 恢复。
  超过 `live_pending_timeout_seconds`（从 bar 收盘算起，默认 900s）仍未查清则放弃、
  告警 `order_unconfirmed` 并跳过该 bar，避免一笔查不回来的单把引擎永久卡死；
  页面会提示待确认订单，禁止手工重复下单。
- **错误分流**：官方明确「没到撮合引擎 / 余额不足 / 过滤器失败」（如 `-1013`、`-2010`）
  直接拒单并跳过该 bar，不进待确认；`-1006`/`-1007` 这类 execution status unknown
  才进待确认。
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
  绝不盲目重发。账户本身是否健康不靠交易顺带发现，由 `batrader account` 只读体检单独判定并告警。

## 常驻部署（pm2）

```bash
pm2 start ecosystem.config.cjs          # 一行同时起 batrader-web 与 batrader-live
pm2 logs batrader-live --lines 50
pm2 status
```

两个 app 都跑项目 venv 里的 `batrader`，`--config config/strategy.toml` 写死成项目内相对路径：

| app | 命令 | 关键项 |
| --- | --- | --- |
| `batrader-web` | `… serve` | 只读看板（`allow_fetch = false` 时不触发补数与重算） |
| `batrader-live` | `… live --loop` | `kill_timeout 15s` / `restart_delay 10s` / `min_uptime 30s` / `max_restarts 10` |

- **`interpreter: "none"`**：让 pm2 直接 exec 二进制，不套 shell。套了 shell 之后 SIGINT
  只送到 bash，python 收不到，调度器的 `finally` 就不跑，独占锁会被留在原地。
- **`watch: false`（必须关）**：交易循环每轮都写 `data/state/heartbeat-live*.json` 与状态文件，
  开 watch 等于「每成交一次重启一次自己」，正好在最不该断的时候断。
- **重启是有上限的退避**：`min_uptime = 30s` 让「起来 3 秒就崩」判为启动失败而不是成功，
  连续 10 次后停在 `errored` 等人来看；无限秒级重启对交易所只是持续的失败请求。
  进程本身没人盯的问题仍在「未接」清单里（心跳丢失告警）。
- **重复执行同一行 = 按配置重载**：实测 pm2 对已存在的 app 走 `restartProcessId`（`↺` +1），
  不是跳过。重叠窗口里后起的进程拿不到锁，退出码 3 直接认输，所以双开不会发生，
  但要清楚这条命令会把两个进程都换一遍。
- **主网确认不进部署文件**：`BATRADER_ALLOW_MAINNET=1` 得人自己带（pm2 的 env 取首次 start
  时的进程环境，改过要 `pm2 delete` 再起）。二进制路径不同时用 `BATRADER_BIN=/path/to/batrader` 覆盖。
- 日志分开：`logs/pm2/*.log` 是进程 stdout/stderr，`logs/batrader.log` 与 `logs/audit-*.jsonl`
  仍是应用写的（`/logs/` 已 gitignore）。开机自启是服务器上的另一步：`pm2 save` + `pm2 startup`。

验收实测（pm2 7.1.2，跑在 /tmp 独立副本、8793 端口、`live --dry-run`，不碰 8770 与真实 data/state）：
一行起两个 app 均 `online` 且 `watching: disabled`；看板 200 / 17KB / 0.31s；实盘 `iteration`
递增、锁文件 pid 与 pm2 报的一致。`pm2 restart batrader-live` 后新进程直接接手锁
（重启窗口 0 次「启动被拒」）；`pm2 stop` 后手工起循环立刻成功——锁文件里还写着旧 pid 也不挡，
因为锁的真相在内核不在文件。循环在跑时手工再起 → 退出码 3 并指名占用者 pid。

## 当前边界（L3）

- 数据层仍以 Binance Vision 归档为历史来源；实盘仅用 ccxt 公共行情补齐最近
  `max(400, n×3)` 根 bar，并与本地 CSV 合并（交易所数据优先）。
- 纸面执行仍是 bar 回放，不是逐笔撮合；实盘市价单的实际滑点只能事后对账。
- 实盘状态与纸面状态分文件：`data/state/live_state.json` 与 `paper_state.json`，
  dry-run 再用 `live_state.dryrun.json`，互不覆盖。
- 未接入：止损/风控覆盖层、多账户、订单簿/限价单、Web 手动下单。
- 与 bigA 的卡片口径不同：卡片是 OKX 5m 重采样，本项目是 Binance 6h（三币种 px_ma150）。
  参数与数据源均不同，不应逐位对比。

数据全部落为 CSV：原始归档在 `data/raw/`，合并后的 K 线在 `data/klines/`，
每个标的配一份 `data/manifests/*.json`（行数、首末时间、sha256、缺口）。

## 目录

```
config/strategy.toml        策略/数据/执行/Web 配置
config/secrets.example.toml 密钥模板（复制为 secrets.toml，已 gitignore）
ecosystem.config.cjs        pm2 常驻部署：看板 + 实盘循环一行启动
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
  execution/proclock.py     交易进程独占锁（flock）：同类只允许一个进程驱动下单
  execution/broker.py       纸面撮合（费用/滑点/最小成交额）
  execution/engine.py       纸面幂等 step、回放、停机与陈旧数据保护、对账
  execution/exchange.py     ccxt 适配、交易规则取整、幂等下单与成交确认
  execution/live.py         实盘引擎：最近收盘 bar、部分成交恢复、余额对账与漂移拦截
  execution/scheduler.py    轮询调度与心跳
  execution/health.py       账户体检：只读探针、异常分类、密钥抹除、单封告警
  notify/mail.py            SMTP 投递内核：超时、退避重试、同主题限流、投递日志、演练模式
  notify/outbox.py          发信队列与子进程排空（pending/sending/dead）
  notify/ledger.py          journal 尾块腿配对：最近十笔费后、持有根数、累计磨损
  notify/letters.py         信件正文：主题结论 + 纯文本全角对齐 + 480px HTML + 告警文案表
  notify/hooks.py           触发点与 step 级攒批（一次 step 一封成交信），把事件翻译成信件
  web/app.py + templates/   本地看板（标准页 + /api/momentum、/api/backtest-data 接口）
  web/feed.py               BTRD v1 二进制回测数据供给（6h/12h/1d 无损聚合、ETag 缓存）
  web/presets.py            前端回测五个预设参数
  web/static/backtest.js    纯 JS 回测引擎（与 Python 引擎形式化对拍）
  web/static/backtest_ui.js 前端回测交互（IndexedDB/内存缓存、后台 304 校验、图表）
  web/static/vendor/        lightweight-charts 静态分发
  cli.py                    命令行入口
tests/                      pytest（信号/回测/校验/解析/页面）
```

## 审计

每个环节都写 JSONL（`logs/audit-YYYYMMDD.jsonl`，含 `run_id` 与递增 `seq`）：
`fetch`（start/progress/done）、`clean`（merged）、`validate`（result）、
`signal`（panel_ready/backtest_done/snapshot/bar_decision/**bar_snapshot**）、
`order`（**submitted**/fill/pending/pending_unresolved/pending_absent/pending_abandoned/recovered_fill/rejected/skip/unknown/bar_skipped）、
`reconcile`（ok/drift/state_ok/sync）、`execution`（bootstrap/skip/reset/catchup_trim/live_skip_bars/bar_abandoned/**state_recovered**）、
`exchange`（client_ready/order_created/order_recovered/order_settled/order_timeout/order_retry/retry/panel_error）、
`scheduler`（start/tick/stop/error）。
`bar_snapshot` 每根已处理 bar 都写，含全标的动量、排名、权重、目标与开平阈值，用于盘后复盘。
应用日志在 `logs/batrader.log`（滚动 5×5MB）。
成交流水另有 `data/state/journal.jsonl`（纸面）/ `live_journal*.jsonl`（实盘），
字段含 `clientOrderId`、成交价、费用、信号收盘价、滑点 bps、调仓前后权益。
发信侧留痕在 `logs/mail.log`（逐条投递）、`logs/mail_alerts.json`（告警冷却）、
`logs/mail_recent.json`（同主题限流）、`logs/mail_dryrun/`（演练模式的 MIME 原文）
与 `data/state/outbox/`（待发队列）。

## 密钥

`config/secrets.toml`（不入库，建议 `chmod 600`）：

```toml
[binance]
api_key = "..."
secret = "..."

[email]
smtp_server = "smtp.163.com"
smtp_port = 465
username = "..."      # SMTP 登录用的发件邮箱
password = "..."      # 授权码，不是邮箱登录密码
receiver = "..."
enabled = true        # 置 false 可临时停发信而不删密钥
dry_run = false       # 置 true = 演练：一封都不出网，MIME 原文落 logs/mail_dryrun/
```

L1 回测与 L2 纸面不需要 Binance 密钥；L3 实盘（含 testnet）才读取。当前默认 `mode = "paper"`。
实盘缺密钥时自动进入数据模式：只抓公共行情、绝不交易（`execution.require_keys = true` 可恢复"没密钥就拒绝启动"）。
`[email]` 缺失或留着 `REPLACE_ME` 时发信整体关闭，引擎只在 `logs/mail.log` 记 `skipped_no_config`。

## 路线

- **L2（已完成）**：纸面执行器 + 按配置周期调度（当前 6h）+ 状态机 + 幂等 + 对账 + kill switch。
- **L3（已完成）**：ccxt 实盘适配、交易规则取整、重试与幂等 clientOrderId、
  部分成交恢复、余额对账与漂移拦截、testnet 默认与主网显式确认、dry-run 演练。
- **L3.5（已完成）**：调仓/成交/风险三类邮件告警，发信走 outbox + 独立子进程，不吃交易路径。
- **L3.6（已完成）**：`batrader account` 账户体检，只读探针（余额/挂单/规则/时钟/漂移），
  error 级才发信、一次一封，可进 cron；见「账户体检」。
- **后续**：进程心跳丢失的外部看门狗（调度器自己死了就发不出信）、订单簿/限价单、
  独立风控覆盖层、长跑对账报表。
