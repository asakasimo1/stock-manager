"""
job_stock_grid.py / job_balance.py 회귀 테스트 (2026-12-26).

12/23~12/24 두산에너빌리티 그리드에서 확인된 실사고를 그대로 재현한다:
  1) 미체결에서 사라진 주문(15:30 KRX 마감 등)을 체결로 오판해 가짜 수익 기록
  2) 장부엔 있지만 계좌엔 없는 '유령 고아물량'을 옛 가격에 지정가 매도
  3) 재배치가 lower/upper를 넓혀서 범위 이탈 타이머가 계속 리셋됨
  4) 재배치가 현재가보다 높은 가격으로 매수를 옮김(즉시 시장가 체결)
  5) 당일손익이 장부 기준이라 실제와 다름
kis_api의 네트워크 함수만 mock하고 round_price 등 순수 계산은 실제 구현을 쓴다.
실행: python3 -m unittest test_stock_grid -v
"""
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import job_stock_grid as jsg
import job_balance
import kis_api

KST = timezone(timedelta(hours=9))
TODAY = datetime.now(KST).strftime("%Y-%m-%d")


def make_job(grids, **kw):
    job = {"ticker": "034020", "name": "두산에너빌리티", "status": "active", "grid_pct": 1,
           "krw_per_grid": 70000, "lower_price": 53900, "upper_price": 56000,
           "grids": grids, "total_profit_krw": 0, "trade_count": 0, "trade_history": []}
    job.update(kw)
    return job


def g(level, state="idle", order_no="", qty=0, buy=0, sell=0, order_date=None):
    return {"level": level, "state": state, "order_no": order_no, "org_no": "91254", "qty": qty,
            "last_buy_price": buy, "last_sell_price": sell, "order_date": order_date or TODAY}


def ex_row(order_no, side, price, qty=1, ticker="034020"):
    return {"order_no": order_no, "ticker": ticker, "name": "두산에너빌리티", "side": side,
            "qty": qty, "price": price, "time": "153500", "excg_cd": ""}


class GridTestBase(unittest.TestCase):
    def setUp(self):
        jsg._exec_cache.update(at=0.0, date="", map=None)
        jsg._vanished_since.clear()
        jsg._pending_cache.clear()
        jsg._pending_fetched_at = 0.0
        self.orders = []
        self.pending = []
        self.executions = []
        self.balance = {"cash": 100000, "total_eval": 0, "holdings": []}

        def place(ticker, side, qty, price=0, order_type="market"):
            self.orders.append((side, qty, price, order_type))
            return {"order_no": f"N{len(self.orders):04d}", "org_no": "91254"}

        patches = [
            patch.object(jsg.time, "sleep", lambda *_: None),
            patch.object(jsg.notify, "send", lambda *a, **k: None),
            patch.object(jsg.kis_api, "is_any_market_open", lambda: True),
            patch.object(jsg.kis_api, "place_order", side_effect=place),
            patch.object(jsg.kis_api, "get_pending_orders", side_effect=lambda: list(self.pending)),
            patch.object(jsg.kis_api, "get_daily_executions", side_effect=lambda d=None: list(self.executions)),
            patch.object(jsg.kis_api, "get_balance", side_effect=lambda: self.balance),
            patch.object(jsg.kis_api, "cancel_order", lambda *a, **k: True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def expire_wait(self):
        """EXPIRE_CONFIRM_SEC 경과를 흉내 — 이미 본 '사라짐' 기록을 과거로 돌린다."""
        for k in list(jsg._vanished_since):
            jsg._vanished_since[k] -= jsg.EXPIRE_CONFIRM_SEC + 1


class TestFillVerification(GridTestBase):
    def test_vanished_sell_without_execution_is_not_booked_as_profit(self):
        """12/24 15:35 재현: 15:05에 낸 매도 주문이 15:30에 소멸 — 체결 아님."""
        job = make_job([g(54900, "sell_waiting", "S1", 1, 54900, 55500)])
        jsg.process_grid(job, 55000)           # 1차: 판단 보류(체결내역 반영 지연 대비)
        self.assertEqual(job["trade_history"], [])
        self.assertEqual(self.orders, [])
        self.expire_wait()
        jsg.process_grid(job, 55000)           # 2차: 만료 판정 → 같은 가격으로 매도 재등록
        self.assertEqual(job["trade_history"], [])
        self.assertEqual(job["total_profit_krw"], 0)
        self.assertEqual(self.orders, [("SELL", 1, 55500, "limit")])
        self.assertEqual(job["grids"][0]["state"], "sell_waiting")

    def test_vanished_buy_without_execution_is_reregistered_not_sold(self):
        job = make_job([g(53900, "buy_waiting", "B1", 1, 53900)])
        jsg.process_grid(job, 55000)
        self.expire_wait()
        jsg.process_grid(job, 55000)
        self.assertEqual(self.orders, [("BUY", 1, 53900, "limit")])   # 매도 주문이 나가면 안 됨
        self.assertEqual(job["grids"][0]["state"], "buy_waiting")

    def test_sell_with_execution_books_real_price(self):
        self.executions = [ex_row("S1", "SELL", 55600)]
        job = make_job([g(54900, "sell_waiting", "S1", 1, 54900, 55500)])
        jsg.process_grid(job, 55600)
        self.assertEqual(len(job["trade_history"]), 1)
        h = job["trade_history"][0]
        self.assertEqual(h["sell_price"], 55600)          # 장부 목표가(55,500)가 아니라 실체결가
        expected = (55600 * (1 - kis_api.SELL_FEE) - 54900 * (1 + kis_api.BUY_FEE))
        self.assertAlmostEqual(h["profit"], round(expected, 2), places=1)
        self.assertEqual(self.orders[0][0], "BUY")        # 같은 격자에 재매수 등록

    def test_buy_with_execution_uses_real_price_for_sell_target(self):
        self.executions = [ex_row("B1", "BUY", 53800)]
        job = make_job([g(53900, "buy_waiting", "B1", 1, 53900), g(54400)])
        jsg.process_grid(job, 54000)
        self.assertEqual(job["grids"][0]["last_buy_price"], 53800)
        side, qty, price, _ = self.orders[0]
        self.assertEqual(side, "SELL")
        self.assertGreaterEqual(price, kis_api.round_price(53800 * 1.01))

    def test_execution_query_failure_defers_decision(self):
        job = make_job([g(54900, "sell_waiting", "S1", 1, 54900, 55500)])
        with patch.object(jsg.kis_api, "get_daily_executions", side_effect=RuntimeError("boom")):
            self.expire_wait()
            jsg.process_grid(job, 55000)
        self.assertEqual(job["trade_history"], [])
        self.assertEqual(self.orders, [])

    def test_still_pending_order_untouched(self):
        self.pending = [{"order_no": "S1", "org_no": "91254", "excg_id": "NXT"}]
        job = make_job([g(54900, "sell_waiting", "S1", 1, 54900, 55500)])
        jsg.process_grid(job, 55000)
        self.assertEqual(self.orders, [])
        self.assertEqual(job["trade_history"], [])


class TestOrphans(GridTestBase):
    def test_phantom_orphan_is_cleared_not_sold(self):
        """장부엔 1주가 있지만 계좌엔 없음 → 매도 주문을 내지 않고 장부에서 정리."""
        self.balance = {"cash": 1, "total_eval": 0, "holdings": []}
        job = make_job([g(52200, "idle", "", 1, 52200, 52700)])
        jsg.process_grid(job, 57700)
        self.assertEqual([o for o in self.orders if o[0] == "SELL"], [])
        self.assertNotEqual(job["grids"][0]["state"], "sell_waiting")
        self.assertEqual(job["grids"][0]["last_sell_price"], 0)      # 옛 목표가(52,700) 폐기

    def test_real_orphan_sells_above_current_price(self):
        """실제 보유가 있으면 매도 등록하되, 옛 목표가(52,700)가 아니라 현재가 +1격자 이상."""
        self.balance = {"cash": 1, "total_eval": 0,
                        "holdings": [{"ticker": "034020", "qty": 1}]}
        job = make_job([g(52250, "idle", "", 1, 52250, 52700)])
        jsg.process_grid(job, 57700)
        sells = [o for o in self.orders if o[0] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertGreaterEqual(sells[0][2], kis_api.round_price(57700 * 1.01))

    def test_orphan_not_double_counted_with_registered_sell(self):
        """이미 매도 격자에 배정된 1주는 고아물량 판정에서 제외(자유 물량 0 → 정리)."""
        self.pending = [{"order_no": "S1", "org_no": "91254", "excg_id": "NXT"}]
        self.balance = {"cash": 1, "total_eval": 0, "holdings": [{"ticker": "034020", "qty": 1}]}
        job = make_job([g(54900, "sell_waiting", "S1", 1, 54900, 55500),
                        g(52250, "idle", "", 1, 52250, 52700)])
        jsg.process_grid(job, 55000)
        self.assertEqual([o for o in self.orders if o[0] == "SELL"], [])
        phantom = [x for x in job["grids"] if x["level"] == 52200][0]
        self.assertEqual(phantom["last_sell_price"], 0)  # 유령 수량·옛 목표가 정리됨
        self.assertNotEqual(phantom["state"], "sell_waiting")

    def test_invalid_tick_level_is_normalized(self):
        job = make_job([g(52250)])
        jsg.process_grid(job, 55000)
        self.assertEqual(job["grids"][0]["level"], 52200)
        self.assertEqual(self.orders[0], ("BUY", 1, 52200, "limit"))


class TestRebalanceAndRange(GridTestBase):
    def test_rebalance_never_widens_range(self):
        """12/23 재현: 재배치가 돌아도 lower/upper는 그대로 → 이탈 타이머가 리셋되지 않는다."""
        self.pending = [{"order_no": "B1", "org_no": "91254", "excg_id": "NXT"}]
        job = make_job([g(50100, "buy_waiting", "B1", 1, 50100), g(55300), g(55800)],
                       lower_price=50100, upper_price=55800)
        jsg.process_grid(job, 57000)
        self.assertEqual(job["lower_price"], 50100)
        self.assertEqual(job["upper_price"], 55800)

    def test_rebalance_does_not_place_buy_above_market(self):
        self.pending = [{"order_no": "B1", "org_no": "91254", "excg_id": "NXT"}]
        job = make_job([g(50100, "buy_waiting", "B1", 1, 50100), g(55300), g(55800), g(56300)],
                       lower_price=50100, upper_price=56300)
        jsg.process_grid(job, 52300)                      # 사다리 최상단(56,300)이 현재가보다 훨씬 위
        buys = [o for o in self.orders if o[0] == "BUY"]
        self.assertTrue(all(o[2] < 52300 for o in buys), buys)
        self.assertTrue(all(gr["level"] <= 56300 for gr in job["grids"]))   # 55,300 이상으로 옮기지 않음

    def test_out_of_range_timer_runs_and_reinit_triggers(self):
        job = make_job([g(53900), g(54400), g(54900), g(55400), g(56000)],
                       lower_price=53900, upper_price=56000, auto_reinit_minutes=10)
        self.assertTrue(jsg._check_out_of_range(job, 57500))           # 상단 돌파 → 타이머 시작
        self.assertTrue(job["out_of_range_since"])
        past = (datetime.now(KST) - timedelta(minutes=11)).strftime("%Y-%m-%d %H:%M")
        job["out_of_range_since"] = past
        self.assertTrue(jsg._check_out_of_range(job, 57500))
        self.assertEqual(job["status"], "reinit")
        self.assertLess(job["lower_price"], 57500)
        self.assertGreater(job["upper_price"], 57500)


class TestDayPnl(unittest.TestCase):
    def test_2026_12_24_real_data(self):
        """12/24 실제 KIS 체결 30건(매수 16/매도 14, 매수금액 901,800 / 매도금액 790,800) +
        종가 보유 2주(전일종가 56,000 → 55,000). 장부 기준은 +5,371원이었다."""
        buys = [56300, 57300, 56800, 57300, 57300, 57300, 57300, 56800, 56800, 56300, 56300, 56300,
                55000, 54900, 54900, 54900]
        sells = [57200, 57200, 57300, 57100, 57200, 56800, 56800, 56700, 56300, 56300, 56000, 56100,
                 54900, 54900]
        self.assertEqual(sum(buys), 901800)
        self.assertEqual(sum(sells), 790800)
        execs = [ex_row(f"B{i}", "BUY", p) for i, p in enumerate(buys)] + \
                [ex_row(f"S{i}", "SELL", p) for i, p in enumerate(sells)]
        holdings = [{"ticker": "034020", "qty": 2, "eval_price": 55000, "prev_close": 56000,
                     "bfdy_close_diff": -1000}]
        pnl = job_balance.calc_day_pnl(holdings, execs)
        expected = 790800 * (1 - kis_api.SELL_FEE) - 901800 * (1 + kis_api.BUY_FEE) + 2 * 55000
        self.assertAlmostEqual(pnl, expected, places=3)
        self.assertLess(pnl, 0)                       # 장부의 +5,371원이 아니라 손실
        self.assertAlmostEqual(pnl, -2677, delta=2)

    def test_holding_without_trades_uses_prev_close_diff(self):
        holdings = [{"ticker": "005930", "qty": 3, "eval_price": 70000, "prev_close": 69000,
                     "bfdy_close_diff": 1000}]
        self.assertEqual(job_balance.calc_day_pnl(holdings, []), 3000)

    def test_buy_and_sell_same_day_round_trip(self):
        execs = [ex_row("B1", "BUY", 10000, 10, "111111"), ex_row("S1", "SELL", 10100, 10, "111111")]
        pnl = job_balance.calc_day_pnl([], execs)
        expected = 101000 * (1 - kis_api.SELL_FEE) - 100000 * (1 + kis_api.BUY_FEE)
        self.assertAlmostEqual(pnl, expected, places=3)


class TestDayDetail(unittest.TestCase):
    def test_pairs_plus_unrealized_equals_total(self):
        """전일 보유 1주(전일종가 100,000) + 당일 매수 1주(102,000) → 매도 1주(103,000), 장마감 보유 1주(시세 104,000)."""
        execs = [dict(ex_row("B1", "BUY", 102000), time="090000"), dict(ex_row("S1", "SELL", 103000), time="100000")]
        holdings = [{"ticker": "034020", "qty": 1, "eval_price": 104000, "prev_close": 100000}]
        total, rows = job_balance.analyze_day(holdings, execs)
        sf, bf = kis_api.SELL_FEE, kis_api.BUY_FEE
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][3], 100000)                      # 전일 보유분(전일종가)과 먼저 짝
        realized = sum(r[7] for r in rows)
        unrealized = 104000 - 102000 * (1 + bf)                   # 남은 당일 매수분
        self.assertAlmostEqual(total, realized + unrealized, delta=1)
        self.assertAlmostEqual(total, 103000 * (1 - sf) - 102000 * (1 + bf) + 104000 - 100000, places=3)

    def test_pair_fields(self):
        execs = [dict(ex_row("B1", "BUY", 10000, 2, "111111"), time="091500"),
                 dict(ex_row("S1", "SELL", 10100, 2, "111111"), time="101500")]
        total, rows = job_balance.analyze_day([], execs)
        self.assertEqual(rows[0][:7], ["111111", "두산에너빌리티", 2, 10000, 10100, "09:15", "10:15"])
        self.assertAlmostEqual(rows[0][7], round((10100 * (1 - kis_api.SELL_FEE) - 10000 * (1 + kis_api.BUY_FEE)) * 2), delta=1)
        self.assertAlmostEqual(total, rows[0][7], delta=1)


class TestFundsLimit(GridTestBase):
    def setUp(self):
        super().setUp()
        self.attempts = 0

        def reject(*a, **k):
            self.attempts += 1
            raise RuntimeError("주문 실패 [BUY]: 주문가능금액을 초과 했습니다")
        jsg.kis_api.place_order.side_effect = reject

    def test_stops_after_three_failures(self):
        job = make_job([g(54000), g(54500)])
        for _ in range(6):
            jsg.process_grid(job, 55000)
        self.assertEqual(self.attempts, 3)
        self.assertTrue(job["buy_paused"])
        self.assertEqual(job["status"], "stopped")

    def test_keeps_sell_order_when_holding(self):
        self.pending = [{"order_no": "S1"}]
        job = make_job([g(54000), g(55500, "sell_waiting", "S1", 1, 55500, 56100)])
        for _ in range(5):
            jsg.process_grid(job, 55000)
        self.assertEqual(self.attempts, 3)
        self.assertEqual(job["status"], "active")
        self.assertEqual(job["grids"][-1]["order_no"], "S1")


    def test_sold_quantity_is_cleared_when_rebuy_fails(self):
        self.executions = [ex_row("S1", "SELL", 55500)]
        self.balance = {"cash": 0, "total_eval": 0,
                        "holdings": [{"ticker": "034020", "qty": 5, "sellable_qty": 5}]}
        job = make_job([g(54900, "sell_waiting", "S1", 1, 54900, 55500)])
        for _ in range(4):
            jsg.process_grid(job, 55000)
        self.assertEqual(len(job["trade_history"]), 1)
        self.assertEqual(job["grids"][0]["qty"], 0)
        self.assertEqual(job["status"], "stopped")


class TestBalanceSaveThrottle(unittest.TestCase):
    def test_price_only_change_is_throttled(self):
        job_balance._last_save.update(sig=None, at=0.0)
        data = {"cash": 1, "total_eval": 10, "holdings": [], "pending_orders": []}
        with patch.object(job_balance.gist_writer, "_write_gist", return_value=True) as w:
            job_balance._save_account(data)
            job_balance._save_account({**data, "total_eval": 11})
            self.assertEqual(w.call_count, 1)
            job_balance._save_account({**data, "cash": 2})
            self.assertEqual(w.call_count, 2)


class TestSaveFailure(unittest.TestCase):
    def test_no_trading_until_saved(self):
        import tempfile, pathlib
        tmp = pathlib.Path(tempfile.mkdtemp()) / "unsaved.json"
        remote = [{"ticker": "069500", "created_at": "c", "status": "active", "grids": []}]
        placed = []

        def init(job, carried=None):
            placed.append(1)
            job["grids"] = [g(79900, "buy_waiting", "B1", 1)]
        with patch.object(jsg, "UNSAVED_FILE", tmp), patch.object(jsg.notify, "send", lambda *a: None), \
             patch.object(jsg.kis_api, "_is_krx_call_auction", lambda: False), \
             patch.object(jsg, "initialize_grid", init), \
             patch.object(jsg.gist_writer, "_read_gist_file", lambda f: [dict(j) for j in remote]), \
             patch.object(jsg.gist_writer, "_write_gist", return_value=False) as write:
            jsg.main()
            jsg.main()
            self.assertEqual(len(placed), 1)
            self.assertTrue(tmp.exists())
            write.return_value = True
            with patch.object(jsg, "process_grid", return_value=False), \
                 patch.object(jsg.kis_api, "get_price", return_value={"stck_prpr": "80000"}), \
                 patch.object(jsg, "_check_out_of_range", return_value=False):
                jsg.main()
            self.assertFalse(tmp.exists())
            saved = write.call_args[0][0]["stock_grid_jobs.json"]
            self.assertEqual(saved[0]["grids"][0]["order_no"], "B1")


if __name__ == "__main__":
    unittest.main()
