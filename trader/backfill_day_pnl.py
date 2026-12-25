"""
과거 일별 손익(KIS 체결 기준) 재계산 → Gist account_balance.json의
day_pnl_history / day_detail_history에 반영하는 1회성 보정 스크립트 (2026-12-26).

그리드 장부(trade_history)가 체결 오판으로 틀려 있어서(12/11~12/24 장부 +36,417원 vs 실제 +5,375원)
프런트 일별 카드가 가짜 수익을 보여주던 것을 KIS 일별체결내역 + 일별 종가로 다시 계산한다.
마지막 체결일 이후 거래가 없다는 가정으로 현재 보유수량에서 거꾸로 일별 장마감 보유수량을 복원한다.
종가는 KRX 정규장 종가(stck_clpr) 기준.

사용: python3 backfill_day_pnl.py [시작일 YYYYMMDD] [--write]   (--write 없으면 계산 결과만 출력)
"""
import sys
import time
from datetime import datetime, timedelta, timezone

import kis_api
import gist_writer
import job_balance

KST = timezone(timedelta(hours=9))


def main():
    start = next((a for a in sys.argv[1:] if a.isdigit()), "20261210")
    write = "--write" in sys.argv
    today = datetime.now(KST).date()
    d = datetime.strptime(start, "%Y%m%d").date()
    execs_by_date = {}
    while d <= today:
        if d.weekday() < 5:
            rows = kis_api.get_daily_executions(d.strftime("%Y%m%d"))
            if rows:
                execs_by_date[d.strftime("%Y-%m-%d")] = rows
            time.sleep(0.4)
        d += timedelta(days=1)
    if not execs_by_date:
        print("체결 없음"); return
    tickers = sorted({e["ticker"] for rows in execs_by_date.values() for e in rows})
    closes = {t: kis_api.get_daily_closes(t, (datetime.strptime(start, "%Y%m%d") - timedelta(days=10)).strftime("%Y%m%d"),
                                          today.strftime("%Y%m%d")) for t in tickers}
    bal = kis_api.get_balance()
    end_q = {t: 0 for t in tickers}
    for h in bal["holdings"]:
        if h["ticker"] in end_q:
            end_q[h["ticker"]] = h["qty"]

    hist, detail = {}, {}
    for day in sorted(execs_by_date, reverse=True):          # 최신 → 과거, 장마감 보유수량 역산
        rows = execs_by_date[day]
        holdings, prev_map = [], {}
        for t in tickers:
            cl = closes[t]
            prior = sorted(k for k in cl if k < day)
            prev = cl[prior[-1]] if prior else 0
            prev_map[t] = prev
            if end_q[t] > 0:
                holdings.append({"ticker": t, "qty": end_q[t], "eval_price": cl.get(day, 0), "prev_close": prev})
        pnl, pairs = job_balance.analyze_day(holdings, rows, prev_map)
        hist[day] = round(pnl)
        detail[day] = pairs
        for t in tickers:                                      # 하루 전(시작) 보유수량으로 되돌림
            b = sum(e["qty"] for e in rows if e["ticker"] == t and e["side"] == "BUY")
            s = sum(e["qty"] for e in rows if e["ticker"] == t and e["side"] == "SELL")
            end_q[t] = end_q[t] - b + s
        print(f"{day}  체결 {len(rows):>3}건  쌍 {len(pairs):>3}  실현 {sum(r[7] for r in pairs):>7,}  당일손익 {hist[day]:>7,}")
    neg = {t: q for t, q in end_q.items() if q < 0}
    print("시작 보유수량 역산(음수면 데이터 불일치):", end_q, "경고" if neg else "")

    if write:
        acc = gist_writer._read_gist_file("account_balance.json")
        assert isinstance(acc, dict) and acc, "account_balance.json 읽기 실패"
        ph = dict(acc.get("day_pnl_history") or {}); ph.update(hist)
        dh = dict(acc.get("day_detail_history") or {}); dh.update(detail)
        acc["day_pnl_history"] = {k: ph[k] for k in sorted(ph)[-90:]}
        acc["day_detail_history"] = {k: dh[k] for k in sorted(dh)[-5:]}
        print("Gist 반영:", gist_writer._write_gist({"account_balance.json": acc}))


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    main()
