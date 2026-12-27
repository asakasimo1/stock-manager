"""
코인 일일 손익 — 주식(job_balance.analyze_day)과 같은 방식 (2026-12-27)

당일손익(KST 달력일 00:00~24:00) = 종목별
    (당일 매도대금 - 매도수수료) - (당일 매수대금 + 매수수수료)
    + 마감 보유수량 × 마감가 - 시작 보유수량 × 시작가(전날 24:00 가격)
체결이 없는 보유 종목은 (마감가 - 시작가) × 수량.

- 체결은 업비트 실제 주문 체결(trades)과 실제 수수료(paid_fee)를 쓴다. 그리드/스캘핑 잡 장부
  (trade_history 등)나 수동 주문 여부와 무관하며, 입출금에도 영향받지 않는다.
- state=cancel 인 주문도 executed_volume > 0 이면 체결로 본다(시장가 매수는 체결 뒤 cancel 로 끝난다).
- 시작가/마감가는 1분봉 종가(해당 시각 직전 봉)로 구한다. 업비트 일봉은 09:00 기준이라 쓰지 않는다.
순수 계산(analyze_day)과 네트워크(fetch_trades 등)를 분리해 단위 테스트가 가능하게 했다.
"""
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import upbit_api

KST = timezone(timedelta(hours=9))
logger = logging.getLogger(__name__)

EPS = 1e-9
_CACHE_FILE = Path("/tmp/.coin_order_trades_cache.json")
_order_cache: dict = {}        # uuid -> [trade dict]  (종료된 주문만 — 체결 내역이 더 안 바뀜)
_cache_loaded = False
_start_px_cache: dict = {}     # (ticker, 'YYYY-MM-DD HH:MM') -> price


# ──────────────────────────────────────────────
# 순수 계산
# ──────────────────────────────────────────────
def _hhmm(ts: datetime) -> str:
    return ts.astimezone(KST).strftime("%H:%M")


def analyze_day(trades: list, end_qty: dict, end_px: dict, start_px: dict, names: dict = None):
    """하루치 손익 → (당일손익 합계, 실현 체결쌍 목록).

    trades: 그날(KST) 체결 [{ticker, side 'BUY'|'SELL', price, qty, fee(원), ts(datetime)}]
    end_qty/end_px: 마감 시점 보유수량·가격(종목별), start_px: 시작 시점(전날 24:00) 가격.
    체결쌍: 매도 체결을 FIFO 로 매수(당일 매수 또는 전일 보유분=시작가)와 짝지은 실현손익.
            [종목, 종목명, 수량, 매수가, 매도가, 매수시각, 매도시각, 손익]
    """
    names = names or {}
    trades = sorted(trades, key=lambda t: t["ts"])
    by: dict = {}
    for t in trades:
        d = by.setdefault(t["ticker"], {"buy_q": 0.0, "sell_q": 0.0, "buy_amt": 0.0, "sell_amt": 0.0,
                                         "buy_fee": 0.0, "sell_fee": 0.0})
        amt = t["price"] * t["qty"]
        if t["side"] == "BUY":
            d["buy_q"] += t["qty"]; d["buy_amt"] += amt; d["buy_fee"] += t["fee"]
        else:
            d["sell_q"] += t["qty"]; d["sell_amt"] += amt; d["sell_fee"] += t["fee"]

    total = 0.0
    rows = []
    tickers = set(by) | {k for k, v in end_qty.items() if v > EPS}
    start_qty: dict = {}
    for tk in sorted(tickers):
        d = by.get(tk, {"buy_q": 0.0, "sell_q": 0.0, "buy_amt": 0.0, "sell_amt": 0.0, "buy_fee": 0.0, "sell_fee": 0.0})
        eq = end_qty.get(tk, 0.0)
        mark = end_px.get(tk) or 0.0
        sq = eq - d["buy_q"] + d["sell_q"]
        if sq < 0 and sq > -1e-6:
            sq = 0.0
        if sq < 0:
            logger.warning("코인 당일손익: %s 시작 보유수량 추정 %.8f(음수) — 체결/잔고 시차 또는 조회 범위 밖 체결", tk, sq)
        start_qty[tk] = max(sq, 0.0)
        sp = start_px.get(tk)
        if not sp:   # 시작가를 못 구하면 그날 첫 체결가(없으면 마감가)로 대체
            first = next((t["price"] for t in trades if t["ticker"] == tk), 0)
            sp = first or mark
        net = (d["sell_amt"] - d["sell_fee"]) - (d["buy_amt"] + d["buy_fee"])
        total += net + eq * mark - max(sq, 0.0) * sp

        lots = [[sp, sq, "", False, 0.0]] if sq > EPS else []   # [단가, 수량, 시각, 당일매수?, 단위수수료]
        for t in trades:
            if t["ticker"] != tk:
                continue
            if t["side"] == "BUY":
                lots.append([t["price"], t["qty"], _hhmm(t["ts"]), True, t["fee"] / t["qty"] if t["qty"] else 0.0])
                continue
            need = t["qty"]
            sell_fee_unit = t["fee"] / t["qty"] if t["qty"] else 0.0
            while need > EPS and lots:
                lot = lots[0]
                q = min(need, lot[1])
                cost = lot[0] + (lot[4] if lot[3] else 0.0)
                rows.append([tk, names.get(tk, tk), round(q, 8), lot[0], t["price"], lot[2], _hhmm(t["ts"]),
                             round((t["price"] - sell_fee_unit - cost) * q)])
                lot[1] -= q; need -= q
                if lot[1] <= EPS:
                    lots.pop(0)
    rows.sort(key=lambda r: (r[6], r[5]))
    return total, rows, start_qty


# ──────────────────────────────────────────────
# 업비트 조회
# ──────────────────────────────────────────────
def _load_cache():
    global _cache_loaded
    if _cache_loaded:
        return
    _cache_loaded = True
    try:
        _order_cache.update(json.loads(_CACHE_FILE.read_text()))
    except Exception:
        pass


def _save_cache():
    try:
        # 90일 이상 지난 주문은 버린다(주문 수가 끝없이 늘지 않도록)
        keep = {}
        lim = time.time() - 90 * 86400
        for k, v in _order_cache.items():
            if v and v[-1].get("epoch", 0) >= lim:
                keep[k] = v
        _CACHE_FILE.write_text(json.dumps(keep))
    except Exception:
        pass


def _order_trades(order: dict) -> list:
    """주문 1건의 체결 목록 → [{ticker, side, price, qty, fee, ts, epoch, uuid}] (수수료는 체결대금 비례 배분)."""
    uid = order["uuid"]
    closed = order.get("state") in ("done", "cancel")
    if closed and uid in _order_cache:
        raw = _order_cache[uid]
    else:
        raw = upbit_api.get_order_fills(uid)
        if closed:
            _order_cache[uid] = raw
    return raw


def fetch_trades(since: datetime, until: datetime = None) -> list:
    """since~until(KST) 사이에 체결된 업비트 거래 전체 (수동 주문 포함).
    주문 생성 시각이 since-7일 이후인 주문만 훑는다(오래 걸어둔 지정가가 체결된 경우까지 7일 여유)."""
    _load_cache()
    until = until or datetime.now(KST)
    scan_from = (since - timedelta(days=7)).astimezone(timezone.utc)
    scan_to = until.astimezone(timezone.utc) + timedelta(minutes=5)
    orders = []
    for state in ("done", "cancel"):
        start = scan_from
        while start < scan_to:
            end = min(start + timedelta(days=7), scan_to)
            orders += upbit_api.get_closed_orders_range(state, start, end)
            start = end
    for o in upbit_api.get_pending_orders_raw():       # 부분체결 중인 미체결 주문
        if float(o.get("executed_volume") or 0) > 0:
            orders.append(o)
    seen, out = set(), []
    for o in orders:
        if o["uuid"] in seen or float(o.get("executed_volume") or 0) <= 0:
            continue
        seen.add(o["uuid"])
        for t in _order_trades(o):
            ts = datetime.fromtimestamp(t["epoch"], KST)
            if since <= ts < until:
                out.append({**t, "ts": ts})
    _save_cache()
    out.sort(key=lambda t: t["ts"])
    return out


def price_at(ticker: str, when: datetime):
    """when(KST) 직전 1분봉의 종가 = 그 시각의 가격. 실패 시 None."""
    key = (ticker, when.astimezone(KST).strftime("%Y-%m-%d %H:%M"))
    if key in _start_px_cache:
        return _start_px_cache[key]
    px = upbit_api.get_candle_close_before(ticker, when)
    if px:
        _start_px_cache[key] = px
    return px


# ──────────────────────────────────────────────
# 잔고 잡 연동
# ──────────────────────────────────────────────
def day_bounds(date_str: str):
    d0 = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=KST)
    return d0, d0 + timedelta(days=1)


def compute_today_and_yesterday(holdings: list, prev_state: dict):
    """잔고 잡이 5분마다 호출. 오늘 손익을 실시간 갱신하고, 어제 값은 날짜가 바뀐 뒤 한 번 마감가로 확정한다.
    반환: {day_pnl, day_pnl_basis, day_pnl_history, day_detail_history, day_pnl_final}"""
    now = datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    t0, _ = day_bounds(today)
    y0, _ = day_bounds(yday)
    hist = dict((prev_state or {}).get("day_pnl_history") or {})
    detail = dict((prev_state or {}).get("day_detail_history") or {})
    final = set((prev_state or {}).get("day_pnl_final") or [])

    end_qty = {h["ticker"]: float(h["qty"]) for h in holdings}
    end_px = {h["ticker"]: float(h["cur_price"]) for h in holdings}
    names = {h["ticker"]: h.get("name") or h["ticker"] for h in holdings}

    basis = "exec"
    try:
        trades = fetch_trades(y0, now)
    except Exception as e:
        logger.warning("코인 체결조회 실패 — 당일손익은 보유종목 가격변동만으로 계산: %s", e)
        trades, basis = [], "holdings_only"
    for t in trades:
        names.setdefault(t["ticker"], upbit_api.COIN_NAMES.get(t["ticker"], t["ticker"]))
    today_trades = [t for t in trades if t["ts"] >= t0]
    yday_trades = [t for t in trades if y0 <= t["ts"] < t0]

    tickers = set(end_qty) | {t["ticker"] for t in trades}
    sp_today = {tk: price_at(tk, t0) for tk in tickers}
    pnl, rows, start_qty = analyze_day(today_trades, end_qty, end_px, sp_today, names)
    pnl = round(pnl)
    hist[today] = pnl
    if basis == "exec":
        detail[today] = rows

    # 어제 확정: 마감 보유수량 = 오늘 시작 보유수량, 마감가 = 오늘 시작가
    if yday not in final and basis == "exec":
        try:
            y_end_qty = {k: v for k, v in start_qty.items() if v > EPS}
            y_end_px = {k: sp_today[k] for k in y_end_qty if sp_today.get(k)}
            sp_y = {tk: price_at(tk, y0) for tk in set(y_end_qty) | {t["ticker"] for t in yday_trades}}
            ypnl, yrows, _ = analyze_day(yday_trades, y_end_qty, y_end_px, sp_y, names)
            hist[yday] = round(ypnl)
            detail[yday] = yrows
            final.add(yday)
        except Exception as e:
            logger.warning("코인 어제 손익 확정 실패(다음 주기에 재시도): %s", e)

    return {
        "day_pnl": pnl,
        "day_pnl_basis": basis,
        "day_pnl_history": {k: hist[k] for k in sorted(hist)[-90:]},
        "day_detail_history": {k: detail[k] for k in sorted(detail)[-5:]},
        "day_pnl_final": sorted(final)[-90:],
    }
