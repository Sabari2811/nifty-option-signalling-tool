"""Confirmation engine: decide the regime, find the OI levels, watch what writers do there, wait for price to
confirm, and only then give a call. Once given, the call is held until its stop or target is hit.

Stages (all must pass, for the same setup, for CONFIRM_MIN consecutive updates):
  1. Regime     Uptrend / Downtrend / Range, from the day's open, position in the day's range and the recent slope.
  2. Levels     Support / resistance = the nearest significant put / call OI wall below / above spot
                (analytics.oi_walls: closest strike within 300 pts holding at least half the side's biggest OI).
  3. OI action  What changed at the level over the last RECENT_MIN minutes:
                writers adding (defending it), or short covering / long unwinding (it is giving way).
  4. Price      Bounce off support, rejection at resistance, or a break through a level.
  5. Hold       The same setup for CONFIRM_MIN updates in a row, and not against a strong options flow
                (no PE call while the flow bias is Strongly bullish, no CE call while it is Strongly bearish).
  6. Buyers     Bounce and reject only: proof that buyers are actually stepping in, not just writers defending.
                Support bounce (mirror for Resistance reject):
                  - tested:  Nifty's low in the last TEST_WINDOW_MIN came within TEST_PTS of the level
                  - higher low: a pullback after the first push held above that low, and price is rising again
                  - option bought: premium and OI both up over BUYER_WINDOW_MIN (long buildup),
                    pending buy orders >= BOOK_RATIO x sell orders, volume pace >= VOL_PACE x the day's pace
                  - other side: the ITM put's premium and OI both down (put buyers getting out)

Setups:
  Support bounce    (Uptrend or Range) near support, put writers adding there, price bouncing      -> BUY CE
  Breakout          (Uptrend or Range) above a recent resistance, call writers covering there;
                    in a Range put writers must also be moving in there                          -> BUY CE
  Resistance reject (Downtrend or Range) near resistance, call writers adding there, price falling -> BUY PE
  Breakdown         (Downtrend or Range) below a recent support, put writers exiting there;
                    in a Range call writers must also be moving in there                         -> BUY PE
  Reclaim           (any regime) a support that broke in the last BREAK_WATCH_MIN is back under price, put
                    writers adding there again, price rising: a failed breakdown                -> BUY CE
  Failed breakout   (any regime) mirror: a broken resistance is back above price, call writers adding
                    there again, price falling                                                   -> BUY PE
  Trend up          (Uptrend) a slow climb: up at least TREND_STEP steps over TREND_MIN, higher lows (the last
                    30 min's low above the 30 min before), in the top 20% of the day's range, put writers at
                    support not unwinding and call writers at resistance not adding. Stop under the last 30 min's
                    low or half a step under support, whichever is closer; the target ignores the resistance wall when its call writers are covering   -> BUY CE
  Trend down        mirror in a Downtrend                                                             -> BUY PE
  Broken levels stay on watch for BREAK_WATCH_MIN after they were last the support / resistance, so a break
  whose writers take a few minutes to leave is still caught after the level display moves to the next wall.
  A level is kept while price is less than 0.2 step through it, so a small dip doesn't move support away.
Flow filter: the options-flow bias is worked out over the last FLOW_WINDOW_MIN (OI, premium and volume changes),
  not since the open, so it turns when the market turns (the day's bias is used until that history exists).
  A call against a strong flow is taken only if the Buyers check passes for it (the option flow itself shows
  the turn); for breaks and reclaims that check uses the option-flow items only.

The call is the first in-the-money strike (one strike below ATM for calls, above ATM for puts).
Stop and target (delta-based):
  Risk (Nifty pts)   from entry to just beyond the level that made the setup, at least MIN_STOP_PTS.
  Move (Nifty pts)   to the next OI wall, at most TARGET_RR x the risk; the call is skipped if the
                     wall is closer than MIN_RR x the risk.
  Option target      entry price + delta x move     (delta solved from the option's price, greeks.py)
  Option stop        entry price - delta x risk     (1:3 when the wall is far enough)
Exits: option target or stop (or Nifty reaching the target / stop level), time stop (TIME_STOP_MIN) or 15:20.
Trailing stop: at +TRAIL_BE_R x the risk the option stop moves to entry; at +1R it locks +0.5R; beyond that
it trails 1R behind the best option price.
Thesis watch (every update while in a trade): exit early if the reason for the trade breaks: price back across
the setup's level for 2 updates, the regime turns against the trade, writers flip at the level, or the opposite
setup appears. Writers flip only when the side against the trade outweighs the side for it by OI_MOVE_PCT
(for a CE: call OI % change minus put OI % change at the level), so calls +4% with puts +9% is not a flip. It only exits; a new trade still has to pass all five stages.
"""
from __future__ import annotations

import datetime as dt
from collections import deque

import numpy as np
import pandas as pd

from analytics import oi_walls
from greeks import delta as option_delta
from timing import IST

LOT = 65                  # NSE Nifty lot size (units per lot), for ₹ P&L
RECENT_MIN = 10           # window for slope and OI change at levels
CONFIRM_MIN = 3           # updates the setup must hold before the call
OI_MOVE_PCT = 2.0         # OI change at a level counts as adding/covering beyond this % in RECENT_MIN
START = dt.time(9, 30)    # opening range first
LAST_ENTRY = dt.time(15, 10)  # no new calls from here; open calls still square off at SQUARE_OFF
SQUARE_OFF = dt.time(15, 20)
TARGET_RR = 3.0           # target at most this many times the risk away (1:3)
MIN_RR = 2.0              # skip a call whose next OI wall gives less than 1:2
MIN_STOP_PTS = 25         # stop at least this many Nifty points from entry, so noise doesn't hit it
TRAIL_BE_R = 0.5          # trailing stop: move the option stop to entry once the trade is up this many R
RECLAIM_UPDATES = 2       # thesis watch: price back across the setup's level for this many updates in a row
DEFAULT_DELTA = 0.55      # used only if delta can't be worked out from the option's price
PREMIUM_STOP_PCT = 30     # older calls (opened before delta stops) exit if the option loses this %
TIME_STOP_MIN = 60        # exit if neither stop nor target is hit within this many minutes
TEST_PTS = 15             # buyers check: the bounce / reject low / high must come this close to the level
TEST_WINDOW_MIN = 10      # ...within this many minutes
STRUCT_WINDOW_MIN = 15    # higher low / lower high looked for within this many minutes
PULLBACK_PTS = 5          # a pullback / higher low must be at least this many points
BUYER_WINDOW_MIN = 5      # option premium / OI / volume change measured over this many minutes
BOOK_RATIO = 1.5          # pending buy qty / sell qty on the option to buy
VOL_PACE = 1.0            # recent volume per minute vs the day's average per minute
MARKET_OPEN = dt.time(9, 15)
BREAK_WATCH_MIN = 20      # a support / resistance stays on watch for a break this long after it was last the level
MIN_GAP_SEC = 30          # several dashboards sharing one engine: ignore updates closer together than this

BULL_SETUPS = {"Support bounce", "Breakout", "Reclaim", "Trend up"}
FLOW_WINDOW_MIN = 30      # options-flow bias for the filter: changes over this many minutes
TREND_MIN = 60            # trend continuation: the move is measured over this many minutes
TREND_STEP = 0.5          # ...and must be at least this many strike steps (25 pts on Nifty)
TREND_POS = 0.8           # ...with price in the top (bottom) 20% of the day's range
FLOW_STRIKES = 7          # ...over the 7 ITM calls and 7 ITM puts, as the dashboard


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
        cols = [c for c in ("ltp", "volume", "buy_qty", "sell_qty") if c in chain.columns]
        opt = getattr(self, "opt_tape", None)
        if opt is None:
            opt = self.opt_tape = deque()
        opt.append((at, chain.set_index(chain["type"] + ":" + chain["strike"].astype(int).astype(str))[cols]))
        while opt and at - opt[0][0] > dt.timedelta(minutes=FLOW_WINDOW_MIN + 10):
            opt.popleft()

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
        return oi_walls(chain, spot)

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

        # ---- manage an open call first: stops, target, time stop, square-off. If it stays open, the stages
        # below are still worked out so the thesis watch can check the reason for the trade.
        in_trade = self._manage(at, spot, ltp)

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
        lv = dict(self._levels(chain, spot))
        prev = getattr(self, "_lv_prev", None)
        if prev and prev.get("S") and lv["S"] != prev["S"] and prev["S"] - 0.2 * step <= spot < prev["S"]:
            lv["S2"], lv["S"] = lv["S"], prev["S"]          # a small dip through support doesn't move it away
        if prev and prev.get("R") and lv["R"] != prev["R"] and prev["R"] < spot <= prev["R"] + 0.2 * step:
            lv["R2"], lv["R"] = lv["R"], prev["R"]
        self._lv_prev = lv
        R, S = lv["R"], lv["S"]
        broken_S, broken_R = self._watch_levels(at, spot, step, lv)
        back_S, back_R = self._reclaims(at, spot, step)
        stages.append(("ok" if R and S else "fail", "Levels",
                       (f"Support {S:,.0f} · Resistance {R:,.0f}" if R and S else "no OI walls found")
                       + (f" · watching broken support {broken_S:,.0f}" if broken_S else "")
                       + (f" · watching broken resistance {broken_R:,.0f}" if broken_R else "")
                       + (f" · {back_S[0]:,.0f} reclaimed" if back_S else "")
                       + (f" · back below {back_R[0]:,.0f}" if back_R else "")))

        # ---- 3. OI action at the levels
        then_oi = then[2] if then else None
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
            # a level is contested only by real writing on the other side: OI up while that premium is not rising
            # (OI up with the premium rising is buyers coming in, which the Buyers check wants to see)
            call_S_writing = (call_S or 0) >= OI_MOVE_PCT and (self._prem_pct(at, f"CE:{int(S)}", RECENT_MIN) or 0) <= 0
            put_R_writing = (put_R or 0) >= OI_MOVE_PCT and (self._prem_pct(at, f"PE:{int(R)}", RECENT_MIN) or 0) <= 0
            if (regime in ("Uptrend", "Range") and -0.2 * step <= spot - S <= near and (put_S or 0) >= OI_MOVE_PCT
                    and not call_S_writing and rising):
                cands.append(("Support bounce", S - 0.5 * step, R, S))
            if (regime in ("Downtrend", "Range") and -0.2 * step <= R - spot <= near and (call_R or 0) >= OI_MOVE_PCT
                    and not put_R_writing and falling):
                cands.append(("Resistance reject", R + 0.5 * step, S, R))
            # Breaks are allowed in a trend or a range. In a range the OI evidence must come from both sides:
            # the defenders leaving the level AND the other side's writers taking it over.
            now_oi = self.tape[-1][2]
            if broken_R and regime in ("Uptrend", "Range"):
                k = int(broken_R)
                c = self._oi_pct(now_oi, then_oi, f"CE:{k}")   # call writers covering at old resistance
                p = self._oi_pct(now_oi, then_oi, f"PE:{k}")   # put writers moving in: old resistance -> support
                covering = c is not None and c <= -OI_MOVE_PCT
                taken_over = p is not None and p >= OI_MOVE_PCT
                if covering and (regime == "Uptrend" or taken_over):
                    cands.append(("Breakout", broken_R - 0.5 * step,
                                  lv["R"] if R and R > broken_R else lv["R2"], broken_R))
            if broken_S and regime in ("Downtrend", "Range"):
                k = int(broken_S)
                p = self._oi_pct(now_oi, then_oi, f"PE:{k}")   # put writers exiting at old support
                c = self._oi_pct(now_oi, then_oi, f"CE:{k}")   # call writers moving in: old support -> resistance
                unwinding = p is not None and p <= -OI_MOVE_PCT
                taken_over = c is not None and c >= OI_MOVE_PCT
                if unwinding and (regime == "Downtrend" or taken_over):
                    cands.append(("Breakdown", broken_S + 0.5 * step,
                                  lv["S"] if S and S < broken_S else lv["S2"], broken_S))
            if back_S:                                           # failed breakdown: support regained
                k, low = back_S
                p = self._oi_pct(now_oi, then_oi, f"PE:{int(k)}")
                if p is not None and p >= OI_MOVE_PCT and rising:
                    cands.insert(0, ("Reclaim", min(k - 0.5 * step, low - 0.25 * step), R, k))
            if back_R:                                           # failed breakout: resistance lost again
                k, high = back_R
                c = self._oi_pct(now_oi, then_oi, f"CE:{int(k)}")
                if c is not None and c >= OI_MOVE_PCT and falling:
                    cands.insert(0, ("Failed breakout", max(k + 0.5 * step, high + 0.25 * step), S, k))
            trend = self._trend(at, spot, step, regime, pos, S, R, put_S, call_R)
            if trend:
                cands.append(trend)
        if in_trade:
            return self._thesis(at, spot, regime, lv, then_oi, cands, stages)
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
        same_side = name and self.setup and (name in BULL_SETUPS) == (self.setup in BULL_SETUPS)
        self.setup_count = self.setup_count + 1 if same_side else (1 if name else 0)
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
        flow, flow_when = self.flow_bias(at, chain, spot, meta.get("flow_bias"))
        against = bool(name) and against_flow(name in BULL_SETUPS, flow)
        note = f" · flow {flow.lower()} ({flow_when}): needs buyers to override" if against else ""
        if not name or self.setup_count < CONFIRM_MIN:
            stages.append(("wait", "Hold", (f"{name} held {self.setup_count}/{CONFIRM_MIN}" if name
                                            else "waiting for a setup") + note))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        stages.append(("ok", "Hold", f"{name} held {self.setup_count}/{CONFIRM_MIN}" + note))

        # ---- the call: first in-the-money strike on the setup's side (never ATM or OTM)
        bull = name in BULL_SETUPS
        typ = "CE" if bull else "PE"
        atm = float(strikes[np.abs(strikes - spot).argmin()])
        k = atm - step if bull else atm + step   # ITM call is below ATM, ITM put is above
        key = f"{typ}:{int(k)}"
        entry = float(ltp.get(key, np.nan))
        if name in ("Support bounce", "Resistance reject") or against or name in ("Reclaim", "Failed breakout"):
            full = name in ("Support bounce", "Resistance reject")
            ok, why = self._buyers(at, bull, setup[3], k, step, strikes, spot, flow_only=not full)
            if against:
                why = (f"overrides the {flow.lower()} flow · " if ok else f"{flow.lower()} flow, not overridden · ") + why
            stages.append(("ok" if ok else "fail", "Buyers", why))
            if not ok:
                return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        plan = self.plan(bull, k, spot, entry, setup[1], setup[2], self._expiry(chain), at)
        if "skip" in plan:
            stages.append(("fail", "Reward", plan["skip"]))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv}
        self.active = {"setup": name, "type": typ, "strike": k, "key": key, "contract": f"NIFTY {int(k)} {typ}",
                       "entry_time": at, "entry_spot": spot, "entry_ltp": entry, "opt_ltp": entry,
                       **plan, "regime": regime, "entry_regime": regime, "level": setup[3], "bull": bull}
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
                "stop_ltp": round(max(entry_ltp - dl * risk, 0.05), 2), "capped": True,
                "risk_ltp": round(min(dl * risk, entry_ltp - 0.05), 2), "best_ltp": entry_ltp}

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
            self._trail(a)
            opt_stop, opt_tgt, prem_stop = a["opt_ltp"] <= a["stop_ltp"], a["opt_ltp"] >= a["target_ltp"], False
        else:                 # older call: Nifty levels plus the premium stop
            opt_stop, opt_tgt = False, False
            prem_stop = a["opt_ltp"] <= a["entry_ltp"] * (1 - PREMIUM_STOP_PCT / 100)
        trailed = a.get("stop_ltp", 0) >= a["entry_ltp"]
        reason = (("trailing stop" if a["stop_ltp"] > a["entry_ltp"] else "breakeven stop") if opt_stop and trailed
                  else "option stop" if opt_stop else "target" if opt_tgt else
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

    @staticmethod
    def _trail(a: dict):
        """Trailing stop on the option price: entry at +TRAIL_BE_R x risk, entry + 0.5R at +1R, then 1R behind
        the best price. The stop only ever moves up."""
        r = a.get("risk_ltp") or (a["entry_ltp"] - a["stop_ltp"])
        if not r or r <= 0 or a["opt_ltp"] != a["opt_ltp"]:
            return
        a["best_ltp"] = max(a.get("best_ltp", a["entry_ltp"]), a["opt_ltp"])
        gain = a["best_ltp"] - a["entry_ltp"]
        new = None
        if gain >= r:
            new = max(a["entry_ltp"] + 0.5 * r, a["best_ltp"] - r)
        elif gain >= TRAIL_BE_R * r:
            new = a["entry_ltp"]
        if new is not None and new > a["stop_ltp"]:
            a["stop_ltp"] = round(new, 2)

    def _thesis(self, at, spot, regime, lv, then_oi, cands, stages) -> dict:
        """While in a trade: is the reason for it still true? Close early if not."""
        a = self.active
        bull = a.get("bull", a["setup"] in BULL_SETUPS)
        broken = []
        L = a.get("level")
        if L:
            back = spot < L if bull else spot > L
            a["reclaim_n"] = a.get("reclaim_n", 0) + 1 if back else 0
            if a["reclaim_n"] >= RECLAIM_UPDATES:
                broken.append(f"price back {'below' if bull else 'above'} {L:,.0f} for {a['reclaim_n']} updates")
        against = "Downtrend" if bull else "Uptrend"
        if regime == against and a.get("entry_regime") != against:
            broken.append(f"regime turned {regime}")
        if L and then_oi is not None:
            now_oi = self.tape[-1][2]
            c = self._oi_pct(now_oi, then_oi, f"CE:{int(L)}")
            p = self._oi_pct(now_oi, then_oi, f"PE:{int(L)}")
            # net pressure: writers against the trade must outweigh writers for it, not just add a little
            if bull and (c or 0) - (p or 0) >= OI_MOVE_PCT:
                broken.append(f"writers flipped at {L:,.0f} (calls {c or 0:+.1f}%, puts {p or 0:+.1f}%)")
            if not bull and (p or 0) - (c or 0) >= OI_MOVE_PCT:
                broken.append(f"writers flipped at {L:,.0f} (puts {p or 0:+.1f}%, calls {c or 0:+.1f}%)")
        opp = [c[0] for c in cands if (c[0] in BULL_SETUPS) != bull]
        if opp:
            broken.append(f"opposite setup: {opp[0]}")
        if broken:
            why = "; ".join(broken)
            a.update(exit_time=at, exit_spot=spot, exit_ltp=a["opt_ltp"], exit_reason=f"thesis broken: {broken[0]}")
            self.closed.append(a)
            self.active = None
            self.setup, self.setup_count = None, 0
            stages.append(("fail", "Thesis", f"closed {a['contract']} early: {why}"))
            return {"verdict": "WAIT", "stages": stages, "spot": spot, "regime": regime, "levels": lv,
                    "closed": a}
        stages.append(("ok", "Thesis", f"holding: {a['setup']} still valid"
                                       + (f" ({spot - L:+.0f} from {L:,.0f})" if L else "")))
        return {"verdict": "IN TRADE", "call": a, "stages": stages, "spot": spot, "regime": regime, "levels": lv}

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
        flow = self.flow_bias(at, chain, call["entry_spot"], flow_bias)[0]
        if (self.active or not (START <= at.time() < LAST_ENTRY) or np.isnan(call["entry_ltp"])
                or against_flow(call["bull"], flow)):
            return False
        wall = call["target"]
        if wall is None:  # next OI wall in the move's direction
            lv = self._levels(chain, call["entry_spot"])
            wall = lv["R"] if call["bull"] else lv["S"]
        plan = self.plan(call["bull"], call["strike"], call["entry_spot"], call["entry_ltp"], call["stop"], wall,
                         self._expiry(chain), at)
        if "skip" in plan:
            return False
        self.active = {**call, **plan, "entry_time": at, "opt_ltp": call["entry_ltp"], "regime": "Surge",
                       "entry_regime": (getattr(self, "last", None) or {}).get("regime")}
        self.setup, self.setup_count = None, 0
        return True

    def set_block(self, block: dict):
        """After a trap: no calls in the spike's direction until block['until']."""
        self.block = block

    def _opt_ago(self, at, minutes):
        opt = getattr(self, "opt_tape", None)
        if not opt or len(opt) < 2:
            return None
        target = at - dt.timedelta(minutes=minutes)
        snap = min(opt, key=lambda s: abs((s[0] - target).total_seconds()))
        return snap if (at - snap[0]).total_seconds() >= 0.6 * minutes * 60 else None

    def _prem_pct(self, at, key, minutes):
        """% change in an option's premium over `minutes`, or None."""
        opt, then = getattr(self, "opt_tape", None), self._opt_ago(at, minutes)
        if not opt or then is None or key not in opt[-1][1].index or key not in then[1].index:
            return None
        a, b = opt[-1][1].loc[key, "ltp"], then[1].loc[key, "ltp"]
        return 100 * (a - b) / b if b else None

    def _structure(self, at, bull, level, step):
        """(tested, structure) texts and pass flags for a bounce (bull) or a reject (bear)."""
        pts = [(t, s) for t, s, _ in self.tape if at - t <= dt.timedelta(minutes=STRUCT_WINDOW_MIN)]
        sign = 1 if bull else -1                     # work in "bull space": flip prices for a reject
        seq = [sign * s for _, s in pts]
        recent = [sign * s for t, s in pts if at - t <= dt.timedelta(minutes=TEST_WINDOW_MIN)]
        lvl = sign * level
        low = min(recent) if recent else None
        tested = low is not None and low - lvl <= TEST_PTS and lvl - low <= 0.5 * step
        t_txt = (f"{'low' if bull else 'high'} {sign * low:,.0f} is {abs(low - lvl):.0f} pts from {level:,.0f}"
                 if low is not None else "no data")
        i = int(np.argmin(seq)) if seq else 0
        after = seq[i + 1:]
        ok_struct, s_txt = False, f"no {'higher low' if bull else 'lower high'} yet"
        if len(after) >= 3:
            peak, pull = -np.inf, None             # first push up, then a pullback of PULLBACK_PTS or more
            for v in after[:-1]:
                if pull is None:
                    peak = max(peak, v)
                    if peak - v >= PULLBACK_PTS:
                        pull = v
                else:
                    pull = min(pull, v)
            if pull is not None and pull >= seq[i] + PULLBACK_PTS and after[-1] > pull:
                ok_struct = True
                s_txt = (f"{'higher low' if bull else 'lower high'} {sign * pull:,.0f} "
                         f"(vs {sign * seq[i]:,.0f})")
        return tested, t_txt, ok_struct, s_txt

    def _flow(self, at, key):
        """Premium %, OI %, book ratio, volume pace for one option over BUYER_WINDOW_MIN."""
        opt = getattr(self, "opt_tape", None)
        then = self._opt_ago(at, BUYER_WINDOW_MIN)
        oi_then = self._ago(at, BUYER_WINDOW_MIN)
        if not opt or then is None or oi_then is None or key not in opt[-1][1].index or key not in then[1].index:
            return None
        now, old = opt[-1][1].loc[key], then[1].loc[key]
        p = 100 * (now["ltp"] - old["ltp"]) / old["ltp"] if old["ltp"] else 0.0
        o = self._oi_pct(self.tape[-1][2], oi_then[2], key) or 0.0
        book = (now["buy_qty"] / now["sell_qty"]) if "buy_qty" in now and now.get("sell_qty") else float("nan")
        mins = (at - then[0]).total_seconds() / 60
        day_mins = max(1.0, (at - at.replace(hour=MARKET_OPEN.hour, minute=MARKET_OPEN.minute, second=0,
                                             microsecond=0)).total_seconds() / 60)
        pace = float("nan")
        if "volume" in now and now["volume"] and mins > 0:
            pace = ((now["volume"] - old["volume"]) / mins) / (now["volume"] / day_mins)
        return p, o, book, pace

    def _buyers(self, at, bull, level, k, step, strikes, spot, flow_only=False):
        """Buyer confirmation for a bounce (bull) or reject (bear). Returns (passed, explanation).
        flow_only: just the option-flow items (breaks, reclaims, and flow-filter overrides)."""
        tested, t_txt, ok_struct, s_txt = self._structure(at, bull, level, step)
        typ, other = ("CE", "PE") if bull else ("PE", "CE")
        atm = float(strikes[np.abs(strikes - spot).argmin()])
        ok_k = atm + step if bull else atm - step      # first ITM strike of the other type
        mine = self._flow(at, f"{typ}:{int(k)}")
        theirs = self._flow(at, f"{other}:{int(ok_k)}")
        parts, ok = [], True
        def tick(flag, text):
            nonlocal ok
            ok = ok and bool(flag)
            parts.append(f"{text} {'✓' if flag else '✗'}")
        if not flow_only:
            tick(tested, f"tested ({t_txt})")
            tick(ok_struct, s_txt)
        if mine is None:
            tick(False, f"{typ} {int(k)}: collecting {BUYER_WINDOW_MIN} min of data")
        else:
            p, o, book, pace = mine
            tick(p > 0 and o > 0, f"{typ} {int(k)} premium {p:+.1f}% OI {o:+.1f}% (long buildup)")
            tick(book >= BOOK_RATIO, f"bids {book:.1f}x asks")
            tick(pace >= VOL_PACE, f"volume {pace:.1f}x day pace")
        if theirs is None:
            tick(False, f"{other} {int(ok_k)}: collecting data")
        else:
            p, o, _, _ = theirs
            tick(p < 0 and o < 0, f"{other} {int(ok_k)} premium {p:+.1f}% OI {o:+.1f}% "
                                  f"({'put' if bull else 'call'} buyers leaving)")
        return ok, " · ".join(parts)

    def _reclaims(self, at, spot, step):
        """Breaks of remembered levels within BREAK_WATCH_MIN, and whether price is back across them.
        Returns (support regained: (level, lowest price since the break)) and the mirror for resistance."""
        seen = getattr(self, "seen_levels", {"S": {}, "R": {}})
        br = getattr(self, "breaks", None)
        if br is None:
            br = self.breaks = {"S": {}, "R": {}}
        for k in seen["S"]:
            if spot < k - 0.2 * step:
                t, ext = br["S"].get(k, (at, spot))
                br["S"][k] = (t, min(ext, spot))
        for k in seen["R"]:
            if spot > k + 0.2 * step:
                t, ext = br["R"].get(k, (at, spot))
                br["R"][k] = (t, max(ext, spot))
        for side in ("S", "R"):
            for k in [k for k, (t, _) in br[side].items() if at - t > dt.timedelta(minutes=BREAK_WATCH_MIN)]:
                del br[side][k]
        up = [(k, ext) for k, (_, ext) in br["S"].items() if spot > k + 0.2 * step]
        down = [(k, ext) for k, (_, ext) in br["R"].items() if spot < k - 0.2 * step]
        return (max(up) if up else None), (min(down) if down else None)

    def flow_bias(self, at, chain, spot, day_label):
        """Options-flow bias label over the last FLOW_WINDOW_MIN and where it came from. Falls back to the
        day's label until that much history exists."""
        then, oi_then = self._opt_ago(at, FLOW_WINDOW_MIN), self._ago(at, FLOW_WINDOW_MIN)
        opt = getattr(self, "opt_tape", None)
        if then is None or oi_then is None or not opt or "ltp" not in then[1]:
            return day_label, "since the open"
        try:
            from analytics import analyze, market_bias
            df = chain.copy()
            key = df["type"] + ":" + df["strike"].astype(int).astype(str)
            old_ltp = key.map(then[1]["ltp"])
            df["chg"] = df["ltp"] - old_ltp
            df["pchg"] = 100 * df["chg"] / old_ltp.replace(0, np.nan)
            df["oi_chg"] = df["oi"] - key.map(oi_then[2])
            if "volume" in then[1]:
                df["volume"] = (df["volume"] - key.map(then[1]["volume"])).clip(lower=0)
            df = df.dropna(subset=["pchg", "oi_chg"])
            label = market_bias(analyze(df, spot, FLOW_STRIKES, itm_only=True))[1]
            self.flow_recent = label
            return label, f"last {FLOW_WINDOW_MIN} min"
        except Exception:
            return day_label, "since the open"

    def _trend(self, at, spot, step, regime, pos, S, R, put_S, call_R):
        """Trend continuation: a slow, steady move with no bounce or break to trigger the other setups.
        Returns a candidate (name, stop level, wall, level) or None."""
        if regime not in ("Uptrend", "Downtrend"):
            return None
        bull = regime == "Uptrend"
        then = self._ago(at, TREND_MIN)
        if not then:
            return None
        sign = 1 if bull else -1
        if sign * (spot - then[1]) < TREND_STEP * step or (pos < TREND_POS if bull else pos > 1 - TREND_POS):
            return None
        half = TREND_MIN / 2
        recent = [s for t, s, _ in self.tape if at - t <= dt.timedelta(minutes=half)]
        before = [s for t, s, _ in self.tape if dt.timedelta(minutes=half) < at - t <= dt.timedelta(minutes=TREND_MIN)]
        if len(recent) < 3 or len(before) < 3:
            return None
        if bull:   # higher lows, support held by put writers, resistance not being defended harder
            if not (min(recent) > min(before) and (put_S or 0) > -OI_MOVE_PCT and (call_R or 0) < OI_MOVE_PCT):
                return None
            wall = None if (call_R or 0) <= -OI_MOVE_PCT else R
            return ("Trend up", max(min(recent) - 0.25 * step, S - 0.5 * step), wall, S)   # the tighter stop
        if not (max(recent) < max(before) and (call_R or 0) > -OI_MOVE_PCT and (put_S or 0) < OI_MOVE_PCT):
            return None
        wall = None if (put_S or 0) <= -OI_MOVE_PCT else S
        return ("Trend down", min(max(recent) + 0.25 * step, R + 0.5 * step), wall, R)

    def _watch_levels(self, at, spot, step, lv):
        """Remember each support / resistance with the last time it was the level. Return the nearest one that
        spot has broken (by 0.2 step) and that was the level within BREAK_WATCH_MIN: (support, resistance)."""
        seen = getattr(self, "seen_levels", None)
        if seen is None:
            seen = self.seen_levels = {"S": {}, "R": {}}
        for side in ("S", "R"):
            if lv.get(side):
                seen[side][float(lv[side])] = at
            for k in [k for k, t in seen[side].items() if at - t > dt.timedelta(minutes=BREAK_WATCH_MIN)]:
                del seen[side][k]
        below = [k for k in seen["S"] if spot < k - 0.2 * step]
        above = [k for k in seen["R"] if spot > k + 0.2 * step]
        return (max(below) if below else None), (min(above) if above else None)
