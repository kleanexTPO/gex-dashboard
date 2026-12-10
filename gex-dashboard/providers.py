"""Data providers for the GEX dashboard.

A provider turns a symbol into a normalized option chain:

    Chain(symbol, spot, asof, options=[Option(...), ...])

To plug in a paid feed (Tradier, Polygon, ORATS, Databento, IBKR, ...), write a
class with the same `get_chain(symbol)` method and register it in PROVIDERS.
Everything downstream (gex.py, the dashboard) only sees Chain/Option.
"""

import json
import math
import os
import random
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - very old Python / no tzdata
    NY = timezone(timedelta(hours=-4))

UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}
# Some hosts also check Origin/Referer.
_HOST_HEADERS = {
    "cdn.cboe.com": {"Origin": "https://www.cboe.com", "Referer": "https://www.cboe.com/"},
    "finance.yahoo.com": {"Referer": "https://finance.yahoo.com/"},
}


@dataclass
class Option:
    strike: float
    expiry: datetime      # expiration moment (tz-aware, 16:00 New York)
    is_call: bool
    open_interest: float
    iv: float             # annualized implied vol, decimal (0.18 = 18%)
    gamma: float          # vendor gamma per share, used when iv is missing
    volume: float = 0.0   # contracts traded today
    last: float = 0.0     # last trade price
    bid: float = 0.0
    ask: float = 0.0
    multiplier: int = 100


@dataclass
class Chain:
    symbol: str
    spot: float
    asof: str
    source: str
    options: list = field(default_factory=list)


def _ssl_context():
    """Find CA certificates. Python from python.org on macOS ships without any until
    "Install Certificates.command" is run, so fall back to certifi, then the macOS
    system bundle, then the macOS keychain."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca"):
        return ctx
    for path in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem", "/usr/local/etc/openssl/cert.pem",
                 "/opt/homebrew/etc/openssl@3/cert.pem"):
        if os.path.isfile(path):
            try:
                return ssl.create_default_context(cafile=path)
            except ssl.SSLError:
                pass
    try:
        pem = subprocess.run(
            ["security", "find-certificate", "-a", "-p",
             "/System/Library/Keychains/SystemRootCertificates.keychain"],
            capture_output=True, text=True, timeout=20).stdout
        if pem.strip():
            return ssl.create_default_context(cadata=pem)
    except Exception:
        pass
    return ctx


_SSL = _ssl_context()


def _get_json(url, timeout=20, retries=2):
    host = urllib.parse.urlparse(url).netloc
    headers = dict(UA)
    if "yahoo" in host:
        headers.update(_HOST_HEADERS["finance.yahoo.com"])
    headers.update(_HOST_HEADERS.get(host, {}))
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (403, 429, 502, 503) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                # Yahoo: alternate between its two query hosts
                if "query1.finance.yahoo.com" in url:
                    url = url.replace("query1.", "query2.")
                elif "query2.finance.yahoo.com" in url:
                    url = url.replace("query2.", "query1.")
                continue
            raise
        except urllib.error.URLError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise RuntimeError(
                    "Python has no SSL certificates installed. On a Mac, open Finder > Applications > "
                    "Python 3.x and double-click 'Install Certificates.command', then restart the server. "
                    "(Or run: python3 -m pip install certifi)") from e
            raise
    raise last


_OCC = re.compile(r"(\d{6})([CP])(\d{8})$")


class CboeDelayedProvider:
    """CBOE's public delayed quotes (about 15 minutes behind, no key needed).

    Index chains use a leading underscore on CBOE's CDN (_SPX, _NDX).
    """

    name = "CBOE delayed (free, ~15 min)"
    URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/{sym}.json"
    CDN_SYMBOL = {"SPX": "_SPX", "NDX": "_NDX", "RUT": "_RUT", "VIX": "_VIX", "XSP": "_XSP"}

    def get_chain(self, symbol):
        raw = _get_json(self.URL.format(sym=self.CDN_SYMBOL.get(symbol, symbol)))
        data = raw.get("data", {})
        spot = None
        for k in ("current_price", "close", "last_trade_price", "prev_day_close"):
            v = data.get(k)
            if isinstance(v, (int, float)) and v > 0:
                spot = float(v)
                break
        options = []
        for o in data.get("options", []):
            m = _OCC.search(o.get("option", ""))
            if not m:
                continue
            ymd, cp, k = m.groups()
            exp = datetime(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]), 16, 0, tzinfo=NY)
            options.append(Option(
                strike=int(k) / 1000.0,
                expiry=exp,
                is_call=(cp == "C"),
                open_interest=float(o.get("open_interest") or 0),
                iv=float(o.get("iv") or 0),
                gamma=float(o.get("gamma") or 0),
                volume=float(o.get("volume") or 0),
                last=float(o.get("last_trade_price") or 0),
                bid=float(o.get("bid") or 0),
                ask=float(o.get("ask") or 0),
            ))
        if spot is None:
            spot = _spot_from_parity(options)
        return Chain(symbol, spot, raw.get("timestamp", ""), self.name, options)


def _spot_from_parity(options):
    """Last-resort spot estimate when the feed omits it: median strike of the nearest expiry."""
    if not options:
        return float("nan")
    first = min(o.expiry for o in options)
    ks = sorted(o.strike for o in options if o.expiry == first)
    return ks[len(ks) // 2]


class DemoProvider:
    """Synthetic chains so the dashboard can be tried offline (python server.py --demo)."""

    name = "Demo data (synthetic)"
    SPOTS = {"SPY": 668.0, "QQQ": 598.0, "SPX": 6700.0, "NDX": 24600.0}
    STEP = {"SPY": 1, "QQQ": 1, "SPX": 5, "NDX": 25}

    def get_chain(self, symbol):
        rng = random.Random(hash((symbol, int(time.time() // 60))))
        spot = self.SPOTS[symbol] * (1 + rng.uniform(-0.002, 0.002))
        step = self.STEP[symbol]
        now = datetime.now(NY)
        options = []
        for d in (0, 1, 2, 3, 4, 7, 14, 21, 30, 45):
            exp = (now + timedelta(days=d)).replace(hour=16, minute=0, second=0, microsecond=0)
            if exp.weekday() >= 5:
                continue
            base = 3000 if d in (0, 30) else 900
            for i in range(-80, 81):
                k = round(spot / step) * step + i * step
                m = (k - spot) / spot
                iv = 0.16 + 0.9 * max(-m, 0) ** 1.2 + 0.25 * m * m
                # calls stacked above spot, puts below, with round-number bumps
                bump = 3.0 if k % (step * 10) == 0 else 1.0
                cb, pb = (bump, 1.0) if k > spot else (1.0, bump)
                call_oi = base * cb * math.exp(-((m - 0.015) / 0.03) ** 2) * rng.uniform(0.5, 1.5)
                put_oi = base * pb * 1.3 * math.exp(-((m + 0.025) / 0.04) ** 2) * rng.uniform(0.5, 1.5)
                options.append(Option(k, exp, True, round(call_oi), iv, 0.0))
                options.append(Option(k, exp, False, round(put_oi), iv, 0.0))
        return Chain(symbol, spot, now.isoformat(timespec="seconds"), self.name, options)


class YahooFuturesPrice:
    """Front-month futures last price from Yahoo's public chart endpoint (ES=F, NQ=F)."""

    label = "Yahoo"
    URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1m&range=1d"

    def get_price(self, symbol):
        raw = _get_json(self.URL.format(sym=urllib.request.quote(symbol)))
        meta = raw["chart"]["result"][0]["meta"]
        return float(meta["regularMarketPrice"])


class YahooCandles:
    """Intraday bars (1/5/15/30/60 min) from Yahoo's public chart endpoint."""

    URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={iv}m&range={rng}&includePrePost=false"
    RANGE = {1: "1d", 5: "2d", 15: "5d", 30: "10d", 60: "1mo"}

    def get_candles(self, symbol, minutes=5):
        rng = self.RANGE.get(minutes, "2d")
        raw = _get_json(self.URL.format(sym=urllib.request.quote(symbol), iv=minutes, rng=rng))
        res = raw["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        out = []
        for i, t in enumerate(res.get("timestamp") or []):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            if None in (o, h, l, c):
                continue
            out.append({"time": t, "open": o, "high": h, "low": l, "close": c})
        return out


class DemoCandles:
    def get_candles(self, symbol, spot=100.0, minutes=5):
        rng = random.Random(symbol + str(minutes))
        sec = minutes * 60
        now = int(time.time()) // sec * sec
        vol = 0.0012 * math.sqrt(minutes / 5)
        px, out = spot * 0.995, []
        for i in range(156):
            o = px
            px = px * (1 + rng.gauss(0, vol)) + (spot - px) * 0.02
            hi, lo = max(o, px) * (1 + abs(rng.gauss(0, vol / 2))), min(o, px) * (1 - abs(rng.gauss(0, vol / 2)))
            out.append({"time": now - (155 - i) * sec, "open": o, "high": hi, "low": lo, "close": px})
        return out


class DemoFuturesPrice:
    label = "demo"
    BASIS = {"ES=F": 6700.0 * 1.006, "NQ=F": 24600.0 * 1.006}

    def get_price(self, symbol):
        return self.BASIS[symbol]


PROVIDERS = {"cboe": CboeDelayedProvider, "demo": DemoProvider}
