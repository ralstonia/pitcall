"""Angel One SmartAPI, read-only, for the NSE paper mode.

A small client in the spirit of mitochondria's mito/angel.py: plain REST, no
official SDK (the SDK logs request headers, which carry the API key and the
session token). No credential, header or token is ever logged, printed or
written by this module; errors carry only a route name, an exception class
or Angel's error code.

Read-only by construction. The only requests this module can send are:

    POST loginByPassword                         start a session
    POST logout                                  end it
    GET  portfolio/v1/getAllHolding              equity holdings
    GET  user/v1/getRMS                          funds (available cash)
    POST market/v1/quote                         last traded prices
    POST historical/v1/getCandleData             candles

There is no order, modify, cancel or GTT route here, every request path is
checked against that list before it is sent, and a test fails if an order
route appears anywhere in the package. Every trade in this mode happens on
Pitcall's own paper account.

Credentials, in order:
  1. environment variables ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_MPIN,
     ANGEL_TOTP_SECRET (read at runtime, never written anywhere);
  2. on macOS, the Keychain items mitochondria already uses:
     mitochondria.angel.api_key, mitochondria.angel.client_code,
     mitochondria.angel.mpin, mitochondria.angel.totp_secret.
The TOTP code is computed locally (RFC 6238).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

ROOT = "https://apiconnect.angelone.in"
LOGIN = "/rest/auth/angelbroking/user/v1/loginByPassword"
LOGOUT = "/rest/secure/angelbroking/user/v1/logout"
HOLDINGS = "/rest/secure/angelbroking/portfolio/v1/getAllHolding"
FUNDS = "/rest/secure/angelbroking/user/v1/getRMS"
QUOTE = "/rest/secure/angelbroking/market/v1/quote"
CANDLES = "/rest/secure/angelbroking/historical/v1/getCandleData"
SCRIP_MASTER = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

# (method, path) pairs this client may send. Nothing else leaves the process.
ALLOWED = frozenset(
    {("POST", LOGIN), ("POST", LOGOUT), ("GET", HOLDINGS), ("GET", FUNDS), ("POST", QUOTE), ("POST", CANDLES)}
)

ENV = {
    "api_key": "ANGEL_API_KEY",
    "client_code": "ANGEL_CLIENT_CODE",
    "mpin": "ANGEL_MPIN",
    "totp_secret": "ANGEL_TOTP_SECRET",
}
KEYCHAIN = {k: f"mitochondria.angel.{k}" for k in ENV}
TIMEOUT_S = 15.0


class AngelError(RuntimeError):
    """A read failed. The message never contains request material."""


class CredentialsMissing(AngelError):
    pass


def totp(secret_b32: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    s = "".join(str(secret_b32).split()).upper().rstrip("=")
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    if len(key) < 10:
        raise ValueError("TOTP secret too short")
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[o : o + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def _keychain(service: str, runner=subprocess.run) -> str:
    try:
        p = runner(
            ["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True, timeout=10
        )
        return (p.stdout or "").strip() if p.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - never echo anything
        return ""


def credential_sources(environ=None, platform: str | None = None, runner=subprocess.run) -> dict[str, str]:
    """Where each credential would come from: "environment", "keychain" or "".
    Values are not returned."""
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    out = {}
    for k in ENV:
        if environ.get(ENV[k], "").strip():
            out[k] = "environment"
        elif platform == "darwin" and _keychain(KEYCHAIN[k], runner):
            out[k] = "keychain"
        else:
            out[k] = ""
    return out


def load_credentials(environ=None, platform: str | None = None, runner=subprocess.run) -> dict[str, str]:
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    creds: dict[str, str] = {}
    missing = []
    for k in ENV:
        v = environ.get(ENV[k], "").strip()
        if not v and platform == "darwin":
            v = _keychain(KEYCHAIN[k], runner)
        if not v:
            missing.append(k)
        creds[k] = v
    if missing:
        names = ", ".join(ENV[k] for k in missing)
        extra = " (or the mitochondria.angel.* Keychain items)" if platform == "darwin" else ""
        raise CredentialsMissing(f"Angel One credentials missing: set {names}{extra}")
    return creds


def _code(v) -> str | None:
    return v if isinstance(v, str) and 0 < len(v) <= 12 and v.isalnum() else None


@dataclass
class Holding:
    symbol: str  # NSE ticker without -EQ, e.g. RELIANCE
    quantity: int  # quantity + t1quantity
    average_price: float | None
    exchange: str = "NSE"
    token: str = ""


def parse_holdings(data) -> list[Holding]:
    """getAllHolding's data -> holdings. getAllHolding returns
    {"holdings": [...], "totalholding": {...}}; a plain list is accepted too.
    Empty when there are no holdings. A row without a symbol or a whole
    non-negative quantity raises, rather than being read as zero."""
    if data is None:
        return []
    rows = data.get("holdings") if isinstance(data, dict) else data
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise AngelError("holdings reply has an unexpected shape")
    out: list[Holding] = []
    for r in rows:
        if not isinstance(r, dict):
            raise AngelError("a holding is not an object")
        sym = str(r.get("tradingsymbol") or "").strip().upper()
        if not sym:
            raise AngelError("a holding has no tradingsymbol")
        if sym.endswith("-EQ"):
            sym = sym[:-3]
        try:
            qty = int(float(r.get("quantity") or 0)) + int(float(r.get("t1quantity") or 0))
        except (TypeError, ValueError):
            raise AngelError(f"holding {sym}: quantity is not a number") from None
        if qty < 0:
            raise AngelError(f"holding {sym}: negative quantity")
        if qty == 0:
            continue
        avg = r.get("averageprice")
        try:
            avg_f = float(avg) if avg not in (None, "") else None
        except (TypeError, ValueError):
            avg_f = None
        out.append(
            Holding(
                symbol=sym,
                quantity=qty,
                average_price=avg_f if avg_f and avg_f > 0 else None,
                exchange=str(r.get("exchange") or "NSE").upper(),
                token=str(r.get("symboltoken") or ""),
            )
        )
    return out


def parse_cash(data) -> float | None:
    if not isinstance(data, dict):
        return None
    try:
        v = float(data.get("availablecash"))
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def token_map(master, symbols) -> dict[str, str]:
    """{symbol: token} for NSE equity (SYMBOL-EQ) rows of Angel's public scrip
    master, plus ETF rows (symbol == name). Same rule as mitochondria's
    tools/minutes/angel_fetch.py. A symbol with no row is absent."""
    want, out = {s.upper() for s in symbols}, {}
    for r in master if isinstance(master, list) else []:
        if not isinstance(r, dict) or r.get("exch_seg") != "NSE":
            continue
        sym = str(r.get("symbol") or "")
        token = str(r.get("token") or "")
        if not token.isdigit():
            continue
        if sym.endswith("-EQ"):
            base = sym[:-3]
        elif r.get("instrumenttype") in ("", None) and r.get("name") == sym:
            base = sym
        else:
            continue
        if base.upper() in want:
            out.setdefault(base.upper(), token)
    return out


class ReadOnlyAngel:
    """One login, read calls, logout. Use as an async context manager."""

    def __init__(
        self, credentials: dict[str, str] | None = None, client: httpx.AsyncClient | None = None, now=time.time
    ):
        self._creds = credentials
        self._client = client
        self._own = client is None
        self._client_loop = None
        self._token = ""
        self._api_key = ""
        self._now = now

    def __repr__(self) -> str:
        return "ReadOnlyAngel(<read-only>)"

    async def __aenter__(self):
        await self.login()
        return self

    async def __aexit__(self, *exc):
        await self.logout()
        await self.aclose_http()
        return False

    async def aclose_http(self) -> None:
        """Close the owned HTTP client so a later event loop opens a fresh pool."""
        if self._own and self._client is not None:
            client = self._client
            self._client = None
            self._client_loop = None
            await client.aclose()

    def _http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._own and self._client is not None and self._client_loop is not loop:
            self._client = None
            self._client_loop = None
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(TIMEOUT_S, connect=5.0), follow_redirects=False)
            self._client_loop = loop
        return self._client

    def _headers(self, auth: bool) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": "127.0.0.1",
            "X-ClientPublicIP": "127.0.0.1",
            "X-MACAddress": "00:00:00:00:00:00",
            "X-PrivateKey": self._api_key,
        }
        if auth:
            h["Authorization"] = "Bearer " + self._token
        return h

    async def _send(self, method: str, path: str, body: dict | None, auth: bool = True) -> object:
        if (method, path) not in ALLOWED:
            raise PermissionError("that Angel One route is not a read route")
        name = path.rsplit("/", 1)[-1]
        failed, code, reply = None, None, None
        try:
            resp = await self._http().request(
                method, ROOT + path, headers=self._headers(auth), content=None if body is None else json.dumps(body)
            )
            if resp.status_code >= 400:
                failed = f"HTTP {resp.status_code}"
                try:
                    code = _code(resp.json().get("errorcode"))
                except Exception:  # noqa: BLE001
                    code = None
            else:
                reply = resp.json()
        except httpx.HTTPError as e:
            failed = type(e).__name__
        except ValueError:
            failed = "reply is not JSON"
        finally:
            body = None
        if failed:
            raise AngelError(f"{name} failed: {failed}" + (f" (errorcode {code})" if code else ""))
        return reply

    @staticmethod
    def _data(name: str, reply) -> object:
        if isinstance(reply, dict) and reply.get("status") is True:
            return reply.get("data")
        code = _code(reply.get("errorcode")) if isinstance(reply, dict) else None
        raise AngelError(f"{name}: Angel replied not-ok (errorcode {code})")

    async def login(self) -> None:
        creds = self._creds or load_credentials()
        self._api_key = creds["api_key"]
        try:
            otp = totp(creds["totp_secret"], self._now())
        except Exception:  # noqa: BLE001
            raise AngelError("the TOTP secret is not valid base32 of at least 10 bytes") from None
        body = {"clientcode": creds["client_code"], "password": creds["mpin"], "totp": otp}
        reply = await self._send("POST", LOGIN, body, auth=False)
        body = None
        data = self._data("login", reply)
        tok = data.get("jwtToken") if isinstance(data, dict) else None
        if not isinstance(tok, str) or not tok:
            raise AngelError("login returned no session token")
        self._token = tok

    async def logout(self) -> None:
        if not self._token:
            return
        code = (self._creds or {}).get("client_code", "")
        try:
            await self._send("POST", LOGOUT, {"clientcode": code})
        except AngelError:
            pass
        finally:
            self._token = ""

    async def holdings(self) -> list[Holding]:
        return parse_holdings(self._data("holdings", await self._send("GET", HOLDINGS, None)))

    async def cash(self) -> float | None:
        return parse_cash(self._data("funds", await self._send("GET", FUNDS, None)))

    async def quotes(self, tokens: list[str]) -> dict[str, dict]:
        """{token: {"ltp": float, "close": float|None}} for NSE tokens, 50 per call."""
        out: dict[str, dict] = {}
        for i in range(0, len(tokens), 50):
            chunk = tokens[i : i + 50]
            data = self._data(
                "quote", await self._send("POST", QUOTE, {"mode": "OHLC", "exchangeTokens": {"NSE": chunk}})
            )
            rows = data.get("fetched", []) if isinstance(data, dict) else []
            for r in rows if isinstance(rows, list) else []:
                try:
                    out[str(r["symbolToken"])] = {
                        "ltp": float(r["ltp"]),
                        "close": float(r["close"]) if r.get("close") not in (None, "") else None,
                    }
                except (KeyError, TypeError, ValueError):
                    continue
        return out

    async def candles(self, token: str, interval: str, start: str, end: str) -> list[list]:
        body = {"exchange": "NSE", "symboltoken": token, "interval": interval, "fromdate": start, "todate": end}
        data = self._data("getCandleData", await self._send("POST", CANDLES, body))
        return data if isinstance(data, list) else []


async def load_scrip_master(cache_dir: Path, client: httpx.AsyncClient | None = None, max_age_s: float = 86400) -> list:
    """Angel's public scrip master (no credentials), cached for a day."""
    cache = cache_dir / "OpenAPIScripMaster.json"
    if cache.is_file() and time.time() - cache.stat().st_mtime < max_age_s:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    own = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=True)
    try:
        resp = await client.get(SCRIP_MASTER)
        resp.raise_for_status()
        master = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        if cache.is_file():
            return json.loads(cache.read_text(encoding="utf-8"))
        raise AngelError(f"cannot download Angel One's scrip master ({type(exc).__name__})") from None
    finally:
        if own:
            await client.aclose()
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp")
    tmp.write_text(json.dumps(master), encoding="utf-8")
    os.replace(tmp, cache)
    return master
