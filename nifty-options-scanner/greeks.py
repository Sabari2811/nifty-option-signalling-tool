"""Option delta from the option's own price (Black-Scholes): no data source here sends Greeks, so the
implied volatility is solved from the last traded price, then delta follows from it."""
from __future__ import annotations

import datetime as dt
from math import erf, exp, log, sqrt

from timing import IST

RATE = 0.065                      # risk-free rate (≈ 91-day T-bill)
EXPIRY_TIME = dt.time(15, 30)     # options expire at the close
MIN_YEARS = 1 / (365 * 24 * 4)    # 15 minutes: keeps the formula stable on expiry afternoon


def _n(x: float) -> float:
    return 0.5 * (1 + erf(x / sqrt(2)))


def years_to_expiry(expiry: str, at: dt.datetime) -> float | None:
    try:
        d = dt.datetime.strptime(str(expiry), "%d-%b-%Y").date()
    except ValueError:
        return None
    end = dt.datetime.combine(d, EXPIRY_TIME, tzinfo=IST)
    return max((end - at.astimezone(IST)).total_seconds() / (365 * 86400), MIN_YEARS)


def _price(call: bool, s: float, k: float, t: float, v: float) -> tuple[float, float]:
    d1 = (log(s / k) + (RATE + v * v / 2) * t) / (v * sqrt(t))
    d2 = d1 - v * sqrt(t)
    if call:
        return s * _n(d1) - k * exp(-RATE * t) * _n(d2), d1
    return k * exp(-RATE * t) * _n(-d2) - s * _n(-d1), d1


def delta(call: bool, spot: float, strike: float, price: float, expiry: str, at: dt.datetime) -> float | None:
    """Size of the option's delta (0..1) at `price`, or None if it can't be worked out."""
    t = years_to_expiry(expiry, at)
    if not t or not (price > 0) or not (spot > 0) or not (strike > 0):
        return None
    lo, hi = 0.005, 3.0
    if price <= _price(call, spot, strike, t, lo)[0]:   # at or below intrinsic: behaves like the underlying
        return 0.99
    if price >= _price(call, spot, strike, t, hi)[0]:
        return None
    for _ in range(60):                                 # bisection for the implied volatility
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _price(call, spot, strike, t, mid)[0] < price else (lo, mid)
    d1 = _price(call, spot, strike, t, (lo + hi) / 2)[1]
    return round(_n(d1) if call else 1 - _n(d1), 3)
