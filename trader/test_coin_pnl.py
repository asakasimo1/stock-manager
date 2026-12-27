"""
coin_pnl.py 회귀 테스트 (2026-12-27) — 코인 일일손익을 주식처럼 '체결 기준 현금흐름 + 보유 평가변동'으로.
실행: python3 -m unittest test_coin_pnl -v
"""
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import coin_pnl

KST = timezone(timedelta(hours=9))


def T(side, price, qty, hh, mm=0, fee_rate=0.0005, tk="KRW-XRP", day=(2026, 12, 27)):
    return {"ticker": tk, "side": side, "price": price, "qty": qty,
            "fee": price * qty * fee_rate, "ts": datetime(*day, hh, mm, tzinfo=KST)}


class TestAnalyzeDay(unittest.TestCase):
    def test_no_trades_is_price_change_only(self):
        pnl, rows, sq = coin_pnl.analyze_day([], {"KRW-XRP": 100.0}, {"KRW-XRP": 1100.0}, {"KRW-XRP": 1000.0})
        self.assertAlmostEqual(pnl, 10000)
        self.assertEqual(rows, [])
        self.assertAlmostEqual(sq["KRW-XRP"], 100.0)

    def test_buy_then_sell_same_day_matches_cash_flow(self):
        # 시작 0개. 1000원에 10개 매수 → 1100원에 10개 매도. 마감 0개.
        trades = [T("BUY", 1000, 10, 9), T("SELL", 1100, 10, 15)]
        pnl, rows, _ = coin_pnl.analyze_day(trades, {}, {}, {"KRW-XRP": 1000.0})
        fee = 1000 * 10 * 0.0005 + 1100 * 10 * 0.0005
        self.assertAlmostEqual(pnl, 1100 * 10 - 1000 * 10 - fee)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][5:7], ["09:00", "15:00"])
        self.assertEqual(rows[0][7], round(pnl))

    def test_carried_position_sold_uses_start_price(self):
        # 어제부터 10개 보유(시작가 1000). 오늘 1050에 4개 매도, 6개 남음(마감가 1040).
        trades = [T("SELL", 1050, 4, 10)]
        pnl, rows, sq = coin_pnl.analyze_day(trades, {"KRW-XRP": 6.0}, {"KRW-XRP": 1040.0}, {"KRW-XRP": 1000.0})
        sell_fee = 1050 * 4 * 0.0005
        expected = (1050 * 4 - sell_fee) + 6 * 1040 - 10 * 1000
        self.assertAlmostEqual(pnl, expected)
        self.assertAlmostEqual(sq["KRW-XRP"], 10.0)
        self.assertEqual(rows[0][3], 1000)        # 전일 보유분은 시작가가 매수가
        self.assertEqual(rows[0][7], round((1050 - 1050 * 0.0005 - 1000) * 4))

    def test_buy_only_day_counts_mark_to_market(self):
        trades = [T("BUY", 1000, 10, 9)]
        pnl, rows, sq = coin_pnl.analyze_day(trades, {"KRW-XRP": 10.0}, {"KRW-XRP": 990.0}, {"KRW-XRP": 1000.0})
        self.assertAlmostEqual(pnl, 10 * 990 - 1000 * 10 - 1000 * 10 * 0.0005)
        self.assertEqual(rows, [])
        self.assertAlmostEqual(sq["KRW-XRP"], 0.0)

    def test_missing_start_price_falls_back_to_first_trade(self):
        trades = [T("BUY", 1000, 10, 9)]
        pnl, _, _ = coin_pnl.analyze_day(trades, {"KRW-XRP": 10.0}, {"KRW-XRP": 1000.0}, {})
        self.assertAlmostEqual(pnl, -5.0)   # 수수료만큼만 손해

    def test_multiple_tickers_sum(self):
        trades = [T("BUY", 100, 50, 9, tk="KRW-A"), T("SELL", 110, 50, 12, tk="KRW-A")]
        pnl, rows, _ = coin_pnl.analyze_day(trades, {"KRW-B": 2.0}, {"KRW-B": 500.0},
                                            {"KRW-A": 100.0, "KRW-B": 480.0})
        a = 110 * 50 - 100 * 50 - (100 * 50 + 110 * 50) * 0.0005
        self.assertAlmostEqual(pnl, a + 2 * (500 - 480))


class TestComputeTodayAndYesterday(unittest.TestCase):
    def test_finalizes_yesterday_once_and_keeps_history(self):
        now = datetime.now(KST)
        today = now.strftime("%Y-%m-%d"); yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        t0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        holdings = [{"ticker": "KRW-XRP", "name": "리플", "qty": 10.0, "cur_price": 1100.0}]
        # 어제 23시에 1000원에 10개 매수(체결 직후라 어제 시작 보유 0개)
        y_trade = {"ticker": "KRW-XRP", "side": "BUY", "price": 1000.0, "qty": 10.0, "fee": 5.0,
                   "ts": t0 - timedelta(hours=1)}

        def px(tk, when):   # 어제 0시 1000, 오늘 0시 1050
            return 1050.0 if when >= t0 else 1000.0

        prev = {"day_pnl_history": {"2026-01-01": 5}, "day_pnl_final": []}
        with patch.object(coin_pnl, "fetch_trades", return_value=[y_trade]), \
             patch.object(coin_pnl, "price_at", side_effect=px):
            r = coin_pnl.compute_today_and_yesterday(holdings, prev)
        # 오늘: 체결 없음, 10개 보유 1050→1100 = +500
        self.assertEqual(r["day_pnl"], 500)
        self.assertEqual(r["day_pnl_history"][today], 500)
        # 어제: 매수 1000×10, 수수료 5, 마감(오늘0시)가 1050 → 10*1050 - 10000 - 5 = +495
        self.assertEqual(r["day_pnl_history"][yday], 495)
        self.assertIn(yday, r["day_pnl_final"])
        self.assertEqual(r["day_pnl_history"]["2026-01-01"], 5)
        self.assertEqual(r["day_pnl_basis"], "exec")

    def test_fetch_failure_falls_back_to_holdings_only(self):
        holdings = [{"ticker": "KRW-XRP", "name": "리플", "qty": 10.0, "cur_price": 1100.0}]
        with patch.object(coin_pnl, "fetch_trades", side_effect=RuntimeError("boom")), \
             patch.object(coin_pnl, "price_at", return_value=1000.0):
            r = coin_pnl.compute_today_and_yesterday(holdings, {})
        self.assertEqual(r["day_pnl"], 1000)
        self.assertEqual(r["day_pnl_basis"], "holdings_only")
        self.assertEqual(r["day_pnl_final"], [])   # 체결조회 실패 시 어제 확정 안 함


if __name__ == "__main__":
    unittest.main()
