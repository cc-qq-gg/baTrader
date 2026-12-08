"""pytest 全局护栏。

跑测试永远不许真的连 SMTP：邮箱不是测试资源，一次误发就占掉一格，而且 CI 上根本没网。
默认把 smtplib.SMTP_SSL 换成必抛断言的替身，需要观察投递行为的测试再用
monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP(...)) 覆盖掉这一层的桩。
"""

from __future__ import annotations

import smtplib

import pytest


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
