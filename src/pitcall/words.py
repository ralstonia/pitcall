"""Numbers as a trader would read or say them."""

from __future__ import annotations


def price(x: float) -> str:
    """64,250 / 3,104.50 / 148.20 / 0.6213"""
    ax = abs(x)
    if ax >= 10000:
        return f"{x:,.0f}"
    if ax >= 100:
        return f"{x:,.2f}"
    if ax >= 1:
        return f"{x:,.3f}"
    return f"{x:.4f}"


def qty(x: float) -> str:
    """0.0123 / 1.5 / 3,125"""
    ax = abs(x)
    if ax >= 1000:
        return f"{x:,.0f}"
    text = f"{x:.5f}".rstrip("0").rstrip(".")
    return text or "0"


def usd(x: float) -> str:
    """$1,204 / $50.25 / -$12.40. In NSE mode: rupees, Indian grouping
    (₹1,204 / ₹1,20,400 / -₹12.40)."""
    from .market.symbols import is_nse

    if is_nse():
        return inr(x)
    sign = "-" if x < 0 else ""
    ax = abs(x)
    return f"{sign}${ax:,.0f}" if ax >= 1000 else f"{sign}${ax:,.2f}"


def indian_group(text: str) -> str:
    """ "120400" -> "1,20,400" (last three digits, then pairs)."""
    whole, _, frac = text.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts) + "," + tail
    return whole + ("." + frac if frac else "")


def inr(x: float) -> str:
    sign = "-" if x < 0 else ""
    ax = abs(x)
    body = f"{ax:.0f}" if ax >= 1000 else f"{ax:.2f}"
    return f"{sign}₹{indian_group(body)}"


def pct(x: float) -> str:
    """0.5% / 12.3% / 25%"""
    return f"{x:.2f}".rstrip("0").rstrip(".") + "%"


def r(x: float) -> str:
    """+1.2R / -0.4R"""
    return f"{x:+.1f}R"


def ordinal(n: int) -> str:
    words = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth"}
    if n in words:
        return words[n]
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"
