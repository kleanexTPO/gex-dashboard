"""Re-run the GEX math over recorded data.

    python3 backtest.py                              # list recorded days
    python3 backtest.py 2026-11-24 SPY               # one day, 45-day window -> prints a summary
    python3 backtest.py 2026-11-24 ES --dte 0 --csv out.csv

Each recorded snapshot is passed through gex.compute() with the clock set to the moment it was
recorded, so 0DTE gamma and charm behave as they did live. Write your own strategy by reading the
rows (or the CSV): every row has the price and all the levels at that moment.
"""

import argparse
import bisect
import csv
import sys
from datetime import datetime

import gex
from providers import NY
from recorder import Recorder
from server import HERE, INSTRUMENTS
import os

FIELDS = ["time", "spot", "total", "flip", "call_wall", "put_wall", "abs_wall", "max_pain",
          "total_dex", "total_vanna", "total_charm", "implied_move"]


def rows(rec, day, inst, max_dte=45):
    spec = INSTRUMENTS[inst]
    series = {s: list(rec.chains(day, s)) for s in spec["legs"]}
    if not all(series.values()):
        missing = [s for s, v in series.items() if not v]
        raise SystemExit("No recording for %s on %s" % (", ".join(missing), day))
    times = {s: [t for t, _ in v] for s, v in series.items()}
    fut = list(rec.futures(day, spec["future"])) if "future" in spec else []
    fut_t = [t for t, _ in fut]

    for t, first in series[spec["legs"][0]]:
        chains = []
        for s in spec["legs"]:
            i = bisect.bisect_right(times[s], t) - 1
            if i >= 0:
                chains.append(series[s][i][1])
        if len(chains) != len(spec["legs"]):
            continue
        if "future" in spec:
            j = bisect.bisect_right(fut_t, t) - 1
            px = fut[j][1] if j >= 0 else chains[0].spot
            legs = [(c, px / c.spot) for c in chains]
        else:
            legs = [(c, 1.0) for c in chains]
        now = datetime.fromtimestamp(t, NY)
        r = gex.compute(legs, spec["bin"], max_dte=max_dte, now=now)
        if r.get("empty"):
            continue
        yield {"time": now.strftime("%H:%M:%S"), **{k: r.get(k) for k in FIELDS[1:]}}


def main():
    ap = argparse.ArgumentParser(description="Replay recorded GEX data")
    ap.add_argument("day", nargs="?")
    ap.add_argument("inst", nargs="?", default="SPY")
    ap.add_argument("--dte", default="45", help="expiry window in days, or 'all'")
    ap.add_argument("--csv", help="write every snapshot's levels to this file")
    ap.add_argument("--folder", default=os.path.join(HERE, "recordings"))
    a = ap.parse_args()
    rec = Recorder(a.folder)
    if not a.day:
        for d in rec.days():
            print(d, " ".join(rec.symbols(d)))
        return
    inst = a.inst.upper()
    if inst not in INSTRUMENTS:
        sys.exit("Unknown instrument %s (use %s)" % (inst, ", ".join(INSTRUMENTS)))
    out = list(rows(rec, a.day, inst, None if a.dte == "all" else int(a.dte)))
    if a.csv:
        with open(a.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(out)
        print("Wrote %d rows to %s" % (len(out), a.csv))
    if out:
        f, l = out[0], out[-1]
        print("%s %s: %d snapshots, %s to %s" % (inst, a.day, len(out), f["time"], l["time"]))
        for k in ("spot", "total", "flip", "call_wall", "put_wall"):
            vals = [r[k] for r in out if r[k] is not None]
            if vals:
                print("  %-10s first %-16.2f last %-16.2f min %-16.2f max %.2f" % (k, vals[0], vals[-1], min(vals), max(vals)))


if __name__ == "__main__":
    main()
