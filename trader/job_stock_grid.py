"""
주식 그리드 트레이딩 잡

전략:
  - 지정 가격 범위를 grid_pct% 간격으로 나눠 지정가 매수 주문 일괄 등록
  - 매수 체결(미체결 목록 소멸) -> 상위 격자에 지정가 매도 주문 등록
  - 매도 체결 -> 동일 격자에 매수 주문 재등록 (사이클 반복)

상태: job.status = init -> active -> stopping -> stopped
      grid.state = idle | buy_waiting | sell_waiting

동시활성 상한: job.max_active_orders (기본 DEFAULT_MAX_ACTIVE_ORDERS) —
  buy_waiting + sell_waiting 합계 기준. 예수금이 그리드 하나에 과도하게
  묶여 다른 매매에 못 쓰이는 것을 막기 위함.

재초기화(reinit) 시 보유물량 이월: stop_grid()는 미체결 주문만 취소할 뿐
  이미 매수 체결되어 보유 중인 주식은 계좌에 그대로 남는다. 재초기화 전
  _extract_held_inventory()로 보유물량을 회수해 initialize_grid()의
  carried 인자로 넘겨, 새 그리드에서도 매도 주문을 이어서 추적한다
  (분실/고아물량 방지).

KRX 정규장 동시호가(08:30~09:00 KST) 동안은 현재가가 예상체결가라
실제 체결가와 다를 수 있어, 이 구간에는 범위이탈/재초기화/체결처리 등
가격판단을 전부 보류한다 (kis_api._is_krx_call_auction() 참고).

설정 파일 (Gist): stock_grid_jobs.json
"""
import json
import logging
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta

import kis_api
import gist_writer
import notify

KST = timezone(timedelta(hours=9))
DEFAULT_MAX_ACTIVE_ORDERS = 6  # job.max_active_orders 미설정 시 기본값
MIN_QTY = 1
FUNDS_FAIL_LIMIT = 3   # 잔액 부족이 이만큼 반복되면 새 매수 중단
FUNDS_ERRORS = ("주문가능금액", "잔고부족", "insufficient")
# Gist 저장에 실패한 잡 상태를 보관 — 저장되기 전까지는 새 주문을 내지 않는다
UNSAVED_FILE = Path(__file__).with_name("stock_grid_unsaved.json")

logger = logging.getLogger(__name__)


def now_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


def build_levels(lower: float, upper: float, grid_pct: float) -> list:
    levels, price = [], lower
    while price <= upper * 1.0001:
        levels.append(kis_api.round_price(price))
        price *= (1 + grid_pct / 100)
    return sorted(set(levels))


class BuyPaused(Exception):
    pass


def _is_funds_error(e: Exception) -> bool:
    return any(k in str(e) for k in FUNDS_ERRORS)


def _place_buy(job: dict, qty: int, price: int = 0, order_type: str = "limit") -> dict:
    """그리드 매수 주문. 잔액 부족이 연속 FUNDS_FAIL_LIMIT번이면 job.buy_paused를 켠다."""
    if job.get("buy_paused"):
        raise BuyPaused("잔액 부족으로 매수 중지 상태")
    try:
        r = kis_api.place_order(job["ticker"], "BUY", qty, price, order_type)
    except Exception as e:
        if _is_funds_error(e):
            job["funds_fail_count"] = job.get("funds_fail_count", 0) + 1
            logger.warning("  잔액 부족 %d/%d — %s %d주 %s원", job["funds_fail_count"],
                           FUNDS_FAIL_LIMIT, job["ticker"], qty, f"{price:,}")
            if job["funds_fail_count"] >= FUNDS_FAIL_LIMIT:
                job["buy_paused"] = True
        raise
    job.pop("funds_fail_count", None)
    return r


def _apply_buy_pause(job: dict) -> bool:
    """매수 중지된 잡의 후처리. 보유 주식의 매도 주문은 건드리지 않고, 보유·대기 주문이
    하나도 없으면 그리드를 중지한다. 잡이 바뀌면 True."""
    if not job.get("buy_paused") or job.get("status") != "active":
        return False
    changed = False
    name = job.get("name", job.get("ticker", "?"))
    busy = any(g.get("order_no") or g.get("qty", 0) > 0 and g.get("state") != "buy_waiting"
               for g in job.get("grids", []))
    if not job.get("paused_notified"):
        job["paused_notified"] = True
        changed = True
        notify.send(f"⛔ <b>주식 그리드 매수 중지</b>  {name}\n  잔액 부족 {FUNDS_FAIL_LIMIT}회 — "
                    + ("남은 매도 주문만 유지합니다" if busy else "그리드를 중지합니다"))
    if not busy:
        job["status"] = "stopped"
        changed = True
        logger.warning("잔액 부족으로 그리드 중지: %s", name)
    return changed


def _buy_qty(krw: float, price: int) -> int:
    return max(MIN_QTY, int(krw / price))


REBALANCE_GRID_STEPS = 3  # 실시간 추적/손절 판단 기준 — "N격자 이상 벌어지면"


def _rebalance_grid(job: dict, grids: list, cur_price: float, market_open: bool) -> bool:
    """매 사이클(30초)마다 실시간으로 가격을 따라가도록 두 가지를 처리한다
    (2026-08-23, 사용자 요청 — "계속 따라다니면서 걸어줘, 손절도 해도 되는 것으로".
    코인 그리드(job_coin_grid.py)와 동일 로직, KIS API 차이만 반영):

    1) 아직 체결 안 된 매수 대기 주문이 현재가보다 REBALANCE_GRID_STEPS(3)격자 이상
       아래로 뒤처지면 취소하고 사다리 최상단 위로 재배치.
    2) 보유 중인(매도 대기) 포지션이 매수가 대비 REBALANCE_GRID_STEPS(3)격자 이상
       손실이면 시장가로 손절하고 사다리 최하단 아래로 재배치.

    KIS는 Upbit의 get_order 같은 "체결가 즉시 재조회" 수단이 없어(기존 체결감지도
    미체결 목록 소멸 여부로만 판단) 취소 레이스 확인을 미체결 목록(pending) 재조회로
    대신한다: 취소 시도 *전*에 이미 pending에 없으면 건드리지 않고(이미 체결/취소된
    것) 그대로 두어 아래 일반 체결감지 루프에 맡기고, 취소 *후*에도 pending 캐시를
    무효화하고 다시 확인해서 실제로 사라졌을 때만 재배치를 진행한다. 손절 체결가는
    시장가 주문의 실제 체결가를 바로 재조회할 방법이 없어 이번 사이클의 cur_price로
    근사한다(시장가라 큰 괴리는 없을 것으로 봄 — 필요시 추후 정교화)."""
    if not market_open or cur_price is None or len(grids) < 2:
        return False
    ticker     = job["ticker"]
    grid_pct   = float(job["grid_pct"])
    today_str  = datetime.now(KST).strftime("%Y-%m-%d")
    step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS
    changed    = False

    # ── 너무 뒤처진 미체결 매수 대기 주문 재배치 ──────────────────
    for grid in grids:
        if grid.get("state") != "buy_waiting":
            continue
        level = float(grid["level"])
        if cur_price < level * step_ratio:
            continue
        order_no = grid.get("order_no", "")
        if not order_no or order_no not in _get_pending_set():
            continue  # 이미 체결/취소됨 — 일반 체결감지 루프에 맡김
        try:
            kis_api.cancel_order(order_no, grid.get("org_no", ""))
        except Exception as e:
            logger.error("  재배치용 매수취소 실패 %s원: %s", f"{level:,}", e)
            continue
        _invalidate_pending()
        if order_no in _get_pending_set():
            logger.warning("  재배치용 매수취소 확인 실패(여전히 미체결 목록에 있음) %s원", f"{level:,}")
            continue

        top = max(float(g["level"]) for g in grids)
        new_level = kis_api.round_price(top * (1 + grid_pct / 100))
        # 2026-12-26 — 재배치 목표가 현재가 이상이면 "지정가 매수"가 아니라 즉시 시장가
        # 체결되는 주문이 된다(12/23 실사고: 현재가 52,300원인데 55,300원으로 재배치 →
        # 장부엔 55,300 매수, 실제론 시장가 체결). 그 경우엔 레벨을 옮기지 않고 idle로만
        # 되돌려서 _fill_idle이 현재가 아래 가장 가까운 레벨에 다시 걸게 한다.
        if new_level >= cur_price:
            new_level = int(level)
        grid.update(level=new_level, state="idle", order_no="", org_no="",
                    qty=0, last_buy_price=0, last_sell_price=0)
        changed = True
        logger.info("↗ 미체결 매수 재배치: %s %s원 → %s원  (현재가 %s원, %d격자 이상 뒤처짐)",
                    job.get("name", ticker), f"{level:,}", f"{new_level:,}",
                    f"{cur_price:,}", REBALANCE_GRID_STEPS)

    # ── N격자 이상 손실 난 보유 포지션 손절 ────────────────────
    for grid in grids:
        if grid.get("state") != "sell_waiting":
            continue
        buy_price = float(grid.get("last_buy_price", 0) or 0)
        if buy_price <= 0:
            continue
        if cur_price > buy_price / step_ratio:
            continue
        order_no = grid.get("order_no", "")
        if not order_no or order_no not in _get_pending_set():
            continue  # 이미 목표가 체결/취소됨 — 일반 체결감지 루프에 맡김(이중매도 방지)
        try:
            kis_api.cancel_order(order_no, grid.get("org_no", ""))
        except Exception as e:
            logger.error("  손절용 매도취소 실패 %s원: %s", f"{buy_price:,}", e)
            continue
        _invalidate_pending()
        if order_no in _get_pending_set():
            logger.warning("  손절용 매도취소 확인 실패(여전히 미체결 목록에 있음) %s원", f"{buy_price:,}")
            continue

        qty = grid.get("qty", 0)
        try:
            r = kis_api.place_order(ticker, "SELL", qty, order_type="market")
            _invalidate_pending()
        except Exception as e:
            logger.error("  !!! 손절 시장가 매도 실패 %s %s원 %d주: %s — 지정가 재등록 시도",
                        ticker, f"{buy_price:,}", qty, e)
            try:
                fallback_price = int(grid.get("last_sell_price") or buy_price * (1 + grid_pct / 100))
                r2 = kis_api.place_order(ticker, "SELL", qty, fallback_price, "limit")
                grid.update(order_no=r2["order_no"], org_no=r2.get("org_no", ""), order_date=today_str)
                _invalidate_pending()
            except Exception as e2:
                grid.update(order_no="", org_no="")
                logger.error("  !!! 손절 실패 + 지정가 재등록도 실패 — 무방비 포지션: %s %d주 @ %s원: %s",
                            ticker, qty, f"{buy_price:,}", e2)
            continue

        sell_exec = cur_price  # KIS 시장가 체결가 즉시 재조회 수단이 없어 근사(위 docstring 참고)
        pnl = (sell_exec * (1 - kis_api.SELL_FEE) - buy_price * (1 + kis_api.BUY_FEE)) * qty
        job["total_profit_krw"] = round(job.get("total_profit_krw", 0) + pnl, 0)
        job["trade_count"]      = job.get("trade_count", 0) + 1
        _now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
        hist = job.setdefault("trade_history", [])
        hist.append({"date": _now[:10], "time": _now[11:],
                     "buy_time": grid.get("buy_time", ""),
                     "buy_price": round(buy_price, 2), "sell_price": round(sell_exec, 2),
                     "qty": qty, "profit": round(pnl, 2), "reason": "손절"})
        if len(hist) > 500:
            job["trade_history"] = hist[-500:]
        logger.info("★ 손절체결 @ %s원 손익 %+.0f원 (매수가 %s원, %d격자 이상 손실)",
                    f"{sell_exec:,}", pnl, f"{buy_price:,}", REBALANCE_GRID_STEPS)

        bottom = min(float(g["level"]) for g in grids)
        new_level = kis_api.round_price(bottom / (1 + grid_pct / 100))
        grid.update(level=new_level, state="idle", order_no="", org_no="",
                    qty=0, last_buy_price=0, last_sell_price=0)
        changed = True

    # 2026-12-26 — 예전엔 여기서 job.lower_price/upper_price를 격자 최저/최고 레벨로
    # 덮어썼는데, 재배치로 사다리가 현재가를 따라 올라가면 상한도 같이 올라가서
    # 현재가가 항상 "범위 안"으로 판정됐다. 그 결과 _check_out_of_range의 이탈 타이머
    # (auto_reinit_minutes)가 계속 리셋돼 범위 재설정이 영원히 발동하지 않았다
    # (12/23 두산에너빌리티: 14번 재배치, 재설정 0번). 범위는 초기화/재초기화 때만 바꾼다.
    return changed


_pending_cache: dict = {}
_pending_fetched_at: float = 0.0


def _get_pending_set() -> set:
    global _pending_cache, _pending_fetched_at
    now = time.monotonic()
    if now - _pending_fetched_at < 30:
        return set(_pending_cache.keys())
    try:
        orders = kis_api.get_pending_orders()
        _pending_cache = {o["order_no"]: o for o in orders if o["order_no"]}
        _pending_fetched_at = now
    except Exception as e:
        logger.warning("미체결 조회 실패: %s", e)
    return set(_pending_cache.keys())


def _invalidate_pending():
    global _pending_fetched_at
    _pending_fetched_at = 0.0


# ── 체결 검증 (2026-12-26) ─────────────────────────────────────
# 예전엔 "주문번호가 미체결 목록에서 사라짐 = 체결"로 간주해서, KRX 15:30 마감으로
# 당일 주문이 소멸하거나 거부/취소된 경우도 체결로 기록되어 장부(trade_history)에
# 가짜 수익이 쌓이고 격자 상태가 실제 계좌와 어긋났다(실측: 12/11~12/24 장부
# +36,417원 vs KIS 체결 기준 +5,375원). 이제 미체결에서 사라진 주문은 KIS 일별
# 체결내역에 그 주문번호가 있어야만 체결로 인정하고, 체결가도 실제 평균체결가를 쓴다.
EXPIRE_CONFIRM_SEC = 60      # 체결내역 반영 지연 가능성 — 이 시간 동안 체결내역에 없을 때만 "만료"로 판정
_EXEC_TTL_SEC      = 15
_exec_cache: dict  = {"at": 0.0, "date": "", "map": None}
_vanished_since: dict = {}   # order_no -> 처음 "미체결에서 사라짐"을 본 monotonic 시각


def _get_exec_map(date_str: str):
    """date_str(YYYY-MM-DD) 하루치 KIS 체결내역을 {order_no: execution}로 반환. 조회 실패 시 None."""
    now = time.monotonic()
    if (_exec_cache["map"] is not None and _exec_cache["date"] == date_str
            and now - _exec_cache["at"] < _EXEC_TTL_SEC):
        return _exec_cache["map"]
    try:
        rows = kis_api.get_daily_executions(date_str.replace("-", ""))
    except Exception as e:
        logger.warning("체결내역 조회 실패 — 체결 판정 보류: %s", e)
        return None
    exec_map = {r["order_no"]: r for r in rows if r.get("order_no")}
    _exec_cache.update(at=now, date=date_str, map=exec_map)
    return exec_map


def _fill_verdict(order_no: str, order_date: str, today_str: str):
    """미체결 목록에서 사라진 주문의 정체를 판정한다.
    반환: ("filled", execution) / ("expired", None) / (None, None)=아직 판단 보류."""
    exec_map = _get_exec_map(order_date or today_str)
    if exec_map is None:
        return None, None
    ex = exec_map.get(order_no)
    if ex and ex.get("qty", 0) > 0:
        _vanished_since.pop(order_no, None)
        return "filled", ex
    first = _vanished_since.setdefault(order_no, time.monotonic())
    if time.monotonic() - first < EXPIRE_CONFIRM_SEC:
        return None, None
    _vanished_since.pop(order_no, None)
    return "expired", None


def _free_shares(ticker: str, grids: list):
    """계좌 보유수량 중 이미 매도 격자(sell_waiting)에 배정된 수량을 뺀 '자유 물량'.
    조회 실패 시 None."""
    try:
        bal = kis_api.get_balance()
    except Exception as e:
        logger.warning("잔고 조회 실패 — 고아물량 판정 보류: %s", e)
        return None
    held = sum(h["qty"] for h in bal.get("holdings", []) if h.get("ticker") == ticker)
    committed = sum(int(g.get("qty", 0) or 0) for g in grids if g.get("state") == "sell_waiting")
    return held - committed


def _extract_held_inventory(job: dict) -> list:
    """재초기화 전, 실제 보유 중인(매수 체결된) 물량을 회수한다.
    stop_grid()는 미체결 주문만 취소하므로 보유 주식 자체는 계좌에 남는데,
    grids 배열을 통째로 새로 만들면 그 물량이 추적에서 빠져 고아가 된다."""
    pending = _get_pending_set()
    grid_pct = float(job.get("grid_pct", 1.5))
    held = []
    for g in job.get("grids", []):
        state    = g.get("state")
        order_no = g.get("order_no", "")
        qty      = g.get("qty", 0)
        if qty <= 0:
            continue
        if state == "sell_waiting":
            held.append({
                "qty":        qty,
                "buy_price":  g.get("last_buy_price", int(g["level"])),
                "sell_price": g.get("last_sell_price") or kis_api.round_price(
                    g.get("last_buy_price", int(g["level"])) * (1 + grid_pct / 100)),
            })
        elif state == "buy_waiting" and order_no and order_no not in pending:
            # 감지되지 않은 매수 체결 — 다음 사이클을 기다리지 않고 바로 회수.
            # 2026-12-26: 미체결 목록에서 사라졌다는 것만으론 체결이 아니므로(만료/취소 가능)
            # KIS 체결내역으로 실제 체결이 확인된 경우에만 회수한다.
            verdict, ex = _fill_verdict(order_no, g.get("order_date", ""),
                                        datetime.now(KST).strftime("%Y-%m-%d"))
            if verdict == "filled":
                level = int(g["level"])
                bp = int(ex.get("price") or level)
                held.append({
                    "qty":        int(ex.get("qty") or qty),
                    "buy_price":  bp,
                    "sell_price": kis_api.round_price(bp * (1 + grid_pct / 100)),
                })
        elif state == "idle":
            # 매도등록/재매수 실패 후 idle로 남으며 수량만 남은 "고아물량" —
            # 이 분기가 없으면 sell_waiting/buy_waiting만 보는 위 조건들에
            # 걸리지 않아 재초기화가 와도 영구히 회수되지 않았음(2026-08-28
            # 실사용자 리포트로 발견 — 두산에너빌리티 1주가 이 상태로 방치돼
            # 있었음).
            held.append({
                "qty":        qty,
                "buy_price":  g.get("last_buy_price") or int(g["level"]),
                "sell_price": g.get("last_sell_price") or kis_api.round_price(
                    (g.get("last_buy_price") or int(g["level"])) * (1 + grid_pct / 100)),
            })
    return held


def initialize_grid(job: dict, carried: list = None) -> bool:
    ticker       = job["ticker"]
    grid_pct     = float(job.get("grid_pct", 1.5))
    lower        = float(job.get("lower_price", 0))
    upper        = float(job.get("upper_price", 0))
    krw_per_grid = float(job.get("krw_per_grid", 100000))
    max_active   = int(job.get("max_active_orders", DEFAULT_MAX_ACTIVE_ORDERS))
    carried      = carried or []

    if lower <= 0 or upper <= 0 or upper <= lower:
        logger.error("가격 범위 오류: %s lower=%s upper=%s", ticker, lower, upper)
        return False

    try:
        info = kis_api.get_price(ticker)
        cur_price = int(info["stck_prpr"])
    except Exception as e:
        logger.error("현재가 조회 실패 %s: %s", ticker, e)
        return False

    levels = build_levels(lower, upper, grid_pct)

    # 초기 시장가 매수 1건 — 그리드가 하락만 기다리면 가격이 계속 오르기만
    # 하는 장에서 지정가 매수가 영원히 체결 안 될 수 있어(2026-08-28
    # 사용자 리포트), 이월물량이 없을 때만(중복매수 방지) 현재가 부근에서
    # 즉시 1건 매수해 최소 1건은 보유하고 시작한다.
    paused = bool(job.get("buy_paused"))
    will_init_buy = not carried and not paused
    buy_candidates = [l for l in levels if l < cur_price]
    remaining_active = max(0, max_active - len(carried) - (1 if will_init_buy else 0))
    active_buy_set = set(buy_candidates[-remaining_active:]) if remaining_active and not paused else set()

    logger.info("그리드 초기화 %s: 격자 %d개 현재가 %s원 (이월물량 %d건, 활성상한 %d)",
                ticker, len(levels), f"{cur_price:,}", len(carried), max_active)

    grids = []
    step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS

    # 이월 보유물량 — 매도 주문 재등록 (재초기화로 인한 고아물량 방지)
    for h in carried:
        qty, buy_price, sell_price = h["qty"], h["buy_price"], h["sell_price"]
        # 2026-08-27 코인 그리드 실사고(seed_held_inventory가 실제 평균매수가를
        # 그대로 반영하다 시장이 이미 그보다 3격자 넘게 하락한 상태여서
        # _rebalance_grid가 지정가 체결을 기다리지도 않고 즉시 시장가
        # 손절해버림, 리플 101개분 -9,543원 손실)와 동일 위험 방지 — 이미
        # 3격자 이상 하락한 실제 취득가를 그대로 쓰면 재초기화 직후 첫
        # 사이클에 바로 손절될 수 있어, 그 경우 현재가 기준 근사가로 대체
        # (손익 통계는 실제보다 보수적으로 잡힘 — 안전을 위한 트레이드오프).
        # 과거엔 이월 sell_price 기준으로 근사했으나 낙폭이 그보다 더 크면
        # 여전히 오탐할 수 있어, 현재가에 직접 앵커링해 드리프트와 무관하게
        # 항상 안전하도록 수정.
        if cur_price <= buy_price / step_ratio:
            buy_price  = kis_api.round_price(cur_price)
            sell_price = kis_api.round_price(cur_price * (1 + grid_pct / 100))
        grid = {"level": buy_price, "state": "sell_waiting", "order_no": "", "org_no": "",
                "qty": qty, "last_buy_price": buy_price, "last_sell_price": sell_price,
                "order_date": str(datetime.now(KST).date())}
        try:
            time.sleep(0.25)
            r = kis_api.place_order(ticker, "SELL", qty, sell_price, "limit")
            grid.update(order_no=r["order_no"], org_no=r.get("org_no", ""))
            logger.info("  이월물량 매도재등록 %s원 %d주 %s", f"{sell_price:,}", qty, r["order_no"])
        except Exception as e:
            logger.error("  이월물량 매도등록실패 %s원 (다음 사이클 재시도): %s", f"{sell_price:,}", e)
        grids.append(grid)
    if carried:
        _invalidate_pending()

    if will_init_buy:
        qty0 = _buy_qty(krw_per_grid, cur_price)
        try:
            time.sleep(0.25)
            r0 = _place_buy(job, qty0, order_type="market")
            _invalidate_pending()
            above = [l for l in levels if l > cur_price]
            sell_price0 = above[0] if above else kis_api.round_price(cur_price * (1 + grid_pct / 100))
            time.sleep(0.25)
            r1 = kis_api.place_order(ticker, "SELL", qty0, sell_price0, "limit")
            lvl0 = kis_api.round_price(cur_price)   # NXT 현재가는 호가단위에 안 맞을 수 있음
            grids.append({"level": lvl0, "state": "sell_waiting",
                          "order_no": r1["order_no"], "org_no": r1.get("org_no", ""),
                          "qty": qty0, "last_buy_price": cur_price, "last_sell_price": sell_price0,
                          "order_date": str(datetime.now(KST).date())})
            _invalidate_pending()
            logger.info("  초기 시장가매수 %s원 %d주 -> 매도등록 %s원", f"{cur_price:,}", qty0, f"{sell_price0:,}")
        except Exception as e:
            logger.error("  초기 시장가매수 실패(지정가 사다리만으로 시작): %s", e)

    funds_exhausted = False
    for level in levels:
        grid = {"level": level, "state": "idle", "order_no": "", "org_no": "",
                "qty": 0, "last_buy_price": 0, "last_sell_price": 0}
        if level in active_buy_set and not funds_exhausted:
            qty = _buy_qty(krw_per_grid, level)
            try:
                time.sleep(0.25)
                r = _place_buy(job, qty, level)
                grid.update(state="buy_waiting", order_no=r["order_no"],
                            org_no=r.get("org_no", ""), qty=qty, last_buy_price=level,
                            order_date=str(datetime.now(KST).date()))
                logger.info("  매수등록 %s원 %d주 %s", f"{level:,}", qty, r["order_no"])
                _invalidate_pending()
            except Exception as e:
                err = str(e)
                if any(k in err for k in FUNDS_ERRORS):
                    funds_exhausted = True
                else:
                    logger.error("  격자매수실패 %s원: %s", f"{level:,}", e)
        grids.append(grid)

    buy_cnt = sum(1 for g in grids if g["state"] == "buy_waiting")
    sell_cnt = sum(1 for g in grids if g["state"] == "sell_waiting")
    # lower/upper는 요청값(호가 틱 반올림 전 raw 값)을 그대로 저장해왔는데,
    # build_levels()가 각 레벨을 kis_api.round_price()로 실제 호가 틱에
    # 맞춰 반올림하면서 최저/최고 레벨이 저장된 lower/upper와 어긋나는
    # 경우가 있었음(2026-08-28 사용자 리포트: "하한보다 매수 대기의 가격이
    # 더 낮아" — 예: lower_price=87,178원인데 실제 매수 격자는 87,100원).
    # 화면에 표시되는 범위가 실제 격자와 항상 정확히 일치하도록, 조립이
    # 끝난 grids 배열의 실제 최저/최고 레벨로 lower/upper를 다시 맞춘다.
    actual_lower = min(float(g["level"]) for g in grids)
    actual_upper = max(float(g["level"]) for g in grids)
    job.update(grids=grids, init_price=cur_price, status="active", initialized_at=now_kst(),
               lower_price=actual_lower, upper_price=actual_upper)
    carried_note = f"  이월보유 {sell_cnt}건\n" if carried else ""
    notify.send(
        f"📊 <b>주식 그리드 초기화</b>  {job.get('name', ticker)}\n"
        f"  범위 {lower:,.0f}~{upper:,.0f}원  격자 {len(levels)}개  간격 {grid_pct}%\n"
        f"  현재가 {cur_price:,}원  매수주문 {buy_cnt}개  (활성상한 {max_active}건)\n"
        f"{carried_note}"
    )
    return True


def _fill_idle(grids, job, cur_price, krw_per_grid, bwc_fn, max_active):
    if job.get("buy_paused") or bwc_fn() >= max_active:
        return
    candidates = sorted(
        [g for g in grids if g.get("state") == "idle" and int(g["level"]) < cur_price],
        key=lambda g: -int(g["level"])
    )
    for grid in candidates:
        if bwc_fn() >= max_active:
            break
        level = kis_api.round_price(int(grid["level"]))
        grid["level"] = level
        qty = _buy_qty(krw_per_grid, level)
        try:
            time.sleep(0.25)
            r = _place_buy(job, qty, level)
            grid.update(state="buy_waiting", order_no=r["order_no"],
                        org_no=r.get("org_no",""), qty=qty, last_buy_price=level,
                        order_date=str(datetime.now(KST).date()))
            _invalidate_pending()
            logger.info("  idle보충 %s원 %d주 %s", f"{level:,}", qty, r["order_no"])
            break
        except Exception as e:
            if _is_funds_error(e):
                break
            logger.error("  idle보충실패 %s원: %s", f"{level:,}", e)


def process_grid(job: dict, cur_price: int = None) -> bool:
    ticker       = job["ticker"]
    grid_pct     = float(job.get("grid_pct", 1.5))
    krw_per_grid = float(job.get("krw_per_grid", 100000))
    max_active   = int(job.get("max_active_orders", DEFAULT_MAX_ACTIVE_ORDERS))
    grids        = job.get("grids", [])
    changed      = False
    pause_before = (job.get("funds_fail_count"), job.get("buy_paused"))

    _now_kst    = datetime.now(KST)
    today_str   = _now_kst.strftime("%Y-%m-%d")
    # KRX 정규장 + NXT 프리마켓/애프터마켓 전부 포함.
    # (과거 "정규시장(112) 시간 주문불가" 오류의 원인은 구버전 TR_ID(TTTC0802U/0801U)와
    #  존재하지 않는 ORD_SVR_DVSN_CD 필드 사용 때문이었음 — place_order()/cancel_order()를
    #  신TR_ID(TTTC0012U/0011U) + EXCG_ID_DVSN_CD로 수정하여 근본 해결, 실거래로 검증됨)
    market_open = kis_api.is_any_market_open()

    # 실시간 가격 추적/손절 — 매 사이클마다 판단(2026-08-23). 아래 pending 스냅샷을
    # 뜨기 전에 실행해서, 재배치로 취소된 주문이 아래 일반 체결감지 루프에서 stale한
    # pending 값 때문에 잘못 처리되지 않게 한다.
    if _rebalance_grid(job, grids, cur_price, market_open):
        changed = True

    pending = _get_pending_set()

    def bwc():
        return sum(1 for g in grids if g.get("state") in ("buy_waiting", "sell_waiting"))

    free_cache = None   # 고아물량 판정용 '자유 물량'(이번 사이클 첫 필요 시 1회 조회)
    for i, grid in enumerate(grids):
        state    = grid.get("state", "idle")
        level    = int(grid["level"])
        # 호가단위에 안 맞는 레벨(예: 초기 시장가 매수 격자가 NXT 현재가 52,250원 그대로
        # 저장됨 → 재매수 때마다 "주식주문호가단위 오류" 반복, 12/22~12/24 수천 건)을 정규화
        _rl = kis_api.round_price(level)
        if _rl != level:
            grid["level"] = level = _rl
            changed = True
        order_no = grid.get("order_no", "")

        if state == "buy_waiting" and order_no:
            if order_no not in pending:
                order_date = grid.get("order_date", "")
                verdict, ex = (None, None)
                if market_open:
                    verdict, ex = _fill_verdict(order_no, order_date, today_str)
                if market_open and verdict is None:
                    pass   # 체결내역 조회 실패/반영 지연 — 다음 사이클에 다시 판정
                elif verdict == "expired":
                    # 체결 없이 사라짐(전일 만료, 15:30 KRX 마감, 거부/취소) — 같은 가격으로 재등록
                    if market_open:
                        qty2 = _buy_qty(krw_per_grid, level)
                        try:
                            time.sleep(0.25)
                            r = _place_buy(job, qty2, level)
                            grid.update(state="buy_waiting", order_no=r["order_no"],
                                        org_no=r.get("org_no",""), qty=qty2,
                                        last_buy_price=level, order_date=today_str)
                            changed = True
                            _invalidate_pending()
                            logger.info("↻미체결 소멸→재등록(매수) %s원 %d주", f"{level:,}", qty2)
                        except Exception as e:
                            grid.update(state="idle", order_no="", org_no="", qty=0)
                            logger.error("만료재등록실패(매수) %s원: %s", f"{level:,}", e)
                elif verdict == "filled":
                    # 체결내역에서 확인된 매수 체결 → 매도 등록 (장 중에만 처리)
                    if market_open:
                        qty = grid["qty"]
                        if ex.get("qty", qty) != qty:
                            logger.warning("부분체결 감지(매수 %s원): 주문 %d주 / 체결 %d주 — 체결수량으로 보정", f"{level:,}", qty, ex["qty"])
                            qty = grid["qty"] = int(ex["qty"])
                        avg = ex.get("price") or grid["last_buy_price"]   # 실제 평균체결가
                        grid["last_buy_price"] = avg
                        _buy_time = datetime.now(KST).strftime("%H:%M")
                        grid.update(order_no="", org_no="", buy_time=_buy_time)
                        sell_price = kis_api.round_price(avg * (1 + grid_pct / 100))
                        if i + 1 < len(grids):
                            sell_price = max(sell_price, int(grids[i+1]["level"]))
                        try:
                            time.sleep(0.25)
                            r = kis_api.place_order(ticker, "SELL", qty, sell_price, "limit")
                            grid.update(state="sell_waiting", order_no=r["order_no"],
                                        org_no=r.get("org_no",""), last_sell_price=sell_price,
                                        order_date=today_str)
                            changed = True
                            _invalidate_pending()
                            logger.info("★매수체결 %s원 -> 매도등록 %s원 %d주",
                                        f"{avg:,}", f"{sell_price:,}", qty)
                            _fill_idle(grids, job, avg, krw_per_grid, bwc, max_active)
                        except Exception as e:
                            grid.update(state="idle")
                            logger.error("매도등록실패 %s원: %s", f"{level:,}", e)

        elif state == "sell_waiting" and order_no:
            if order_no not in pending:
                order_date = grid.get("order_date", "")
                verdict, ex = (None, None)
                if market_open:
                    verdict, ex = _fill_verdict(order_no, order_date, today_str)
                if market_open and verdict is None:
                    pass   # 체결내역 조회 실패/반영 지연 — 다음 사이클에 다시 판정
                elif verdict == "expired":
                    # 체결 없이 사라진 매도 주문(전일 만료/15:30 마감/거부) → 재등록 (보유 주식 재매도)
                    if market_open:
                        sell_price = int(grid["last_sell_price"])
                        qty = grid["qty"]
                        try:
                            time.sleep(0.25)
                            r = kis_api.place_order(ticker, "SELL", qty, sell_price, "limit")
                            grid.update(order_no=r["order_no"],
                                        org_no=r.get("org_no",""), order_date=today_str)
                            changed = True
                            _invalidate_pending()
                            logger.info("↻미체결 소멸→재등록(매도) %s원 %d주", f"{sell_price:,}", qty)
                        except Exception as e:
                            grid.update(order_no="", org_no="")
                            logger.error("만료재등록실패(매도) %s원: %s", f"{level:,}", e)
                elif verdict == "filled":
                    # 체결내역에서 확인된 매도 체결 (장 중에만 처리)
                    if market_open:
                        sell_exec = ex.get("price") or grid["last_sell_price"]   # 실제 평균체결가
                        buy_exec  = grid["last_buy_price"]
                        qty       = grid["qty"]
                        if ex.get("qty", qty) != qty:
                            logger.warning("부분체결 감지(매도 %s원): 주문 %d주 / 체결 %d주", f"{level:,}", qty, ex["qty"])
                        pnl = (sell_exec * (1 - kis_api.SELL_FEE) - buy_exec * (1 + kis_api.BUY_FEE)) * qty
                        job["total_profit_krw"] = round(job.get("total_profit_krw", 0) + pnl, 0)
                        job["trade_count"]      = job.get("trade_count", 0) + 1
                        _now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
                        hist = job.setdefault("trade_history", [])
                        hist.append({"date": _now[:10], "time": _now[11:],
                                     "buy_time": grid.get("buy_time", ""),
                                     "buy_price": round(buy_exec, 2),
                                     "sell_price": round(sell_exec, 2),
                                     "qty": qty,
                                     "profit": round(pnl, 2)})
                        if len(hist) > 500:
                            job["trade_history"] = hist[-500:]
                        # 팔린 수량은 바로 비운다 — 재매수가 실패하면 idle+수량이 '고아물량'으로
                        # 오인돼 다른 보유 주식을 팔 수 있었음
                        grid.update(state="idle", order_no="", org_no="", qty=0)
                        changed = True
                        _invalidate_pending()
                        logger.info("★매도체결 %s원 수익 %+.0f원 (누적 %+.0f원 %d회)",
                                    f"{sell_exec:,}", pnl, job["total_profit_krw"], job["trade_count"])
                        # 동일 격자에 매수 주문 재등록 — 이 격자가 현재가와 너무
                        # 멀어지면(REBALANCE_GRID_STEPS 이상) 다음 사이클의
                        # _rebalance_grid가 알아서 취소 후 재배치하므로, 여기서는
                        # 항상 동일 레벨로만 재등록한다.
                        qty2 = _buy_qty(krw_per_grid, level)
                        try:
                            time.sleep(0.25)
                            r = _place_buy(job, qty2, level)
                            grid.update(state="buy_waiting", order_no=r["order_no"],
                                        org_no=r.get("org_no",""), qty=qty2,
                                        last_buy_price=level, order_date=today_str)
                            _invalidate_pending()
                            logger.info("  재매수등록 %s원 %d주", f"{level:,}", qty2)
                        except Exception as e:
                            grid.update(state="idle")
                            logger.error("재매수실패 %s원: %s", f"{level:,}", e)

        elif state == "sell_waiting" and not order_no:
            # 이월물량 매도등록 실패분 재시도 (재초기화 시 보유물량 이월 과정에서
            # 최초 등록이 실패했을 경우의 자동 복구)
            sell_price = int(grid.get("last_sell_price", 0))
            qty        = grid.get("qty", 0)
            if market_open and sell_price > 0 and qty > 0:
                try:
                    time.sleep(0.25)
                    r = kis_api.place_order(ticker, "SELL", qty, sell_price, "limit")
                    grid.update(order_no=r["order_no"], org_no=r.get("org_no", ""),
                                order_date=today_str)
                    changed = True
                    _invalidate_pending()
                    logger.info("↻이월물량 매도재시도등록 %s원 %d주", f"{sell_price:,}", qty)
                except Exception as e:
                    logger.error("이월물량 매도재시도실패 %s원: %s", f"{sell_price:,}", e)

        elif state == "idle" and grid.get("qty", 0) > 0:
            # 매도등록실패/재매수실패 등으로 idle 상태에 수량만 남아 방치된
            # "고아물량" 자동 복구 — 원래 재초기화(_extract_held_inventory)
            # 때만 회수됐는데 그 함수가 idle 상태를 아예 안 봐서 재초기화가
            # 없으면 영구 방치되는 버그였음(2026-08-28 사용자 리포트로 발견,
            # 034020 두산에너빌리티 1주가 실제로 이렇게 방치돼 있었음).
            # 재초기화를 기다리지 않고 매 사이클 재시도해서 즉시 복구한다.
            qty        = grid.get("qty", 0)
            # 2026-12-26 — 장부상 물량이 실제 계좌에 없는 '유령 고아물량'이면(체결 오판의
            # 잔재) 매 사이클 "주문 가능한 수량을 초과" 오류를 수천 번 내다가, 나중에 다른
            # 격자가 산 진짜 주식을 옛 가격(52,700원 등)에 팔아버렸다. 실제 보유 여유분이
            # 있을 때만 매도 등록하고, 없으면 장부에서 정리한다.
            if market_open:
                if free_cache is None:
                    free_cache = _free_shares(ticker, grids)
                if free_cache is None:
                    continue   # 잔고 조회 실패 — 다음 사이클
                if free_cache < qty:
                    logger.warning("유령 고아물량 정리 %s원 %d주 (계좌 여유수량 %d주) — 장부에서 제거",
                                   f"{level:,}", qty, free_cache)
                    grid.update(qty=0, last_buy_price=0, last_sell_price=0, order_no="", org_no="")
                    changed = True
                    continue
                free_cache -= qty
            buy_price  = grid.get("last_buy_price") or level
            sell_price = grid.get("last_sell_price") or kis_api.round_price(buy_price * (1 + grid_pct / 100))
            # 2026-08-27 코인 그리드 실사고와 동일 위험 방지 — 이미 3격자
            # 이상 하락한 채로 재등록하면 다음 사이클에 _rebalance_grid가
            # 바로 시장가 손절할 수 있어, 그 경우 한 격자 아래 근사가로 대체
            if cur_price:
                step_ratio = (1 + grid_pct / 100) ** REBALANCE_GRID_STEPS
                if cur_price <= buy_price / step_ratio:
                    buy_price  = kis_api.round_price(cur_price)
                    sell_price = kis_api.round_price(cur_price * (1 + grid_pct / 100))
                # 옛 목표가가 현재가보다 낮으면 지정가 매도가 즉시 시장가 체결되어버리므로
                # (12/24: 현재가 57,700원에 52,700원 지정가 매도) 최소한 현재가 +1격자로 올린다.
                sell_price = max(sell_price, kis_api.round_price(cur_price * (1 + grid_pct / 100)))
            if market_open and qty > 0 and sell_price > 0:
                try:
                    time.sleep(0.25)
                    r = kis_api.place_order(ticker, "SELL", qty, sell_price, "limit")
                    grid.update(state="sell_waiting", order_no=r["order_no"], org_no=r.get("org_no", ""),
                                last_buy_price=buy_price, last_sell_price=sell_price, order_date=today_str)
                    changed = True
                    _invalidate_pending()
                    logger.info("↻고아물량 매도재등록 %s원 %d주 (매수가 %s원)",
                                f"{sell_price:,}", qty, f"{buy_price:,}")
                except Exception as e:
                    logger.error("고아물량 매도재등록실패 %s원: %s", f"{sell_price:,}", e)

    # 드리프트로 격자 level이 바뀌었을 수 있어 배열을 다시 가격순 정렬 —
    # 매수체결 시 "상위 격자" 판단이 grids[i+1] 인덱스 인접성에 의존하므로
    # (위 buy_waiting 분기의 sell_price 클램프, L323-324) 다음 사이클 전에 반드시
    # 맞춰둔다. 루프 도중이 아니라 끝난 뒤 1회만 정렬.
    grids.sort(key=lambda g: float(g["level"]))

    # idle 격자 주기적 보충 — 만료재등록/재매수 실패로 idle에 빠진 격자가
    # 다음 사이클에서도 방치되지 않도록 매 사이클 재시도 (NXT 프리마켓 초반
    # 주문거부 등 일시적 실패 이후 자동 복구되게 함).
    if market_open and cur_price:
        before = {id(g): g.get("state") for g in grids}
        _fill_idle(grids, job, cur_price, krw_per_grid, bwc, max_active)
        if any(g.get("state") != before[id(g)] for g in grids):
            changed = True

    if (job.get("funds_fail_count"), job.get("buy_paused")) != pause_before:
        changed = True
    if _apply_buy_pause(job):
        changed = True

    return changed


def _stop_loss_top_grid(job: dict) -> bool:
    """하단 이탈 시 매수가능금액 < krw_per_grid(격자 1개 매수 가능 금액)인 경우에만
    sell_waiting 격자 중 level이 가장 높은 것 1개를 시장가 손절.
    코인 그리드(job_coin_grid.py)의 동일 로직을 KIS 계좌 기준으로 이식
    (2026-08-13 사용자 요청 — 범위 이탈 시 손절 없이 계속 물량만 쌓이던 문제).
    Gist 저장이 필요한 변경 발생 시 True 반환."""
    ticker = job["ticker"]
    grids = job.get("grids", [])
    candidates = sorted(
        [g for g in grids if g.get("state") == "sell_waiting"],
        key=lambda g: -float(g["level"])
    )
    if not candidates:
        return False

    krw_per_grid = float(job.get("krw_per_grid", 0))
    try:
        cash = kis_api.get_orderable_cash()
        if cash >= krw_per_grid:
            logger.info("손절 스킵: 매수가능금액 %s원 ≥ 격자당 %s원 (매수 가능)",
                        f"{cash:,.0f}", f"{krw_per_grid:,.0f}")
            return False
        logger.info("손절 진행: 매수가능금액 %s원 < 격자당 %s원 (잔고 부족)",
                    f"{cash:,.0f}", f"{krw_per_grid:,.0f}")
    except Exception as e:
        logger.warning("손절 전 잔고 조회 실패 — 손절 보류: %s", e)
        return False

    grid     = candidates[0]
    level    = float(grid["level"])
    order_no = grid.get("order_no", "")
    org_no   = grid.get("org_no", "")
    qty      = int(grid.get("qty", 0))

    # 기존 매도 지정가 주문 취소 — 실패 시 이중 매도 방지를 위해 손절 보류
    if order_no:
        try:
            kis_api.cancel_order(order_no, org_no)
            grid["order_no"] = ""
            grid["org_no"]   = ""
        except Exception as e:
            logger.warning("손절: 기존 매도 취소 실패 → 손절 보류 (이중 매도 방지) %s원: %s",
                           f"{level:,.0f}", e)
            return False

    if qty <= 0:
        grid.update(state="idle", order_no="", org_no="", qty=0)
        return True

    try:
        kis_api.place_order(ticker, "SELL", qty, order_type="market")
        buy_price = float(grid.get("last_buy_price", 0) or 0)
        # 2026-08-24 — 예전엔 이 함수가 손익 계산·trade_history 기록을 아예 안 해서
        # 범위 이탈 손절이 거래내역에서 통째로 사라지는 버그가 있었음(코인 그리드와
        # 동일한 문제, job_coin_grid.py의 같은 수정 참고). KIS는 시장가 체결가를
        # 바로 재조회할 방법이 없어 이번 사이클의 현재가로 근사한다.
        try:
            sell_exec = float(kis_api.get_price(ticker)["stck_prpr"])
        except Exception:
            sell_exec = buy_price
        if buy_price > 0:
            pnl = (sell_exec * (1 - kis_api.SELL_FEE) - buy_price * (1 + kis_api.BUY_FEE)) * qty
            job["total_profit_krw"] = round(job.get("total_profit_krw", 0) + pnl, 0)
            _now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
            hist = job.setdefault("trade_history", [])
            hist.append({"date": _now[:10], "time": _now[11:],
                         "buy_time": grid.get("buy_time", ""),
                         "buy_price": round(buy_price, 2), "sell_price": round(sell_exec, 2),
                         "qty": qty, "profit": round(pnl, 2), "reason": "이탈손절"})
            if len(hist) > 500:
                job["trade_history"] = hist[-500:]
        else:
            pnl = 0
        job["trade_count"] = job.get("trade_count", 0) + 1
        grid.update(state="idle", order_no="", org_no="", qty=0, last_buy_price=0, last_sell_price=0)
        logger.info("▼ 손절 매도: %s %d주 @ %s원 손익 %+.0f원 (매수가 %s원 / 격자 %s원)",
                    ticker, qty, f"{sell_exec:,.0f}", pnl, f"{buy_price:,.0f}", f"{level:,.0f}")
        return True
    except Exception as e:
        logger.error("손절 매도 실패 %s원: %s", f"{level:,.0f}", e)
        grid.update(state="idle", order_no="", org_no="")
        return False


# auto_reinit_minutes를 안 쓰는 잡에서 stop_loss_on_escape가 손절 판단까지
# 기다리는 기본 대기 시간(분) — auto_reinit_minutes가 설정돼있으면 그 값을 대신 씀
# (job_coin_grid.py의 동일 상수/수정과 짝 — 2026-08-22).
STOP_LOSS_DEFAULT_WAIT_MIN = 15


def _check_out_of_range(job: dict, cur_price: int) -> bool:
    lower = float(job.get("lower_price", 0))
    upper = float(job.get("upper_price", float("inf")))
    name  = job.get("name", job.get("ticker", "?"))

    if lower <= cur_price <= upper:
        if job.get("out_of_range_since"):
            job.update(out_of_range_since=None, out_of_range_notified=False)
            return True
        return False

    direction = "하단 이탈" if cur_price < lower else "상단 돌파"
    modified = False

    if not job.get("out_of_range_since"):
        job.update(out_of_range_since=now_kst(), out_of_range_notified=False)
        modified = True
        # 텔레그램 알림이 꺼져 있어도 나중에 로그로 확인할 수 있게 남긴다
        logger.info("그리드 범위 이탈 시작 [%s] %s: 현재가 %s원 범위 %s~%s원 (자동재초기화 %s분)",
                    direction, name, f"{cur_price:,}", f"{lower:,.0f}", f"{upper:,.0f}",
                    job.get("auto_reinit_minutes") or "미설정")

    if not job.get("out_of_range_notified"):
        job["out_of_range_notified"] = True
        modified = True
        auto_min = job.get("auto_reinit_minutes")
        hint = f"자동재초기화 {auto_min}분 후" if auto_min else "수동 reinit 필요"
        notify.send(
            f"⚠️ <b>그리드 범위 이탈 [{direction}]</b>  {name}\n"
            f"  현재가 {cur_price:,}원  범위 {lower:,.0f}~{upper:,.0f}원\n"
            f"  {hint}"
        )

    # 2026-08-22 — stop_loss_on_escape는 auto_reinit_minutes 설정 여부와 무관하게
    # 항상 평가함(job_coin_grid.py와 동일한 버그를 여기서도 발견해 같이 수정,
    # 사용자 요청). 예전엔 auto_reinit_minutes가 없으면 아래 elapsed 계산 블록
    # 전체가 `if auto_min:` 안에 있어서 손절이 영구히 발동 안 했음.
    since_str = job.get("out_of_range_since", "")
    is_below  = cur_price < lower
    auto_min  = job.get("auto_reinit_minutes")
    wait_min  = auto_min or STOP_LOSS_DEFAULT_WAIT_MIN
    try:
        since   = datetime.strptime(since_str, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        elapsed = (datetime.now(KST) - since).total_seconds() / 60
    except (ValueError, TypeError):
        elapsed = 0
    market_open = kis_api.is_any_market_open()

    # 하단 이탈 + 손절 옵션 ON(명시적으로 False가 아니면 기본 활성) + 대기시간 경과
    # + 장 열림 상태면 재초기화 전에 최상단 보유물량 1개 먼저 손절 — 예수금 없이
    # 계속 아래로만 물량이 쌓이는 것을 방지(2026-08-13 사용자 요청)
    if (is_below and job.get("stop_loss_on_escape") is not False
            and elapsed >= wait_min and market_open):
        if _stop_loss_top_grid(job):
            logger.info("그리드 손절 후 다음 사이클에 재초기화 시도: %s", name)
            return True  # 이번 사이클은 손절만, 다음 사이클에 reinit

    # 자동 재초기화(범위 이동)는 기존처럼 auto_reinit_minutes를 명시적으로
    # 설정한 잡에만 적용 — 범위 자체를 바꾸는 더 큰 변화라 opt-in 유지.
    if auto_min and elapsed >= auto_min and market_open:
        # 예전엔 위/아래 5개씩(n_each=5) 고정이라 사용자가 앱에서 격자개수를
        # 4개로 좁게 설정해도 이탈 자동재설정이 오면 조용히 11개짜리 기본
        # 범위로 되돌아가버렸음(2026-08-28 사용자 리포트: "격자 4개로
        # 설정했는데 자동으로 11개로 바뀌어"). 고정 5 대신 재설정 직전
        # 격자 개수를 그대로 유지해서(현재가를 중심으로 위/아래 절반씩
        # 재배치) 사용자가 고른 밀도가 이탈 재설정 후에도 유지되게 한다 —
        # frontend _gridCalcRange(common.js)와 동일한 분배 방식.
        existing_n = len(job.get("grids", [])) or 11  # 격자 정보가 없으면 기존 기본값(5+5)과 동일하게 폴백
        steps = max(1, existing_n - 1)
        below = steps // 2
        above = steps - below
        step = 1 + float(job.get("grid_pct", 1.5)) / 100
        nl = kis_api.round_price(cur_price / step ** below)
        nu = kis_api.round_price(cur_price * step ** above)
        old_lower, old_upper = job.get("lower_price"), job.get("upper_price")
        job.update(lower_price=nl, upper_price=nu, status="reinit",
                   out_of_range_since=None, out_of_range_notified=False)
        modified = True
        # 2026-08-26 — 이탈 자동재설정이 알림(notify.send)만 남기고 job 자체엔
        # 아무 기록도 안 남아서, 대시보드에서 "몇 시에 왜 재설정됐는지"를 나중에
        # 다시 볼 방법이 없었음(사용자 요청, coin 그리드와 동일하게) — 최근 20건만 보관.
        hist = job.setdefault("reinit_history", [])
        hist.append({
            "ts": now_kst(), "trigger_price": cur_price,
            "old_range": f"{old_lower:,.0f}~{old_upper:,.0f}",
            "new_range": f"{nl:,}~{nu:,}",
        })
        job["reinit_history"] = hist[-20:]
        logger.info("그리드 자동재초기화 %s: %s분 이탈 → 새 범위 %s~%s원 (현재가 %s원)",
                    name, auto_min, f"{nl:,}", f"{nu:,}", f"{cur_price:,}")
        notify.send(f"🔄 <b>그리드 자동재초기화</b>  {name}\n  새 범위 {nl:,}~{nu:,}원")

    return modified


def stop_grid(job: dict) -> int:
    cancelled = 0
    for grid in job.get("grids", []):
        order_no = grid.get("order_no", "")
        if order_no:
            try:
                if kis_api.cancel_order(order_no, grid.get("org_no", "")):
                    cancelled += 1
            except Exception as e:
                logger.warning("취소실패 %s: %s", order_no, e)
        grid.update(state="idle", order_no="", org_no="")
    job["status"] = "stopped"
    _invalidate_pending()
    logger.info("그리드 중단 %s: %d건 취소", job.get("ticker", ""), cancelled)
    return cancelled


def _save_jobs(jobs: list) -> bool:
    if gist_writer._write_gist({"stock_grid_jobs.json": jobs}):
        UNSAVED_FILE.unlink(missing_ok=True)
        return True
    first = not UNSAVED_FILE.exists()
    UNSAVED_FILE.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
    if first:
        notify.send("⚠️ <b>주식 그리드 상태 저장 실패</b>\n  저장될 때까지 새 주문을 보류합니다")
    return False


def _merge_unsaved(unsaved: list, remote: list) -> list:
    """저장 못 한 상태(주문번호 포함)를 최신 Gist에 합친다. 그 사이 사용자가 중단·삭제한
    잡은 stopping으로 두어 걸려 있는 주문을 취소시킨다."""
    key = lambda j: (j.get("ticker"), j.get("created_at"))
    mine = {key(j): j for j in unsaved}
    live = lambda j: any(g.get("order_no") for g in j.get("grids", []))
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
    logger.info("주식 그리드 잡 체크 시작")
    jobs = gist_writer._read_gist_file("stock_grid_jobs.json")
    if jobs is None:
        logger.error("주식 그리드 잡 읽기 실패")
        return
    if UNSAVED_FILE.exists():
        jobs = _merge_unsaved(json.loads(UNSAVED_FILE.read_text(encoding="utf-8")), jobs)
        if not _save_jobs(jobs):
            logger.error("이전 그리드 상태 저장이 아직 실패 — 이번 사이클 주문 보류")
            return
    if not jobs:
        logger.info("등록된 주식 그리드 잡 없음")
        return

    changed = False
    try:
        for job in jobs:
            status = job.get("status", "active")
            name   = job.get("name", job.get("ticker", "?"))

            if status == "stopping":
                logger.info("중단처리: %s", name)
                stop_grid(job)
                changed = True

            elif status == "reinit":
                if kis_api._is_krx_call_auction():
                    logger.info("동시호가(08:30~09:00) — 재초기화 보류: %s", name)
                else:
                    logger.info("재초기화: %s", name)
                    carried = _extract_held_inventory(job)
                    stop_grid(job)
                    job["status"] = "init"
                    initialize_grid(job, carried=carried)
                    changed = True

            elif status == "init" or (status == "active" and not job.get("grids")):
                if kis_api._is_krx_call_auction():
                    logger.info("동시호가(08:30~09:00) — 초기화 보류: %s", name)
                else:
                    logger.info("초기화: %s", name)
                    initialize_grid(job)
                    changed = True

            elif status == "active":
                if kis_api._is_krx_call_auction():
                    logger.info("동시호가(08:30~09:00) — 매매판단 보류: %s", name)
                else:
                    cur_price = None
                    try:
                        info = kis_api.get_price(job["ticker"])
                        cur_price = int(info["stck_prpr"])
                        if _check_out_of_range(job, cur_price):
                            changed = True
                    except Exception as e:
                        logger.warning("현재가조회실패 %s: %s", name, e)

                    if job.get("status") == "reinit":
                        carried = _extract_held_inventory(job)
                        stop_grid(job)
                        job["status"] = "init"
                        initialize_grid(job, carried=carried)
                        changed = True
                    else:
                        if process_grid(job, cur_price):
                            changed = True
    except Exception:
        changed = True   # 처리 중 오류가 나도 이미 낸 주문은 기록해야 한다
        raise
    finally:
        if changed:
            _save_jobs(jobs)
    logger.info("주식 그리드 잡 체크 완료")


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
