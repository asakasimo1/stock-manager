"""
coin_pnl.py 회귀 테스트 (2026-12-28) — 매도 완료분의 실현손익만, 이동평균 원가, 수수료 차감.
실행: python3 -m unittest test_coin_pnl -v
"""
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import coin_pnl

KST = timezone(timedelta(hours=9))
D = "2026-12-28"


def F(side, price, qty, hh, uid=None, fee_rate=0.0005, tk="KRW-XRP", day=28):
    return {"uuid": uid or f"{side}{day}{hh}{tk}", "ticker": tk, "side": side, "price": price, "qty": qty,
            "fee": price * qty * fee_rate, "epoch": datetime(2026, 12, day, hh, tzinfo=KST).timestamp()}


class TestRealized(unittest.TestCase):
    def test_buy_only_is_not_counted(self):
        self.assertEqual(coin_pnl.realized_by_day([F("BUY", 1000, 10, 9)]), {})

    def test_sell_is_net_of_both_fees(self):
        rows = coin_pnl.realized_by_day([F("BUY", 1000, 10, 9), F("SELL", 1100, 10, 15)])[D]
        self.assertEqual(rows[0][7], round(11000 - 5.5 - 10000 - 5))
        self.assertEqual(rows[0][8], round(10.5))
        self.assertEqual(rows[0][6], "15:00")

    def test_carried_position_uses_purchase_price_and_moving_average(self):
        fills = [F("BUY", 1000, 10, 9, day=1), F("BUY", 2000, 10, 9, day=2), F("SELL", 1600, 5, 10, fee_rate=0)]
        rows = coin_pnl.realized_by_day(fills)[D]
        self.assertEqual(rows[0][3], 1500)
        # 남은 20개 원가 30000 + 매수수수료 15 중 1/4 = 7503.75
        self.assertEqual(rows[0][7], round(8000 - 7500 - 3.75))

    def test_fills_of_one_order_are_one_row(self):
        fills = [F("BUY", 100, 10, 9, fee_rate=0), F("SELL", 110, 4, 10, uid="o", fee_rate=0),
                 F("SELL", 120, 6, 10, uid="o", fee_rate=0)]
        rows = coin_pnl.realized_by_day(fills)[D]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][2], rows[0][4], rows[0][7]), (10, 116, 160))

    def test_unknown_cost_quantity_is_excluded(self):
        fills = [F("BUY", 100, 5, 9, fee_rate=0), F("SELL", 110, 8, 10, fee_rate=0)]
        rows = coin_pnl.realized_by_day(fills)[D]
        self.assertEqual((rows[0][2], rows[0][7]), (5, 50))
        self.assertEqual(coin_pnl.realized_by_day([F("SELL", 110, 8, 10)]), {})

    def test_summarize_zero_days_and_return(self):
        days = coin_pnl.realized_by_day([F("BUY", 100, 10, 9, day=20, fee_rate=0),
                                         F("SELL", 110, 5, 10, day=27, fee_rate=0)])
        s = coin_pnl.summarize(days, datetime(2026, 12, 28, 12, tzinfo=KST))
        self.assertEqual((s["pnl_basis"], s["day_pnl"], s["day_ret"]), ("realized", 0, 0.0))
        self.assertEqual(s["day_pnl_history"]["2026-12-27"], 50)
        self.assertEqual(list(s["day_detail_history"]), ["2026-12-27"])
        self.assertEqual(len(s["day_pnl_history"]), 90)


class TestLedger(unittest.TestCase):
    def test_market_order_needs_no_detail_call_and_is_cached(self):
        order = {"uuid": "m1", "market": "KRW-XRP", "side": "bid", "ord_type": "price", "executed_volume": "2",
                 "executed_funds": "2000", "paid_fee": "1", "created_at": "2026-12-28T09:00:00+09:00"}
        api = coin_pnl.upbit_api
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(coin_pnl, "LEDGER_FILE", Path(tmp) / "l.json"), \
             patch.object(coin_pnl, "HISTORY_START", datetime.now(KST) - timedelta(days=1)), \
             patch.object(coin_pnl, "API_GAP", 0), \
             patch.object(api, "get_pending_orders_raw", return_value=[]), \
             patch.object(api, "get_order_fills", side_effect=AssertionError("상세조회 불필요")), \
             patch.object(api, "get_closed_orders_range",
                          side_effect=lambda st, s, e: [order] if st == "cancel" else []):
            first = coin_pnl.sync_ledger()
            again = coin_pnl.sync_ledger()
        self.assertEqual(len(first), 1)
        self.assertEqual(first, again)
        self.assertEqual((first[0]["price"], first[0]["side"]), (1000, "BUY"))


if __name__ == "__main__":
    unittest.main()
