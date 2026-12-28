"""Angel One NSE paper mode: read-only client, holdings, grammar, INR sizing, IST, paper-only."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from pitcall import angelone
from pitcall.angelone import ALLOWED, AngelError, ReadOnlyAngel, parse_holdings, token_map, totp
from pitcall.commands import format_line, parse_line
from pitcall.desk import Desk
from pitcall.hear import Context, understand
from pitcall.market import make_feed
from pitcall.market.nse import AngelOneFeed, NseSimFeed, read_holdings_file, session_state
from pitcall.market.symbols import canonical, find_symbol, set_market
from pitcall.risk.limits import Limits
from pitcall.risk.sizing import size_trade
from pitcall import words

IST = ZoneInfo("Asia/Kolkata")
SECRET = base64.b32encode(b"12345678901234567890").decode()
CREDS = {"api_key": "k", "client_code": "c", "mpin": "m", "totp_secret": SECRET}

MASTER = [
    {"token": "2885", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "11536", "symbol": "TCS-EQ", "name": "TCS", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "1594", "symbol": "INFY-EQ", "name": "INFY", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "1333", "symbol": "HDFCBANK-EQ", "name": "HDFCBANK", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "500325", "symbol": "RELIANCE", "name": "RELIANCE", "exch_seg": "BSE", "instrumenttype": ""},
]
HOLDINGS = {
    "status": True,
    "data": {
        "holdings": [
            {
                "tradingsymbol": "RELIANCE-EQ",
                "exchange": "NSE",
                "isin": "INE002A01018",
                "quantity": 10,
                "t1quantity": 0,
                "averageprice": 1400.0,
                "symboltoken": "2885",
            },
            {
                "tradingsymbol": "TCS-EQ",
                "exchange": "NSE",
                "isin": "INE467B01029",
                "quantity": 4,
                "t1quantity": 1,
                "averageprice": 3100.0,
                "symboltoken": "11536",
            },
            {
                "tradingsymbol": "INFY-EQ",
                "exchange": "NSE",
                "isin": "INE009A01021",
                "quantity": 20,
                "averageprice": 1500.0,
                "symboltoken": "1594",
            },
        ],
        "totalholding": {},
    },
}
LTP = {"2885": 1410.0, "11536": 3120.0, "1594": 1490.0, "1333": 1650.0}


@pytest.fixture(autouse=True)
def crypto_after():
    yield
    set_market("crypto")


@pytest.fixture
def nse():
    set_market("nse")


def ist(y, mo, d, h, mi) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=IST).timestamp()


class FakeAngel:
    """MockTransport standing in for SmartAPI. Records every request path."""

    def __init__(self, now: float):
        self.calls: list[tuple[str, str]] = []
        self.now = now

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        if req.url.host.startswith("margincalculator"):
            return httpx.Response(200, json=MASTER)
        if path.endswith("loginByPassword"):
            body = json.loads(req.content)
            assert body["totp"] == totp(SECRET, self.now)
            return httpx.Response(200, json={"status": True, "data": {"jwtToken": "jwt", "feedToken": "f"}})
        if path.endswith("logout"):
            return httpx.Response(200, json={"status": True, "data": ""})
        if path.endswith("getAllHolding"):
            return httpx.Response(200, json=HOLDINGS)
        if path.endswith("getRMS"):
            return httpx.Response(200, json={"status": True, "data": {"availablecash": "25000.50"}})
        if path.endswith("quote"):
            toks = json.loads(req.content)["exchangeTokens"]["NSE"]
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {
                        "fetched": [{"symbolToken": t, "ltp": LTP[t], "close": LTP[t]} for t in toks if t in LTP],
                        "unfetched": [],
                    },
                },
            )
        if path.endswith("getCandleData"):
            body = json.loads(req.content)
            step = {"FIFTEEN_MINUTE": 900, "ONE_HOUR": 3600, "ONE_DAY": 86400}[body["interval"]]
            end = ist(2026, 12, 28, 15, 30)
            rows = []
            for i in range(400, 0, -1):
                t = end - i * step
                px = 1400 + (i % 7)
                rows.append([datetime.fromtimestamp(t, IST).isoformat(), px, px + 5, px - 5, px + 1, 1000])
            return httpx.Response(200, json={"status": True, "data": rows})
        return httpx.Response(404, json={"status": False})


def mock_client(fake) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(fake))


# ---- client ----


def test_totp_matches_rfc6238_sha1_vector():
    # RFC 6238 appendix B, SHA-1, T = 59 s, 8 digits 94287082 -> 6 digits 287082
    assert totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=59) == "287082"


def test_only_read_routes_are_allowed():
    paths = " ".join(p for _, p in ALLOWED).lower()
    for bad in ("placeorder", "modifyorder", "cancelorder", "gtt", "convertposition"):
        assert bad not in paths


def test_no_order_route_anywhere_in_the_package():
    root = Path(angelone.__file__).parent
    for f in root.rglob("*.py"):
        text = f.read_text(encoding="utf-8").lower()
        for bad in ("placeorder", "modifyorder", "cancelorder", "createrule", "/gtt"):
            assert bad not in text, f"{f.name} mentions {bad}"


def test_client_refuses_a_route_outside_the_read_list():
    async def run():
        c = ReadOnlyAngel(CREDS, client=mock_client(lambda r: httpx.Response(200, json={})))
        with pytest.raises(PermissionError):
            await c._send("POST", "/rest/secure/angelbroking/order/v1/placeOrder", {})

    asyncio.run(run())


def test_errors_never_carry_credentials():
    def boom(req):
        return httpx.Response(403, json={"errorcode": "AB1004", "message": "x"})

    async def run():
        c = ReadOnlyAngel(CREDS, client=mock_client(boom))
        with pytest.raises(AngelError) as e:
            await c.login()
        assert "HTTP 403" in str(e.value) and "AB1004" in str(e.value)
        assert "k" != str(e.value) and SECRET not in str(e.value)

    asyncio.run(run())


def test_credentials_come_from_environment_names():
    env = {"ANGEL_API_KEY": "a", "ANGEL_CLIENT_CODE": "b", "ANGEL_MPIN": "c", "ANGEL_TOTP_SECRET": "d"}
    assert angelone.load_credentials(env, platform="linux") == CREDS | {
        "api_key": "a",
        "client_code": "b",
        "mpin": "c",
        "totp_secret": "d",
    }
    with pytest.raises(angelone.CredentialsMissing) as e:
        angelone.load_credentials({"ANGEL_API_KEY": "a"}, platform="linux")
    assert "ANGEL_MPIN" in str(e.value) and "ANGEL_API_KEY" not in str(e.value)


def test_parse_holdings_strips_eq_and_adds_t1():
    hs = parse_holdings(HOLDINGS["data"])
    assert [(h.symbol, h.quantity, h.average_price) for h in hs] == [
        ("RELIANCE", 10, 1400.0),
        ("TCS", 5, 3100.0),
        ("INFY", 20, 1500.0),
    ]
    assert parse_holdings(None) == [] and parse_holdings({"holdings": None}) == []


def test_token_map_prefers_nse_eq_rows():
    assert token_map(MASTER, ["RELIANCE", "TCS", "NOPE"]) == {"RELIANCE": "2885", "TCS": "11536"}


# ---- feed ----


def make_angel_feed(tmp_path, now, holdings_file=None):
    fake = FakeAngel(now)
    client = mock_client(fake)
    angel = ReadOnlyAngel(CREDS, client=client, now=lambda: now)
    feed = AngelOneFeed(holdings_file=holdings_file, cache_dir=tmp_path, client=client, angel=angel)
    feed.now = lambda: now
    return feed, fake


def test_angelone_feed_reads_holdings_quotes_and_candles(tmp_path, nse, monkeypatch):
    now = ist(2026, 12, 28, 11, 0)  # Monday, session open
    monkeypatch.setattr("pitcall.market.nse.time.time", lambda: now)
    feed, fake = make_angel_feed(tmp_path, now)

    async def run():
        note = await feed.start()
        assert "3 NSE shares" in note and "paper account" in note
        assert feed.symbols() == ["RELIANCE/INR", "TCS/INR", "INFY/INR"]
        assert feed.book.cash == pytest.approx(25000.50)
        q = await feed.quote("RELIANCE/INR")
        assert q.price == 1410.0 and now - q.t < 5
        bars = await feed.bars("TCS/INR", "1h", 300)
        assert len(bars) == 300 and bars[0].t < bars[-1].t
        assert all(b.t + 3600 <= now for b in bars)
        await feed.close()

    asyncio.run(run())
    assert (tmp_path / "OpenAPIScripMaster.json").is_file()
    assert set(fake.calls) <= ALLOWED | {("GET", "/OpenAPI_File/files/OpenAPIScripMaster.json")}


def test_closed_market_marks_prices_stale(tmp_path, nse, monkeypatch):
    now = ist(2026, 12, 27, 18, 0)  # Sunday evening
    monkeypatch.setattr("pitcall.market.nse.time.time", lambda: now)
    feed, _ = make_angel_feed(tmp_path, now)

    async def run():
        await feed.start()
        q = await feed.quote("INFY/INR")
        assert now - q.t > 3600  # older than any stale_data_seconds: new entries refused
        assert feed.market_status()["open"] is False and "weekend" in feed.market_status()["text"]

    asyncio.run(run())


def test_session_state_hours():
    assert session_state(ist(2026, 12, 28, 9, 15))[0] is True
    assert session_state(ist(2026, 12, 28, 15, 29))[0] is True
    assert session_state(ist(2026, 12, 28, 15, 30))[0] is False
    assert session_state(ist(2026, 12, 28, 9, 0))[0] is False
    assert "IST" in session_state(ist(2026, 12, 26, 12, 0))[1]


def test_holdings_file_json_and_yaml(tmp_path):
    y = tmp_path / "h.yaml"
    y.write_text("cash: 1000\nholdings:\n  - symbol: RELIANCE-EQ\n    quantity: 3\n    average_price: 100\n")
    j = tmp_path / "h.json"
    j.write_text(json.dumps([{"symbol": "tcs", "qty": 2, "avg_price": 50}]))
    a, b = read_holdings_file(y), read_holdings_file(j)
    assert a.cash == 1000 and a.holdings[0].symbol == "RELIANCE" and a.holdings[0].quantity == 3
    assert b.holdings[0].symbol == "TCS" and b.cash is None


# ---- grammar, sizing, money ----


def test_nse_symbols_and_phrases(nse):
    known = ["RELIANCE/INR", "TCS/INR", "INFY/INR", "HDFCBANK/INR", "ITC/INR", "M&M/INR"]
    ctx = Context(chart_symbol="RELIANCE/INR", positions={s: 5 for s in known}, known=known)
    assert canonical("reliance-eq") == "RELIANCE/INR"
    assert find_symbol("buy reliance", known)[0] == "RELIANCE/INR"
    cases = {
        "buy RELIANCE": "buy RELIANCE",
        "buy TCS risk 0.5%": "buy TCS risk 0.5%",
        "buy INFY inr 10000": "buy INFY inr 10000",
        "put ₹10,000 in infy": "buy INFY inr 10000",
        "buy 5 shares of ITC": "buy ITC qty 5",
        "close half my HDFCBANK": "close HDFCBANK 50%",
        "brief ITC": "brief ITC",
        "close half my M&M": "close M&M 50%",
    }
    for said, line in cases.items():
        assert understand(said, ctx).line == line, said
    assert format_line(parse_line("buy INFY inr 10000")) == "buy INFY inr 10000"


def test_crypto_grammar_unchanged():
    ctx = Context(chart_symbol="BTC/USDT", positions={}, known=["BTC/USDT"])
    assert understand("buy bitcoin, half a percent risk", ctx).line == "buy BTC risk 0.5%"
    assert format_line(parse_line("buy BTC usd 500")) == "buy BTC usd 500"


def test_whole_share_sizing_and_rupees(nse):
    s = size_trade(200000, 1400, 1350, Limits(), risk_pct=0.5)
    assert s.qty == 20.0  # 1000 / 50
    assert "₹" in s.log[0] and "$" not in " ".join(s.log)
    s2 = size_trade(200000, 1400, 1350, Limits(), notional=10000)
    assert s2.qty == 7.0
    assert words.usd(120400) == "₹1,20,400"
    assert words.usd(-12.4) == "-₹12.40"


def test_crypto_sizing_unchanged():
    s = size_trade(10000, 64000, 63000, Limits(), risk_pct=0.5)
    assert 0 < s.qty < 1
    assert words.usd(1200) == "$1,200"


# ---- desk: paper account seeded from holdings, paper journal ----


def test_paper_account_starts_with_holdings_and_journals_paper_fills(tmp_path, nse):
    f = tmp_path / "h.yaml"
    f.write_text(
        "cash: 50000\nholdings:\n"
        "  - {symbol: RELIANCE, quantity: 10, average_price: 1400}\n"
        "  - {symbol: HDFCBANK, quantity: 15, average_price: 1650}\n"
        "  - {symbol: ITC, quantity: 40, average_price: 420}\n"
    )

    async def run():
        feed, note = await make_feed("nse-sim", holdings_file=str(f))
        assert "made up" in note
        home = tmp_path / "home"
        desk = Desk(feed, home, limits=Limits(max_open_positions=40, max_position_pct=100))
        pos = desk.broker.account.positions
        assert set(pos) == {"RELIANCE/INR", "HDFCBANK/INR", "ITC/INR"}
        assert pos["HDFCBANK/INR"].qty == 15 and pos["HDFCBANK/INR"].avg_price == 1650
        assert desk.broker.account.cash == 50000
        assert desk.broker.account.starting_equity == 10 * 1400 + 15 * 1650 + 40 * 420 + 50000
        events = await desk.hear("close half my HDFCBANK")
        fill = [e for e in events if e["type"] == "fill"][0]
        assert fill["qty"] == 8 or fill["qty"] == 7
        assert float(fill["qty"]).is_integer()
        events = await desk.hear("short ITC")
        assert any("long only" in e.get("text", "") for e in events)
        assert desk.broker.position("ITC/INR").qty == 40
        snap = await desk.snapshot()
        assert snap["currency"] == "INR" and snap["market"]["text"]
        # Restart: the saved paper account is kept, not re-seeded.
        desk2 = Desk(feed, home, limits=Limits(max_open_positions=40, max_position_pct=100))
        assert desk2.broker.position("HDFCBANK/INR").qty == pos["HDFCBANK/INR"].qty
        rows = [json.loads(x) for x in (home / "journal.jsonl").read_text().splitlines()]
        assert any(r["type"] == "seed" for r in rows) and any(r["type"] == "fill" for r in rows)

    asyncio.run(run())


def test_nse_sim_needs_a_holdings_file():
    from pitcall.market.base import FeedError

    with pytest.raises(FeedError):
        NseSimFeed()


# ---- regression tests for Codex review findings ----


def test_angel_http_client_recovers_across_event_loops(tmp_path):
    angel = ReadOnlyAngel(credentials=CREDS)
    loops = []

    async def first():
        c1 = angel._http()
        loops.append(angel._client_loop)
        await angel.aclose_http()
        assert angel._client is None
        return c1

    c1 = asyncio.run(first())

    async def second():
        c2 = angel._http()
        assert c2 is not c1
        assert angel._client_loop is asyncio.get_running_loop()
        assert angel._client_loop is not loops[0]
        await angel.aclose_http()

    asyncio.run(second())


def test_seed_holdings_peak_uses_marked_equity_not_cost(tmp_path, nse):
    t = ist(2026, 12, 28, 11, 0)
    fake = FakeAngel(t)
    # Historical average price 2000 vs current LTP 1410 (-29.5%, past 15% kill switch).
    f = tmp_path / "h.yaml"
    f.write_text("cash: 10000\nholdings:\n  - {symbol: RELIANCE, quantity: 10, average_price: 2000}\n")

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        angel = ReadOnlyAngel(CREDS, client=client, now=lambda: t)
        feed = AngelOneFeed(holdings_file=str(f), cache_dir=tmp_path, client=client, angel=angel)
        feed.now = lambda: t
        await feed.start()
        desk = Desk(feed, tmp_path / "home", limits=Limits(max_open_positions=40, max_position_pct=100))
        pos = desk.broker.position("RELIANCE/INR")
        assert pos is not None and pos.avg_price == 2000.0
        # Peak starts at current marked equity (10 * 1410 + 10000 = 24100), not historical cost (30000).
        assert desk.broker.account.peak_equity == pytest.approx(24100.0)
        view, _, equity = await desk._account("RELIANCE/INR")
        assert equity == pytest.approx(24100.0)
        assert view.drawdown_pct == pytest.approx(0.0)
        assert not desk.broker.account.halted
        await client.aclose()

    asyncio.run(run())


def test_saved_paper_positions_remain_in_watchlist_after_real_sale(tmp_path, nse):
    t = ist(2026, 12, 28, 11, 0)
    fake = FakeAngel(t)
    # Real holdings are empty (sold all real shares), but HDFCBANK is still open in saved paper account.
    empty_file = tmp_path / "empty.yaml"
    empty_file.write_text("cash: 0\nholdings: []\n")

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        angel = ReadOnlyAngel(CREDS, client=client, now=lambda: t)
        feed = AngelOneFeed(
            holdings_file=str(empty_file),
            cache_dir=tmp_path,
            client=client,
            angel=angel,
            extra_symbols=["HDFCBANK/INR"],
        )
        feed.now = lambda: t
        await feed.start()
        assert feed.watch == ["HDFCBANK"]
        assert feed.tokens["HDFCBANK"] == "1333"
        q = await feed.quote("HDFCBANK/INR")
        assert q.price == pytest.approx(1650.0)
        await client.aclose()

    asyncio.run(run())


def test_seed_holdings_uses_prefetched_quote_when_average_missing(tmp_path, nse):
    t = ist(2026, 12, 28, 11, 0)
    fake = FakeAngel(t)
    f = tmp_path / "no_avg.yaml"
    f.write_text("cash: 5000\nholdings:\n  - {symbol: RELIANCE, quantity: 5}\n")

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        angel = ReadOnlyAngel(CREDS, client=client, now=lambda: t)
        feed = AngelOneFeed(holdings_file=str(f), cache_dir=tmp_path, client=client, angel=angel)
        feed.now = lambda: t
        await feed.start()
        desk = Desk(feed, tmp_path / "home", limits=Limits(max_open_positions=40, max_position_pct=100))
        pos = desk.broker.position("RELIANCE/INR")
        assert pos is not None and pos.qty == 5 and pos.avg_price == pytest.approx(1410.0)
        await client.aclose()

    asyncio.run(run())


def test_seed_holdings_fails_explicitly_when_no_price(tmp_path, nse):
    from pitcall.market.base import FeedError
    from pitcall.market.nse import HoldingSet
    from pitcall.angelone import Holding

    class EmptyQuoteFeed:
        name = "angelone"
        simulated = False
        currency = "INR"
        market = "nse"
        long_only = True
        book = HoldingSet([Holding("RELIANCE", 5, None)], 5000.0, "test")

        def symbols(self):
            return ["RELIANCE/INR"]

        def now(self):
            return ist(2026, 12, 28, 11, 0)

    with pytest.raises(FeedError, match="RELIANCE"):
        Desk(EmptyQuoteFeed(), tmp_path / "home", limits=Limits(max_open_positions=40, max_position_pct=100))


def test_indian_grouped_rupee_amounts(nse):
    ctx = Context(chart_symbol="MRF/INR", positions={"MRF/INR": 1}, known=["MRF/INR", "RELIANCE/INR"])
    assert understand("set stop MRF at ₹1,20,000", ctx).line == "stop MRF 120000"
    assert understand("buy RELIANCE for ₹1,20,000", ctx).line == "buy RELIANCE inr 120000"
    assert understand("set stop MRF at ₹12,34,567.50", ctx).line == "stop MRF 1234567.5"


def test_entry_refused_immediately_at_1530_10_ist(tmp_path, nse):
    from pitcall.risk.gate import AccountView, OrderIntent, check_order

    # 15:30:10 IST: only 10 seconds after close, well within stale_data_seconds=30.
    t_after_close = datetime(2026, 12, 28, 15, 30, 10, tzinfo=IST).timestamp()
    fake = FakeAngel(t_after_close)

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        angel = ReadOnlyAngel(CREDS, client=client, now=lambda: t_after_close)
        feed = AngelOneFeed(cache_dir=tmp_path, client=client, angel=angel)
        feed.now = lambda: t_after_close
        await feed.start()
        status = feed.market_status()
        assert status["open"] is False
        q = await feed.quote("RELIANCE/INR")
        assert t_after_close - q.t == pytest.approx(10.0)
        intent = OrderIntent("1", "RELIANCE/INR", "buy", 1.0, q.price, stop=q.price * 0.98)
        acct = AccountView(equity=100000.0, gross_exposure=0.0, net_exposure=0.0, open_risk=0.0, open_positions=0)
        verdict = check_order(
            intent,
            acct,
            Limits(max_open_positions=40, max_position_pct=100),
            quote_age=t_after_close - q.t,
            market_open=status["open"],
            market_status=status["text"],
        )
        assert verdict.action == "deny"
        assert any(c.name == "market_open" and not c.ok for c in verdict.checks)
        # Reduce-only exit still passes even when market_open is False.
        exit_verdict = check_order(
            OrderIntent("2", "RELIANCE/INR", "sell", 1.0, q.price, reduce_only=True),
            acct,
            Limits(max_open_positions=40, max_position_pct=100),
            quote_age=t_after_close - q.t,
            market_open=False,
            market_status=status["text"],
        )
        assert exit_verdict.action == "allow"
        await client.aclose()

    asyncio.run(run())


# ---- polling budget: gentle on Angel One, spare room for other apps ----


def _clocked_feed(tmp_path, start):
    clock = [start]
    feed, fake = make_angel_feed(tmp_path, start)
    feed.now = lambda: clock[0]
    return feed, fake, clock


def _count(fake, name):
    return sum(1 for _, p in fake.calls if p.endswith(name))


def test_quote_cache_is_5s_and_below_stale_limit():
    from pitcall.market import nse

    assert nse.QUOTE_CACHE_S == 5.0
    assert nse.BAR_CACHE_S == 180.0
    assert nse.QUOTE_CACHE_S < Limits().stale_data_seconds


def test_quotes_refresh_every_5s_and_bars_every_180s_in_session(tmp_path, nse):
    feed, fake, clock = _clocked_feed(tmp_path, ist(2026, 12, 28, 11, 0))

    async def run():
        await feed.start()
        q0 = _count(fake, "quote")
        clock[0] += 4.9
        await feed.quote("RELIANCE/INR")
        assert _count(fake, "quote") == q0
        clock[0] += 0.2
        await feed.quote("RELIANCE/INR")
        assert _count(fake, "quote") == q0 + 1
        await feed.bars("TCS/INR", "1h")
        b0 = _count(fake, "getCandleData")
        clock[0] += 179
        await feed.bars("TCS/INR", "1h")
        assert _count(fake, "getCandleData") == b0
        clock[0] += 2
        await feed.bars("TCS/INR", "1h")
        assert _count(fake, "getCandleData") == b0 + 1
        await feed.close()

    asyncio.run(run())


def test_no_polling_outside_nse_hours_once_cached(tmp_path, nse):
    feed, fake, clock = _clocked_feed(tmp_path, ist(2026, 12, 27, 18, 0))  # Sunday

    async def run():
        await feed.start()  # cold start after hours: the one allowed fetch
        q0, = (_count(fake, "quote"),)
        assert q0 == 1
        await feed.bars("TCS/INR", "1h")
        b0 = _count(fake, "getCandleData")
        assert b0 == 1
        for _ in range(5):
            clock[0] += 600
            await feed.quote("RELIANCE/INR")
            await feed.bars("TCS/INR", "1h")
        assert _count(fake, "quote") == q0
        assert _count(fake, "getCandleData") == b0
        await feed.close()

    asyncio.run(run())


def test_rate_limit_cooldown_stops_immediate_retry(tmp_path, nse):
    from pitcall.market.base import FeedError

    feed, fake, clock = _clocked_feed(tmp_path, ist(2026, 12, 28, 11, 0))
    state = {"fail": False}
    inner = fake.__call__

    def handler(req):
        if state["fail"] and (req.url.path.endswith("quote") or req.url.path.endswith("getCandleData")):
            fake.calls.append((req.method, req.url.path))
            return httpx.Response(403, json={"status": False, "errorcode": "AB1021"})
        return inner(req)

    feed._client = feed._angel._client = mock_client(handler)

    async def run():
        await feed.start()
        await feed.bars("TCS/INR", "1h")
        state["fail"] = True
        clock[0] += 200
        q = await feed.quote("RELIANCE/INR")  # hits the 403, serves the cached price
        assert q.price == 1410.0
        bars = await feed.bars("TCS/INR", "1h")  # hits the 403, serves cached bars
        assert bars
        q1, b1 = _count(fake, "quote"), _count(fake, "getCandleData")
        for _ in range(5):
            clock[0] += 1
            await feed.quote("RELIANCE/INR")
            await feed.bars("TCS/INR", "1h")
        assert _count(fake, "quote") == q1 and _count(fake, "getCandleData") == b1
        clock[0] += 30
        await feed.quote("RELIANCE/INR")
        assert _count(fake, "quote") == q1 + 1  # cooldown over, one retry
        await feed.close()

    asyncio.run(run())

    # Nothing cached and rate-limited: a FeedError, and still no hammering.
    feed2, fake2, clock2 = _clocked_feed(tmp_path, ist(2026, 12, 28, 11, 0))

    async def run2():
        await feed2.start()
        feed2._bars.clear()
        feed2._cool_until["bars"] = clock2[0] + 30
        with pytest.raises(FeedError):
            await feed2.bars("INFY/INR", "1h")
        assert _count(fake2, "getCandleData") == 0

    asyncio.run(run2())
