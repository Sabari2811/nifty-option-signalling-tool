"""Checks for the 18-Dec review fixes: net writer pressure in the thesis watch, and the trend-continuation setup.
Run: python -m pytest test_regime_fixes.py  (or python test_regime_fixes.py)"""
import datetime as dt

import pandas as pd

from regime import Engine, LAST_ENTRY, SQUARE_OFF
from timing import IST

T0 = dt.datetime(2026, 12, 18, 10, 0, tzinfo=IST)


def _oi(**kw):
    return pd.Series({k.replace("_", ":"): v for k, v in kw.items()})


def _engine_in_trade(level, bull=True):
    e = Engine()
    e.active = {"setup": "Breakout", "bull": bull, "level": level, "contract": "NIFTY 25550 CE",
                "opt_ltp": 191.35, "entry_regime": "Range"}
    return e


def _thesis(e, then, now, spot):
    e.tape.append((T0 + dt.timedelta(minutes=10), spot, now))
    return e._thesis(T0 + dt.timedelta(minutes=10), spot, "Range", {}, then, [], [])


def test_calls_adding_less_than_puts_is_not_a_flip():
    # trade 2 on 18 Dec: calls +4.2%, puts +9.1% at 25,600 -> keep holding
    e = _engine_in_trade(25600)
    then = _oi(CE_25600=100.0, PE_25600=100.0)
    now = _oi(CE_25600=104.2, PE_25600=109.1)
    r = _thesis(e, then, now, 25640)
    assert r["verdict"] == "IN TRADE", r["stages"]


def test_trade4_numbers_hold_too():
    e = _engine_in_trade(25700)
    r = _thesis(e, _oi(CE_25700=100.0, PE_25700=100.0), _oi(CE_25700=104.9, PE_25700=108.9), 25718)
    assert r["verdict"] == "IN TRADE"


def test_call_pressure_outweighing_puts_still_exits():
    e = _engine_in_trade(25600)
    r = _thesis(e, _oi(CE_25600=100.0, PE_25600=100.0), _oi(CE_25600=106.0, PE_25600=101.0), 25640)
    assert r["verdict"] == "WAIT" and "writers flipped" in r["closed"]["exit_reason"]


def test_puts_unwinding_alone_still_exits():
    e = _engine_in_trade(25600)
    r = _thesis(e, _oi(CE_25600=100.0, PE_25600=100.0), _oi(CE_25600=100.0, PE_25600=96.0), 25640)
    assert r["verdict"] == "WAIT"


def test_pe_trade_mirror():
    e = _engine_in_trade(25700, bull=False)
    e.active["entry_regime"] = "Range"
    r = _thesis(e, _oi(CE_25700=100.0, PE_25700=100.0), _oi(CE_25700=109.0, PE_25700=104.0), 25680)
    assert r["verdict"] == "IN TRADE"
    e = _engine_in_trade(25700, bull=False)
    r = _thesis(e, _oi(CE_25700=100.0, PE_25700=100.0), _oi(CE_25700=100.0, PE_25700=105.0), 25680)
    assert r["verdict"] == "WAIT"


def _tape(spots, start=T0):
    e = Engine()
    for i, s in enumerate(spots):
        e.tape.append((start + dt.timedelta(minutes=i), s, pd.Series(dtype=float)))
    return e, start + dt.timedelta(minutes=len(spots) - 1)


def test_slow_uptrend_gives_trend_up():
    # 61 minutes climbing ~50 pts with small dips: higher lows
    spots = [25740 + 0.85 * i + (-4 if i % 7 == 0 else 0) for i in range(61)]
    e, at = _tape(spots)
    c = e._trend(at, spots[-1], 50.0, "Uptrend", 0.95, 25750, 25800, put_S=3.0, call_R=-6.9)
    assert c and c[0] == "Trend up" and c[2] is None          # covering at 25,800: target past the wall
    assert c[1] < spots[-1] and c[3] == 25750
    c = e._trend(at, spots[-1], 50.0, "Uptrend", 0.95, 25750, 25800, put_S=3.0, call_R=0.5)
    assert c and c[2] == 25800                                 # wall respected while its writers hold


def test_no_trend_when_writers_defend_or_range():
    spots = [25740 + 0.85 * i for i in range(61)]
    e, at = _tape(spots)
    assert e._trend(at, spots[-1], 50.0, "Uptrend", 0.95, 25750, 25800, put_S=3.0, call_R=4.0) is None
    assert e._trend(at, spots[-1], 50.0, "Uptrend", 0.95, 25750, 25800, put_S=-3.0, call_R=0.0) is None
    assert e._trend(at, spots[-1], 50.0, "Range", 0.95, 25750, 25800, put_S=3.0, call_R=0.0) is None
    assert e._trend(at, spots[-1], 50.0, "Uptrend", 0.5, 25750, 25800, put_S=3.0, call_R=0.0) is None


def test_flat_or_short_history_is_not_a_trend():
    e, at = _tape([25750 + (i % 3) for i in range(61)])
    assert e._trend(at, 25751, 50.0, "Uptrend", 0.95, 25700, 25800, 3.0, 0.0) is None
    e, at = _tape([25740 + i for i in range(20)])
    assert e._trend(at, 25759, 50.0, "Uptrend", 0.95, 25700, 25800, 3.0, 0.0) is None


def test_downtrend_mirror():
    spots = [25800 - 0.85 * i + (4 if i % 7 == 0 else 0) for i in range(61)]
    e, at = _tape(spots)
    c = e._trend(at, spots[-1], 50.0, "Downtrend", 0.05, 25700, 25800, put_S=-5.0, call_R=3.0)
    assert c and c[0] == "Trend down" and c[2] is None and c[1] > spots[-1]


def test_entry_cutoff_moved_but_square_off_kept():
    assert LAST_ENTRY == dt.time(15, 10) and SQUARE_OFF == dt.time(15, 20)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
