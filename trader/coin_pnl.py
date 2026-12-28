"""
코인 일일 손익 — 매도 완료분의 실현손익만 (2026-12-28, 주식 job_balance 와 같은 기준)

실현손익 = 매도대금 - 매도수수료 - 매도한 수량의 매수원가(매수수수료 포함)
- 보유 중인 코인의 평가변동은 넣지 않는다.
- 매수원가는 업비트와 같은 이동평균 방식. 업비트에는 실현손익 조회 API가 없어
  전체 주문 체결 내역(수동 주문 포함)으로 직접 계산한다.
- 체결 내역은 coin_ledger.json 에 누적한다. 처음 한 번만 HISTORY_START 부터 훑고,
  이후에는 새 주문과 직전까지 미체결이던 주문만 조회한다.
- 매수 기록이 없는 수량(외부 입금 등)의 매도는 원가를 알 수 없으므로 손익에서 제외한다.
순수 계산(realized_by_day)과 네트워크(sync_ledger)를 분리해 단위 테스트가 가능하게 했다.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import upbit_api

KST = timezone(timedelta(hours=9))
logger = logging.getLogger(__name__)

DUST = 1e-6
HISTORY_START = datetime(2025, 1, 1, tzinfo=KST)
LEDGER_FILE = Path(__file__).with_name("coin_ledger.json")
API_GAP = 0.12                 # 업비트 호출 간격(초)


# ──────────────────────────────────────────────
# 순수 계산
# ──────────────────────────────────────────────
def realized_by_day(fills: list, names: dict = None) -> dict:
    """전체 체결 → {'YYYY-MM-DD'(KST): [행]}. 매도 주문 1건이 1행.

    fills: [{uuid, ticker, side 'BUY'|'SELL', price, qty, fee(원), epoch}] — 첫 매수부터 전부 필요
    행: [종목, 종목명, 수량, 평균매수가, 매도가, "", 매도시각, 실현손익, 수수료(매수+매도), 매수원가(수수료 포함)]
    """
    names = names or {}
    pos: dict = {}     # ticker -> [수량, 매수대금, 매수수수료]
    sells: dict = {}   # (날짜, uuid) -> 누적
    for f in sorted(fills, key=lambda x: (x["epoch"], x["side"] != "BUY")):
        tk, qty, price, fee = f["ticker"], f["qty"], f["price"], f["fee"]
        if qty <= 0:
            continue
        p = pos.setdefault(tk, [0.0, 0.0, 0.0])
        if f["side"] == "BUY":
            p[0] += qty; p[1] += price * qty; p[2] += fee
            continue
        matched = min(qty, p[0])
        if qty - matched > DUST:
            logger.warning("코인 실현손익: %s 매도 %.8f 중 %.8f 은 매수 기록이 없어 제외", tk, qty, qty - matched)
        if matched <= 0:
            continue
        ratio = matched / p[0]
        buy_amt, buy_fee = p[1] * ratio, p[2] * ratio
        p[0] -= matched; p[1] -= buy_amt; p[2] -= buy_fee
        if p[0] < DUST:
            pos[tk] = [0.0, 0.0, 0.0]
        when = datetime.fromtimestamp(f["epoch"], KST)
        s = sells.setdefault((when.strftime("%Y-%m-%d"), f["uuid"]),
                             {"ticker": tk, "qty": 0.0, "sell": 0.0, "sell_fee": 0.0,
                              "buy": 0.0, "buy_fee": 0.0, "time": ""})
        s["qty"] += matched; s["sell"] += price * matched; s["sell_fee"] += fee * matched / qty
        s["buy"] += buy_amt; s["buy_fee"] += buy_fee; s["time"] = when.strftime("%H:%M")

    days: dict = {}
    for (date, _), s in sells.items():
        tk = s["ticker"]
        days.setdefault(date, []).append([
            tk, names.get(tk, tk), round(s["qty"], 8),
            round(s["buy"] / s["qty"], 4), round(s["sell"] / s["qty"], 4), "", s["time"],
            round(s["sell"] - s["sell_fee"] - s["buy"] - s["buy_fee"]),
            round(s["sell_fee"] + s["buy_fee"]),
            round(s["buy"] + s["buy_fee"]),
        ])
    for rows in days.values():
        rows.sort(key=lambda r: r[6])
    return days


def summarize(days: dict, today: datetime) -> dict:
    """realized_by_day 결과 → coin_account.json 에 넣을 필드. 매도가 없는 날은 0."""
    keys = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(90)]
    hist = {k: sum(r[7] for r in days.get(k, [])) for k in reversed(keys)}
    rows = days.get(keys[0], [])
    cost = sum(r[9] for r in rows)
    return {
        "pnl_basis": "realized",
        "day_pnl": hist[keys[0]],
        "day_ret": round(hist[keys[0]] / cost * 100, 2) if cost else 0.0,
        "day_pnl_history": hist,
        "day_detail_history": {k: days[k] for k in reversed(keys[:30]) if k in days},
    }


# ──────────────────────────────────────────────
# 업비트 조회 · 체결 장부
# ──────────────────────────────────────────────
def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _order_fills(order: dict) -> list:
    """주문 1건 → 체결 목록. 시장가는 주문 즉시 체결되므로 목록 응답만으로 만들고(추가 호출 없음),
    지정가는 실제 체결 시각이 주문 시각과 다를 수 있어 상세를 조회한다."""
    qty = float(order.get("executed_volume") or 0)
    funds = float(order.get("executed_funds") or 0)
    if order.get("ord_type") in ("price", "market", "best") and qty > 0 and funds > 0:
        return [{"uuid": order["uuid"], "ticker": order["market"],
                 "side": "BUY" if order["side"] == "bid" else "SELL",
                 "price": funds / qty, "qty": qty, "fee": float(order.get("paid_fee") or 0),
                 "epoch": _epoch(order["created_at"])}]
    time.sleep(API_GAP)
    return upbit_api.get_order_fills(order["uuid"])


def _load_ledger() -> dict:
    try:
        data = json.loads(LEDGER_FILE.read_text(encoding="utf-8"))
        if isinstance(data.get("orders"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("코인 체결장부 읽기 실패 — 처음부터 다시 만듭니다: %s", e)
    return {"orders": {}, "scanned_until": None, "open_since": None}


def _save_ledger(data: dict):
    tmp = LEDGER_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, LEDGER_FILE)


def sync_ledger() -> list:
    """업비트에서 새 체결을 가져와 장부에 반영하고 전체 체결 목록을 반환. 조회 실패 시 예외."""
    ledger = _load_ledger()
    orders = ledger["orders"]
    now = datetime.now(timezone.utc)
    last = ledger.get("scanned_until")
    if last:
        since = min(last, ledger.get("open_since") or last) - 86400
        start = datetime.fromtimestamp(since, timezone.utc)
    else:
        start = HISTORY_START.astimezone(timezone.utc)

    # 미체결을 먼저 읽는다 — 그 사이 체결이 끝난 주문이 양쪽에서 빠지지 않도록
    pending = upbit_api.get_pending_orders_raw()
    partial = []
    try:
        while start < now:
            end = min(start + timedelta(days=7), now + timedelta(minutes=5))
            for state in ("done", "cancel"):
                found = upbit_api.get_closed_orders_range(state, start, end)
                if len(found) >= 1000:
                    raise RuntimeError(f"종료주문이 조회 한도(1000건)를 넘음: {start:%Y-%m-%d}")
                for o in found:
                    if o["uuid"] not in orders:
                        orders[o["uuid"]] = _order_fills(o)
                time.sleep(API_GAP)
            start = end
        for o in pending:                      # 부분체결 중인 주문은 장부에 확정 저장하지 않는다
            if float(o.get("executed_volume") or 0) > 0:
                time.sleep(API_GAP)
                partial += upbit_api.get_order_fills(o["uuid"])
        ledger["scanned_until"] = now.timestamp()
        ledger["open_since"] = min((_epoch(o["created_at"]) for o in pending), default=None)
    finally:
        _save_ledger(ledger)                   # 중간에 실패해도 받아둔 체결은 남긴다
    done = {f["uuid"] for fills in orders.values() for f in fills}
    return [f for fills in orders.values() for f in fills] + [f for f in partial if f["uuid"] not in done]


# ──────────────────────────────────────────────
# 잔고 잡 연동
# ──────────────────────────────────────────────
def compute(holdings: list) -> dict:
    """잔고 잡이 5분마다 호출. 반환: {pnl_basis, day_pnl, day_ret, day_pnl_history, day_detail_history}"""
    fills = sync_ledger()
    names = {f["ticker"]: upbit_api.COIN_NAMES.get(f["ticker"], f["ticker"]) for f in fills}
    names.update({h["ticker"]: h.get("name") or h["ticker"] for h in holdings})
    return summarize(realized_by_day(fills, names), datetime.now(KST))
