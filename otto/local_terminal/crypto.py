"""Paper-only crypto workspace contracts and broker rules."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from uuid import uuid4

from otto.local_terminal.crypto_data import crypto_detail_payload
from otto.local_terminal.markets import default_markets_layout, markets_payload
from otto.local_terminal.paper_history import clean_rationale


SUPPORTED_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1d")
ORDER_TYPES = ("MARKET", "LIMIT", "STOP", "STOP_LIMIT")
FEE_RATE = Decimal("0.001")
INITIAL_CASH = Decimal("100000.00")


class PaperOrderError(ValueError):
    """Raised when a paper order violates local broker safety rules."""


def default_paper_state() -> dict[str, Any]:
    return {
        "account": {
            "account_id": "paper-default",
            "mode": "paper",
            "quote_asset": "USDT",
            "initial_cash": _money(INITIAL_CASH),
            "cash": _money(INITIAL_CASH),
            "equity": _money(INITIAL_CASH),
            "updated_at": "",
        },
        "positions": {},
        "orders": [],
        "fills": [],
        "ledger": [],
    }


def normalize_paper_state(state: dict[str, Any]) -> dict[str, Any]:
    default = default_paper_state()
    account = {**default["account"], **state.get("account", {})}
    account.update({"mode": "paper", "quote_asset": "USDT"})
    return {
        "account": account,
        "positions": state.get("positions") if isinstance(state.get("positions"), dict) else {},
        "orders": state.get("orders") if isinstance(state.get("orders"), list) else [],
        "fills": state.get("fills") if isinstance(state.get("fills"), list) else [],
        "ledger": state.get("ledger") if isinstance(state.get("ledger"), list) else [],
    }


def crypto_payload(
    state: dict[str, Any],
    market_cache: dict[str, Any] | None = None,
    detail_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    paper_state = normalize_paper_state(state)
    detail = crypto_detail_payload(detail_cache or {})
    market = markets_payload(default_markets_layout(), market_cache or {}, detail)
    market = _market_with_detail_fallback(market, detail)
    prices = _prices_from_rows(market["rows"])
    active_symbol = str(detail["status"].get("symbol") or "BTCUSDT")
    quote = _quote_snapshot(active_symbol, market, detail)
    account = _account_with_equity(paper_state, prices)
    positions = list(paper_state["positions"].values())
    orders = list(reversed(paper_state["orders"]))
    fills = list(reversed(paper_state["fills"]))
    ledger = list(reversed(paper_state["ledger"]))
    return {
        "mode": "paper",
        "exchange": "binance_public",
        "active_symbol": active_symbol,
        "active_timeframe": str(detail["status"].get("timeframe") or "15m"),
        "symbols": list(SUPPORTED_SYMBOLS),
        "timeframes": list(TIMEFRAMES),
        "order_types": list(ORDER_TYPES),
        "fee_rate": str(FEE_RATE),
        "account": account,
        "positions": positions,
        "orders": orders,
        "history": orders,
        "fills": fills,
        "ledger": ledger,
        "fees": [{"fill_id": fill["fill_id"], "symbol": fill["symbol"], "fee": fill["fee"]} for fill in fills],
        "market": {"status": market["status"], "rows": market["rows"]},
        "watchlist": _watchlist_from_market_rows(market["rows"]),
        "quote": quote,
        "provider": detail["provider"],
        "depth": detail["depth"],
        "trades": detail["trades"],
        "candles": detail["candles"],
        "chart": _chart_from_candles(detail["candles"], detail),
        "artifacts": {
            "paper_state": "artifacts/paper/paper_state.json",
            "orders_jsonl": "artifacts/paper/{date}/orders.jsonl",
            "fills_jsonl": "artifacts/paper/{date}/fills.jsonl",
            "account_snapshots_jsonl": "artifacts/paper/{date}/account_snapshots.jsonl",
        },
        "stats": {
            "open_orders": sum(1 for order in paper_state["orders"] if order["status"] == "WORKING"),
            "filled_orders": sum(1 for order in paper_state["orders"] if order["status"] == "FILLED"),
            "fills": len(paper_state["fills"]),
            "ledger_events": len(paper_state["ledger"]),
            "provider_trades": len(detail["trades"]),
            "closed_candles": len(detail["candles"]),
            "watchlist_rows": len(market["rows"]),
            "quote_source": quote["source"],
            "quote_state": quote["state"],
            "quote_price": quote["price"],
            "last_fill_source": fills[0].get("quote_source", "") if fills else "",
            "detail_source": detail["status"]["source"],
            "detail_state": detail["status"]["state"],
            "paper_only": True,
            "live_execution": "disabled",
        },
        "safety": {
            "real_orders": False,
            "private_api_required": False,
            "margin": False,
            "leverage": False,
            "short": False,
            "derivatives": False,
        },
    }


def paper_summary_payload(
    state: dict[str, Any],
    market_cache: dict[str, Any] | None = None,
    detail_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Everything an agent needs to run the decision loop, in ~1KB.

    The full paper payload runs 74k+ chars (2026-07-17 dogfood P1) — order
    history, depth ladders, raw trades, candles — while the decision loop
    needs exactly: account, positions marked to the freshest known price,
    per-symbol quote freshness against the fill gate's TTL, and open orders.
    """
    paper_state = normalize_paper_state(state)
    detail = crypto_detail_payload(detail_cache or {})
    market = markets_payload(default_markets_layout(), market_cache or {}, detail)
    market = _market_with_detail_fallback(market, detail)
    prices = _prices_from_rows(market["rows"])
    account = _account_with_equity(paper_state, prices)

    quotes: list[dict[str, Any]] = []
    freshest_by_symbol: dict[str, dict[str, Any]] = {}
    for row in market["rows"]:
        symbol = str(row.get("symbol", ""))
        snapshot = _quote_snapshot(symbol, market, detail)
        age = _quote_age_seconds(snapshot["retrieved_at"])
        entry = {
            "symbol": symbol,
            "price": snapshot["price"],
            "chg_pct": str(row.get("chg_pct", "N/A")),
            "state": snapshot["state"],
            "retrieved_at": snapshot["retrieved_at"],
            "age_seconds": None if age is None else int(age),
        }
        quotes.append(entry)
        freshest_by_symbol[symbol] = entry

    positions = []
    for symbol, position in paper_state["positions"].items():
        quantity = Decimal(position["quantity"])
        avg_price = Decimal(position["avg_price"])
        last = prices.get(symbol)
        unrealized = (quantity * (last - avg_price)) if last is not None else None
        positions.append(
            {
                "symbol": symbol,
                "quantity": _amount(quantity),
                "avg_price": _money(avg_price),
                "last_price": _money(last) if last is not None else "N/A",
                "unrealized_pnl": _money(unrealized) if unrealized is not None else "N/A",
                "unrealized_pnl_pct": (
                    f"{(last / avg_price - 1) * 100:.2f}"
                    if last is not None and avg_price
                    else "N/A"
                ),
                "quote_age_seconds": freshest_by_symbol.get(symbol, {}).get("age_seconds"),
            }
        )

    open_orders = [
        {
            "order_id": order["order_id"],
            "symbol": order["symbol"],
            "side": order["side"],
            "type": order["type"],
            "quantity": order["quantity"],
            "limit_price": order.get("limit_price"),
            "created_at": order["created_at"],
        }
        for order in paper_state["orders"]
        if order["status"] == "WORKING"
    ]

    # Last few decisions with their recorded rationale, so the loop's judgment
    # step can see "what did I do last time and why" without the 74k payload.
    recent_orders = [
        {
            "order_id": order["order_id"],
            "symbol": order["symbol"],
            "side": order["side"],
            "type": order["type"],
            "quantity": order["quantity"],
            "status": order["status"],
            "created_at": order["created_at"],
            "rationale": order.get("rationale"),
        }
        for order in paper_state["orders"][-3:]
    ]

    ages = [entry["age_seconds"] for entry in quotes]
    all_fresh = bool(ages) and all(
        age is not None and age <= QUOTE_FRESHNESS_TTL_SECONDS for age in ages
    )
    initial = Decimal(account.get("initial_cash", "0"))
    equity = Decimal(account["equity"])
    return {
        "mode": "paper",
        "as_of": _utc_now(),
        "account": {
            **account,
            "total_pnl": _money(equity - initial),
            "total_pnl_pct": f"{(equity / initial - 1) * 100:.3f}" if initial else "N/A",
        },
        "positions": positions,
        "open_orders": open_orders,
        "recent_orders": recent_orders,
        "quotes": quotes,
        "freshness": {
            "ttl_seconds": QUOTE_FRESHNESS_TTL_SECONDS,
            "all_fresh": all_fresh,
            "refresh_action": "crypto_refresh_public",
            "note": "MARKET fills are refused when the symbol quote is older than ttl_seconds",
        },
        "fill_convention": (
            "fills cross the spread — BUY at ask, SELL at bid, last price when no "
            "book is available or when the book side sits more than 2% from the "
            "last price (mixed-vintage data); fill_basis on every fill; positions "
            "are marked at the last trade price"
        ),
        "safety": {
            "paper_only": True,
            "live_execution": "disabled",
            "real_orders": False,
        },
    }


def place_paper_order(
    state: dict[str, Any],
    request: dict[str, Any],
    market_cache: dict[str, Any] | None = None,
    detail_cache: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    paper_state = normalize_paper_state(copy.deepcopy(state))
    symbol = _normalize_symbol(request.get("symbol"))
    side = str(request.get("side", "")).upper()
    order_type = str(request.get("order_type", "")).upper()
    quantity = _positive_decimal(request.get("quantity"), "Quantity")
    limit_price = _optional_price(request.get("limit_price"))
    stop_price = _optional_price(request.get("stop_price"))
    if side not in {"BUY", "SELL"}:
        raise PaperOrderError("Side must be BUY or SELL")
    if order_type not in ORDER_TYPES:
        raise PaperOrderError("Order type must be Market, Limit, Stop, or Stop-Limit")
    if order_type in {"LIMIT", "STOP_LIMIT"} and limit_price is None:
        raise PaperOrderError("Limit price is required")
    if order_type in {"STOP", "STOP_LIMIT"} and stop_price is None:
        raise PaperOrderError("Stop price is required")

    cash = Decimal(paper_state["account"]["cash"])
    position = paper_state["positions"].get(symbol)
    held_quantity = Decimal(position["quantity"]) if position else Decimal("0")
    if side == "SELL" and quantity > held_quantity:
        raise PaperOrderError("Cannot sell more than long paper position")

    detail = crypto_detail_payload(detail_cache or {})
    market = markets_payload(default_markets_layout(), market_cache or {}, detail)
    market = _market_with_detail_fallback(market, detail)
    prices = _prices_from_rows(market["rows"])
    price = _paper_price(symbol, prices, limit_price)
    quote_snapshot = _quote_snapshot(symbol, market, detail)
    if order_type == "MARKET":
        age = _quote_age_seconds(quote_snapshot["retrieved_at"])
        if age is None or age > QUOTE_FRESHNESS_TTL_SECONDS:
            age_text = "unknown" if age is None else f"{int(age)}s"
            raise PaperOrderError(
                f"Refusing MARKET fill on a stale quote for {symbol}: quote age "
                f"{age_text} exceeds {QUOTE_FRESHNESS_TTL_SECONDS}s. "
                "Refresh public crypto data first (crypto_refresh_public)."
            )
    exposure_price = _exposure_price(order_type, price, limit_price, stop_price)
    notional = quantity * exposure_price
    fee = (notional * FEE_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if side == "BUY" and notional + fee > cash:
        raise PaperOrderError("Insufficient paper cash")

    now = _utc_now()
    order = {
        "order_id": f"paper-{uuid4().hex[:12]}",
        "symbol": symbol,
        "side": side,
        "type": order_type,
        "quantity": _amount(quantity),
        "limit_price": _money(limit_price) if limit_price is not None else None,
        "stop_price": _money(stop_price) if stop_price is not None else None,
        "status": "WORKING",
        "reason": "Paper order accepted",
        "rationale": clean_rationale(request.get("rationale")),
        "created_at": now,
        **_quote_event_fields(quote_snapshot),
    }
    paper_state["orders"].append(order)

    if order_type == "MARKET":
        fill_price, fill_basis = _fill_price_for_side(
            side, price, _side_prices_from_rows(market["rows"]).get(symbol)
        )
        fill_notional = quantity * fill_price
        fill_fee = (fill_notional * FEE_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if side == "BUY" and fill_notional + fill_fee > cash:
            raise PaperOrderError("Insufficient paper cash")
        _apply_fill(
            paper_state, order, quantity, fill_price, fill_fee, now, quote_snapshot,
            fill_basis=fill_basis,
        )

    paper_state["account"]["updated_at"] = now
    paper_state["ledger"].append(
        {
            "event_id": f"ledger-{uuid4().hex[:12]}",
            "order_id": order["order_id"],
            "event": order["status"],
            "recorded_at": now,
            **_quote_event_fields(quote_snapshot),
        }
    )
    paper_state["account"] = _account_with_equity(paper_state, prices)
    return paper_state, order


def cancel_paper_order(
    state: dict[str, Any],
    order_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    paper_state = normalize_paper_state(copy.deepcopy(state))
    order_key = str(order_id or "").strip()
    if not order_key:
        raise PaperOrderError("Order id is required")
    order = next(
        (entry for entry in paper_state["orders"] if str(entry.get("order_id")) == order_key),
        None,
    )
    if order is None:
        raise PaperOrderError("Unknown paper order id")
    if str(order.get("status")) != "WORKING":
        raise PaperOrderError("Only WORKING paper orders can be cancelled")
    now = _utc_now()
    order["status"] = "CANCELLED"
    order["reason"] = "Cancelled locally"
    paper_state["account"]["updated_at"] = now
    paper_state["ledger"].append(
        {
            "event_id": f"ledger-{uuid4().hex[:12]}",
            "order_id": order_key,
            "event": "CANCELLED",
            "recorded_at": now,
        }
    )
    return paper_state, order


PROCESS_NOTE = (
    "Resting orders trigger on the last trade price and fill by crossing the "
    "current spread (BUY at ask, SELL at bid; last price when no book is "
    "available). When cached closed candles cover the gap since the order was "
    "placed, the price PATH is also checked: a LIMIT touched by a candle's "
    "range fills at the limit price, a STOP touched fills at that candle's "
    "close (never at the stop level itself — stop fills are not granted the "
    "optimistic price); STOP_LIMIT stays trigger-at-processing only. Stale "
    "quotes skip their orders instead of filling."
)


def _path_trigger(
    order: dict[str, Any],
    candles: list[dict[str, Any]],
) -> tuple[Decimal, str] | None:
    """First closed candle since order creation whose range triggers the order.

    LIMIT fills at the limit price (the resting order sat at that level, so
    a touch fills it at exactly the limit — never better). STOP fills at the
    triggering candle's close: granting the stop level itself would price the
    fill optimistically in exactly the adverse move the stop exists for.
    STOP_LIMIT is excluded from path fills (two levels against one candle
    range is guesswork) and keeps trigger-at-processing semantics.
    """
    order_type = str(order.get("type"))
    side = str(order.get("side"))
    if order_type not in {"LIMIT", "STOP"}:
        return None
    created_raw = str(order.get("created_at", ""))
    try:
        created = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    level_raw = order.get("limit_price") if order_type == "LIMIT" else order.get("stop_price")
    try:
        level = Decimal(str(level_raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    for candle in candles:
        if not isinstance(candle, dict) or not candle.get("closed", True):
            continue
        closed_raw = str(candle.get("closed_at", ""))
        try:
            closed_at = datetime.fromisoformat(closed_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=UTC)
        if closed_at <= created:
            continue
        # A bar already trading when the order was placed holds prices from before
        # it existed: only a bar that opened after it can fill it.
        opened_raw = str(candle.get("opened_at") or "")
        try:
            opened_at = datetime.fromisoformat(opened_raw.replace("Z", "+00:00"))
        except ValueError:
            opened_at = None
        if opened_at is not None:
            if opened_at.tzinfo is None:
                opened_at = opened_at.replace(tzinfo=UTC)
            if opened_at < created:
                continue
        try:
            low = Decimal(str(candle.get("low")))
            high = Decimal(str(candle.get("high")))
            close = Decimal(str(candle.get("close")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if order_type == "LIMIT":
            touched = low <= level if side == "BUY" else high >= level
            if touched:
                return level, (
                    f"candle path {closed_raw} touched limit {_money(level)} "
                    f"(low {_money(low)} / high {_money(high)}); filled at the limit price"
                )
        else:
            touched = high >= level if side == "BUY" else low <= level
            if touched:
                return close, (
                    f"candle path {closed_raw} triggered stop {_money(level)} "
                    f"(low {_money(low)} / high {_money(high)}); filled at that "
                    f"candle's close {_money(close)}"
                )
    return None


def _side_prices_from_rows(rows: list[dict[str, str]]) -> dict[str, dict[str, Decimal | None]]:
    books: dict[str, dict[str, Decimal | None]] = {}
    for row in rows:
        symbol = str(row.get("symbol", ""))
        if not symbol:
            continue
        entry: dict[str, Decimal | None] = {}
        for key in ("bid", "ask"):
            try:
                value = Decimal(str(row.get(key)))
                entry[key] = value if value > 0 else None
            except (InvalidOperation, TypeError, ValueError):
                entry[key] = None
        books[symbol] = entry
    return books


# A book side further than this from the last price is mixed-vintage data
# (e.g. a cached depth ladder next to a newer candle close), not a real
# spread; trusting it would fill at a phantom level — same family as the
# stale-quote bug.
BOOK_BAND_PCT = Decimal("2")


def _fill_price_for_side(
    side: str,
    last_price: Decimal,
    book: dict[str, Decimal | None] | None,
) -> tuple[Decimal, str]:
    """A market fill crosses the spread: BUY pays the ask, SELL hits the bid.

    Filling at the last trade price flatters every fill by half the spread —
    the same direction of optimism as the stale-quote bug, just smaller.
    When the book side is missing the fill uses the last price and says so;
    when the book side is more than BOOK_BAND_PCT away from the last price
    the book is treated as inconsistent data and refused the same way.
    """
    if book:
        side_price = book.get("ask") if side == "BUY" else book.get("bid")
        if side_price is not None and last_price > 0:
            deviation_pct = abs(side_price / last_price - 1) * 100
            if deviation_pct <= BOOK_BAND_PCT:
                return side_price, "ask" if side == "BUY" else "bid"
            return last_price, "last_price_book_out_of_band"
    return last_price, "last_price_no_book"


def _trigger_reason(order: dict[str, Any], price: Decimal) -> str | None:
    """Why this WORKING order fills at `price` now — None means keep resting."""
    side = str(order.get("side"))
    order_type = str(order.get("type"))
    limit = order.get("limit_price")
    stop = order.get("stop_price")
    limit_ok = (
        limit is not None
        and (price <= Decimal(limit) if side == "BUY" else price >= Decimal(limit))
    )
    stop_ok = (
        stop is not None
        and (price >= Decimal(stop) if side == "BUY" else price <= Decimal(stop))
    )
    if order_type == "LIMIT" and limit_ok:
        return f"limit {limit} satisfied at market {_money(price)}"
    if order_type == "STOP" and stop_ok:
        return f"stop {stop} triggered at market {_money(price)}"
    if order_type == "STOP_LIMIT" and stop_ok and limit_ok:
        return f"stop {stop} triggered and limit {limit} satisfied at market {_money(price)}"
    return None


def process_paper_orders(
    state: dict[str, Any],
    market_cache: dict[str, Any] | None = None,
    detail_cache: dict[str, Any] | None = None,
    *,
    candles_by_symbol: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check every WORKING order against the current fresh quote and fill
    the ones whose trigger condition holds.

    Until this existed a resting LIMIT/STOP order could never fill at all —
    it rested forever, which made "the book supports LIMIT orders" quietly
    false. Same honesty rules as MARKET submits: the freshness gate applies
    per symbol (stale quote -> the order is skipped, not filled), fills use
    the current market price (never the limit price itself), and an order
    that cannot fill safely (cash, position) stays WORKING with the reason
    reported instead of being silently dropped.
    """
    paper_state = normalize_paper_state(copy.deepcopy(state))
    detail = crypto_detail_payload(detail_cache or {})
    market = markets_payload(default_markets_layout(), market_cache or {}, detail)
    market = _market_with_detail_fallback(market, detail)
    prices = _prices_from_rows(market["rows"])
    side_books = _side_prices_from_rows(market["rows"])

    filled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    now = _utc_now()
    for order in paper_state["orders"]:
        if str(order.get("status")) != "WORKING":
            continue
        symbol = str(order.get("symbol"))
        price = prices.get(symbol)
        quote_snapshot = _quote_snapshot(symbol, market, detail)
        age = _quote_age_seconds(quote_snapshot["retrieved_at"])
        if price is None or age is None or age > QUOTE_FRESHNESS_TTL_SECONDS:
            age_text = "unknown" if age is None else f"{int(age)}s"
            skipped.append(
                {
                    "order_id": order["order_id"],
                    "reason": (
                        f"quote for {symbol} is stale (age {age_text}, limit "
                        f"{QUOTE_FRESHNESS_TTL_SECONDS}s); refresh first "
                        "(crypto_refresh_public)"
                    ),
                }
            )
            continue
        trigger = _trigger_reason(order, price)
        path_fill: tuple[Decimal, str] | None = None
        if trigger is None and candles_by_symbol:
            path_fill = _path_trigger(order, candles_by_symbol.get(symbol) or [])
        if trigger is None and path_fill is None:
            continue
        quantity = Decimal(order["quantity"])
        if path_fill is not None:
            fill_price, trigger = path_fill
            fill_basis = (
                "path_limit_price" if str(order.get("type")) == "LIMIT" else "path_candle_close"
            )
        else:
            fill_price, fill_basis = _fill_price_for_side(
                str(order["side"]), price, side_books.get(symbol)
            )
            # The trigger tested the last price; this is the price the book pays.
            limit_raw = order.get("limit_price")
            if limit_raw is not None:
                limit = Decimal(str(limit_raw))
                if fill_price > limit if order["side"] == "BUY" else fill_price < limit:
                    skipped.append(
                        {
                            "order_id": order["order_id"],
                            "reason": (
                                f"last price {_money(price)} satisfies limit {_money(limit)}, "
                                f"but the {fill_basis} is {_money(fill_price)}; order stays "
                                "WORKING rather than filling outside its limit"
                            ),
                        }
                    )
                    continue
        notional = quantity * fill_price
        fee = (notional * FEE_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if order["side"] == "BUY" and notional + fee > Decimal(paper_state["account"]["cash"]):
            skipped.append(
                {
                    "order_id": order["order_id"],
                    "reason": "insufficient paper cash at processing time; order stays WORKING",
                }
            )
            continue
        held = Decimal(
            paper_state["positions"].get(symbol, {}).get("quantity", "0")
        )
        if order["side"] == "SELL" and quantity > held:
            skipped.append(
                {
                    "order_id": order["order_id"],
                    "reason": "position is smaller than the resting quantity; order stays WORKING",
                }
            )
            continue
        _apply_fill(
            paper_state, order, quantity, fill_price, fee, now, quote_snapshot,
            fill_basis=fill_basis,
        )
        order["reason"] = f"Resting order filled: {trigger}"
        paper_state["ledger"].append(
            {
                "event_id": f"ledger-{uuid4().hex[:12]}",
                "order_id": order["order_id"],
                "event": "FILLED",
                "recorded_at": now,
                **_quote_event_fields(quote_snapshot),
            }
        )
        filled.append(
            {
                "order_id": order["order_id"],
                "symbol": symbol,
                "side": order["side"],
                "type": order["type"],
                "quantity": order["quantity"],
                "fill_price": _money(fill_price),
                "fill_basis": fill_basis,
                "trigger": trigger,
            }
        )

    paper_state["account"]["updated_at"] = now
    paper_state["account"] = _account_with_equity(paper_state, prices)
    still_working = sum(
        1 for order in paper_state["orders"] if order["status"] == "WORKING"
    )
    report = {
        "as_of": now,
        "filled": filled,
        "skipped": skipped,
        "open_orders_remaining": still_working,
        "note": PROCESS_NOTE,
        "safety": {"paper_only": True, "live_execution": "disabled"},
    }
    return paper_state, report


def _apply_fill(
    state: dict[str, Any],
    order: dict[str, Any],
    quantity: Decimal,
    price: Decimal,
    fee: Decimal,
    filled_at: str,
    quote_snapshot: dict[str, str],
    *,
    fill_basis: str = "last_price_no_book",
) -> None:
    symbol = order["symbol"]
    cash = Decimal(state["account"]["cash"])
    position = state["positions"].get(
        symbol,
        {"symbol": symbol, "quantity": "0", "avg_price": _money(price), "realized_pnl": "0.00"},
    )
    held_quantity = Decimal(position["quantity"])
    avg_price = Decimal(position["avg_price"])
    notional = quantity * price

    if order["side"] == "BUY":
        new_quantity = held_quantity + quantity
        new_avg = ((held_quantity * avg_price) + notional) / new_quantity
        state["account"]["cash"] = _money(cash - notional - fee)
        state["positions"][symbol] = {
            **position,
            "quantity": _amount(new_quantity),
            "avg_price": _money(new_avg),
        }
    else:
        new_quantity = held_quantity - quantity
        realized = (price - avg_price) * quantity
        state["account"]["cash"] = _money(cash + notional - fee)
        if new_quantity == 0:
            state["positions"].pop(symbol, None)
        else:
            state["positions"][symbol] = {
                **position,
                "quantity": _amount(new_quantity),
                "realized_pnl": _money(Decimal(position.get("realized_pnl", "0")) + realized),
            }

    order["status"] = "FILLED"
    order["reason"] = "Paper market fill"
    order["fill_basis"] = fill_basis
    fill = {
        "fill_id": f"fill-{uuid4().hex[:12]}",
        "order_id": order["order_id"],
        "symbol": symbol,
        "side": order["side"],
        "quantity": _amount(quantity),
        "price": _money(price),
        "fee": _money(fee),
        "fill_basis": fill_basis,
        "filled_at": filled_at,
        **_quote_event_fields(quote_snapshot),
    }
    state["fills"].append(fill)


def _account_with_equity(state: dict[str, Any], prices: dict[str, Decimal]) -> dict[str, Any]:
    account = dict(state["account"])
    equity = Decimal(account["cash"])
    for symbol, position in state["positions"].items():
        equity += Decimal(position["quantity"]) * prices.get(symbol, Decimal(position["avg_price"]))
    account["equity"] = _money(equity)
    return account


def _prices_from_rows(rows: list[dict[str, str]]) -> dict[str, Decimal]:
    prices: dict[str, Decimal] = {}
    for row in rows:
        try:
            prices[row["symbol"]] = Decimal(row["price"])
        except (InvalidOperation, KeyError):
            continue
    return prices


def _watchlist_from_market_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    watchlist = []
    for row in rows:
        watchlist.append(
            {
                "symbol": str(row.get("symbol", "")),
                "price": str(row.get("price", "N/A")),
                "chg": str(row.get("chg", "N/A")),
                "chg_pct": str(row.get("chg_pct", "N/A")),
                "source": str(row.get("source", "")),
                "state": str(row.get("state", "")),
                "provider_id": str(row.get("provider_id", "")),
                "retrieved_at": str(row.get("retrieved_at", "")),
            }
        )
    return watchlist


QUOTE_FRESHNESS_TTL_SECONDS = 900


def _quote_age_seconds(retrieved_at: str) -> float | None:
    """Seconds since the quote was captured; None when the stamp is unusable."""
    raw = str(retrieved_at or "").strip()
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return (datetime.now(tz=UTC) - stamp).total_seconds()


def _quote_snapshot(symbol: str, market: dict[str, Any], detail: dict[str, Any]) -> dict[str, str]:
    market_status = market.get("status") if isinstance(market.get("status"), dict) else {}
    detail_status = detail.get("status") if isinstance(detail.get("status"), dict) else {}
    row = next(
        (
            item
            for item in market.get("rows", [])
            if isinstance(item, dict) and str(item.get("symbol", "")).upper() == symbol
        ),
        {},
    )
    depth = detail.get("depth") if isinstance(detail.get("depth"), dict) else {}
    bids = [item for item in depth.get("bids", []) if isinstance(item, dict)] if isinstance(depth, dict) else []
    asks = [item for item in depth.get("asks", []) if isinstance(item, dict)] if isinstance(depth, dict) else []
    source = str(row.get("source") or detail_status.get("source") or market_status.get("source") or "")
    state = str(row.get("state") or detail_status.get("state") or market_status.get("state") or "")
    provider_id = str(row.get("provider_id") or detail_status.get("provider_id") or market_status.get("provider_id") or "")
    retrieved_at = str(
        row.get("retrieved_at")
        or detail_status.get("last_update")
        or market_status.get("last_update")
        or "not refreshed"
    )
    cache_path = str(
        row.get("cache_path")
        or market_status.get("cache_path")
        or f"market_data/crypto/{symbol}/{detail_status.get('timeframe') or '15m'}.json"
    )
    # A cached row keeps the state it had WHEN CAPTURED ("live"). Carrying
    # that forward past the freshness TTL is a lie an agent will act on
    # (2026-07-17 dogfood: a MARKET order filled at a 7-day-old "live" quote).
    age = _quote_age_seconds(retrieved_at)
    if state == "live" and (age is None or age > QUOTE_FRESHNESS_TTL_SECONDS):
        state = "stale_cache"
    return {
        "symbol": symbol,
        "price": str(row.get("price") or "N/A"),
        "bid": str(row.get("bid") or (bids[0].get("price") if bids else "N/A")),
        "ask": str(row.get("ask") or (asks[0].get("price") if asks else "N/A")),
        "source": source,
        "state": state,
        "provider_id": provider_id,
        "retrieved_at": retrieved_at,
        "cache_path": cache_path,
        "timeframe": str(detail_status.get("timeframe") or "15m"),
        "paper_only": "true",
    }


def _quote_event_fields(snapshot: dict[str, str]) -> dict[str, str]:
    return {
        "quote_price": snapshot["price"],
        "quote_source": snapshot["source"],
        "quote_state": snapshot["state"],
        "quote_provider_id": snapshot["provider_id"],
        "quote_retrieved_at": snapshot["retrieved_at"],
        "quote_cache_path": snapshot["cache_path"],
    }


def _chart_from_candles(candles: list[dict[str, Any]], detail: dict[str, Any]) -> dict[str, Any]:
    detail_status = detail.get("status") if isinstance(detail.get("status"), dict) else {}
    rows = [row for row in candles[-40:] if isinstance(row, dict)]
    closes: list[Decimal] = []
    for row in rows:
        try:
            closes.append(Decimal(str(row.get("close"))))
        except (InvalidOperation, ValueError):
            continue
    return {
        "symbol": str(detail_status.get("symbol") or "BTCUSDT"),
        "timeframe": str(detail_status.get("timeframe") or "15m"),
        "source": str(detail_status.get("source") or "public_provider_unavailable"),
        "state": str(detail_status.get("state") or "unavailable"),
        "provider_id": str(detail_status.get("provider_id") or ""),
        "retrieved_at": str(detail_status.get("last_update") or "not refreshed"),
        "point_count": len(rows),
        "min_close": _money(min(closes)) if closes else "N/A",
        "max_close": _money(max(closes)) if closes else "N/A",
        "candles": rows,
    }


def _market_with_detail_fallback(market: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
    status = market.get("status") if isinstance(market.get("status"), dict) else {}
    detail_status = detail.get("status") if isinstance(detail.get("status"), dict) else {}
    candles = detail.get("candles") if isinstance(detail.get("candles"), list) else []
    if (
        status.get("source") not in {"offline_fixture", "public_provider_unavailable"}
        and status.get("state") not in {"offline", "unavailable"}
    ) or not candles:
        return market

    latest = candles[-1]
    symbol = str(detail_status.get("symbol") or "BTCUSDT")
    rows = [dict(row) for row in market.get("rows", []) if isinstance(row, dict)]
    replacement = {
        "symbol": symbol,
        "price": str(latest.get("close", "")),
        "chg": "0",
        "chg_pct": "0",
        "high": str(latest.get("high", "")),
        "low": str(latest.get("low", "")),
        "vol": str(latest.get("volume", "")),
        "bid": str(latest.get("close", "")),
        "ask": str(latest.get("close", "")),
        "open": str(latest.get("open", "")),
        "name": symbol,
        "source": str(detail_status.get("source") or "public_crypto_detail"),
        "state": str(detail_status.get("state") or "stale"),
        "provider_id": str(detail_status.get("provider_id") or ""),
        "retrieved_at": str(detail_status.get("last_update") or "not refreshed"),
        "cache_path": f"market_data/crypto/{symbol}/{detail_status.get('timeframe') or '15m'}.json",
    }
    replaced = False
    for index, row in enumerate(rows):
        if row.get("symbol") == symbol:
            rows[index] = {**row, **replacement}
            replaced = True
            break
    if not replaced:
        rows.insert(0, replacement)
    return {
        **market,
        "status": {
            "source": str(detail_status.get("source") or "public_crypto_detail"),
            "state": str(detail_status.get("state") or "stale"),
            "last_update": str(detail_status.get("last_update") or "not refreshed"),
            "message": "Using public crypto detail cache for route price fallback.",
            "provider_id": str(detail_status.get("provider_id") or ""),
            "cache_path": f"market_data/crypto/{symbol}/{detail_status.get('timeframe') or '15m'}.json",
            "fallback_used": True,
        },
        "rows": rows,
    }


def _paper_price(
    symbol: str,
    prices: dict[str, Decimal],
    limit_price: Decimal | None,
) -> Decimal:
    if symbol in prices:
        return prices[symbol]
    if limit_price is not None:
        return limit_price
    raise PaperOrderError("No paper price available")


def _exposure_price(
    order_type: str,
    market_price: Decimal,
    limit_price: Decimal | None,
    stop_price: Decimal | None,
) -> Decimal:
    if order_type == "MARKET":
        return market_price
    if order_type in {"LIMIT", "STOP_LIMIT"} and limit_price is not None:
        return limit_price
    if order_type == "STOP" and stop_price is not None:
        return max(market_price, stop_price)
    return market_price


def _depth_from_prices(prices: dict[str, Decimal]) -> dict[str, list[dict[str, str]]]:
    btc_price = prices.get("BTCUSDT", Decimal("0"))
    if btc_price <= 0:
        return {"bids": [], "asks": []}
    return {
        "bids": [{"price": _money(btc_price * Decimal("0.999")), "quantity": "0.50"}],
        "asks": [{"price": _money(btc_price * Decimal("1.001")), "quantity": "0.50"}],
    }


def _normalize_symbol(raw_symbol: Any) -> str:
    symbol = "".join(ch for ch in str(raw_symbol).upper() if ch.isalnum())
    if symbol not in SUPPORTED_SYMBOLS:
        raise PaperOrderError("Unsupported paper symbol")
    return symbol


def _positive_decimal(raw_value: Any, label: str) -> Decimal:
    try:
        value = Decimal(str(raw_value))
    except InvalidOperation as exc:
        raise PaperOrderError(f"{label} must be numeric") from exc
    if not value.is_finite():
        raise PaperOrderError(f"{label} must be finite")
    if value <= 0:
        raise PaperOrderError(f"{label} must be positive")
    if value > Decimal("1000000000"):
        raise PaperOrderError(f"{label} is too large")
    return value


def _optional_price(raw_value: Any) -> Decimal | None:
    if raw_value in (None, ""):
        return None
    return _positive_decimal(raw_value, "Price")


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _amount(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP).normalize())


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")
