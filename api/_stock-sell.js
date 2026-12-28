/**
 * 보유 종목 즉시 매도 (POST /api/data?mode=sell)
 *   { ticker, dry_run: true }   → 매도 전 확인 정보 (주문 없음)
 *   { ticker, qty }             → 걸려 있는 매도 주문을 취소하고 qty(보유 한도 내) 매도
 *
 * 주문 방식: KRX 정규장은 시장가, NXT 시간대(08:00~08:50, 15:30~20:00)는 현재가 지정가.
 */

/** KST 기준 주문 방식. 거래 불가 시간이면 null */
export function marketSession(now = new Date()) {
  const k = new Date(now.getTime() + 9 * 3600_000);
  const day = k.getUTCDay();
  if (day === 0 || day === 6) return null;
  const t = k.getUTCHours() * 100 + k.getUTCMinutes();
  if (t >= 800 && t < 850) return 'NXT';
  if (t >= 850 && t < 1530) return 'KRX';
  if (t >= 1530 && t < 2000) return 'NXT';
  return null;
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

function client({ base, token, appKey, appSecret }) {
  const paper = base.includes('openapivts');
  return async (path, trId, { params, body } = {}) => {
    const r = await fetch(`${base}/uapi/domestic-stock/v1/${path}${params ? '?' + new URLSearchParams(params) : ''}`, {
      method: body ? 'POST' : 'GET',
      headers: {
        'content-type': 'application/json; charset=utf-8',
        authorization: `Bearer ${token}`, appkey: appKey, appsecret: appSecret,
        tr_id: paper ? trId.replace(/^T/, 'V') : trId, custtype: 'P',
      },
      ...(body ? { body: JSON.stringify(body) } : {}),
      signal: AbortSignal.timeout(8000),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || d.rt_cd !== '0') throw new Error(d.msg1 || `KIS API 오류 ${r.status}`);
    return d;
  };
}

/** Gist의 해당 종목 자동매도 잡은 취소, 운영 중인 그리드는 중단 요청 */
async function stopAutomation(gist, ticker) {
  const files = await gist.read();
  const changed = {};
  const parse = name => JSON.parse(files[name]?.content || '[]');

  const sells = parse('profit_sell_jobs.json');
  const sellHit = sells.filter(j => j.ticker === ticker && ['active', 'submitted'].includes(j.status));
  if (sellHit.length) {
    sellHit.forEach(j => { j.status = 'cancelled'; });
    changed['profit_sell_jobs.json'] = sells;
  }
  const grids = parse('stock_grid_jobs.json');
  const gridHit = grids.filter(j => j.ticker === ticker && ['init', 'active', 'reinit'].includes(j.status));
  if (gridHit.length) {
    gridHit.forEach(j => { j.status = 'stopping'; });
    changed['stock_grid_jobs.json'] = grids;
  }
  if (Object.keys(changed).length) await gist.write(changed);
}

export async function sellHolding({ kis, cano, acnt, ticker, qty, dryRun, gist, now, wait = sleep }) {
  if (!/^[0-9A-Z]{6}$/.test(ticker || '')) return { status: 400, error: '종목코드 오류' };
  const session = marketSession(now);
  if (!session) return { status: 409, error: '거래 시간이 아닙니다 (평일 08:00~20:00)' };

  const call = client(kis);
  const account = { CANO: cano, ACNT_PRDT_CD: acnt };
  const holding = async () => {
    const d = await call('trading/inquire-balance', 'TTTC8434R', { params: {
      ...account, AFHR_FLPR_YN: 'N', OFL_YN: '', INQR_DVSN: '02', UNPR_DVSN: '01',
      FUND_STTL_ICLD_YN: 'N', FNCG_AMT_AUTO_RDPT_YN: 'N', PRCS_DVSN: '00', CTX_AREA_FK100: '', CTX_AREA_NK100: '',
    } });
    const h = (d.output1 || []).find(x => x.pdno === ticker);
    return h ? { name: h.prdt_name, qty: Number(h.hldg_qty), sellable: Number(h.ord_psbl_qty) } : null;
  };

  const h = await holding();
  if (!h || h.qty <= 0) return { status: 404, error: '보유하지 않은 종목입니다' };

  const pending = (await call('trading/inquire-psbl-rvsecncl', 'TTTC8036R', { params: {
    ...account, CTX_AREA_FK200: '', CTX_AREA_NK200: '', INQR_DVSN_1: '0', INQR_DVSN_2: '0',
  } })).output?.filter(o => o.pdno === ticker && o.sll_buy_dvsn_cd === '01') || [];

  // NXT는 지정가만 가능 — 현재가를 못 받으면 기존 주문을 건드리기 전에 중단
  let price = 0;
  if (session === 'NXT') {
    const q = await call('quotations/inquire-price', 'FHKST01010100', { params: { fid_cond_mrkt_div_code: 'NX', fid_input_iscd: ticker } })
      .catch(() => null);
    price = Number(q?.output?.stck_prpr || 0);
    if (!price) return { status: 409, error: 'NXT에서 거래할 수 없는 종목입니다. 09:00~15:30에 매도해 주세요' };
  }

  const info = {
    ticker, name: h.name, qty: h.qty, session, price,
    pending: pending.map(o => ({ qty: Number(o.ord_qty), price: Number(o.ord_unpr) })),
  };
  if (dryRun) return { status: 200, ...info };

  const sellQty = Math.min(Math.floor(Number(qty)), h.qty);
  if (!(sellQty > 0)) return { status: 400, error: '수량 오류' };

  for (const o of pending) {
    await call('trading/order-rvsecncl', 'TTTC0803U', { body: {
      ...account, KRX_FWDG_ORD_ORGNO: o.ord_gno_brno, ORGN_ODNO: o.odno, ORD_DVSN: '00',
      RVSE_CNCL_DVSN_CD: '02', ORD_QTY: '0', ORD_UNPR: '0', QTY_ALL_ORD_YN: 'Y',
      EXCG_ID_DVSN_CD: o.excg_id_dvsn_cd || 'KRX',
    } });
  }
  let sellable = h.sellable;
  if (pending.length) {
    await wait(700);
    sellable = (await holding())?.sellable || 0;
  }
  if (sellable < sellQty) return { status: 409, error: `지금 매도 가능한 수량이 ${sellable}주입니다. 잠시 후 다시 시도해 주세요` };

  const order = await call('trading/order-cash', 'TTTC0011U', { body: {
    ...account, PDNO: ticker, ORD_DVSN: session === 'KRX' ? '01' : '00',
    ORD_QTY: String(sellQty), ORD_UNPR: String(price), EXCG_ID_DVSN_CD: session,
  } });

  let warning = '';
  try { await stopAutomation(gist, ticker); }
  catch { warning = '자동매도·그리드 설정 정리에 실패했습니다. 해당 종목 설정을 확인해 주세요'; }

  return { status: 200, ok: true, ...info, sold: sellQty, order_no: order.output?.ODNO || '', warning };
}
