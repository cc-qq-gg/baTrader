"""成交日志 → 交易腿：信件里的「最近十笔」全部由这份只读推导出来。

不改 journal schema（历史档要照读），所以配对逻辑必须容忍三种情况：
旧行缺 slippage_bps/ts、末行被进程截断成半截 JSON、一次卖出只吃掉部分买入量。
"""

from __future__ import annotations

import json

import pytest

from batrader.notify import ledger

BUY = {"bar": "2026-11-04 12:00:00", "symbol": "UNIUSDT", "side": "buy",
       "qty": 2809.7416428942715, "price": 7.67, "notional": 21572.290691690752,
       "fee": 21.572290691690753, "slippage_bps": 5.0, "equity_after": 21550.718401}
SELL = {"bar": "2026-11-05 12:00:00", "symbol": "UNIUSDT", "side": "sell",
        "qty": 2809.7416428942715, "price": 6.776, "notional": 19038.809372251584,
        "fee": 19.038809372251585, "slippage_bps": 5.0, "equity_after": 19019.770563}


def _journal(tmp_path, records, *, raw: list[str] | None = None) -> str:
    path = tmp_path / "journal.jsonl"
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    if raw:
        lines += raw
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_leg_pairing_matches_equity_flow(tmp_path):
    """配对出的费后收益要跟流水里的现金对得上——否则信里的数字是编的。

    买入付出 = notional（含费），卖出到手 = equity_after（扣费后），两者一除就是费后收益。
    """
    result = ledger.read_legs(_journal(tmp_path, [BUY, SELL]), interval="4h")

    (leg,) = result["legs"]
    assert leg["symbol"] == "UNIUSDT"
    assert leg["return"] == pytest.approx(19019.770563 / 21572.290691690752 - 1, abs=1e-6)
    assert leg["return"] == pytest.approx(-0.118319, abs=1e-4)
    assert leg["fee"] == pytest.approx(40.611, abs=0.01)
    assert leg["bars"] == 6
    assert leg["entry_price"] == 7.67 and leg["exit_price"] == 6.776
    assert leg["slippage_bps"] == pytest.approx(10.0)
    assert result["open"] == []


def test_missing_journal_is_not_an_error(tmp_path):
    """第一笔成交前没有日志文件：信照样得发出来，历史块留空。"""
    result = ledger.read_legs(tmp_path / "nope.jsonl", interval="4h")

    assert result["legs"] == [] and result["open"] == []


def test_open_leg_kept_when_not_closed(tmp_path):
    result = ledger.read_legs(_journal(tmp_path, [BUY]), interval="4h")

    assert result["legs"] == []
    (lot,) = result["open"]
    assert lot["symbol"] == "UNIUSDT" and lot["qty"] == pytest.approx(2809.74, abs=0.01)
    assert lot["open_bar"] == "2026-11-04 12:00:00"


def test_partial_sell_splits_the_lot(tmp_path):
    """只卖掉一部分时，闭合腿只算卖出的那一份，剩下的继续挂在持仓里。"""
    buy = {"bar": "2026-01-01 00:00:00", "symbol": "BTCUSDT", "side": "buy",
           "qty": 10.0, "price": 100.0, "fee": 1.0}
    sell = {"bar": "2026-01-01 08:00:00", "symbol": "BTCUSDT", "side": "sell",
            "qty": 4.0, "price": 110.0, "fee": 0.4}

    result = ledger.read_legs(_journal(tmp_path, [buy, sell]), interval="4h")

    (leg,) = result["legs"]
    assert leg["qty"] == pytest.approx(4.0)
    # 费用按成交比例分摊：买入 0.1/单位、卖出 0.1/单位
    assert leg["return"] == pytest.approx((110 - 0.1) / (100 + 0.1) - 1)
    assert leg["fee"] == pytest.approx(0.8)
    assert leg["bars"] == 2
    (lot,) = result["open"]
    assert lot["qty"] == pytest.approx(6.0)


def test_legs_come_back_newest_first_and_are_capped(tmp_path):
    records = []
    for i in range(14):
        day = f"2026-01-{i + 1:02d}"
        records.append({"bar": f"{day} 00:00:00", "symbol": "BTCUSDT", "side": "buy",
                        "qty": 1.0, "price": 100.0, "fee": 0.1})
        records.append({"bar": f"{day} 04:00:00", "symbol": "BTCUSDT", "side": "sell",
                        "qty": 1.0, "price": 101.0 + i, "fee": 0.1})

    result = ledger.read_legs(_journal(tmp_path, records), interval="4h", limit=10)

    assert len(result["legs"]) == 10
    assert result["legs"][0]["exit_price"] == 114.0
    assert result["legs"][-1]["exit_price"] == 105.0


def test_tail_only_reads_a_bounded_slice(tmp_path):
    """全量回放后日志有上万行：只许读尾部，不能整档 parse。"""
    records = []
    for i in range(400):
        day = f"2025-{(i % 12) + 1:02d}-{(i % 27) + 1:02d}"
        records.append({"bar": f"{day} 00:00:00", "symbol": "BTCUSDT", "side": "buy",
                        "qty": 1.0, "price": 100.0, "fee": 0.1})
        records.append({"bar": f"{day} 04:00:00", "symbol": "BTCUSDT", "side": "sell",
                        "qty": 1.0, "price": 101.0, "fee": 0.1})
    path = _journal(tmp_path, records)

    small = ledger.read_legs(path, interval="4h", limit=50, max_bytes=4096)
    whole = ledger.read_legs(path, interval="4h", limit=50)

    assert small["legs"] and len(small["legs"]) < len(whole["legs"])
    assert len(whole["legs"]) == 50


def test_broken_and_legacy_lines_are_skipped(tmp_path):
    """末行可能是半截 JSON（进程被杀），旧行没有 slippage_bps：都不能抛。"""
    path = _journal(tmp_path, [BUY, SELL], raw=[json.dumps({"bar": "2026-11-06 00:00:00",
                                                            "symbol": "ETHUSDT", "side": "buy",
                                                            "qty": 2.0, "price": 900.0}),
                                                '{"bar": "2026-11-06 04:00',
                                                "not json at all"])

    result = ledger.read_legs(path, interval="4h")

    (leg,) = result["legs"]
    assert leg["symbol"] == "UNIUSDT" and leg["slippage_bps"] == pytest.approx(10.0)
    (lot,) = result["open"]
    assert lot["symbol"] == "ETHUSDT" and lot["slippage_bps"] is None


def test_summarize_reports_wear_stats(tmp_path):
    records = []
    for i, price in enumerate([100.0, 100.0, 100.0]):
        day = f"2026-02-{i + 1:02d}"
        records.append({"bar": f"{day} 00:00:00", "symbol": "BTCUSDT", "side": "buy",
                        "qty": 1.0, "price": price, "fee": 0.1, "slippage_bps": 2.0})
        records.append({"bar": f"{day} 12:00:00", "symbol": "BTCUSDT", "side": "sell",
                        "qty": 1.0, "price": 110.0 if i else 95.0, "fee": 0.11,
                        "slippage_bps": 4.0})

    stats = ledger.summarize(ledger.read_legs(_journal(tmp_path, records), interval="4h")["legs"])

    assert stats["count"] == 3 and stats["wins"] == 2
    assert stats["fee"] == pytest.approx(0.63, abs=0.001)
    assert stats["avg_slippage_bps"] == pytest.approx(6.0)
    assert stats["avg_bars"] == pytest.approx(3.0)


def test_live_schema_pairs_by_filled_qty(tmp_path):
    """实盘日志是 OrderResult 口径：qty 是请求量，成交要看 filled_qty，价格叫 avg_price。"""
    records = [
        {"bar": "2026-01-01 00:00:00", "symbol": "BTCUSDT", "side": "buy", "qty": 1.0,
         "filled_qty": 0.0, "avg_price": 0.0, "fee": 0.0},          # 被拒/未成交，跳过
        {"bar": "2026-01-01 00:00:00", "symbol": "BTCUSDT", "side": "buy", "qty": 1.0,
         "filled_qty": 0.8, "avg_price": 90000.0, "notional": 72000.0, "fee": 7.2},
        {"bar": "2026-01-01 20:00:00", "symbol": "BTCUSDT", "side": "sell", "qty": 0.8,
         "filled_qty": 0.8, "avg_price": 95000.0, "notional": 76000.0, "fee": 7.6},
    ]

    result = ledger.read_legs(_journal(tmp_path, records), interval="4h")

    (leg,) = result["legs"]
    assert leg["qty"] == pytest.approx(0.8)
    assert leg["return"] == pytest.approx((95000 - 9.5) / (90000 + 9.0) - 1)
    assert leg["bars"] == 5 and leg["slippage_bps"] is None


def test_non_positive_qty_and_missing_fields_do_not_produce_legs(tmp_path):
    path = _journal(tmp_path, [
        {"bar": "2026-01-01 00:00:00", "symbol": "BTCUSDT", "side": "buy", "qty": 0.0, "price": 1.0},
        {"side": "sell", "qty": 1.0, "price": 1.0},
        {"bar": "2026-01-01 04:00:00", "symbol": "ETHUSDT", "side": "sell", "qty": 1.0, "price": 0.0},
    ], raw=None)

    result = ledger.read_legs(path, interval="4h")

    assert result["legs"] == [] and result["open"] == []
