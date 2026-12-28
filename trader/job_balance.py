"""
잔고 조회 잡 — workflow_dispatch로 즉시 실행 / 사이클 매매 후 자동 호출
KIS API에서 현재 잔고를 조회하여 Gist account_balance.json 업데이트
"""
import logging
import os
import time
from datetime import datetime, timezone, timedelta, date
from dotenv import load_dotenv
import kis_api
import gist_writer
import state_db

load_dotenv()
KST = timezone(timedelta(hours=9))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _get_balance_with_retry(tries: int = 3, delay: float = 2.0) -> dict:
    """KIS 잔고 조회 — 세션 레벨 재시도(kis_api._retry, total=3/backoff=0.3)로도
    흡수 못 하는 좀 더 긴 서버측 장애(500 연쇄, 커넥션 리셋 등)에 대비해 한 단계
    더 재시도. 실측(2026-06~08월 daemon_stock.log): '잔고 갱신 실패' 381건 —
    실패 시 그냥 넘어가고 다음 사이클(최대 1분 뒤)까지 대시보드가 그대로
    멈춰있던 게 "시스템 트레이딩 내역이 실시간으로 안 나온다"는 반복 피드백의
    원인이었음(2026-08-15). 여기서 몇 초 더 기다려서라도 성공률을 높이는 게,
    daemon_stock 사이클 하나를 통째로 놓치고 다음 분까지 기다리는 것보다 낫다."""
    last_err = None
    for attempt in range(tries):
        try:
            return kis_api.get_balance()
        except Exception as e:
            last_err = e
            if attempt < tries - 1:
                logger.warning("잔고 조회 실패(%d/%d) — %.0f초 후 재시도: %s", attempt + 1, tries, delay, e)
                time.sleep(delay)
    raise last_err


def _sync_positions(holdings: list):
    """KIS 잔고 기준으로 state_db positions 동기화
    - KIS에 없는 종목 → state_db에서 삭제 (매도 완료)
    - KIS에 있는데 state_db에 없는 종목 → 추가 (avg_price 기준 tp/sl 계산)
    """
    from strategy import load_strategy
    cfg, _ = load_strategy(os.getenv("STRATEGY", "optimized"))

    kis_tickers = {h["ticker"] for h in holdings}
    db_positions = state_db.get_positions()
    db_tickers = set(db_positions.keys())

    to_delete = db_tickers - kis_tickers
    for ticker in to_delete:
        state_db.delete_position(ticker)
        logger.info("포지션 동기화: %s 삭제 (KIS에 없음)", ticker)

    to_add = kis_tickers - db_tickers
    for h in holdings:
        if h["ticker"] in to_add:
            avg = h["avg_price"]
            pos = {
                "buy_price": avg,
                "qty":       h["qty"],
                "tp":        avg * (1 + cfg.take_profit),
                "sl":        avg * (1 + cfg.stop_loss),
                "buy_date":  date.today().isoformat(),
                "name":      h["name"],
            }
            state_db.upsert_position(h["ticker"], pos)
            logger.info("포지션 동기화: %s 추가", h["ticker"])

    if to_delete or to_add:
        logger.info("포지션 동기화 완료: 삭제 %d개, 추가 %d개", len(to_delete), len(to_add))
    else:
        logger.info("포지션 동기화: 변경 없음 (%d종목 일치)", len(kis_tickers))


def analyze_day(holdings: list, executions: list, prev_close_map: dict = None):
    """하루치 손익 분석 → (당일손익 합계, 실현 체결쌍 목록).

    당일손익 — 실제 체결(KIS 일별체결내역) 기준 현금흐름 방식 (2026-12-26).
      종목별: (당일 매도대금 - 매도수수료/세금) - (당일 매수대금 + 매수수수료)
              + 보유 평가금액(현재가) - 당일 시작 보유 평가금액(전일종가)
      체결이 없는 보유종목은 (전일대비증감 × 수량). 입출금과 무관하고 그리드 장부
      (trade_history)에 의존하지 않는다 — 장부는 체결 오판으로 가짜 수익이 쌓였었다
      (12/24: 장부 +5,371원 vs 실제 체결 기준 약 -2,700원).
    체결쌍 — 매도 체결을 FIFO로 매수(당일 매수 또는 전일 보유분=전일종가 기준)와 짝지은
      실현손익. [종목, 종목명, 수량, 매수가, 매도가, 매수시각, 매도시각, 손익].
    holdings: 장마감 시점 보유(ticker, qty, eval_price, prev_close). prev_close_map: 보유 안 하는
      종목의 전일종가(없으면 get_price로 조회, 실패 시 마지막 체결가).
    """
    sf, bf = kis_api.SELL_FEE, kis_api.BUY_FEE
    prev_close_map = prev_close_map or {}
    held = {h["ticker"]: h for h in holdings}
    execs = sorted(executions, key=lambda e: (e.get("time", ""), e["order_no"]))
    by: dict = {}
    for ex in execs:
        d = by.setdefault(ex["ticker"], {"buy_q": 0, "sell_q": 0, "buy_amt": 0.0, "sell_amt": 0.0,
                                         "last_price": ex["price"], "name": ex.get("name", "")})
        amt = ex["price"] * ex["qty"]
        if ex["side"] == "BUY":
            d["buy_q"] += ex["qty"]; d["buy_amt"] += amt
        else:
            d["sell_q"] += ex["qty"]; d["sell_amt"] += amt
        d["last_price"] = ex["price"]

    total = 0.0
    rows = []
    for t, h in held.items():
        if t not in by:
            total += h.get("bfdy_close_diff", 0) * h["qty"] if "bfdy_close_diff" in h \
                else (h["eval_price"] - h.get("prev_close", h["eval_price"])) * h["qty"]
    for t, d in by.items():
        h = held.get(t)
        end_q = h["qty"] if h else 0
        mark = h["eval_price"] if h else 0
        start_q = end_q - d["buy_q"] + d["sell_q"]
        if h and (h.get("prev_close") or "bfdy_close_diff" in h):
            prev = h.get("prev_close") or (h["eval_price"] - h.get("bfdy_close_diff", 0))
        elif prev_close_map.get(t):
            prev = prev_close_map[t]
        elif start_q > 0:
            try:
                prev = int(float(kis_api.get_price(t).get("stck_sdpr") or 0)) or d["last_price"]
            except Exception:
                prev = d["last_price"]
        else:
            prev = 0
        if start_q < 0:
            logger.warning("당일손익: %s 시작 보유수량 추정 %d주(음수) — 체결/잔고 시차 가능", t, start_q)
        net = d["sell_amt"] * (1 - sf) - d["buy_amt"] * (1 + bf)
        total += net + end_q * mark - start_q * prev

        # 체결쌍(FIFO) — 전일 보유분은 전일종가를 매수가로 본다(위 합계식과 동일한 기준)
        lots = [[prev, max(start_q, 0), "", False]] if start_q > 0 else []
        for ex in execs:
            if ex["ticker"] != t:
                continue
            hhmm = ex.get("time", "")[:4]
            hhmm = f"{hhmm[:2]}:{hhmm[2:]}" if len(hhmm) == 4 else ""
            if ex["side"] == "BUY":
                lots.append([ex["price"], ex["qty"], hhmm, True])
                continue
            need = ex["qty"]
            while need > 0 and lots:
                lot = lots[0]
                q = min(need, lot[1])
                cost = lot[0] * (1 + bf) if lot[3] else lot[0]
                rows.append([t, d["name"], q, int(lot[0]), ex["price"], lot[2], hhmm,
                             round((ex["price"] * (1 - sf) - cost) * q)])
                lot[1] -= q; need -= q
                if lot[1] == 0:
                    lots.pop(0)
    rows.sort(key=lambda r: (r[6], r[5]))
    return total, rows


def calc_day_pnl(holdings: list, executions: list) -> float:
    return analyze_day(holdings, executions)[0]


def _realized_summary(rows: list, today_str: str) -> dict:
    """실현손익 행 → 화면용 일자별 합계·상세. 상세 행 형식:
    [종목코드, 종목명, 수량, 매수가, 매도가, 매수시각, 매도시각, 손익, 수수료+세금]"""
    hist, detail = {today_str: 0}, {today_str: []}
    for r in rows:
        hist[r["date"]] = hist.get(r["date"], 0) + r["pnl"]
        detail.setdefault(r["date"], []).append(
            [r["ticker"], r["name"], r["qty"], r["buy_price"], r["sell_price"], "", "", r["pnl"], r["fee_tax"]])
    return {
        "pnl_basis": "realized",
        "day_pnl_history": {k: hist[k] for k in sorted(hist)},
        "day_detail_history": {k: detail[k] for k in sorted(detail)[-30:]},
    }


# GitHub의 Gist 저장 한도는 시간당 100회(2026-12-28 확인, gist_update). 매분 저장하면 다른
# 저장(그리드 주문번호 등)까지 막히므로, 내용이 바뀌면 바로·가격만 바뀌면 5분마다 저장한다.
SAVE_INTERVAL = 300
_last_save = {"sig": None, "at": 0.0}


def _signature(a: dict) -> str:
    """가격에 따라 흔들리는 값을 뺀 나머지 — 이게 같으면 급히 저장할 필요가 없다."""
    return repr((
        a.get("cash"), a.get("orderable_cash"), a.get("day_pnl"),
        sorted((h["ticker"], h["qty"], h["avg_price"]) for h in a.get("holdings", [])),
        sorted((o.get("order_no"), o.get("qty"), o.get("filled"), o.get("price"))
               for o in a.get("pending_orders", [])),
    ))


def _save_account(data: dict) -> str:
    sig = _signature(data)
    if sig == _last_save["sig"] and time.time() - _last_save["at"] < SAVE_INTERVAL:
        return "생략(변동 없음)"
    if gist_writer._write_gist({"account_balance.json": data}):
        _last_save.update(sig=sig, at=time.time())
        return "완료"
    return "실패"


def _reconcile_trades(executions=None):
    """오늘자 KIS 실제 체결 전체(자동매매 + MTS 등 수동 주문)를 조회해서
    아직 거래내역(trader_trades.json)에 없는 체결만 order_no 기준 중복 없이 추가.
    자동매매 각 잡이 개별적으로 log_trade()를 호출하지 않는 이유는, 여기서
    KIS 체결 이력을 단일 진실 공급원으로 삼아 이중 기록을 방지하기 위함.
    executions를 넘기면(main에서 이미 조회한 경우) 재조회하지 않는다."""
    if executions is None:
        try:
            executions = kis_api.get_daily_executions()
        except Exception as e:
            logger.warning("일별체결조회 실패, 거래내역 반영 건너뜀: %s", e)
            return

    if not executions:
        return

    # force_fresh=True — 여러 데몬이 공유하는 30초 캐시 때문에 방금 저장한
    # 체결이 여기 반영 안 된 스냅샷을 볼 수 있음(2026-08-20 실측: 비트맥스
    # 377030 체결 1건이 캐시 stale로 "새 체결"로 반복 오판돼 12번 중복 기록됨).
    # pending_order_nos()도 같이 합쳐서, 이 프로세스가 방금 log_trade()만 하고
    # 아직 flush 전인 order_no까지 중복방지 대상에 포함시킨다.
    existing = gist_writer._read_trades("stock", force_fresh=True)
    known_order_nos = {t.get("order_no") for t in existing if t.get("order_no")} | gist_writer.pending_order_nos()

    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    new_count = 0
    seen_this_pass = set()
    for ex in executions:
        order_no = ex.get("order_no")
        if not order_no or order_no in known_order_nos or order_no in seen_this_pass:
            continue
        seen_this_pass.add(order_no)
        # ex["time"]은 HHMMSS(체결 실제 시각) — 이걸 안 넘기면 log_trade()가
        # "지금(기록 시점)"으로 찍어서, 나중에 조회할 때 실제 체결시각과 다르게
        # 보임(2026-08-10 실측: 09시대 체결이 12시대 거래로 표시되는 버그 원인).
        raw_time = ex.get("time", "")
        trade_time = f"{raw_time[0:2]}:{raw_time[2:4]}" if len(raw_time) >= 4 else None
        gist_writer.log_trade(
            ticker=ex["ticker"],
            name=ex["name"],
            trade_type="buy" if ex["side"] == "BUY" else "sell",
            price=ex["price"],
            qty=ex["qty"],
            order_no=order_no,
            trade_date=today_str,
            trade_time=trade_time,
        )
        new_count += 1

    if new_count:
        gist_writer.flush_trades()
        logger.info("거래내역 Gist 반영: 신규 체결 %d건 (자동+수동 포함)", new_count)


def main():
    logger.info("잔고 조회 시작")
    try:
        bal = _get_balance_with_retry()
        # 당일손익은 실제 체결(KIS 일별체결내역) 기준 현금흐름 방식 — calc_day_pnl() 참고.
        # (예전 방식: 보유종목 전일종가 대비 평가변동 + 그리드 장부 실현손익 → 장부가
        # 체결 오판으로 틀려 있어 실제와 어긋났음.)
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        executions = None
        try:
            executions = kis_api.get_daily_executions()
        except Exception as e:
            logger.warning("일별체결조회 실패 — 당일손익은 보유종목 전일대비만으로 계산: %s", e)
        # 손익은 매도까지 끝난 거래의 실현손익만(수수료·세금 차감, KIS 계산값) — 보유분의
        # 평가 변동은 넣지 않는다(평가손익 항목이 따로 있음).
        now = datetime.now(KST)
        try:
            realized = kis_api.get_realized_profit((now - timedelta(days=90)).strftime("%Y%m%d"),
                                                   now.strftime("%Y%m%d"))
        except Exception as e:
            logger.warning("실현손익 조회 실패 — 직전 값 유지: %s", e)
            realized = None
        bfdy_total_eval = bal.get("bfdy_total_eval", 0)

        try:
            pending_orders = kis_api.get_pending_orders()
        except Exception as e:
            logger.warning("미체결 주문 조회 실패: %s", e)
            pending_orders = []

        try:
            orderable_cash = kis_api.get_orderable_cash()
        except Exception as e:
            logger.warning("매수가능금액 조회 실패: %s", e)
            orderable_cash = None

        now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
        account_data = {
            "updated_at": now_kst,
            "cash":       bal["cash"],            # 예수금총액(결제 전 매수대금 미차감)
            "orderable_cash": orderable_cash,     # 실제 매수 가능 금액(화면 표시용)
            "total_eval": bal["total_eval"],
            "holdings": [
                {
                    "ticker":     h["ticker"],
                    "name":       h["name"],
                    "qty":        h["qty"],
                    "avg_price":  h["avg_price"],
                    "eval_price": h["eval_price"],
                    "pnl_pct":    round(h["pnl_pct"], 2),
                    "pnl":        h.get("pnl", 0),  # 수수료+세금 포함 평가손익(원) — kis_api.get_balance()에서 계산됨
                    "eval_amt":   h["eval_price"] * h["qty"],
                    "buy_amt":    h["avg_price"] * h["qty"],
                }
                for h in bal["holdings"]
            ],
            "pending_orders": pending_orders,
        }
        if realized is not None:
            account_data.update(_realized_summary(realized, today_str))
        else:
            try:
                prev = gist_writer._read_gist_file("account_balance.json") or {}
            except Exception:
                prev = {}
            same = prev.get("pnl_basis") == "realized"
            account_data["pnl_basis"] = "realized" if same else None
            account_data["day_pnl_history"] = prev.get("day_pnl_history", {}) if same else {}
            account_data["day_detail_history"] = prev.get("day_detail_history", {}) if same else {}
        daily_pnl = account_data["day_pnl_history"].get(today_str, 0)
        day_ret = round(daily_pnl / bfdy_total_eval * 100, 2) if bfdy_total_eval else 0
        account_data["day_pnl"], account_data["day_ret"] = daily_pnl, day_ret
        saved = _save_account(account_data)
        logger.info("잔고 Gist 업데이트 %s — 보유 %d종목  당일손익 %s원 (%+.2f%%)  미체결 %d건",
                    saved, len(bal["holdings"]), f"{daily_pnl:+,.0f}", day_ret, len(pending_orders))
        for h in bal["holdings"]:
            logger.info("  %s %s  %d주  평균 %d원  현재 %d원  손익 %+.2f%%",
                        h["ticker"], h["name"], h["qty"],
                        h["avg_price"], h["eval_price"], h["pnl_pct"])
        try:
            _sync_positions(bal["holdings"])
        except Exception as e:
            logger.warning("포지션 동기화 건너뜀: %s", e)
        try:
            _reconcile_trades(executions)
        except Exception as e:
            logger.warning("거래내역 반영 건너뜀: %s", e)
    except Exception as e:
        logger.exception("잔고 조회 오류: %s", e)
        raise


if __name__ == "__main__":
    main()
