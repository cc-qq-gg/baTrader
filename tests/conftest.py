"""pytest 全局护栏。

跑测试永远不许真的发信：邮箱不是测试资源，一次误发就占掉一格，而且 CI 上根本没网。

一道桩不够，因为发信有两条腿：
1. 进程内：默认把 `smtplib.SMTP_SSL` 换成必抛断言的替身，需要观察投递行为的测试
   再用 monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP(...)) 覆盖这一层。
2. 子进程：`hooks` 把信写进队列后会 spawn 一个 `python -m batrader.notify.outbox`
   排空，那个子进程读的是**真实 secrets**、看不懂本进程里的桩。所以这里把 spawn 这一步
   也掐掉：测试里只要想启动这个排空进程就当场断言失败。需要验证 spawn 逻辑的用例
   （test_notify_outbox）自己 monkeypatch `outbox.subprocess.Popen`，那时走的是替身。
"""

from __future__ import annotations

import smtplib
import subprocess

import pytest

_DRAINER_MODULE = "batrader.notify.outbox"


class _NoRealSMTP:
    def __init__(self, *args, **kwargs):
        raise AssertionError(
            "测试里不许真连 SMTP：要么给这条路径自己装 SMTP 替身，"
            "要么走演练模式（BATRADER_MAIL_DRY_RUN=1）"
        )


@pytest.fixture(autouse=True)
def block_real_smtp(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", _NoRealSMTP)
    # 外层 shell 里残留的演练开关会让「默认真发」的用例假绿，测试环境自己说了算
    monkeypatch.delenv("BATRADER_MAIL_DRY_RUN", raising=False)

    real_popen = subprocess.Popen

    def guarded_popen(args, *a, **kw):
        parts = args if isinstance(args, (list, tuple)) else [args]
        if any(_DRAINER_MODULE in str(part) for part in parts):
            raise AssertionError(
                "测试里不许真起发信排空子进程：它读真实 secrets，会把告警真发出去"
            )
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
