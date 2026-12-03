"""Gamma exposure (GEX) math.

Convention (the common "naive dealer" model used by most public GEX tools):
dealers are long the calls and short the puts customers trade, so call gamma
counts positive and put gamma counts negative.

    GEX per option = gamma * open_interest * multiplier * spot^2 * 0.01

which is the dollar change in dealer delta for a 1% move in the underlying.
Positive total GEX: dealers hedge against the move (dampening, mean reversion).
Negative total GEX: dealers hedge with the move (amplifying, trendier, more vol).

The other greeks, all in dollars of the underlying:

    DEX   = delta * OI * 100 * spot              open-interest delta; calls +, puts - (positioning)
    Vanna = dealer hedge buying (+) / selling (-) if implied vol falls 1 point
    Charm = dealer hedge buying (+) / selling (-) from one day of time decay
            (for 0DTE, from now until expiry)

Vanna and charm use the same dealer model as GEX (long calls, short puts), so a positive
value means hedging flows that push price up.
"""

import math
from datetime import datetime

from providers import NY

SQRT_2PI = math.sqrt(2 * math.pi)
MIN_T = 1.0 / (365 * 24 * 4)   # 15 minutes, so 0DTE gamma stays finite near the close


def bs_gamma(S, K, T, iv, r=0.0):
    if S <= 0 or K <= 0 or iv <= 0:
        return 0.0
    vt = iv * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * iv * iv) * T) / vt
    return math.exp(-0.5 * d1 * d1) / (SQRT_2PI * S * vt)


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_call_delta(S, K, T, iv):
    if T <= 0:
        return 1.0 if S > K else 0.0
    return _ncdf((math.log(S / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T)))


def bs_greeks(S, K, T, iv):
    """(gamma, call delta, vanna per 1.00 of vol, call delta lost over one day of decay)."""
    vt = iv * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / vt
    d2 = d1 - vt
    pdf = math.exp(-0.5 * d1 * d1) / SQRT_2PI
    delta = _ncdf(d1)
    one_day = 1.0 / 365
    decay = bs_call_delta(S, K, T - one_day, iv) if T - one_day > MIN_T else (1.0 if S > K else 0.0)
    return pdf / (S * vt), delta, -pdf * d2 / iv, decay - delta


def _years_to(expiry, now):
    return max((expiry - now).total_seconds() / (365.0 * 86400), MIN_T)


DTE_BUCKETS = [(0, 0, "0DTE"), (1, 2, "1-2d"), (3, 7, "3-7d"), (8, 30, "8-30d"), (31, 10**6, "31d+")]


def _bucket(dte):
    for i, (lo, hi, _) in enumerate(DTE_BUCKETS):
        if lo <= dte <= hi:
            return i
    return len(DTE_BUCKETS) - 1


def _max_pain(rows):
    """Strike where option holders' total payout at expiry would be smallest."""
    best, best_pay = None, None
    for c in rows:
        p = c["strike"]
        pay = sum(r["call_oi"] * max(0.0, p - r["strike"]) + r["put_oi"] * max(0.0, r["strike"] - p) for r in rows)
        if best_pay is None or pay < best_pay:
            best, best_pay = p, pay
    return best


def compute(legs, bin_size, max_dte=None, strike_range=0.12, profile_range=0.06,
            profile_points=121, now=None):
    """legs: list of (chain, ratio). ratio converts the chain's prices into the
    display instrument's prices (1.0 for SPY shown as SPY; ES/SPX for SPX shown as ES).
    """
    now = now or datetime.now(NY)
    spot_t = None
    rows = []          # (K_target, T, iv, gamma_vendor, signed_oi_mult, S_src, ratio, is_call, expiry)
    expiries = {}
    # Count DTE from the nearest live expiry, so "0DTE" after the close means the next session's.
    live = [o.expiry.date() for c, _ in legs for o in c.options if o.expiry > now]
    ref_date = min(live) if live else now.date()
    for chain, ratio in legs:
        S = chain.spot
        if spot_t is None:
            spot_t = S * ratio
        lo, hi = S * (1 - strike_range), S * (1 + strike_range)
        for o in chain.options:
            if o.open_interest <= 0 or not (lo <= o.strike <= hi) or o.expiry <= now:
                continue
            dte = (o.expiry.date() - ref_date).days
            if max_dte is not None and dte > max_dte:
                continue
            T = _years_to(o.expiry, now)
            sign = 1.0 if o.is_call else -1.0
            rows.append((o.strike * ratio, T, o.iv, o.gamma, sign * o.open_interest * o.multiplier,
                         S, ratio, o.is_call, o.expiry, o.strike))

    if not rows:
        return {"spot": spot_t, "empty": True}

    # --- by strike, at the current spot ---
    by_strike = {}
    heat = {}          # (strike bin, expiry date) -> net gex, for the heatmap view
    tot_call = tot_put = tot_dex = tot_vanna = tot_charm = 0.0
    for Kt, T, iv, g_vendor, soi, S, ratio, is_call, exp, Ksrc in rows:
        if iv > 0 and S > 0 and Ksrc > 0:
            g, cdelta, vanna, ddecay = bs_greeks(S, Ksrc, T, iv)
            delta = cdelta if is_call else cdelta - 1
            dex = delta * abs(soi) * S
            vex = soi * vanna * 0.01 * S          # dealer delta lost if IV -1pt, i.e. shares they buy
            cex = -soi * ddecay * S               # dealer delta change from decay, hedged the other way
        else:
            g, dex, vex, cex = g_vendor, 0.0, 0.0, 0.0
        gex = g * soi * S * S * 0.01
        b = round(Kt / bin_size) * bin_size
        cell = by_strike.setdefault(b, [0.0, 0.0, [0.0] * len(DTE_BUCKETS), 0.0, 0.0, 0.0, 0.0, 0.0])
        cell[5] += dex
        cell[6] += vex
        cell[7] += cex
        tot_dex += dex
        tot_vanna += vex
        tot_charm += cex
        cell[2][_bucket((exp.date() - ref_date).days)] += gex
        cell[3 if is_call else 4] += abs(soi) / 100.0
        if is_call:
            cell[0] += gex
            tot_call += gex
        else:
            cell[1] += gex
            tot_put += gex
        key = exp.date().isoformat()
        heat[(b, key)] = heat.get((b, key), 0.0) + gex
        expiries[key] = expiries.get(key, 0.0) + gex

    strikes = sorted(by_strike)
    strike_rows = [{"strike": k, "call": by_strike[k][0], "put": by_strike[k][1],
                    "net": by_strike[k][0] + by_strike[k][1], "by_dte": by_strike[k][2],
                    "call_oi": by_strike[k][3], "put_oi": by_strike[k][4],
                    "dex": by_strike[k][5], "vanna": by_strike[k][6], "charm": by_strike[k][7]} for k in strikes]
    max_pain = _max_pain(strike_rows)
    heat_exp = sorted({k for _, k in heat})
    heatmap = {"expiries": heat_exp,
               "strikes": [{"strike": k, "cells": [round(heat.get((k, e), 0.0)) for e in heat_exp]}
                           for k in strikes]}

    call_wall = max(strike_rows, key=lambda r: r["call"])["strike"]
    put_wall = min(strike_rows, key=lambda r: r["put"])["strike"]
    # Absolute gamma strike: most total gamma (calls + puts), a common price magnet
    abs_wall = max(strike_rows, key=lambda r: r["call"] - r["put"])["strike"]
    # GEX 1-10: strikes ranked by size of net gamma
    key_strikes = [r["strike"] for r in sorted(strike_rows, key=lambda r: -abs(r["net"]))[:10]]

    call_oi = sum(r[4] for r in rows if r[7]) / 100.0
    put_oi = -sum(r[4] for r in rows if not r[7]) / 100.0
    implied_move = _implied_move(legs[0][0], now, spot_t / legs[0][0].spot)

    # --- GEX profile: total net GEX if spot moved to each price ---
    usable = [r for r in rows if r[2] > 0]
    profile = []
    for i in range(profile_points):
        f = 1 - profile_range + 2 * profile_range * i / (profile_points - 1)
        total = 0.0
        for Kt, T, iv, _g, soi, S, ratio, _c, _e, Ksrc in usable:
            s = S * f
            total += bs_gamma(s, Ksrc, T, iv) * soi * s * s * 0.01
        profile.append({"price": spot_t * f, "gex": total})

    flip = _zero_cross(profile, spot_t)

    return {
        "spot": spot_t,
        "total": tot_call + tot_put,
        "total_call": tot_call,
        "total_put": tot_put,
        "total_dex": tot_dex,
        "total_vanna": tot_vanna,
        "total_charm": tot_charm,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "abs_wall": abs_wall,
        "flip": flip,
        "key_strikes": key_strikes,
        "max_pain": max_pain,
        "dte_buckets": [b[2] for b in DTE_BUCKETS],
        "call_oi": call_oi,
        "put_oi": put_oi,
        "pc_oi_ratio": put_oi / call_oi if call_oi else None,
        "gamma_ratio": -tot_put / tot_call if tot_call else None,
        "implied_move": implied_move,
        "strikes": strike_rows,
        "heatmap": heatmap,
        "profile": profile,
        "expiries": [{"expiry": k, "gex": v} for k, v in sorted(expiries.items())],
        "contracts": len(rows),
    }


def _zero_cross(profile, spot):
    """Price where the profile changes sign, nearest to spot (None if it never does)."""
    best = None
    for a, b in zip(profile, profile[1:]):
        if a["gex"] == 0 or (a["gex"] < 0) != (b["gex"] < 0):
            t = a["gex"] / (a["gex"] - b["gex"]) if a["gex"] != b["gex"] else 0
            p = a["price"] + t * (b["price"] - a["price"])
            if best is None or abs(p - spot) < abs(best - spot):
                best = p
    return best


def _implied_move(chain, now, ratio):
    """1-day 1-sigma move from the at-the-money IV of the nearest expiry, in display prices."""
    live = [o for o in chain.options if o.expiry > now and o.iv > 0]
    if not live:
        return None
    first = min(o.expiry for o in live)
    near = [o for o in live if o.expiry == first]
    k = min(near, key=lambda o: abs(o.strike - chain.spot)).strike
    ivs = [o.iv for o in near if o.strike == k]
    iv = sum(ivs) / len(ivs)
    return chain.spot * ratio * iv / math.sqrt(252)
