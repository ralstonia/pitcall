"""NSE price feeds for the Angel One paper mode.

Two feeds, both quoting NSE shares as SYMBOL/INR:

- AngelOneFeed ("angelone"): live last-traded prices and candles from Angel
  One's SmartAPI, read-only (see angelone.py). The watchlist is the shares in
  the Angel One holdings, read at startup.
- NseSimFeed ("nse-sim"): the same watchlist and paper holdings, with made-up
  prices from Pitcall's simulator, for trying the flow offline.

Holdings can also come from a local file (--holdings-file), JSON or YAML:

    cash: 50000            # optional paper cash
    holdings:
      - symbol: RELIANCE
        quantity: 10
        average_price: 1400.5

That file is yours alone: keep it outside the repository.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from ..angelone import AngelError, Holding, ReadOnlyAngel, load_scrip_master, token_map
from .base import TIMEFRAMES, Bar, FeedError, Quote
from .sim import SimFeed
from .symbols import nse_symbol

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = (9, 15)
SESSION_CLOSE = (15, 30)
# Indian equities share one SmartAPI budget per client code with other apps
# (e.g. Mitochondria), so poll gently: one bulk quote call per 5 s (0.2/s, 12/min,
# 720/h) and candles every 3 min (20/h). Both stay under half of Angel's caps.
QUOTE_CACHE_S = 5.0
BAR_CACHE_S = 180.0
RATE_COOLDOWN_S = 30.0
RATE_LIMIT_MARKS = ("403", "429", "ab1021", "rate limit", "too many requests")

INTERVALS = {"15m": "FIFTEEN_MINUTE", "1h": "ONE_HOUR", "1d": "ONE_DAY"}
# Calendar days to look back per bar, sized so ~3000 bars come back when Angel has them.
LOOKBACK_DAYS = {"15m": 190, "1h": 395, "4h": 395, "1d": 4400}


@dataclass
class HoldingSet:
    holdings: list[Holding] = field(default_factory=list)
    cash: float | None = None
    source: str = ""


def read_holdings_file(path: str | Path) -> HoldingSet:
    p = Path(path).expanduser()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise FeedError(f"cannot read the holdings file {p} ({type(exc).__name__})") from None
    try:
        if p.suffix.lower() in (".yaml", ".yml"):
            import yaml

            data = yaml.safe_load(text)
        else:
            data = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise FeedError(f"the holdings file {p} is not valid JSON or YAML ({type(exc).__name__})") from None
    rows = data.get("holdings") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise FeedError(f"the holdings file {p} needs a 'holdings' list")
    out = []
    for r in rows:
        if not isinstance(r, dict) or not str(r.get("symbol") or "").strip():
            raise FeedError("every holding needs a symbol")
        sym = str(r["symbol"]).strip().upper()
        if sym.endswith("-EQ"):
            sym = sym[:-3]
        try:
            qty = int(r.get("quantity", r.get("qty", 0)))
            avg = r.get("average_price", r.get("avg_price"))
            avg = float(avg) if avg not in (None, "") else None
        except (TypeError, ValueError):
            raise FeedError(f"holding {sym}: quantity and average_price must be numbers") from None
        if qty <= 0:
            continue
        out.append(Holding(sym, qty, avg if avg and avg > 0 else None))
    cash = data.get("cash") if isinstance(data, dict) else None
    return HoldingSet(out, float(cash) if cash not in (None, "") else None, f"file {p}")


def session_state(t: float) -> tuple[bool, str]:
    """(open, plain words) for NSE's cash session at epoch time t.
    Weekdays 09:15-15:30 IST. Exchange holidays are not listed: on a holiday
    the prices simply do not move and the cockpit says the last price is old."""
    now = datetime.fromtimestamp(t, IST)
    stamp = now.strftime("%a %d %b %H:%M IST")
    if now.weekday() >= 5:
        return False, f"NSE closed (weekend), {stamp}"
    hm = (now.hour, now.minute)
    if hm < SESSION_OPEN:
        return False, f"NSE closed (opens 09:15 IST), {stamp}"
    if hm >= SESSION_CLOSE:
        return False, f"NSE closed (closed 15:30 IST), {stamp}"
    return True, f"NSE open, {stamp}"


def _parse_candle_time(ts: str) -> int:
    d = datetime.fromisoformat(ts)
    if d.tzinfo is None:
        d = d.replace(tzinfo=IST)
    return int(d.timestamp())


class _NseBase:
    currency = "INR"
    market = "nse"
    long_only = True

    def __init__(self) -> None:
        self.book = HoldingSet()
        self.watch: list[str] = []  # NSE tickers
        self.notes: list[str] = []

    def symbols(self) -> list[str]:
        return [nse_symbol(s) for s in self.watch]

    def market_status(self) -> dict:
        t = self.now() if hasattr(self, "now") else time.time()
        is_open, text = session_state(t)
        return {"open": is_open, "text": text}

    def _check(self, symbol: str) -> str:
        base = symbol.split("/", 1)[0].upper()
        if base not in self.watch:
            raise FeedError(f"{base} is not in the NSE watchlist ({', '.join(self.watch) or 'empty'})")
        return base


class AngelOneFeed(_NseBase):
    name = "angelone"
    simulated = False

    def __init__(
        self,
        holdings_file: str | None = None,
        cache_dir: Path | None = None,
        client: httpx.AsyncClient | None = None,
        angel: ReadOnlyAngel | None = None,
        extra_symbols: list[str] | None = None,
    ):
        super().__init__()
        self.holdings_file = holdings_file
        self.cache_dir = cache_dir or Path.home() / ".pitcall"
        self._client = client
        self._angel = angel
        self.extra_symbols = [s.split("/", 1)[0].upper() for s in (extra_symbols or []) if s]
        self.tokens: dict[str, str] = {}
        self._quotes: dict[str, tuple[float, float]] = {}  # base -> (fetched_at, ltp)
        self._bars: dict[tuple[str, str], tuple[float, list[Bar]]] = {}
        self._cool_until = {"quotes": 0.0, "bars": 0.0}  # after a rate-limit error
        self._closed_quote_try = False  # one quote fetch allowed while NSE is closed
        self.started = False

    def now(self) -> float:
        return time.time()

    async def start(self) -> str:
        """Log in, read holdings, resolve tokens. Returns a plain-words note."""
        if self.holdings_file:
            self.book = read_holdings_file(self.holdings_file)
        angel = self._angel or ReadOnlyAngel(client=self._client)
        self._angel = angel
        try:
            await angel.login()
            if not self.holdings_file:
                hs = await angel.holdings()
                cash = None
                try:
                    cash = await angel.cash()
                except AngelError:
                    cash = None
                self.book = HoldingSet(hs, cash, "Angel One holdings")
        except AngelError as exc:
            raise FeedError(str(exc)) from None
        self.watch = []
        for h in self.book.holdings:
            if h.symbol not in self.watch:
                self.watch.append(h.symbol)
        for sym in self.extra_symbols:
            if sym not in self.watch:
                self.watch.append(sym)
        if not self.watch:
            raise FeedError("no equity holdings found, so the NSE watchlist is empty")
        master = await load_scrip_master(self.cache_dir, self._client)
        self.tokens = token_map(master, self.watch)
        for h in self.book.holdings:
            if h.symbol not in self.tokens and h.token and h.exchange == "NSE":
                self.tokens[h.symbol] = h.token
        missing = [s for s in self.watch if s not in self.tokens]
        if missing:
            self.notes.append("no NSE token for " + ", ".join(missing))
        try:
            await self._refresh_quotes()
        except FeedError:
            pass
        await angel.aclose_http()
        self.started = True
        src = self.book.source
        return (
            f"Angel One read-only: {len(self.watch)} NSE shares from {src}. "
            "Live prices from Angel One. Every trade is on the paper account; nothing is sent to Angel One."
            + (" Note: " + "; ".join(self.notes) + "." if self.notes else "")
        )

    def seed_prices(self) -> dict[str, float]:
        return {nse_symbol(b): ltp for b, (_, ltp) in self._quotes.items() if ltp > 0}

    async def close(self) -> None:
        if self._angel is not None:
            await self._angel.logout()
            await self._angel.aclose_http()

    def _cooling(self, endpoint: str, now: float) -> bool:
        return now < self._cool_until[endpoint]

    def _note_error(self, endpoint: str, exc: AngelError, now: float) -> None:
        if any(m in str(exc).lower() for m in RATE_LIMIT_MARKS):
            self._cool_until[endpoint] = now + RATE_COOLDOWN_S

    async def _refresh_quotes(self) -> None:
        now = self.now()
        watched = [b for b in self.watch if b in self.tokens]
        closed = not session_state(now)[0]
        if closed:
            # NSE closed: prices do not move, so keep what we have. One fetch is
            # allowed if nothing is cached yet (cold start after hours).
            if (watched and all(b in self._quotes for b in watched)) or self._closed_quote_try:
                return
        else:
            self._closed_quote_try = False
        fresh = [b for b in self.watch if b in self._quotes and now - self._quotes[b][0] < QUOTE_CACHE_S]
        if len(fresh) == len(watched):
            return
        if self._cooling("quotes", now):
            return
        tokens = [self.tokens[b] for b in watched]
        if not tokens or self._angel is None:
            return
        try:
            got = await self._angel.quotes(tokens)
        except AngelError as exc:
            self._note_error("quotes", exc, now)
            if closed and not self._cooling("quotes", now):
                self._closed_quote_try = True
            raise FeedError(str(exc)) from None
        if closed:
            self._closed_quote_try = True
        by_token = {t: b for b, t in self.tokens.items()}
        for tok, q in got.items():
            if tok in by_token and q["ltp"] > 0:
                self._quotes[by_token[tok]] = (now, q["ltp"])

    async def quote(self, symbol: str) -> Quote:
        base = self._check(symbol)
        if base not in self.tokens:
            raise FeedError(f"Angel One has no NSE token for {base}")
        try:
            await self._refresh_quotes()
        except FeedError:
            # Rate-limited: keep showing the last price rather than failing the tick.
            if base not in self._quotes or not self._cooling("quotes", self.now()):
                raise
        if base not in self._quotes:
            raise FeedError(f"Angel One sent no price for {base}")
        fetched, ltp = self._quotes[base]
        is_open, _ = session_state(self.now())
        # While the session is open a price is as fresh as its fetch. Outside
        # it, the price is the last trade, hours old: report it as stale so the
        # risk gate refuses new entries, and the cockpit says the market is closed.
        t = fetched if is_open else min(fetched, _last_close_epoch(self.now()))
        return Quote(symbol=nse_symbol(base), price=ltp, t=t, simulated=False)

    async def bars(self, symbol: str, timeframe: str = "1h", limit: int = 500) -> list[Bar]:
        base = self._check(symbol)
        if timeframe not in TIMEFRAMES:
            raise FeedError(f"unknown timeframe {timeframe!r}")
        if base not in self.tokens:
            raise FeedError(f"Angel One has no NSE token for {base}")
        key = (base, timeframe)
        cached = self._bars.get(key)
        now = self.now()
        closed = not session_state(now)[0]
        if cached and (closed or now - cached[0] < BAR_CACHE_S):
            return cached[1][-limit:]
        if self._cooling("bars", now):
            if cached:
                return cached[1][-limit:]
            raise FeedError("Angel One rate-limited candles; waiting 30 s before retrying")
        source_tf = "1h" if timeframe == "4h" else timeframe
        end = datetime.fromtimestamp(now, IST)
        start = end - timedelta(days=LOOKBACK_DAYS[timeframe])
        try:
            rows = await self._angel.candles(
                self.tokens[base],
                INTERVALS[source_tf],
                start.strftime("%Y-%m-%d %H:%M"),
                end.strftime("%Y-%m-%d %H:%M"),
            )
        except AngelError as exc:
            self._note_error("bars", exc, now)
            if cached and self._cooling("bars", now):
                return cached[1][-limit:]
            raise FeedError(str(exc)) from None
        out: list[Bar] = []
        seconds = TIMEFRAMES[source_tf]
        for c in rows:
            try:
                t, o, h, lo, cl = _parse_candle_time(str(c[0])), float(c[1]), float(c[2]), float(c[3]), float(c[4])
                v = float(c[5]) if len(c) > 5 else 0.0
            except (IndexError, TypeError, ValueError):
                continue
            if min(o, h, lo, cl) <= 0:
                continue
            if t + seconds > now:  # the forming bar
                continue
            out.append(Bar(t, o, h, lo, cl, v))
        out.sort(key=lambda b: b.t)
        if timeframe == "4h":
            from .base import aggregate

            out = aggregate(out, 4, TIMEFRAMES["4h"])
        self._bars[key] = (now, out)
        return out[-limit:]


def _last_close_epoch(t: float) -> float:
    """The most recent 15:30 IST session close at or before t."""
    now = datetime.fromtimestamp(t, IST)
    close = now.replace(hour=SESSION_CLOSE[0], minute=SESSION_CLOSE[1], second=0, microsecond=0)
    if now < close:
        close -= timedelta(days=1)
    while close.weekday() >= 5:
        close -= timedelta(days=1)
    return close.timestamp()


class NseSimFeed(_NseBase):
    """Made-up prices for the shares in a holdings file (or a given list)."""

    name = "nse-sim"
    simulated = True

    def __init__(
        self,
        holdings_file: str | None = None,
        symbols: list[str] | None = None,
        speed: float = 60.0,
        extra_symbols: list[str] | None = None,
    ):
        super().__init__()
        if holdings_file:
            self.book = read_holdings_file(holdings_file)
        elif symbols:
            self.book = HoldingSet([Holding(s.upper(), 1, None) for s in symbols], None, "symbol list")
        else:
            raise FeedError("nse-sim needs --holdings-file (offline, there is no Angel One read)")
        anchors = {}
        for h in self.book.holdings:
            if h.symbol not in self.watch:
                self.watch.append(h.symbol)
                anchors[nse_symbol(h.symbol)] = (h.average_price or 1000.0, 0.004, 0.7)
        for raw in extra_symbols or []:
            sym = raw.split("/", 1)[0].upper()
            if sym and sym not in self.watch:
                self.watch.append(sym)
                anchors[nse_symbol(sym)] = (1000.0, 0.004, 0.7)
        self.speed = speed
        self._sim = SimFeed(speed=speed, universe=anchors)

    def seed_prices(self) -> dict[str, float]:
        return {sym: float(spec[0]) for sym, spec in self._sim.universe.items() if spec[0] > 0}

    def now(self) -> float:
        return self._sim.now()

    def market_status(self) -> dict:
        return {"open": True, "text": f"simulated NSE prices, {self.speed:g}x speed"}

    async def bars(self, symbol: str, timeframe: str = "1h", limit: int = 500) -> list[Bar]:
        self._check(symbol)
        return await self._sim.bars(symbol, timeframe, limit)

    async def quote(self, symbol: str) -> Quote:
        self._check(symbol)
        return await self._sim.quote(symbol)
