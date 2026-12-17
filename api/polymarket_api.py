"""api/polymarket_api.py — Polymarket CLOB + Rewards API wrapper."""

import functools
import logging
import math
import time
from py_clob_client_v2.client import ClobClient
from py_clob_client_v2.clob_types import (
    AssetType,
    BalanceAllowanceParams,
    BookParams,
    OrderArgs,
    OrderType,
    OrderPayload,
    MarketOrderArgsV2,
    PartialCreateOrderOptions,
    TradeParams,
    OrdersScoringParams,
)
from eth_account import Account
from py_builder_relayer_client.builder.derive import derive as _derive_safe
from py_builder_relayer_client.config import get_contract_config
from api.proxy import parse_proxy, use_proxy, http_get, install_clob_proxy, parallel_map

logger = logging.getLogger(__name__)


def uses_position_id(market_info: dict) -> bool:
    """CLOB ``/clob-markets`` 的 ``v`` 为 v2 时，这个 id 是新市场的 position id。

    新客户端必须用 position_id 签名（交易所 V3）。仍当 token_id 签，Safe 校验
    会失败，接口回 invalid POLY_GNOSIS_SAFE signature。
    """
    return str((market_info or {}).get("v") or "").lower() in ("v2", "2")


def _proxied(method):
    """实例网络方法装饰器:调用期把代理上下文设为本钱包(self.proxy_url),使其内部
    CLOB(httpx 分发器)与 http_get(requests)调用都走该钱包代理——无论从采集线程、
    监控线程还是路由直接调用。类定义末尾对所有网络实例方法统一套用(见 _PROXIED_METHODS)。
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        # getattr 兜底:极少数测试用 object.__new__ 跳过构造、不设 proxy_url -> 直连。
        with use_proxy(getattr(self, "proxy_url", None)):
            return method(self, *args, **kwargs)

    return wrapper


POLYMARKET_HOST = "https://clob.polymarket.com"
CHAIN_ID = 137  # Polygon mainnet
SIG_POLY_PROXY = 1  # Email/embedded-login Polymarket Proxy Wallet
SIG_GNOSIS_SAFE = 2  # Browser-wallet proxy signature type

# POST /books 单次可带的 token 数。实测 500 个仍 HTTP 200(1.78s),1000 与 2000 都是
# HTTP 400。取 100 留足余量:一批同生共死,批越大一次失败丢的盘口越多。
_BOOKS_BATCH_SIZE = 100
# Gamma 的 /markets 对超长 condition_ids 查询会返回 422。condition id 本身很长，
# 50 个约 4KB query string，给 URL / 网关限制留足余量。
_GAMMA_BATCH_SIZE = 50
# Gamma 批量查询的并发数,与发现阶段奖励端点的并发一致。
_GAMMA_MAX_WORKERS = 4

# Rewards API is part of the CLOB API
REWARDS_API = POLYMARKET_HOST
DATA_API_HOST = "https://data-api.polymarket.com"


def _data_api_rows(route: str, params: dict, timeout: int) -> list[dict]:
    """V2 只读游标分页。任何一页失败都抛错，绝不把半份持仓/流水当成功。

    2026-11-02 旧 /positions、/activity 已返回 410。V2 响应是
    {data: [...], pagination: {next_cursor: str | null}}；不能靠短页结束，
    也不能把结构变化吞成 []（那会把真实持仓误判为空仓并继续买入）。
    调用者的 _proxied 上下文覆盖整个分页过程。
    """
    out = []
    cursor = None
    seen = set()
    while True:
        query = dict(params)  # 每页独立，保留相同 user/过滤窗口；不发送 offset
        if cursor is not None:
            query["cursor"] = cursor
        resp = http_get(f"{DATA_API_HOST}/v2/{route}", params=query, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError(f"Data API v2 {route}: 缺少 data 列表")
        page = payload["data"]
        paging = payload.get("pagination")
        if not isinstance(paging, dict) or "next_cursor" not in paging:
            raise ValueError(f"Data API v2 {route}: 缺少 pagination.next_cursor")
        if any(not isinstance(row, dict) for row in page):
            raise ValueError(f"Data API v2 {route}: data 行不是对象")
        cursor = paging["next_cursor"]
        if cursor is None:
            if paging.get("has_more") is True:
                raise ValueError(f"Data API v2 {route}: has_more 为真但 cursor 为空")
            out.extend(page)
            return out
        if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
            raise ValueError(f"Data API v2 {route}: 无效或重复的 cursor")
        seen.add(cursor)
        out.extend(page)


def _data_api_number(row: dict, key: str, *, nonnegative: bool = False):
    """核心数值缺失/非有限时明确失败，不用 0 伪造空仓或奖励。金额不缩放。"""
    value = row.get(key)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or (nonnegative and value < 0)
    ):
        raise ValueError(f"Data API v2: {key} 不是有效数值")
    return value


class OrderRejected(Exception):
    """The CLOB accepted the HTTP request (200) but did not place/fill the order.

    Polymarket's POST /order returns HTTP 200 with an application-level
    ``success``/``status`` even on logical rejection (e.g. ``success: false``
    insufficient balance) or a FOK/FAK market order that found no liquidity
    (``status: "unmatched"``). The raw client returns that body unchanged, so
    callers that only catch HTTP errors would treat a non-placed/non-filled
    order as success — recording a phantom stop-loss sale or a fake resting
    take-profit (2026-06-02 audit F2). Wrappers raise this instead.
    """


# Statuses that mean the order was accepted: resting (live/delayed) or filled
# (matched). Anything else (notably "unmatched" = FOK/FAK killed) is a failure.
_ORDER_OK_STATUSES = {"live", "matched", "delayed"}


def _check_order_resp(res, what: str):
    """Raise OrderRejected if an order response signals failure; else return it.

    Permissive on non-dict / missing fields (unknown shape -> don't break),
    strict on the two known failure signals: ``success is False`` and a present
    ``status`` outside the accepted set.
    """
    if not isinstance(res, dict):
        return res
    if res.get("success") is False:
        raise OrderRejected(f"{what} 被拒：{res.get('errorMsg') or res}")
    status = res.get("status")
    if status is not None and str(status).lower() not in _ORDER_OK_STATUSES:
        raise OrderRejected(f"{what} 未成交/未挂上（status={status}）：{res}")
    return res


def _check_cancel_resp(res, what: str = "批量撤单"):
    """撤单响应观测:应用层失败(success=False 或 not_canceled 非空)时 WARNING 记录。

    不抛异常——调用方(monitor/manager)都已 try/except 网络错且各有兜底,这里只保证
    "假装撤成功"的静默失败可见(F5)。撤单失败通常幂等(单已不在/已成交),下一轮对账
    自愈;真正的危害是看不见。
    """
    if isinstance(res, dict) and (
        res.get("success") is False or res.get("not_canceled")
    ):
        logger.warning("%s 部分/全部未撤: %s", what, res)
    return res


def derive_deposit_address(eoa_address: str) -> str:
    """Polymarket deposit-wallet (funder) address for a given signer EOA.

    Polymarket deploys a deterministic 1-of-1 Gnosis Safe per EOA via CREATE2;
    that Safe — not the EOA — holds the user's USDC/positions and is what the
    site shows as the deposit address. We derive it with the official relayer
    client so the user only ever needs to enter their private key. Matches
    signature_type=2 (POLY_GNOSIS_SAFE).
    """
    cfg = get_contract_config(CHAIN_ID)
    return _derive_safe(eoa_address, cfg.safe_factory)


def eoa_from_key(private_key: str) -> str:
    """Signer EOA (checksummed) for a private key — no network call."""
    return Account.from_key(private_key).address


def resolve_signature_type(derived_safe: str, funder: str) -> int:
    """Pick the Polymarket signature type for an imported wallet.

    A blank funder, or one equal to the EOA's derived Gnosis Safe, means a
    browser-wallet/Safe account (type 2 — the default we can derive). A funder
    that differs is the user's Polymarket Proxy deposit wallet (type 1, used by
    email/embedded-login accounts); we can't derive that address, so the user
    supplies it and we must sign/query as a proxy, not a Safe.
    """
    if funder and funder.lower() != derived_safe.lower():
        return SIG_POLY_PROXY
    return SIG_GNOSIS_SAFE


def pick_funded_sig_type(by_sig: dict) -> int | None:
    """Given {sig_type: collateral_balance_str}, return the sig type holding
    the most collateral, or None if all are zero/unreadable.

    The CLOB derives the wallet server-side from EOA + signature_type, so the
    type whose derived wallet actually holds pUSD is the account's real type
    (EOA=0 / proxy=1 / safe=2 / EIP-1271 smart wallet=3). This auto-detects it.
    """
    best, best_bal = None, 0
    for st, val in by_sig.items():
        try:
            bal = int(val)
        except (TypeError, ValueError):
            continue
        if bal > best_bal:
            best, best_bal = int(st), bal
    return best


def _gamma_markets_batched(
    condition_ids: list, label: str, extra_params=()
) -> list[dict]:
    """按 condition_id 分批查 Gamma /markets(公共接口,免 auth),返回各批市场记录的合并。

    limit 必须带:Gamma 默认最多回 20 条,不带的话一批 50 个里有 30 个静默查不到
    (2026-10-13 实测)。批次并发跑(发现阶段一次要查上万个市场,顺序查要几分钟;
    parallel_map 在每个 worker 里设回调用方的代理,不会直连)。单批失败重试一次(读请求
    无副作用),仍失败只丢该批(打 WARNING),其余批照常返回——调用方对查不到的市场
    一律 fail-open。默认查询会隐藏已关闭市场，即使奖励接口仍列着它们；成功应答中
    缺少的 id 再按 closed=true 补查，标签、市场时间和结算状态都不能凭空丢掉。
    """
    ids = [c for c in dict.fromkeys(condition_ids) if c]
    chunks = [
        ids[i : i + _GAMMA_BATCH_SIZE] for i in range(0, len(ids), _GAMMA_BATCH_SIZE)
    ]

    def _read(n, chunk, *, closed=False):
        for attempt in (1, 2):
            try:
                resp = http_get(
                    "https://gamma-api.polymarket.com/markets",
                    params=[("condition_ids", c) for c in chunk]
                    + [("limit", len(chunk))]
                    + list(extra_params)
                    + ([("closed", "true")] if closed else []),
                    timeout=10,
                )
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, list) or any(
                    not isinstance(m, dict) for m in data
                ):
                    raise ValueError(f"Gamma 返回的不是列表: {str(data)[:120]}")
                return [m for m in data if m.get("conditionId") in chunk]
            except Exception as e:
                if attempt == 2:
                    logger.warning(
                        "%s batch %d/%d closed=%s failed (fail-open): %s",
                        label,
                        n,
                        len(chunks),
                        closed,
                        e,
                    )
        return None  # 请求失败不是「成功应答却缺市场」，不再额外放大重试次数。

    def _fetch(numbered):
        n, chunk = numbered
        rows = _read(n, chunk)
        if rows is None:
            return []
        seen = {m.get("conditionId") for m in rows}
        missing = [cid for cid in chunk if cid not in seen]
        if missing:
            rows += _read(n, missing, closed=True) or []
        return rows

    rows = []
    for got in parallel_map(_fetch, enumerate(chunks, start=1), _GAMMA_MAX_WORKERS):
        rows.extend(got)
    return rows


class PolymarketAPI:
    """Wrapper for one wallet's Polymarket connection.

    Orders are placed from the GNOSIS_SAFE browser-wallet proxy (signature_type=2).
    """

    def __init__(
        self,
        private_key: str,
        signature_type: int = SIG_GNOSIS_SAFE,
        funder: str = None,
        proxy: str = None,
    ):
        """Initialize with private key.

        Args:
            private_key: Hex private key string.
            signature_type: 2=GNOSIS_SAFE (default, browser-wallet proxy).
            funder: Deposit-wallet (Gnosis Safe) address. If None, it is
                derived from the signer EOA via derive_deposit_address so the
                user only needs to provide a private key.
            proxy: 该钱包专属 HTTP 代理串(host:port[:user:pass] 或 http://...),
                None/空=直连。此后该钱包的所有网络活动都从这个代理 IP 出口。
        """
        self.private_key = private_key
        self.signature_type = signature_type
        self.proxy_url = parse_proxy(proxy)
        install_clob_proxy()  # 幂等:激活 CLOB(httpx)的按代理选路
        # 构造期的网络调用(create_or_derive_api_key)也必须走该钱包代理。
        with use_proxy(self.proxy_url):
            # Step 1: Create temp client to derive API creds + the signer EOA.
            temp_client = ClobClient(
                host=POLYMARKET_HOST,
                key=private_key,
                chain_id=CHAIN_ID,
            )
            # create_or_derive (not derive-only): a freshly imported wallet has
            # no CLOB API creds yet, so derive_api_key alone fails with "Could
            # not derive api key!". create_api_key first (new wallet), fall back
            # to derive (already-onboarded wallet) — safe for both.
            api_creds = temp_client.create_or_derive_api_key()
            # The deposit wallet (where funds live) is the Polymarket Gnosis Safe
            # deterministically derived from the EOA — NOT the EOA itself. Derive
            # it when no funder is supplied.
            eoa_address = temp_client.get_address()
            # Step 2: Create full client with L2 auth
            self.client = ClobClient(
                host=POLYMARKET_HOST,
                key=private_key,
                chain_id=CHAIN_ID,
                creds=api_creds,
                signature_type=signature_type,
                funder=funder or derive_deposit_address(eoa_address),
            )
        self._position_id_cache: dict[str, bool] = {}

    def get_address(self) -> str:
        """Return wallet address derived from private key."""
        return self.client.get_address()

    def get_funder(self) -> str:
        """Proxy/funder address (where funds live) used for orders/data API."""
        return self.client.builder.funder

    # --- Market Data ---

    def get_orderbook(self, token_id: str) -> dict:
        """Get orderbook for a token. Returns {bids: [...], asks: [...]}."""
        return self.client.get_order_book(token_id)

    def get_orderbooks(self, token_ids: list) -> dict:
        """批量取盘口,返回 {token_id: 盘口 dict 或 None}。None = 该 token 没取到。

        CLOB 的 POST /books 一次返回多个盘口,字段与单发 GET /book 完全一致
        (asset_id/bids/asks/tick_size/neg_risk/min_order_size…,盘口深度不截断)。

        **必须按 asset_id 对齐,不能按下标 zip**:实测 /books 对失效 token 静默丢弃
        (HTTP 200 但返回条数少于请求条数),按下标会把后一个 token 的盘口安到前一个
        头上 —— Step3 拿错盘口判撤单、离场拿错买一定卖价。

        分批发,每批独立 try:一批同生共死,失败只让那批记 None,不能让一次抖动把整轮
        盘口清空(那等于 Step3 全跳过、离场全部 ⚠️裸奔)。
        """
        out = {t: None for t in token_ids}
        for i in range(0, len(token_ids), _BOOKS_BATCH_SIZE):
            chunk = token_ids[i : i + _BOOKS_BATCH_SIZE]
            try:
                resp = self.client.get_order_books(
                    [BookParams(token_id=t) for t in chunk]
                )
            except Exception as e:
                logger.warning(
                    "get_order_books 批(%d 个)失败,该批记 None: %s", len(chunk), e
                )
                continue
            by_asset = {
                b.get("asset_id"): b for b in (resp or []) if isinstance(b, dict)
            }
            for t in chunk:
                out[t] = by_asset.get(t)
        return out

    def get_spread(self, token_id: str) -> float:
        """Get spread for a token via GET /spread.

        Returns spread as float (e.g., 0.02 = 2 cents).
        Returns -1 if no orderbook exists.
        """
        try:
            resp = http_get(
                f"{POLYMARKET_HOST}/spread",
                params={"token_id": token_id},
                timeout=10,
            )
            if resp.status_code == 404:
                return -1
            resp.raise_for_status()
            return float(resp.json().get("spread", "0"))
        except Exception as e:
            logger.warning("Failed to get spread for %s: %s", token_id, e)
            return -1

    def get_last_trade_price(self, token_id: str) -> float:
        """Get last trade price for a token."""
        resp = self.client.get_last_trade_price(token_id)
        return float(resp.get("price", 0))

    # --- Balance ---

    def get_balance(self) -> float:
        """Get pUSD (collateral) balance of the proxy/safe, in human-readable units."""
        params = BalanceAllowanceParams(
            asset_type=AssetType.COLLATERAL,
            signature_type=self.signature_type,
        )
        try:
            bal = self.client.get_balance_allowance(params)
        except Exception as e:
            logger.warning(
                "get_balance failed eoa=%s funder=%s sig=%s: %s",
                self.get_address(),
                self.get_funder(),
                self.signature_type,
                e,
            )
            raise
        raw = float(bal.get("balance", 0)) if isinstance(bal, dict) else 0.0
        return raw / 1e6  # pUSD has 6 decimals

    def balance_by_sig_types(self) -> dict:
        """Diagnostic: COLLATERAL(pUSD) balance under each signature type.

        get_balance_allowance derives the wallet server-side from EOA +
        builder.signature_type (the funder we set is NOT sent), so probing all
        types tells us which one the CLOB maps to the address holding funds.
        """
        out = {}
        orig = self.client.builder.signature_type
        try:
            for st in (0, 1, 2, 3):
                try:
                    self.client.builder.signature_type = st
                    bal = self.client.get_balance_allowance(
                        BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
                    )
                    out[st] = bal.get("balance") if isinstance(bal, dict) else str(bal)
                except Exception as e:
                    out[st] = f"ERR {e}"
        finally:
            self.client.builder.signature_type = orig
        return out

    # --- Order Placement ---

    def _asset_uses_position_id(self, asset_id: str) -> bool:
        """查这个 id 该不该按 position id 签名。查不到就按旧 token id，下次再试。"""
        cached = self._position_id_cache.get(asset_id)
        if cached is not None:
            return cached
        try:
            found = http_get(
                f"{POLYMARKET_HOST}/markets-by-token/{asset_id}", timeout=10
            )
            found.raise_for_status()
            body = found.json()
            condition_id = body.get("condition_id") if isinstance(body, dict) else None
            if not condition_id:
                return False
            info_resp = http_get(
                f"{POLYMARKET_HOST}/clob-markets/{condition_id}", timeout=10
            )
            info_resp.raise_for_status()
            info = info_resp.json()
            uses = uses_position_id(info if isinstance(info, dict) else {})
        except Exception as e:
            logger.warning("查市场签名类型失败 asset=%s: %s", asset_id, e)
            return False
        self._position_id_cache[asset_id] = uses
        return uses

    def _limit_order_args(self, asset_id: str, price: float, size: int, side: str):
        common = dict(price=price, size=float(size), side=side)
        if self._asset_uses_position_id(asset_id):
            return OrderArgs(position_id=asset_id, **common)
        return OrderArgs(token_id=asset_id, **common)

    def _market_order_args(self, asset_id: str, amount: float, side: str):
        common = dict(amount=float(amount), side=side)
        if self._asset_uses_position_id(asset_id):
            return MarketOrderArgsV2(position_id=asset_id, **common)
        return MarketOrderArgsV2(token_id=asset_id, **common)

    def place_limit_buy(
        self,
        token_id: str,
        price: float,
        size: int,
        tick_size: str = "0.01",
        neg_risk: bool | None = None,
    ) -> dict:
        """Place a limit buy order.

        ``neg_risk=None`` (the default) lets the CLOB client auto-resolve the
        market's real neg_risk from ``token_id`` (it only falls back to
        ``get_neg_risk`` when the option is None). Passing a concrete True/False
        forces it — NEVER hardcode False, or orders on negative-risk markets get
        signed for the wrong exchange contract and are rejected.

        Returns dict with "orderID" and "status" keys.
        """
        order_args = self._limit_order_args(token_id, price, size, "BUY")
        options = PartialCreateOrderOptions(
            tick_size=tick_size,
            neg_risk=neg_risk,
        )
        res = self.client.create_and_post_order(order_args, options, OrderType.GTC)
        return _check_order_resp(res, "限价买单")

    def place_limit_sell(
        self,
        token_id: str,
        price: float,
        size: int,
        tick_size: str = "0.01",
        neg_risk: bool | None = None,
    ) -> dict:
        """Place a limit sell order at specified price.

        ``neg_risk=None`` (the default) lets the CLOB client auto-resolve the
        market's real neg_risk from ``token_id``. The take-profit caller does not
        know the position's neg_risk, so it relies on this auto-resolution — a
        hardcoded False here silently broke every sell on negative-risk markets
        (position couldn't be sold at all, 2026-06-02 incident).

        Returns dict with "orderID" and "status" keys.
        """
        order_args = self._limit_order_args(token_id, price, size, "SELL")
        options = PartialCreateOrderOptions(
            tick_size=tick_size,
            neg_risk=neg_risk,
        )
        res = self.client.create_and_post_order(order_args, options, OrderType.GTC)
        return _check_order_resp(res, "限价卖单")

    def place_market_sell(
        self,
        token_id: str,
        size: int,
        tick_size: str = "0.01",
        neg_risk: bool | None = None,
    ) -> dict:
        """Place a market sell order (FAK — fill-and-kill).

        Uses MarketOrderArgsV2 with amount = shares to sell. FAK (not FOK): a
        stop-loss must exit whatever liquidity exists *now* and kill the rest —
        FOK is all-or-nothing, so a position larger than top-of-book bid depth
        would never stop out (2026-06-02 audit F3). ``neg_risk=None`` (the
        default) lets the CLOB client auto-resolve the market's real neg_risk
        from ``token_id``; the stop-loss caller does not know it. A hardcoded
        False here meant stop-loss could never market-sell a negative-risk
        position (2026-06-02 incident).
        """
        market_args = self._market_order_args(token_id, size, "SELL")
        options = PartialCreateOrderOptions(
            tick_size=tick_size,
            neg_risk=neg_risk,
        )
        res = self.client.create_and_post_market_order(
            market_args, options, OrderType.FAK
        )
        return _check_order_resp(res, "市价卖单")

    def place_marketable_limit_sell(
        self,
        token_id: str,
        price: float,
        size: int,
        tick_size: str = "0.01",
        neg_risk: bool | None = None,
    ) -> dict:
        """限价卖但 FAK(fill-and-kill):吃掉所有 >= price 的买单后 kill 剩余,永不挂簿。

        用于 v4 §7 B 段逐级扫单——以「最低卖出价」为限价的市价单,绝不成交在该价以下
        (盘口瞬时假跌也卖不穿,自带防错杀)。neg_risk=None 走自动解析(与其它卖单一致,
        防负风险仓卖不出)。
        """
        order_args = self._limit_order_args(token_id, price, size, "SELL")
        options = PartialCreateOrderOptions(
            tick_size=tick_size,
            neg_risk=neg_risk,
        )
        res = self.client.create_and_post_order(order_args, options, OrderType.FAK)
        return _check_order_resp(res, "限价扫单(FAK)")

    # --- Order Management ---

    def cancel_order(self, order_id: str) -> dict:
        """Cancel a single order by ID."""
        return _check_cancel_resp(
            self.client.cancel_order(OrderPayload(orderID=order_id)), "撤单"
        )

    def cancel_orders(self, order_ids: list) -> dict:
        """Batch-cancel multiple orders by ID in a single request."""
        return _check_cancel_resp(self.client.cancel_orders(order_ids), "批量撤单")

    def cancel_all_orders(self) -> dict:
        """Cancel all open orders for this wallet."""
        return _check_cancel_resp(self.client.cancel_all(), "全撤")

    def get_order(self, order_id: str) -> dict:
        """Get order details by ID.

        Returns dict with keys: id, status, side, original_size,
        size_matched, price, asset_id, market, etc.
        """
        return self.client.get_order(order_id)

    def get_open_orders(self) -> list:
        """Get all open orders for this wallet.

        Returns list of order dicts with keys: id, status, side,
        original_size, size_matched, price, asset_id, market, etc.
        """
        return self.client.get_open_orders()

    def get_trades(self, params: TradeParams = None) -> list:
        """Get trade history for this wallet (auto-paginated)."""
        return self.client.get_trades(params)

    def are_orders_scoring(self, order_ids: list) -> dict:
        """Batch-query whether orders are scoring (in reward band).

        Returns dict keyed by order id -> bool. Empty dict for empty input.
        """
        if not order_ids:
            return {}
        return self.client.are_orders_scoring(OrdersScoringParams(orderIds=order_ids))

    def get_user_positions(self, user_address: str) -> list:
        """V2 当前持仓完整快照，转换为引擎和页面原有的内部字段。

        size 必须取 current_size，绝不是累计买入的 total_size。
        avg_price 只映射给页面展示；离场成本仍只从 CLOB 成交重建。
        """
        rows = _data_api_rows(
            "positions",
            {
                "user": user_address,
                "limit": 500,
                "status": "OPEN",
                "filter_type": "TOKENS",
                "filter_amount": 0,
            },
            timeout=15,
        )
        out = []
        for row in rows:
            for key in ("token_id", "condition_id"):
                if not isinstance(row.get(key), str) or not row[key].strip():
                    raise ValueError(f"Data API v2 positions: 缺少 {key}")
            size = _data_api_number(row, "current_size", nonnegative=True)
            price = _data_api_number(row, "current_price", nonnegative=True)
            out.append(
                {
                    **row,
                    "asset": row["token_id"],
                    "conditionId": row["condition_id"],
                    "size": size,
                    "curPrice": price,
                    "avgPrice": row.get("avg_price"),
                }
            )
        return out

    def get_activity(self, types=None, start=None, end=None) -> list:
        """Data API /v2/activity（公开，按 funder），完整游标翻页。

        types: 可选 type 白名单（逗号拼接）;start/end: epoch 秒窗口。用于盈亏台账取
        奖励(REWARD)/返佣(MAKER_REBATE)/赎回(REDEEM)。走本钱包代理(self.proxy_url)。
        """
        # V2 省略 start 或传 0 只查近三年；start=1 保留原来的全历史语义。
        params = {
            "user": self.get_funder(),
            "limit": 500,
            "start": int(start) if start else 1,
        }
        if types:
            params["type"] = ",".join(types)
        if end is not None:
            params["end"] = int(end)
        out = []
        for row in _data_api_rows("activity", params, timeout=20):
            if not isinstance(row.get("type"), str) or not row["type"].strip():
                raise ValueError("Data API v2 activity: 缺少 type")
            _data_api_number(row, "timestamp", nonnegative=True)
            amount = _data_api_number(row, "usdc_size")
            # 奖励/返佣没有 token_id 或 condition_id 是正常的，不能按持仓规则过滤。
            out.append({**row, "usdcSize": amount})
        return out

    # --- Rewards (CLOB API - public endpoints) ---

    @staticmethod
    def get_rewards_markets(
        min_price: float = None,
        max_price: float = None,
        max_spread: float = None,
        order_by: str = "rate_per_day",
        position: str = "DESC",
        max_pages: int = 5,
        tag_slug: str = None,
        on_page=None,
        check_cancel=None,
    ) -> list[dict]:
        """Fetch markets with active rewards using GET /rewards/markets/multi.

        Supports server-side filtering and sorting:
          - min_price/max_price: filter by first token price
          - max_spread: filter by current spread
          - order_by: sort field (rate_per_day, volume_24hr, spread, end_date, etc.)
          - position: ASC or DESC

        Returns list of dicts with keys:
          - condition_id, market_id, question, market_slug, end_date
          - tokens: [{token_id, outcome, price}, ...]
          - rewards_max_spread, rewards_min_size
          - rewards_config: [{rate_per_day, total_rewards, end_date, ...}, ...]
          - spread, volume_24hr
        """
        all_markets = []
        next_cursor = ""
        page = 0
        while True:
            if check_cancel:
                check_cancel()
            page += 1
            # One page of 100 (sorted by rate_per_day DESC) already covers every
            # reward-qualifying market; next_cursor pagination covers the rest.
            # Do NOT combine a large page_size with min_price/max_price + order_by
            # — that combination makes this endpoint hang / 500 (see scanner.py).
            params = {"page_size": 100}
            if tag_slug is not None:
                params["tag_slug"] = tag_slug
            if min_price is not None:
                params["min_price"] = min_price
            if max_price is not None:
                params["max_price"] = max_price
            if max_spread is not None:
                params["max_spread"] = max_spread
            if order_by:
                params["order_by"] = order_by
            if position:
                params["position"] = position
            if next_cursor:
                params["next_cursor"] = next_cursor
            logger.info(
                "Fetching rewards markets tag=%s page %d...", tag_slug or "all", page
            )

            # Retry per page
            resp_data = None
            for attempt in range(3):
                # 放在请求的 try 外：取消不是网络失败，不得吞掉或重试。
                if check_cancel:
                    check_cancel()
                try:
                    resp = http_get(
                        f"{REWARDS_API}/rewards/markets/multi",
                        params=params,
                        timeout=30,
                    )
                    resp.raise_for_status()
                    resp_data = resp.json()
                    break
                except Exception as e:
                    if attempt < 2:
                        logger.warning(
                            "Page %d attempt %d failed: %s, retrying...",
                            page,
                            attempt + 1,
                            e,
                        )
                        time.sleep(2)
                    else:
                        logger.error("Page %d failed after 3 attempts: %s", page, e)

            if resp_data is None:
                break

            if check_cancel:
                check_cancel()
            markets = resp_data.get("data", [])
            all_markets.extend(markets)
            logger.info(
                "tag=%s Page %d: got %d markets (total: %d)",
                tag_slug or "all",
                page,
                len(markets),
                len(all_markets),
            )
            if on_page:
                on_page(page, len(all_markets))
            next_cursor = resp_data.get("next_cursor", "LTE=")
            if next_cursor == "LTE=" or not markets or page >= max_pages:
                break

        return all_markets

    @staticmethod
    def get_rewards_current() -> list[dict]:
        """Fetch current active rewards configurations using /rewards/markets/current.

        Returns list of dicts with keys:
          - condition_id, rewards_max_spread, rewards_min_size
          - rewards_config: [{rate_per_day, total_rewards, ...}, ...]
        """
        all_rewards = []
        next_cursor = ""
        try:
            while True:
                params = {}
                if next_cursor:
                    params["next_cursor"] = next_cursor
                resp = http_get(
                    f"{REWARDS_API}/rewards/markets/current",
                    params=params,
                    timeout=30,
                )
                resp.raise_for_status()
                data = resp.json()
                rewards = data.get("data", [])
                all_rewards.extend(rewards)
                next_cursor = data.get("next_cursor", "LTE=")
                if next_cursor == "LTE=" or not rewards:
                    break
        except Exception as e:
            logger.error("Failed to fetch current rewards: %s", e)
        return all_rewards

    # --- Gamma API (market details) ---

    @staticmethod
    def get_market_by_id(market_id: str) -> dict:
        """Get market details from Gamma API including end_date, tokens, etc.

        Endpoint: GET https://gamma-api.polymarket.com/markets/{id}
        """
        try:
            resp = http_get(
                f"https://gamma-api.polymarket.com/markets/{market_id}",
                timeout=10,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Failed to get market %s from Gamma API: %s", market_id, e)
            return {}

    @staticmethod
    def list_markets(**filters) -> list[dict]:
        """List markets from Gamma API with filters.

        Endpoint: GET https://gamma-api.polymarket.com/markets
        Supports filters: active, closed, end_date_min, end_date_max, etc.
        """
        try:
            resp = http_get(
                "https://gamma-api.polymarket.com/markets",
                params=filters,
                timeout=15,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error("Failed to list markets from Gamma API: %s", e)
            return []

    @staticmethod
    def gamma_markets_by_condition(condition_ids: list) -> dict:
        """按 condition_id 批量解析市场名+slug(Gamma 公共接口)。

        GET /markets?condition_ids=a&condition_ids=b... 返回 Gamma 已知的市场。
        返回 {condition_id: {"name", "market_slug", "event_slug"}}。
        HTTP/网络失败时抛出(由调用方决定如何处理)——调用方会把「Gamma 应答了但没有」
        的 id 写成负缓存(名字从此留空),所以绝不能把失败或少回当成「没有」:
        - 必须带 limit:Gamma 默认最多回 20 条(2026-10-13 实测),一次 50 个会少回 30 个;
        - Gamma 默认不回已关闭的市场,历史页里多是已结算的,没找到的再按 closed=true 查一遍。
        """
        ids = [c for c in dict.fromkeys(condition_ids) if c]
        out = {}
        for closed in ("false", "true"):
            todo = [c for c in ids if c not in out]
            for i in range(0, len(todo), _GAMMA_BATCH_SIZE):
                chunk = todo[i : i + _GAMMA_BATCH_SIZE]
                resp = http_get(
                    "https://gamma-api.polymarket.com/markets",
                    params=[("condition_ids", c) for c in chunk]
                    + [("limit", len(chunk)), ("closed", closed)],
                    timeout=10,
                )
                resp.raise_for_status()
                for m in resp.json():
                    cid = m.get("conditionId", "")
                    if not cid:
                        continue
                    evs = m.get("events") or []
                    out[cid] = {
                        "name": m.get("question", ""),
                        "market_slug": m.get("slug", ""),
                        "event_slug": (evs[0].get("slug", "") if evs else ""),
                    }
        return out

    @staticmethod
    def gamma_resolution_status(condition_ids: list) -> dict:
        """批量取每个 condition_id 的 umaResolutionStatus(Gamma 公共接口,免 auth)。

        GET /markets?condition_ids=a&condition_ids=b... 返回 {condition_id: status
        或 None}。UMA proposal 提交后该字段变非空(proposed->disputed->resolved);
        正常交易为 None。网络/HTTP 失败 -> 该批查不到(fail-open:Gamma 抖动时调用方
        一律不撤/不跳过,绝不因一次接口失败误撤全仓买单;其它批仍可保护已进入 UMA 的市场)。
        """
        return {
            m["conditionId"]: m.get("umaResolutionStatus")
            for m in _gamma_markets_batched(condition_ids, "gamma_resolution_status")
            if m.get("conditionId")
        }

    @staticmethod
    def gamma_market_details(condition_ids: list) -> dict:
        """批量取每个 condition_id 的**市场级**创建时间、结算时间和标签(Gamma)。

        奖励端点 /rewards/markets/multi 的 created_at 和 end_date 都是**事件**级的,同一
        事件下的市场共用一个值(与 Gamma events[0] 的 createdAt/endDate 一致):往老事件里
        新加的市场显得很老,而「X 月 Y 日前会不会…」这类事件里先结算的那几个市场,拿到的是
        事件里最晚那个市场的结算日(实测 178 个里 32 个,最大差两个半月)。
        标签(include_tag=true)用来补品类:奖励接口每个品类只翻 20 页,排在后面的市场会漏打
        该品类的标签(2026-10-16 实测约 2 万个候选里 5249 个漏标)。
        返回 {condition_id: {"created_at", "end_date", "tag_slugs"}};某项缺失/为空就不给
        该键,整批查询失败的市场不出现在结果里——调用方保留原值(fail-open)。
        """
        out = {}
        for m in _gamma_markets_batched(
            condition_ids, "gamma_market_details", [("include_tag", "true")]
        ):
            cid = m.get("conditionId")
            if not cid:
                continue
            details = {
                key: m[src]
                for key, src in (("created_at", "createdAt"), ("end_date", "endDate"))
                if isinstance(m.get(src), str) and m[src]
            }
            slugs = [
                t["slug"]
                for t in (m.get("tags") or [])
                if isinstance(t, dict) and isinstance(t.get("slug"), str) and t["slug"]
            ]
            if slugs:
                details["tag_slugs"] = slugs
            if details:
                out[cid] = details
        return out

    # --- Per-market rewards ---

    @staticmethod
    def get_rewards_for_market(condition_id: str) -> list[dict]:
        """Get raw rewards for a specific market.

        Endpoint: GET /rewards/markets/{condition_id}
        Returns **one item per market** (not per token) carrying that market's
        `rewards_config` with `rate_per_day` — verified by a 2026-07-26 census of
        the 500 live reward markets (91 checked against this endpoint, 1 item
        each, always 1 config entry).

        分页中途出错一律返回 `[]`,**绝不返回已取到的半份数据**:调用方会把这些项
        求和当成市场的每日奖励(`extract_daily_rate`),半份会算出一个「看着合理但
        偏小」的奖励额,足以让正在赚奖励的在挂买单被误判跌破门槛而撤掉(fail-close)。
        返回空列表则调用方看到的是「取不到」-> 安全跳过。
        """
        all_data = []
        next_cursor = ""
        try:
            while True:
                params = {}
                if next_cursor:
                    params["next_cursor"] = next_cursor
                resp = http_get(
                    f"{REWARDS_API}/rewards/markets/{condition_id}",
                    params=params,
                    timeout=10,
                )
                resp.raise_for_status()
                data = resp.json()
                items = data.get("data", [])
                all_data.extend(items)
                next_cursor = data.get("next_cursor", "LTE=")
                if next_cursor == "LTE=" or not items:
                    break
        except Exception as e:
            logger.error("Failed to get rewards for market %s: %s", condition_id, e)
            return []
        return all_data


# 给所有「实例网络方法」统一套上代理上下文(见 _proxied):凡经某钱包 API 实例发出的
# CLOB / Data API 调用,都从该钱包的代理 IP 出口,无论从哪个线程/路由调用。静态方法
# (rewards/gamma 公共市场数据,非钱包身份)不在此列,靠操作边界(_tick/place_orders/
# 采集器)设的环境代理走采集所用钱包的代理。
_PROXIED_METHODS = (
    "get_orderbook",
    "get_orderbooks",
    "get_spread",
    "get_last_trade_price",
    "get_balance",
    "balance_by_sig_types",
    "place_limit_buy",
    "place_limit_sell",
    "place_market_sell",
    "place_marketable_limit_sell",
    "cancel_order",
    "cancel_orders",
    "cancel_all_orders",
    "get_order",
    "get_open_orders",
    "get_trades",
    "are_orders_scoring",
    "get_user_positions",
    "get_activity",
)
for _name in _PROXIED_METHODS:
    setattr(PolymarketAPI, _name, _proxied(getattr(PolymarketAPI, _name)))
