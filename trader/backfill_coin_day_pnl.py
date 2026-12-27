"""
코인 과거 일별 손익 재계산 (2026-12-27, 1회성) — coin_pnl.analyze_day 와 동일 기준.

업비트 실제 체결(수동 포함)과 1분봉 종가로 날짜별 당일손익을 다시 계산해
coin_account.json 의 day_pnl_history / day_detail_history(최근 5일) / day_pnl_final 에 반영한다.
마감 보유수량은 현재 보유에서 이후 체결을 거꾸로 되돌려 구한다.

사용: python3 backfill_coin_day_pnl.py [시작일 YYYYMMDD(기본 30일 전)] [--write]
      (--write 없으면 계산 결과만 출력)
"""
import sys
from datetime import datetime, timedelta

from dotenv import load_dotenv
load_dotenv()

import coin_pnl
import gist_writer
import upbit_api

KST = coin_pnl.KST


def main():
    now = datetime.now(KST)
    start = next((a for a in sys.argv[1:] if a.isdigit()), (now - timedelta(days=30)).strftime("%Y%m%d"))
    write = "--write" in sys.argv
    first = datetime.strptime(start, "%Y%m%d").replace(tzinfo=KST)

    bal = upbit_api.get_balance()
    trades = coin_pnl.fetch_trades(first, now)
    names = {h["ticker"]: h["name"] for h in bal["holdings"]}
    for t in trades:
        names.setdefault(t["ticker"], upbit_api.COIN_NAMES.get(t["ticker"], t["ticker"]))
    end_qty = {h["ticker"]: float(h["qty"]) for h in bal["holdings"]}
    end_px = {h["ticker"]: float(h["cur_price"]) for h in bal["holdings"]}
    tickers = set(end_qty) | {t["ticker"] for t in trades}

    hist, detail, final = {}, {}, []
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    mark_px = dict(end_px)              # 그날 마감가 (오늘은 현재가)
    while day >= first:
        d0, d1 = day, day + timedelta(days=1)
        day_trades = [t for t in trades if d0 <= t["ts"] < d1]
        sp = {tk: coin_pnl.price_at(tk, d0) for tk in tickers}
        pnl, rows, start_qty = coin_pnl.analyze_day(day_trades, end_qty, mark_px, sp, names)
        key = day.strftime("%Y-%m-%d")
        hist[key] = round(pnl)
        detail[key] = rows
        if day < now.replace(hour=0, minute=0, second=0, microsecond=0):
            final.append(key)
        print(key, f"{hist[key]:+,}원", f"체결 {len(day_trades)}건", f"쌍 {len(rows)}")
        end_qty = {k: v for k, v in start_qty.items() if v > coin_pnl.EPS}   # 전날 마감 = 이날 시작
        mark_px = {k: sp[k] for k in end_qty if sp.get(k)}
        day -= timedelta(days=1)

    if not write:
        print("(--write 없음: 저장 안 함)")
        return
    prev = gist_writer._read_gist_file("coin_account.json")
    if not isinstance(prev, dict):
        print("coin_account.json 을 읽지 못해 중단"); return
    ph = dict(prev.get("day_pnl_history") or {}); ph.update(hist)
    dh = dict(prev.get("day_detail_history") or {}); dh.update(detail)
    fin = sorted(set(prev.get("day_pnl_final") or []) | set(final))
    prev["day_pnl_history"] = {k: ph[k] for k in sorted(ph)[-90:]}
    prev["day_detail_history"] = {k: dh[k] for k in sorted(dh)[-5:]}
    prev["day_pnl_final"] = fin[-90:]
    ok = gist_writer._write_gist({"coin_account.json": prev})
    print("저장", "완료" if ok else "실패")


if __name__ == "__main__":
    main()
