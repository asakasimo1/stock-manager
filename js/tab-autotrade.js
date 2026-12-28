async function initAutoTrade() {
  _restoreTradeSection('ag', false);
  atLoadConfig();
  apLoad();
  await atLoadAll();

  // 잡 목록 30초마다 재로드
  clearInterval(_atRefreshTimer);
  _atRefreshTimer = setInterval(() => {
    if (document.querySelector('.tab-btn.active')?.getAttribute('onclick')?.includes('autotrade')) {
      atLoadAll();
    } else {
      clearInterval(_atRefreshTimer);
      clearInterval(_atPriceTimer);
    }
  }, 30000);

  // 현재가·수익률 30초마다 갱신
  clearInterval(_atPriceTimer);
  atRefreshPrices();
  _atPriceTimer = setInterval(() => {
    if (document.querySelector('.tab-btn.active')?.getAttribute('onclick')?.includes('autotrade')) {
      atRefreshPrices();
    }
  }, 30000);

  // 잔고 자동 갱신 타이머
  clearInterval(_atBalanceTimer);
  if (_atConfig.autoRefreshSec > 0) {
    _atBalanceTimer = setInterval(() => {
      if (document.querySelector('.tab-btn.active')?.getAttribute('onclick')?.includes('autotrade')) {
        atRefreshBalance();
      } else {
        clearInterval(_atBalanceTimer);
      }
    }, _atConfig.autoRefreshSec * 1000);
  }

  atCheckDaemonStatus();
}

// ── 추천 자동매수 ON/OFF ─────────────────────────────────
let _apEnabled = null;   // null = 상태 확인 불가

function apRender(busy) {
  const btn = document.getElementById('ap-toggle');
  if (!btn) return;
  const on = _apEnabled === true;
  const color = _apEnabled === null ? 'var(--muted)' : on ? '#16a34a' : '#dc2626';
  btn.textContent = busy ? '저장중…' : _apEnabled === null ? '확인 실패' : on ? '🟢 켜짐' : '🛑 꺼짐';
  btn.style.color = color;
  btn.style.borderColor = color;
  btn.disabled = busy || _apEnabled === null;
}

async function apLoad() {
  try {
    const r = await fetch('/api/auto-pick-config');
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    _apEnabled = (await r.json()).enabled === true;
  } catch (_) { _apEnabled = null; }
  apRender(false);
}

async function apToggle() {
  const next = _apEnabled !== true;
  if (next && !confirm('추천 자동매수를 켭니다. 실제 계좌에서 시장가 매수가 실행됩니다. 계속할까요?')) return;
  apRender(true);
  try {
    const r = await fetch('/api/auto-pick-config', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: next }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
    _apEnabled = d.enabled === true;
  } catch (e) { alert('저장 실패: ' + e.message); }
  apRender(false);
}

async function atRefreshPrices() {
  const active = _atJobs.filter(j => j.status === 'active');
  for (const job of active) {
    try {
      const r = await fetch(`/api/stock?ticker=${job.ticker}`);
      const d = await r.json();
      if (!d.price) continue;

      const cur      = d.price;
      const buyTotal = job.buy_price * job.qty * (1 + AT_BUY_FEE);
      const sellNet  = cur * job.qty * (1 - AT_SELL_FEE);
      const netPnl   = sellNet - buyTotal;
      const netPct   = netPnl / buyTotal * 100;
      const toTarget = (job.target_price || 0) - cur;
      const pnlColor = netPnl >= 0 ? 'var(--green)' : 'var(--red)';

      const priceEl  = document.getElementById(`at-price-${job.ticker}`);
      const pnlEl    = document.getElementById(`at-pnl-${job.ticker}`);
      const ttEl     = document.getElementById(`at-tt-${job.ticker}`);
      const barEl    = document.getElementById(`at-bar-${job.ticker}`);

      if (priceEl) priceEl.textContent = `${cur.toLocaleString()}원  (${d.chgPct >= 0 ? '+' : ''}${d.chgPct}%)`;
      if (pnlEl)   pnlEl.innerHTML = `<span style="color:${pnlColor};font-weight:700">${netPnl >= 0 ? '+' : ''}${Math.round(netPnl).toLocaleString()}원 (${netPct >= 0 ? '+' : ''}${netPct.toFixed(2)}%)</span>`;
      if (ttEl) {
        ttEl.textContent = toTarget > 0
          ? `목표까지 +${toTarget.toLocaleString()}원`
          : `🎯 목표 초과! +${Math.abs(toTarget).toLocaleString()}원`;
        ttEl.style.color = toTarget <= 0 ? 'var(--green)' : 'var(--muted)';
      }
      // 진행률 바: 매수가 → 목표가 기준
      if (barEl && job.target_price && job.buy_price) {
        const range    = job.target_price - job.buy_price;
        const progress = range > 0 ? Math.min(100, Math.max(0, (cur - job.buy_price) / range * 100)) : 0;
        barEl.style.width = `${progress}%`;
        barEl.style.background = toTarget <= 0 ? 'var(--green)' : 'var(--primary)';
      }
    } catch (_) {}
  }

  // 그리드 잡 헤더의 현재가 배지(시인성용 — 매수/매도 대기 기준가와 눈으로 비교하기 위함)
  const activeGrids = (Array.isArray(_agJobs) ? _agJobs : []).filter(j => ['init','active','reinit','stopping'].includes(j.status));
  let gridPriceUpdated = false;
  for (const job of activeGrids) {
    try {
      const r = await fetch(`/api/stock?ticker=${job.ticker}`);
      const d = await r.json();
      if (!d.price) continue;
      const priceText = `${d.price.toLocaleString()}원 (${d.chgPct >= 0 ? '+' : ''}${d.chgPct}%)`;
      const day = await _agFetchDayRange(job.ticker);
      _ctPriceCache[job.ticker] = { ..._ctPriceCache[job.ticker], priceText, cur: d.price, ...(day && { day }) };
      const curEl = document.getElementById(`ag-grid-curprice-${job.ticker}`);
      if (curEl) curEl.textContent = `현재가 ${priceText}`;
      gridPriceUpdated = true;
    } catch (_) {}
  }
  // 이탈 배지의 경과시간을 갱신하려면 재렌더 필요 — 잡당 한 번이 아니라 한 번만
  if (gridPriceUpdated) agRenderJobs();
}

// 금일 최고·최저가(KRX 일봉 기준). 오늘 봉이 없으면(휴장·개장 전) null
async function _agFetchDayRange(ticker) {
  try {
    const r = await fetch(`/api/quote?ticker=${ticker}&chart=1&interval=1d`);
    const last = (await r.json()).candles?.slice(-1)[0];
    const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Seoul' }).format(new Date());
    return last && last.time === today && last.high > 0 ? { high: last.high, low: last.low } : null;
  } catch (_) {
    return null;
  }
}

async function atLoadAll() {
  try {
    // /api/data는 전역 캐시 재사용 (dashboard/portfolio 탭이 이미 로드했으면 네트워크 불필요)
    const [rSell, rBuy, rGrid, rScalp, gistData, rAccount] = await Promise.all([
      fetch('/api/profit-sell'),
      fetch('/api/profit-buy'),
      fetch('/api/stock-grid'),
      fetch('/api/scalp-stock'),
      _fetchGistData(),
      fetch('/api/data?mode=account').catch(() => null),
    ]);
    if (rSell.ok)  _atJobs    = await rSell.json();
    if (rBuy.ok)   _abJobs    = await rBuy.json();
    if (rGrid.ok)  _agJobs    = await rGrid.json();
    if (rScalp.ok) _asJobs    = await rScalp.json();
    // 잔고는 30초 캐시 경로에서 — 실패하면 전체 데이터(5분 캐시)의 값을 쓴다
    const fresh = rAccount?.ok ? (await rAccount.json()).account_balance : null;
    _atAccount = fresh || gistData.account_balance || null;
  } catch (e) {
    console.warn('자동매매 데이터 로드 실패:', e);
  }
  try { atRenderAccount(); } catch (e) { console.warn('atRenderAccount 오류:', e); }
  try { abRenderJobs();    } catch (e) { console.warn('abRenderJobs 오류:', e); }
  try { atRenderJobs();    } catch (e) { console.warn('atRenderJobs 오류:', e); }
  try { agRenderJobs();    } catch (e) { console.warn('agRenderJobs 오류:', e); }
  atLoadToday();
}

// ── 잔고 새로고침 (GitHub Actions balance job 트리거 → 30초 후 Gist 재조회) ──
async function atRefreshBalance() {
  const btn = document.getElementById('at-balance-refresh-btn');
  if (btn) { btn.disabled = true; btn.textContent = '⟳ 요청중...'; }
  try {
    const r = await fetch('/api/data?mode=trigger_balance');
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    if (data.error) throw new Error(data.error);

    // 30초 카운트다운 후 Gist 재조회
    let sec = 30;
    const tick = setInterval(() => {
      if (btn) btn.textContent = `⟳ 조회중... (${--sec}초)`;
      if (sec <= 0) {
        clearInterval(tick);
        fetch('/api/data?mode=account').then(res => res.json()).then(d => {
          _atAccount = d.account_balance || null;
          atRenderAccount();
          if (btn) { btn.disabled = false; btn.textContent = '⟳ 잔고 새로고침'; }
        }).catch(() => {
          if (btn) { btn.disabled = false; btn.textContent = '⟳ 잔고 새로고침'; }
        });
      }
    }, 1000);
  } catch (e) {
    alert('잔고 조회 실패: ' + e.message);
    if (btn) { btn.disabled = false; btn.textContent = '⟳ 잔고 새로고침'; }
  }
}

// ── 보유 종목 즉시 매도 ─────────────────────────────────
async function atSellHolding(ticker, btn) {
  const post = async body => {
    const r = await fetch('/api/data?mode=sell', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
    return d;
  };
  btn.disabled = true;
  btn.textContent = '확인중';
  try {
    const p = await post({ ticker, dry_run: true });
    const how = p.session === 'KRX' ? '시장가' : `현재가 ${p.price.toLocaleString()}원 지정가 (NXT)`;
    const pending = p.pending.length
      ? `\n\n걸려 있는 매도 주문 ${p.pending.map(o => `${o.price.toLocaleString()}원 ${o.qty}주`).join(', ')}은 취소됩니다.`
      : '';
    if (!confirm(`${p.name} ${p.qty}주를 전량 매도할까요?\n주문 방식: ${how}${pending}\n이 종목의 자동매도·그리드 설정은 중지됩니다.`)) return;
    btn.textContent = '주문중';
    const d = await post({ ticker, qty: p.qty });
    alert(`${d.name} ${d.sold}주 매도 주문이 접수됐습니다.\n`
      + (d.session === 'KRX' ? '' : '지정가라 바로 체결되지 않을 수 있습니다.\n')
      + (d.warning ? `\n${d.warning}\n` : '')
      + '잔고에는 약 1분 뒤 반영됩니다.');
    atRefreshBalance();
  } catch (e) {
    alert('매도 실패: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '매도';
  }
}

// ── 계좌 현황 ────────────────────────────────────────────
function atRenderAccount() {
  const el = document.getElementById('at-account');
  if (!el) return;
  if (!_atAccount) {
    el.innerHTML = '<div style="color:var(--muted);font-size:12px;padding:8px 0">계좌 정보 없음 (15:35 일간 리포트 후 업데이트)</div>';
    // 보유종목 없으면 폼 자동입력도 초기화
    return;
  }
  const a = _atAccount;
  const BUY_FEE  = 0.00015;   // 매수 수수료 0.015%
  const SELL_FEE = 0.00195;   // 매도 수수료 0.015% + 증권거래세 0.18%
  const pnlColor   = a.day_pnl >= 0 ? 'var(--green)' : 'var(--red)';

  // 평가손익 합계 (보유 전 종목, 수수료·세금 반영)
  const totalNetAmt = Math.round((a.holdings || []).reduce((sum, h) => {
    return sum + (h.eval_price * (1 - SELL_FEE) * h.qty) - (h.avg_price * (1 + BUY_FEE) * h.qty);
  }, 0));
  const totalNetColor = totalNetAmt >= 0 ? 'var(--green)' : 'var(--red)';

  const holdings = (a.holdings || []).map(h => {
    // 평가손익(수수료·세금 반영): 실제 매도 시 수수료+거래세 차감 후 손익금액
    const costBasis = h.avg_price * (1 + BUY_FEE) * h.qty;
    const netProc   = h.eval_price * (1 - SELL_FEE) * h.qty;
    const netAmt    = Math.round(netProc - costBasis);
    const netPct    = (netProc - costBasis) / costBasis * 100;
    const netColor  = netAmt >= 0 ? 'var(--green)' : 'var(--red)';
    return `
    <tr style="border-bottom:1px solid var(--border)">
      <td style="padding:5px 6px;white-space:nowrap">
        <div style="cursor:pointer;color:var(--primary);font-size:11px" onclick="atFillFromHolding('${h.ticker}','${h.name}',${h.qty},${h.avg_price})">${h.ticker}</div>
        <div style="color:var(--text);font-size:11px">${h.name}</div>
      </td>
      <td style="padding:5px 6px;text-align:right;white-space:nowrap;color:var(--text);font-size:11px">${h.qty}주</td>
      <td style="padding:5px 6px;text-align:right;white-space:nowrap;font-size:11px">
        <div style="color:var(--muted)">${h.avg_price.toLocaleString()}</div>
        <div style="color:var(--text)">${h.eval_price.toLocaleString()}</div>
      </td>
      <td style="padding:5px 6px;text-align:right;white-space:nowrap">
        <div style="color:${netColor};font-weight:600;font-size:12px">${netAmt>=0?'+':''}${netAmt.toLocaleString()}원</div>
        <div style="color:${netColor};font-size:10px">${netPct>=0?'+':''}${netPct.toFixed(2)}%</div>
      </td>
      <td style="padding:5px 4px;text-align:right">
        <button onclick="atSellHolding('${h.ticker}', this)" style="background:var(--red);border:none;color:#fff;border-radius:6px;padding:5px 10px;font-size:11px;font-weight:600;cursor:pointer;white-space:nowrap">매도</button>
      </td>
    </tr>`;
  }).join('');

  el.innerHTML = `
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:16px 20px">
      <div style="font-size:13px;font-weight:700;color:var(--text);margin-bottom:10px">🏦 한국투자증권 계좌 <span style="font-size:11px;color:var(--muted);font-weight:400">기준: ${a.updated_at}</span></div>
      <div style="display:flex;gap:0;flex-wrap:nowrap;margin-bottom:12px;border:1px solid var(--border);border-radius:10px;overflow:hidden">
        <div style="flex:1;padding:6px 4px;text-align:center;border-right:1px solid var(--border);min-width:0">
          <div style="font-size:9px;color:var(--muted);margin-bottom:2px;white-space:nowrap">총평가금액</div>
          <div style="font-size:11px;font-weight:700;color:var(--text);white-space:nowrap">${a.total_eval.toLocaleString()}원</div>
        </div>
        <div style="flex:1;padding:6px 4px;text-align:center;border-right:1px solid var(--border);min-width:0">
          <div style="font-size:9px;color:var(--muted);margin-bottom:2px;white-space:nowrap">매수가능금액</div>
          <div style="font-size:11px;font-weight:700;color:var(--text);white-space:nowrap">${typeof a.orderable_cash === 'number' ? a.orderable_cash.toLocaleString() + '원' : '-'}</div>
        </div>
        <div style="flex:1;padding:6px 4px;text-align:center;border-right:1px solid var(--border);min-width:0">
          <div style="font-size:9px;color:var(--muted);margin-bottom:2px;white-space:nowrap">당일손익</div>
          <div style="font-size:11px;font-weight:700;color:${pnlColor};white-space:nowrap">${a.day_pnl>=0?'+':''}${a.day_pnl.toLocaleString()}원</div>
          <div style="font-size:9px;color:${pnlColor};font-weight:600">${a.day_ret>=0?'+':''}${(a.day_ret||0).toFixed(2)}%</div>
        </div>
        <div style="flex:1;padding:6px 4px;text-align:center;min-width:0">
          <div style="font-size:9px;color:var(--muted);margin-bottom:2px;white-space:nowrap">평가손익</div>
          <div style="font-size:11px;font-weight:700;color:${totalNetColor};white-space:nowrap">${totalNetAmt>=0?'+':''}${totalNetAmt.toLocaleString()}원</div>
          <div style="font-size:9px;color:var(--muted)">수수료·세금 반영</div>
        </div>
      </div>
      ${holdings ? `<table style="width:100%;border-collapse:collapse">
        <thead><tr style="color:var(--muted);border-bottom:1px solid var(--border);font-size:11px">
          <th style="padding:4px 6px;text-align:left;font-weight:500">코드 / 종목명</th>
          <th style="padding:4px 6px;text-align:right;font-weight:500">수량</th>
          <th style="padding:4px 6px;text-align:right;font-weight:500">평균→현재(원)</th>
          <th style="padding:4px 6px;text-align:right;font-weight:500">평가손익<span style="font-size:9px;font-weight:400;margin-left:2px">(수수료·세금 반영)</span></th>
        <th></th>
        </tr></thead>
        <tbody>${holdings}</tbody>
      </table>
      <div style="font-size:10px;color:var(--muted);margin-top:6px">수수료(0.015%)+거래세(0.18%) 차감 기준 · 코드 클릭 시 폼 자동입력</div>` : '<div style="color:var(--muted);font-size:12px">보유 종목 없음</div>'}
    </div>`;

  // 수익매도 폼 위에 보유종목 칩 렌더링
  atRenderHoldingChips();
}

function atRenderHoldingChips() {
  const wrap  = document.getElementById('at-holding-chips');
  const inner = document.getElementById('at-holding-chips-inner');
  if (!wrap || !inner) return;
  const holdings = _atAccount?.holdings || [];
  if (!holdings.length) { wrap.style.display = 'none'; return; }
  wrap.style.display = 'block';
  inner.innerHTML = holdings.map(h => {
    const safeN = h.name.replace(/'/g, "\\'");
    const pnlColor = h.pnl_pct >= 0 ? 'var(--green)' : 'var(--red)';
    return `<button onmousedown="atFillFromHolding('${h.ticker}','${safeN}',${h.qty},${h.avg_price})"
      style="padding:4px 10px;border-radius:20px;border:1px solid var(--border);background:var(--bg);
        color:var(--text);font-size:12px;cursor:pointer;display:flex;align-items:center;gap:5px">
      ${h.name}
      <span style="color:${pnlColor};font-size:10px;font-weight:700">${h.pnl_pct>=0?'+':''}${h.pnl_pct.toFixed(1)}%</span>
    </button>`;
  }).join('');
}

// ── 종목명 자동완성 ──────────────────────────────────────
let _atAcTimer = null;

function onAtNameFocus() {
  const holdings = _atAccount?.holdings || [];
  if (holdings.length) {
    showAtAcLocal(holdings);
  } else {
    const box = document.getElementById('at-ac-list');
    if (box) {
      box.innerHTML = `<div style="padding:10px 14px;font-size:12px;color:var(--muted)">종목명을 입력하면 검색됩니다</div>`;
      box.style.display = 'block';
    }
  }
}

function onAtNameInput(val) {
  clearTimeout(_atAcTimer);
  const holdings = _atAccount?.holdings || [];
  if (!val.trim()) {
    // 입력 지우면 보유종목 전체 다시 표시
    if (holdings.length) showAtAcLocal(holdings);
    else hideAtAc();
    return;
  }
  // 보유종목 먼저 로컬 필터
  const matched = holdings.filter(h =>
    h.name.includes(val.trim()) || h.ticker.startsWith(val.trim())
  );
  if (matched.length) { showAtAcLocal(matched); return; }
  _atAcTimer = setTimeout(() => fetchAtAc(val.trim()), 220);
}

async function showAtAcLocal(holdings) {
  const list = document.getElementById('at-ac-list');
  if (!list) return;
  if (!holdings.length) { hideAtAc(); return; }
  list.innerHTML = holdings.map(h => {
    const safeN = h.name.replace(/'/g, "\\'");
    const pnlColor = h.pnl_pct >= 0 ? 'var(--green)' : 'var(--red)';
    return `<div onmousedown="selectAtAcItem('${safeN}','${h.ticker}',${h.qty},${h.avg_price})"
      style="padding:9px 12px;font-size:13px;cursor:pointer;display:flex;justify-content:space-between;
             align-items:center;border-bottom:1px solid var(--border)"
      onmouseover="this.style.background='var(--secondary)'" onmouseout="this.style.background=''">
      <span>${h.name} <span style="font-size:11px;color:var(--green)">★보유</span></span>
      <span style="text-align:right;font-size:11px">
        <span id="at-lp-${h.ticker}" style="color:var(--text);font-weight:600">조회중</span>
        <span style="color:${pnlColor};margin-left:4px">${h.pnl_pct >= 0 ? '+' : ''}${h.pnl_pct.toFixed(1)}%</span>
      </span>
    </div>`;
  }).join('');
  list.style.display = 'block';

  for (const h of holdings) {
    try {
      const r = await fetch(`/api/stock?ticker=${h.ticker}`);
      const d = await r.json();
      const el = document.getElementById(`at-lp-${h.ticker}`);
      if (el && d.price) el.textContent = `${d.price.toLocaleString()}원`;
    } catch { /* ignore */ }
  }
}

async function fetchAtAc(q) {
  try {
    const r = await fetch(`/api/stock?q=${encodeURIComponent(q)}`);
    const d = await r.json();
    showAtAc(d.items || []);
  } catch { hideAtAc(); }
}

function showAtAc(items) {
  const list = document.getElementById('at-ac-list');
  if (!list || !items.length) { hideAtAc(); return; }
  list.innerHTML = items.map(it => {
    const safeN = it.name.replace(/'/g, "\\'");
    const mkt = it.market ? `<span style="font-size:10px;color:var(--muted);margin-left:4px">${it.market}</span>` : '';
    return `<div onmousedown="selectAtAcItem('${safeN}','${it.ticker}')"
      style="padding:9px 12px;font-size:13px;cursor:pointer;display:flex;justify-content:space-between;
             align-items:center;border-bottom:1px solid var(--border)"
      onmouseover="this.style.background='var(--secondary)'" onmouseout="this.style.background=''">
      <span>${it.name}${mkt}</span>
      <span style="font-size:11px;color:var(--primary);font-weight:600">${it.ticker}</span>
    </div>`;
  }).join('');
  list.style.display = 'block';
}

function hideAtAc() {
  setTimeout(() => {
    const list = document.getElementById('at-ac-list');
    if (list) list.style.display = 'none';
  }, 150);
}

async function atShowCurrentPrice(ticker) {
  const wrap = document.getElementById('at-cur-price-wrap');
  const el   = document.getElementById('at-cur-price');
  const pct  = document.getElementById('at-cur-pct');
  if (!wrap || !el) return;
  wrap.style.display = 'inline';
  el.textContent = '조회 중...';
  if (pct) pct.textContent = '';
  try {
    const r = await fetch(`/api/stock?ticker=${ticker}`);
    const d = await r.json();
    if (d.price) {
      el.textContent = `${d.price.toLocaleString()}원`;
      if (pct && d.chgPct !== undefined) {
        const c = parseFloat(d.chgPct) || 0;
        pct.textContent = `${c >= 0 ? '+' : ''}${c.toFixed(2)}%`;
        pct.style.color = c >= 0 ? 'var(--green)' : 'var(--red)';
      }
    } else {
      el.textContent = '—';
    }
  } catch { el.textContent = '—'; }
}

function selectAtAcItem(name, ticker, qty, buyPrice) {
  document.getElementById('at-name').value = name;
  document.getElementById('at-ticker').value = ticker;
  document.getElementById('at-ticker-display').textContent = ticker;
  hideAtAc();
  if (qty !== undefined)      document.getElementById('at-qty').value      = qty;
  if (buyPrice !== undefined) document.getElementById('at-buyprice').value = buyPrice;
  atShowCurrentPrice(ticker);
  atUpdateHint();
}

// ── 계좌 보유종목에서 폼 자동입력 ───────────────────────
function atFillFromHolding(ticker, name, qty, buyPrice) {
  document.getElementById('at-name').value          = name;
  document.getElementById('at-ticker').value        = ticker;
  document.getElementById('at-ticker-display').textContent = ticker;
  document.getElementById('at-qty').value           = qty;
  document.getElementById('at-buyprice').value      = buyPrice;
  atShowCurrentPrice(ticker);
  atUpdateHint();
}

function atTypeChange() {
  const type      = document.querySelector('input[name="at-type"]:checked')?.value || 'amount';
  const buyRow    = document.getElementById('at-buyprice')?.closest('div')?.parentElement;
  const targetEl  = document.getElementById('at-target');
  const bpEl      = document.getElementById('at-buyprice');
  const bpWrap    = bpEl?.closest('div[style*="grid"]') || bpEl?.parentElement;

  // 지정가 선택 시 매수단가 불필요 → 흐리게 표시, placeholder 변경
  if (type === 'price') {
    if (targetEl) targetEl.placeholder = '예: 85000';
    if (bpEl) { bpEl.style.opacity = '0.4'; bpEl.readOnly = true; }
  } else {
    if (targetEl) targetEl.placeholder = type === 'amount' ? '예: 50' : '예: 3';
    if (bpEl) { bpEl.style.opacity = '1'; bpEl.readOnly = false; }
  }
  atUpdateHint();
}

function atUpdateHint() {
  const type   = document.querySelector('input[name="at-type"]:checked')?.value || 'amount';
  const target = parseFloat(document.getElementById('at-target').value) || 0;
  const bp     = parseInt(document.getElementById('at-buyprice').value) || 0;
  const qty    = parseInt(document.getElementById('at-qty').value) || 1;
  const hint   = document.getElementById('at-target-hint');
  if (!hint) return;

  if (type === 'price') {
    hint.textContent = target
      ? `현재가 ≥ ${target.toLocaleString()}원 도달 시 즉시 매도`
      : '매도를 원하는 지정 가격 (원) 입력';
  } else if (type === 'amount') {
    if (bp && target) {
      const tp = Math.ceil((bp * (1 + AT_BUY_FEE) * qty + target) / qty / (1 - AT_SELL_FEE));
      hint.textContent = `수수료 차감 후 순이익 ${target.toLocaleString()}원 → 목표 매도단가 ${tp.toLocaleString()}원`;
    } else {
      hint.textContent = '수수료 차감 후 순이익 금액 (원) 기준';
    }
  } else {
    if (bp && target) {
      const tp = Math.ceil(bp * (1 + target / 100) / (1 - AT_SELL_FEE));
      hint.textContent = `수익률 ${target}% → 목표 매도단가 ${tp.toLocaleString()}원`;
    } else {
      hint.textContent = '매수단가 대비 수익률 (%) 기준';
    }
  }
}

// ── 잡 등록 ──────────────────────────────────────────────
async function atRegister() {
  const ticker   = document.getElementById('at-ticker').value.trim().toUpperCase();
  const name     = document.getElementById('at-name').value.trim() || ticker;
  const qty      = parseInt(document.getElementById('at-qty').value);
  const buyPrice = parseInt(document.getElementById('at-buyprice').value);
  const type     = document.querySelector('input[name="at-type"]:checked')?.value || 'amount';
  const target   = parseFloat(document.getElementById('at-target').value);
  const msg      = document.getElementById('at-msg');

  const needBuyPrice = type !== 'price';
  if (!ticker || !qty || (needBuyPrice && !buyPrice) || isNaN(target) || target <= 0) {
    msg.style.color = 'var(--red)';
    msg.textContent = '모든 항목을 올바르게 입력하세요';
    return;
  }

  let targetPrice;
  if (type === 'price') {
    targetPrice = parseInt(target);
  } else if (type === 'amount') {
    targetPrice = Math.ceil((buyPrice * (1 + AT_BUY_FEE) * qty + target) / qty / (1 - AT_SELL_FEE));
  } else {
    targetPrice = Math.ceil(buyPrice * (1 + target / 100) / (1 - AT_SELL_FEE));
  }

  const job = { ticker, name, qty, buy_price: buyPrice || 0, target_type: type, target_value: target, target_price: targetPrice };

  msg.style.color = 'var(--muted)';
  msg.textContent = '등록 중...';

  try {
    const r = await fetch('/api/profit-sell', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(job),
    });
    if (r.ok) {
      msg.style.color = 'var(--green)';
      msg.textContent = `✅ ${name}(${ticker}) 잡 등록 완료 — 목표단가 ${targetPrice.toLocaleString()}원`;
      await atLoadAll();
    } else {
      msg.style.color = 'var(--red)';
      msg.textContent = '등록 실패 — 다시 시도하세요';
    }
  } catch (e) {
    msg.style.color = 'var(--red)';
    msg.textContent = `오류: ${e.message}`;
  }
}

// ── 잡 수정 ──────────────────────────────────────────────
function atEdit(ticker) {
  const j = _atJobs.find(j => j.ticker === ticker && j.status === 'active');
  if (!j) return;
  switchTab('autotrade');
  document.getElementById('at-name').value     = j.name || '';
  document.getElementById('at-ticker').value   = j.ticker;
  document.getElementById('at-ticker-display').textContent = j.ticker;
  document.getElementById('at-qty').value      = j.qty || '';
  document.getElementById('at-buyprice').value = j.buy_price || '';
  const type = j.target_type || 'amount';
  document.querySelectorAll('input[name="at-type"]').forEach(r => { r.checked = r.value === type; });
  document.getElementById('at-target').value   = j.target_value || '';
  atUpdateHint();
  document.getElementById('at-name').scrollIntoView({ behavior: 'smooth', block: 'center' });
  document.getElementById('at-name').focus();
}

// ── 잡 취소 ──────────────────────────────────────────────
async function atCancel(ticker) {
  if (!confirm(`${ticker} 잡을 취소하시겠습니까?`)) return;
  try {
    const r = await fetch(`/api/profit-sell?ticker=${ticker}`, { method: 'DELETE' });
    if (r.ok) await atLoadAll();
  } catch (e) {
    alert('취소 실패: ' + e.message);
  }
}

// ── 즉시 매도 ─────────────────────────────────────────────
async function atSellNow(ticker, name, qty) {
  if (!confirm(`${name}(${ticker}) ${qty}주를 지금 즉시 시장가 매도하시겠습니까?\n\n목표 미달성이어도 즉시 체결 요청됩니다.`)) return;
  const job = _atJobs.find(j => j.ticker === ticker && j.status === 'active');
  if (!job) { alert('활성 잡을 찾을 수 없습니다.'); return; }
  const btn = document.getElementById(`at-sell-btn-${ticker}`);
  if (btn) { btn.disabled = true; btn.textContent = '요청 중...'; }
  try {
    const r = await fetch('/api/profit-sell', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...job, force_sell: true }),
    });
    if (r.ok) {
      const d = await r.json();
      if (d.triggered === false) {
        if (btn) { btn.textContent = '✓ 등록됨'; btn.style.background = '#f59e0b'; btn.style.color = '#fff'; }
        const proceed = confirm(
          '⚠️ 즉시 트리거 실패 (GH_TOKEN에 workflow 권한 필요)\n\n' +
          'GitHub Actions에서 수동 실행이 필요합니다.\n' +
          '지금 GitHub Actions 페이지를 여시겠습니까?'
        );
        if (proceed) window.open('https://github.com/asakasimo1/stock-manager/actions', '_blank');
      } else {
        if (btn) { btn.textContent = '✓ 요청완료'; btn.style.background = '#16a34a'; btn.style.color = '#fff'; }
      }
      setTimeout(() => atLoadAll(), 2000);
    } else {
      if (btn) { btn.disabled = false; btn.textContent = '즉시 매도'; }
      alert('요청 실패');
    }
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = '즉시 매도'; }
    alert('요청 실패: ' + e.message);
  }
}

// ── 잡 목록 렌더링 ───────────────────────────────────────
function atRenderJobs() {
  const active = _atJobs.filter(j => j.status === 'active' || j.status === 'submitted');

  const elActive = document.getElementById('at-active-list');
  if (elActive) {
    if (!active.length) {
      elActive.innerHTML = '<div style="color:var(--muted);font-size:13px;padding:12px 0">등록된 활성 잡 없음</div>';
    } else {
      elActive.innerHTML = active.map(j => {
        const isSubmitted = j.status === 'submitted';
        const typeLabel = j.target_type === 'price'
          ? `지정가 ${Number(j.target_price).toLocaleString()}원`
          : j.target_type === 'amount'
          ? `순이익 +${Number(j.target_value).toLocaleString()}원`
          : `수익률 +${j.target_value}%`;
        const submittedBadge = isSubmitted
          ? `<span style="font-size:11px;background:#1a3a7a33;color:var(--primary);border-radius:5px;padding:2px 7px;margin-left:6px;font-weight:500">📋 MTS 주문 대기중</span>`
          : '';
        const orderNoHint = isSubmitted && j.order_no
          ? `<div style="font-size:11px;color:var(--muted);margin-top:2px">주문번호: ${j.order_no} · ${j.submitted_at||''}</div>`
          : '';
        return `
          <div style="background:var(--surface);border:1px solid ${isSubmitted ? 'var(--primary)44' : 'var(--border)'};border-radius:12px;padding:14px 16px;margin-bottom:8px">
            <!-- 헤더 행 -->
            <div style="display:flex;align-items:flex-start;gap:10px">
              <div style="flex:1">
                <div style="font-size:14px;font-weight:700;color:var(--text)">${j.name}
                  <span style="font-size:12px;color:var(--muted);font-weight:400">${j.ticker}</span>
                  ${submittedBadge}
                </div>
                <div style="font-size:12px;color:var(--muted);margin-top:3px">
                  ${j.qty}주 · 매수 ${Number(j.buy_price).toLocaleString()}원 · 목표 ${typeLabel}
                </div>
                ${orderNoHint}
              </div>
              <div style="display:flex;flex-direction:column;gap:5px;flex-shrink:0">
                ${isSubmitted ? '' : `<button id="at-sell-btn-${j.ticker}"
                  onclick="atSellNow('${j.ticker}','${j.name.replace(/'/g,"\\'")}',${j.qty})"
                  style="background:var(--red);border:none;color:#fff;
                         border-radius:8px;padding:5px 14px;font-size:12px;cursor:pointer;white-space:nowrap;font-weight:600">
                  즉시 매도
                </button>
                <button onclick="atEdit('${j.ticker}')"
                  style="background:none;border:1px solid var(--primary);color:var(--primary);
                         border-radius:8px;padding:5px 14px;font-size:12px;cursor:pointer;white-space:nowrap">
                  ✎ 수정
                </button>`}
                <button onclick="atCancel('${j.ticker}')"
                  style="background:none;border:1px solid var(--border);color:var(--muted);
                         border-radius:8px;padding:5px 14px;font-size:12px;cursor:pointer;white-space:nowrap">
                  ✕ 취소
                </button>
              </div>
            </div>

            <!-- 현재가·수익 행 -->
            <div style="display:flex;gap:16px;margin-top:10px;flex-wrap:wrap">
              <div>
                <div style="font-size:10px;color:var(--muted)">현재가</div>
                <div id="at-price-${j.ticker}" style="font-size:13px;font-weight:600;color:var(--text)">조회 중...</div>
              </div>
              <div>
                <div style="font-size:10px;color:var(--muted)">예상 순손익</div>
                <div id="at-pnl-${j.ticker}" style="font-size:13px">—</div>
              </div>
              <div>
                <div style="font-size:10px;color:var(--muted)">목표단가</div>
                <div style="font-size:13px;color:var(--primary);font-weight:600">${(j.target_price||0).toLocaleString()}원</div>
              </div>
              <div style="margin-left:auto;text-align:right">
                <div id="at-tt-${j.ticker}" style="font-size:11px;color:var(--muted)">—</div>
              </div>
            </div>
            <div style="font-size:10px;color:var(--muted);margin-top:4px">등록: ${j.created_at||''}</div>

            <!-- 진행률 바 -->
            <div style="margin-top:8px;height:4px;background:var(--border);border-radius:2px;overflow:hidden">
              <div id="at-bar-${j.ticker}" style="height:100%;width:0%;background:var(--primary);transition:width .4s;border-radius:2px"></div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--muted);margin-top:2px">
              <span>매수 ${Number(j.buy_price).toLocaleString()}원</span>
              <span>목표 ${(j.target_price||0).toLocaleString()}원</span>
            </div>
          </div>`;
      }).join('');
      // 렌더 직후 현재가 즉시 반영
      atRefreshPrices();
    }
  }
  // 완료/취소 내역은 abRenderHistory()가 매수+매도 통합해서 렌더링 (at-history-list 공용)
}


// ══════════════════════════════════════════════════════════
// 자동매매 — 매수 잡 (ab = auto buy)
// ══════════════════════════════════════════════════════════

// ── 종목명 자동완성 ──────────────────────────────────────
let _abAcTimer = null;

function onAbNameInput(val) {
  clearTimeout(_abAcTimer);
  if (!val.trim()) { hideAbAc(); return; }
  _abAcTimer = setTimeout(() => fetchAbAc(val.trim()), 220);
}

async function fetchAbAc(q) {
  try {
    const r = await fetch(`/api/stock?q=${encodeURIComponent(q)}`);
    const d = await r.json();
    showAbAc(d.items || []);
  } catch { hideAbAc(); }
}

function showAbAc(items) {
  const list = document.getElementById('ab-ac-list');
  if (!list || !items.length) { hideAbAc(); return; }
  list.innerHTML = items.map(it => {
    const safeN = it.name.replace(/'/g, "\\'");
    const mkt = it.market ? `<span style="font-size:10px;color:var(--muted);margin-left:4px">${it.market}</span>` : '';
    return `<div onmousedown="selectAbAcItem('${safeN}','${it.ticker}')"
      style="padding:9px 12px;font-size:13px;cursor:pointer;display:flex;justify-content:space-between;
             align-items:center;border-bottom:1px solid var(--border)"
      onmouseover="this.style.background='var(--secondary)'" onmouseout="this.style.background=''">
      <span>${it.name}${mkt}</span>
      <span style="font-size:11px;color:var(--primary);font-weight:600">${it.ticker}</span>
    </div>`;
  }).join('');
  list.style.display = 'block';
}

function hideAbAc() {
  setTimeout(() => {
    const list = document.getElementById('ab-ac-list');
    if (list) list.style.display = 'none';
  }, 150);
}

function selectAbAcItem(name, ticker) {
  document.getElementById('ab-name').value = name;
  document.getElementById('ab-ticker').value = ticker;
  document.getElementById('ab-ticker-display').textContent = ticker;
  hideAbAc();
  abUpdateHint();
}

// ── 폼 UI 인터랙션 ───────────────────────────────────────
function abCondChange() {
  const cond = document.querySelector('input[name="ab-cond"]:checked')?.value;
  const row  = document.getElementById('ab-limit-row');
  if (row) row.style.display = cond === 'limit' ? 'block' : 'none';
  abUpdateHint();
}

function abQtyTypeChange() {
  const type  = document.querySelector('input[name="ab-qty-type"]:checked')?.value;
  const hint  = document.getElementById('ab-qty-hint');
  const input = document.getElementById('ab-qty-val');
  if (type === 'amount') {
    if (hint)  hint.textContent  = '매수 금액 (원) — 현재가 기준 수량 자동 계산';
    if (input) input.placeholder = '예: 100000';
  } else {
    if (hint)  hint.textContent  = '매수할 수량 (주)';
    if (input) input.placeholder = '예: 2';
  }
  abUpdateHint();
}

function abUpdateHint() {
  const cond    = document.querySelector('input[name="ab-cond"]:checked')?.value || 'limit';
  const tp      = parseInt(document.getElementById('ab-target-price')?.value) || 0;
  const qtyType = document.querySelector('input[name="ab-qty-type"]:checked')?.value || 'qty';
  const qtyVal  = parseInt(document.getElementById('ab-qty-val')?.value) || 0;
  const hint    = document.getElementById('ab-hint');
  if (!hint) return;

  if (cond === 'market') {
    hint.textContent = '다음 GitHub Actions 실행(최대 5분) 시 즉시 시장가 매수';
    hint.style.color = 'var(--primary)';
  } else if (tp && qtyVal) {
    const label = qtyType === 'amount'
      ? `${tp.toLocaleString()}원 이하 시 ${tp.toLocaleString()}원어치 매수`
      : `${tp.toLocaleString()}원 이하 시 ${qtyVal}주 매수`;
    hint.textContent = label;
    hint.style.color = 'var(--muted)';
  } else {
    hint.textContent = '';
  }
}

// ── 잡 등록 ──────────────────────────────────────────────
async function abRegister() {
  const ticker    = document.getElementById('ab-ticker').value.trim();
  const name      = document.getElementById('ab-name').value.trim() || ticker;
  const cond      = document.querySelector('input[name="ab-cond"]:checked')?.value || 'limit';
  const targetPrc = parseInt(document.getElementById('ab-target-price')?.value) || 0;
  const qtyType   = document.querySelector('input[name="ab-qty-type"]:checked')?.value || 'qty';
  const qtyVal    = parseInt(document.getElementById('ab-qty-val')?.value) || 0;
  const msg       = document.getElementById('ab-msg');

  if (!ticker) { msg.style.color='var(--red)'; msg.textContent='종목을 선택하세요'; return; }
  if (cond === 'limit' && !targetPrc) { msg.style.color='var(--red)'; msg.textContent='목표 매수가를 입력하세요'; return; }
  if (!qtyVal) { msg.style.color='var(--red)'; msg.textContent='수량 또는 금액을 입력하세요'; return; }

  const job = {
    ticker,
    name,
    condition_type: cond,
    target_price: cond === 'limit' ? targetPrc : 0,
    qty:    qtyType === 'qty'    ? qtyVal : 0,
    amount: qtyType === 'amount' ? qtyVal : 0,
  };

  msg.style.color = 'var(--muted)';
  msg.textContent = '등록 중...';

  try {
    const r = await fetch('/api/profit-buy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(job),
    });
    if (r.ok) {
      const d = await r.json();
      const condLabel = cond === 'market' ? '즉시 시장가' : `${targetPrc.toLocaleString()}원 이하 시`;
      msg.style.color = 'var(--green)';
      if (cond === 'market' && d.triggered === false) {
        msg.innerHTML = `✅ 등록 완료 — <span style="color:var(--red)">즉시 트리거 실패 (GH_TOKEN workflow 권한 확인)</span>
          <a href="https://github.com/asakasimo1/stock-manager/actions" target="_blank"
             style="color:var(--primary);margin-left:6px;font-size:11px">수동 실행 →</a>`;
      } else {
        msg.textContent = `✅ ${name}(${ticker}) 매수 잡 등록 — ${condLabel}${cond==='market'?' (즉시 실행 요청됨)':''}`;
      }
      await atLoadAll();
    } else {
      msg.style.color = 'var(--red)';
      msg.textContent = '등록 실패';
    }
  } catch (e) {
    msg.style.color = 'var(--red)';
    msg.textContent = `오류: ${e.message}`;
  }
}

// ── 잡 취소 ──────────────────────────────────────────────
async function abCancel(ticker) {
  if (!confirm(`${ticker} 매수 잡을 취소하시겠습니까?`)) return;
  try {
    const r = await fetch(`/api/profit-buy?ticker=${ticker}`, { method: 'DELETE' });
    if (r.ok) await atLoadAll();
  } catch (e) { alert('취소 실패: ' + e.message); }
}

// ── 잡 수정 (폼에 기존 값 채우기) ────────────────────────
function abEdit(ticker) {
  const j = _abJobs.find(j => j.ticker === ticker && j.status === 'active');
  if (!j) return;
  switchTab('autotrade');
  document.getElementById('ab-name').value  = j.name || '';
  document.getElementById('ab-ticker').value = j.ticker;
  document.getElementById('ab-ticker-display').textContent = j.ticker;
  // 매수 조건
  const cond = j.condition_type || 'limit';
  document.querySelectorAll('input[name="ab-cond"]').forEach(r => { r.checked = r.value === cond; });
  document.getElementById('ab-limit-row').style.display = cond === 'limit' ? 'block' : 'none';
  if (cond === 'limit') document.getElementById('ab-target-price').value = j.target_price || '';
  // 수량/금액
  const qtyType = j.amount > 0 ? 'amount' : 'qty';
  document.querySelectorAll('input[name="ab-qty-type"]').forEach(r => { r.checked = r.value === qtyType; });
  document.getElementById('ab-qty-val').value = qtyType === 'amount' ? j.amount : j.qty;
  abQtyTypeChange(); abUpdateHint();
  document.getElementById('ab-name').scrollIntoView({ behavior: 'smooth', block: 'center' });
  document.getElementById('ab-name').focus();
}

// ── 매수 잡 목록 렌더링 + 현재가 ────────────────────────
function abRenderJobs() {
  const active  = _abJobs.filter(j => j.status === 'active');
  const elActive = document.getElementById('ab-active-list');
  if (!elActive) return;

  if (!active.length) {
    elActive.innerHTML = '<div style="color:var(--muted);font-size:13px;padding:8px 0">등록된 매수 잡 없음</div>';
    return;
  }

  elActive.innerHTML = active.map(j => {
    const condLabel = j.condition_type === 'market'
      ? '<span style="color:var(--primary)">즉시 시장가</span>'
      : `현재가 ≤ <span style="color:var(--primary);font-weight:700">${Number(j.target_price).toLocaleString()}원</span>`;
    const qtyLabel = j.qty > 0
      ? `${j.qty}주`
      : `${Number(j.amount).toLocaleString()}원어치`;

    return `
      <div style="background:var(--surface);border:1px solid #2563eb33;border-radius:12px;padding:14px 16px;margin-bottom:8px">
        <div style="display:flex;align-items:flex-start;gap:10px">
          <div style="flex:1">
            <div style="font-size:14px;font-weight:700;color:var(--text)">${j.name}
              <span style="font-size:12px;color:var(--muted);font-weight:400">${j.ticker}</span>
            </div>
            <div style="font-size:12px;color:var(--muted);margin-top:3px">
              ${qtyLabel} 매수 · 조건: ${condLabel}
            </div>
          </div>
          <div style="display:flex;flex-direction:column;gap:5px;flex-shrink:0">
            <button onclick="abEdit('${j.ticker}')"
              style="background:none;border:1px solid var(--primary);color:var(--primary);
                     border-radius:8px;padding:5px 14px;font-size:12px;cursor:pointer;white-space:nowrap">
              ✎ 수정
            </button>
            <button onclick="abCancel('${j.ticker}')"
              style="background:none;border:1px solid var(--border);color:var(--muted);
                     border-radius:8px;padding:5px 14px;font-size:12px;cursor:pointer;white-space:nowrap">
              ✕ 취소
            </button>
          </div>
        </div>
        <div style="display:flex;gap:16px;margin-top:10px;flex-wrap:wrap">
          <div>
            <div style="font-size:10px;color:var(--muted)">현재가</div>
            <div id="ab-price-${j.ticker}" style="font-size:13px;font-weight:600;color:var(--text)">조회 중...</div>
          </div>
          ${j.condition_type === 'limit' ? `
          <div>
            <div style="font-size:10px;color:var(--muted)">목표 대비</div>
            <div id="ab-diff-${j.ticker}" style="font-size:13px">—</div>
          </div>` : ''}
          <div style="margin-left:auto;text-align:right">
            <div id="ab-status-${j.ticker}" style="font-size:12px;color:var(--muted)">대기 중</div>
          </div>
        </div>
        <div style="font-size:10px;color:var(--muted);margin-top:4px">등록: ${j.created_at||''}</div>
        ${j.condition_type === 'limit' ? `
        <div style="margin-top:8px;height:4px;background:var(--border);border-radius:2px;overflow:hidden">
          <div id="ab-bar-${j.ticker}" style="height:100%;width:0%;background:#2563eb;transition:width .4s;border-radius:2px"></div>
        </div>
        <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--muted);margin-top:2px">
          <span>목표 ${Number(j.target_price).toLocaleString()}원</span>
          <span id="ab-bar-label-${j.ticker}"></span>
        </div>` : ''}
      </div>`;
  }).join('');

  // 렌더 직후 현재가 반영
  abRefreshPrices();

  // 완료/취소 내역도 합산
  abRenderHistory();
}

function abRenderHistory() {
  const sellHistory = _atJobs.filter(j => j.status !== 'active');
  const buyHistory  = _abJobs.filter(j => j.status !== 'active');
  const all = [
    ...buyHistory.map(j => ({ ...j, _side: 'buy' })),
    ...sellHistory.map(j => ({ ...j, _side: 'sell' })),
  ]
    .filter(j => withinLastDays(j.executed_at || j.cancelled_at || j.created_at))
    .sort((a, b) => (b.executed_at || b.cancelled_at || b.created_at || '').localeCompare(
                     a.executed_at || a.cancelled_at || a.created_at || ''));

  const el = document.getElementById('at-history-list');
  if (!el) return;
  setHistoryCount('at', all.length);
  if (!all.length) { el.innerHTML = `<div style="color:var(--muted);font-size:13px;padding:12px 0">최근 ${HISTORY_DAYS}일 내 내역이 없습니다</div>`; return; }

  el.innerHTML = all.map(j => {
    const isDone = j.status === 'done';
    const isBuy  = j._side === 'buy';
    const sideLabel = isBuy
      ? `<span style="color:#2563eb;font-size:11px">🛒 매수</span>`
      : `<span style="color:var(--primary);font-size:11px">🎯 매도</span>`;
    const badge = isDone
      ? '<span style="background:#1a7a3a22;color:var(--green);border-radius:5px;padding:2px 7px;font-size:11px">완료</span>'
      : '<span style="background:#7a1a1a22;color:var(--red);border-radius:5px;padding:2px 7px;font-size:11px">취소</span>';
    const detail = isDone
      ? (isBuy
          ? `매수 ${(j.buy_price||0).toLocaleString()}원 × ${j.buy_qty||j.qty||'?'}주 · ${j.executed_at||''}`
          : `매도 ${(j.sell_price||0).toLocaleString()}원 · ${j.executed_at||''}`)
      : `취소일 ${j.cancelled_at||''}`;

    return `
      <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;
                  padding:10px 14px;margin-bottom:6px;display:flex;align-items:center;gap:10px">
        <div style="flex:1">
          <div style="font-size:13px;font-weight:600;color:var(--text)">
            ${sideLabel} ${j.name} <span style="font-size:11px;color:var(--muted)">${j.ticker}</span> ${badge}
          </div>
          <div style="font-size:11px;color:var(--muted);margin-top:2px">${detail}</div>
        </div>
      </div>`;
  }).join('');
}

async function abRefreshPrices() {
  const active = _abJobs.filter(j => j.status === 'active');
  for (const job of active) {
    try {
      const r = await fetch(`/api/stock?ticker=${job.ticker}`);
      const d = await r.json();
      if (!d.price) continue;
      const cur = d.price;
      const priceEl  = document.getElementById(`ab-price-${job.ticker}`);
      const diffEl   = document.getElementById(`ab-diff-${job.ticker}`);
      const statusEl = document.getElementById(`ab-status-${job.ticker}`);
      const barEl    = document.getElementById(`ab-bar-${job.ticker}`);
      const barLabel = document.getElementById(`ab-bar-label-${job.ticker}`);

      if (priceEl) priceEl.textContent = `${cur.toLocaleString()}원  (${d.chgPct >= 0 ? '+' : ''}${d.chgPct}%)`;

      if (job.condition_type === 'limit' && job.target_price) {
        const tp   = Number(job.target_price);
        const diff = cur - tp;
        const reached = cur <= tp;
        if (diffEl) {
          diffEl.innerHTML = reached
            ? `<span style="color:var(--green);font-weight:700">🎯 조건 달성!</span>`
            : `<span style="color:var(--muted)">목표까지 ${diff.toLocaleString()}원 남음</span>`;
        }
        if (statusEl) {
          statusEl.textContent = reached ? '✅ 다음 실행 시 매수 예정' : '대기 중';
          statusEl.style.color = reached ? 'var(--green)' : 'var(--muted)';
        }
        // 진행률 바: 현재가가 목표가에 가까울수록 100%
        if (barEl) {
          const ref   = Math.max(cur, tp) * 1.05;
          const pct   = Math.min(100, Math.max(0, (1 - (cur - tp) / (ref - tp)) * 100));
          barEl.style.width = `${pct}%`;
          barEl.style.background = reached ? 'var(--green)' : '#2563eb';
        }
        if (barLabel) barLabel.textContent = `현재가 ${cur.toLocaleString()}원`;
      } else if (job.condition_type === 'market') {
        if (statusEl) { statusEl.textContent = '⏳ 다음 실행 대기 중'; statusEl.style.color = 'var(--primary)'; }
      }
    } catch (_) {}
  }
}


// ══════════════════════════════════════════════════════════
// 자동코인매매 탭
// ══════════════════════════════════════════════════════════

// ── 섹션 접기/펼치기 ─────────────────────────────────────
function toggleTradeSection(id) {
  const body = document.getElementById(id + '-body');
  const icon = document.getElementById(id + '-toggle-icon');
  if (!body) return;
  const isOpen = body.style.display !== 'none';
  body.style.display = isOpen ? 'none' : 'block';
  if (icon) icon.textContent = isOpen ? '▶' : '▼';
  try { localStorage.setItem('trade-section-' + id, isOpen ? '0' : '1'); } catch (_) {}
}

function _restoreTradeSection(id, defaultOpen) {
  try {
    const saved = localStorage.getItem('trade-section-' + id);
    const open  = saved !== null ? saved === '1' : defaultOpen;
    const body  = document.getElementById(id + '-body');
    const icon  = document.getElementById(id + '-toggle-icon');
    if (body) body.style.display = open ? 'block' : 'none';
    if (icon) icon.textContent   = open ? '▼' : '▶';
  } catch (_) {}
}

const COIN_LIST = [
  {ticker:'KRW-BTC',  name:'비트코인',       symbol:'BTC'},
  {ticker:'KRW-ETH',  name:'이더리움',        symbol:'ETH'},
  {ticker:'KRW-XRP',  name:'리플',            symbol:'XRP'},
  {ticker:'KRW-SOL',  name:'솔라나',          symbol:'SOL'},
  {ticker:'KRW-USDT', name:'테더',            symbol:'USDT'},
  {ticker:'KRW-DOGE', name:'도지코인',        symbol:'DOGE'},
  {ticker:'KRW-ADA',  name:'에이다',          symbol:'ADA'},
  {ticker:'KRW-AVAX', name:'아발란체',        symbol:'AVAX'},
  {ticker:'KRW-DOT',  name:'폴카닷',          symbol:'DOT'},
  {ticker:'KRW-LINK', name:'체인링크',        symbol:'LINK'},
  {ticker:'KRW-ATOM', name:'코스모스',        symbol:'ATOM'},
  {ticker:'KRW-MATIC',name:'폴리곤',          symbol:'MATIC'},
  {ticker:'KRW-TRX',  name:'트론',            symbol:'TRX'},
  {ticker:'KRW-SHIB', name:'시바이누',        symbol:'SHIB'},
  {ticker:'KRW-LTC',  name:'라이트코인',      symbol:'LTC'},
  {ticker:'KRW-BCH',  name:'비트코인캐시',    symbol:'BCH'},
  {ticker:'KRW-ETC',  name:'이더리움클래식',  symbol:'ETC'},
  {ticker:'KRW-NEAR', name:'니어프로토콜',    symbol:'NEAR'},
  {ticker:'KRW-AAVE', name:'에이브',          symbol:'AAVE'},
  {ticker:'KRW-UNI',  name:'유니스왑',        symbol:'UNI'},
  {ticker:'KRW-SAND', name:'샌드박스',        symbol:'SAND'},
  {ticker:'KRW-SUI',  name:'수이',            symbol:'SUI'},
  {ticker:'KRW-HBAR', name:'헤데라',          symbol:'HBAR'},
  {ticker:'KRW-ARB',  name:'아비트럼',        symbol:'ARB'},
  {ticker:'KRW-OP',   name:'옵티미즘',        symbol:'OP'},
  {ticker:'KRW-XLM',  name:'스텔라루멘',      symbol:'XLM'},
  {ticker:'KRW-ALGO', name:'알고랜드',        symbol:'ALGO'},
  {ticker:'KRW-FLOW', name:'플로우',          symbol:'FLOW'},
  {ticker:'KRW-MANA', name:'디센트럴랜드',    symbol:'MANA'},
  {ticker:'KRW-CHZ',  name:'칠리즈',          symbol:'CHZ'},
  {ticker:'KRW-KLAY', name:'클레이튼',        symbol:'KLAY'},
  {ticker:'KRW-FIL',  name:'파일코인',        symbol:'FIL'},
  {ticker:'KRW-ICP',  name:'인터넷컴퓨터',    symbol:'ICP'},
  {ticker:'KRW-SEI',  name:'세이',            symbol:'SEI'},
];

const COIN_FEE = 0.0005;  // 업비트 수수료 0.05%

let _ctBuyJobs    = [];
let _ctSellJobs   = [];
let _ctGridJobs   = [];
let _ctAccount   = null;
let _ctRefreshTimer = null;
let _ctPriceTimer   = null;
let _ctBalanceTimer = null;
let _ctPriceCache   = {};  // ticker → { priceText, pnlHtml }
let _ctConfig = { autoRefreshSec: 0 };

function ctLoadConfig() {
  try {
    const saved = JSON.parse(localStorage.getItem('ct_config') || '{}');
    _ctConfig = { autoRefreshSec: 0, ...saved };
  } catch (_) {}
  const arEl = document.getElementById('ct-cfg-auto-refresh');
  if (arEl) arEl.value = _ctConfig.autoRefreshSec;
}

function ctSaveConfig() {
  _ctConfig.autoRefreshSec = parseInt(document.getElementById('ct-cfg-auto-refresh')?.value) || 0;
  localStorage.setItem('ct_config', JSON.stringify(_ctConfig));
  clearInterval(_ctBalanceTimer);
  if (_ctConfig.autoRefreshSec > 0) {
    _ctBalanceTimer = setInterval(() => {
      if (document.querySelector('.tab-btn.active')?.getAttribute('onclick')?.includes('cointrade')) {
        ctRefreshBalance();
      } else {
        clearInterval(_ctBalanceTimer);
      }
    }, _ctConfig.autoRefreshSec * 1000);
  }
  const msg = document.getElementById('ct-cfg-msg');
  if (msg) { msg.textContent = '✓ 저장 완료'; msg.style.color = 'var(--green)'; setTimeout(() => { msg.textContent = ''; }, 2000); }
}

function ctCheckDaemonStatus() {
  const label = document.getElementById('ct-daemon-status-label');
  const updEl = document.getElementById('ct-daemon-updated-at');
  if (!_ctAccount) {
    if (label) { label.textContent = '데이터 없음'; label.style.color = 'var(--muted)'; }
    if (updEl) updEl.textContent = '잔고 새로고침 후 확인하세요';
    return;
  }
  const updatedAt = _ctAccount.updated_at || '';
  if (!updatedAt) {
    if (label) { label.textContent = '갱신 시각 없음'; label.style.color = 'var(--muted)'; }
    return;
  }
  try {
    const last = new Date(updatedAt.replace(' ', 'T') + '+09:00');
    const diffMin = Math.floor((Date.now() - last.getTime()) / 60000);
    const isAlive = diffMin < 10;
    if (label) {
      label.textContent = isAlive ? '● 정상 동작 중' : '● 응답 없음 (10분 이상 경과)';
      label.style.color = isAlive ? 'var(--green)' : 'var(--red)';
    }
    if (updEl) updEl.textContent = `마지막 갱신: ${updatedAt} (${diffMin}분 전)`;
  } catch (_) {
    if (label) { label.textContent = updatedAt; label.style.color = 'var(--text)'; }
  }
}


// ═══════════════════════════════════════════════════════════════
// 주식 그리드 트레이딩  (ag- prefix)
// ═══════════════════════════════════════════════════════════════
let _agJobs = [];
let _agAcTimer = null;
let _agCurrentPrice = 0;
let _asJobs = [];  // 초단타(스캘핑) 잡 — 일별 손익현황 합산용

// ── 종목 자동완성 ──────────────────────────────────────────────
// 2026-08-12: 여기만 존재하지 않는 전역 _stockList를 참조하고 있어서(다른
// 자동완성(ab/at)은 /api/stock?q= 서버 검색을 씀) 항상 결과가 안 나왔음 — 동일한
// 서버 검색 패턴으로 교체.
function onAgNameInput(val) {
  clearTimeout(_agAcTimer);
  if (!val || !val.trim()) { hideAgAc(); return; }
  _agAcTimer = setTimeout(() => fetchAgAc(val.trim()), 220);
}
async function fetchAgAc(q) {
  try {
    const r = await fetch(`/api/stock?q=${encodeURIComponent(q)}`);
    const d = await r.json();
    showAgAc(d.items || []);
  } catch { hideAgAc(); }
}
function showAgAc(items) {
  const box = document.getElementById('ag-ac-list');
  if (!box) return;
  if (!items.length) { box.style.display = 'none'; return; }
  box.innerHTML = items.map(it => {
    const safeN = it.name.replace(/'/g, "\\'");
    return `<div style="padding:8px 12px;cursor:pointer;font-size:13px;border-bottom:1px solid var(--border)"
       onmousedown="selectAgStock('${it.ticker}','${safeN}')">${it.name} <span style="color:var(--muted);font-size:11px">${it.ticker}</span></div>`;
  }).join('');
  box.style.display = 'block';
}
function hideAgAc() { setTimeout(() => { const b = document.getElementById('ag-ac-list'); if(b) b.style.display='none'; }, 150); }
function selectAgStock(ticker, name) {
  document.getElementById('ag-ticker').value = ticker;
  document.getElementById('ag-name').value   = name;
  document.getElementById('ag-ticker-display').textContent = ticker;
  hideAgAc();
  // 현재가 조회 힌트
  fetch(`/api/stock?ticker=${ticker}`).then(r=>r.json()).then(d=>{
    const el = document.getElementById('ag-price-hint');
    if (el && d.price) {
      el.textContent = `현재가 ${d.price.toLocaleString()}원 — 격자 수와 간격을 설정하면 범위가 자동 계산됩니다`;
      _agCurrentPrice = d.price;
      agGridPreview();
    }
  }).catch(()=>{});
}

// ── 격자 수 기반 범위 자동계산 (코인 그리드와 동일 방식) ────────
function _agCalcRange(count, pct, curPrice) {
  const nBelow = Math.ceil(count / 2);
  const nAbove = count - nBelow;
  const lower  = Math.round(curPrice / Math.pow(1 + pct / 100, nBelow) / 100) * 100;
  const upper  = Math.round(curPrice * Math.pow(1 + pct / 100, nAbove + 1) / 100) * 100;
  return { lower, upper };
}

function agGridPreview() {
  const count = +document.getElementById('ag-count')?.value || 0;
  const pct   = +document.getElementById('ag-pct')?.value   || 1.5;
  const krw   = +document.getElementById('ag-krw')?.value   || 0;
  const el    = document.getElementById('ag-preview');
  if (!el) return;
  if (!count || !_agCurrentPrice) { el.textContent = _agCurrentPrice ? '' : '종목을 먼저 선택하세요'; return; }
  if (pct < 0.5) { el.textContent = '간격은 0.5% 이상이어야 합니다'; return; }

  const { lower, upper } = _agCalcRange(count, pct, _agCurrentPrice);
  const loEl = document.getElementById('ag-lower');
  const hiEl = document.getElementById('ag-upper');
  if (loEl) loEl.value = lower;
  if (hiEl) hiEl.value = upper;

  const totalKrw = count * krw;
  el.innerHTML = `범위: <b>${lower.toLocaleString()}~${upper.toLocaleString()}원</b>${krw ? ` &nbsp;|&nbsp; 총 투자금: <b>${totalKrw.toLocaleString()}원</b>` : ''}`;
}

// ── 폼 토글 ───────────────────────────────────────────────────
function agToggleForm() {
  const form = document.getElementById('ag-form');
  const btn  = document.getElementById('ag-add-btn');
  if (!form) return;
  const open = form.style.display === 'none' || !form.style.display;
  form.style.display = open ? 'block' : 'none';
  if (btn) btn.textContent = open ? '✕ 닫기' : '+ 추가';
  if (open) {
    ['ag-name','ag-ticker','ag-lower','ag-upper','ag-krw','ag-reinit'].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.value = '';
    });
    document.getElementById('ag-count').value = '20';
    document.getElementById('ag-pct').value = '1.5';
    _agCurrentPrice = 0;
    const tickerDisp = document.getElementById('ag-ticker-display');
    if (tickerDisp) tickerDisp.textContent = '—';
    const hint = document.getElementById('ag-price-hint');
    if (hint) hint.textContent = '';
    document.getElementById('ag-preview').textContent = '';
    document.getElementById('ag-msg').textContent = '';
  }
}

// ── 등록 ──────────────────────────────────────────────────────
async function agRegister() {
  const ticker  = document.getElementById('ag-ticker').value.trim();
  const name    = document.getElementById('ag-name').value.trim();
  const lower   = parseInt(document.getElementById('ag-lower')?.value) || 0;
  const upper   = parseInt(document.getElementById('ag-upper')?.value) || 0;
  const gridPct = parseFloat(document.getElementById('ag-pct')?.value) || 1.5;
  const krw     = parseInt(document.getElementById('ag-krw')?.value) || 0;
  const reinit  = parseInt(document.getElementById('ag-reinit')?.value) || 0;
  const msgEl   = document.getElementById('ag-msg');

  if (!ticker) { if(msgEl) msgEl.innerHTML='<span style="color:var(--red)">종목을 검색해 선택하세요</span>'; return; }
  if (lower <= 0 || upper <= 0) { if(msgEl) msgEl.innerHTML='<span style="color:var(--red)">하한/상한 가격을 입력하세요</span>'; return; }
  if (upper <= lower) { if(msgEl) msgEl.innerHTML='<span style="color:var(--red)">상한이 하한보다 커야 합니다</span>'; return; }
  if (krw < 10000) { if(msgEl) msgEl.innerHTML='<span style="color:var(--red)">격자당 금액 1만원 이상</span>'; return; }
  if (gridPct < 0.5) { if(msgEl) msgEl.innerHTML='<span style="color:var(--red)">격자 간격 0.5% 이상</span>'; return; }
  // 2026-08-26 — 코인 그리드(tab-cointrade.js ctAddGridJob)와 동일하게 최소값을
  // 5분으로 맞춤. 예전엔 여기만 10분 문턱이 남아있어서 5~9분을 입력해도 경고 없이
  // 조용히 무시(미설정 처리)됐음 — 백엔드(job_stock_grid.py) 최소값은 이미 5분.
  if (reinit > 0 && reinit < 5) { if(msgEl) msgEl.innerHTML='<span style="color:var(--red)">이탈 자동재설정은 5분 이상이어야 합니다</span>'; return; }

  if(msgEl) msgEl.textContent = '등록 중...';
  const payload = { ticker, name, lower_price: lower, upper_price: upper, grid_pct: gridPct, krw_per_grid: krw };
  if (reinit >= 5) payload.auto_reinit_minutes = reinit;

  try {
    const r = await fetch('/api/stock-grid', {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload)
    });
    const d = await r.json();
    if (r.ok && !d.error) {
      if(msgEl) msgEl.innerHTML = '<span style="color:var(--green)">✅ 등록 완료 — 다음 30초 폴링에서 초기화 시작</span>';
      document.getElementById('ag-form').style.display = 'none';
      document.getElementById('ag-add-btn').textContent = '+ 추가';
      await atLoadAll();
    } else {
      if(msgEl) msgEl.innerHTML = `<span style="color:var(--red)">${d.error || '저장 실패'}</span>`;
    }
  } catch(e) {
    if(msgEl) msgEl.innerHTML = `<span style="color:var(--red)">오류: ${e.message}</span>`;
  }
}

// ── 편집 (하한/상한·간격%·격자당 금액·이탈재설정) ──────────────
// stock-grid 잡은 id 필드가 없어(coin-grid와 달리) ticker로 식별 —
// PATCH도 ticker 쿼리로 매칭한다(api/coin.js handleStockGridJobs 참고).
let _agEditingTicker = null;

function agToggleGridEdit(ticker) {
  _agEditingTicker = (_agEditingTicker === ticker) ? null : ticker;
  agRenderJobs();
  if (_agEditingTicker === ticker) _agRecalcGridRange(ticker);
}

// 격자개수·간격%가 바뀔 때마다 현재가 기준으로 하한/상한을 다시 계산해
// (읽기전용) 필드에 채워넣음 — _gridCalcRange 공용 헬퍼(common.js) 사용.
function _agRecalcGridRange(ticker) {
  const cur       = _ctPriceCache[ticker]?.cur;
  const gridCount = +document.getElementById(`ag-edit-gridcount-${ticker}`)?.value || 0;
  const pct       = +document.getElementById(`ag-edit-pct-${ticker}`)?.value || 0;
  const range     = _gridCalcRange(cur, gridCount, pct);
  const lowerEl   = document.getElementById(`ag-edit-lower-${ticker}`);
  const upperEl   = document.getElementById(`ag-edit-upper-${ticker}`);
  if (range && lowerEl && upperEl) {
    lowerEl.value = _krxFloorPrice(range.lower);
    upperEl.value = _krxCeilPrice(range.upper);
  }
}

async function agSaveGridEdit(ticker) {
  const job = (_agJobs || []).find(j => j.ticker === ticker && ['init','active','reinit'].includes(j.status));
  if (!job) return;

  const gridCountV = document.getElementById(`ag-edit-gridcount-${ticker}`)?.value;
  const gridCount  = gridCountV !== '' ? +gridCountV : null;
  const pctV    = document.getElementById(`ag-edit-pct-${ticker}`)?.value;
  const krwV    = document.getElementById(`ag-edit-krw-${ticker}`)?.value;
  const reinitV = document.getElementById(`ag-edit-reinit-${ticker}`)?.value;
  const reinit  = reinitV !== '' ? +reinitV : null;

  if (gridCount !== null && gridCount < 2) { alert('격자 개수는 2개 이상이어야 합니다'); return; }
  if (pctV !== '' && +pctV < 0.5) { alert('격자 간격은 0.5% 이상이어야 합니다'); return; }
  if (krwV !== '' && +krwV < 10000) { alert('격자당 금액은 1만원 이상이어야 합니다'); return; }
  if (reinit !== null && reinit > 0 && reinit < 5) { alert('이탈 자동재설정은 5분 이상이어야 합니다'); return; }

  // 하한/상한은 더 이상 직접 입력받지 않고, 저장 시점 현재가를 기준으로
  // 격자개수·간격%에서 항상 새로 계산 — 화면에 보이던 값과 어긋날 일이
  // 없게(2026-08-28 사용자 리포트: "상한가 하한가 편집해도 반영이 안 된다"
  // — 근본 원인으로 지목된 수동 하한/상한 입력 방식 자체를 없앰).
  const pct = pctV !== '' ? +pctV : (job.grid_pct || 1.5);
  const curPrice = _ctPriceCache[ticker]?.cur;
  const range = gridCount ? _gridCalcRange(curPrice, gridCount, pct) : null;
  if (gridCount && !range) { alert('현재가를 아직 불러오지 못했습니다. 잠시 후 다시 시도해주세요'); return; }

  // 하한은 내림, 상한은 올림 — 실제 KRX 호가단위에 맞춰서 요청 범위를
  // 좁히지 않고 딱 떨어지는 값으로 저장(common.js _krxFloorPrice/_krxCeilPrice,
  // 2026-08-28 사용자 리포트: "10원단위로 거래가 안 되는데 상한/하한이
  // 그렇게 계산됨").
  const lower = range ? _krxFloorPrice(range.lower) : 0;
  const upper = range ? _krxCeilPrice(range.upper) : 0;

  const patch = {};
  const rangeChanged = lower && upper && (lower !== +job.lower_price || upper !== +job.upper_price);
  if (lower && upper) {
    patch.lower_price = lower;
    patch.upper_price = upper;
    if (rangeChanged && ['active', 'init'].includes(job.status)) patch.status = 'reinit';
  }
  // 간격%·격자당 금액은 하한/상한과 달리 즉시 재초기화를 트리거하지 않음 —
  // job_stock_grid.py가 매 사이클 job에서 grid_pct/krw_per_grid를 그대로
  // 읽어 쓰므로 이미 걸린 주문은 그대로 두고 이후 체결부터 새 값이 적용됨
  // (코인 그리드와 동일한 방식, tab-cointrade.js ctSaveGridEdit 참고).
  if (pctV !== '') patch.grid_pct = +pctV;
  if (krwV !== '') patch.krw_per_grid = +krwV;
  if (reinitV !== '') patch.auto_reinit_minutes = (reinit >= 5) ? reinit : null;

  try {
    const r = await fetch(`/api/stock-grid?ticker=${encodeURIComponent(ticker)}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
    });
    const d = await r.json();
    if (r.ok && !d.error) {
      _agEditingTicker = null;
      await atLoadAll();
    } else {
      alert('저장 실패: ' + (d.error || ''));
    }
  } catch (e) {
    alert('오류: ' + e.message);
  }
}

// ── 중단 ──────────────────────────────────────────────────────
// stock-grid 잡은 id가 없어 ticker로 식별한다(agSaveGridEdit/PATCH와 동일
// 패턴) — 예전엔 job.id(=undefined)로 호출해서 서버가 못 찾고도 ok:true를
// 반환, 클릭해도 실제로는 중단이 전혀 안 되던 버그였음.
async function agStop(ticker) {
  if (!confirm('그리드를 중단하고 모든 미체결 주문을 취소하시겠습니까?')) return;
  const r = await fetch(`/api/stock-grid?ticker=${encodeURIComponent(ticker)}`, { method: 'DELETE' });
  if (r.ok) await atLoadAll();
}

// 이미 중단된(stopped) 잡을 목록에서 완전히 지움 — 서버가 stopped 잡에
// DELETE를 받으면 stopping 전환 대신 바로 물리삭제하므로(api/coin.js
// handleStockGridJobs) 같은 엔드포인트를 재사용(2026-08-26, "종료된 잡이
// 계속 쌓여서 삭제 필요" 요청 — 예전엔 stopped 잡엔 중단 버튼이 아예 없어서
// 지울 방법이 없었음).
async function agDelete(ticker) {
  if (!confirm('종료된 그리드 기록을 삭제하시겠습니까? (되돌릴 수 없습니다)')) return;
  const r = await fetch(`/api/stock-grid?ticker=${encodeURIComponent(ticker)}`, { method: 'DELETE' });
  if (r.ok) await atLoadAll();
}

// ── 렌더 ──────────────────────────────────────────────────────
function agRenderJobs() {
  const el = document.getElementById('ag-list');
  if (!el) return;
  const jobs = Array.isArray(_agJobs) ? _agJobs : [];
  const active  = jobs.filter(j => ['init','active','reinit','stopping'].includes(j.status));
  const stopped = jobs.filter(j => ['stopped'].includes(j.status)).slice(0, 3);

  if (!active.length && !stopped.length) {
    el.innerHTML = '<div style="color:var(--muted);font-size:13px;padding:8px 0">없음</div>';
    return;
  }

  const statusLabel = { init:'초기화중', active:'운영중', reinit:'재초기화중', stopping:'중단중', stopped:'중단됨' };
  const statusColor = { init:'var(--primary)', active:'var(--green)', reinit:'var(--orange)', stopping:'var(--red)', stopped:'var(--muted)' };

  const renderJob = (job) => {
    const grids = job.grids || [];
    const buyWaitGrids  = grids.filter(g=>g.state==='buy_waiting');
    const sellWaitGrids = grids.filter(g=>g.state==='sell_waiting');
    const buyCnt  = buyWaitGrids.length;
    const sellCnt = sellWaitGrids.length;
    const idleCnt = grids.filter(g=>g.state==='idle').length;
    const pnl = job.total_profit_krw || 0;
    const pnlColor = pnl >= 0 ? 'var(--green)' : 'var(--red)';
    const canStop = ['init','active','reinit'].includes(job.status);

    // 범위 이탈 중이면 이탈 시각·경과·자동재설정까지 남은 시간 표시.
    // canStop(=활성 상태) 잡만 대상 — 중단된 잡은 백엔드가 더 이상 이탈을
    // 재평가하지 않아 out_of_range_since가 몇 주 전 값으로 그대로 남아있을
    // 수 있음(실측: 빅텍 그리드가 2026-07-13 이탈 기록을 그대로 갖고 있었음)
    // — 그걸 그대로 보여주면 이미 안 도는 잡에 "이탈 중" 경고가 잘못 뜬다.
    const escInfo = canStop ? _gridEscapeInfo(job) : null;
    let escapeHtml = '';
    if (escInfo) {
      const curPrice = _ctPriceCache[job.ticker]?.cur;
      const dir = curPrice != null
        ? (curPrice < job.lower_price ? '하단 이탈 🔻' : curPrice > job.upper_price ? '상단 돌파 🔺' : '범위 이탈')
        : '범위 이탈';
      const remain = escInfo.autoMin ? escInfo.waitMin - escInfo.elapsedMin : null;
      const reinitText = escInfo.autoMin
        ? (remain > 0 ? `재설정까지 ${remain}분` : '재설정 대기중')
        : '자동재설정 미설정(수동)';
      escapeHtml = `<div style="font-size:11px;color:#ef4444;font-weight:600;margin-top:4px">
        ⚠️ ${dir} — ${escInfo.timeLabel}부터 · ${escInfo.elapsedMin}분 경과 · ${reinitText}
      </div>`;
    }

    // 이탈 자동재설정 이력 — 최근 1건만 보여주고 나머지는 접어서 표시
    // (2026-08-26 최근 3건 요약 → 2026-08-30 재초기화가 짧은 간격으로 여러 번
    // 겹치면 한 줄에 다 나열돼 산만하다는 사용자 피드백으로 축소). 전체
    // 이력은 job.reinit_history에 최근 20건까지 쌓임.
    const reinitHist   = job.reinit_history || [];
    const reinitLatest = reinitHist[reinitHist.length - 1];
    const reinitOlder  = reinitHist.slice(0, -1).reverse();
    const reinitHtml = reinitLatest ? `<div style="font-size:10px;color:var(--muted);margin-top:4px">
        <div style="display:flex;align-items:center;gap:4px">
          <span>🔄 재설정</span>
          ${reinitOlder.length ? `<button onclick="agToggleReinitHist('${job.ticker}')" id="ag-reinit-toggle-${job.ticker}"
              data-label="이전 ${reinitOlder.length}건 ▾"
              style="background:none;border:none;color:var(--muted);font-size:10px;text-decoration:underline;cursor:pointer;padding:0">이전 ${reinitOlder.length}건 ▾</button>` : ''}
        </div>
        ${formatReinitRow(reinitLatest)}
        ${reinitOlder.length ? `<div id="ag-reinit-hist-${job.ticker}" style="display:none;margin-top:2px">
            ${reinitOlder.map(h => formatReinitRow(h)).join('')}
          </div>` : ''}
      </div>` : '';

    return `<div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:12px 14px;margin-bottom:8px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <div>
          <span style="font-weight:700;font-size:13px">${job.name || job.ticker}</span>
          <span style="font-size:11px;color:var(--muted);margin-left:6px">${job.ticker}</span>
          <span style="font-size:11px;color:${statusColor[job.status]};margin-left:6px;font-weight:600">${statusLabel[job.status]||job.status}${job.buy_paused ? ' · 잔액부족 매수중지' : ''}</span>
          ${job.status !== 'stopped' ? `<span id="ag-grid-curprice-${job.ticker}" style="color:#8b5cf6;font-size:11px;font-weight:700;margin-left:8px">${_ctPriceCache[job.ticker]?.priceText ? `현재가 ${_ctPriceCache[job.ticker].priceText}` : '현재가 조회중...'}</span>` : ''}
          ${job.status !== 'stopped' && _ctPriceCache[job.ticker]?.day ? `<div style="font-size:11px;margin-top:2px;color:var(--muted)">금일 최고 <b style="color:#ef4444">${_ctPriceCache[job.ticker].day.high.toLocaleString()}원</b> · 최저 <b style="color:#3b82f6">${_ctPriceCache[job.ticker].day.low.toLocaleString()}원</b></div>` : ''}
        </div>
        <div style="display:flex;gap:6px">
          ${canStop ? `<button onclick="agToggleGridEdit('${job.ticker}')" style="padding:3px 10px;border:1px solid var(--border);border-radius:6px;background:none;font-size:11px;color:var(--muted);cursor:pointer">${_agEditingTicker === job.ticker ? '닫기' : '편집'}</button>` : ''}
          ${canStop ? `<button onclick="agStop('${job.ticker}')" style="padding:3px 10px;background:none;border:1px solid var(--red);border-radius:6px;font-size:11px;color:var(--red);cursor:pointer">중단</button>` : ''}
          ${job.status === 'stopped' ? `<button onclick="agDelete('${job.ticker}')" style="padding:3px 10px;background:none;border:1px solid var(--border);border-radius:6px;font-size:11px;color:var(--muted);cursor:pointer">삭제</button>` : ''}
        </div>
      </div>
      ${escapeHtml}
      ${reinitHtml}
      <div style="font-size:11px;color:var(--muted);display:flex;gap:12px;flex-wrap:wrap">
        <span>범위 ${(job.lower_price||0).toLocaleString()}~${(job.upper_price||0).toLocaleString()}원</span>
        <span>간격 ${job.grid_pct||1.5}%</span>
        <span>격자당 ${(job.krw_per_grid||0).toLocaleString()}원</span>
        <span style="color:var(--primary)">이탈재설정 ${job.auto_reinit_minutes || GRID_STOP_LOSS_DEFAULT_WAIT_MIN}분${job.auto_reinit_minutes ? '' : '(기본)'}</span>
      </div>
      ${_agEditingTicker === job.ticker ? `
      <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border)">
        <div style="display:grid;grid-template-columns:1fr 1fr 1fr 1fr 1fr 1fr;gap:8px;margin-bottom:8px">
          <div>
            <div style="font-size:10px;color:var(--muted);margin-bottom:3px">격자 개수</div>
            <input id="ag-edit-gridcount-${job.ticker}" type="number" min="2" step="1"
              value="${(job.grids || []).length || ''}" oninput="_agRecalcGridRange('${job.ticker}')"
              style="width:100%;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text);font-size:12px;box-sizing:border-box">
          </div>
          <div>
            <div style="font-size:10px;color:var(--muted);margin-bottom:3px">간격 (%)</div>
            <input id="ag-edit-pct-${job.ticker}" type="number" step="0.1" value="${job.grid_pct || 1.5}"
              oninput="_agRecalcGridRange('${job.ticker}')"
              style="width:100%;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text);font-size:12px;box-sizing:border-box">
          </div>
          <div>
            <div style="font-size:10px;color:var(--muted);margin-bottom:3px">하한가 (자동)</div>
            <input id="ag-edit-lower-${job.ticker}" type="number" value="${job.lower_price}" readonly
              style="width:100%;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--secondary);color:var(--muted);font-size:12px;box-sizing:border-box">
          </div>
          <div>
            <div style="font-size:10px;color:var(--muted);margin-bottom:3px">상한가 (자동)</div>
            <input id="ag-edit-upper-${job.ticker}" type="number" value="${job.upper_price}" readonly
              style="width:100%;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--secondary);color:var(--muted);font-size:12px;box-sizing:border-box">
          </div>
          <div>
            <div style="font-size:10px;color:var(--muted);margin-bottom:3px">격자당 (원)</div>
            <input id="ag-edit-krw-${job.ticker}" type="number" step="10000" value="${job.krw_per_grid || 0}"
              style="width:100%;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text);font-size:12px;box-sizing:border-box">
          </div>
          <div>
            <div style="font-size:10px;color:var(--muted);margin-bottom:3px">이탈재설정 (분)</div>
            <input id="ag-edit-reinit-${job.ticker}" type="number" min="5" placeholder="미설정"
              value="${job.auto_reinit_minutes || ''}"
              style="width:100%;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text);font-size:12px;box-sizing:border-box">
          </div>
        </div>
        <div style="font-size:10px;color:var(--muted);margin-bottom:8px">* 하한가·상한가는 격자개수·간격%와 현재가를 기준으로 자동 계산됩니다(현재가를 가운데 두고 위/아래로 절반씩 배치). 범위 변경 시 기존 주문 전부 취소 후 재초기화됩니다 — 간격/격자당 금액만 바꿀 땐 이미 걸린 주문엔 영향 없이 다음 체결부터 적용됩니다.</div>
        <div style="display:flex;gap:8px">
          <button onclick="agSaveGridEdit('${job.ticker}')"
            style="flex:1;padding:6px;background:var(--primary);color:#fff;border:none;border-radius:6px;font-size:12px;font-weight:600;cursor:pointer">저장</button>
          <button onclick="agToggleGridEdit('${job.ticker}')"
            style="padding:6px 14px;background:none;border:1px solid var(--border);border-radius:6px;font-size:12px;color:var(--muted);cursor:pointer">취소</button>
        </div>
      </div>` : ''}
      ${grids.length ? `<div style="font-size:11px;color:var(--text);margin-top:6px;display:flex;gap:12px;flex-wrap:wrap">
        <span style="color:var(--primary)">매수대기 ${buyCnt}개</span>
        <span style="color:var(--state-sell)">매도대기 ${sellCnt}개</span>
        <span style="color:var(--muted)">대기 ${idleCnt}개</span>
        <span style="color:${pnlColor};font-weight:600">누적수익 ${pnl>=0?'+':''}${Math.round(pnl).toLocaleString()}원 (${job.trade_count||0}회)</span>
      </div>${canStop ? `<div id="ag-grid-chart-${job.ticker}" style="margin-top:8px"></div>` : ''}` : ''}
    </div>`;
  };

  // 2026-08-31 — 이 함수가 30초 폴링마다(atLoadAll → agRenderJobs) 리스트
  // 전체를 innerHTML로 통째로 새로 그리는데, 그 순간 차트 캔버스도 같이
  // 사라지고 빈 플레이스홀더 div로 교체됨. renderGridChart 자체는 "새 캔들
  // fetch가 끝난 뒤에만 기존 차트를 지우고 새로 그리는" 방식이라 깜빡임이
  // 없게 설계돼 있었는데, 그 앞단인 여기서 이미 차트를 지워버려서 매 폴링마다
  // "리스트 재생성 순간 ~ renderGridChart의 캔들 fetch 완료" 사이(사용자
  // 리포트로는 특히 KIS 응답이 느릴 때) 차트가 통째로 빈 화면이 됨(실측 —
  // 캔버스에 아무 픽셀도 없는 완전 공백 스크린샷으로 확인). 교체 직전에
  // "이미 차트가 그려져 있는" 컨테이너를 보관해뒀다가, 새 리스트 HTML에 생긴
  // 같은 id의 빈 플레이스홀더를 그 기존 차트 DOM으로 되돌려놔서 폴링 중에도
  // 이전 캔들이 계속 보이게 하고, renderGridChart가 새 데이터로 교체할 때만
  // (자체적으로 깜빡임 없이) 바뀌게 한다.
  const _savedCharts = {};
  el.querySelectorAll('[id^="ag-grid-chart-"]').forEach(d => {
    if (d.querySelector('.grid-chart-inner')) _savedCharts[d.id] = d;
  });

  el.innerHTML = active.map(renderJob).join('') +
    (stopped.length ? `<div style="font-size:12px;color:var(--muted);margin-top:4px">종료된 잡</div>${stopped.map(renderJob).join('')}` : '');

  for (const id in _savedCharts) {
    const fresh = document.getElementById(id);
    if (fresh) fresh.replaceWith(_savedCharts[id]);
  }

  // 차트는 DOM에 컨테이너가 붙은 다음에만 그릴 수 있어 별도 루프로 처리
  // (fire-and-forget) — 중단된 잡은 제외(불필요한 KIS 분봉 호출 방지).
  for (const job of active) {
    renderGridChart(`ag-grid-chart-${job.ticker}`, job, _ctPriceCache[job.ticker]?.cur, 'qty', job.ticker, false);
  }
}


// ── 자동 주식매매 일별 손익 현황 ──────────────────────────────────

function atCalcDayProfit(dateStr) {
  const BUY_FEE  = 0.00015;  // 매수 수수료 0.015%
  const SELL_FEE = 0.00195;  // 매도 수수료 0.015% + 증권거래세 0.18%

  // 2026-12-26 — KIS 실제 체결(job_balance.py의 analyze_day)로 만든 체결쌍이 있으면 그걸 쓴다.
  // 아래 장부 기반 계산(매도잡/그리드 trade_history/스캘핑)은 "미체결에서 사라짐 = 체결" 오판으로
  // 가짜 수익이 쌓여 있어(12/23 장부 +17,848원 vs 실제 +823원), 체결쌍이 없는 옛 날짜에만 폴백.
  // 행: [종목코드, 종목명, 수량, 매수가, 매도가, 매수시각, 매도시각, 손익]
  const _pairs = (typeof _atAccount !== 'undefined' && _atAccount && _atAccount.day_detail_history)
    ? _atAccount.day_detail_history[dateStr] : null;
  if (Array.isArray(_pairs)) {
    const items = _pairs.map(r => ({
      name: r[1] || r[0], ticker: r[0], qty: r[2], buyPrice: r[3], sellPrice: r[4],
      profit: r[7], time: r[6] || '', buyTime: r[5] || null, source: 'exec',
    }));
    return { date: dateStr, sells: items, netProfit: items.reduce((s, o) => s + (o.profit ?? 0), 0), source: 'exec' };
  }

  // 매도잡: sell_price는 실제 체결가, buy_price는 잡 등록 시 평단 → 정확한 실현손익
  const sells = (_atJobs || []).filter(j =>
    j.status === 'done' && (j.executed_at || '').startsWith(dateStr)
  ).map(j => {
    const sellPrice = j.sell_price || j.exec_price || j.target_price || 0;
    const buyPrice  = j.buy_price  || 0;
    const qty       = j.qty        || 0;
    const sellNet   = sellPrice * qty * (1 - SELL_FEE);
    const buyCost   = buyPrice  * qty * (1 + BUY_FEE);
    return { name: j.name || j.ticker, ticker: j.ticker, qty, buyPrice, sellPrice,
      profit: buyPrice > 0 ? Math.round(sellNet - buyCost) : null,
      time: (j.executed_at || '').slice(11, 16), buyTime: null };
  });

  // 주식 그리드 당일 체결 내역 (trade_history 배열)
  const gridSells = (Array.isArray(_agJobs) ? _agJobs : []).flatMap(job => {
    const hist = Array.isArray(job.trade_history) ? job.trade_history : [];
    return hist
      .filter(h => h.date === dateStr)
      .map(h => ({
        name:      job.name || job.ticker,
        ticker:    job.ticker,
        qty:       h.qty,
        buyPrice:  h.buy_price,
        sellPrice: h.sell_price,
        profit:    h.buy_price ? Math.round(h.profit) : null,
        time:      (h.time || '').slice(0, 5),
        buyTime:   (h.buy_time || '').slice(0, 5) || null,
        source:    'grid',
      }));
  });

  // 초단타(스캘핑) 당일 체결 내역 (trade_log 배열)
  const scalpSells = (Array.isArray(_asJobs) ? _asJobs : []).flatMap(job => {
    const log = Array.isArray(job.trade_log) ? job.trade_log : [];
    return log
      .filter(t => t.date === dateStr)
      .map(t => ({
        name:      job.name || job.ticker,
        ticker:    job.ticker,
        qty:       t.qty,
        buyPrice:  t.buy_price,
        sellPrice: t.sell_price,
        profit:    t.buy_price ? Math.round(t.pnl) : null,
        time:      (t.time || '').slice(0, 5),
        buyTime:   null,
        source:    'scalp',
      }));
  });

  const items = [...sells, ...gridSells, ...scalpSells].sort((a, b) => a.time.localeCompare(b.time));
  return {
    date:      dateStr,
    sells:     items,
    netProfit: items.reduce((s, o) => s + (o.profit ?? 0), 0),
  };
}

function atRenderDailyCard(data, idx) {
  const card = document.getElementById(`at-day-card-${idx}`);
  if (!card) return;

  // KIS 실제 체결 기준 당일손익(job_balance가 날짜별로 기록, 2026-12-26~). 그리드 장부는
  // 체결 오판으로 틀릴 수 있어 이 값이 있으면 함께 보여준다.
  const _real = (typeof _atAccount !== 'undefined' && _atAccount && _atAccount.day_pnl_history && data)
    ? _atAccount.day_pnl_history[data.date] : undefined;
  const _realHtml = (typeof _real === 'number')
    ? `<div style="margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);display:flex;justify-content:space-between;align-items:center;font-size:11px">
         <span style="color:var(--muted)">당일손익 (KIS 체결 기준, 보유 평가 포함)</span>
         <b style="color:${_real > 0 ? '#22c55e' : _real < 0 ? '#ef4444' : 'var(--muted)'}">${_real >= 0 ? '+' : ''}${Math.round(_real).toLocaleString()}원</b>
       </div>` : '';

  if (!data || !data.sells.length) {
    card.innerHTML = '<div style="color:var(--muted);font-size:12px;padding:4px 0">체결 없음</div>' + _realHtml;
    return;
  }
  const net    = data.netProfit;
  const netCls = net > 0 ? '#22c55e' : net < 0 ? '#ef4444' : 'var(--muted)';
  const netStr = (net >= 0 ? '+' : '') + net.toLocaleString() + '원';
  const cnt    = data.sells.length;

  card.innerHTML = `
    <div style="display:grid;grid-template-columns:repeat(2,1fr);gap:8px">
      <div style="text-align:center">
        <div style="font-size:9px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">${data.source === 'exec' ? '실현손익' : (_real !== undefined ? '순수익 (장부)' : '순수익')}</div>
        <div style="font-size:17px;font-weight:800;color:${netCls}">${netStr}</div>
      </div>
      <div style="text-align:center">
        <div style="font-size:9px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">매도 체결</div>
        <div style="font-size:17px;font-weight:800;color:var(--text)">${cnt}건</div>
      </div>
    </div>
    ${_realHtml}
    <div id="at-day-detail-${idx}" style="display:none;margin-top:10px">
      <div style="overflow-x:auto;border-radius:8px;border:1px solid var(--border)">
        <table style="width:100%;border-collapse:collapse;font-size:11px">
          <thead><tr style="background:var(--surface)">
            <th style="padding:5px 8px;text-align:left;color:var(--muted);font-size:10px;font-weight:700">구분</th>
            <th style="padding:5px 8px;text-align:left;color:var(--muted);font-size:10px;font-weight:700">시각</th>
            <th style="padding:5px 8px;text-align:left;color:var(--muted);font-size:10px;font-weight:700">종목</th>
            <th style="padding:5px 8px;text-align:right;color:var(--muted);font-size:10px;font-weight:700">수량</th>
            <th style="padding:5px 8px;text-align:right;color:var(--muted);font-size:10px;font-weight:700">단가</th>
            <th style="padding:5px 8px;text-align:right;color:var(--muted);font-size:10px;font-weight:700">손익</th>
          </tr></thead>
          <tbody>
            ${data.sells.map(o => {
              const p = o.profit;
              const hasProfit = p !== null && p !== undefined;
              const pRounded  = hasProfit ? Math.round(p) : null;
              const pCls      = !hasProfit ? 'var(--muted)' : pRounded > 0 ? '#22c55e' : pRounded < 0 ? '#ef4444' : 'var(--muted)';
              const pStr      = hasProfit ? `${pRounded >= 0 ? '+' : ''}${pRounded.toLocaleString()}원` : '<span style="font-size:10px">매수가 미기록</span>';
              const isGrid    = o.source === 'grid';
              const isLoss    = hasProfit && pRounded < 0 && o.source !== 'exec';
              const sellLabel = isLoss ? '손절' : '매도';
              const sellColor = isLoss ? '#ef4444' : (isGrid ? '#3b82f6' : '#22c55e');
              const buyPriceStr = o.buyPrice ? `${o.buyPrice.toLocaleString()}원` : '—';
              const qty = typeof o.qty === 'number'
                ? (Number.isInteger(o.qty) ? o.qty.toLocaleString() : o.qty.toLocaleString(undefined, {maximumFractionDigits:6}))
                : o.qty;
              return `<tr style="border-top:1px solid var(--border)">
                  <td style="padding:5px 8px;color:#f59e0b;font-weight:700">매수</td>
                  <td style="padding:5px 8px;color:var(--muted);font-variant-numeric:tabular-nums">${o.buyTime || '—'}</td>
                  <td style="padding:5px 8px;color:var(--text)">${o.name}</td>
                  <td style="padding:5px 8px;text-align:right;color:var(--text);font-variant-numeric:tabular-nums">${qty}</td>
                  <td style="padding:5px 8px;text-align:right;color:var(--muted);font-variant-numeric:tabular-nums">${buyPriceStr}</td>
                  <td style="padding:5px 8px;text-align:right;color:var(--muted)">—</td>
                </tr>
                <tr>
                  <td style="padding:5px 8px;color:${sellColor};font-weight:700">${sellLabel}</td>
                  <td style="padding:5px 8px;color:var(--muted);font-variant-numeric:tabular-nums">${o.time}</td>
                  <td style="padding:5px 8px;color:var(--text)">${o.name}</td>
                  <td style="padding:5px 8px;text-align:right;color:var(--text);font-variant-numeric:tabular-nums">${qty}</td>
                  <td style="padding:5px 8px;text-align:right;color:var(--text);font-variant-numeric:tabular-nums">${(o.sellPrice||0).toLocaleString()}원</td>
                  <td style="padding:5px 8px;text-align:right;font-weight:700;color:${pCls}">${pStr}</td>
                </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>
    </div>
    <button onclick="atToggleDayDetail(${idx})" id="at-day-toggle-${idx}"
      style="margin-top:8px;background:none;border:none;color:var(--muted);font-size:11px;cursor:pointer;padding:0">▼ 상세 보기</button>
  `;
}

function agToggleReinitHist(ticker) {
  const el  = document.getElementById(`ag-reinit-hist-${ticker}`);
  const btn = document.getElementById(`ag-reinit-toggle-${ticker}`);
  if (!el) return;
  const open = el.style.display === 'none';
  el.style.display = open ? 'block' : 'none';
  if (btn) btn.textContent = open ? '접기 ▲' : (btn.dataset.label || '이전 기록 ▾');
}

function atToggleDayDetail(idx) {
  const el  = document.getElementById(`at-day-detail-${idx}`);
  const btn = document.getElementById(`at-day-toggle-${idx}`);
  if (!el) return;
  const open = el.style.display === 'none';
  el.style.display = open ? 'block' : 'none';
  if (btn) btn.textContent = open ? '▲ 접기' : '▼ 상세 보기';
}

function atLoadToday() {
  const kstNow  = new Date(Date.now() + 9 * 3600 * 1000);
  const todayStr = kstNow.toISOString().slice(0, 10);
  const DOW = ['일', '월', '화', '수', '목', '금', '토'];

  // 장이 열린 날(주말·공휴일)만 최근 3거래일을 모은다 — 예전엔 달력상
  // 최근 3일(오늘/어제/그제)을 그대로 썼는데, 주말이 끼면 애초에 거래 자체가
  // 없는 날에 "체결 없음" 카드만 뜨는 문제가 있었음(2026-08-30 사용자 요청).
  // isHoliday()는 tab-dashboard.js의 KR_HOLIDAYS 기준 전역 함수(공휴일+주말).
  const dates = [];
  const cursor = new Date(kstNow);
  while (dates.length < 3) {
    const key = cursor.toISOString().slice(0, 10);
    if (typeof isHoliday !== 'function' || !isHoliday(key)) dates.push(key);
    cursor.setDate(cursor.getDate() - 1);
  }

  // 상대 표현("어제"/"그제")은 주말을 건너뛰면 실제 날짜와 어긋나므로
  // (예: 월요일 기준 직전 거래일은 "어제"가 아니라 지난 금요일) 요일을
  // 붙인 날짜로 표시 — 오늘만 예외적으로 "오늘" 라벨 유지.
  const labels = dates.map(d => {
    const dt = new Date(d + 'T00:00:00');
    const md = `${String(dt.getMonth() + 1).padStart(2, '0')}/${String(dt.getDate()).padStart(2, '0')}`;
    return d === todayStr ? `오늘 (${md})` : `${md} (${DOW[dt.getDay()]})`;
  });

  const wrap = document.getElementById('at-daily-wrap');
  if (!wrap) return;
  wrap.innerHTML = dates.map((_, i) => `
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px 16px">
      <div style="font-size:10px;font-weight:700;color:var(--muted);margin-bottom:10px;display:flex;justify-content:space-between;align-items:center">
        <span style="text-transform:uppercase;letter-spacing:.06em">${labels[i]}</span>
      </div>
      <div id="at-day-card-${i}"></div>
    </div>
  `).join('');

  dates.forEach((date, i) => {
    const dayData = atCalcDayProfit(date);
    atRenderDailyCard(dayData, i);
  });
}
