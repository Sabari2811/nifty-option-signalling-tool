"""Surge detector: catch a sudden burst of buying or selling within seconds and decide whether it is genuine
or a trap, before the slower confirmation engine would notice.

Runs every POLL_SEC seconds.

1. ARM when, within ARM_WINDOW_SEC:
     Nifty moves >= MOVE_PTS (or the first ITM option on that side moves >= PREM_PCT), AND
     options volume traded in the window is >= VOL_MULT x its normal pace over the last BASE_MIN minutes.
   The strike just crossed by the move is the "level".

2. CLASSIFY over the next CHECK_MIN_SEC..CHECK_MAX_SEC, each check scoring +1 (genuine) / -1 (trap):
     OI at the level      up-move: call writers covering there (+1) or adding there (-1)
                          down-move: put writers covering there (+1) or adding there (-1)
     OI one strike behind up-move: put writers adding below (+1) or leaving (-1); mirrored for down
     Retrace              price gave back < RETRACE_OK of the spike and is still past the level (+1),
                          or gave back > RETRACE_TRAP (-1)
     Order book           first ITM option on the move's side: buy/sell qty >= 1.2 (+1) or <= 0.8 (-1)
     IV                   that option's IV jumped >= IV_JUMP_PCT since arming: buyers overpaying (-1)
   score >= +3 -> CONFIRMED, score <= -3 -> TRAP, neither by CHECK_MAX_SEC -> FIZZLED.

3. ACT: CONFIRMED opens a fast call in the Final call engine (first ITM option, stop just behind the level).
   TRAP blocks calls in the spike's direction for BLOCK_MIN minutes and arms a fade: if price falls back
   through the level, buy the opposite side with the stop just beyond the spike's extreme.
"""
from __future__ import annotations

import datetime as dt
from collections import deque

import numpy as np
import pandas as pd

from timing import IST

POLL_SEC = 10
ARM_WINDOW_SEC = 60
MOVE_PTS = 25          # or 0.1% of spot, whichever is larger
PREM_PCT = 8.0
VOL_MULT = 3.0
BASE_MIN = 15
MIN_BASE_MIN = 5       # need this much history before volume pace means anything
CHECK_MIN_SEC = 30
CHECK_MAX_SEC = 90
OI_PCT = 1.0           # OI change since arming that counts as adding / covering
RETRACE_OK = 0.40
RETRACE_TRAP = 0.50
IV_JUMP_PCT = 15.0
BLOCK_MIN = 10
FADE_MIN = 10          # a trap's fade stays armed this long
COOLDOWN_SEC = 120     # no new surge right after one was decided


def _key(typ, k):
    return f"{typ}:{int(k)}"


class SurgeDetector:
    def __init__(self):
        self.tape: deque = deque()   # (time, spot, cumulative volume, {key: (ltp, oi, iv, buy, sell)})
        self.state: dict | None = None
        self.fade: dict | None = None
        self.events: list[dict] = []
        self.cool_until: dt.datetime | None = None

    # ------------------------------------------------------------------ tape
    def _record(self, at, spot, chain, step):
        near = chain[(chain["strike"] - spot).abs() <= 6 * step]
        vol = float(near["volume"].sum())
        snap = {_key(r.type, r.strike): (r.ltp, r.oi, r.iv, r.buy_qty, r.sell_qty) for r in chain.itertuples()}
        self.tape.append((at, spot, vol, snap))
        while self.tape and at - self.tape[0][0] > dt.timedelta(minutes=BASE_MIN + 2):
            self.tape.popleft()

    def _ago(self, at, sec):
        old = [x for x in self.tape if (at - x[0]).total_seconds() >= sec * 0.75]
        return old[-1] if old else None

    @staticmethod
    def _pct(a, b):
        return 100 * (a - b) / b if b else None

    # ------------------------------------------------------------------ main
    def update(self, chain: pd.DataFrame, meta: dict, at: dt.datetime | None = None) -> dict:
        at = at or dt.datetime.now(IST)
        spot = float(meta["spot"])
        strikes = np.sort(chain["strike"].unique())
        step = float(np.median(np.diff(strikes))) if len(strikes) > 1 else 50.0
        self._record(at, spot, chain, step)
        snap = self.tape[-1][3]
        atm = float(strikes[np.abs(strikes - spot).argmin()])
        out = {"status": "QUIET", "spot": spot, "events": self.events[-10:], "action": None}

        # ---- a trap's fade: price falls back through the level -> trade the other way
        if self.fade:
            f = self.fade
            if at > f["until"]:
                self.fade = None
            elif (spot < f["level"]) if f["dir"] == "up" else (spot > f["level"]):
                self.fade = None
                bull = f["dir"] == "down"
                out["action"] = self._call("Trap fade", bull, atm, step, snap, at, spot,
                                           stop=f["extreme"] + (0.2 * step if not bull else -0.2 * step),
                                           target=f["start"], level=f["level"])
                self._log(at, "FADE", f["dir"], f["level"], "price fell back through the level")

        # ---- classify an armed surge
        if self.state:
            s = self.state
            s["peak"] = max(s["peak"], spot) if s["dir"] == "up" else min(s["peak"], spot)
            age = (at - s["t0"]).total_seconds()
            if age >= CHECK_MIN_SEC:
                score, why = self._score(s, spot, snap, step)
                s["score"], s["why"] = score, why
                if score >= 3:
                    self.state = None
                    self._log(at, "CONFIRMED", s["dir"], s["level"], "; ".join(why))
                    bull = s["dir"] == "up"
                    out["action"] = self._call("Surge breakout" if bull else "Surge breakdown", bull, atm, step,
                                               snap, at, spot, stop=s["level"] + (-0.5 if bull else 0.5) * step,
                                               target=None, level=s["level"])
                    out["status"] = "CONFIRMED"
                    return out
                if score <= -3:
                    self.state = None
                    self._log(at, "TRAP", s["dir"], s["level"], "; ".join(why))
                    self.fade = {"dir": s["dir"], "level": s["level"], "start": s["start"], "extreme": s["peak"],
                                 "until": at + dt.timedelta(minutes=FADE_MIN)}
                    out.update(status="TRAP", block={"dir": s["dir"], "until": at + dt.timedelta(minutes=BLOCK_MIN)})
                    return out
            if age >= CHECK_MAX_SEC:
                self.state = None
                self._log(at, "FIZZLED", s["dir"], s["level"], f"score {s.get('score', 0):+d} after {CHECK_MAX_SEC}s")
            else:
                out.update(status="ARMED", armed=s)
                return out

        # ---- arm on a fast move with a volume burst
        then = self._ago(at, ARM_WINDOW_SEC)
        base = self._ago(at, BASE_MIN * 60) or (self.tape[0] if self.tape else None)
        if not then or not base or (at - base[0]).total_seconds() < MIN_BASE_MIN * 60:
            out["status"] = "WARMING UP"
            return out
        move = spot - then[1]
        win = (at - then[0]).total_seconds()
        vol_rate = (self.tape[-1][2] - then[2]) / win
        base_span = (then[0] - base[0]).total_seconds()
        base_rate = (then[2] - base[2]) / base_span if base_span > 0 else 0
        vol_x = vol_rate / base_rate if base_rate > 0 else 0
        up = move > 0
        itm = _key("CE", atm - step) if up else _key("PE", atm + step)
        prem = self._pct(snap[itm][0], then[3][itm][0]) if itm in snap and itm in then[3] else None
        big = abs(move) >= max(MOVE_PTS, 0.001 * spot) or (prem is not None and prem >= PREM_PCT)
        out.update(move=move, vol_x=vol_x, window=win)
        cooling = getattr(self, "cool_until", None) and at < self.cool_until
        if big and vol_x >= VOL_MULT and not cooling:
            # the strike the move crossed (or is attacking)
            level = (np.ceil(then[1] / step) * step) if up else (np.floor(then[1] / step) * step)
            if (up and level > spot) or (not up and level < spot):
                level = atm
            itm_k = (level - step) if up else (level + step)
            self.state = {"dir": "up" if up else "down", "t0": at, "start": then[1], "peak": spot, "level": level,
                          "move": move, "vol_x": vol_x, "prem": prem, "arm_snap": snap,
                          "watch": _key("CE" if up else "PE", itm_k)}
            self._log(at, "ARMED", self.state["dir"], level,
                      f"{move:+.0f} pts in {win:.0f}s, volume {vol_x:.1f}x normal"
                      + (f", ITM premium {prem:+.1f}%" if prem is not None else ""))
            out.update(status="ARMED", armed=self.state)
        return out

    def _score(self, s, spot, snap, step):
        up = s["dir"] == "up"
        a = s["arm_snap"]
        why, score = [], 0

        def oi_chg(key):
            return self._pct(snap[key][1], a[key][1]) if key in snap and key in a and a[key][1] else None

        lvl = s["level"]
        # writers at the level: calls for an up-move, puts for a down-move
        k1 = _key("CE" if up else "PE", lvl)
        c = oi_chg(k1)
        if c is not None:
            if c <= -OI_PCT:
                score += 1; why.append(f"{k1} writers covering ({c:+.1f}%)")
            elif c >= OI_PCT:
                score -= 1; why.append(f"{k1} writers adding into the move ({c:+.1f}%)")
        # the other side's writers one strike behind the move
        k2 = _key("PE" if up else "CE", lvl - step if up else lvl + step)
        p = oi_chg(k2)
        if p is not None:
            if p >= OI_PCT:
                score += 1; why.append(f"{k2} writers adding behind the move ({p:+.1f}%)")
            elif p <= -OI_PCT:
                score -= 1; why.append(f"{k2} writers leaving ({p:+.1f}%)")
        # retrace of the spike
        span = abs(s["peak"] - s["start"])
        if span > 0:
            back = abs(s["peak"] - spot) / span
            past = spot > lvl if up else spot < lvl
            if back < RETRACE_OK and past:
                score += 1; why.append(f"holding past {lvl:,.0f} (gave back {back:.0%})")
            elif back > RETRACE_TRAP:
                score -= 1; why.append(f"gave back {back:.0%} of the spike")
        # order book on the option that benefits from the move
        w = s["watch"]
        if w in snap and snap[w][4]:
            ratio = snap[w][3] / snap[w][4]
            if ratio >= 1.2:
                score += 1; why.append(f"{w} bids {ratio:.1f}x asks")
            elif ratio <= 0.8:
                score -= 1; why.append(f"{w} asks outweigh bids ({ratio:.1f}x)")
        # IV jump: buyers overpaying in a hurry
        if w in snap and w in a and a[w][2] and snap[w][2] and not np.isnan(a[w][2]):
            j = self._pct(snap[w][2], a[w][2])
            if j is not None and j >= IV_JUMP_PCT:
                score -= 1; why.append(f"{w} IV jumped {j:+.0f}% (panic buying)")
        return score, why

    def _call(self, name, bull, atm, step, snap, at, spot, stop, target, level=None):
        typ = "CE" if bull else "PE"
        k = atm - step if bull else atm + step
        key = _key(typ, k)
        return {"setup": name, "type": typ, "strike": k, "key": key, "contract": f"NIFTY {int(k)} {typ}",
                "entry_ltp": float(snap.get(key, (np.nan,))[0]), "entry_spot": spot, "stop": stop,
                "target": target, "bull": bull, "level": level}

    def _log(self, at, kind, d, level, txt):
        if kind in ("CONFIRMED", "TRAP", "FIZZLED"):
            self.cool_until = at + dt.timedelta(seconds=COOLDOWN_SEC)
        self.events.append({"time": at, "kind": kind, "dir": d, "level": level, "text": txt})
        self.events = self.events[-50:]
