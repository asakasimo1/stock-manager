"""
코인 그리드 트레이딩 잡

전략:
  - 지정 가격 범위를 grid_pct% 간격으로 나눠 지정가 매수 주문 일괄 등록
  - 매수 체결 시 → 상위 격자(+grid_pct%)에 즉시 매도 주문 등록
  - 매도 체결 시 → 동일 격자에 즉시 매수 주문 재등록 (사이클 반복)
  - 가격이 오르내릴수록 체결 빈도 증가 → 소액 수익 누적

상태:
  job.status : init → active → stopping → stopped
  grid.state : idle | buy_waiting | sell_waiting

설정 파일 (Gist): coin_grid_jobs.json
"""
import json
import logging
import math
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta

import upbit_api
import gist_writer
import notify

KST      = timezone(timedelta(hours=9))
BUY_FEE  = upbit_api.BUY_FEE
SELL_FEE = upbit_api.SELL_FEE

logger = logging.getLogger(__name__)


def now_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


def build_levels(lower: float, upper: float, grid_pct: float) -> list:
    """하한~상한 사이 grid_pct% 기하급수 간격 격자 가격 목록"""
    levels, price = [], lower
    while price <= upper * 1.0001:
        levels.append(upbit_api.round_bid_price(price))
        price *= (1 + grid_pct / 100)
    return sorted(set(levels))


UPBIT_MIN_ORDER = 5000  # 업비트 최소 주문금액(원)
MAX_ACTIVE_BUYS = 10   # 동시 매수 대기 주문 최대 개수
REBALANCE_GRID_STEPS = 3  # 실시간 추적/손절 판단 기준 — "N격자 이상 벌어지면"
_escape_times: dict = {}  # Gist 저장 실패 대비 메모리 이탈 타이머 (ticker→escaped_at_str)


def _rebalance_grid(job: dict, grids: list, cur_price: float) -> bool:
    """매 사이클(30초)마다 실시간으로 가격을 따라가도록 두 가지를 처리한다
    (2026-08-23, 사용자 요청 — "계속 따라다니면서 걸어줘, 손절도 해도 되는 것으로".
    이전엔 매도체결로 완료된 격자만 5분에 한 번 옮기는 소극적인 버전(_maybe_drift_grid)
    이었는데, 그보다 훨씬 적극적인 버전으로 대체함):

    1) 아직 체결 안 된 매수 대기 주문이 현재가보다 REBALANCE_GRID_STEPS(3)격자 이상
       아래로 뒤처지면 취소하고 사다리 최상단 위로 재배치.
    2) 보유 중인(매도 대기) 포지션이 매수가 대비 REBALANCE_GRID_STEPS(3)격자 이상
       손실이면 시장가로 손절하고 사다리 최하단 아래로 재배치.

    취소 직후 실제로는 이미 체결됐을 수 있어(레이스 컨디션 — upbit_api.cancel_order는
    "이미 체결됨"에도 예외 없이 그냥 False/True만 반환) cancel 후 반드시 get_order로
    재확인한다 — done이면 손대지 않고 이 함수 호출 뒤에 도는 일반 체결감지 루프가
    정상 처리하게 둔다(중복 처리·이중 매도 방지)."""
    if cur_price is None or len(grids) < 2:
        return False
    ticker     = job["ticker"]
    grid_pct   = float(job["grid_pct"])
    step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS
    changed    = False

    # ── 너무 뒤처진 미체결 매수 대기 주문 재배치 ──────────────────
    for grid in grids:
        if grid.get("state") != "buy_waiting":
            continue
        level = float(grid["level"])
        if cur_price < level * step_ratio:
            continue
        buy_uuid = grid.get("buy_uuid", "")
        if not buy_uuid:
            continue
        try:
            upbit_api.cancel_order(buy_uuid)
            order = upbit_api.get_order(buy_uuid)
        except Exception as e:
            logger.error("  재배치용 매수취소 확인 실패 %s원: %s", f"{level:,.0f}", e)
            continue
        if order.get("state") == "done":
            continue  # 취소 직전 체결됨 — 손대지 않고 일반 체결감지 루프에 맡김

        top = max(float(g["level"]) for g in grids)
        new_level = upbit_api.round_bid_price(top * (1 + grid_pct / 100))
        grid.update(level=new_level, state="idle", buy_uuid="", sell_uuid="",
                    coin_qty=0, last_buy_price=0, last_sell_price=0)
        changed = True
        logger.info("↗ 미체결 매수 재배치: %s %s원 → %s원  (현재가 %s원, %d격자 이상 뒤처짐)",
                    job.get("name", ticker), f"{level:,.0f}", f"{new_level:,.0f}",
                    f"{cur_price:,.0f}", REBALANCE_GRID_STEPS)

    # ── N격자 이상 손실 난 보유 포지션 손절 ────────────────────
    for grid in grids:
        if grid.get("state") != "sell_waiting":
            continue
        buy_price = float(grid.get("last_buy_price", 0) or 0)
        if buy_price <= 0:
            continue
        if cur_price > buy_price / step_ratio:
            continue
        sell_uuid = grid.get("sell_uuid", "")
        if not sell_uuid:
            continue
        try:
            upbit_api.cancel_order(sell_uuid)
            order = upbit_api.get_order(sell_uuid)
        except Exception as e:
            logger.error("  손절용 매도취소 확인 실패 %s원: %s", f"{buy_price:,.0f}", e)
            continue
        if order.get("state") == "done":
            continue  # 취소 직전 목표가에 정상 체결됨 — 손절 안 함(이중매도 방지)

        coin_qty = grid.get("coin_qty", 0)
        try:
            r = upbit_api.place_order(market=ticker, side="ask", ord_type="market", volume=coin_qty)
            time.sleep(0.3)
            fill = upbit_api.get_order(r["uuid"])
            sell_exec = fill.get("avg_price") or cur_price
        except Exception as e:
            logger.error("  !!! 손절 시장가 매도 실패 %s %s원 %s개: %s — 지정가 재등록 시도",
                        ticker, f"{buy_price:,.0f}", coin_qty, e)
            try:
                fallback_price = upbit_api.round_ask_price(
                    grid.get("last_sell_price") or buy_price * (1 + grid_pct / 100))
                r2 = upbit_api.place_order(market=ticker, side="ask", ord_type="limit",
                                            price=fallback_price, volume=coin_qty)
                grid.update(sell_uuid=r2["uuid"])
            except Exception as e2:
                grid.update(sell_uuid="")
                logger.error("  !!! 손절 실패 + 지정가 재등록도 실패 — 무방비 포지션: %s %s개 @ %s원: %s",
                            ticker, coin_qty, f"{buy_price:,.0f}", e2)
            continue

        pnl = (sell_exec * (1 - SELL_FEE) - buy_price * (1 + BUY_FEE)) * coin_qty
        job["total_profit_krw"] = round(job.get("total_profit_krw", 0) + pnl, 2)
        job["trade_count"]      = job.get("trade_count", 0) + 1
        job["grid_owned_qty"]   = round(max(0, job.get("grid_owned_qty", 0) - coin_qty), 8)
        _now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
        hist = job.setdefault("trade_history", [])
        hist.append({"date": _now[:10], "time": _now[11:],
                     "buy_time": grid.get("buy_time", ""),
                     "buy_price": round(buy_price, 2), "sell_price": round(sell_exec, 2),
                     "qty": round(coin_qty, 8), "profit": round(pnl, 2), "reason": "손절"})
        if len(hist) > 500:
            job["trade_history"] = hist[-500:]
        logger.info("★ 손절체결 @ %s원 손익 %+.0f원 (매수가 %s원, %d격자 이상 손실)",
                    f"{sell_exec:,.0f}", pnl, f"{buy_price:,.0f}", REBALANCE_GRID_STEPS)

        bottom = min(float(g["level"]) for g in grids)
        new_level = upbit_api.round_bid_price(bottom / (1 + grid_pct / 100))
        grid.update(level=new_level, state="idle", buy_uuid="", sell_uuid="",
                    coin_qty=0, last_buy_price=0, last_sell_price=0)
        changed = True

    if changed:
        job["lower_price"] = min(float(g["level"]) for g in grids)
        job["upper_price"] = max(float(g["level"]) for g in grids)
    return changed


FUNDS_FAIL_LIMIT = 3   # 잔액 부족이 이만큼 반복되면 새 매수 중단
# Gist 저장에 실패한 잡 상태를 보관 — 저장되기 전까지는 새 주문을 내지 않는다
UNSAVED_FILE = Path(__file__).with_name("coin_grid_unsaved.json")


class BuyPaused(Exception):
    pass


def _place_buy(job: dict, **order) -> dict:
    """그리드 매수 주문. 잔액 부족이 연속 FUNDS_FAIL_LIMIT번이면 job.buy_paused를 켠다."""
    if job.get("buy_paused"):
        raise BuyPaused("잔액 부족으로 매수 중지 상태")
    try:
        r = upbit_api.place_order(market=job["ticker"], side="bid", **order)
    except Exception as e:
        if "insufficient_funds" in str(e):
            job["funds_fail_count"] = job.get("funds_fail_count", 0) + 1
            logger.warning("  잔액 부족 %d/%d — %s", job["funds_fail_count"], FUNDS_FAIL_LIMIT, job["ticker"])
            if job["funds_fail_count"] >= FUNDS_FAIL_LIMIT:
                job["buy_paused"] = True
        raise
    job.pop("funds_fail_count", None)
    return r


def _apply_buy_pause(job: dict) -> bool:
    """매수 중지된 잡의 후처리. 보유 코인의 매도 주문은 건드리지 않고, 보유·대기 주문이
    하나도 없으면 그리드를 중지한다. 잡이 바뀌면 True."""
    if not job.get("buy_paused") or job.get("status") != "active":
        return False
    changed = False
    name = job.get("name", job.get("ticker", "?"))
    busy = any(g.get("buy_uuid") or g.get("sell_uuid")
               or g.get("coin_qty", 0) > 0 and g.get("state") != "buy_waiting"
               for g in job.get("grids", []))
    if not job.get("paused_notified"):
        job["paused_notified"] = True
        changed = True
        notify.send(f"⛔ <b>코인 그리드 매수 중지</b>  {name}\n  잔액 부족 {FUNDS_FAIL_LIMIT}회 — "
                    + ("남은 매도 주문만 유지합니다" if busy else "그리드를 중지합니다"))
    if not busy:
        job["status"] = "stopped"
        changed = True
        logger.warning("잔액 부족으로 그리드 중지: %s", name)
    return changed


def _buy_qty(krw: float, price: float) -> float:
    # ceil 사용: 수수료 차감 없이 올림 → 주문금액이 krw 이상 보장
    qty = math.ceil(krw / price * 1e8) / 1e8
    # 최소주문금액(5,000원)도 반드시 충족
    min_qty = math.ceil(UPBIT_MIN_ORDER / price * 1e8) / 1e8
    return max(qty, min_qty)


def _fill_one_idle(grids: list, job: dict, cur_price: float, krw_per_grid: float) -> bool:
    """현재가 이하 idle 격자 중 가장 가까운 1개에 매수 주문 등록.
    성공 True / 잔액·rate-limit 등으로 불가 False 반환."""
    candidates = sorted(
        [g for g in grids if g.get("state") == "idle" and float(g["level"]) < cur_price],
        key=lambda g: -float(g["level"])  # 현재가에 가장 가까운 순
    )
    for grid in candidates:
        if job.get("buy_paused"):
            return False
        level = float(grid["level"])
        try:
            order_price = upbit_api.round_bid_price(level)
            coin_qty    = _buy_qty(krw_per_grid, order_price)
            r = _place_buy(job, ord_type="limit", price=order_price, volume=coin_qty)
            grid.update(state="buy_waiting", buy_uuid=r["uuid"],
                        coin_qty=coin_qty, last_buy_price=order_price)
            logger.info("  매수 보충 %s원 UUID:%s", f"{order_price:,.0f}", r["uuid"][:8])
            return True
        except Exception as e:
            err = str(e)
            if "insufficient_funds" in err or "too_many_requests" in err or "429" in err:
                return False
            logger.error("  idle 보충 실패 %s원: %s", f"{level:,.0f}", e)
    return False


# ─────────────────────────────────────────
# 범위 이탈 감지 / 자동 재초기화
# ─────────────────────────────────────────
# 2026-08-28 — 예전엔 여기 _check_out_of_range()가 out_of_range_since 필드로
# 독립적으로 이탈을 추적하며 자체적으로 알림·자동재설정까지 처리했는데,
# 2026-08-22 리팩터로 escaped_at 필드 기반의 _track_escape/_check_auto_reinit
# (아래 참고, main()이 _check_grid_safety()를 통해 항상 먼저 호출)이 같은
# 일을 대신하게 됐음에도 이 함수 호출이 process_grid()에 그대로 남아있어서,
# 두 추적 시스템이 서로 모른 채 각자 이탈을 감지하고 각자 자동재설정을
# 트리거하는 상태였음. 특히 이 함수는 "위/아래 5개씩(n_each=5) 고정" 범위로
# 재설정해서, 사용자가 앱에서 격자개수를 4개로 좁게 설정해도 이 구식
# 경로가 먼저 걸리면 조용히 11개짜리 범위로 되돌려버리는 버그가 있었음
# (사용자 리포트: "격자 4개로 설정했는데 자동으로 11개로 바뀌어" — job_stock_grid.py
# 쪽 동일 버그를 먼저 고치다가 발견, 코인 쪽은 중복 추적 시스템 자체가
# 원인이라 함수를 통째로 제거). 아래 _track_escape/_check_auto_reinit
# 계열이 이제 유일한 이탈 감지·재설정 경로.


# ─────────────────────────────────────────
# 초기화
# ─────────────────────────────────────────

def _extract_held_inventory(job: dict) -> list:
    """재초기화 전, 실제 보유 중인(매수 체결된) 물량을 회수한다.
    stop_grid()는 미체결 주문만 취소할 뿐 이미 매수 체결되어 보유 중인
    코인은 계좌에 그대로 남는데, initialize_grid()가 grids 배열을 통째로
    새로 만들면 그 물량(과 매수원가)이 추적에서 빠져 고아가 된다.

    2026-08-30 — 이게 "일별 손익현황엔 손실이 안 잡히는데 계좌 총액은
    줄었다"는 사용자 리포트의 근본원인이었음: 원래는 _sync_orphan_coins()가
    사후에 이 고아물량을 찾아 매도 재등록했지만 last_buy_price를 0으로
    남겨서, 나중에 그 매도가 체결될 때 매수원가 0 기준으로 손익이 계산돼
    (거의 매도금액 전체가 "수익"으로) 프론트엔드가 buy_price=0을 이상값으로
    보고 null 처리 — 결과적으로 그 거래의 실제 손익(수익이든 손실이든)이
    일별 화면에서 통째로 사라졌음. job_stock_grid.py의 동일 패턴
    (_extract_held_inventory + initialize_grid의 carried 인자)을 그대로
    이식해, 재초기화 직전에 원가를 회수해 새 grids로 이어붙인다."""
    held = []
    for g in job.get("grids", []):
        state    = g.get("state")
        coin_qty = g.get("coin_qty", 0)
        if coin_qty <= 0:
            continue
        level = float(g["level"])
        if state == "sell_waiting":
            held.append({
                "qty":        coin_qty,
                "buy_price":  g.get("last_buy_price") or level,
                "sell_price": g.get("last_sell_price") or 0,
            })
        elif state == "buy_waiting" and not g.get("buy_uuid"):
            # 매도등록 실패 등으로 buy_uuid가 비었는데 코인은 이미 매수
            # 체결돼 보유 중인 "고아물량" — process_grid()의 동일 분기
            # (buy_uuid 빈 채로 coin_qty>0)와 동일 조건.
            held.append({
                "qty":        coin_qty,
                "buy_price":  g.get("last_buy_price") or level,
                "sell_price": g.get("last_sell_price") or 0,
            })
        elif state == "idle":
            # 매도등록/재매수 실패 후 idle로 남으며 수량만 남은 고아물량.
            held.append({
                "qty":        coin_qty,
                "buy_price":  g.get("last_buy_price") or level,
                "sell_price": g.get("last_sell_price") or 0,
            })
    return held


def initialize_grid(job: dict, carried: list = None) -> bool:
    """그리드 초기화: 현재가 이하 격자 중 가장 가까운 MAX_ACTIVE_BUYS 개만 매수 등록.
    carried(재초기화 시 이월된 보유물량, _extract_held_inventory() 참고)가
    있으면 매도 주문으로 우선 등록해 원가를 이어받는다."""
    ticker       = job["ticker"]
    grid_pct     = float(job["grid_pct"])
    lower        = float(job["lower_price"])
    upper        = float(job["upper_price"])
    krw_per_grid = float(job["krw_per_grid"])

    try:
        cur_price = upbit_api.get_price(ticker)["price"]
    except Exception as e:
        logger.error("그리드 초기화 현재가 조회 실패 %s: %s", ticker, e)
        return False

    levels  = build_levels(lower, upper, grid_pct)
    carried = carried or []

    # 초기 시장가 매수 1건 — 그리드가 하락만 기다리면 가격이 계속 오르기만
    # 하는 장에서 지정가 매수가 영원히 체결 안 될 수 있어(2026-08-28 사용자
    # 리포트), 이월물량(carried)이 없을 때만(중복매수 방지) 현재가에 즉시
    # 1건 매수해 최소 1건은 보유하고 시작한다.
    already_holding = bool(carried)

    # 현재가 이하 레벨 중 가장 가까운 MAX_ACTIVE_BUYS 개만 활성화 (나머지는 idle)
    # — 이월물량(carried)만큼도 슬롯을 미리 차감해둔다.
    buy_candidates  = [l for l in levels if l < cur_price]
    max_ladder_buys = max(0, MAX_ACTIVE_BUYS - len(carried) - (0 if already_holding else 1))
    active_buy_set  = set(buy_candidates[-max_ladder_buys:]) if max_ladder_buys > 0 else set()
    logger.info("그리드 초기화 %s: 격자 %d개, 현재가 %s원, 이월물량 %d건, 매수등록 최대 %d개",
                ticker, len(levels), f"{cur_price:,.0f}", len(carried),
                min(len(buy_candidates), max_ladder_buys))

    grids = []

    # 이월 보유물량(재초기화 직전 _extract_held_inventory()로 회수한 것) —
    # 매도 주문 재등록해 새 grids에도 원가를 이어서 추적(고아물량/원가유실 방지).
    if carried:
        step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS
        for h in carried:
            qty, buy_price, sell_price = h["qty"], h["buy_price"], h["sell_price"]
            # 2026-08-27 실사고(원래 원가를 그대로 반영하다 이미 3격자 넘게
            # 하락한 상태여서 재초기화 직후 바로 시장가 손절돼버린 사고) 재발
            # 방지 — process_grid()의 고아물량 재등록 분기와 동일한 안전장치.
            if cur_price and cur_price <= buy_price / step_ratio:
                buy_price  = upbit_api.round_bid_price(cur_price)
                sell_price = upbit_api.round_ask_price(cur_price * (1 + grid_pct / 100))
            else:
                sell_price = upbit_api.round_ask_price(sell_price or buy_price * (1 + grid_pct / 100))
            grid = {"level": buy_price, "state": "sell_waiting",
                    "buy_uuid": "", "sell_uuid": "",
                    "coin_qty": qty, "last_buy_price": buy_price, "last_sell_price": sell_price}
            try:
                time.sleep(0.12)
                r = upbit_api.place_order(market=ticker, side="ask", ord_type="limit",
                                           price=sell_price, volume=qty)
                grid.update(sell_uuid=r["uuid"])
                logger.info("  이월물량 매도재등록 %s원 %.8f개 UUID:%s",
                            f"{sell_price:,.0f}", qty, r["uuid"][:8])
            except Exception as e:
                logger.error("  이월물량 매도등록실패 %s원 (다음 사이클 _sync_orphan_coins가 재시도): %s",
                              f"{sell_price:,.0f}", e)
            grids.append(grid)

    if not already_holding:
        try:
            time.sleep(0.12)
            r0 = _place_buy(job, ord_type="price", price=krw_per_grid)
            time.sleep(0.3)
            fill = upbit_api.get_order(r0["uuid"])
            coin_qty_exec  = float(fill.get("executed_volume") or 0)
            avg_price_exec = float(fill.get("avg_price") or cur_price)
            if coin_qty_exec > 0:
                above = [l for l in levels if l > cur_price]
                sell_price0 = upbit_api.round_ask_price(above[0] if above else cur_price * (1 + grid_pct / 100))
                time.sleep(0.12)
                r1 = upbit_api.place_order(market=ticker, side="ask", ord_type="limit",
                                            price=sell_price0, volume=coin_qty_exec)
                grids.append({"level": cur_price, "state": "sell_waiting",
                              "buy_uuid": "", "sell_uuid": r1["uuid"],
                              "coin_qty": coin_qty_exec, "last_buy_price": avg_price_exec,
                              "last_sell_price": sell_price0})
                job["grid_owned_qty"] = round(job.get("grid_owned_qty", 0) + coin_qty_exec, 8)
                logger.info("  초기 시장가매수 %s원 %.8f개 -> 매도등록 %s원",
                            f"{avg_price_exec:,.0f}", coin_qty_exec, f"{sell_price0:,.0f}")
            else:
                logger.warning("  초기 시장가매수 체결수량 0 — 지정가 사다리만으로 시작")
        except Exception as e:
            logger.error("  초기 시장가매수 실패(지정가 사다리만으로 시작): %s", e)

    funds_exhausted = bool(job.get("buy_paused"))
    for level in levels:
        grid = {
            "level":           level,
            "state":           "idle",
            "buy_uuid":        "",
            "sell_uuid":       "",
            "coin_qty":        0,
            "last_buy_price":  0,
            "last_sell_price": 0,
        }
        if level in active_buy_set and not funds_exhausted:
            try:
                order_price = upbit_api.round_bid_price(level)
                coin_qty    = _buy_qty(krw_per_grid, order_price)
                time.sleep(0.12)  # 429 방지
                r = _place_buy(job, ord_type="limit", price=order_price, volume=coin_qty)
                grid.update(state="buy_waiting", buy_uuid=r["uuid"],
                            coin_qty=coin_qty, last_buy_price=order_price)
                logger.info("  매수 등록 %s원 %.8f개 UUID:%s",
                            f"{order_price:,.0f}", coin_qty, r["uuid"][:8])
            except Exception as e:
                err = str(e)
                if "insufficient_funds" in err:
                    logger.warning("  잔액 부족 — 초기화 중단 (이후 격자는 idle)")
                    funds_exhausted = True  # break 대신 flag: 남은 격자 idle로 추가
                elif "too_many_requests" in err or "429" in err:
                    logger.warning("  Rate limit(429) — 초기화 중단 (나머지 idle → 다음 사이클에 복구)")
                    funds_exhausted = True
                else:
                    logger.error("  격자 %s원 매수 주문 실패: %s", f"{level:,.0f}", e)
        grids.append(grid)  # 항상 추가 (idle 포함) → 고아 코인 매도 등록에 필요

    job.update(grids=grids, init_price=cur_price,
               status="active", initialized_at=now_kst())
    return True


# ─────────────────────────────────────────
# 사이클 처리
# ─────────────────────────────────────────

def _write_off_phantom_qty(job: dict, phantom_qty: float):
    """장부(grid_owned_qty)에서 실제 계좌엔 없는 수량만큼 차감(유령 물량 정리)."""
    if phantom_qty <= 0:
        return
    job["grid_owned_qty"] = round(max(0, job.get("grid_owned_qty", 0) - phantom_qty), 8)


def _sellable_qty(ticker: str, tracked_qty: float, price_for_min_check: float) -> tuple:
    """장부상 수량(tracked_qty) 중 실제로 매도 가능한 몫만 반환.
    (sellable, phantom) — phantom은 tracked_qty 중 실계좌에 없는 몫.
    2026-09-12 실사고 재발방지: 고아물량/무방비물량 재등록 분기가 장부값을
    그대로 믿고 매도 주문을 넣다가, 장부와 실계좌가 어긋나면(원인 불명 —
    체결 오판/타이밍 등) insufficient_funds_ask로 영원히 실패만 반복하며
    해당 격자를 buy_waiting/sell_waiting 상태로 계속 묶어둬 그리드 전체가
    13시간 넘게 멈춘 사고 발생. 재시도 전에 실제 잔고를 확인해서, 진짜 없는
    몫은 장부만 정리(idle 전환)하고, 일부만 있으면 있는 만큼만 매도 등록해
    그리드가 계속 돌아가게 한다."""
    currency = ticker.split("-")[-1]
    try:
        available = upbit_api.get_currency_balance(currency)
    except Exception:
        return tracked_qty, 0  # 잔고조회 자체가 실패하면 판단 보류 — 기존처럼 전량으로 시도
    sellable = min(tracked_qty, available)
    if sellable * price_for_min_check < UPBIT_MIN_ORDER:
        sellable = 0  # 최소주문금액 미달이면 사실상 매도 불가 — 있어도 없는 셈
    phantom = round(max(0, tracked_qty - sellable), 8)
    return sellable, phantom


def process_grid(job: dict) -> bool:
    ticker       = job["ticker"]
    grid_pct     = float(job["grid_pct"])
    krw_per_grid = float(job["krw_per_grid"])
    grids        = job.get("grids", [])

    changed          = False
    pause_before     = (job.get("funds_fail_count"), job.get("buy_paused"))
    idle_registered  = 0
    MAX_IDLE_PER_CYCLE = 3    # 사이클당 idle 재등록 최대 3건 (429 방지)

    def buy_waiting_count():
        return sum(1 for g in grids if g.get("state") == "buy_waiting")

    # ── 현재가 선행 조회 (범위 이탈 체크 + idle 격자 공용) ──────────
    try:
        cur_price = upbit_api.get_price(ticker)["price"]
    except Exception as e:
        logger.warning("현재가 선행 조회 실패 — 범위 체크 건너뜀: %s", e)
        cur_price = None

    # 이탈 감지·자동재설정·손절은 main()이 process_grid() 호출 전에
    # _check_grid_safety()로 이미 처리함(구식 _check_out_of_range() 중복
    # 호출은 제거 — 위 "범위 이탈 감지" 섹션 주석 참고). 여기선 순수하게
    # 격자 체결 처리만 담당.

    # 실시간 가격 추적/손절 — 매 사이클마다 판단(2026-08-23). 아래 본 루프가 이번
    # 사이클에 재배치된 idle 격자를 곧바로 idle 보충 로직으로 집어갈 수 있도록
    # 본 루프 시작 전에 실행한다.
    if _rebalance_grid(job, grids, cur_price):
        changed = True

    # 고아 코인(미세 잔여물량) 정리 — 원래는 재초기화 시점에만 호출돼서
    # (main()의 4개 reinit 분기 참고) 재초기화 사이 기간에 남는 미세 잔여
    # 코인(라운딩 오차, 또는 idle 격자 부족으로 그때 등록 못 하고 넘어간
    # 잔여분)이 다음 재초기화 전까지 영구히 방치됐음(2026-08-30 사용자
    # 리포트 — "다음번 트레이딩시 포함해서 매도되게 해달라"). 매 사이클
    # 호출해도 안전 — 함수 자체가 ledger_orphan이 없으면 API 호출 없이
    # 바로 반환하므로(_sync_orphan_coins 앞부분 참고) 평상시 부하 없음.
    if _sync_orphan_coins(job):
        changed = True

    for i, grid in enumerate(grids):
        state = grid.get("state", "idle")
        level = float(grid["level"])

        # ── 매수 대기 → 체결 확인 ──────────────────────────────
        if state == "buy_waiting":
            buy_uuid = grid.get("buy_uuid", "")
            if not buy_uuid:
                # 매도등록 실패 등으로 buy_uuid가 비었는데 코인은 이미 매수
                # 체결돼 보유 중인 "고아물량" — 원래는 다음 사이클에도 이
                # 분기가 매번 조용히 건너뛰기만 해서 재초기화 전까지 영구
                # 방치됐음(2026-08-28, 주식 그리드에서 동일 패턴 버그 발견
                # 후 코인도 점검해 같은 문제 확인, 같이 수정).
                coin_qty = grid.get("coin_qty", 0)
                if coin_qty > 0:
                    buy_price = grid.get("last_buy_price") or level
                    sell_price = grid.get("last_sell_price") or buy_price * (1 + grid_pct / 100)
                    if i + 1 < len(grids):
                        sell_price = max(sell_price, grids[i + 1]["level"])
                    sell_price = upbit_api.round_ask_price(sell_price)
                    # 2026-08-27 실사고(seed_held_inventory가 실제 평균매수가를
                    # 그대로 반영하다 3격자 넘게 하락한 상태여서 _rebalance_grid가
                    # 지정가 체결도 안 기다리고 즉시 시장가 손절, 리플 101개분
                    # -9,543원 손실) 재발방지 — 이미 3격자 이상 하락했으면
                    # 현재가에 직접 앵커링해 대체(드리프트와 무관하게 항상
                    # 안전, 손익 통계는 보수적으로 잡힘)
                    if cur_price:
                        step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS
                        if cur_price <= buy_price / step_ratio:
                            buy_price  = upbit_api.round_bid_price(cur_price)
                            sell_price = upbit_api.round_ask_price(cur_price * (1 + grid_pct / 100))
                    sellable, phantom = _sellable_qty(ticker, coin_qty, sell_price)
                    if sellable <= 0:
                        # 실계좌에 없는 유령 물량 — 재시도해봐야 영원히 실패만
                        # 반복하며 이 격자를 buy_waiting에 묶어둘 뿐이므로 장부를
                        # 정리하고 idle로 되돌려 그리드가 계속 돌게 함.
                        _write_off_phantom_qty(job, phantom)
                        grid.update(state="idle", buy_uuid="", sell_uuid="", coin_qty=0,
                                    last_buy_price=0, last_sell_price=0, buy_time="")
                        changed = True
                        logger.warning("고아물량 %.8f개(매수가 %s원) 실계좌에 없음 → 장부 정리(idle 전환)",
                                        coin_qty, f"{buy_price:,.0f}")
                        continue
                    try:
                        r = upbit_api.place_order(market=ticker, side="ask", ord_type="limit",
                                                   price=sell_price, volume=sellable)
                        if phantom > 0:
                            _write_off_phantom_qty(job, phantom)
                            logger.warning("고아물량 %.8f개 중 %.8f개는 실계좌에 없어 장부만 정리, "
                                           "나머지 %.8f개만 매도재등록", coin_qty, phantom, sellable)
                        grid.update(state="sell_waiting", sell_uuid=r["uuid"], coin_qty=sellable,
                                    last_buy_price=buy_price, last_sell_price=sell_price)
                        changed = True
                        logger.info("↻고아물량 매도재등록 %s원 %.8f개 UUID:%s",
                                    f"{sell_price:,.0f}", sellable, r["uuid"][:8])
                    except Exception as e:
                        logger.error("고아물량 매도재등록실패 %s원: %s", f"{sell_price:,.0f}", e)
                continue
            try:
                order = upbit_api.get_order(buy_uuid)
            except Exception as e:
                logger.error("  격자 %s원 매수 조회 실패: %s", f"{level:,.0f}", e)
                continue

            if order["state"] == "done":
                coin_qty  = order["executed_volume"] or grid["coin_qty"]
                avg_price = order["avg_price"] or level
                _buy_time = datetime.now(KST).strftime("%H:%M")
                grid.update(coin_qty=coin_qty, last_buy_price=avg_price, buy_uuid="", buy_time=_buy_time)
                # 2026-08-21 — 그리드가 실제로 매수 체결한 수량만 누적하는 장부.
                # _sync_orphan_coins()가 계좌 잔고 전체가 아니라 이 장부를 기준으로
                # "고아 코인"을 판단하도록 해서, 사용자가 같은 코인을 업비트에서 직접
                # 매매한 수량까지 그리드가 건드리지 않게 하기 위함(아래 _sync_orphan_coins
                # 주석 참고).
                job["grid_owned_qty"] = round(job.get("grid_owned_qty", 0) + coin_qty, 8)

                # 상위 격자에 매도 주문 등록
                sell_price = avg_price * (1 + grid_pct / 100)
                if i + 1 < len(grids):
                    sell_price = max(sell_price, grids[i + 1]["level"])
                sell_price = upbit_api.round_ask_price(sell_price)
                try:
                    r = upbit_api.place_order(
                        market=ticker, side="ask", ord_type="limit",
                        price=sell_price, volume=coin_qty
                    )
                    grid.update(state="sell_waiting", sell_uuid=r["uuid"],
                                last_sell_price=sell_price)
                    changed = True
                    logger.info("★ 매수체결 @ %s원 → 매도등록 @ %s원 (%.8f개) UUID:%s",
                                f"{avg_price:,.0f}", f"{sell_price:,.0f}",
                                coin_qty, r["uuid"][:8])
                    # 매수 슬롯 1개 비었으므로 idle에서 즉시 보충
                    if buy_waiting_count() < MAX_ACTIVE_BUYS:
                        if _fill_one_idle(grids, job, avg_price, krw_per_grid):
                            changed = True
                except Exception as e:
                    logger.error("  격자 %s원 매도 등록 실패: %s", f"{level:,.0f}", e)

            elif order["state"] == "cancel":
                logger.info("  격자 %s원 매수 취소 → 재등록", f"{level:,.0f}")
                grid.update(buy_uuid="", state="idle")
                changed = True
                # idle로 두면 다음 사이클에 _recover가 재등록

        # ── 매도 대기 → 체결 확인 ──────────────────────────────
        elif state == "sell_waiting":
            sell_uuid = grid.get("sell_uuid", "")
            if not sell_uuid:
                # 재초기화 이월물량 매도등록 실패 등으로 sell_uuid가 비었는데
                # state는 sell_waiting으로 남아있는 "무방비 고아물량" — 위
                # buy_waiting 분기(고아물량 매도재등록)와 대칭되는 버그였음:
                # 이 분기가 매 사이클 조용히 건너뛰기만 하고, _sync_orphan_coins()도
                # state만 보고("sell_waiting이면 이미 추적중") sell_uuid 존재
                # 여부는 확인 안 해서 절대 못 잡아냈음 — 결과적으로 실거래소엔
                # 매도 주문이 전혀 없는데 프론트 차트엔 그때 남은 stale
                # last_sell_price가 영구히 표시되는 버그로 이어짐(2026-09-09
                # 사용자 리포트: "차트에 현재가보다 낮은가격에 매도로 표기됨" —
                # 실측: XRP 그리드 2개 격자가 sell_uuid="" 상태로 방치, 현재가
                # 1922원인데 last_sell_price가 1887/1916원으로 표시). 여기서도
                # buy_waiting 쪽과 동일한 안전장치(현재가가 목표가를 이미
                # 넘었거나 3격자 이상 뒤처졌으면 현재가 앵커링)로 재등록한다.
                coin_qty = grid.get("coin_qty", 0)
                if coin_qty > 0:
                    buy_price  = float(grid.get("last_buy_price") or 0) or level
                    sell_price = float(grid.get("last_sell_price") or 0) or buy_price * (1 + grid_pct / 100)
                    if cur_price:
                        step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS
                        if buy_price > 0 and cur_price <= buy_price / step_ratio:
                            sell_price = cur_price * (1 + grid_pct / 100)
                        elif cur_price >= sell_price:
                            # 이미 목표가를 넘어섰음(=진작 팔렸어야 할 상황을
                            # 방치했던 것) — 더 뒤처지지 않게 현재가 기준으로 재설정
                            sell_price = cur_price * (1 + grid_pct / 100)
                    sell_price = upbit_api.round_ask_price(sell_price)
                    sellable, phantom = _sellable_qty(ticker, coin_qty, sell_price)
                    if sellable <= 0:
                        _write_off_phantom_qty(job, phantom)
                        grid.update(state="idle", buy_uuid="", sell_uuid="", coin_qty=0,
                                    last_buy_price=0, last_sell_price=0)
                        changed = True
                        logger.warning("무방비물량 %.8f개(매수가 %s원) 실계좌에 없음 → 장부 정리(idle 전환)",
                                        coin_qty, f"{buy_price:,.0f}")
                        continue
                    try:
                        r = upbit_api.place_order(market=ticker, side="ask", ord_type="limit",
                                                   price=sell_price, volume=sellable)
                        if phantom > 0:
                            _write_off_phantom_qty(job, phantom)
                            logger.warning("무방비물량 %.8f개 중 %.8f개는 실계좌에 없어 장부만 정리, "
                                           "나머지 %.8f개만 매도재등록", coin_qty, phantom, sellable)
                        grid.update(sell_uuid=r["uuid"], last_sell_price=sell_price, coin_qty=sellable)
                        changed = True
                        logger.info("↻무방비 매도재등록 %s원 %.8f개 UUID:%s",
                                    f"{sell_price:,.0f}", sellable, r["uuid"][:8])
                    except Exception as e:
                        logger.error("무방비 매도재등록실패 %s원: %s", f"{sell_price:,.0f}", e)
                continue
            try:
                order = upbit_api.get_order(sell_uuid)
            except Exception as e:
                logger.error("  격자 %s원 매도 조회 실패: %s", f"{level:,.0f}", e)
                continue

            if order["state"] == "done":
                sell_exec = order["avg_price"] or grid["last_sell_price"]
                buy_exec  = grid["last_buy_price"]
                coin_qty  = grid["coin_qty"]
                pnl = (sell_exec * (1 - SELL_FEE) - buy_exec * (1 + BUY_FEE)) * coin_qty
                job["total_profit_krw"] = round(job.get("total_profit_krw", 0) + pnl, 2)
                job["trade_count"]      = job.get("trade_count", 0) + 1
                # 매도 체결로 그리드 보유 장부에서 차감 (buy_waiting 체결 시 증가시킨 것과 짝)
                job["grid_owned_qty"] = round(max(0, job.get("grid_owned_qty", 0) - coin_qty), 8)
                _now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
                hist = job.setdefault("trade_history", [])
                hist.append({"date": _now[:10], "time": _now[11:],
                             "buy_time": grid.get("buy_time", ""),
                             "buy_price": round(buy_exec, 2),
                             "sell_price": round(sell_exec, 2),
                             "qty": round(coin_qty, 8),
                             "profit": round(pnl, 2)})
                if len(hist) > 500:
                    job["trade_history"] = hist[-500:]
                # 팔린 수량은 바로 비운다 — 재매수가 실패하면 idle+수량이 남아
                # 보유분으로 오인될 수 있음
                grid.update(state="idle", sell_uuid="", coin_qty=0)
                changed = True
                logger.info("★ 매도체결 @ %s원 순수익 %+.0f원 (누적 %+.0f원 / %d회)",
                            f"{sell_exec:,.0f}", pnl,
                            job["total_profit_krw"], job["trade_count"])

                # 동일 격자에 매수 주문 재등록 — 이 격자가 현재가와 너무 멀어지면
                # (REBALANCE_GRID_STEPS 이상) 다음 사이클의 _rebalance_grid가
                # 알아서 취소 후 재배치하므로, 여기서는 항상 동일 레벨로만 재등록한다.
                try:
                    order_price = upbit_api.round_bid_price(level)
                    coin_qty2   = _buy_qty(krw_per_grid, order_price)
                    r = _place_buy(job, ord_type="limit", price=order_price, volume=coin_qty2)
                    grid.update(state="buy_waiting", buy_uuid=r["uuid"],
                                coin_qty=coin_qty2, last_buy_price=order_price)
                    logger.info("  재매수 등록 %s원 UUID:%s", f"{order_price:,.0f}", r["uuid"][:8])
                    # 재매수 후에도 슬롯 여유가 있으면 idle 보충
                    if buy_waiting_count() < MAX_ACTIVE_BUYS:
                        if _fill_one_idle(grids, job, sell_exec, krw_per_grid):
                            changed = True
                except Exception as e:
                    grid.update(state="idle")
                    logger.error("  격자 %s원 재매수 실패: %s", f"{level:,.0f}", e)

            elif order["state"] == "cancel":
                logger.info("  격자 %s원 매도 취소 → 재등록", f"{level:,.0f}")
                sell_price = grid.get("last_sell_price") or level * (1 + grid_pct / 100)
                sell_price = upbit_api.round_ask_price(sell_price)
                try:
                    r = upbit_api.place_order(
                        market=ticker, side="ask", ord_type="limit",
                        price=sell_price, volume=grid["coin_qty"]
                    )
                    grid.update(sell_uuid=r["uuid"], last_sell_price=sell_price)
                    changed = True
                except Exception as e:
                    grid.update(sell_uuid="", state="idle")
                    logger.error("  격자 %s원 매도 재등록 실패: %s", f"{level:,.0f}", e)

        # ── idle → 매수 재등록 시도 ─────────────────────────────
        elif state == "idle":
            if idle_registered >= MAX_IDLE_PER_CYCLE:
                continue  # 이번 사이클 한도 초과 → 다음 사이클에 처리
            if buy_waiting_count() >= MAX_ACTIVE_BUYS:
                continue  # 이미 최대 매수 주문 수 도달
            if cur_price is None:
                continue  # 선행 조회 실패 시 idle 처리 건너뜀
            if level < cur_price and not job.get("buy_paused"):
                idle_registered += 1  # 성공/실패 무관하게 시도 횟수 카운트
                try:
                    order_price = upbit_api.round_bid_price(level)
                    coin_qty    = _buy_qty(krw_per_grid, order_price)
                    if idle_registered > 1:
                        time.sleep(0.15)  # 연속 주문 시 rate limit 회피
                    r = _place_buy(job, ord_type="limit", price=order_price, volume=coin_qty)
                    grid.update(state="buy_waiting", buy_uuid=r["uuid"],
                                coin_qty=coin_qty, last_buy_price=order_price)
                    changed = True
                    logger.info("  idle 격자 %s원 재등록 UUID:%s",
                                f"{order_price:,.0f}", r["uuid"][:8])
                except Exception as e:
                    err = str(e)
                    if "insufficient_funds" in err:
                        logger.warning("  잔액 부족 — idle 격자 재등록 중단 (이후 생략)")
                        break
                    if "too_many_requests" in err or "429" in err:
                        logger.warning("  Rate limit(429) — idle 격자 재등록 중단 (다음 사이클에 재시도)")
                        break
                    logger.error("  idle 격자 %s원 재등록 실패: %s", f"{level:,.0f}", e)

    # 드리프트로 격자 level이 바뀌었을 수 있어 배열을 다시 가격순 정렬 —
    # 매수체결 시 "상위 격자" 판단이 grids[i+1] 인덱스 인접성에 의존하므로
    # (위 buy_waiting 분기의 sell_price 클램프) 다음 사이클 전에 반드시 맞춰둔다.
    # 루프 도중이 아니라 끝난 뒤 1회만 정렬 — 순회 중 정렬하면 인덱스 기반
    # enumerate가 같은 격자를 두 번 처리하거나 건너뛸 수 있음.
    grids.sort(key=lambda g: float(g["level"]))

    if (job.get("funds_fail_count"), job.get("buy_paused")) != pause_before:
        changed = True
    if _apply_buy_pause(job):
        changed = True

    return changed


# ─────────────────────────────────────────
# 중단 처리
# ─────────────────────────────────────────

def stop_grid(job: dict) -> int:
    """모든 미체결 주문 취소 후 상태 초기화"""
    ticker    = job["ticker"]
    cancelled = 0
    for grid in job.get("grids", []):
        for key in ("buy_uuid", "sell_uuid"):
            uid = grid.get(key, "")
            if uid:
                try:
                    upbit_api.cancel_order(uid)
                    grid[key] = ""
                    cancelled += 1
                    logger.info("  주문 취소: %s", uid[:8])
                except Exception as e:
                    logger.warning("  취소 실패 %s: %s", uid[:8], e)
        grid["state"] = "idle"
    job["status"] = "stopped"
    logger.info("그리드 중단 %s: %d건 취소", ticker, cancelled)
    return cancelled


# ─────────────────────────────────────────
# 이탈 자동 재설정
# ─────────────────────────────────────────

def _stop_loss_top_grid(job: dict) -> bool:
    """하단 이탈 시 KRW 잔고 < krw_per_grid 인 경우에만
    sell_waiting 격자 중 level이 가장 높은 것 1개를 시장가 손절.
    Gist 저장이 필요한 변경 발생 시 True 반환."""
    grids = job.get("grids", [])
    candidates = sorted(
        [g for g in grids if g.get("state") == "sell_waiting"],
        key=lambda g: -float(g["level"])
    )
    if not candidates:
        return False

    # KRW 잔고 확인 — 1 grid 매수 가능 잔고가 있으면 손절 불필요
    krw_per_grid = float(job.get("krw_per_grid", 0))
    try:
        bal = upbit_api.get_balance()
        krw_avail = bal.get("krw", 0)
        if krw_avail >= krw_per_grid:
            logger.info("손절 스킵: KRW 잔고 %s원 ≥ 격자당 %s원 (매수 가능)",
                        f"{krw_avail:,.0f}", f"{krw_per_grid:,.0f}")
            return False
        logger.info("손절 진행: KRW 잔고 %s원 < 격자당 %s원 (잔고 부족)",
                    f"{krw_avail:,.0f}", f"{krw_per_grid:,.0f}")
    except Exception as e:
        logger.warning("손절 전 잔고 조회 실패 — 손절 보류: %s", e)
        return False

    grid     = candidates[0]
    level    = float(grid["level"])
    sell_uuid = grid.get("sell_uuid", "")
    coin_qty  = float(grid.get("coin_qty", 0))

    # 기존 매도 지정가 주문 취소 — 실패 시 이중 매도 방지를 위해 손절 보류
    if sell_uuid:
        try:
            upbit_api.cancel_order(sell_uuid)
            grid["sell_uuid"] = ""
        except Exception as e:
            logger.warning("손절: 기존 매도 취소 실패 → 손절 보류 (이중 매도 방지): %s원: %s",
                           f"{level:,.0f}", e)
            return False

    if coin_qty <= 0:
        grid.update(state="idle", sell_uuid="", coin_qty=0)
        return True

    # 시장가 손절 매도
    try:
        r = upbit_api.place_order(
            market=job["ticker"], side="ask", ord_type="market", volume=coin_qty
        )
        buy_price = float(grid.get("last_buy_price", 0) or 0)
        # 2026-08-24 — 예전엔 이 함수가 손익 계산·trade_history 기록을 아예 안 해서
        # (체결/장부만 갱신) 범위 이탈 손절이 거래내역에서 통째로 사라지는 버그가
        # 있었음(사용자 리포트: "매도했다가 바로 재매수한 것처럼 보인다" — 실제로는
        # 그 뒤에 이 손절이 조용히 한 번 더 일어난 거였는데 기록이 안 남아 안 보였음).
        # 실제 체결가를 get_order로 재확인해서 손익을 기록한다(_rebalance_grid의
        # 손절 처리와 동일 방식).
        try:
            time.sleep(0.3)
            fill = upbit_api.get_order(r["uuid"])
            sell_exec = fill.get("avg_price") or upbit_api.get_price(job["ticker"])["price"]
        except Exception:
            sell_exec = upbit_api.get_price(job["ticker"])["price"]
        if buy_price > 0:
            pnl = (sell_exec * (1 - SELL_FEE) - buy_price * (1 + BUY_FEE)) * coin_qty
            job["total_profit_krw"] = round(job.get("total_profit_krw", 0) + pnl, 2)
            _now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
            hist = job.setdefault("trade_history", [])
            hist.append({"date": _now[:10], "time": _now[11:],
                         "buy_time": grid.get("buy_time", ""),
                         "buy_price": round(buy_price, 2), "sell_price": round(sell_exec, 2),
                         "qty": round(coin_qty, 8), "profit": round(pnl, 2), "reason": "이탈손절"})
            if len(hist) > 500:
                job["trade_history"] = hist[-500:]
        else:
            pnl = 0
        job["trade_count"] = job.get("trade_count", 0) + 1
        job["grid_owned_qty"] = round(max(0, job.get("grid_owned_qty", 0) - coin_qty), 8)
        grid.update(state="idle", sell_uuid="", coin_qty=0, last_buy_price=0, last_sell_price=0)
        logger.info("▼ 손절 매도: %s %.8f개 @ %s원 손익 %+.0f원 (매수가 %s원 / 격자 %s원)",
                    job["ticker"], coin_qty, f"{sell_exec:,.0f}", pnl,
                    f"{buy_price:,.0f}", f"{level:,.0f}")
        return True
    except Exception as e:
        logger.error("손절 매도 실패 %s원: %s", f"{level:,.0f}", e)
        grid.update(state="idle", sell_uuid="")
        return False


def _grid_range(job: dict) -> tuple:
    """이탈 판단 기준 범위 — 실제 격자 레벨 범위가 lower/upper_price보다 넓을 수 있어
    둘 다 감안. (lower, upper) 반환."""
    grids = job.get("grids", [])
    if grids:
        levels = [float(g["level"]) for g in grids]
        lower = min(min(levels), float(job["lower_price"]))
        upper = max(max(levels), float(job["upper_price"]))
    else:
        lower = float(job["lower_price"])
        upper = float(job["upper_price"])
    return lower, upper


def _track_escape(job: dict, cur_price: float) -> tuple:
    """그리드 범위 이탈 여부를 추적해서 job["escaped_at"]를 갱신.
    반환: (changed, is_escaped).

    2026-08-22 — 예전엔 이 이탈 감지 자체가 _check_auto_reinit() 안에 있었고
    그 함수는 auto_reinit_minutes가 설정된 잡만 호출됐음. 그래서
    auto_reinit_minutes를 안 쓰고 stop_loss_on_escape만 켜둔 잡은 이탈 감지
    자체가 시작도 안 돼서 손절이 영구히 발동 안 하는 버그가 있었음(실측:
    2026-08-22 리플 그리드가 하단 8% 넘게 이탈한 채 2시간 넘게 손절 없이
    방치됨 — 사용자가 "여러 번 오류 발생시켰다"고 리포트). 이탈 감지를
    두 안전장치(손절/자동재설정) 모두가 공유하는 이 함수로 분리해서,
    아래 main()에서 auto_reinit_minutes 설정 여부와 무관하게 항상 호출한다."""
    lower, upper = _grid_range(job)
    ticker_key = job.get("ticker", "")

    if lower <= cur_price <= upper:
        if job.get("escaped_at") or ticker_key in _escape_times:
            job.pop("escaped_at", None)
            _escape_times.pop(ticker_key, None)
            logger.info("그리드 범위 복귀: %s (현재가 %s원)", job.get("name"), f"{cur_price:,.0f}")
            return True, False
        return False, False

    # 이탈 상태
    escaped_at_str = job.get("escaped_at") or _escape_times.get(ticker_key)
    if escaped_at_str and not job.get("escaped_at"):
        job["escaped_at"] = escaped_at_str  # Gist 저장 실패 대비 메모리에서 복원
        return True, True

    if not escaped_at_str:
        escaped_now = now_kst()
        _escape_times[ticker_key] = escaped_now
        job["escaped_at"] = escaped_now
        direction = "하단" if cur_price < lower else "상단"
        logger.info("그리드 %s 이탈 감지: %s 현재가 %s원 (범위 %s~%s원)",
                    direction, job.get("name"), f"{cur_price:,.0f}", f"{lower:,.0f}", f"{upper:,.0f}")
        return True, True

    return False, True


# auto_reinit_minutes를 안 쓰는 잡에서 stop_loss_on_escape가 손절 판단까지
# 기다리는 기본 대기 시간(분) — auto_reinit_minutes가 설정돼있으면 그 값을 대신 씀
# (기존 동작과 동일하게 유지).
STOP_LOSS_DEFAULT_WAIT_MIN = 15


def _check_stop_loss_on_escape(job: dict, cur_price: float) -> bool:
    """이탈 상태가 대기시간 이상 지속되면 최상단 보유 격자부터 순차 손절.
    **auto_reinit_minutes 설정 여부와 무관하게 항상 평가함** — stop_loss_on_escape
    설정 하나만으로 독립적으로 동작해야 하는 안전장치(위 _track_escape 주석 참고).
    job["escaped_at"]가 이미 채워져 있다고 가정(_track_escape를 먼저 호출했어야 함).
    Gist 저장이 필요한 변경 발생 시 True 반환."""
    if not job.get("stop_loss_on_escape", True):
        return False
    escaped_at_str = job.get("escaped_at")
    if not escaped_at_str:
        return False

    lower, _ = _grid_range(job)
    if cur_price >= lower:
        return False  # 손절은 하단 이탈 때만 — 상단 돌파는 오히려 유리한 상황

    wait_min = job.get("auto_reinit_minutes") or STOP_LOSS_DEFAULT_WAIT_MIN
    try:
        escaped_at = datetime.strptime(escaped_at_str, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        elapsed_min = (datetime.now(KST) - escaped_at).total_seconds() / 60
    except (ValueError, TypeError):
        logger.error("이탈 시간 파싱 실패(%s): %s", job.get("name"), escaped_at_str)
        return False

    if elapsed_min < wait_min:
        logger.info("그리드 이탈 지속(손절 대기 중): %s %.0f분 경과 (손절 판단까지 %.0f분)",
                    job.get("name"), elapsed_min, max(0.0, wait_min - elapsed_min))
        return False

    return _stop_loss_top_grid(job)


def _check_auto_reinit(job: dict, cur_price: float) -> bool:
    """이탈 상태가 auto_reinit_minutes 이상 지속되면 현재가 기준으로 범위를 재설정.
    auto_reinit_minutes 미설정 시 비활성(기존 동작 유지) — 이 재설정 자체는
    범위를 바꾸는 더 큰 변화라 명시적으로 켠 잡에만 적용한다(손절과 달리
    기본값으로 켜두지 않음). job["escaped_at"]가 이미 채워져 있다고 가정
    (_track_escape를 먼저 호출했어야 함). Gist 저장 필요 시 True 반환."""
    reinit_min = job.get("auto_reinit_minutes")
    # 2026-08-22 — 최소값 10→5분 (사용자 요청). 프론트엔드(tab-cointrade.js)의
    # 검증 최소값과 반드시 같이 맞출 것 — 다르면 프론트는 통과시켰는데 여기서
    # 조용히 무시되는 식의 혼선이 재발함.
    if not reinit_min or reinit_min < 5:
        return False
    escaped_at_str = job.get("escaped_at")
    if not escaped_at_str:
        return False

    lower, upper = _grid_range(job)
    try:
        escaped_at = datetime.strptime(escaped_at_str, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        elapsed_min = (datetime.now(KST) - escaped_at).total_seconds() / 60
    except (ValueError, TypeError):
        logger.error("이탈 시간 파싱 실패(%s): %s", job.get("name"), escaped_at_str)
        return False

    logger.info("그리드 이탈 지속: %s %.0f분 경과 (재설정까지 %.0f분)",
                job.get("name"), elapsed_min, max(0.0, reinit_min - elapsed_min))
    if elapsed_min < reinit_min:
        return False

    old_lower, old_upper = job["lower_price"], job["upper_price"]
    half = (upper - lower) / 2
    job["lower_price"] = round(cur_price - half, 2)
    job["upper_price"] = round(cur_price + half, 2)
    job.pop("escaped_at", None)
    _escape_times.pop(job.get("ticker", ""), None)
    job["status"] = "reinit"
    # 2026-08-26 — 이탈 자동재설정이 알림(notify.send)만 남기고 job 자체엔
    # 아무 기록도 안 남아서, 대시보드에서 "몇 시에 왜 재설정됐는지"를 나중에
    # 다시 볼 방법이 없었음(사용자 요청) — 최근 20건만 보관.
    hist = job.setdefault("reinit_history", [])
    hist.append({
        "ts": now_kst(), "trigger_price": round(cur_price, 2),
        "old_range": f"{old_lower:,.1f}~{old_upper:,.1f}",
        "new_range": f"{job['lower_price']:,.1f}~{job['upper_price']:,.1f}",
    })
    job["reinit_history"] = hist[-20:]
    logger.info("그리드 자동 재설정 트리거: %s → 새 범위 %s~%s원",
                job.get("name"), f"{job['lower_price']:,.1f}", f"{job['upper_price']:,.1f}")
    return True


def _check_grid_safety(job: dict, cur_price: float) -> bool:
    """이탈 감지 → 손절(stop_loss_on_escape, 항상 평가) → 자동재설정
    (auto_reinit_minutes 설정 시에만)을 한 사이클에 순서대로 처리하는 통합
    진입점. main()은 auto_reinit_minutes 설정 여부와 무관하게 이 함수를
    호출해야 손절 안전장치가 항상 살아있는다(2026-08-22 버그 수정 핵심).
    Gist 저장 필요 시 True 반환."""
    changed, is_escaped = _track_escape(job, cur_price)
    if not is_escaped:
        return changed

    # 손절 먼저 — 손절이 일어났으면 이번 사이클은 종료(재설정은 다음 사이클에)
    if _check_stop_loss_on_escape(job, cur_price):
        return True

    if _check_auto_reinit(job, cur_price):
        return True

    return changed


# ─────────────────────────────────────────
# 고아 코인 동기화
# ─────────────────────────────────────────

def _sync_orphan_coins(job: dict) -> bool:
    """reinit 후 "그리드 자신이 매수 체결로 확보한 걸로 장부에 남아있는데" 현재
    격자엔 미추적인 코인(고아 코인)을 현재가 위 idle 격자에 지정가 매도로 등록.
    변경 발생 시 True 반환.

    2026-08-21 — 예전엔 Upbit 계좌 잔고 전체(actual_qty)를 기준으로 고아 여부를
    판단해서, 사용자가 같은 코인을 업비트 앱에서 직접 매매한 수량까지 "고아
    코인"으로 오판해 자동 매도 등록해버리는 위험이 있었음(job_coin_sell.py의
    auto_sell_by_rule()이 계좌 전체를 훑다 사용자 직접매매 코인을 자동매도한
    사고와 같은 종류 — 2026-08-21 사용자 요청으로 "그리드가 직접 산 코인에만"
    엄격히 한정). job["grid_owned_qty"](process_grid의 매수/매도 체결 시점마다
    누적·차감되는 장부, 계좌 잔고와 무관)를 기준 상한으로 쓰고, 실제 계좌 잔고와
    비교해 그 중 더 작은 값만 사용 — 그리드 장부에 없는 수량은 계좌에 아무리
    많이 있어도(=사용자 직접 매매분) 절대 건드리지 않는다."""
    ticker       = job["ticker"]
    grids        = job.get("grids", [])
    krw_per_grid = float(job.get("krw_per_grid", 0))

    # sell_uuid가 실제로 있는(=거래소에 진짜 매도주문이 걸려있는) 격자만
    # "추적중"으로 센다 — state만 보고 판단하면 위 process_grid()의
    # sell_waiting/sell_uuid="" 무방비 상태(2026-09-09 버그 수정 참고)를
    # "이미 추적중"으로 오판해 영원히 고아로 못 잡아내는 구멍이 있었음.
    # process_grid()가 매 사이클 그 상태를 자체 복구하므로 평소엔 여기 안
    # 걸리지만, 방어적으로 이 함수도 sell_uuid까지 확인하도록 맞춘다.
    tracked_qty = sum(
        float(g.get("coin_qty", 0))
        for g in grids if g.get("state") == "sell_waiting" and g.get("sell_uuid")
    )

    ledger_qty    = float(job.get("grid_owned_qty", 0))
    ledger_orphan = ledger_qty - tracked_qty
    if ledger_orphan < 1e-8:
        # 2026-08-30부터 매 사이클(30초) 호출돼서 info면 로그가 계속 쌓임 —
        # "고아 없음"(가장 흔한 정상 상태)은 debug로 낮춤.
        logger.debug("고아 코인 없음(그리드 장부 기준) %s: 장부보유 %.8f개 = 추적 %.8f개",
                     ticker, ledger_qty, tracked_qty)
        return False

    try:
        bal = upbit_api.get_balance()
    except Exception as e:
        logger.warning("고아 코인 동기화 — 잔고 조회 실패: %s", e)
        return False

    try:
        cur_price = upbit_api.get_price(ticker)["price"]
    except Exception as e:
        logger.warning("고아 코인 동기화 — 현재가 조회 실패 %s: %s", ticker, e)
        return False

    coin_key   = ticker.split("-")[-1].upper()
    actual_qty = 0.0
    for h in bal.get("holdings", []):
        if h.get("symbol", "").upper() == coin_key:  # ticker는 KRW-XRP, symbol은 XRP
            actual_qty = float(h.get("qty", 0))
            break

    # 그리드 장부상 고아 수량과 "계좌 잔고 - 추적중" 중 더 작은 쪽만 사용 —
    # 계좌에 실제로 없는 걸 팔 수는 없고(안전장치 ①), 계좌엔 있어도 장부보다
    # 많으면(=사용자 직접 매매분 포함) 장부를 넘는 초과분은 절대 건드리지
    # 않는다(안전장치 ② — 이번 수정의 핵심).
    orphan_qty = min(ledger_orphan, actual_qty - tracked_qty)
    if orphan_qty < 1e-8:
        logger.info("고아 코인 없음(계좌 잔고 기준) %s: 실제 %.8f개 = 추적 %.8f개",
                    ticker, actual_qty, tracked_qty)
        return False

    logger.warning("고아 코인 감지 %s: 그리드장부 %.8f개 · 실제잔고 %.8f개 - 추적 %.8f개 = 고아 %.8f개 (≈ %s원)",
                   ticker, ledger_qty, actual_qty, tracked_qty, orphan_qty,
                   f"{orphan_qty * cur_price:,.0f}")

    # 현재가 위 idle 격자에 낮은 가격순(현재가에 가까운 순)으로 매도 등록
    idle_above = sorted(
        [g for g in grids if g.get("state") == "idle" and float(g["level"]) > cur_price],
        key=lambda g: float(g["level"])
    )

    changed   = False
    remaining = orphan_qty

    for grid in idle_above:
        if remaining < 1e-8:
            break
        level    = float(grid["level"])
        grid_qty = _buy_qty(krw_per_grid, level)
        sell_qty = min(remaining, grid_qty)

        sell_price = upbit_api.round_ask_price(level)
        try:
            time.sleep(0.12)
            r = upbit_api.place_order(
                market=ticker, side="ask", ord_type="limit",
                price=sell_price, volume=sell_qty
            )
            grid.update(
                state="sell_waiting",
                sell_uuid=r["uuid"],
                coin_qty=sell_qty,
                last_sell_price=sell_price,
            )
            remaining -= sell_qty
            changed    = True
            logger.info("  고아 코인 매도 등록 %s원 %.8f개 UUID:%s",
                        f"{sell_price:,.0f}", sell_qty, r["uuid"][:8])
        except Exception as e:
            logger.error("  고아 코인 매도 등록 실패 %s원: %s", f"{level:,.0f}", e)

    if remaining > 1e-8:
        logger.warning("고아 코인 미등록 잔여: %s %.8f개 (≈ %s원) — idle 격자 여유 부족",
                       ticker, remaining, f"{remaining * cur_price:,.0f}")

    return changed


# ─────────────────────────────────────────
# 기존 보유물량 편입 (예수금 없이 그리드 시작)
# ─────────────────────────────────────────

def seed_held_inventory(job: dict, qty: float) -> bool:
    """그리드 등록 전부터 이미 보유 중이던 코인을 그리드에 편입한다.

    initialize_grid()는 현재가 아래 격자에 매수 주문만 걸기 때문에, 예수금이
    없는 상태로 그리드를 등록하면(이미 코인은 보유 중인데 살 돈이 없는 경우)
    매수 주문이 전부 실패하고 모든 격자가 idle로 남아 그리드가 아무 일도 안
    하게 된다(2026-08-27 사용자 리포트 — 리플 그리드 등록 후 매수대기/매도대기
    둘 다 0으로 방치됨). 이 함수는 현재가 위 idle 격자들에 보유 수량을
    나눠 매도 주문으로 등록해, 매도 체결 → 그 자리에 재매수(현금 확보) →
    다음 사이클부터 정상적인 그리드 사이클이 굴러가게 만든다.

    2026-08-21 계좌 전체 잔고를 자동으로 훑다 사용자 직접매매 코인까지 팔아버린
    사고(_sync_orphan_coins 주석 참고) 이후로 "그리드가 스스로 산 것만" 건드리는
    원칙을 지키고 있어서, 이 함수도 **호출자가 수량(qty)을 직접 명시**해야만
    동작한다 — 계좌 잔고를 자동으로 조회해 알아서 판단하지 않는다. 등록 시점에
    한 번 수동으로 호출하는 용도이며 main() 사이클에서 자동 호출하지 않는다.

    last_buy_price는 항상 한 격자 아래 가격으로 근사한다(실제 평균매수가를
    쓰지 않음) — 2026-08-27 실사고: 실제 평균매수가를 그대로 넣었더니, 시장이
    이미 그보다 3격자(REBALANCE_GRID_STEPS) 넘게 하락해있던 탓에 _rebalance_grid()의
    손절 로직이 "매수가 대비 크게 손실난 포지션"으로 오판해 지정가 체결을
    기다리지도 않고 편입 직후 첫 사이클에 바로 시장가 손절해버림(리플 101개
    분, -9,543원 손실). 근사치를 쓰면 편입 직후엔 "방금 산 것"처럼 보여
    손절 문턱에 걸리지 않고 정상적으로 지정가 체결을 기다린다 — 대신 손익
    통계가 실제 취득원가 기준보다 보수적으로(적게) 잡힌다.
    """
    ticker       = job["ticker"]
    grid_pct     = float(job["grid_pct"])
    grids        = job.get("grids", [])
    krw_per_grid = float(job.get("krw_per_grid", 0))

    try:
        cur_price = upbit_api.get_price(ticker)["price"]
    except Exception as e:
        logger.error("seed_held_inventory 현재가 조회 실패 %s: %s", ticker, e)
        return False

    idle_above = sorted(
        [g for g in grids if g.get("state") == "idle" and float(g["level"]) > cur_price],
        key=lambda g: float(g["level"])  # 현재가에 가까운 순
    )
    if not idle_above:
        logger.warning("seed_held_inventory: 현재가(%s원) 위 idle 격자 없음 — 편입 불가", f"{cur_price:,.0f}")
        return False

    changed   = False
    remaining = qty
    for grid in idle_above:
        if remaining < 1e-8:
            break
        level      = float(grid["level"])
        grid_qty   = _buy_qty(krw_per_grid, level)
        sell_qty   = min(remaining, grid_qty)
        sell_price = upbit_api.round_ask_price(level)
        # 한 격자 아래에서 산 것으로 근사 — 실제 평균매수가를 쓰면 손절 오작동
        # 위험이 있어 쓰지 않는다(위 함수 docstring 2026-08-27 사고 참고)
        buy_price_est = upbit_api.round_bid_price(level / (1 + grid_pct / 100))
        try:
            time.sleep(0.12)
            r = upbit_api.place_order(market=ticker, side="ask", ord_type="limit",
                                        price=sell_price, volume=sell_qty)
            grid.update(state="sell_waiting", sell_uuid=r["uuid"], coin_qty=sell_qty,
                        last_buy_price=buy_price_est, last_sell_price=sell_price)
            job["grid_owned_qty"] = round(job.get("grid_owned_qty", 0) + sell_qty, 8)
            remaining -= sell_qty
            changed = True
            logger.info("  기존보유 편입 매도등록 %s원 %.8f개 UUID:%s",
                        f"{sell_price:,.0f}", sell_qty, r["uuid"][:8])
        except Exception as e:
            logger.error("  기존보유 편입 매도등록 실패 %s원: %s", f"{level:,.0f}", e)

    if remaining > 1e-8:
        logger.warning("seed_held_inventory: %.8f개 미등록(idle 격자 부족, ≈%s원)",
                        remaining, f"{remaining * cur_price:,.0f}")

    return changed


# ─────────────────────────────────────────
# 메인
# ─────────────────────────────────────────

def _save_jobs(jobs: list) -> bool:
    if gist_writer._write_gist({"coin_grid_jobs.json": jobs}):
        UNSAVED_FILE.unlink(missing_ok=True)
        return True
    first = not UNSAVED_FILE.exists()
    UNSAVED_FILE.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
    if first:
        notify.send("⚠️ <b>코인 그리드 상태 저장 실패</b>\n  저장될 때까지 새 주문을 보류합니다")
    return False


def _merge_unsaved(unsaved: list, remote: list) -> list:
    """저장 못 한 상태(주문 UUID 포함)를 최신 Gist에 합친다. 그 사이 사용자가 중단·삭제한
    잡은 stopping으로 두어 걸려 있는 주문을 취소시킨다."""
    key = lambda j: (j.get("id"), j.get("ticker"), j.get("created_at"))
    mine = {key(j): j for j in unsaved}
    live = lambda j: any(g.get("buy_uuid") or g.get("sell_uuid") for g in j.get("grids", []))
    merged = []
    for r in remote:
        u = mine.pop(key(r), None)
        if u is None:
            merged.append(r)
            continue
        status = u.get("status")
        if r.get("status") in ("stopping", "reinit"):
            status = r["status"]
        elif r.get("status") == "stopped" and live(u):
            status = "stopping"
        merged.append({**u, "status": status})
    merged += [{**u, "status": "stopping"} for u in mine.values() if live(u)]
    return merged


def main():
    logger.info("그리드 잡 체크 시작")

    jobs = gist_writer._read_gist_file("coin_grid_jobs.json")
    if jobs is None:
        logger.error("그리드 잡 읽기 실패")
        return
    if UNSAVED_FILE.exists():
        jobs = _merge_unsaved(json.loads(UNSAVED_FILE.read_text(encoding="utf-8")), jobs)
        if not _save_jobs(jobs):
            logger.error("이전 그리드 상태 저장이 아직 실패 — 이번 사이클 주문 보류")
            return
    if not jobs:
        logger.info("등록된 그리드 잡 없음")
        return

    changed = False
    try:
        for job in jobs:
            status = job.get("status", "active")
            name   = job.get("name", job.get("ticker", "?"))

            if status == "stopping":
                logger.info("그리드 중단 처리: %s", name)
                stop_grid(job)
                changed = True

            elif status == "reinit":
                logger.info("그리드 재초기화: %s", name)
                carried = _extract_held_inventory(job)  # stop_grid 전에 보유물량 원가 회수
                stop_grid(job)          # 기존 주문 전부 취소
                job["status"] = "init"  # stop_grid 가 stopped 로 바꾼 것을 init 으로 재설정
                if initialize_grid(job, carried=carried):
                    changed = True
                    if _sync_orphan_coins(job):
                        changed = True
                else:
                    changed = True      # stop 만 됐어도 저장 필요

            elif status in ("init",) or (status == "active" and not job.get("grids")):
                # grids:[] 상태에서도 이탈 체크 (escaped_at 미설정 버그 수정) — 보유
                # 코인이 없는 상태라 손절 대상은 없지만, 일관성을 위해 동일 진입점 사용.
                if status == "active":
                    try:
                        cur_p = upbit_api.get_price(job["ticker"])["price"]
                        if _check_grid_safety(job, cur_p):
                            changed = True
                    except Exception as e:
                        logger.warning("이탈 체크 실패 %s: %s", name, e)

                if job.get("status") == "reinit":
                    logger.info("그리드 재초기화 실행: %s", name)
                    carried = _extract_held_inventory(job)
                    stop_grid(job)
                    job["status"] = "init"
                    if initialize_grid(job, carried=carried):
                        changed = True
                        if _sync_orphan_coins(job):
                            changed = True
                    else:
                        changed = True
                elif not job.get("escaped_at"):
                    logger.info("그리드 초기화: %s", name)
                    if initialize_grid(job):
                        changed = True
                        if _sync_orphan_coins(job):
                            changed = True
                else:
                    logger.info("이탈 감지 후 reinit 대기 중: %s", name)

            elif status == "active":
                logger.info("그리드 처리: %s", name)
                is_escaped = False
                # 이탈 감지 + 손절(stop_loss_on_escape) + 자동재설정(auto_reinit_minutes)
                # — 2026-08-22 수정: auto_reinit_minutes 설정 여부와 무관하게 항상 평가.
                # 예전엔 이 블록 전체가 auto_reinit_minutes 설정된 잡에서만 돌아서,
                # stop_loss_on_escape만 켜고 auto_reinit_minutes를 안 쓴 잡은 손절
                # 안전장치 자체가 영구히 발동 안 하는 버그가 있었음(_check_grid_safety
                # 주석 참고, 사용자가 반복 리포트).
                if job.get("grids"):
                    try:
                        cur_for_reinit = upbit_api.get_price(job["ticker"])["price"]
                        if _check_grid_safety(job, cur_for_reinit):
                            changed = True
                        is_escaped = bool(job.get("escaped_at"))  # 이탈 중이면 True
                    except Exception as e:
                        logger.warning("이탈 체크 현재가 조회 실패 %s: %s", name, e)

                # reinit 전환된 경우 즉시 처리
                if job.get("status") == "reinit":
                    logger.info("그리드 재초기화 실행 (이탈 자동 재설정): %s", name)
                    carried = _extract_held_inventory(job)
                    stop_grid(job)
                    job["status"] = "init"
                    if initialize_grid(job, carried=carried):
                        changed = True
                        if _sync_orphan_coins(job):
                            changed = True
                    else:
                        changed = True
                elif is_escaped:
                    # 이탈 중 — 새 매수 주문 등록 방지
                    logger.info("이탈 대기 중 — 그리드 처리 스킵: %s", name)
                else:
                    if process_grid(job):
                        changed = True
    except Exception:
        changed = True   # 처리 중 오류가 나도 이미 낸 주문은 기록해야 한다
        raise
    finally:
        if changed:
            _save_jobs(jobs)

    logger.info("그리드 잡 체크 완료")


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    main()
