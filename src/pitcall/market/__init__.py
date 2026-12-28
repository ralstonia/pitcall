"""Feed registry: "sim", "binance", "auto", or the NSE paper feeds "angelone" and "nse-sim"."""

from __future__ import annotations

from .base import TIMEFRAMES, Bar, Feed, FeedError, Quote
from .binance import BinanceFeed
from .sim import SimFeed
from .symbols import set_market

__all__ = ["Bar", "Feed", "FeedError", "Quote", "TIMEFRAMES", "SimFeed", "BinanceFeed", "make_feed", "FEEDS"]

FEEDS = ("auto", "sim", "binance", "angelone", "nse-sim")
NSE_FEEDS = ("angelone", "nse-sim")


async def make_feed(
    name: str = "auto",
    sim_speed: float = 60.0,
    holdings_file: str | None = None,
    cache_dir=None,
    extra_symbols: list[str] | None = None,
) -> tuple[Feed, str]:
    """The feed and a plain-words note about what was chosen.

    "auto" tries live public prices once and falls back to the simulator, so
    the first run works with no network. "angelone" and "nse-sim" switch
    Pitcall to NSE mode (INR, whole shares, IST)."""
    name = (name or "auto").strip().lower()
    set_market("nse" if name in NSE_FEEDS else "crypto")
    if name == "angelone":
        from .nse import AngelOneFeed

        feed = AngelOneFeed(holdings_file=holdings_file, cache_dir=cache_dir, extra_symbols=extra_symbols)
        return feed, await feed.start()
    if name == "nse-sim":
        from .nse import NseSimFeed

        feed = NseSimFeed(holdings_file=holdings_file, speed=sim_speed, extra_symbols=extra_symbols)
        return feed, (
            f"Simulated NSE prices for {len(feed.watch)} shares from {feed.book.source}, {sim_speed:g}x speed. "
            "Prices are made up. Every trade is on the paper account."
        )
    if name == "sim":
        return SimFeed(speed=sim_speed), f"Simulated market, {sim_speed:g}x speed. Prices are made up."
    if name == "binance":
        return BinanceFeed(), "Live public prices from Binance. Trades are on paper."
    if name != "auto":
        raise ValueError(f"unknown feed {name!r}; use one of {', '.join(FEEDS)}")
    live = BinanceFeed()
    try:
        await live.quote("BTC/USDT")
    except FeedError as exc:
        return (
            SimFeed(speed=sim_speed),
            f"Live prices are not reachable ({exc}), so this is the simulated market at {sim_speed:g}x speed. "
            "Prices are made up.",
        )
    return live, "Live public prices from Binance. Trades are on paper."
