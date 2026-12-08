"""pm2 部署：一行命令同时起看板与实盘，且重启策略不会把交易所打成刷屏。

配置文件是 JS（pm2 只吃 node 模块），所以用 node 把它 require 出来再断言结构；
本机没有 node 时跳过，不用 python 正则假装解析。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONFIG = "ecosystem.config.cjs"


def _apps():
    node = shutil.which("node")
    if node is None:
        pytest.skip("没有 node，无法解析 pm2 配置")
    out = subprocess.run(
        [node, "-e", f"process.stdout.write(JSON.stringify(require('./{CONFIG}')))"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert out.returncode == 0, f"pm2 配置解析失败: {out.stderr}"
    return {a["name"]: a for a in json.loads(out.stdout)["apps"]}


def test_one_command_starts_both_processes():
    apps = _apps()
    assert list(apps) == ["batrader-web", "batrader-live"], "pm2 start ecosystem.config.cjs 就该把两个都带起来"


def test_both_apps_are_single_fork_instances():
    """实盘绝不能 cluster：两个 worker 就是两条下单路径。"""
    for name, app in _apps().items():
        assert app.get("exec_mode") == "fork", name
        assert app.get("instances") == 1, name
        assert app.get("cwd") == str(ROOT) or app["cwd"].endswith("__dirname"), name


def test_apps_run_the_project_venv_binary_without_a_shell_interpreter():
    apps = _apps()
    for name, app in apps.items():
        assert app["interpreter"] == "none", f"{name} 要让 pm2 直接 exec 二进制，别拿 node 解释 .py"
        assert "batrader" in app["script"], name
    # --config 是顶层参数，只能写在子命令前面
    assert apps["batrader-web"]["args"].endswith(" serve"), apps["batrader-web"]["args"]
    assert apps["batrader-live"]["args"].endswith(" live --loop"), apps["batrader-live"]["args"]


def test_watch_is_off_or_the_loop_restarts_every_time_it_writes_state():
    """交易循环每轮都写 heartbeat/state：开了 watch 就是自杀式重启。"""
    for name, app in _apps().items():
        assert app.get("watch") is False, name


def test_live_app_waits_before_restarting_and_gives_up_loudly():
    """崩了要等一会再试，且反复失败就停在 errored，而不是每 200ms 打一枪交易所。"""
    live = _apps()["batrader-live"]
    assert live["restart_delay"] >= 5000, live["restart_delay"]
    assert live["min_uptime"] >= 30000, "活不过 30s 要算启动失败，否则永远算成功"
    assert live["max_restarts"] <= 20, "有上限才会有人来查，无限重启只会把故障藏起来"
    assert live["kill_timeout"] >= 10000, "SIGINT 后要走完 finally（释放独占锁）再被 SIGKILL"


def test_mainnet_confirmation_is_not_baked_into_the_config():
    """BATRADER_ALLOW_MAINNET=1 必须是人敲的那一步，不能由部署文件代劳。"""
    for name, app in _apps().items():
        assert "BATRADER_ALLOW_MAINNET" not in (app.get("env") or {}), name


def test_logs_stay_inside_the_project():
    """路径要绝对：pm2 对相对日志名用的是 daemon 自己的 cwd，落到别的项目里去就查无可查。"""
    for name, app in _apps().items():
        for key in ("out_file", "error_file"):
            logged = Path(app[key])
            assert logged.is_absolute(), f"{name}.{key} = {app[key]}"
            assert str(ROOT) in str(logged), f"{name}.{key} 跑出了项目目录"
            assert "logs/pm2" in str(logged).replace(str(ROOT) + "/", ""), "要和审计流水分开"


def test_apps_pin_the_config_path_explicitly():
    """pm2 的 cwd 一变就读到别的配置：--config 必须写死成项目内的相对路径。"""
    apps = _apps()
    for name, app in apps.items():
        assert app["args"].count("--config") == 1, f"{name} 要显式带 --config"
        assert "config/strategy.toml" in app["args"], name
        assert not app["args"].startswith("--config /"), f"{name} 别把本机绝对路径写进部署文件"
