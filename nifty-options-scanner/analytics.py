"""Scoring logic: which options are hot, and who is in control (buyers or sellers)."""
from __future__ import annotations

import numpy as np
import pandas as pd

STRIKE_STEP = 50  # Nifty strike interval


def _pct_rank(s: pd.Series) -> pd.Series:
    return s.rank(pct=True).fillna(0)


def buildup(pchg: float, oi_chg: float) -> str:
    """Classic price-vs-OI interpretation."""
    if oi_chg > 0 and pchg > 0:
        return "Long Buildup"      # fresh buying
    if oi_chg > 0 and pchg < 0:
        return "Short Buildup"     # fresh selling / writing
    if oi_chg < 0 and pchg > 0:
        return "Short Covering"    # sellers buying back
    if oi_chg < 0 and pchg < 0:
        return "Long Unwinding"    # buyers exiting (selling)
    return "Neutral"


BUILDUP_SIDE = {
    "Long Buildup": "BUY",
    "Short Covering": "BUY",
    "Short Buildup": "SELL",
    "Long Unwinding": "SELL",
    "Neutral": "—",
}


def analyze(df: pd.DataFrame, spot: float, strikes_each_side: int = 15,
            min_volume: int = 0, itm_only: bool = False) -> pd.DataFrame:
    """Add derived columns and return the rows near ATM, sorted by hotness."""
    if df.empty:
        return df
    df = df.copy()
    num = ["ltp", "chg", "pchg", "volume", "oi", "oi_chg", "iv",
           "buy_qty", "sell_qty", "bid_qty", "ask_qty", "strike"]
    df[num] = df[num].apply(pd.to_numeric, errors="coerce")
    df[["volume", "oi", "oi_chg", "buy_qty", "sell_qty", "bid_qty", "ask_qty"]] = \
        df[["volume", "oi", "oi_chg", "buy_qty", "sell_qty", "bid_qty", "ask_qty"]].fillna(0)

    atm = round(spot / STRIKE_STEP) * STRIKE_STEP if spot else df["strike"].median()
    df["atm"] = atm
    df["dist"] = ((df["strike"] - atm) / STRIKE_STEP).round().astype(int)
    df = df[df["dist"].abs() <= strikes_each_side]
    if itm_only:  # in-the-money only, ATM excluded: calls below ATM, puts above ATM
        df = df[((df["type"] == "CE") & (df["dist"] < 0)) | ((df["type"] == "PE") & (df["dist"] > 0))]
    df = df[df["volume"] >= min_volume]
    df = df[df["ltp"] > 0]
    if df.empty:
        return df

    df["moneyness"] = np.where(
        df["dist"] == 0, "ATM",
        np.where((df["type"] == "CE") == (df["strike"] < atm), "ITM", "OTM"))

    # --- Order-book pressure: pending buy vs sell quantity -------------------
    tot = (df["buy_qty"] + df["sell_qty"]).replace(0, np.nan)
    df["book_imbalance"] = ((df["buy_qty"] - df["sell_qty"]) / tot).fillna(0)  # -1..+1
    df["buy_sell_ratio"] = (df["buy_qty"] / df["sell_qty"].replace(0, np.nan)).round(2)

    # --- Positioning from price + OI -----------------------------------------
    df["buildup"] = [buildup(p, o) for p, o in zip(df["pchg"], df["oi_chg"])]
    oi_side = df["buildup"].map(BUILDUP_SIDE).map({"BUY": 1, "SELL": -1}).fillna(0)

    # Size of the OI move relative to this chain, so a big fresh buildup counts more
    oi_strength = _pct_rank(df["oi_chg"].abs())

    # Combined signal in -1..+1: 60% from positioning (who opened/closed contracts
    # today), 40% from the live order book (who is waiting to trade right now).
    df["pressure"] = (0.6 * oi_side * (0.5 + 0.5 * oi_strength)
                      + 0.4 * df["book_imbalance"]).round(3)
    df["signal"] = np.select(
        [df["pressure"] >= 0.25, df["pressure"] <= -0.25],
        ["BUYERS IN CONTROL", "SELLERS IN CONTROL"], "MIXED")

    # --- Hotness: how much attention the contract is getting ------------------
    turnover = df["volume"] / df["oi"].replace(0, np.nan)
    df["vol_oi"] = turnover.round(2)
    df["hot_score"] = (100 * (
        0.40 * _pct_rank(df["volume"])
        + 0.25 * _pct_rank(df["oi_chg"].abs())
        + 0.15 * _pct_rank(df["pchg"].abs())
        + 0.10 * _pct_rank(turnover.fillna(0))
        + 0.10 * _pct_rank(df["buy_qty"] + df["sell_qty"])
    )).round(1)

    df["contract"] = "NIFTY " + df["strike"].astype(int).astype(str) + " " + df["type"]
    return df.sort_values("hot_score", ascending=False).reset_index(drop=True)


WALL_RANGE = 300      # support / resistance: look for an OI wall within this many points of spot first
WALL_SHARE = 0.5      # ...and use it if it holds at least this share of the side's biggest OI


def _wall(side: pd.DataFrame, spot: float, ref: float) -> float | None:
    """Nearest significant OI wall: the strike closest to spot, within WALL_RANGE, whose OI is at least
    WALL_SHARE of `ref` (the biggest OI of that option type anywhere in the chain, so a wall that has just
    been broken still sets the bar); otherwise the biggest OI strike at any distance."""
    if side.empty or not side["oi"].max() > 0:
        return None
    dist = (side["strike"] - spot).abs()
    strong = side[(dist <= WALL_RANGE) & (side["oi"] >= WALL_SHARE * max(ref, side["oi"].max()))]
    if len(strong):
        return float(strong.loc[(strong["strike"] - spot).abs().idxmin(), "strike"])
    return float(side.loc[side["oi"].idxmax(), "strike"])


def oi_walls(df: pd.DataFrame, spot: float) -> dict:
    """Resistance R (call OI above spot), support S (put OI below spot), and the next walls beyond them."""
    ce = df[(df["type"] == "CE") & (df["strike"] > spot)]
    pe = df[(df["type"] == "PE") & (df["strike"] < spot)]
    r = _wall(ce, spot, df.loc[df["type"] == "CE", "oi"].max())
    s = _wall(pe, spot, df.loc[df["type"] == "PE", "oi"].max())
    r2 = ce[ce["strike"] > r] if r else ce.iloc[0:0]
    s2 = pe[pe["strike"] < s] if s else pe.iloc[0:0]
    return {"R": r, "S": s,
            "R2": float(r2.loc[r2["oi"].idxmax(), "strike"]) if len(r2) and r2["oi"].max() > 0 else None,
            "S2": float(s2.loc[s2["oi"].idxmax(), "strike"]) if len(s2) and s2["oi"].max() > 0 else None,
            "R_oi": float(ce["oi"].max()) if len(ce) else 0, "S_oi": float(pe["oi"].max()) if len(pe) else 0}


def summary(df: pd.DataFrame, spot: float | None = None) -> dict:
    """Chain-wide numbers for the header. Support and resistance use the same rule as the Final call engine
    (oi_walls: the nearest significant OI wall below / above spot)."""
    ce, pe = df[df["type"] == "CE"], df[df["type"] == "PE"]
    pcr_oi = pe["oi"].sum() / ce["oi"].sum() if ce["oi"].sum() else np.nan
    pcr_vol = pe["volume"].sum() / ce["volume"].sum() if ce["volume"].sum() else np.nan
    if spot:
        w = oi_walls(df, spot)
        max_pain_ce, max_pain_pe = w["R"], w["S"]
    else:
        max_pain_ce = ce.loc[ce["oi"].idxmax(), "strike"] if not ce.empty else None
        max_pain_pe = pe.loc[pe["oi"].idxmax(), "strike"] if not pe.empty else None
    return {
        "pcr_oi": pcr_oi, "pcr_vol": pcr_vol,
        "resistance": max_pain_ce, "support": max_pain_pe,
        "ce_oi_add": ce["oi_chg"].sum(), "pe_oi_add": pe["oi_chg"].sum(),
    }


def top(df: pd.DataFrame, side: str, n: int = 5) -> pd.DataFrame:
    """Top contracts where buyers (side='BUY') or sellers (side='SELL') dominate,
    ranked by pressure weighted by hotness."""
    if side == "BUY":
        sub = df[df["pressure"] > 0]
        key = sub["pressure"] * sub["hot_score"]
    else:
        sub = df[df["pressure"] < 0]
        key = -sub["pressure"] * sub["hot_score"]
    return sub.assign(_k=key).sort_values("_k", ascending=False).drop(columns="_k").head(n)


def market_bias(df: pd.DataFrame) -> tuple[float, str]:
    """Options-flow bias in -1..+1: buying in calls / selling in puts is bullish.
    Each contract is weighted by its hot score."""
    def net(sub: pd.DataFrame) -> float:
        w = sub["hot_score"].sum()
        return float((sub["pressure"] * sub["hot_score"]).sum() / w) if w else 0.0

    bias = (net(df[df["type"] == "CE"]) - net(df[df["type"] == "PE"])) / 2
    bias = max(-1.0, min(1.0, bias))
    label = ("Strongly bullish" if bias >= 0.35 else "Bullish" if bias >= 0.1 else
             "Strongly bearish" if bias <= -0.35 else "Bearish" if bias <= -0.1 else "Neutral")
    return round(bias, 3), label
