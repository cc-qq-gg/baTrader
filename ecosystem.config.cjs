/*
 * pm2 部署：一行同时起看板与实盘。
 *
 *   pm2 start ecosystem.config.cjs
 *
 * 两个 app 跑的都是项目 venv 里的 batrader 二进制，interpreter:"none" 让 pm2 直接 exec，
 * 不套 shell（套了 shell 之后 SIGINT 会送给 bash，python 收不到，锁就走不到 finally）。
 *
 * watch 必须关：交易循环每轮都往 data/state 写 heartbeat 与 state，
 * 开了 watch 等于「每成交一次就重启自己」，正好在最不该断的时候断。
 *
 * 实盘的重启策略是「有上限的退避」而不是无限重启：连续起不来就停在 errored 等人来看。
 * 秒级刷屏重启对交易所只是持续的失败请求，对本机是把故障埋进日志噪音。
 *
 * 上主网仍差一步人为确认：cmd_live 要求 BATRADER_ALLOW_MAINNET=1，这个文件故意不写它——
 * 部署文件不该替人按下主网开关。要上主网就自己带着环境变量启动：
 *   BATRADER_ALLOW_MAINNET=1 pm2 start ecosystem.config.cjs --only batrader-live
 * 注意 pm2 的 env 取的是首次 start 时的进程环境，改完要 pm2 delete 再起。
 *
 * 预发想跑完整链路但不占邮箱，同样带着环境变量起：BATRADER_MAIL_DRY_RUN=1 pm2 start …
 * （生产别设，告警静音比多发几封信贵得多）。
 */
const path = require("path");

const ROOT = __dirname;
const BIN = process.env.BATRADER_BIN || path.join(ROOT, ".venv", "bin", "batrader");
// --config 是顶层参数，只能写在子命令前面；这里用项目内相对路径，别把本机绝对路径写进部署文件
const CONFIG = "config/strategy.toml";

const common = {
  cwd: ROOT,
  script: BIN,
  interpreter: "none",
  exec_mode: "fork",
  instances: 1,
  watch: false,
  autorestart: true,
  merge_logs: true,
  env: { PYTHONUNBUFFERED: "1" },
};

module.exports = {
  apps: [
    {
      ...common,
      name: "batrader-web",
      args: `--config ${CONFIG} serve`,
      restart_delay: 3000,
      min_uptime: 10000,
      max_restarts: 20,
      // 日志路径必须绝对：pm2 解析相对路径用的是它自己 daemon 的 cwd，不是 app 的 cwd
      out_file: path.join(ROOT, "logs", "pm2", "web.out.log"),
      error_file: path.join(ROOT, "logs", "pm2", "web.err.log"),
    },
    {
      ...common,
      name: "batrader-live",
      args: `--config ${CONFIG} live --loop`,
      // SIGINT 之后要跑完调度器的 finally（释放独占锁）才允许 SIGKILL
      kill_timeout: 15000,
      restart_delay: 10000,
      min_uptime: 30000,
      max_restarts: 10,
      out_file: path.join(ROOT, "logs", "pm2", "live.out.log"),
      error_file: path.join(ROOT, "logs", "pm2", "live.err.log"),
    },
  ],
};
