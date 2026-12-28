"""Spoken names to symbols: "bitcoin", "btc", "ether" -> "BTC/USDT", "ETH/USDT".

Speech-to-text writes coins many ways ("Bitcoin", "BTC", "bit coin", "ether",
"Ethereum", "Solana", "sol"). This table covers the large ones; anything
written as a ticker ("ARB", "arb/usdt") also resolves.
"""

from __future__ import annotations

import re

QUOTE = "USDT"

# The market in use. "crypto" is Pitcall's default (coins quoted in USDT, 24/7).
# "nse" is the Angel One paper mode: NSE shares quoted in INR, whole shares,
# rupees, and NSE session hours. Set once at startup.
MARKET = "crypto"


def set_market(name: str) -> None:
    global MARKET
    if name not in ("crypto", "nse"):
        raise ValueError(f"unknown market {name!r}")
    MARKET = name


def is_nse() -> bool:
    return MARKET == "nse"


# spoken or written name -> base asset
NAMES: dict[str, str] = {
    "bitcoin": "BTC",
    "bit coin": "BTC",
    "btc": "BTC",
    "xbt": "BTC",
    "ethereum": "ETH",
    "ether": "ETH",
    "eth": "ETH",
    "solana": "SOL",
    "sol": "SOL",
    "binance coin": "BNB",
    "bnb": "BNB",
    "ripple": "XRP",
    "xrp": "XRP",
    "dogecoin": "DOGE",
    "doge": "DOGE",
    "cardano": "ADA",
    "ada": "ADA",
    "avalanche": "AVAX",
    "avax": "AVAX",
    "chainlink": "LINK",
    "litecoin": "LTC",
    "ltc": "LTC",
    "polkadot": "DOT",
    "tron": "TRX",
    "trx": "TRX",
    "sui": "SUI",
    "toncoin": "TON",
    "near protocol": "NEAR",
    "aptos": "APT",
    "apt": "APT",
    "arbitrum": "ARB",
    "arb": "ARB",
    "optimism": "OP",
    "pepe": "PEPE",
    "shiba": "SHIB",
    "shiba inu": "SHIB",
    "shib": "SHIB",
    "uniswap": "UNI",
    "uni": "UNI",
    "aave": "AAVE",
    "hyperliquid": "HYPE",
}

# What people call each base asset out loud (for spoken replies).
SPOKEN: dict[str, str] = {
    "BTC": "bitcoin",
    "ETH": "ether",
    "SOL": "solana",
    "BNB": "BNB",
    "XRP": "XRP",
    "DOGE": "dogecoin",
    "ADA": "cardano",
    "AVAX": "avalanche",
    "LINK": "chainlink",
    "LTC": "litecoin",
}

# Tickers that are also everyday words. They resolve only when written as a
# pair ("NEAR/USDT") or by their full name ("near protocol", "chainlink").
AMBIGUOUS = frozenset(
    "near link dot ton hype op one just gas id for the at in on to it is me my stop risk buy sell short long "
    "close target with and of half all atr usd usdt usdc now out up down a i an or not no yes ok okay go get "
    "put set move show what how why price quote brief check cancel confirm resume halt flat flatten trade "
    "sim live paper pnl r x k".split()
)

_TICKER = re.compile(r"^([A-Za-z0-9]{2,10})(?:[/\-_ ]?(USDT|USD|USDC))?$", re.I)
# Longest names first, so "shiba inu" wins over "shiba" and "bit coin" over nothing.
_NAME_RE = re.compile(
    r"\b(" + "|".join(re.escape(n) for n in sorted(NAMES, key=len, reverse=True)) + r")\b",
    re.I,
)


# NSE tickers: letters, digits, "&" and "-" (M&M, BAJAJ-AUTO, NAM-INDIA). Angel
# writes them as RELIANCE-EQ in holdings; the -EQ suffix is dropped.
_NSE_TICKER = re.compile(r"^([A-Za-z0-9][A-Za-z0-9&\-]{0,24}?)(?:-EQ)?(?:/INR)?$", re.I)


def nse_symbol(base: str) -> str:
    """ "reliance", "RELIANCE-EQ" -> "RELIANCE/INR"."""
    b = base.strip().upper()
    if b.endswith("-EQ"):
        b = b[:-3]
    return f"{b}/INR"


def _canonical_nse(symbol: str) -> str:
    raw = symbol.strip()
    m = _NSE_TICKER.match(raw)
    if not m:
        raise ValueError(f"not a symbol: {symbol!r}")
    return nse_symbol(m.group(1))


def canonical(symbol: str) -> str:
    """ "btc", "BTC/USDT", "btcusdt", "BTC-USD" -> "BTC/USDT". Raises ValueError.
    In NSE mode: "reliance", "RELIANCE-EQ" -> "RELIANCE/INR"."""
    if is_nse():
        return _canonical_nse(symbol)
    raw = symbol.strip()
    base = NAMES.get(raw.lower())
    if base:
        return f"{base}/{QUOTE}"
    m = _TICKER.match(raw)
    if not m:
        raise ValueError(f"not a symbol: {symbol!r}")
    base = m.group(1).upper()
    if not m.group(2):
        # "BTCUSDT" written as one word.
        for q in ("USDT", "USDC", "USD"):
            if base.endswith(q) and len(base) > len(q) + 1:
                base = base[: -len(q)]
                break
    return f"{base}/{QUOTE}"


def base_of(symbol: str) -> str:
    return symbol.split("/", 1)[0]


def spoken(symbol: str) -> str:
    """ "BTC/USDT" -> "bitcoin" (the ticker itself when there is no common name)."""
    base = base_of(symbol)
    return SPOKEN.get(base, base)


def find_symbol(text: str, known: list[str] | None = None) -> tuple[str, tuple[int, int]] | None:
    """The first coin named in `text` and where: ("BTC/USDT", (start, end)).

    Common names match anywhere. A bare ticker only matches when the feed
    carries it (`known`), so ordinary words are not read as coins."""
    if is_nse():
        return _find_nse(text, known)
    m = _NAME_RE.search(text)
    best: tuple[str, tuple[int, int]] | None = None
    if m:
        best = (f"{NAMES[m.group(1).lower()]}/{QUOTE}", m.span())
    bases = {base_of(s) for s in (known or [])}
    for w in re.finditer(r"\b([A-Za-z0-9]{2,10})(?:[/\-](USDT|USD|USDC))?\b", text, re.I):
        word = w.group(1).upper()
        hit = word in bases and (bool(w.group(2)) or word.lower() not in AMBIGUOUS)
        if not hit and word.endswith(("USDT", "USDC")) and word[:-4] in bases:
            word, hit = word[:-4], True
        if hit and (best is None or w.start() < best[1][0]):
            best = (f"{word}/{QUOTE}", w.span())
            break
    return best


# Words that are never read as an NSE ticker even if a holding had that name.
_NSE_SKIP = frozenset(
    "inr rs rupee rupees share shares buy sell short long close target stop risk half all atr now out up down "
    "a i an or not no yes ok okay go get put set move show what how why price quote brief check cancel confirm "
    "resume halt flat flatten trade sim live paper pnl r x k my the at in on to it is me and of for with".split()
)
_NSE_WORD = re.compile(r"(?<![\w&\-])([A-Za-z][A-Za-z0-9&\-]{0,24})(?![\w&])")


def _find_nse(text: str, known: list[str] | None) -> tuple[str, tuple[int, int]] | None:
    """The first NSE share named in the text: a ticker the watchlist carries
    (holdings and paper positions), or any word written with "&" or ending in
    -EQ, so "M&M" resolves even before it is held."""
    bases = {base_of(s).upper() for s in (known or [])}
    for w in _NSE_WORD.finditer(text):
        word = w.group(1).upper().rstrip("-")
        bare = word[:-3] if word.endswith("-EQ") else word
        if bare in bases or word.endswith("-EQ") or "&" in word:
            if bare.lower() in _NSE_SKIP and bare not in bases:
                continue
            start = w.start(1)
            return nse_symbol(bare), (start, start + len(word))
    return None
