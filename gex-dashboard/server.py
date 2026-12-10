"""GEX dashboard server. Python 3.9+, standard library only.

    python server.py            # live CBOE delayed data, http://localhost:8050
    python server.py --demo     # synthetic data, works offline
    python server.py --port 9000 --refresh 30
"""

import argparse
import bisect
import json
import mimetypes
import os
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Windows registries often lack font types; the UI ships its own fonts.
mimetypes.add_type("font/woff2", ".woff2")

import gex
import nodes
import providers
import recorder
import schwab

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")

# Each dashboard instrument is built from one or more option chains ("legs").
# Futures have no free options feed, so ES/NQ reuse the index + ETF chains and
# rescale every strike by futures_price / underlying_price.
INSTRUMENTS = {
    "SPY": {"legs": ["SPY"], "bin": 1, "chart": "SPY"},
    "QQQ": {"legs": ["QQQ"], "bin": 1, "chart": "QQQ"},
    "SPX": {"legs": ["SPX"], "bin": 5, "chart": "^GSPC"},
    "NDX": {"legs": ["NDX"], "bin": 25, "chart": "^NDX"},
    "ES": {"legs": ["SPX", "SPY"], "bin": 5, "future": "ES=F", "chart": "ES=F"},
    "NQ": {"legs": ["NDX", "QQQ"], "bin": 25, "future": "NQ=F", "chart": "NQ=F"},
}


class Cache:
    def __init__(self, ttl):
        self.ttl, self.data, self.lock = ttl, {}, threading.Lock()

    def get(self, key, fn):
        with self.lock:
            hit = self.data.get(key)
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1]
        val = fn()
        with self.lock:
            self.data[key] = (time.time(), val)
        return val


class App:
    def __init__(self, provider, fut_provider, refresh, candles=None, demo=False):
        self.provider, self.fut, self.refresh = provider, fut_provider, refresh
        self.candle_src = candles
        # per-strike GEX through the session, for the Price + GEX chart's dotted levels
        self.nodes = nodes.DemoNodeHistory() if demo else nodes.NodeHistory(os.path.join(HERE, "premium_data"))
        self.chains = Cache(refresh)
        self.results = Cache(refresh)
        self.rec = recorder.Recorder(os.path.join(HERE, "recordings"))   # recording mode, off unless enabled

    def chain(self, sym):
        def fetch():
            ch = self.provider.get_chain(sym)
            self.rec.chain(ch)      # every fresh push of data is recorded when recording is on
            return ch
        return self.chains.get(("chain", sym), fetch)

    def gex(self, inst, max_dte, fut_override):
        spec = INSTRUMENTS[inst]
        key = (inst, max_dte, fut_override)

        def compute():
            res = self._compute(inst, spec, max_dte, fut_override)
            if fut_override is None:
                try:
                    self.nodes.add(inst, max_dte, res)
                except Exception:
                    traceback.print_exc()
            return res
        return self.results.get(key, compute)

    def candles(self, inst, minutes=5):
        sym = INSTRUMENTS[inst]["chart"]
        def get():
            if isinstance(self.candle_src, providers.DemoCandles):
                return self.candle_src.get_candles(sym, self.gex(inst, 45, None)["spot"], minutes)
            return self.candle_src.get_candles(sym, minutes)
        return self.chains.get(("candles", sym, minutes), get)

    def sheet(self, max_dte):
        rows = []
        for inst in INSTRUMENTS:
            try:
                r = self.gex(inst, max_dte, None)
                rows.append({k: r.get(k) for k in (
                    "instrument", "spot", "flip", "call_wall", "put_wall", "abs_wall", "implied_move",
                    "total", "pc_oi_ratio", "gamma_ratio", "max_pain", "empty", "note")})
            except Exception as e:
                rows.append({"instrument": inst, "error": "%s: %s" % (type(e).__name__, e)})
        return {"rows": rows, "computed_at": time.strftime("%Y-%m-%d %H:%M:%S")}

    def _compute(self, inst, spec, max_dte, fut_override):
        chains = [self.chain(s) for s in spec["legs"]]
        note, fut_price, fut_src = None, None, None
        if "future" in spec:
            if fut_override:
                fut_price, fut_src = fut_override, "manual"
            else:
                try:
                    def fetch_fut():
                        px = self.fut.get_price(spec["future"])
                        self.rec.future(spec["future"], px, self.fut.label)
                        return px
                    fut_price = self.chains.get(("fut", spec["future"]), fetch_fut)
                    fut_src = "%s %s" % (self.fut.label, spec["future"])
                except Exception as e:  # fall back to zero basis
                    fut_price, fut_src = chains[0].spot, "unavailable (%s), basis set to 0" % type(e).__name__
            legs = [(c, fut_price / c.spot) for c in chains]
            note = ("Approximation: no free %s options data, so this is %s dealer gamma "
                    "rescaled to %s prices (x%.4f vs %s, basis from %s)."
                    % (inst, " + ".join(spec["legs"]), inst, fut_price / chains[0].spot,
                       spec["legs"][0], fut_src))
        else:
            legs = [(c, 1.0) for c in chains]
        res = gex.compute(legs, spec["bin"], max_dte=max_dte)
        res.update({
            "instrument": inst,
            "legs": [{"symbol": c.symbol, "spot": c.spot, "asof": c.asof, "ratio": r} for c, r in legs],
            "source": chains[0].source,
            "note": note,
            "future_price": fut_price,
            "max_dte": max_dte,
            "computed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "refresh": self.refresh,
        })
        return res


    def replay_days(self, inst):
        """Recorded dates that contain every option-chain leg required by an instrument."""
        spec = INSTRUMENTS[inst]
        out = []
        for day in self.rec.days():
            symbols = set(self.rec.symbols(day))
            if all(sym in symbols for sym in spec["legs"]):
                out.append(day)
        return out

    def replay_times(self, inst, day):
        """Snapshot timestamps at which all required option-chain legs are available."""
        spec = INSTRUMENTS[inst]
        series = {s: list(self.rec.chains(day, s)) for s in spec["legs"]}
        if not all(series.values()):
            return []
        times = {s: [t for t, _ in values] for s, values in series.items()}
        result = []
        for t, _ in series[spec["legs"][0]]:
            if all(bisect.bisect_right(times[s], t) > 0 for s in spec["legs"]):
                result.append(t)
        return result

    def replay_frame(self, inst, day, timestamp, max_dte):
        """Calculate the complete GEX result using the last recorded snapshot at/before timestamp."""
        spec = INSTRUMENTS[inst]
        series = {s: list(self.rec.chains(day, s)) for s in spec["legs"]}
        chains = []
        for sym in spec["legs"]:
            values = series[sym]
            if not values:
                raise ValueError("No recording for %s on %s" % (sym, day))
            times = [t for t, _ in values]
            i = bisect.bisect_right(times, timestamp) - 1
            if i < 0:
                raise ValueError("No %s snapshot at or before the selected time" % sym)
            chains.append(values[i][1])

        now = datetime.fromtimestamp(timestamp, providers.NY)
        fut_price, fut_src = None, None
        if "future" in spec:
            futures = list(self.rec.futures(day, spec["future"]))
            fut_times = [t for t, _ in futures]
            j = bisect.bisect_right(fut_times, timestamp) - 1
            if j >= 0:
                fut_price = futures[j][1]
                fut_src = "recorded " + spec["future"]
            else:
                fut_price = chains[0].spot
                fut_src = "no recorded futures price; basis set to 0"
            legs = [(c, fut_price / c.spot) for c in chains]
        else:
            legs = [(c, 1.0) for c in chains]

        result = gex.compute(legs, spec["bin"], max_dte=max_dte, now=now)
        result.update({
            "instrument": inst,
            "legs": [{"symbol": c.symbol, "spot": c.spot, "asof": c.asof, "ratio": ratio}
                     for c, ratio in legs],
            "source": chains[0].source,
            "note": ("Historical replay approximation: %s" % fut_src) if fut_src and "no recorded" in fut_src else None,
            "future_price": fut_price,
            "max_dte": max_dte,
            "computed_at": now.strftime("%Y-%m-%d %H:%M:%S ET"),
            "refresh": self.refresh,
            "replay": {"day": day, "timestamp": timestamp, "time": now.strftime("%H:%M:%S")},
        })
        return result


def make_handler(app):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/api/replay/days":
                q = parse_qs(u.query)
                inst = q.get("inst", ["SPY"])[0].upper()
                if inst not in INSTRUMENTS:
                    return self._send(400, b'{"error":"unknown instrument"}', "application/json")
                try:
                    return self._send(200, json.dumps({"days": app.replay_days(inst)}).encode(), "application/json")
                except Exception as e:
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/replay/times":
                q = parse_qs(u.query)
                inst = q.get("inst", ["SPY"])[0].upper()
                day = q.get("day", [""])[0]
                if inst not in INSTRUMENTS or not day:
                    return self._send(400, b'{"error":"instrument and day are required"}', "application/json")
                try:
                    return self._send(200, json.dumps({"times": app.replay_times(inst, day)}).encode(), "application/json")
                except Exception as e:
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/replay/frame":
                q = parse_qs(u.query)
                inst = q.get("inst", ["SPY"])[0].upper()
                day = q.get("day", [""])[0]
                stamp = q.get("t", [""])[0]
                dte = q.get("dte", ["45"])[0]
                if inst not in INSTRUMENTS or not day or not stamp:
                    return self._send(400, b'{"error":"instrument, day and timestamp are required"}', "application/json")
                try:
                    result = app.replay_frame(inst, day, float(stamp), None if dte == "all" else int(dte))
                    return self._send(200, json.dumps(result).encode(), "application/json")
                except Exception as e:
                    traceback.print_exc()
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/gex":
                q = parse_qs(u.query)
                inst = q.get("inst", ["SPY"])[0].upper()
                dte = q.get("dte", ["45"])[0]
                fut = q.get("fut", [""])[0]
                if inst not in INSTRUMENTS:
                    return self._send(400, b'{"error":"unknown instrument"}', "application/json")
                try:
                    res = app.gex(inst, None if dte == "all" else int(dte), float(fut) if fut else None)
                    return self._send(200, json.dumps(res).encode(), "application/json")
                except Exception as e:
                    traceback.print_exc()
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/heatmap":
                q = parse_qs(u.query)
                inst = q.get("inst", ["SPY"])[0].upper()
                dte = q.get("dte", ["45"])[0]
                fut = q.get("fut", [""])[0]
                if inst not in INSTRUMENTS:
                    return self._send(400, b'{"error":"unknown instrument"}', "application/json")
                try:
                    r = app.gex(inst, None if dte == "all" else int(dte), float(fut) if fut else None)
                    body = {k: r.get(k) for k in ("instrument", "spot", "total", "flip", "call_wall", "put_wall",
                                                  "abs_wall", "max_pain", "heatmap", "empty", "note", "computed_at")}
                    return self._send(200, json.dumps(body).encode(), "application/json")
                except Exception as e:
                    traceback.print_exc()
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/nodes":
                # per-strike net GEX through today's session: {"points": [{"t": ..., "n": [[strike, net], ...]}]}
                q = parse_qs(u.query)
                inst = q.get("inst", ["SPY"])[0].upper()
                dte = q.get("dte", ["45"])[0]
                if inst not in INSTRUMENTS:
                    return self._send(400, b'{"error":"unknown instrument"}', "application/json")
                try:
                    w = None if dte == "all" else int(dte)
                    cur = app.gex(inst, w, None)
                    body = app.nodes.series(inst, w, cur)
                    return self._send(200, json.dumps(body).encode(), "application/json")
                except Exception as e:
                    traceback.print_exc()
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/record":
                # /api/record -> status;  /api/record?on=1 or ?on=0 -> start / stop recording
                on = parse_qs(u.query).get("on", [None])[0]
                if on is not None:
                    app.rec.set(on in ("1", "true", "on"))
                return self._send(200, json.dumps(app.rec.status()).encode(), "application/json")
            if u.path in ("/api/sheet", "/api/candles"):
                q = parse_qs(u.query)
                try:
                    if u.path == "/api/sheet":
                        dte = q.get("dte", ["45"])[0]
                        res = app.sheet(None if dte == "all" else int(dte))
                    else:
                        inst = q.get("inst", ["SPY"])[0].upper()
                        if inst not in INSTRUMENTS:
                            return self._send(400, b'{"error":"unknown instrument"}', "application/json")
                        tf = int(q.get("tf", ["5"])[0])
                        if tf not in (1, 5, 15, 30, 60):
                            return self._send(400, b'{"error":"tf must be 1, 5, 15, 30 or 60"}', "application/json")
                        res = {"candles": app.candles(inst, tf)}
                    return self._send(200, json.dumps(res).encode(), "application/json")
                except Exception as e:
                    traceback.print_exc()
                    body = json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
                    return self._send(502, body, "application/json")
            if u.path == "/api/levels":
                # Plain key=value text for charting platforms (MotiveWave study, etc.).
                q = parse_qs(u.query)
                inst = q.get("inst", ["ES"])[0].upper()
                dte = q.get("dte", ["45"])[0]
                top = int(q.get("top", ["10"])[0])
                px = q.get("px", [""])[0]   # chart's own futures price, so levels line up with the chart
                if inst not in INSTRUMENTS:
                    return self._send(400, b"error=unknown instrument\n", "text/plain")
                try:
                    fut = float(px) if px and "future" in INSTRUMENTS[inst] else None
                    r = app.gex(inst, None if dte == "all" else int(dte), fut)
                except Exception as e:
                    return self._send(502, ("error=%s: %s\n" % (type(e).__name__, e)).encode(), "text/plain")
                if r.get("empty"):
                    return self._send(200, b"error=no open interest in window\n", "text/plain")
                lines = ["instrument=%s" % inst, "spot=%.4f" % r["spot"], "total=%.0f" % r["total"]]
                if r.get("implied_move"):
                    lines.append("move_high=%.4f" % (r["spot"] + r["implied_move"]))
                    lines.append("move_low=%.4f" % (r["spot"] - r["implied_move"]))
                for k in ("flip", "call_wall", "put_wall", "abs_wall", "max_pain"):
                    if r.get(k) is not None:
                        lines.append("%s=%.4f" % (k, r[k]))
                for row in sorted(r["strikes"], key=lambda x: -abs(x["net"]))[:top]:
                    lines.append("strike=%.4f,%.0f" % (row["strike"], row["net"]))
                lines.append("computed_at=%s" % r["computed_at"])
                return self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain")
            if u.path == "/api/meta":
                body = {"instruments": list(INSTRUMENTS), "source": app.provider.name, "refresh": app.refresh,
                        "recording": app.rec.enabled}
                return self._send(200, json.dumps(body).encode(), "application/json")
            path = "index.html" if u.path in ("", "/") else u.path.lstrip("/")
            full = os.path.normpath(os.path.join(STATIC, path))
            if not full.startswith(STATIC) or not os.path.isfile(full):
                return self._send(404, b"not found", "text/plain")
            with open(full, "rb") as f:
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                return self._send(200, f.read(), ctype)

    return H


def poll_for_recording(app, every):
    """The dashboard only pulls data when a browser asks. While recording, pull on a timer so no
    snapshot is missed when the page is closed."""
    def loop():
        while True:
            if app.rec.enabled:
                for sym in sorted({s for spec in INSTRUMENTS.values() for s in spec["legs"]}):
                    try:
                        app.chain(sym)
                    except Exception as e:
                        app.rec.error = "%s: %s" % (type(e).__name__, e)
                for inst, spec in INSTRUMENTS.items():
                    if "future" in spec:
                        try:
                            app.gex(inst, 45, None)
                        except Exception:
                            pass
            time.sleep(every)
    threading.Thread(target=loop, name="record-poll", daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description="Gamma exposure dashboard")
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--refresh", type=int, default=60, help="seconds between data pulls")
    ap.add_argument("--demo", action="store_true", help="use synthetic data")
    ap.add_argument("--record", action="store_true",
                    help="record every data push to recordings/ for backtesting (also toggled live at /api/record)")
    ap.add_argument("--provider", default="auto", choices=["auto", "schwab"] + sorted(providers.PROVIDERS),
                    help="auto = Schwab if you've run 'python3 schwab.py setup', else CBOE")
    a = ap.parse_args()
    name = "demo" if a.demo else a.provider
    if name == "auto":
        name = "schwab" if schwab.configured() else "cboe"
    if name == "schwab":
        # real-time Schwab data, falling back to CBOE / Yahoo for anything that fails
        prov = schwab.FallbackProvider(schwab.SchwabProvider(), providers.CboeDelayedProvider())
        fut = schwab.FallbackFutures(schwab.SchwabFuturesPrice(), providers.YahooFuturesPrice())
        candles = schwab.FallbackCandles(schwab.SchwabCandles(), providers.YahooCandles())
    else:
        prov = providers.PROVIDERS[name]()
        fut = providers.DemoFuturesPrice() if a.demo else providers.YahooFuturesPrice()
        candles = providers.DemoCandles() if a.demo else providers.YahooCandles()
    app = App(prov, fut, a.refresh, candles, demo=a.demo)
    if a.record:
        if a.demo:
            print("Recording is ignored in --demo mode (the data is synthetic).")
        else:
            app.rec.set(True)
    try:
        srv = ThreadingHTTPServer((a.host, a.port), make_handler(app))
    except OSError as e:
        if e.errno in (48, 98, 10048):
            raise SystemExit("Port %d is already in use, so the dashboard is probably already running. "
                             "Stop the other one (Ctrl+C in its window, or: lsof -ti :%d | xargs kill) "
                             "or use --port 8060." % (a.port, a.port))
        raise
    print("GEX dashboard on http://%s:%d  (data: %s, refresh %ds%s)"
          % (a.host, a.port, prov.name, a.refresh, ", RECORDING to recordings/" if app.rec.enabled else ""))
    if not a.demo:
        poll_for_recording(app, a.refresh)   # idles unless recording is on
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
