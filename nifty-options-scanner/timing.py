"""Timing helpers: is the move still happening, is it stretched, are premiums expensive?

* Recent change: price / OI change over the last N minutes, from snapshots this app
  takes on every refresh (needs auto-refresh running during market hours).
* Implied volatility (Black-Scholes, solved from the option price) now and at the
  previous close; the change tells you whether premiums got richer or cheaper.
* Extended flag: a big move today that is losing steam, or that came mostly from
  traders exiting (covering / unwinding) rather than fresh positions.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import deque
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
RISK_FREE = 0.065            # India 91-day T-bill, roughly
OPEN, CLOSE = dt.time(9, 15), dt.time(15, 30)

BIG_MOVE_PCT = 40            # day move (in % of premium) that counts as "big"
FLAT_PCT = 1.0               # recent move smaller than this = flat
REVERSAL_PCT = 5.0           # recent move against the day move bigger than this = reversing
RICH_CHEAP_PCT = 15          # IV up/down this much vs previous close = rich/cheap
MIN_TIME_VALUE = 15          # ₹; below this the price is mostly intrinsic value and IV is unreliable


# ----------------------------------------------------------------------------- market clock
def market_open(now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(IST)
    return now.weekday() < 5 and OPEN <= now.time() <= CLOSE


def _prev_weekday(d: dt.date) -> dt.date:
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def valuation_times(now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    """(time the current prices belong to, time of the previous close).
    Outside market hours prices are the last close, so value them at that close.
    Exchange holidays are not known here and are treated as trading days."""
    now = now or dt.datetime.now(IST)
    if market_open(now):
        cur = now
    elif now.weekday() < 5 and now.time() > CLOSE:
        cur = dt.datetime.combine(now.date(), CLOSE, IST)
    else:
        cur = dt.datetime.combine(_prev_weekday(now.date()), CLOSE, IST)
    prev = dt.datetime.combine(_prev_weekday(cur.date()), CLOSE, IST)
    return cur, prev


def years_to_expiry(expiry: str, at: dt.datetime) -> float:
    exp = dt.datetime.combine(dt.datetime.strptime(expiry, "%d-%b-%Y").date(), CLOSE, IST)
    return max((exp - at).total_seconds(), 60) / (365 * 86400)


# ----------------------------------------------------------------------------- Black-Scholes
def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(typ: str, s: float, k: float, t: float, vol: float, r: float = RISK_FREE) -> float:
    if vol <= 0 or t <= 0:
        return max(0.0, s - k) if typ == "CE" else max(0.0, k - s)
    d1 = (math.log(s / k) + (r + vol * vol / 2) * t) / (vol * math.sqrt(t))
    d2 = d1 - vol * math.sqrt(t)
    if typ == "CE":
        return s * _ncdf(d1) - k * math.exp(-r * t) * _ncdf(d2)
    return k * math.exp(-r * t) * _ncdf(-d2) - s * _ncdf(-d1)


def implied_vol(typ: str, price: float, s: float, k: float, t: float) -> float:
    """Annualised IV in %, or NaN when the price is at/below intrinsic value (common for deep ITM)."""
    if not (price and s and k and t) or price <= 0:
        return float("nan")
    lo, hi = 0.005, 3.0
    if price <= bs_price(typ, s, k, t, lo) or price >= bs_price(typ, s, k, t, hi):
        return float("nan")
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(typ, s, k, t, mid) < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2 * 100, 2)


# ----------------------------------------------------------------------------- snapshot history
class History:
    """Snapshots of each contract's price and OI, one per refresh (unchanged data is skipped)."""

    def __init__(self, keep_minutes: int = 75):
        self.keep = dt.timedelta(minutes=keep_minutes)
        self.snaps: deque[tuple[dt.datetime, pd.DataFrame]] = deque()

    def add(self, df: pd.DataFrame, at: dt.datetime | None = None):
        at = at or dt.datetime.now(IST)
        snap = df.set_index("contract")[["ltp", "oi", "volume"]].copy()
        if self.snaps and self.snaps[-1][1].equals(snap):
            return  # nothing moved (market closed or a stale feed)
        self.snaps.append((at, snap))
        while self.snaps and at - self.snaps[0][0] > self.keep:
            self.snaps.popleft()

    def lookback(self, minutes: int, at: dt.datetime | None = None):
        """Snapshot closest to `minutes` ago, if we have at least half that much history."""
        at = at or dt.datetime.now(IST)
        if len(self.snaps) < 2:
            return None, 0.0
        target = at - dt.timedelta(minutes=minutes)
        when, snap = min(self.snaps, key=lambda s: abs((s[0] - target).total_seconds()))
        age = (at - when).total_seconds() / 60
        return (snap, age) if age >= minutes / 2 else (None, age)

    def span_minutes(self) -> float:
        return (self.snaps[-1][0] - self.snaps[0][0]).total_seconds() / 60 if len(self.snaps) > 1 else 0.0


# ----------------------------------------------------------------------------- enrichment
def momentum(day_pchg: float, recent_pchg: float) -> str:
    if pd.isna(recent_pchg):
        return "—"
    if abs(recent_pchg) < FLAT_PCT:
        return "Flat"
    same = np.sign(recent_pchg) == np.sign(day_pchg) or day_pchg == 0
    if same:
        return "Building"
    return "Reversing" if abs(recent_pchg) >= REVERSAL_PCT else "Fading"


def enrich(df: pd.DataFrame, meta: dict, history: History | None, window_min: int,
           live: bool) -> tuple[pd.DataFrame, dict]:
    """Add timing columns. Returns (df, info) where info describes what was available."""
    df = df.copy()
    info = {"window": window_min, "recent": False, "history_min": 0.0, "iv_prev": False}

    # --- recent change over the lookback window (only meaningful while the market is open)
    df["recent_pchg"] = np.nan
    df["recent_oi"] = np.nan
    if live and history is not None:
        info["history_min"] = history.span_minutes()
        then, age = history.lookback(window_min)
        if then is not None:
            info["recent"], info["age"] = True, age
            j = df.join(then, on="contract", rsuffix="_then")
            df["recent_pchg"] = ((j["ltp"] / j["ltp_then"] - 1) * 100).round(1)
            df["recent_oi"] = (j["oi"] - j["oi_then"]).round()
    df["momentum"] = [momentum(d, r) for d, r in zip(df["pchg"], df["recent_pchg"])]

    # --- implied volatility now and at the previous close
    cur_at, prev_at = valuation_times()
    spot, spot_prev, expiry = meta.get("spot"), meta.get("spot_prev"), meta.get("expiry")
    t_now = years_to_expiry(expiry, cur_at)
    t_prev = years_to_expiry(expiry, prev_at)
    df["iv"] = [implied_vol(ty, p, spot, k, t_now) for ty, p, k in zip(df["type"], df["ltp"], df["strike"])]
    if spot_prev:
        info["iv_prev"] = True
        prev_px = df["ltp"] - df["chg"]
        df["iv_prev"] = [implied_vol(ty, p, spot_prev, k, t_prev)
                         for ty, p, k in zip(df["type"], prev_px, df["strike"])]
        df["iv_chg"] = ((df["iv"] / df["iv_prev"] - 1) * 100).round(1)
    else:
        df["iv_prev"] = np.nan
        df["iv_chg"] = np.nan
    # IV is only trustworthy when the option has real time value (deep ITM is mostly intrinsic)
    def time_value(typ, px, k, s_):
        return px - max(0.0, (s_ - k) if typ == "CE" else (k - s_))
    tv_now = np.array([time_value(ty, p, k, spot) for ty, p, k in zip(df["type"], df["ltp"], df["strike"])])
    df["time_value"] = tv_now.round(2)
    ok = tv_now >= MIN_TIME_VALUE
    if spot_prev:
        tv_prev = np.array([time_value(ty, p, k, spot_prev)
                            for ty, p, k in zip(df["type"], df["ltp"] - df["chg"], df["strike"])])
        ok &= tv_prev >= MIN_TIME_VALUE
    df.loc[~ok, "iv_chg"] = np.nan
    df["premium"] = np.select([df["iv_chg"] >= RICH_CHEAP_PCT, df["iv_chg"] <= -RICH_CHEAP_PCT,
                               df["iv_chg"].notna()], ["Rich", "Cheap", "Normal"], "—")

    # --- extended flag
    flags, reasons = [], []
    for r in df.itertuples():
        big = abs(r.pchg) >= BIG_MOVE_PCT
        reason = ""
        if big and r.momentum in ("Flat", "Fading", "Reversing"):
            word = {"Flat": "stalled", "Fading": "fading", "Reversing": "reversing"}[r.momentum]
            reason = f"{r.pchg:+.0f}% today, {word} in last {window_min}m ({r.recent_pchg:+.1f}%)"
        elif big and r.momentum == "—" and r.buildup in ("Short Covering", "Long Unwinding"):
            reason = f"{r.pchg:+.0f}% today, driven by {r.buildup.lower()} (exits, not fresh positions)"
        flags.append(bool(reason))
        reasons.append(reason)
    df["extended"] = flags
    df["extended_reason"] = reasons
    return df, info
