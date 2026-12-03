"""Recording mode: saves every option-chain snapshot the server receives, for later backtesting.

Raw chains are stored (not computed GEX), so a backtest can re-run gex.compute with any model,
bin size or expiry window.

Layout (one folder per New York trading date):

    recordings/2026-11-24/SPY.jsonl.gz       one JSON line per snapshot
    recordings/2026-11-24/_futures.jsonl.gz  futures prices used for ES / NQ

Snapshot line:
    {"t": epoch seconds, "asof": "...", "spot": 723.5, "src": "Schwab real-time", "mult": 100,
     "opts": [[expiry "YYMMDD", strike, "C"/"P", open_interest or null, iv, gamma, volume, last, bid, ask], ...]}

Open interest only changes overnight, so it is written in the first snapshot of the day for a symbol
and left null afterwards (the reader fills it back in). Contracts with no OI and no volume are skipped.
Files are gzip members appended one per snapshot, so they are safe to read even if the server is killed.

Replay:
    from recorder import Recorder
    for t, chain in Recorder("recordings").chains("2026-11-24", "SPY"):
        ...   # chain is a providers.Chain, same as live
"""

import gzip
import json
import os
import threading
import time
from datetime import date, datetime

from providers import NY, Chain, Option

MIN_GAP = 5.0   # seconds; ignore duplicate pushes of the same symbol closer together than this


def _expiry(code):
    return datetime(2000 + int(code[:2]), int(code[2:4]), int(code[4:6]), 16, 0, tzinfo=NY)


class Recorder:
    def __init__(self, folder, enabled=False):
        self.folder = folder
        self.enabled = enabled
        self.lock = threading.Lock()
        self.last = {}        # symbol -> time of last write
        self.has_oi = set()   # (day, symbol) already holding a full-OI baseline
        self.count = 0
        self.started = None
        self.error = None

    # ---- control ----
    def set(self, on):
        with self.lock:
            self.enabled = bool(on)
            if on and self.started is None:
                self.started = time.time()

    def status(self):
        days = sorted(os.listdir(self.folder)) if os.path.isdir(self.folder) else []
        size = 0
        for d in days:
            p = os.path.join(self.folder, d)
            if os.path.isdir(p):
                size += sum(os.path.getsize(os.path.join(p, f)) for f in os.listdir(p))
        return {"recording": self.enabled, "snapshots": self.count, "since": self.started,
                "days": [d for d in days if not d.startswith(".")], "bytes": size,
                "folder": self.folder, "error": self.error}

    # ---- writing ----
    def _append(self, day, name, obj):
        d = os.path.join(self.folder, day)
        os.makedirs(d, exist_ok=True)
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        with open(os.path.join(d, name + ".jsonl.gz"), "ab") as f:
            f.write(gzip.compress(line, 6))

    def chain(self, chain):
        """Called every time a fresh chain arrives from the data provider."""
        if not self.enabled:
            return
        try:
            now = time.time()
            with self.lock:
                if now - self.last.get(chain.symbol, 0) < MIN_GAP:
                    return
                self.last[chain.symbol] = now
                day = datetime.now(NY).date().isoformat()
                base = (day, chain.symbol) not in self.has_oi
                opts = []
                for o in chain.options:
                    if o.open_interest <= 0 and o.volume <= 0:
                        continue
                    opts.append([o.expiry.strftime("%y%m%d"), o.strike, "C" if o.is_call else "P",
                                 o.open_interest if base else None, round(o.iv, 5), round(o.gamma, 6),
                                 o.volume, o.last, o.bid, o.ask])
                snap = {"t": round(now, 1), "asof": chain.asof, "spot": chain.spot, "src": chain.source,
                        "mult": chain.options[0].multiplier if chain.options else 100, "opts": opts}
                self._append(day, chain.symbol, snap)
                self.has_oi.add((day, chain.symbol))
                self.count += 1
                self.error = None
        except Exception as e:   # never let recording break the dashboard
            self.error = "%s: %s" % (type(e).__name__, e)

    def future(self, symbol, price, label=""):
        if not self.enabled:
            return
        try:
            with self.lock:
                self._append(datetime.now(NY).date().isoformat(), "_futures",
                             {"t": round(time.time(), 1), "sym": symbol, "px": price, "src": label})
        except Exception as e:
            self.error = "%s: %s" % (type(e).__name__, e)

    # ---- reading ----
    def days(self):
        if not os.path.isdir(self.folder):
            return []
        return sorted(d for d in os.listdir(self.folder) if os.path.isdir(os.path.join(self.folder, d)))

    def symbols(self, day):
        d = os.path.join(self.folder, str(day))
        return sorted(f[:-9] for f in os.listdir(d) if f.endswith(".jsonl.gz") and not f.startswith("_"))

    def _lines(self, day, name):
        path = os.path.join(self.folder, str(day), name + ".jsonl.gz")
        if not os.path.isfile(path):
            return
        try:
            with gzip.open(path, "rt") as f:
                for line in f:
                    if line.strip():
                        yield json.loads(line)
        except EOFError:
            return   # last member was cut off by a kill; everything before it is intact

    def chains(self, day, symbol):
        """Yield (epoch seconds, Chain) for each recorded snapshot of the day, in order."""
        oi = {}   # (expiry, strike, cp) -> open interest from the baseline snapshot
        for s in self._lines(day, symbol):
            options = []
            for exp, strike, cp, open_int, iv, gamma, vol, last, bid, ask in s["opts"]:
                key = (exp, strike, cp)
                if open_int is not None:
                    oi[key] = open_int
                options.append(Option(strike=strike, expiry=_expiry(exp), is_call=(cp == "C"),
                                      open_interest=oi.get(key, 0.0), iv=iv, gamma=gamma, volume=vol,
                                      last=last, bid=bid, ask=ask, multiplier=s.get("mult", 100)))
            yield s["t"], Chain(symbol, s["spot"], s["asof"], s["src"], options)

    def futures(self, day, symbol):
        """Yield (epoch seconds, price) for a futures symbol such as ES=F."""
        for s in self._lines(day, "_futures"):
            if s["sym"] == symbol:
                yield s["t"], s["px"]
