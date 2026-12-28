"""
Job 5 — 15:35 일간 리포트
당일 손익 출력 후 다음날 준비를 위해 메타 초기화
"""

import logging
from datetime import date
from dotenv import load_dotenv
import kis_api
import state_db
import notify

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def main():
    logger.info("=" * 50)
    logger.info("  일간 리포트 — %s", date.today())
    logger.info("=" * 50)

    if not kis_api._is_krx_open_day():
        logger.info("오늘은 KRX 휴장일 — 리포트 생략")
        return

    try:
        bal          = kis_api.get_balance()
        total        = bal["total_eval"]
        meta         = state_db.get_meta_multi(["daily_pnl", "initial_cash"], {"daily_pnl": 0})
        daily_pnl    = meta["daily_pnl"] or 0
        initial_cash = meta.get("initial_cash") or total
        day_ret      = (total - initial_cash) / initial_cash * 100 if initial_cash else 0

        logger.info("당일 실현 손익 : %+d원", daily_pnl)
        logger.info("총 자산        : %d원  (당일 수익률 %+.2f%%)", total, day_ret)

        # 텔레그램 리포트
        emoji  = "📈" if daily_pnl >= 0 else "📉"
        msg    = (
            f"{emoji} <b>일간 리포트 — {date.today()}</b>\n"
            f"  당일 손익: <b>{daily_pnl:+,}원</b>\n"
            f"  총 자산:   {total:,}원  ({day_ret:+.2f}%)\n"
            f"  보유 종목: {len(bal['holdings'])}개"
        )
        for h in bal["holdings"]:
            msg += f"\n  • {h['name']} {h['qty']}주  {h['pnl_pct']:+.2f}%"
            logger.info("  %s %s  %d주  손익 %+.2f%%",
                        h["ticker"], h["name"], h["qty"], h["pnl_pct"])

        notify.send(msg)

        # account_balance.json 저장은 job_balance.py만 한다(여기서 덮어쓰면 당일손익 이력이 지워짐)

    except Exception as e:
        logger.exception("리포트 오류: %s", e)
        notify.send(f"❌ 리포트 오류: {e}")

    # 다음날 준비
    state_db.set_meta_multi({"daily_pnl": 0, "initial_cash": None, "bot_active": True})
    logger.info("다음날 준비 완료")


if __name__ == "__main__":
    main()
