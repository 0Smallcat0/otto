"""Defects an outside reviewer reproduced on 2026-12-23, each pinned by its own test."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from market_fixtures import fake_binance_tickers

from otto.local_terminal import alpha_vantage_data, backtest, server, storage
from otto.local_terminal.crypto import place_paper_order, process_paper_orders
from otto.local_terminal.equity_paper import (
    TW_BOOK,
    US_BOOK,
    EquityOrderError,
    default_equity_paper_state,
    default_tw_equity_paper_state,
    place_equity_paper_order,
    process_equity_paper_orders,
)
from otto.local_terminal.markets import default_markets_layout, markets_payload

HOME = "http://127.0.0.1:8765"


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(server, "STORE", storage.LocalStateStore(root=tmp_path))
    return TestClient(server.create_app(), base_url=HOME)


# ---- another web page must not drive the terminal ----


def test_a_foreign_web_page_cannot_write(client) -> None:
    for origin in ("http://evil.example", "null", "http://127.0.0.1:9999"):
        refused = client.post("/api/crypto/reset", headers={"Origin": origin})
        assert refused.status_code == 403, origin
    own = client.post("/api/portfolio/create", json={"name": "mine"}, headers={"Origin": HOME})
    assert own.status_code == 200
    # a local program (the MCP server, curl) sends no Origin at all
    assert client.post("/api/portfolio/create", json={"name": "cli"}).status_code == 200


def test_a_rebound_host_name_cannot_read(client, monkeypatch) -> None:
    def health(host: str) -> int:
        return client.get("/api/health", headers={"Host": host}).status_code

    assert health("evil.example:8765") == 403
    assert health("localhost.evil.example") == 403
    for ours in ("127.0.0.1:8765", "localhost:5173", "[::1]:8765", "192.168.1.20:8765"):
        assert health(ours) == 200, ours
    monkeypatch.setenv("LOCAL_TERMINAL_ALLOWED_HOSTS", "study-pc, other")
    assert health("study-pc:8765") == 200


# ---- two writers at once ----


def test_parallel_writes_are_all_kept(client) -> None:
    def create(i: int) -> int:
        return client.post("/api/portfolio/create", json={"name": f"P{i:02d}"}).status_code

    with ThreadPoolExecutor(12) as pool:
        assert set(pool.map(create, range(24))) == {200}
    stored = str(client.get("/api/portfolio").json())
    assert [i for i in range(24) if f"P{i:02d}" not in stored] == []


def test_a_slow_refresh_holds_up_neither_an_order_nor_a_read(client) -> None:
    with server._REFRESH_WRITE_LOCK:
        done: list[int] = []
        worker = threading.Thread(
            target=lambda: done.extend(
                [
                    client.get("/api/portfolio").status_code,
                    client.post("/api/portfolio/create", json={"name": "x"}).status_code,
                ]
            ),
            daemon=True,
        )
        worker.start()
        worker.join(20)
        assert done == [200, 200]


def test_temporary_files_never_share_a_name(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(storage.time, "monotonic_ns", lambda: 1)  # one Windows clock tick
    assert len({storage._temporary_write_path(tmp_path / "state.json") for _ in range(50)}) == 50


# ---- a limit is a limit ----


def _crypto_cache() -> dict:
    return markets_payload(
        default_markets_layout(), {}, fetcher=fake_binance_tickers, refresh=True
    )["cache"]


def _limit_order(state: dict, cache: dict, side: str, limit: str) -> tuple[dict, dict]:
    request = {
        "symbol": "BTCUSDT",
        "side": side,
        "order_type": "LIMIT",
        "quantity": "0.01",
        "limit_price": limit,
    }
    return place_paper_order(state, request, cache)


def test_a_crypto_limit_never_fills_across_the_spread() -> None:
    cache = _crypto_cache()  # last 100, ask 100.50
    state, order = _limit_order({}, cache, "BUY", "100.20")
    state, report = process_paper_orders(state, cache)
    assert report["filled"] == []
    assert "outside its limit" in report["skipped"][0]["reason"]
    assert state["orders"][-1]["order_id"] == order["order_id"]
    assert state["orders"][-1]["status"] == "WORKING"


def test_a_bar_that_opened_before_the_order_cannot_fill_it() -> None:
    cache = _crypto_cache()
    state, _ = _limit_order({}, cache, "BUY", "95")
    now = datetime.now(tz=UTC)

    def bar(opened: datetime) -> dict:
        closed = opened + timedelta(hours=1)
        return {
            "opened_at": opened.isoformat(timespec="seconds"),
            "closed_at": closed.isoformat(timespec="seconds"),
            "open": "94", "low": "94", "high": "101", "close": "99", "closed": True,
        }

    straddling = {"BTCUSDT": [bar(now - timedelta(minutes=50))]}
    state, report = process_paper_orders(state, cache, candles_by_symbol=straddling)
    assert report["filled"] == []
    later = {"BTCUSDT": [bar(now + timedelta(minutes=1))]}
    _, report = process_paper_orders(state, cache, candles_by_symbol=later)
    assert report["filled"][0]["fill_price"] == "95.00"


def _quote(symbol: str, price: str, currency: str) -> dict:
    return {
        "symbol": symbol,
        "price": price,
        "currency": currency,
        "source": "test",
        "provider_id": "test",
        "date": "2026-12-22",
        "retrieved_at": datetime.now(tz=UTC).isoformat(timespec="seconds"),
    }


ODD_LOT = {"code": "2330", "price": "602.00", "bid": "601.00", "ask": "603.00"}


def _odd_lot_limit(limit: str, regular: str) -> tuple[dict, dict]:
    request = {
        "symbol": "2330.TW",
        "side": "BUY",
        "quantity": "10",
        "order_type": "LIMIT",
        "limit_price": limit,
    }
    return place_equity_paper_order(
        default_tw_equity_paper_state(),
        request,
        _quote("2330.TW", regular, "TWD"),
        TW_BOOK,
        odd_lot_row=ODD_LOT,
    )


def test_an_odd_lot_limit_holds_against_the_odd_lot_price() -> None:
    state, order = _odd_lot_limit("601.00", "600.00")  # regular 600, odd-lot ask 603
    assert order["status"] == "WORKING"
    assert state["fills"] == []

    rows = [_quote("2330.TW", "600.00", "TWD")]
    state, report = process_equity_paper_orders(
        state, rows, TW_BOOK, odd_lot_rows={"2330": ODD_LOT}
    )
    assert report["filled"] == []
    assert "outside its limit" in report["skipped"][0]["reason"]

    state, order = _odd_lot_limit("604.00", "600.00")
    assert order["status"] == "FILLED"
    assert state["fills"][-1]["price"] == "603.00"


def test_the_order_says_which_day_its_quote_is_from() -> None:
    state, order = place_equity_paper_order(
        default_equity_paper_state(),
        {"symbol": "AAPL", "side": "BUY", "quantity": "1"},
        _quote("AAPL", "200.00", "USD"),
        US_BOOK,
    )
    assert order["quote_date"] == state["fills"][-1]["quote_date"] == "2026-12-22"


# ---- prices under a cent ----


def test_a_sub_cent_share_keeps_its_cost() -> None:
    state = default_equity_paper_state()
    row = _quote("PENNY", "0.0049", "USD")
    for side, quantity in (("BUY", "2000000"), ("SELL", "1000000")):
        state, _ = place_equity_paper_order(
            state, {"symbol": "PENNY", "side": side, "quantity": quantity}, row, US_BOOK
        )
    assert Decimal(state["positions"]["PENNY"]["avg_price"]) == Decimal("0.0049")
    assert Decimal(state["positions"]["PENNY"]["realized_pnl"]) == 0


@pytest.mark.parametrize("quantity", ["NaN", "Infinity", "1e30", "0.00002"])
def test_a_quantity_that_is_no_order_is_refused(quantity: str) -> None:
    with pytest.raises(EquityOrderError):
        place_equity_paper_order(
            default_equity_paper_state(),
            {"symbol": "AAPL", "side": "BUY", "quantity": quantity},
            _quote("AAPL", "200.00", "USD"),
            US_BOOK,
        )


# ---- the scorecard and the statistics ----


def test_a_caller_cannot_name_its_own_strike(client, monkeypatch) -> None:
    prices: dict[str, str | None] = {"AAPL": "200", "SPY": "500"}
    monkeypatch.setattr(
        server,
        "_yahoo_quote_snapshot_payload_from_store",
        lambda *, refresh=False, symbols=None: {
            "quotes": [{"symbol": s, "price": prices.get(s)} for s in symbols or []]
        },
    )
    body = {
        "symbol": "AAPL",
        "stance": "accumulate",
        "thesis": "a strike of 1 would score +19,900%",
        "ref_price": 1,
        "benchmark_price": 99999,
    }
    call = client.post("/api/research/call", json=body).json()["call"]
    assert call["ref_price"] == "200"
    assert "99999" not in str(call)
    prices["AAPL"] = None  # no quote: refused, the typed price is no fallback
    assert client.post("/api/research/call", json=body).status_code == 400


def test_sharpe_reads_the_equity_not_its_rounded_text() -> None:
    # +0.004% and -0.002% a bar both print as 0.00%
    equity = [Decimal("10000")]
    for i in range(400):
        equity.append(equity[-1] * (Decimal("1.00004") if i % 2 else Decimal("0.99998")))
    points = [
        {"closed_at": f"t{i}", "equity": str(value.quantize(Decimal("0.01")))}
        for i, value in enumerate(equity)
    ]
    metrics = backtest._risk_metrics(backtest._returns_curve(points), [], len(points), "15m")
    assert Decimal(str(metrics["sharpe_ratio"])) > 1


@pytest.mark.parametrize("prices", [[], ["1", "0", "1"], ["1", "-2", "1"]])
def test_a_backtest_refuses_prices_nothing_trades_at(prices: list[str]) -> None:
    config = {"initial_cash": "10000", "fee_rate": "0.001", "slippage_bps": "10"}
    candles = [{"open": price, "close": price, "closed": True} for price in prices]
    with pytest.raises(backtest.BacktestError):
        backtest._run_long_flat_strategy(config, candles, None, lambda *_: None, lambda _: {})


# ---- what leaves the terminal ----


def test_a_provider_message_does_not_repeat_the_key() -> None:
    message = alpha_vantage_data._safe_message(
        "We have detected your API key as AB12CD34EF56GH78 and our standard rate limit is 25"
    )
    assert "AB12CD34EF56GH78" not in message
    assert "rate limit is 25" in message
