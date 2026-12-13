"""Final call: one option to buy and one to sell (write), with the strike, from the scanner's signals.

Rules, in order:
1. Direction comes from the options-flow bias. Bullish: buy a call, write a put. Bearish: buy a put, write a call.
   Neutral (|bias| < 0.1): no trade.
2. Buy candidates are contracts on that side where buyers are in control. Write candidates are contracts on the
   other side where sellers are in control.
3. A candidate is rejected if it is late or badly priced:
   - flagged Extended (big move that is stalling, or that came from exits)
   - momentum Fading or Reversing in the recent window
   - for a buy, premium Rich (IV well above the previous close); for a write, premium Cheap
4. The rest are scored: activity (hot score), strength of the signal (pressure), fresh positions (long buildup
   for buys, short buildup for writes), recent momentum confirming, and closeness to ATM (liquidity).
   The highest score is the pick. If nothing survives, the answer is WAIT, with the reason.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

NEUTRAL_BIAS = 0.10
STRONG_BIAS = 0.35
STRONG_PRESSURE = 0.50


def _block_reason(row, action: str) -> str | None:
    if row.get("extended"):
        return "extended: " + str(row.get("extended_reason", ""))
    if row.get("momentum") in ("Fading", "Reversing"):
        return f"momentum {row['momentum'].lower()} in the recent window"
    prem = row.get("premium")
    if action == "BUY" and prem == "Rich":
        return "premium is rich (IV well above previous close)"
    if action == "SELL" and prem == "Cheap":
        return "premium is cheap (IV well below previous close), poor for writing"
    return None


def _pick(df: pd.DataFrame, typ: str, action: str, atm: float) -> dict:
    want = "BUYERS IN CONTROL" if action == "BUY" else "SELLERS IN CONTROL"
    fresh = "Long Buildup" if action == "BUY" else "Short Buildup"
    cand = df[(df["type"] == typ) & (df["signal"] == want)].copy()
    if cand.empty:
        side = "buyers" if action == "BUY" else "sellers"
        return {"row": None, "reason": f"no {typ} strike has {side} in control", "blocked": []}

    strikes = np.sort(df["strike"].unique())
    step = float(np.median(np.diff(strikes))) if len(strikes) > 1 else 50.0
    cand["_block"] = [_block_reason(r, action) for _, r in cand.iterrows()]
    is_blocked = cand["_block"].map(lambda v: isinstance(v, str))
    blocked = list(zip(cand.loc[is_blocked, "contract"], cand.loc[is_blocked, "_block"]))
    ok = cand[~is_blocked].copy()
    if ok.empty:
        return {"row": None, "reason": "every candidate is late or badly priced", "blocked": blocked}

    dist = (ok["strike"] - atm).abs() / step
    ok["_score"] = (0.35 * ok["hot_score"] / 100
                    + 0.30 * ok["pressure"].abs()
                    + 0.15 * np.where(ok["buildup"] == fresh, 1.0, 0.3)
                    + 0.10 * np.where(ok.get("momentum", "—") == "Building", 1.0, 0.0)
                    + 0.10 * np.clip(1 - dist / 7, 0, 1))
    row = ok.sort_values("_score", ascending=False).iloc[0]
    return {"row": row, "reason": None, "blocked": blocked, "alternatives": len(ok) - 1}


def _checks(row, action: str, bias_label: str, info: dict) -> list[tuple[bool | None, str]]:
    """(passed, text) rows for the UI. None = not available."""
    fresh = "Long Buildup" if action == "BUY" else "Short Buildup"
    who = "buyers" if action == "BUY" else "sellers"
    out = [(True, f"Flow bias {bias_label.lower()}"),
           (True, f"{who.capitalize()} in control (pressure {row['pressure']:+.2f}, 🔥 {row['hot_score']:.0f})")]
    out.append((row["buildup"] == fresh,
                f"{row['buildup']}" + (" (fresh positions)" if row["buildup"] == fresh else " (exits, weaker)")))
    if info.get("recent") and row.get("momentum") not in (None, "—"):
        out.append((row["momentum"] == "Building",
                    f"Last {info['window']} min: {row['momentum'].lower()} ({row['recent_pchg']:+.1f}%)"))
    else:
        out.append((None, "Recent momentum: needs live data"))
    prem = row.get("premium", "—")
    if prem in ("Rich", "Cheap", "Normal"):
        out.append((True, f"Premium {prem.lower()} (IV {row['iv']:.1f}%, {row['iv_chg']:+.1f}% vs prev close)"))
    else:
        out.append((None, "Premium: IV not reliable for this strike"))
    out.append((True, "Not extended"))
    return out


def _confidence(row, action: str, bias: float, info: dict) -> str:
    fresh = "Long Buildup" if action == "BUY" else "Short Buildup"
    points = 0
    points += abs(bias) >= STRONG_BIAS
    points += abs(row["pressure"]) >= STRONG_PRESSURE
    points += row["buildup"] == fresh
    points += bool(info.get("recent")) and row.get("momentum") == "Building"
    return "High" if points >= 3 else "Medium" if points == 2 else "Low"


def final_call(df: pd.DataFrame, bias: float, bias_label: str, summary: dict, info: dict,
               spot: float | None = None) -> dict:
    """Return {"direction", "buy": {...}, "sell": {...}} for the UI."""
    atm = float(df["atm"].iloc[0])
    if abs(bias) < NEUTRAL_BIAS:
        msg = "Flow bias is neutral: calls and puts are balanced. No directional trade."
        return {"direction": "NEUTRAL",
                "buy": {"verdict": "NO TRADE", "reason": msg},
                "sell": {"verdict": "NO TRADE", "reason": msg}}

    bullish = bias > 0
    buy_typ, sell_typ = ("CE", "PE") if bullish else ("PE", "CE")
    # Spot level that would prove the view wrong: below support if bullish, above resistance if bearish.
    inval = (f"Nifty below {summary['support']:,.0f} (support, max put OI)" if bullish else
             f"Nifty above {summary['resistance']:,.0f} (resistance, max call OI)")

    level = summary["support"] if bullish else summary["resistance"]
    broken = bool(spot) and (spot < level if bullish else spot > level)

    result = {"direction": "BULLISH" if bullish else "BEARISH"}
    for action, typ in (("BUY", buy_typ), ("SELL", sell_typ)):
        p = _pick(df, typ, action, atm)
        key = action.lower()
        if p["row"] is None:
            result[key] = {"verdict": "WAIT", "reason": p["reason"], "blocked": p["blocked"]}
            continue
        r = p["row"]
        checks = _checks(r, action, bias_label, info)
        conf = _confidence(r, action, bias, info)
        if broken:
            checks.append((False, f"Nifty {spot:,.0f} is already past {level:,.0f}: the level that breaks this view"))
            conf = "Low"
        result[key] = {
            "verdict": action,
            "contract": r["contract"], "strike": float(r["strike"]), "type": typ, "ltp": float(r["ltp"]),
            "confidence": conf,
            "checks": checks,
            "blocked": p["blocked"], "invalidation": inval,
        }
    return result
