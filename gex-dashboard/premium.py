"""Intraday net call / net put premium, estimated from free delayed option snapshots.

Paid services (Unusual Whales, etc.) build this from every individual trade. The free CBOE
feed only gives a snapshot per contract (today's volume, last trade, bid, ask), so this module
polls it and works with the change between snapshots:

    new contracts traded   = volume now - volume at the previous poll
    premium                = new contracts x last trade price x 100
    side (+ bought, - sold) = where the last trade sits between bid and ask
                             (at the ask = +1, at the bid = -1, mid = 0, in between = a fraction)

Net call premium = sum of signed call premium, net put premium likewise, both since tracking
started today. The series is saved to premium_data/ so a restart picks up where it left off.
"""

import json
import math
import os
import random
import threading
import time
from datetime import datetime, timedelta

from providers import NY

SESSION = ((9, 30), (16, 0))


def session_bounds(day):
    """(open, close) epoch seconds for a NY date."""
    o = datetime(day.year, day.month, day.day, *SESSION[0], tzinfo=NY)
    c = datetime(day.year, day.month, day.day, *SESSION[1], tzinfo=NY)
    return o.timestamp(), c.timestamp()


def trade_side(last, bid, ask):
    """+1 if the last trade was at the ask (bought), -1 at the bid (sold), a fraction in between."""
    if last <= 0 or bid <= 0 or ask <= bid:
        return 0.0
    mid, half = (bid + ask) / 2, (ask - bid) / 2
    return max(-1.0, min(1.0, (last - mid) / half))


def _parse_asof(asof):
    """CBOE's timestamp ('2024-03-13 11:45:02', New York time) as epoch seconds, else None."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(asof)[:19], fmt).replace(tzinfo=NY).timestamp()
        except ValueError:
            pass
    return None


class Leg:
    """Running totals for one option chain (SPY, QQQ, SPX or NDX) for one day."""

    def __init__(self):
        self.prev = {}   # contract key -> volume at previous poll
        self.call = self.put = 0.0          # signed premium, $
        self.cvol = self.pvol = 0.0         # signed contracts
        self.vol = self.prem = 0.0          # gross contracts / gross premium

    def update(self, chain, first):
        for o in chain.options:
            key = "%s%s%g" % (o.expiry.strftime("%y%m%d"), "C" if o.is_call else "P", o.strike)
            before = self.prev.get(key)
            self.prev[key] = o.volume
            if first or before is None:
                continue                      # baseline: count only flow seen from now on
            dv = o.volume - before if o.volume >= before else o.volume  # volume resets at a new day
            if dv <= 0:
                continue
            px = o.last or ((o.bid + o.ask) / 2 if o.ask > 0 else 0)
            prem = dv * px * o.multiplier
            side = trade_side(o.last, o.bid, o.ask)
            self.vol += dv
            self.prem += prem
            if o.is_call:
                self.call += side * prem
                self.cvol += side * dv
            else:
                self.put += side * prem
                self.pvol += side * dv

    def dump(self):
        return {"prev": self.prev, "call": self.call, "put": self.put, "cvol": self.cvol,
                "pvol": self.pvol, "vol": self.vol, "prem": self.prem}

    @classmethod
    def load(cls, d):
        leg = cls()
        for k, v in d.items():
            setattr(leg, k, v)
        return leg


class PremiumTracker:
    def __init__(self, app, instruments, folder):
        self.app, self.instruments, self.folder = app, instruments, folder
        self.lock = threading.Lock()
        self.day = None
        self.legs = {}      # chain symbol -> Leg
        self.points = {}    # instrument -> [point]
        self.started = None
        self.error = None
        self._load()

    # ---- persistence ----
    def _path(self, day):
        return os.path.join(self.folder, "premium_%s.json" % day.isoformat())

    def _load(self):
        day = datetime.now(NY).date()
        try:
            with open(self._path(day)) as f:
                d = json.load(f)
            self.day, self.started, self.points = day, d["started"], d["points"]
            self.legs = {k: Leg.load(v) for k, v in d["legs"].items()}
        except (OSError, ValueError, KeyError):
            pass

    def _save(self):
        os.makedirs(self.folder, exist_ok=True)
        tmp = self._path(self.day) + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"started": self.started, "points": self.points,
                       "legs": {k: v.dump() for k, v in self.legs.items()}}, f)
        os.replace(tmp, self._path(self.day))

    # ---- polling ----
    def start(self, every):
        def loop():
            while True:
                try:
                    self.poll()
                    self.error = None
                except Exception as e:  # keep polling through network blips
                    self.error = "%s: %s" % (type(e).__name__, e)
                time.sleep(every)
        threading.Thread(target=loop, name="premium", daemon=True).start()

    def poll(self):
        symbols = sorted({s for spec in self.instruments.values() for s in spec["legs"]})
        chains = {s: self.app.chain(s) for s in symbols}
        now = datetime.now(NY)
        with self.lock:
            if self.day != now.date():
                self.day, self.legs, self.points, self.started = now.date(), {}, {}, None
            for s, ch in chains.items():
                first = s not in self.legs
                leg = self.legs.setdefault(s, Leg())
                leg.update(ch, first)
            t = _parse_asof(chains[symbols[0]].asof) or time.time()
            if self.started is None:
                self.started = t
            o, c = session_bounds(self.day)
            if not (o - 600 <= t <= c + 900):
                return  # outside the session the snapshot doesn't change
            for inst, spec in self.instruments.items():
                legs = [self.legs[s] for s in spec["legs"]]
                try:
                    px = self.app.gex(inst, 45, None)["spot"]
                except Exception:
                    px = None
                pts = self.points.setdefault(inst, [])
                p = {"t": round(t), "px": px}
                for k in ("call", "put", "cvol", "pvol", "vol", "prem"):
                    p[k] = round(sum(getattr(l, k) for l in legs), 2)
                if pts and pts[-1]["t"] == p["t"]:
                    pts[-1] = p     # same delayed snapshot as last time
                else:
                    pts.append(p)
            self._save()

    def series(self, inst):
        with self.lock:
            day = self.day or datetime.now(NY).date()
            return day, self.started, list(self.points.get(inst, []))


class DemoPremium:
    """Synthetic intraday flow for --demo: a full session up to now (or the last full session)."""

    BASE = {"SPY": 2.5e6, "QQQ": 1.6e6, "SPX": 9e6, "NDX": 2.2e6, "ES": 11e6, "NQ": 3.8e6}

    def series(self, inst, spot):
        now = datetime.now(NY)
        day = now.date()
        o, c = session_bounds(day)
        if now.weekday() >= 5 or now.timestamp() < o + 1800:
            day -= timedelta(days=1)
            while day.weekday() >= 5:
                day -= timedelta(days=1)
            o, c = session_bounds(day)
        end = min(c, now.timestamp())
        rng = random.Random(inst + day.isoformat())
        scale = self.BASE[inst]
        call = put = cvol = pvol = vol = prem = 0.0
        px, pts = spot * (1 + rng.gauss(0, 0.003)), []
        drift_c, drift_p = rng.gauss(0, 1), rng.gauss(0.4, 1)
        t = o
        while t <= end:
            frac = (t - o) / (c - o)
            burst = 1 + 3 * math.exp(-frac * 12)        # heavy opening flow
            dc = (rng.gauss(drift_c * 0.04, 1) + (6 * rng.random() if rng.random() < 0.01 else 0)) * scale / 60 * burst
            dp = (rng.gauss(drift_p * 0.04, 1) + (6 * rng.random() if rng.random() < 0.01 else 0)) * scale / 60 * burst
            call += dc
            put += dp
            ret = (dc - dp) / scale * 0.0006 + rng.gauss(0, 0.0005)
            px *= 1 + ret
            v = abs(rng.gauss(1, 0.4)) * scale / 4000 * burst
            vol += v
            prem += v * 800
            cvol += dc / 400
            pvol += dp / 400
            pts.append({"t": round(t), "px": round(px, 2), "call": round(call), "put": round(put),
                        "cvol": round(cvol), "pvol": round(pvol), "vol": round(vol), "prem": round(prem)})
            t += 60
        return day, o, pts


HIST_KEYS = ("total", "flip", "call_wall", "put_wall", "dex", "vanna", "charm")


class LevelsHistory:
    """GEX, HVL, walls and the other greek totals, recorded at every poll through the session."""

    WINDOWS = (0, 45)   # 0DTE and the default 45-day window

    def __init__(self, app, instruments, folder):
        self.app, self.instruments, self.folder = app, instruments, folder
        self.lock = threading.Lock()
        self.day, self.points, self.error = None, {}, None
        day = datetime.now(NY).date()
        try:
            with open(self._path(day)) as f:
                self.points, self.day = json.load(f), day
        except (OSError, ValueError):
            pass

    def _path(self, day):
        return os.path.join(self.folder, "levels_%s.json" % day.isoformat())

    def start(self, every):
        def loop():
            while True:
                try:
                    self.record()
                    self.error = None
                except Exception as e:
                    self.error = "%s: %s" % (type(e).__name__, e)
                time.sleep(every)
        threading.Thread(target=loop, name="levels-history", daemon=True).start()

    def record(self):
        now = datetime.now(NY)
        o, c = session_bounds(now.date())
        new = {}
        for inst in self.instruments:
            for w in self.WINDOWS:
                r = self.app.gex(inst, w, None)
                if r.get("empty"):
                    continue
                t = _parse_asof(r["legs"][0]["asof"]) or time.time()
                if not (o - 600 <= t <= c + 900):
                    continue
                p = {"t": round(t), "px": r["spot"], "total": r["total"], "flip": r["flip"],
                     "call_wall": r["call_wall"], "put_wall": r["put_wall"], "dex": r["total_dex"],
                     "vanna": r["total_vanna"], "charm": r["total_charm"]}
                new["%s|%s" % (inst, w)] = p
        with self.lock:
            if self.day != now.date():
                self.day, self.points = now.date(), {}
            for k, p in new.items():
                pts = self.points.setdefault(k, [])
                if pts and pts[-1]["t"] == p["t"]:
                    pts[-1] = p
                else:
                    pts.append(p)
            if new:
                os.makedirs(self.folder, exist_ok=True)
                tmp = self._path(self.day) + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.points, f)
                os.replace(tmp, self._path(self.day))

    def series(self, inst, window, cur=None):
        with self.lock:
            day = self.day or datetime.now(NY).date()
            return day, list(self.points.get("%s|%s" % (inst, window), []))


class DemoLevelsHistory:
    """Synthetic session of levels for --demo, ending at the current levels."""

    error = None

    def series(self, inst, window, cur):
        now = datetime.now(NY)
        day = now.date()
        o, c = session_bounds(day)
        if now.weekday() >= 5 or now.timestamp() < o + 1800:
            day -= timedelta(days=1)
            while day.weekday() >= 5:
                day -= timedelta(days=1)
            o, c = session_bounds(day)
        end = min(c, now.timestamp())
        rng = random.Random("lv" + inst + str(window) + day.isoformat())
        n = int((end - o) // 60) + 1
        step = {"SPY": 1, "QQQ": 1, "SPX": 5, "ES": 5, "NDX": 25, "NQ": 25}[inst]
        spot = cur["spot"]
        # walk backwards from the current values so the series ends where the other views are
        vals = {k: cur.get(k) for k in ("total", "flip", "call_wall", "put_wall")}
        vals.update(px=spot, dex=cur["total_dex"], vanna=cur["total_vanna"], charm=cur["total_charm"])
        out = []
        for i in range(n):
            t = end - i * 60
            out.append({"t": round(t), **{k: v for k, v in vals.items()}})
            vals["px"] *= 1 - rng.gauss(0, 0.0003)
            for k in ("total", "dex", "vanna", "charm"):
                vals[k] -= abs(vals[k] or 1) * rng.gauss(0, 0.02)
            if vals["flip"]:
                vals["flip"] -= spot * rng.gauss(0, 0.0002)
            for k in ("call_wall", "put_wall"):
                if rng.random() < 0.012:
                    vals[k] -= step * rng.choice((-1, 1)) * (5 if step == 1 else 1)
        return day, out[::-1]
