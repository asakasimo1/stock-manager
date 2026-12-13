/**
 * Vercel API — 개별주 검색 + 현재가 통합 엔드포인트
 * GET /api/stock?q={name_or_ticker}      → 종목명 검색 { items: [{name, ticker}] }
 * GET /api/stock?ticker={ticker}          → 현재가 조회 { ticker, name, price, chg, chgPct }
 */

import { getSharedKisToken } from './_kis-token.js';

// NXT 시간대 판단 (프리마켓 08:00~09:00, 애프터마켓 15:30~20:00 KST, 평일만)
function isNxtTime() {
  const kst = new Date(Date.now() + 9 * 3600 * 1000);
  const day = kst.getUTCDay();
  if (day === 0 || day === 6) return false;
  const t = kst.getUTCHours() * 60 + kst.getUTCMinutes();
  // 2026-12-14: 08:05→08:00, 15:35→15:30으로 정정(VM kis_api._is_nxt_time과 일치).
  // 08:50~09:00은 NXT 거래는 없지만 네이버가 전일종가(PREOPEN, 0%)를 주는 구간이라
  // NXT 마지막 체결가가 더 정확해서 포함.
  return (t >= 8 * 60 && t < 9 * 60) || (t >= 15 * 60 + 30 && t < 20 * 60);
}

// 네이버 모바일 API의 overMarketPriceInfo = NXT(프리/애프터) 세션 시세.
// 2026-12-14: Vercel의 KIS 앱키가 EGW02004(앱키 종류/도메인 불일치, HTTP 500)로 거부돼
// NXT 조회가 전부 실패 → 네이버 장전값(전일종가·0%)이 노출되던 문제의 키 불필요 대체 경로.
// 오늘(KST) 체결분일 때만 채택 — 08:00 직후 전일 애프터마켓 값이 남아있는 경우 배제.
function naverOverMarket(d) {
  const o = d && d.overMarketPriceInfo;
  if (!o || !o.overPrice) return null;
  const price = Number(String(o.overPrice).replace(/,/g, ''));
  if (!price) return null;
  const kstToday = new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10);
  if (!String(o.localTradedAt || '').startsWith(kstToday)) return null;
  const mag = Number(String(o.compareToPreviousClosePrice ?? '0').replace(/,/g, ''));
  const pct = Number(String(o.fluctuationsRatio ?? '0').replace(/,/g, ''));
  const down = o.compareToPreviousPrice && /FALL|LOWER/i.test(o.compareToPreviousPrice.name || '');
  return { price, chg: down ? -Math.abs(mag) : mag, chgPct: down ? -Math.abs(pct) : pct };
}

// NXT 실시간 현재가 조회 — NXT 비대상 종목이면 null 반환
async function getNxtPrice(ticker, dbg = {}) {
  const appKey    = process.env.KIS_APP_KEY;
  const appSecret = process.env.KIS_APP_SECRET;
  if (!appKey || !appSecret) { dbg.reason = 'KIS 키 환경변수 없음'; return null; }
  try {
    // 2026-09-03: 이 함수 자체 발급 대신 Oracle(coin-runner)의 공유 토큰
    // 캐시를 우선 재사용 — 배경은 _kis-token.js 참고
    const { token, base } = await getSharedKisToken(appKey, appSecret);
    const params = new URLSearchParams({ FID_COND_MRKT_DIV_CODE: 'NX', FID_INPUT_ISCD: ticker });
    const doFetch = () => fetch(
      `${base}/uapi/domestic-stock/v1/quotations/inquire-price?${params}`,
      {
        headers: {
          'content-type': 'application/json; charset=utf-8',
          authorization: `Bearer ${token}`,
          appkey: appKey,
          appsecret: appSecret,
          tr_id: 'FHKST01010100',
          custtype: 'P',
        },
      }
    );
    let r = await doFetch();
    if (!r.ok) {
      // KIS 초당 호출 한도에 걸린 순간적 실패일 수 있음(api/quote.js 분봉
      // 조회에서 이미 확인된 패턴) — 한 번 더 쉬고 재시도. 여기서 포기하면
      // 이 함수가 null을 반환해 그리드 카드가 NXT 시세 대신 Naver의 정규장
      // 종가로 조용히 폴백해버려(2026-08-25 사용자 리포트: 계좌 카드는
      // 79,900원인데 그리드 카드는 정규장 종가 80,700원으로 다르게 표시)
      // 재시도 없이는 산발적으로 재발할 수 있음.
      await new Promise(res => setTimeout(res, 400));
      r = await doFetch();
      if (!r.ok) { dbg.reason = `KIS HTTP ${r.status}`; return null; }
    }
    const d = await r.json();
    if (d.rt_cd !== '0') { dbg.reason = `KIS ${d.msg_cd||d.rt_cd}: ${d.msg1}`; return null; }
    const o = d.output;
    const price = Number(o.stck_prpr) || 0;
    if (!price) { dbg.reason = 'NXT 현재가 0(비대상 종목/무체결)'; return null; }
    return { price, chg: Number(o.prdy_vrss), chgPct: Number(o.prdy_ctrt), name: o.hts_kor_isnm || '' };
  } catch (e) {
    dbg.reason = `예외: ${e.message}`;
    return null;
  }
}

export default async function handler(req, res) {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');
  if (req.method === 'OPTIONS') return res.status(200).end();
  if (req.method !== 'GET') return res.status(405).json({ error: 'GET only' });

  const ua = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Referer': 'https://m.stock.naver.com/',
    'Accept': 'application/json, */*',
  };

  // ── 종목명 검색 ─────────────────────────────────────────
  const q = (req.query.q || '').trim();
  if (q) {
    try {
      const url = `https://ac.stock.naver.com/ac?q=${encodeURIComponent(q)}&target=stock&lang=ko`;
      const r = await fetch(url, { headers: ua });
      if (!r.ok) throw new Error(`Naver AC ${r.status}`);
      const data = await r.json();

      // 응답: { items: [{ code, name, typeCode, ... }, ...] }
      const items = (data.items || []).slice(0, 10).map(it => ({
        name:   it.name   || '',
        ticker: it.code   || '',
        market: it.typeName || '',
      })).filter(it => it.name && it.ticker && /^\d{6}$/.test(it.ticker));

      res.setHeader('Cache-Control', 's-maxage=60');
      return res.status(200).json({ items });
    } catch (e) {
      return res.status(500).json({ error: e.message, items: [] });
    }
  }

  // ── 현재가 조회 ─────────────────────────────────────────
  const ticker = (req.query.ticker || '').trim().replace(/^A/, '');
  if (ticker) {
    if (!/^\d{6}$/.test(ticker)) {
      return res.status(400).json({ error: '6자리 숫자 종목코드를 입력하세요' });
    }

    const nxtDbg = {};
    try {
      const url = `https://m.stock.naver.com/api/stock/${ticker}/basic`;
      const r = await fetch(url, { headers: ua });
      if (!r.ok) throw new Error(`Naver API ${r.status}`);
      const d = await r.json();

      const price  = Number(String(d.closePrice                  ?? '0').replace(/,/g, ''));
      const chg    = Number(String(d.compareToPreviousClosePrice ?? '0').replace(/,/g, ''));
      const chgPct = Number(String(d.fluctuationsRatio           ?? '0').replace(/,/g, ''));
      const name   = d.stockName ?? d.corporateName ?? '';

      // NXT 시간대: 네이버 NXT 세션 시세 우선 → 없으면 KIS NXT 조회
      if (isNxtTime()) {
        const ov = naverOverMarket(d);
        if (ov) {
          res.setHeader('Cache-Control', 'no-store');
          return res.status(200).json({ ticker, name, price: ov.price, chg: ov.chg, chgPct: ov.chgPct, nxt: true, src: 'naver-over' });
        }
        const nxt = await getNxtPrice(ticker, nxtDbg);
        if (nxt) {
          res.setHeader('Cache-Control', 'no-store');
          return res.status(200).json({ ticker, name: nxt.name || name, price: nxt.price, chg: nxt.chg, chgPct: nxt.chgPct, nxt: true, src: 'kis' });
        }
      }

      if (!price) throw new Error('가격 정보 없음');

      res.setHeader('Cache-Control', 'no-store');
      return res.status(200).json({ ticker, name, price, chg, chgPct, ...(req.query.debug ? { nxtWindow: isNxtTime(), nxtFail: nxtDbg.reason || null } : {}) });
    } catch (e) {
      return res.status(500).json({ error: e.message, ticker });
    }
  }

  return res.status(400).json({ error: 'q 또는 ticker 파라미터 필요' });
}
