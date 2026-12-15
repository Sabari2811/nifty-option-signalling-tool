"""Confirmation engine: decide the regime, find the OI levels, watch what writers do there, wait for price to
confirm, and only then give a call. Once given, the call is held until its stop or target is hit.

Stages (all must pass, for the same setup, for CONFIRM_MIN consecutive updates):
  1. Regime     Uptrend / Downtrend / Range, from the day's open, position in the day's range and the recent slope.
  2. Levels     Support = biggest put-OI strike below spot. Resistance = biggest call-OI strike above spot.
  3. OI action  What changed at the level over the last RECENT_MIN minutes:
                writers adding (defending it), or short covering / long unwinding (it is giving way).
  4. Price      Bounce off support, rejection at resistance, or a break through a level.
  5. Hold       The same setup for CONFIRM_MIN updates in a row, and not against a strong options flow
                (no PE call while the flow bias is Strongly bullish, no CE call while it is Strongly bearish).

Setups:
  Support bounce    (Uptrend or Range) near support, put writers adding there, price bouncing      -> BUY CE
  Breakout          (Uptrend or Range) above the earlier resistance, call writers covering there;
                    in a Range put writers must also be moving in there                          -> BUY CE
  Resistance reject (Downtrend or Range) near resistance, call writers adding there, price falling -> BUY PE
  Breakdown         (Downtrend or Range) below the earlier support, put writers exiting there;
                    in a Range call writers must also be moving in there                         -> BUY PE

The call is the first in-the-money strike (one strike below ATM for calls, above ATM for puts).
Stop and target (delta-based):
  Risk (Nifty pts)   from entry to just beyond the level that made the setup, at least MIN_STOP_PTS.
  Move (Nifty pts)   to the next OI wall, at most TARGET_RR x the risk; the call is skipped if the
                     wall is closer than MIN_RR x the risk.
  Option target      entry price + delta x move     (delta solved from the option's price, greeks.py)
  Option stop        entry price - delta x risk     (1:3 when the wall is far enough)
Exits: option target or stop (or Nifty reaching the target / stop level), time stop (TIME_STOP_MIN) or 15:20.
"""
from __future__ import annotations

import datetime as dt
from collections import deque

import numpy as np
import pandas as pd

from greeks import delta as option_delta
from timing import IST

LOT = 65                  # NSE Nifty lot size (units per lot), for ₹ P&L
RECENT_MIN = 10           # window for slope and OI change at levels
CONFIRM_MIN = 3           # updates the setup must hold before the call
OI_MOVE_PCT = 2.0         # OI change at a level counts as adding/covering beyond this % in RECENT_MIN
START = dt.time(9, 30)    # opening range first
LAST_ENTRY = dt.time(15, 0)
SQUARE_OFF = dt.time(15, 20)
TARGET_RR = 3.0           # target at most this many times the risk away (1:3)
MIN_RR = 2.0              # skip a call whose next OI wall gives less than 1:2
MIN_STOP_PTS = 25         # stop at least this many Nifty points from entry, so noise doesn't hit it
DEFAULT_DELTA = 0.55      # used only if delta can't be worked out from the option's price
PREMIUM_STOP_PCT = 30     # older calls (opened before delta stops) exit if the option loses this %
TIME_STOP_MIN = 60        # exit if neither stop nor target is hit within this many minutes
MIN_GAP_SEC = 30          # several dashboards sharing one engine: ignore updates closer together than this

BULL_SETUPS = {"Support bounce", "Breakout"}


def against_flow(bull: bool, flow_bias: str | None) -> bool:
    """A call against a strong options-flow bias (analytics.market_bias label) is not taken."""
    return flow_bias == ("Strongly bearish" if bull else "Strongly bullish")


class Engine:
    def __init__(self):
        self.tape: deque[tuple[dt.datetime, float, pd.Series]] = deque()
        self.setup: str | None = None
        self.setup_count = 0
        self.active: dict | None = None
        self.closed: list[dict] = []
        self.last: dict | None = None

    # ------------------------------------------------------------------ tape
    def _record(self, at, spot, chain):
        oi = chain.set_index(chain["type"] + ":" + chain["strike"].astype(int).astype(str))["oi"]
        self.tape.append((at, spot, oi))
        while self.tape and at - self.tape[0][0] > dt.timedelta(minutes=90):
            self.tape.popleft()

    def _ago(self, at, minutes):
        """Tape entry closest to `minutes` ago, if at least 60% of that history exists."""
        if len(self.tape) < 2:
            return None
        target = at - dt.timedelta(minutes=minutes)
        snap = min(self.tape, key=lambda s: abs((s[0] - target).total_seconds()))
        return snap if (at - snap[0]).total_seconds() >= 0.6 * minutes * 60 else None

    def _recent_spots(self, at, minutes):
        return [s for t, s, _ in self.tape if at - t <= dt.timedelta(minutes=minutes)]

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _levels(chain, spot):
        ce = chain[(chain["type"] == "CE") & (chain["strike"] > spot)]
        pe = chain[(chain["type"] == "PE") & (chain["strike"] < spot)]
        r = float(ce.loc[ce["oi"].idxmax(), "strike"]) if len(ce) else None
        s = float(pe.loc[pe["oi"].idxmax(), "strike"]) if len(pe) else None
        r2 = ce[ce["strike"] > r] if r else ce.iloc[0:0]
        s2 = pe[pe["strike"] < s] if s else pe.iloc[0:0]
        return {"R": r, "S": s,
                "R2": float(r2.loc[r2["oi"].idxmax(), "strike"]) if len(r2) else None,
                "S2": float(s2.loc[s2["oi"].idxmax(), "strike"]) if len(s2) else None,
                "R_oi": float(ce["oi"].max()) if len(ce) else 0, "S_oi": float(pe["oi"].max()) if len(pe) else 0}

    @staticmethod
    def _oi_pct(now_oi, then_oi, key):
        a, b = now_oi.get(key), then_oi.get(key) if then_oi is not None else None
        if a is None or b is None or not b:
            return None
        return 100 * (a - b) / b

    @staticmethod
    def _word(pct, adding, cutting):
        if pct is None:
            return "n/a"
        if pct >= OI_MOVE_PCT:
            return f"{adding} ({pct:+.1f}%)"
        if pct <= -OI_MOVE_PCT:
            return f"{cutting} ({pct:+.1f}%)"
        return f"steady ({pct:+.1f}%)"

    # ------------------------------------------------------------------ main
    def update(self, chain: pd.DataFrame, meta: dict, at: dt.datetime | None = None) -> dict:
        at = at or dt.datetime.now(IST)
        if getattr(self, "last", None) and self.tape and (at - self.tape[-1][0]).total_seconds() < MIN_GAP_SEC:
            return self.last
        self.last = self._update(chain, meta, at)
        return self.last

    def _update(self, chain: pd.DataFrame, meta: dict, at: dt.datetime) -> dict:
        spot = float(meta["spot"])
        self._record(at, spot, chain)
        strikes = np.sort(chain["strike"].unique())
        step = float(np.median(np.diff(strikes))) if len(strikes) > 1 else 50.0
        near = max(step, 0.0015 * spot)
        ltp = chain.set_index(chain["type"] + ":" + chain["strike"].astype(int).astype(str))["ltp"]
        stages = []

        # ---- manage an open call first: it is held until stop / target / square-off
        if self._manage(at, spot, ltp):
            return {"verdict": "IN TRADE", "call": self.active, "stages": [], "spot": spot}

        # ---- 1. regime
        o = meta.get("spot_open") or self.tape[0][1]
        spots_today = [s for _, s, _ in self.tape]
        hi = max(meta.get("spot_high") or spot, *spots_today)
        lo = min(meta.get("spot_low") or spot, *spots_today)
        pos = (spot - lo) / (hi - lo) if hi > lo else 0.5
        then = self._ago(at, RECENT_MIN)
        slope = spot - then[1] if then else None
        if slope is None:
            regime = "Warming up"
            stages.append(("wait", "Regime", f"collecting {RECENT_MIN} min of data"))
        else:
            if spot > o and pos >= 0.6 and slope >= 0:
                regime = "Uptrend"
            elif spot < o and pos <= 0.4 and slope <= 0:
                regime = "Downtrend"
            else:
                regime = "Range"
            stages.append(("ok", "Regime", f"{regime}: {spot - o:+.0f} vs open {o:,.0f}, "
                                            f"at {pos:.0%} of day range, {slope:+.0f} pts in {RECENT_MIN} min"))

        # ---- 2. levels
        lv = self._levels(chain, spot)
        R, S = lv["R"], lv["S"]
        stages.append(("ok" if R and S else "fail", "Levels",
                       f"Support {S:,.0f} · Resistance {R:,.0f}" if R and S else "no OI walls found"))

        # ---- 3. OI action at the levels
        then_oi = then[2] if then else None
        prev_lv = self._levels_from(then, chain) if then else None
        oi = {k: self._oi_pct(self.tape[-1][2], then_oi, k) for k in
              (f"PE:{int(S)}" if S else "", f"CE:{int(S)}" if S else "", f"CE:{int(R)}" if R else "",
               f"PE:{int(R)}" if R else "")}
        put_S, call_S = oi.get(f"PE:{int(S)}") if S else None, oi.get(f"CE:{int(S)}") if S else None
        call_R, put_R = oi.get(f"CE:{int(R)}") if R else None, oi.get(f"PE:{int(R)}") if R else None
        if then_oi is None:
            stages.append(("wait", "OI at levels", "collecting history"))
        else:
            stages.append(("ok", "OI at levels",
                           f"{S:,.0f} put writers {self._word(put_S, 'adding', 'unwinding')}, "
                           f"{R:,.0f} call writers {self._word(call_R, 'adding', 'covering')}"))

        # ---- 4. price + setup detection
        last5 = self._recent_spots(at, 5)
        lo5, hi5 = min(last5), max(last5)
        rising = len(last5) >= 3 and spot > lo5 + 0.3 * step and spot >= last5[-2]
        falling = len(last5) >= 3 and spot < hi5 - 0.3 * step and spot <= last5[-2]
        cands = []
        if then_oi is not None and R and S:
            if (regime in ("Uptrend", "Range") and 0 <= spot - S <= near and (put_S or 0) >= OI_MOVE_PCT
                    and (call_S or 0) < OI_MOVE_PCT and rising):
                cands.append(("Support bounce", S - 0.5 * step, R))
            if (regime in ("Downtrend", "Range") and 0 <= R - spot <= near and (call_R or 0) >= OI_MOVE_PCT
                    and (put_R or 0) < OI_MOVE_PCT and falling):
                cands.append(("Resistance reject", R + 0.5 * step, S))
            # Breaks are allowed in a trend or a range. In a range the OI evidence must come from both sides:
            # the defenders leaving the level AND the other side's writers taking it over.
            now_oi = self.tape[-1][2]
            if prev_lv and prev_lv["R"] and regime in ("Uptrend", "Range") and spot > prev_lv["R"] + 0.2 * step:
                k = int(prev_lv["R"])
                c = self._oi_pct(now_oi, then_oi, f"CE:{k}")   # call writers covering at old resistance
                p = self._oi_pct(now_oi, then_oi, f"PE:{k}")   # put writers moving in: old resistance -> support
                covering = c is not None and c <= -OI_MOVE_PCT
                taken_over = p is not None and p >= OI_MOVE_PCT
                if covering and (regime == "Uptrend" or taken_over):
                    cands.append(("Breakout", prev_lv["R"] - 0.5 * step, lv["R"] if R and R > prev_lv["R"] else lv["R2"]))
            if prev_lv and prev_lv["S"] and regime in ("Downtrend", "Range") and spot < prev_lv["S"] - 0.2 * step:
                k = int(prev_lv["S"])
                p = self._oi_pct(now_oi, then_oi, f"PE:{k}")   # put writers exiting at old support
                c = self._oi_pct(now_oi, then_oi, f"CE:{k}")   # call writers moving in: old support -> resistance
                unwinding = p is not None and p <= -OI_MOVE_PCT
                taken_over = c is not None and c >= OI_MOVE_PCT
                if unwinding and (regime == "Downtrend" or taken_over):
                    cands.append(("Breakdown", prev_lv["S"] + 0.5 * step, lv["S"] if S and S < prev_lv["S"] else lv["S2"]))
        sides = {c[0] in BULL_SETUPS for c in cands}
        setup = cands[0] if len(sides) == 1 else None
        where = (f"{spot - S:+.0f} from support, {spot - R:+.0f} from resistance" if R and S else "")
        if setup:
            stages.append(("ok", "Price", f"{setup[0]} ({where})"))
        else:
            stages.append(("wait", "Price", ("conflicting setups" if len(sides) > 1 else
                                              "no bounce, rejection or break at a level yet") + f" · {where}"))

        # ---- 5. hold for CONFIRM_MIN updates
        name = setup[0] if setup else None
        self.setup_count = self.setup_count + 1 if name and name == self.setup else (1 if name else 0)
        self.setup = name
        if at.time() < START:
            stages.append(("wait", "Hold", f"opening range: no calls before {START:%H:%M}"))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        if at.time() >= LAST_ENTRY:
            stages.append(("wait", "Hold", f"no new calls after {LAST_ENTRY:%H:%M}"))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        blk = getattr(self, "block", None)
        if name and blk and at < blk["until"] and (name in BULL_SETUPS) == (blk["dir"] == "up"):
            stages.append(("fail", "Hold", f"{name} blocked: trap detected on the "
                                           f"{'up' if blk['dir'] == 'up' else 'down'} side until {blk['until']:%H:%M}"))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        if name and against_flow(name in BULL_SETUPS, meta.get("flow_bias")):
            stages.append(("fail", "Hold", f"{name} blocked: options flow is {meta['flow_bias'].lower()}"))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        if not name or self.setup_count < CONFIRM_MIN:
            stages.append(("wait", "Hold", f"{name} held {self.setup_count}/{CONFIRM_MIN}" if name
                           else "waiting for a setup"))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        stages.append(("ok", "Hold", f"{name} held {self.setup_count}/{CONFIRM_MIN}"))

        # ---- the call: first in-the-money strike on the setup's side (never ATM or OTM)
        bull = name in BULL_SETUPS
        typ = "CE" if bull else "PE"
        atm = float(strikes[np.abs(strikes - spot).argmin()])
        k = atm - step if bull else atm + step   # ITM call is below ATM, ITM put is above
        key = f"{typ}:{int(k)}"
        entry = float(ltp.get(key, np.nan))
        plan = self.plan(bull, k, spot, entry, setup[1], setup[2], self._expiry(chain), at)
        if "skip" in plan:
            stages.append(("fail", "Reward", plan["skip"]))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        self.active = {"setup": name, "type": typ, "strike": k, "key": key, "contract": f"NIFTY {int(k)} {typ}",
                       "entry_time": at, "entry_spot": spot, "entry_ltp": entry, "opt_ltp": entry,
                       **plan, "regime": regime, "bull": bull}
        self.setup, self.setup_count = None, 0
        return {"verdict": "NEW CALL", "call": self.active, "stages": stages, "spot": spot}

    # ------------------------------------------------------------------ open-trade management
    @staticmethod
    def _expiry(chain: pd.DataFrame) -> str:
        return str(chain["expiry"].iloc[0]) if "expiry" in chain and len(chain) else ""

    @staticmethod
    def plan(bull: bool, strike: float, spot: float, entry_ltp: float, level_stop: float, wall: float | None,
             expiry: str, at: dt.datetime) -> dict:
        """Stop and target for a new call, in Nifty points and in option price (via delta).
        Returns {"skip": reason} when the next OI wall is too close for at least 1:MIN_RR."""
        sign = 1 if bull else -1
        risk = max(abs(spot - level_stop), MIN_STOP_PTS)
        cap = TARGET_RR * risk
        room = (wall - spot) * sign if wall else None
        move = min(room, cap) if room and room > 0 else cap
        if move < MIN_RR * risk:
            return {"skip": f"next OI wall {wall:,.0f} is only {move:.0f} pts away for {risk:.0f} pts of risk "
                            f"(needs 1:{MIN_RR:g})"}
        d = option_delta(bull, spot, strike, entry_ltp, expiry, at) if entry_ltp == entry_ltp else None
        dl = d if d else DEFAULT_DELTA
        return {"stop": round(spot - sign * risk, 2), "target": round(spot + sign * move, 2), "wall": wall,
                "delta": round(dl, 2), "delta_est": d is None, "risk_pts": round(risk, 1),
                "move_pts": round(move, 1), "target_ltp": round(entry_ltp + dl * move, 2),
                "stop_ltp": round(max(entry_ltp - dl * risk, 0.05), 2), "capped": True}

    @staticmethod
    def cap_target(bull: bool, entry_spot: float, stop: float, wall: float | None, rr: float = 1.5) -> float:
        """Older calls: target = the next OI wall, but no further than rr x the risk (entry to stop)."""
        cap = entry_spot + (1 if bull else -1) * rr * abs(entry_spot - stop)
        if not wall:
            return round(cap, 2)
        return round(min(wall, cap) if bull else max(wall, cap), 2)

    def _manage(self, at, spot, ltp) -> bool:
        """Update the open call; close it if a stop/target hits. True while it stays open."""
        if not self.active:
            return False
        a = self.active
        if not a.get("capped"):  # also caps calls opened before targets were capped
            a["wall"] = a.get("wall", a["target"])
            a["target"] = self.cap_target(a.get("bull", a["setup"] in BULL_SETUPS), a["entry_spot"], a["stop"],
                                          a["target"])
            a["capped"] = True
        a["opt_ltp"] = float(ltp.get(a["key"], a["opt_ltp"]))
        bull = a.get("bull", a["setup"] in BULL_SETUPS)
        hit_stop = spot <= a["stop"] if bull else spot >= a["stop"]
        hit_tgt = a["target"] and (spot >= a["target"] if bull else spot <= a["target"])
        timed_out = at - a["entry_time"] >= dt.timedelta(minutes=TIME_STOP_MIN)
        if "stop_ltp" in a:   # delta-based: the option's own price decides first
            opt_stop, opt_tgt, prem_stop = a["opt_ltp"] <= a["stop_ltp"], a["opt_ltp"] >= a["target_ltp"], False
        else:                 # older call: Nifty levels plus the premium stop
            opt_stop, opt_tgt = False, False
            prem_stop = a["opt_ltp"] <= a["entry_ltp"] * (1 - PREMIUM_STOP_PCT / 100)
        reason = ("option stop" if opt_stop else "target" if opt_tgt else
                  "Nifty stop" if hit_stop else "target" if hit_tgt else
                  f"premium stop (-{PREMIUM_STOP_PCT}%)" if prem_stop else
                  f"time stop ({TIME_STOP_MIN} min)" if timed_out else
                  "square-off" if at.time() >= SQUARE_OFF else None)
        if reason:
            a.update(exit_time=at, exit_spot=spot, exit_ltp=a["opt_ltp"], exit_reason=reason)
            self.closed.append(a)
            self.active = None
            return False
        return True

    def manage(self, chain: pd.DataFrame, meta: dict, at: dt.datetime | None = None) -> bool:
        """Fast path (every few seconds): only check the open call's stops and target."""
        at = at or dt.datetime.now(IST)
        ltp = chain.set_index(chain["type"] + ":" + chain["strike"].astype(int).astype(str))["ltp"]
        return self._manage(at, float(meta["spot"]), ltp)

    def open_fast(self, call: dict, chain: pd.DataFrame, at: dt.datetime | None = None,
                  flow_bias: str | None = None) -> bool:
        """Open a call from the surge detector, if no call is open, the time window allows it and it is
        not against a strong options flow."""
        at = at or dt.datetime.now(IST)
        if (self.active or not (START <= at.time() < LAST_ENTRY) or np.isnan(call["entry_ltp"])
                or against_flow(call["bull"], flow_bias)):
            return False
        wall = call["target"]
        if wall is None:  # next OI wall in the move's direction
            lv = self._levels(chain, call["entry_spot"])
            wall = lv["R"] if call["bull"] else lv["S"]
        plan = self.plan(call["bull"], call["strike"], call["entry_spot"], call["entry_ltp"], call["stop"], wall,
                         self._expiry(chain), at)
        if "skip" in plan:
            return False
        self.active = {**call, **plan, "entry_time": at, "opt_ltp": call["entry_ltp"], "regime": "Surge"}
        self.setup, self.setup_count = None, 0
        return True

    def set_block(self, block: dict):
        """After a trap: no calls in the spike's direction until block['until']."""
        self.block = block

    def _levels_from(self, snap, chain):
        """Levels as they were at an earlier tape entry (OI then, same strikes)."""
        t, s, oi = snap
        old = chain[["type", "strike"]].copy()
        old["oi"] = (old["type"] + ":" + old["strike"].astype(int).astype(str)).map(oi)
        return self._levels(old.dropna(), s)
