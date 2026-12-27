"""
코인 잔고 조회 잡 — Upbit 계좌 잔고를 Gist coin_account.json 에 저장
+ 업비트 실제 체결 내역을 trader_trades.json에 통합 기록 (reconcile)
"""
import logging
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
import upbit_api
import gist_writer
import coin_pnl

load_dotenv()
KST = timezone(timedelta(hours=9))
logging.basicConfig(level=logging.INFO, format="%(asctime)s KST %(levelname)s %(message)s")
logging.Formatter.converter = lambda *args: datetime.now(KST).timetuple()
logger = logging.getLogger(__name__)


def _reconcile_trades():
    """업비트 실제 체결 전체(그리드/스캘핑 잡 + 업비트 앱 수동주문 포함)를
    조회해서 아직 trader_trades.json에 없는 체결만 uuid 기준 중복 없이 추가.
    job_balance.py(주식, KIS 체결 통합기록)와 동일한 역할 — 이게 없어서 스캘핑
    외(그리드/수동) 코인 매도가 거래내역/챗봇 조회에서 통째로 누락되고
    있었음(2026-08-10 확인)."""
    try:
        orders = upbit_api.get_closed_orders(state="done", limit=100)
        # 시장가 매수는 체결된 뒤 state=cancel 로 끝난다(잔여 예약금 취소) — done 만 보면 통째로 누락(2026-12-27 확인)
        orders += upbit_api.get_closed_orders(state="cancel", limit=100)
    except Exception as e:
        logger.warning("업비트 체결조회 실패, 거래내역 반영 건너뜀: %s", e)
        return
    if not orders:
        return

    existing = gist_writer._read_trades("coin")
    known = {t.get("order_no") for t in existing if t.get("order_no")}

    new_count = 0
    for o in orders:
        uid = o["uuid"]
        if not uid or uid in known:
            continue
        try:
            detail = upbit_api.get_order_detail(uid)
        except Exception as e:
            logger.warning("주문 상세조회 실패 %s: %s", uid, e)
            continue
        if detail["executed_volume"] <= 0:
            continue
        market = detail["market"] or o["market"]

        # 체결 실제 시각을 안 넘기면 log_trade()가 "지금(기록 시점)"으로 찍어서
        # 실제와 다른 시각으로 보임(2026-08-10 실측: 09시대 체결이 12시대로 잘못
        # 표시된 원인 — job_balance.py와 동일한 버그를 코인 쪽도 갖고 있었음).
        #
        # o["created_at"](주문을 "낸" 시각, get_closed_orders 응답)이 아니라
        # detail["filled_at"](trades[]의 실제 체결시각, get_order_detail 응답)을
        # 써야 함 — 지정가 주문은 이 둘이 크게 벌어질 수 있고, 특히 그리드매매는
        # 매도 주문을 걸어두고 한참 뒤에 체결되는 구조라 created_at을 쓰면 거래
        # 시각이 완전히 틀어짐(2026-08-23 실측: 01:48에 낸 매도주문이 실제로는
        # 05:09에 체결됐는데 01:48로 기록되고 있었음 — 대시보드 시스템 트레이딩
        # 내역이 봇의 그리드 손익 기록과 어긋나는 근본 원인이었음).
        trade_date = trade_time = None
        try:
            dt = datetime.fromisoformat(detail.get("filled_at", ""))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(KST)
            trade_date = dt.strftime("%Y-%m-%d")
            trade_time = dt.strftime("%H:%M")
        except Exception as e:
            logger.warning("체결시각 파싱 실패(%s) — 기록시점으로 대체: %s", uid, e)

        gist_writer.log_trade(
            ticker=market,
            name=upbit_api.COIN_NAMES.get(market, market),
            trade_type="buy" if detail["side"] == "bid" else "sell",
            price=detail["avg_price"],
            qty=detail["executed_volume"],
            order_no=uid,
            trade_date=trade_date,
            trade_time=trade_time,
        )
        new_count += 1

    if new_count:
        gist_writer.flush_trades()
        logger.info("코인 거래내역 Gist 반영: 신규 체결 %d건", new_count)


def run():
    try:
        bal = upbit_api.get_balance()
        try:
            bal["pending_orders"] = upbit_api.get_pending_orders()
        except Exception as e:
            logger.warning("미체결 주문 조회 실패: %s", e)
            bal["pending_orders"] = []
        # 당일손익 — 주식(job_balance.analyze_day)과 같은 방식: 업비트 실제 체결 기준 현금흐름 + 보유 평가변동
        # (2026-12-27). 예전 /api/coin-today 는 잡 장부의 '매도 실현손익'만 합산해 수동주문·미실현·
        # 수수료가 빠져 있었다. 날짜별 이력은 이전 coin_account.json 에서 이어받는다.
        prev = None
        try:
            prev = gist_writer._read_gist_file("coin_account.json")
            bal.update(coin_pnl.compute_today_and_yesterday(
                bal["holdings"], prev if isinstance(prev, dict) else {}))
        except Exception as e:
            logger.warning("코인 당일손익 계산 실패(잔고만 갱신): %s", e)
            if isinstance(prev, dict):   # 실패해도 기존 이력은 유지
                for k in ("day_pnl", "day_pnl_basis", "day_pnl_history", "day_detail_history", "day_pnl_final"):
                    if k in prev:
                        bal[k] = prev[k]
        ok  = gist_writer._write_gist({"coin_account.json": bal})
        logger.info("코인 잔고 Gist 업데이트 %s — KRW %s원  보유 %d종  미체결 %d건  당일손익 %s원",
                    "완료" if ok else "실패",
                    f"{bal['krw']:,.0f}", len(bal['holdings']), len(bal.get("pending_orders", [])),
                    f"{bal['day_pnl']:+,}" if isinstance(bal.get("day_pnl"), (int, float)) else "-")
    except Exception as e:
        logger.error("코인 잔고 업데이트 실패: %s", e)

    try:
        _reconcile_trades()
    except Exception as e:
        logger.warning("거래내역 반영 건너뜀: %s", e)


if __name__ == "__main__":
    run()
