"""Paper-trade the Final call during market hours and report which picks made money.

Every INTERVAL seconds while the market is open:
  - fetch the chain, run the same analysis as the app, and take the Final call
  - BUY side: hold the picked option long. SELL side: hold the picked option short (written).
  - A position is closed at the current LTP when the pick changes or turns WAIT / NO TRADE,
    and at the last LTP when the market closes (15:30 IST).
P&L ignores brokerage, taxes, slippage and the bid/ask spread (entries and exits are at LTP).

Usage:  INDSTOCKS_TOKEN=... python papertrade.py [--interval 60] [--window 15] [--out papertrade]
        python papertrade.py --report papertrade     # summary of a finished run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import time
from pathlib import Path

import pandas as pd

from analytics import analyze, market_bias, summary
from decision import final_call
from sources import DemoSource, IndMoneySource, default_expiry
from regime import LOT, Engine
from surge import SurgeDetector
from timing import IST, History, enrich, market_open
import pickle

STRIKES_EACH_SIDE = 7


def now() -> dt.datetime:
    return dt.datetime.now(IST)


def log(out: Path, name: str, rec: dict):
    with open(out / name, "a") as f:
        f.write(json.dumps(rec, default=str) + "\n")


def step(src, history: History, window: int) -> tuple[dict, pd.DataFrame, dict]:
    raw, meta = src.fetch(default_expiry(src.expiries()))
    full = analyze(raw, meta["spot"], STRIKES_EACH_SIDE)
    df = analyze(raw, meta["spot"], STRIKES_EACH_SIDE, itm_only=True)
    history.add(df)
    df, info = enrich(df, meta, history, window, True)
    bias, label = market_bias(full)
    fc = final_call(df, bias, label, summary(full), info, meta.get("spot"))
    fc["bias"], fc["spot"] = bias, meta.get("spot")
    return fc, full, meta


def price_of(full: pd.DataFrame, contract: str) -> float | None:
    row = full[full["contract"] == contract]
    return float(row["ltp"].iloc[0]) if len(row) and row["ltp"].iloc[0] > 0 else None


def close(out: Path, pos: dict, exit_px: float, reason: str):
    sign = 1 if pos["side"] == "BUY" else -1
    pts = sign * (exit_px - pos["entry"])
    trade = {**pos, "exit": exit_px, "exit_time": now().isoformat(timespec="seconds"),
             "exit_reason": reason, "pnl_pts": round(pts, 2),
             "pnl_pct": round(100 * pts / pos["entry"], 2), "pnl_rs_per_lot": round(pts * LOT, 2)}
    log(out, "trades.jsonl", trade)
    print(f"  CLOSE {pos['side']} {pos['contract']} {pos['entry']}→{exit_px}  {pts:+.2f} pts ({reason})")


def run(args):
    out = Path(args.out); out.mkdir(exist_ok=True)
    src = DemoSource() if args.demo else IndMoneySource(os.environ["INDSTOCKS_TOKEN"])
    history = History()
    state = out / "open_positions.json"  # lets a restarted run carry on with the same positions
    pos = json.loads(state.read_text()) if state.exists() else {"BUY": None, "SELL": None}
    if any(pos.values()):
        print("Resumed open positions:", {k: v["contract"] for k, v in pos.items() if v})
    last_full = None
    print(f"Paper trading, interval {args.interval}s, logging to {out}/")
    while True:
        t = now()
        if not args.demo and not market_open(t):
            if t.time() > dt.time(15, 30) or t.weekday() >= 5:
                break
            time.sleep(30)
            continue
        try:
            fc, full, meta = step(src, history, args.window)
        except Exception as e:  # noqa: BLE001  keep running through API hiccups
            print(f"{t:%H:%M:%S} fetch error: {e}")
            time.sleep(args.interval)
            continue
        last_full = full
        log(out, "calls.jsonl", {"time": t.isoformat(timespec="seconds"), "spot": fc["spot"],
                                 "bias": fc["bias"], "direction": fc["direction"],
                                 **{f"{k}_{f}": fc[k].get(f) for k in ("buy", "sell")
                                    for f in ("verdict", "contract", "ltp", "confidence")}})
        print(f"{t:%H:%M:%S} spot {fc['spot']} {fc['direction']}  buy={fc['buy'].get('contract', fc['buy']['verdict'])}"
              f"  sell={fc['sell'].get('contract', fc['sell']['verdict'])}")
        for side, key in (("BUY", "buy"), ("SELL", "sell")):
            pick, cur = fc[key], pos[side]
            new = pick.get("contract") if pick["verdict"] == side else None
            if cur and cur["contract"] != new:
                px = price_of(full, cur["contract"])
                if px:
                    close(out, cur, px, "pick changed" if new else pick["verdict"].lower())
                    pos[side] = cur = None
            if new and not cur:
                pos[side] = {"side": side, "contract": new, "entry": pick["ltp"], "confidence": pick["confidence"],
                             "entry_time": t.isoformat(timespec="seconds"), "spot_at_entry": fc["spot"],
                             "direction": fc["direction"]}
                print(f"  OPEN  {side} {new} @ {pick['ltp']} ({pick['confidence']})")
        state.write_text(json.dumps(pos))
        if args.demo and args.cycles and len(open(out / "calls.jsonl").readlines()) >= args.cycles:
            break
        time.sleep(args.interval)
    for side, cur in pos.items():
        if cur and last_full is not None:
            px = price_of(last_full, cur["contract"])
            if px:
                close(out, cur, px, "market close")
                pos[side] = None
    state.write_text(json.dumps(pos))
    report(out)


def _log_close(out: Path, a: dict):
    pts = a["exit_ltp"] - a["entry_ltp"]
    log(out, "trades.jsonl", {"side": "BUY", "contract": a["contract"], "confidence": a["setup"],
                              "entry_time": a["entry_time"], "entry": a["entry_ltp"], "exit": a["exit_ltp"],
                              "exit_time": a["exit_time"], "exit_reason": a["exit_reason"],
                              "entry_spot": a["entry_spot"], "exit_spot": a["exit_spot"],
                              "pnl_pts": round(pts, 2), "pnl_pct": round(100 * pts / a["entry_ltp"], 2),
                              "pnl_rs_per_lot": round(pts * LOT, 2)})
    print(f"  CLOSE {a['contract']} {a['entry_ltp']}→{a['exit_ltp']} {pts:+.2f} pts ({a['exit_reason']})", flush=True)


def _opt_levels(c: dict) -> str:
    return (f"; option target {c['target_ltp']:.2f} / stop {c['stop_ltp']:.2f}, delta {c['delta']:.2f}"
            if "stop_ltp" in c else "")


def run_regime(args):
    """Paper-trade the confirmation engine: buy the first ITM option on each confirmed call, exit on its stop/target."""
    out = Path(args.out); out.mkdir(exist_ok=True)
    src = DemoSource() if args.demo else IndMoneySource(os.environ["INDSTOCKS_TOKEN"])
    state = out / "engine.pkl"  # a restarted run keeps its tape, setup count and open call
    eng = pickle.loads(state.read_bytes()) if state.exists() else Engine()
    seen = len(eng.closed)
    det = SurgeDetector() if args.fast else None
    last_slow = None
    print(f"Regime engine paper trading, interval {args.interval}s"
          + (f", surge watch every {args.fast}s" if args.fast else "") + f", logging to {out}/")
    while True:
        t = now()
        if not args.demo and not market_open(t):
            if t.time() > dt.time(15, 30) or t.weekday() >= 5:
                break
            time.sleep(30)
            continue
        try:
            raw, meta = src.fetch(default_expiry(src.expiries()))
            chain = analyze(raw, meta["spot"], 20)
            meta["flow_bias"] = market_bias(analyze(raw, meta["spot"], STRIKES_EACH_SIDE, itm_only=True))[1]
            slow_due = last_slow is None or (t - last_slow).total_seconds() >= args.interval - 1
            if det:
                sr = det.update(chain, meta, t)
                eng.manage(chain, meta, t)
                if sr.get("block"):
                    eng.set_block(sr["block"])
                    print(f"{t:%H:%M:%S} SURGE TRAP {sr['events'][-1]['text']}", flush=True)
                if sr["status"] == "ARMED" and sr["events"] and sr["events"][-1]["time"] == t:
                    print(f"{t:%H:%M:%S} SURGE ARMED {sr['events'][-1]['text']}", flush=True)
                if sr.get("action") and eng.open_fast(sr["action"], chain, t, meta["flow_bias"]):
                    c = eng.active
                    print(f"{t:%H:%M:%S} SURGE {sr['events'][-1]['kind']}: {sr['events'][-1]['text']}\n"
                          f"  OPEN  BUY {c['contract']} @ {c['entry_ltp']} ({c['setup']}, stop {c['stop']:.0f}, "
                          f"target {c['target'] or 0:.0f}{_opt_levels(c)})", flush=True)
            if not slow_due:
                r = None
            else:
                last_slow = t
                r = eng.update(chain, meta, t)
        except Exception as e:  # noqa: BLE001
            print(f"{t:%H:%M:%S} error: {e}")
            time.sleep(args.fast or args.interval)
            continue
        if r is None:  # fast tick only: record closes, then wait
            for a in eng.closed[seen:]:
                _log_close(out, a)
            seen = len(eng.closed)
            state.write_bytes(pickle.dumps(eng))
            time.sleep(args.fast)
            continue
        stages = " | ".join(f"{n}: {txt}" for ok, n, txt in r["stages"])
        c = r.get("call") or {}
        print(f"{t:%H:%M:%S} spot {r['spot']:.2f} {r['verdict']} {c.get('contract', '')} {stages}", flush=True)
        log(out, "calls.jsonl", {"time": t.isoformat(timespec="seconds"), "spot": r["spot"], "verdict": r["verdict"],
                                 "contract": c.get("contract"), "stages": r["stages"]})
        if r["verdict"] == "NEW CALL":
            print(f"  OPEN  BUY {c['contract']} @ {c['entry_ltp']} ({c['setup']}, stop {c['stop']:.0f}, "
                  f"target {c['target'] or 0:.0f}{_opt_levels(c)})")
        for a in eng.closed[seen:]:
            _log_close(out, a)
        seen = len(eng.closed)
        state.write_bytes(pickle.dumps(eng))
        if args.demo and args.cycles and len(open(out / "calls.jsonl").readlines()) >= args.cycles:
            break
        time.sleep(args.fast or args.interval)
    report(out)


def report(out: Path):
    out = Path(out)
    f = out / "trades.jsonl"
    if not f.exists():
        print("No trades recorded."); return
    t = pd.read_json(f, lines=True)
    print(f"\n=== {len(t)} trades ===")
    print(t[["side", "contract", "confidence", "entry_time", "entry", "exit", "exit_reason",
             "pnl_pts", "pnl_pct", "pnl_rs_per_lot"]].to_string(index=False))
    for name, g in [("All", t)] + list(t.groupby("side")) + list(t.groupby("confidence")):
        wins = (g["pnl_pts"] > 0).sum()
        print(f"{name:>7}: {len(g)} trades, {wins} profitable ({100 * wins / len(g):.0f}%), "
              f"net ₹{g['pnl_rs_per_lot'].sum():,.0f} per lot")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--window", type=int, default=15)
    ap.add_argument("--out", default="papertrade")
    ap.add_argument("--demo", action="store_true", help="demo data, ignores market hours (for testing)")
    ap.add_argument("--cycles", type=int, default=0, help="with --demo: stop after N cycles")
    ap.add_argument("--report", metavar="DIR", help="only print the report for a finished run")
    ap.add_argument("--fast", type=int, default=0, metavar="SEC",
                    help="with --engine regime: also run the surge watch every SEC seconds (e.g. 10)")
    ap.add_argument("--engine", choices=["score", "regime"], default="score",
                    help="score: the per-minute Final call; regime: the confirmation engine")
    a = ap.parse_args()
    report(a.report) if a.report else (run_regime(a) if a.engine == "regime" else run(a))
