"""Real-time data from the Schwab Trader API (free with a Schwab / thinkorswim account).

One-time setup (see README, "Real-time data with Schwab"):

    python3 schwab.py setup     # saves your app key + secret, then logs you in
    python3 schwab.py login     # log in again (needed about once a week)
    python3 schwab.py test      # check that chains and quotes come through

Tokens are kept in schwab_tokens.json next to this file. The access token lasts 30 minutes and is
refreshed automatically; the refresh token lasts 7 days, after which Schwab makes you log in again.
"""

import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime

from providers import NY, UA, Chain, Option, _SSL

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "schwab_config.json")
TOKENS = os.path.join(HERE, "schwab_tokens.json")
API = "https://api.schwabapi.com"
AUTH_URL = API + "/v1/oauth/authorize"
TOKEN_URL = API + "/v1/oauth/token"
DEFAULT_CALLBACK = "https://127.0.0.1"


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def configured():
    return bool(_read(CONFIG)) and bool(_read(TOKENS))


class SchwabError(RuntimeError):
    pass


class SchwabClient:
    def __init__(self):
        cfg = _read(CONFIG)
        if not cfg:
            raise SchwabError("Schwab is not set up. Run: python3 schwab.py setup")
        self.key, self.secret = cfg["app_key"], cfg["app_secret"]
        self.callback = cfg.get("callback", DEFAULT_CALLBACK)
        self.tokens = _read(TOKENS) or {}
        self.lock = threading.Lock()

    # ---- OAuth ----
    def _basic(self):
        return base64.b64encode(("%s:%s" % (self.key, self.secret)).encode()).decode()

    def _token_request(self, form):
        req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(form).encode(), method="POST", headers={
            "Authorization": "Basic " + self._basic(), "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=20, context=_SSL) as r:
                tok = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            raise SchwabError("Schwab login failed (%s): %s. Run: python3 schwab.py login" % (e.code, body)) from e
        tok["obtained"] = time.time()
        tok.setdefault("refresh_token", self.tokens.get("refresh_token"))
        # the 7-day clock starts at login; refreshing the access token doesn't extend it
        tok["refresh_obtained"] = tok["obtained"] if form["grant_type"] == "authorization_code" \
            else self.tokens.get("refresh_obtained", tok["obtained"])
        self.tokens = tok
        _write(TOKENS, tok)
        return tok

    def login_url(self):
        return AUTH_URL + "?" + urllib.parse.urlencode({"client_id": self.key, "redirect_uri": self.callback})

    def exchange(self, redirected_url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(redirected_url.strip()).query)
        if "code" not in q:
            raise SchwabError("That URL has no ?code= in it. Copy the whole address from the browser bar.")
        return self._token_request({"grant_type": "authorization_code", "code": q["code"][0],
                                    "redirect_uri": self.callback})

    def access_token(self, force=False):
        with self.lock:
            t = self.tokens
            if not t.get("refresh_token"):
                raise SchwabError("Not logged in to Schwab. Run: python3 schwab.py login")
            if time.time() - t.get("refresh_obtained", 0) > 7 * 86400 - 300:
                raise SchwabError("Schwab login expired (it lasts 7 days). Run: python3 schwab.py login")
            if force or time.time() - t.get("obtained", 0) > t.get("expires_in", 1800) - 120:
                t = self._token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
            return t["access_token"]

    # ---- market data ----
    def get(self, path, **params):
        url = API + path + "?" + urllib.parse.urlencode(params)
        for attempt in (0, 1):
            req = urllib.request.Request(url, headers={**UA, "Authorization": "Bearer " + self.access_token(attempt == 1)})
            try:
                with urllib.request.urlopen(req, timeout=30, context=_SSL) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    continue   # token went stale early: refresh and retry once
                body = e.read().decode(errors="replace")[:300]
                raise SchwabError("Schwab %s %s: %s" % (e.code, path, body)) from e


_CLIENT = None


def client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = SchwabClient()
    return _CLIENT


# Schwab names indices with a $ and futures with a /
SYMBOL = {"SPX": "$SPX", "NDX": "$NDX", "^GSPC": "$SPX", "^NDX": "$NDX", "ES=F": "/ES", "NQ=F": "/NQ"}
STRIKES = {"SPX": 400, "NDX": 300}   # strikes per expiry around spot (index strikes are 5 / 25 points wide)


class SchwabProvider:
    """Real-time option chains with greeks and open interest."""

    name = "Schwab real-time"
    DAYS = 60   # expiries out to this many days; the dashboard's widest default window is 45

    def get_chain(self, symbol):
        today = datetime.now(NY).date()
        to = datetime.fromordinal(today.toordinal() + self.DAYS).date()
        raw = client().get("/marketdata/v1/chains", symbol=SYMBOL.get(symbol, symbol), contractType="ALL",
                           includeUnderlyingQuote="true", strikeCount=STRIKES.get(symbol, 160),
                           fromDate=today.isoformat(), toDate=to.isoformat())
        if raw.get("status") == "FAILED":
            raise SchwabError("Schwab returned no chain for %s" % symbol)
        und = raw.get("underlying") or {}
        spot = raw.get("underlyingPrice") or und.get("last") or und.get("mark")
        options = []
        for side, is_call in (("callExpDateMap", True), ("putExpDateMap", False)):
            for exp_key, strikes in (raw.get(side) or {}).items():
                y, m, d = (int(x) for x in exp_key.split(":")[0].split("-"))
                exp = datetime(y, m, d, 16, 0, tzinfo=NY)
                for contracts in strikes.values():
                    for c in contracts:
                        iv = c.get("volatility")
                        iv = iv / 100.0 if isinstance(iv, (int, float)) and iv > 0 else 0.0
                        g = c.get("gamma")
                        options.append(Option(
                            strike=float(c["strikePrice"]), expiry=exp, is_call=is_call,
                            open_interest=float(c.get("openInterest") or 0), iv=iv,
                            gamma=g if isinstance(g, (int, float)) and g > 0 else 0.0,
                            volume=float(c.get("totalVolume") or 0), last=float(c.get("last") or 0),
                            bid=float(c.get("bid") or 0), ask=float(c.get("ask") or 0),
                            multiplier=int(c.get("multiplier") or 100)))
        asof = datetime.now(NY).strftime("%Y-%m-%d %H:%M:%S")
        return Chain(symbol, float(spot), asof, self.name, options)


class SchwabFuturesPrice:
    label = "Schwab"

    def get_price(self, symbol):
        sym = SYMBOL.get(symbol, symbol)
        raw = client().get("/marketdata/v1/quotes", symbols=sym, fields="quote")
        for v in raw.values():
            q = v.get("quote", {}) if isinstance(v, dict) else {}
            px = q.get("lastPrice") or q.get("mark")
            if px:
                return float(px)
        raise SchwabError("No Schwab quote for %s" % sym)


class SchwabCandles:
    """Intraday bars. Schwab offers 1/5/10/15/30-minute bars, so 1h is built from 30-minute bars."""

    DAYS = {1: 1, 5: 2, 15: 5, 30: 10, 60: 10}

    def get_candles(self, symbol, minutes=5):
        freq = 30 if minutes == 60 else minutes
        raw = client().get("/marketdata/v1/pricehistory", symbol=SYMBOL.get(symbol, symbol), periodType="day",
                           period=self.DAYS.get(minutes, 2), frequencyType="minute", frequency=freq,
                           needExtendedHoursData="false")
        out = [{"time": c["datetime"] // 1000, "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"]}
               for c in raw.get("candles", [])]
        if minutes == 60:
            merged = []
            for c in out:
                start = c["time"] - c["time"] % 3600
                if merged and merged[-1]["time"] == start:
                    m = merged[-1]
                    m["high"], m["low"], m["close"] = max(m["high"], c["high"]), min(m["low"], c["low"]), c["close"]
                else:
                    merged.append({**c, "time": start})
            out = merged
        if not out:
            raise SchwabError("Schwab returned no bars for %s" % symbol)
        return out


class Fallback:
    """Try the primary source; on any error use the backup and remember why."""

    def __init__(self, primary, backup, method):
        self.primary, self.backup, self.method = primary, backup, method
        self.error = None
        self.name = getattr(primary, "name", "")
        self.label = getattr(primary, "label", "")

    def __call__(self, *a, **k):
        try:
            v = getattr(self.primary, self.method)(*a, **k)
            self.error = None
            return v
        except Exception as e:
            if not self.error:
                print("[schwab] %s failed, using %s: %s" % (self.method, type(self.backup).__name__, e), file=sys.stderr)
            self.error = "%s: %s" % (type(e).__name__, e)
            return getattr(self.backup, self.method)(*a, **k)


class FallbackProvider:
    def __init__(self, primary, backup):
        self._f = Fallback(primary, backup, "get_chain")
        self.primary, self.backup = primary, backup

    @property
    def name(self):
        return self.primary.name if not self._f.error else "%s (Schwab failed: %s)" % (self.backup.name, self._f.error[:120])

    def get_chain(self, symbol):
        ch = self._f(symbol)
        if self._f.error:
            ch.source = self.name
        return ch


class FallbackFutures:
    def __init__(self, primary, backup):
        self._f = Fallback(primary, backup, "get_price")
        self.primary, self.backup = primary, backup

    @property
    def label(self):
        return self.primary.label if not self._f.error else self.backup.label

    def get_price(self, symbol):
        return self._f(symbol)


class FallbackCandles:
    def __init__(self, primary, backup):
        self._f = Fallback(primary, backup, "get_candles")

    def get_candles(self, symbol, minutes=5):
        return self._f(symbol, minutes)


# ---- command line ----
def _login(c):
    url = c.login_url()
    print("\n1. A browser window will open on Schwab's login page (if not, open this link):\n\n   %s\n" % url)
    print("2. Log in with your Schwab / thinkorswim username, accept, and pick your account.")
    print("3. The browser then goes to a page that won't load (%s/...). That's expected." % c.callback)
    print("   Copy the WHOLE address from the browser bar and paste it here.\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    c.exchange(input("Paste the address: "))
    print("\nLogged in. The dashboard will use Schwab real-time data next time you start it.")
    print("Schwab makes you log in again every 7 days: run  python3 schwab.py login")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "help"
    if cmd == "setup":
        print("Enter the App Key and Secret from your app at https://developer.schwab.com (Dashboard > View Details).")
        key = input("App Key: ").strip()
        secret = input("Secret: ").strip()
        cb = input("Callback URL [%s]: " % DEFAULT_CALLBACK).strip() or DEFAULT_CALLBACK
        _write(CONFIG, {"app_key": key, "app_secret": secret, "callback": cb})
        _login(SchwabClient())
    elif cmd == "login":
        _login(SchwabClient())
    elif cmd == "test":
        ch = SchwabProvider().get_chain("SPY")
        print("SPY %.2f, %d contracts, %d with open interest" % (ch.spot, len(ch.options), sum(o.open_interest > 0 for o in ch.options)))
        for s in ("ES=F", "NQ=F"):
            try:
                print("%s %.2f" % (SYMBOL[s], SchwabFuturesPrice().get_price(s)))
            except Exception as e:
                print("%s quote failed (%s); the dashboard will use Yahoo for it" % (SYMBOL[s], e))
    else:
        print(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except (SchwabError, KeyboardInterrupt) as e:
        sys.exit(str(e) or "Cancelled")
