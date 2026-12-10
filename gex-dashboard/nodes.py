"""Per-strike GEX through the session ("nodes"), for the Price + GEX chart.

Every fresh GEX computation adds a snapshot of the largest strikes by |net GEX|, so the chart can
draw each level as a row of dots that grow and shrink with the gamma sitting at that strike.
Snapshots are kept for the current New York trading day in premium_data/nodes_<date>.json, so a
restart keeps the day. History only builds while the server is running and the instrument / expiry
window is being computed (by an open dashboard, or by --record).
"""

import json
import math
import os
import random
import threading
import time
from datetime import datetime, timedelta

from providers import NY

TOP = 40            # strikes kept per snapshot
MIN_GAP = 20        # seconds between two snapshots of the same instrument and window
SAVE_EVERY = 60     # seconds between writes to disk


def _key(inst, window):
    return "%s|%s" % (inst, "all" if window is None else window)


def _snapshot(res):
    rows = sorted(res.get("strikes") or [], key=lambda r: -abs(r["net"]))[:TOP]
    return [[r["strike"], round(r["net"])] for r in rows]


class NodeHistory:
    def __init__(self, folder):
        self.folder = folder
        self.lock = threading.Lock()
        self.day, self.points, self.saved = None, {}, 0.0
        day = datetime.now(NY).date()
        try:
            with open(self._path(day)) as f:
                self.points, self.day = json.load(f), day
        except (OSError, ValueError):
            pass

    def _path(self, day):
        return os.path.join(self.folder, "nodes_%s.json" % day.isoformat())

    def add(self, inst, window, res):
        if res.get("empty") or not res.get("strikes"):
            return
        now = time.time()
        today = datetime.now(NY).date()
        with self.lock:
            if self.day != today:
                self.day, self.points = today, {}
            pts = self.points.setdefault(_key(inst, window), [])
            p = {"t": round(now), "px": res.get("spot"), "n": _snapshot(res)}
            if pts and now - pts[-1]["t"] < MIN_GAP:
                pts[-1] = p
            else:
                pts.append(p)
            if now - self.saved >= SAVE_EVERY:
                self.saved = now
                os.makedirs(self.folder, exist_ok=True)
                tmp = self._path(self.day) + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.points, f)
                os.replace(tmp, self._path(self.day))

    def series(self, inst, window, cur=None):
        with self.lock:
            day = self.day or datetime.now(NY).date()
            return {"day": day.isoformat(), "points": list(self.points.get(_key(inst, window), []))}


class DemoNodeHistory:
    """Synthetic session for --demo: each strike builds or unwinds toward its current value."""

    def add(self, inst, window, res):
        pass

    def series(self, inst, window, cur):
        now = datetime.now(NY)
        day = now.date()
        o = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY).timestamp()
        c = o + 6.5 * 3600
        end = min(c, now.timestamp())
        if now.weekday() >= 5 or end < o + 1800:
            # weekend or before the open: show a whole session that ends now, so the chart has dots
            o, end = now.timestamp() - 6.5 * 3600, now.timestamp()
        snap = _snapshot(cur)
        shapes = {}
        for k, _ in snap:
            rng = random.Random("%s%s" % (inst, k))
            shapes[k] = (rng.random() < 0.3, 0.4 + rng.random() * 1.4, rng.random() * math.pi * 2)
        pts, t = [], o
        while t <= end:
            f = (t - o) / max(1.0, end - o)
            n = []
            for k, v in snap:
                shrink, curve, ph = shapes[k]
                g = (1.8 - 0.8 * f) if shrink else (0.15 + 0.85 * f ** curve)
                g *= 1 + 0.08 * math.sin(f * 9 + ph)
                n.append([k, round(v * g)])
            pts.append({"t": round(t), "px": cur.get("spot"), "n": n})
            t += 300
        return {"day": day.isoformat(), "points": pts, "demo": True}
