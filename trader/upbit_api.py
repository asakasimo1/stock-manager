"""
Upbit API 모듈 — Upbit Open API 연동

기능:
  - JWT 인증 토큰 생성
  - 현재가 조회 (공개 API, 인증 불필요)
  - 잔고 조회
  - 매수 / 매도 주문
  - 주문 상태 조회

사용 전 .env 파일에 아래 값 설정:
  UPBIT_ACCESS_KEY, UPBIT_SECRET_KEY

코인 마켓 코드 예시:
  KRW-BTC (비트코인), KRW-ETH (이더리움), KRW-XRP (리플), KRW-SOL (솔라나)

참고: https://docs.upbit.com/
"""

import os, uuid, hashlib, time, logging
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode, unquote

import jwt
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

ACCESS_KEY = os.getenv("UPBIT_ACCESS_KEY", "")
SECRET_KEY = os.getenv("UPBIT_SECRET_KEY", "")

BASE_URL = "https://api.upbit.com/v1"

# 코인 이름 매핑 (ticker → 한글명)
COIN_NAMES = {
    "KRW-BTC":  "비트코인",
    "KRW-ETH":  "이더리움",
    "KRW-XRP":  "리플",
    "KRW-SOL":  "솔라나",
    "KRW-USDT": "테더",
    "KRW-DOGE": "도지코인",
    "KRW-ADA":  "에이다",
    "KRW-AVAX": "아발란체",
    "KRW-DOT":  "폴카닷",
    "KRW-LINK": "체인링크",
    "KRW-ATOM": "코스모스",
    "KRW-MATIC":"폴리곤",
    "KRW-TRX":  "트론",
    "KRW-SHIB": "시바이누",
    "KRW-LTC":  "라이트코인",
    "KRW-BCH":  "비트코인캐시",
    "KRW-ETC":  "이더리움클래식",
    "KRW-NEAR": "니어프로토콜",
    "KRW-AAVE": "에이브",
    "KRW-UNI":  "유니스왑",
    "KRW-SAND": "샌드박스",
    "KRW-SUI":  "수이",
    "KRW-HBAR": "헤데라",
    "KRW-ARB":  "아비트럼",
    "KRW-OP":   "옵티미즘",
    "KRW-XLM":  "스텔라루멘",
    "KRW-ALGO": "알고랜드",
    "KRW-FLOW": "플로우",
    "KRW-MANA": "디센트럴랜드",
    "KRW-CHZ":  "칠리즈",
    "KRW-KLAY": "클레이튼",
    "KRW-FIL":  "파일코인",
    "KRW-ICP":  "인터넷컴퓨터",
    "KRW-SEI":  "세이",
}

BUY_FEE  = 0.0005   # 0.05% (업비트 기본 수수료)
SELL_FEE = 0.0005   # 0.05%

# 업비트 KRW 마켓 호가단위 (가격 범위 → 단위)
_PRICE_UNITS = [
    (2_000_000, 1000),
    (1_000_000,  500),
    (  500_000,  100),
    (  100_000,   50),
    (   10_000,   10),
    (    1_000,    1),
    (      100,    1),
    (       10,  0.1),
    (        1, 0.01),
    (        0, 0.001),
]

def price_unit(price: float) -> float:
    """업비트 호가단위 반환"""
    for threshold, unit in _PRICE_UNITS:
        if price >= threshold:
            return unit
    return 0.001

def round_ask_price(price: float) -> float:
    """매도 지정가: 호가단위로 올림 (최소 수익 보장)"""
    import math
    unit = price_unit(price)
    return math.ceil(price / unit) * unit

def round_bid_price(price: float) -> float:
    """매수 지정가: 호가단위로 내림"""
    import math
    unit = price_unit(price)
    return math.floor(price / unit) * unit

_KST = timezone(timedelta(hours=9))

# ─────────────────────────────────────────
# 공유 HTTP 세션
# ─────────────────────────────────────────
_session = requests.Session()
_retry = Retry(total=3, backoff_factor=0.3, status_forcelist=(500, 502, 503, 504))
_session.mount("https://", HTTPAdapter(max_retries=_retry, pool_connections=4, pool_maxsize=10))


# ─────────────────────────────────────────
# JWT 인증 헤더 생성
# ─────────────────────────────────────────
def _auth_header(query_params: dict = None) -> dict:
    """Upbit API 인증 헤더 생성"""
    payload = {
        "access_key": ACCESS_KEY,
        "nonce": str(uuid.uuid4()),
    }
    if query_params:
        query_string = urlencode(query_params).encode()
        m = hashlib.sha512()
        m.update(query_string)
        payload["query_hash"] = m.hexdigest()
        payload["query_hash_alg"] = "SHA512"

    token = jwt.encode(payload, SECRET_KEY, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


# ─────────────────────────────────────────
# 전체 마켓 목록 (초단타 자동 종목 발굴용)
# ─────────────────────────────────────────
_all_krw_markets_cache: dict = {"markets": [], "at": 0.0}
_ALL_MARKETS_TTL = 6 * 3600  # 상장 목록은 자주 안 바뀜 — 6시간 캐시


def get_all_krw_markets() -> list:
    """업비트 KRW 마켓 전체 티커 목록 (예: ['KRW-BTC', 'KRW-ETH', ...])"""
    now = time.time()
    if _all_krw_markets_cache["markets"] and now - _all_krw_markets_cache["at"] < _ALL_MARKETS_TTL:
        return _all_krw_markets_cache["markets"]

    r = _session.get(f"{BASE_URL}/market/all", params={"isDetails": "false"}, timeout=10)
    if not r.ok:
        logger.error("전체 마켓 조회 실패: HTTP %s", r.status_code)
        return _all_krw_markets_cache["markets"]  # 실패 시 이전 캐시라도 반환

    markets = [d["market"] for d in r.json() if d.get("market", "").startswith("KRW-")]
    _all_krw_markets_cache["markets"] = markets
    _all_krw_markets_cache["at"] = now
    logger.info("전체 KRW 마켓 %d개 조회", len(markets))
    return markets


# ─────────────────────────────────────────
# 현재가 조회 (공개 API)
# ─────────────────────────────────────────
def get_price(market: str) -> dict:
    """단일 코인 현재가 조회
    Returns: {'price': float, 'chg_pct': float, 'volume': float}
    """
    t0 = time.monotonic()
    r = _session.get(f"{BASE_URL}/ticker", params={"markets": market}, timeout=5)
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  GET  ticker %-20s %5.0fms  HTTP%s", market, ms, r.status_code)
    if not r.ok:
        raise RuntimeError(f"현재가 조회 실패 {market}: HTTP {r.status_code}")
    data = r.json()
    if not data:
        raise RuntimeError(f"현재가 조회 결과 없음: {market}")
    d = data[0]
    return {
        "price":   d["trade_price"],
        "chg_pct": round(d["signed_change_rate"] * 100, 2),
        "volume":  d["acc_trade_volume_24h"],
        "high":    d["high_price"],
        "low":     d["low_price"],
    }


def get_spread_pct(markets: list) -> dict:
    """복수 코인 매수/매도 1호가 스프레드(%) 일괄 조회 — 슬리피지 우려 종목 배제용.
    Returns: {'KRW-BTC': 0.05, ...}  (스프레드% = (매도1호가-매수1호가)/중간가*100)
    실패하거나 호가가 비어있는 마켓은 결과 dict에서 제외(호출부에서 None 취급하도록)."""
    if not markets:
        return {}
    t0 = time.monotonic()
    r = _session.get(f"{BASE_URL}/orderbook", params={"markets": ",".join(markets)}, timeout=10)
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  GET  orderbook %-30s %5.0fms  HTTP%s", markets, ms, r.status_code)
    if not r.ok:
        raise RuntimeError(f"호가 일괄 조회 실패: HTTP {r.status_code}")
    result = {}
    for d in r.json():
        units = d.get("orderbook_units") or []
        if not units:
            continue
        bid, ask = units[0].get("bid_price", 0), units[0].get("ask_price", 0)
        if bid <= 0 or ask <= 0:
            continue
        mid = (bid + ask) / 2
        result[d["market"]] = round((ask - bid) / mid * 100, 4)
    return result


def get_prices(markets: list) -> dict:
    """복수 코인 현재가 일괄 조회
    Returns: {'KRW-BTC': {'price': ..., 'chg_pct': ...}, ...}
    """
    if not markets:
        return {}
    t0 = time.monotonic()
    r = _session.get(f"{BASE_URL}/ticker", params={"markets": ",".join(markets)}, timeout=10)
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  GET  tickers %-30s %5.0fms  HTTP%s", markets, ms, r.status_code)
    if not r.ok:
        raise RuntimeError(f"현재가 일괄 조회 실패: HTTP {r.status_code}")
    result = {}
    for d in r.json():
        result[d["market"]] = {
            "price":   d["trade_price"],
            "chg_pct": round(d["signed_change_rate"] * 100, 2),
            "volume":  d["acc_trade_volume_24h"],
        }
    return result


# ─────────────────────────────────────────
# 잔고 조회
# ─────────────────────────────────────────
def get_balance() -> dict:
    """계좌 잔고 조회
    Returns: {
      'krw': float,                     # 보유 원화
      'holdings': [{
        'ticker': 'KRW-BTC',
        'symbol': 'BTC',
        'name': '비트코인',
        'qty': float,
        'avg_price': float,
        'cur_price': float,
        'eval_amount': float,
        'pnl': float,
        'pnl_pct': float,
      }]
    }
    """
    t0 = time.monotonic()
    r = _session.get(f"{BASE_URL}/accounts", headers=_auth_header(), timeout=10)
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  GET  accounts %5.0fms  HTTP%s", ms, r.status_code)
    if not r.ok:
        raise RuntimeError(f"잔고 조회 실패: HTTP {r.status_code} {r.text[:200]}")

    accounts = r.json()
    krw       = 0.0
    krw_avail = 0.0   # 주문 가능 KRW (locked 제외)
    coin_accs = []

    for acc in accounts:
        currency = acc["currency"]
        balance  = float(acc["balance"])
        locked   = float(acc.get("locked", 0))
        qty      = balance + locked  # 미체결 주문 잠금 수량 포함

        if currency == "KRW":
            krw       = balance + locked  # KRW 총액 (표시용)
            krw_avail = balance           # 실제 주문 가능 금액
            continue

        if qty <= 0:
            continue

        coin_accs.append({
            "currency": currency,
            "qty":      qty,
            "avg_buy":  float(acc["avg_buy_price"]),
        })

    # 현재가 일괄 조회 (개별 호출 → 429 방지)
    tickers   = [f"KRW-{a['currency']}" for a in coin_accs]
    prices    = {}
    if tickers:
        try:
            markets_str = ",".join(tickers)
            t1 = time.monotonic()
            rp = _session.get(f"{BASE_URL}/ticker", params={"markets": markets_str}, timeout=10)
            ms2 = (time.monotonic() - t1) * 1000
            logger.info("⏱  GET  tickers %s %5.0fms  HTTP%s", tickers, ms2, rp.status_code)
            if rp.ok:
                for item in rp.json():
                    prices[item["market"]] = item["trade_price"]
        except Exception:
            pass

    holdings = []
    for a in coin_accs:
        ticker  = f"KRW-{a['currency']}"
        qty     = a["qty"]
        avg_buy = a["avg_buy"]
        cur_price   = prices.get(ticker, avg_buy)
        eval_amount = qty * cur_price
        # pnl/pnl_pct는 매수+매도 수수료를 모두 포함한 순손익 기준으로 계산
        # (eval_amount 자체는 순수 평가금액 표시용이라 수수료 미반영 그대로 둠)
        cost        = qty * avg_buy * (1 + BUY_FEE)
        net_eval    = eval_amount * (1 - SELL_FEE)
        pnl         = net_eval - cost
        pnl_pct     = (pnl / cost * 100) if cost > 0 else 0.0

        holdings.append({
            "ticker":      ticker,
            "symbol":      a["currency"],
            "name":        COIN_NAMES.get(ticker, a["currency"]),
            "qty":         qty,
            "avg_price":   avg_buy,
            "cur_price":   cur_price,
            "eval_amount": eval_amount,
            "pnl":         pnl,
            "pnl_pct":     round(pnl_pct, 2),
        })

    from datetime import datetime, timezone, timedelta
    updated_at = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")
    return {"krw": krw, "krw_avail": krw_avail, "holdings": holdings, "updated_at": updated_at}


def get_currency_balance(currency: str) -> float:
    """단일 코인의 주문 가능(locked 제외) 잔고. 매도 직전 실제 보유량으로 주문 수량을
    한 번 더 클램프하기 위한 용도 — 체결수량 추정치가 실제와 어긋나 insufficient_funds_ask로
    매도가 영구히 막히는 사고를 방지한다."""
    t0 = time.monotonic()
    r = _session.get(f"{BASE_URL}/accounts", headers=_auth_header(), timeout=10)
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  GET  accounts(%s) %5.0fms  HTTP%s", currency, ms, r.status_code)
    if not r.ok:
        raise RuntimeError(f"잔고 조회 실패: HTTP {r.status_code} {r.text[:200]}")
    for acc in r.json():
        if acc["currency"] == currency:
            return float(acc["balance"])
    return 0.0


# ─────────────────────────────────────────
# 주문 실행
# ─────────────────────────────────────────
def place_order(
    market: str,
    side: str,           # "bid" (매수) | "ask" (매도)
    ord_type: str,       # "price" (시장가매수) | "market" (시장가매도) | "limit" (지정가)
    volume: float = None,   # 코인 수량 (매도/지정가 매수 시 필요)
    price: float = None,    # KRW 금액 (시장가 매수) 또는 지정가 단가
) -> dict:
    """주문 실행

    시장가 매수: side='bid', ord_type='price', price=KRW금액
    시장가 매도: side='ask', ord_type='market', volume=코인수량
    지정가 매수: side='bid', ord_type='limit', price=단가, volume=코인수량
    지정가 매도: side='ask', ord_type='limit', price=단가, volume=코인수량
    """
    params = {"market": market, "side": side, "ord_type": ord_type}
    if volume is not None:
        params["volume"] = str(volume)
    if price is not None:
        # 정수 KRW 금액(예: 시장가 매수 20000)은 "20000.0" 대신 "20000"으로 보내되,
        # 지정가의 소수 단가(예: 3.13원)는 int()로 잘라내면 안 됨 — 예전엔 price>1이면
        # 무조건 int() 캐스팅해서 소수점을 통째로 버렸고, 그 결과 지정가 매도 총액이
        # 실제보다 작게 계산되어 최소주문금액 미달로 거부되는 버그가 있었음
        params["price"] = str(int(price)) if price == int(price) else str(price)

    t0 = time.monotonic()
    r = _session.post(
        f"{BASE_URL}/orders",
        headers={**_auth_header(params), "Content-Type": "application/json"},
        json=params,
        timeout=10,
    )
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  POST orders %-20s %5.0fms  HTTP%s", market, ms, r.status_code)

    if not r.ok:
        raise RuntimeError(f"주문 실패 {market} {side} {ord_type}: HTTP {r.status_code} {r.text[:300]}")

    data = r.json()
    return {
        "uuid":        data.get("uuid", ""),
        "side":        data.get("side", ""),
        "ord_type":    data.get("ord_type", ""),
        "price":       float(data.get("price") or 0),
        "volume":      float(data.get("volume") or 0),
        "state":       data.get("state", ""),
        "market":      data.get("market", ""),
        "created_at":  data.get("created_at", ""),
    }


# ─────────────────────────────────────────
# 주문 상태 조회
# ─────────────────────────────────────────
def get_pending_orders(market: str = None) -> list:
    """미체결(wait) 주문 목록 조회. market 생략 시 전체 마켓 대상.
    반환: [{uuid, market, side(BUY/SELL), price, qty, remaining_qty}, ...]"""
    params = {"state": "wait", "order_by": "desc"}
    if market:
        params["market"] = market
    resp = _session.get(
        f"{BASE_URL}/orders",
        params=params,
        headers=_auth_header(params),
        timeout=10,
    )
    resp.raise_for_status()
    return [
        {
            "uuid":          o.get("uuid", ""),
            "market":        o.get("market", ""),
            "side":          "BUY" if o.get("side") == "bid" else "SELL",
            "price":         float(o.get("price") or 0),
            "qty":           float(o.get("volume") or 0),
            "remaining_qty": float(o.get("remaining_volume") or 0),
        }
        for o in resp.json()
    ]


def get_closed_orders(state: str = "done", limit: int = 100) -> list:
    """완료된 주문 목록 조회 (전체 마켓 대상, market 파라미터 생략).
    거래내역 통합 기록(reconcile)용 — 어떤 잡(그리드/스캘핑)이 냈든,
    심지어 업비트 앱에서 수동으로 낸 주문이든 전부 포함된다.
    반환: [{uuid, market, side, created_at}, ...] (실제 체결분만, executed_volume>0)"""
    params = {"state": state, "limit": limit, "order_by": "desc"}
    resp = _session.get(
        f"{BASE_URL}/orders",
        params=params,
        headers=_auth_header(params),
        timeout=10,
    )
    resp.raise_for_status()
    return [
        {
            "uuid":       o.get("uuid", ""),
            "market":     o.get("market", ""),
            "side":       o.get("side", ""),   # bid=매수 | ask=매도
            "created_at": o.get("created_at", ""),
        }
        for o in resp.json()
        if float(o.get("executed_volume") or 0) > 0
    ]


def get_order_detail(order_uuid: str) -> dict:
    """주문 상세 조회 — trades 배열 기반으로 실제 체결 평균단가를 계산.
    (get_order()의 avg_buy_price 필드는 매수 주문 기준이라 매도 주문엔 그대로
    쓸 수 없어 거래내역 기록용으로 별도 분리)

    filled_at: trades[]의 마지막 체결시각(실제로 팔리거나 산 시각). 지정가
    주문은 created_at(주문을 "낸" 시각)과 실제 체결시각이 크게 벌어질 수
    있음 — 특히 그리드매매는 매도 주문을 걸어두고 한참 뒤에 체결되는 구조라
    이 둘을 혼동하면 거래내역 시각이 완전히 틀어짐(2026-08-23 실측: 01:48에
    낸 매도주문이 05:09에 체결됐는데 created_at 기준으로 01:48로 기록됨).
    trades가 비어있으면(체결 전 조회 등) created_at으로 폴백."""
    params = {"uuid": order_uuid}
    r = _session.get(
        f"{BASE_URL}/order",
        params=params,
        headers=_auth_header(params),
        timeout=10,
    )
    r.raise_for_status()
    data = r.json()
    trades = data.get("trades") or []
    executed_volume = float(data.get("executed_volume") or 0)
    if trades:
        total_cost = sum(float(t.get("price", 0)) * float(t.get("volume", 0)) for t in trades)
        avg_price = total_cost / executed_volume if executed_volume > 0 else 0.0
        filled_at = max((t.get("created_at") for t in trades if t.get("created_at")), default=None)
    else:
        avg_price = float(data.get("price") or 0)
        filled_at = None
    return {
        "uuid":             data.get("uuid", ""),
        "market":           data.get("market", ""),
        "side":             data.get("side", ""),
        "executed_volume":  executed_volume,
        "avg_price":        avg_price,
        "filled_at":        filled_at or data.get("created_at", ""),
    }


def _auth_header_decoded(query_params: dict) -> dict:
    """query_hash 를 '디코딩된' 쿼리 문자열로 계산하는 인증 헤더 — start_time 처럼 ':' 등이 들어간 값을
    넘길 때 필요하다(업비트는 디코딩된 문자열 기준으로 검증). 기본 _auth_header 는 URL 인코딩된 문자열로
    해시해서 이런 값에서 invalid_query_payload(401)가 난다."""
    payload = {"access_key": ACCESS_KEY, "nonce": str(uuid.uuid4())}
    if query_params:
        m = hashlib.sha512()
        m.update(unquote(urlencode(query_params)).encode())
        payload["query_hash"] = m.hexdigest()
        payload["query_hash_alg"] = "SHA512"
    return {"Authorization": "Bearer " + jwt.encode(payload, SECRET_KEY, algorithm="HS256")}


def get_closed_orders_range(state: str, start: datetime, end: datetime) -> list:
    """주문 생성시각이 start~end(최대 7일)인 종료 주문(원본 dict) — state='done'|'cancel'.
    cancel 도 executed_volume>0 일 수 있다(시장가 매수는 체결 뒤 cancel 로 끝남). 체결분만 반환."""
    out = []
    params = {"state": state,
              "start_time": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "end_time": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "limit": 1000, "order_by": "asc"}
    resp = _session.get(f"{BASE_URL}/orders/closed", params=params,
                        headers=_auth_header_decoded(params), timeout=15)
    if not resp.ok:
        raise RuntimeError(f"종료주문 조회 실패: HTTP {resp.status_code} {resp.text[:200]}")
    for o in resp.json():
        if float(o.get("executed_volume") or 0) > 0:
            out.append(o)
    return out


def get_pending_orders_raw() -> list:
    """미체결(wait) 주문 원본 dict (부분체결 확인용)."""
    params = {"state": "wait", "order_by": "desc"}
    resp = _session.get(f"{BASE_URL}/orders", params=params, headers=_auth_header(params), timeout=10)
    resp.raise_for_status()
    return resp.json()


def get_order_fills(order_uuid: str) -> list:
    """주문 1건의 실제 체결 목록(trades) — 수수료(paid_fee)를 체결대금 비례로 나눠 각 체결에 붙인다.
    반환: [{uuid, ticker, side 'BUY'|'SELL', price, qty, fee, epoch}]  (epoch=체결 시각 UTC 초)"""
    params = {"uuid": order_uuid}
    r = _session.get(f"{BASE_URL}/order", params=params, headers=_auth_header(params), timeout=10)
    r.raise_for_status()
    d = r.json()
    trades = d.get("trades") or []
    side = "BUY" if d.get("side") == "bid" else "SELL"
    funds = sum(float(t.get("funds") or float(t.get("price", 0)) * float(t.get("volume", 0))) for t in trades)
    fee_total = float(d.get("paid_fee") or 0)
    out = []
    for t in trades:
        f = float(t.get("funds") or float(t.get("price", 0)) * float(t.get("volume", 0)))
        fee = fee_total * f / funds if funds > 0 and fee_total > 0 else f * BUY_FEE
        ts = datetime.fromisoformat(t["created_at"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        out.append({"uuid": order_uuid, "ticker": d.get("market", ""), "side": side,
                    "price": float(t["price"]), "qty": float(t["volume"]), "fee": fee,
                    "epoch": ts.timestamp()})
    return out


def get_candle_close_before(market: str, when: datetime):
    """when 시각 직전 1분봉 종가(= when 시점 가격). 없으면 None."""
    params = {"market": market, "to": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "count": 1}
    for attempt in range(4):             # 공개 시세 API 는 초당 10회 제한 — 429 면 잠깐 쉬고 재시도
        r = _session.get(f"{BASE_URL}/candles/minutes/1", params=params, timeout=10)
        if r.status_code == 429:
            time.sleep(0.5 * (attempt + 1))
            continue
        if not r.ok:
            return None
        time.sleep(0.12)
        c = r.json()
        return float(c[0]["trade_price"]) if c else None
    return None


def get_order(order_uuid: str) -> dict:
    """주문 상태 조회"""
    params = {"uuid": order_uuid}
    t0 = time.monotonic()
    r = _session.get(
        f"{BASE_URL}/order",
        params=params,
        headers=_auth_header(params),
        timeout=10,
    )
    ms = (time.monotonic() - t0) * 1000
    logger.info("⏱  GET  order %-36s %5.0fms  HTTP%s", order_uuid[:12], ms, r.status_code)
    if not r.ok:
        raise RuntimeError(f"주문 조회 실패: HTTP {r.status_code}")
    data = r.json()
    return {
        "uuid":            data.get("uuid", ""),
        "state":           data.get("state", ""),          # wait | done | cancel
        "executed_volume": float(data.get("executed_volume") or 0),
        "remaining_volume":float(data.get("remaining_volume") or 0),
        "avg_price":       float(data.get("avg_buy_price") or 0),
        "trades_count":    data.get("trades_count", 0),
    }


# ─────────────────────────────────────────
# 주문 취소
# ─────────────────────────────────────────
def cancel_order(order_uuid: str) -> bool:
    params = {"uuid": order_uuid}
    r = _session.delete(
        f"{BASE_URL}/order",
        params=params,
        headers=_auth_header(params),
        timeout=10,
    )
    return r.ok
