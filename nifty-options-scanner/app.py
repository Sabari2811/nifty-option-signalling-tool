"""Nifty Options Hot-Scanner — run with:  streamlit run app.py

Layout is tuned for desktop screens (1366 px and wider)."""
from __future__ import annotations

import datetime as dt
import os
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from analytics import analyze, market_bias, summary, top
from datetime import timedelta as _td
from surge import POLL_SEC, SurgeDetector
from regime import CONFIRM_MIN, LOT, PREMIUM_STOP_PCT, TIME_STOP_MIN, Engine, against_flow
import pickle
import threading
from pathlib import Path
from sources import default_expiry, DemoSource, IndMoneySource, KiteSource, NSESource
from timing import IST, History, enrich, market_open

st.set_page_config(page_title="Nifty Options Hot-Scanner", page_icon="🔥", layout="wide",
                   initial_sidebar_state="expanded")

# ----------------------------------------------------------------------------- design tokens
STRIKES_EACH_SIDE = 7  # ITM strikes per side: 7 ITM calls (below ATM) + 7 ITM puts (above ATM); no ATM, no OTM
GREEN, RED, ORANGE, MUTED = "#22c55e", "#ef4444", "#f97316", "#8b949e"
SURFACE, BORDER = "#161b22", "#30363d"
SIGNAL_COLORS = {"BUYERS IN CONTROL": GREEN, "SELLERS IN CONTROL": RED, "MIXED": MUTED}
SIGNAL_SHORT = {"BUYERS IN CONTROL": "▲ BUYERS", "SELLERS IN CONTROL": "▼ SELLERS", "MIXED": "• MIXED"}

st.markdown(f"""
<style>
  .block-container {{ padding-top: 2.8rem; padding-bottom: 1rem; max-width: 1800px; }}
  [data-testid="stSidebar"] {{ min-width: 270px; max-width: 270px; }}
  [data-testid="stSidebar"] .block-container {{ padding-top: 1rem; }}
  h1, h2, h3 {{ letter-spacing: -0.01em; }}
  .topbar {{ display:flex; align-items:center; gap:14px; flex-wrap:wrap; margin-bottom:4px; }}
  .topbar .title {{ font-size:1.65rem; font-weight:800; }}
  .badge {{ padding:3px 10px; border-radius:999px; font-size:0.78rem; font-weight:700;
            border:1px solid {BORDER}; background:{SURFACE}; }}
  .kpi {{ background:{SURFACE}; border:1px solid {BORDER}; border-radius:10px; padding:10px 14px; min-height:92px; }}
  .kpi .lbl {{ color:{MUTED}; font-size:0.74rem; text-transform:uppercase; letter-spacing:0.04em; }}
  .kpi .val {{ font-size:1.45rem; font-weight:700; line-height:1.3; }}
  .kpi .sub {{ color:{MUTED}; font-size:0.78rem; }}
  .card {{ background:{SURFACE}; border:1px solid {BORDER}; border-radius:12px; padding:14px 16px;
           border-top:3px solid var(--accent); height:100%; }}
  .card .tag {{ color:{MUTED}; font-size:0.74rem; text-transform:uppercase; letter-spacing:0.05em; }}
  .card .name {{ font-size:1.5rem; font-weight:800; margin:2px 0 6px; }}
  .card .row {{ display:flex; justify-content:space-between; font-size:0.88rem; padding:2px 0;
                border-bottom:1px dashed {BORDER}; }}
  .card .row:last-of-type {{ border-bottom:none; }}
  .card .row span:first-child {{ color:{MUTED}; }}
  .card .sig {{ margin-top:8px; font-weight:800; font-size:0.92rem; }}
  .card .ext {{ margin-top:6px; color:{ORANGE}; font-size:0.82rem; font-weight:600; }}
  .final {{ background:{SURFACE}; border:1px solid {BORDER}; border-left:5px solid var(--accent);
            border-radius:12px; padding:14px 18px; height:100%; }}
  .final .tag {{ color:{MUTED}; font-size:0.74rem; text-transform:uppercase; letter-spacing:0.05em; }}
  .final .verdict {{ font-size:1.9rem; font-weight:900; color:var(--accent); margin:2px 0; }}
  .final .price {{ font-size:0.95rem; margin-bottom:6px; }}
  .final .conf {{ display:inline-block; padding:2px 10px; border-radius:999px; font-size:0.75rem;
                  font-weight:800; border:1px solid var(--accent); color:var(--accent); margin-left:8px;
                  vertical-align:middle; }}
  .final ul {{ list-style:none; padding:0; margin:6px 0 4px; font-size:0.86rem; }}
  .final li {{ padding:1px 0; }}
  .final .inval {{ color:{MUTED}; font-size:0.82rem; margin-top:4px; }}
  .final .skip {{ color:{MUTED}; font-size:0.78rem; margin-top:4px; }}
  .stage {{ background:{SURFACE}; border:1px solid {BORDER}; border-top:3px solid var(--accent);
            border-radius:10px; padding:8px 12px; min-height:96px; }}
  .stage .tag {{ font-size:0.74rem; text-transform:uppercase; letter-spacing:0.05em; color:{MUTED}; font-weight:700; }}
  .stage .txt {{ font-size:0.84rem; margin-top:4px; }}
  .section {{ font-size:1.05rem; font-weight:700; margin:14px 0 6px; }}
  .hint {{ color:{MUTED}; font-size:0.8rem; margin:-4px 0 6px; }}
  .biasbar {{ height:8px; border-radius:6px; background:linear-gradient(90deg,{RED},#444 50%,{GREEN});
              position:relative; margin-top:8px; }}
  .biasbar .dot {{ position:absolute; top:-4px; width:16px; height:16px; border-radius:50%;
                   background:#fff; border:3px solid {ORANGE}; transform:translateX(-50%); }}
</style>
""", unsafe_allow_html=True)

# ----------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.markdown("### ⚙️ Data source")
    src_name = st.radio("Source", ["INDmoney (broker API)", "NSE (public option chain)",
                                   "Zerodha Kite (broker API)", "Demo data"],
                        label_visibility="collapsed")
    api_key = access_token = ""
    if src_name.startswith("Zerodha"):
        api_key = st.text_input("Kite API key", value=os.getenv("KITE_API_KEY", ""))
        access_token = st.text_input("Access token", value=os.getenv("KITE_ACCESS_TOKEN", ""),
                                     type="password")
    if src_name.startswith("INDmoney"):
        access_token = st.text_input("INDstocks access token", value=os.getenv("INDSTOCKS_TOKEN", ""),
                                     type="password", help="Generate at indstocks.com/app/api-trading")

    st.markdown("### 🎚️ Filters")
    st.caption(f"Scanning {STRIKES_EACH_SIDE} in-the-money strikes each for calls and puts "
               f"({2 * STRIKES_EACH_SIDE} contracts, no ATM or OTM). Signals, cards, tables, flow bias and the "
               f"Final call use only these. PCR and support/resistance read the whole chain's OI.")
    min_volume = st.number_input("Min volume (lots)", 0, value=0, step=1000)
    refresh = st.select_slider("Auto-refresh", options=[0, 15, 30, 60, 120, 300], value=60,
                               format_func=lambda s: "Off" if s == 0 else f"{s}s")
    alerts_on = st.toggle("Pop-up alerts", value=True,
                          help="Notify when the hottest contract changes or a new strong signal appears.")
    window = st.select_slider("Recent window", options=[5, 15, 30], value=15,
                              format_func=lambda m: f"{m} min",
                              help="Compare prices with this many minutes ago. Needs auto-refresh on "
                                   "during market hours; history starts when you open the page.")
    st.caption("NSE refreshes its chain about every 3 min; INDmoney and Kite are real-time.")


def get_source():
    """Keep one source object per session so NSE cookies / OI baselines persist."""
    key = (src_name, api_key, access_token)
    if st.session_state.get("src_key") != key:
        if src_name.startswith("NSE"):
            st.session_state.src = NSESource("NIFTY")
        elif src_name.startswith("Zerodha"):
            if not (api_key and access_token):
                return None
            st.session_state.src = KiteSource(api_key, access_token, strikes_each_side=20)
        elif src_name.startswith("INDmoney"):
            if not access_token:
                return None
            st.session_state.src = IndMoneySource(access_token, strikes_each_side=20)
        else:
            st.session_state.src = DemoSource()
        st.session_state.src_key = key
        st.session_state.pop("expiries", None)
        st.session_state.pop("seen_signals", None)
        st.session_state.pop("history", None)
        st.session_state.pop("last_hot", None)
    return st.session_state.src


def market_status() -> tuple[str, str]:
    now = dt.datetime.now(ZoneInfo("Asia/Kolkata"))
    open_ = now.weekday() < 5 and dt.time(9, 15) <= now.time() <= dt.time(15, 30)
    return ("● MARKET OPEN", GREEN) if open_ else ("● MARKET CLOSED", MUTED)


fmt_int = lambda v: "—" if v is None or pd.isna(v) else f"{v:,.0f}"


def kpi(col, label, value, sub="", color=None):
    col.markdown(f"<div class='kpi'><div class='lbl'>{label}</div>"
                 f"<div class='val' style='color:{color or 'inherit'}'>{value}</div>"
                 f"<div class='sub'>{sub or '&nbsp;'}</div></div>", unsafe_allow_html=True)


MOMENTUM_COLORS = {"Building": GREEN, "Fading": ORANGE, "Reversing": RED, "Flat": MUTED}
PREMIUM_COLORS = {"Rich": RED, "Cheap": GREEN, "Normal": MUTED}


def _momentum_txt(row) -> str:
    m = row.get("momentum", "—")
    if m == "—" or pd.isna(row.get("recent_pchg")):
        return "—"
    return f"<span style='color:{MOMENTUM_COLORS.get(m, MUTED)}'>{m} ({row['recent_pchg']:+.1f}%)</span>"


def _iv_txt(row) -> str:
    iv = row.get("iv")
    if iv is None or pd.isna(iv):
        return "—"
    txt = f"{iv:.1f}%"
    if pd.notna(row.get("iv_chg")):
        prem = row["premium"]
        txt += (f" ({row['iv_chg']:+.1f}% vs prev close) · "
                f"<span style='color:{PREMIUM_COLORS.get(prem, MUTED)}'><b>{prem}</b></span>")
    return txt


def card(col, tag, row, accent):
    if row is None:
        col.markdown(f"<div class='card' style='--accent:{accent}'><div class='tag'>{tag}</div>"
                     f"<div class='name'>—</div></div>", unsafe_allow_html=True)
        return
    chg_c = GREEN if row["pchg"] >= 0 else RED
    bs = f"{row['buy_sell_ratio']:.2f}×" if pd.notna(row["buy_sell_ratio"]) else "—"
    col.markdown(
        f"<div class='card' style='--accent:{accent}'>"
        f"<div class='tag'>{tag}</div>"
        f"<div class='name'>{row['contract']}</div>"
        f"<div class='row'><span>LTP</span><span><b>₹{row['ltp']:,.2f}</b> "
        f"<span style='color:{chg_c}'>({row['pchg']:+.1f}%)</span></span></div>"
        f"<div class='row'><span>Volume</span><span>{fmt_int(row['volume'])} lots</span></div>"
        f"<div class='row'><span>OI change</span><span>{row['oi_chg']:+,.0f} lots</span></div>"
        f"<div class='row'><span>Buildup</span><span>{row['buildup']}</span></div>"
        f"<div class='row'><span>Book buy / sell</span><span>{bs}</span></div>"
        f"<div class='row'><span>Last {window} min</span><span>{_momentum_txt(row)}</span></div>"
        f"<div class='row'><span>IV</span><span>{_iv_txt(row)}</span></div>"
        f"<div class='sig' style='color:{SIGNAL_COLORS[row['signal']]}'>"
        f"{row['signal']} &nbsp;·&nbsp; 🔥 {row['hot_score']:.0f}</div>"
        + (f"<div class='ext'>⚠ Extended: {row['extended_reason']}</div>" if row.get("extended") else "")
        + "</div>",
        unsafe_allow_html=True)


STAGE_ICON = {"ok": ("✓", GREEN), "wait": ("…", ORANGE), "fail": ("✗", RED)}


def final_panel(r: dict, live: bool, flow: str | None = None):
    """Final call from the confirmation engine: the five stages, then the call (or what it is waiting for)."""
    call = r.get("call")
    if call:
        bull = call["type"] == "CE"
        accent = GREEN if bull else RED
        head = f"<span style='color:{accent}'>{'BULLISH' if bull else 'BEARISH'} · {call['setup']}</span>"
    else:
        head = f"<span style='color:{MUTED}'>WAIT</span>"
    st.markdown(f"<div class='section'>🎯 Final call · {head}</div>"
                "<div class='hint'>Regime → OI levels → what writers do at the level → price confirms → "
                f"setup holds {CONFIRM_MIN} min. Only then a call, held until a stop or the target hits."
                + ("" if live else " <b>Market closed: the engine needs live data.</b>") + "</div>",
                unsafe_allow_html=True)
    if r["stages"]:
        cols = st.columns(len(r["stages"]), gap="small")
        for col, (status, name, txt) in zip(cols, r["stages"]):
            sym, colr = STAGE_ICON[status]
            col.markdown(f"<div class='stage' style='--accent:{colr}'><div class='tag'>"
                         f"<span style='color:{colr}'>{sym}</span> {name}</div><div class='txt'>{txt}</div></div>",
                         unsafe_allow_html=True)
    if not call:
        waiting = next((f"{n}: {t}" for s_, n, t in r["stages"] if s_ != "ok"), "")
        st.markdown(f"<div class='final' style='--accent:{MUTED}; margin-top:8px'><div class='verdict'>WAIT</div>"
                    f"<div class='price'>No confirmed setup. Waiting for {waiting}</div></div>",
                    unsafe_allow_html=True)
        return
    pnl = call["opt_ltp"] - call["entry_ltp"]
    pc = GREEN if pnl >= 0 else RED
    tgt = f"{call['target']:,.0f}" if call["target"] else "—"
    st.markdown(
        f"<div class='final' style='--accent:{accent}; margin-top:8px'>"
        f"<div class='tag'>{'New call' if r['verdict'] == 'NEW CALL' else 'Active call'} · since "
        f"{call['entry_time']:%H:%M} · Nifty {call['entry_spot']:,.2f} at entry</div>"
        f"<div class='verdict'>BUY {call['contract']}</div>"
        + (f"<div class='price' style='color:{ORANGE}'>⚠ Against the options flow ({flow.lower()}): "
           "the bias filter would not take this call now. It stays open on its own stop, target and time stop."
           "</div>" if against_flow(bull, flow) else "") +
        f"<div class='price'>Entry ₹{call['entry_ltp']:,.2f} · now ₹{call['opt_ltp']:,.2f} "
        f"<span style='color:{pc}'><b>{pnl:+.2f}</b> ({100 * pnl / call['entry_ltp']:+.1f}%)</span></div>"
        + (_delta_lines(call, bull, tgt) if "stop_ltp" in call else
           f"<ul><li>Stop: Nifty {'below' if bull else 'above'} <b>{call['stop']:,.0f}</b></li>"
           f"<li>Target: Nifty at <b>{tgt}</b>"
           + (f" (OI wall {call['wall']:,.0f})"
              if call.get("wall") and call["target"] and abs(call["wall"] - call["target"]) > 1 else "")
           + "</li>"
           f"<li>Premium stop: option at or below <b>₹{call['entry_ltp'] * (1 - PREMIUM_STOP_PCT / 100):,.2f}</b> "
           f"(−{PREMIUM_STOP_PCT}%)</li>") +
        f"<li>Time stop: <b>{call['entry_time'] + _td(minutes=TIME_STOP_MIN):%H:%M}</b> "
        f"({TIME_STOP_MIN} min after entry)</li>"
        "</ul></div>",
        unsafe_allow_html=True)


def _delta_lines(call, bull, tgt) -> str:
    gain = call["target_ltp"] - call["entry_ltp"]
    risk = call.get("risk_ltp") or (call["entry_ltp"] - call["stop_ltp"])
    d = f"Δ {call['delta']:.2f}" + (" (estimated)" if call.get("delta_est") else "")
    wall = (f"; OI wall {call['wall']:,.0f}" if call.get("wall") and abs(call["wall"] - call["target"]) > 1 else "")
    lock = call["stop_ltp"] - call["entry_ltp"]
    if lock >= 0:   # trailing stop has moved up
        stop = (f"<li>Stop: option at <b>₹{call['stop_ltp']:,.2f}</b> "
                f"(<span style='color:{GREEN}'>{'breakeven' if lock < 0.01 else f'trailing, locks +{lock:.2f}'}"
                f"</span>; best ₹{call.get('best_ltp', call['opt_ltp']):,.2f}) · "
                f"Nifty {'below' if bull else 'above'} {call['stop']:,.0f}</li>")
    else:
        stop = (f"<li>Stop: option at <b>₹{call['stop_ltp']:,.2f}</b> (−{-lock:.2f} = {d} × {call['risk_pts']:.0f} pts; "
                f"Nifty {'below' if bull else 'above'} {call['stop']:,.0f}) · reward 1:{gain / risk:.1f} · "
                f"moves to entry at +{0.5 * risk:.2f}</li>")
    return (f"<ul><li>Target: option at <b>₹{call['target_ltp']:,.2f}</b> (+{gain:.2f} = {d} × "
            f"{call['move_pts']:.0f} Nifty pts to {tgt}{wall})</li>" + stop)


def _tgt_cell(t) -> str:
    """Option price (Nifty level) for delta-based trades; the Nifty level for older ones."""
    n = f"N {t['target']:,.0f}" if t.get("target") else "—"
    return f"₹{t['target_ltp']:,.2f} ({n})" if "target_ltp" in t else n


def _stop_cell(t) -> str:
    n = f"N {t['stop']:,.0f}"
    if "stop_ltp" in t:
        return f"₹{t['stop_ltp']:,.2f} ({n})"
    return f"{n} · ₹{t['entry_ltp'] * (1 - PREMIUM_STOP_PCT / 100):,.2f}"


STATE_DIR = Path(__file__).parent / ".state"


@st.cache_resource
def shared_engine(source: str, expiry: str, day: str):
    """One engine per source, expiry and day, shared by every open tab and saved to disk, so trades taken
    today survive page reloads and app restarts."""
    path = STATE_DIR / f"engine-{source.split()[0]}-{expiry}-{day}.pkl"
    try:
        eng = pickle.loads(path.read_bytes())
    except Exception:  # noqa: BLE001  no file yet, or saved by an older version
        eng = Engine()
    return {"engine": eng, "path": path, "lock": threading.Lock(), "surge": SurgeDetector()}


def run_engine(chain: pd.DataFrame, meta: dict) -> tuple[dict, Engine]:
    import datetime as _dt
    box = shared_engine(src_name, meta["expiry"], _dt.date.today().isoformat())
    with box["lock"]:
        r = box["engine"].update(chain, meta)
        STATE_DIR.mkdir(exist_ok=True)
        box["path"].write_bytes(pickle.dumps(box["engine"]))
    return r, box["engine"]


def pnl_panel(eng: Engine):
    """Live P&L: the open trade, today's closed trades, and totals (per lot of LOT units)."""
    st.markdown("<div class='section'>💰 Live P&L · Final call trades today</div>"
                f"<div class='hint'>Buying 1 lot ({LOT} units) at each call's entry price; exits at the "
                "option's price when its stop, target, time stop or 15:20 hits. "
                "No brokerage, taxes or slippage.</div>", unsafe_allow_html=True)
    closed = eng.closed
    a = eng.active
    realised = sum((t["exit_ltp"] - t["entry_ltp"]) * LOT for t in closed)
    open_pnl = (a["opt_ltp"] - a["entry_ltp"]) * LOT if a else 0.0
    wins = sum(t["exit_ltp"] > t["entry_ltp"] for t in closed)
    k = st.columns(5)
    def money(v):
        return f"<span style='color:{GREEN if v >= 0 else RED}'>{'+' if v >= 0 else '−'}₹{abs(v):,.0f}</span>"
    kpi(k[0], "Open trade", money(open_pnl) if a else "—", a["contract"] if a else "no open trade")
    kpi(k[1], "Realised today", money(realised), f"{len(closed)} closed")
    kpi(k[2], "Total today", money(realised + open_pnl), "realised + open")
    kpi(k[3], "Win rate", f"{100 * wins / len(closed):.0f}%" if closed else "—",
        f"{wins} profit · {len(closed) - wins} loss" if closed else "no closed trades")
    best = max(((t["exit_ltp"] - t["entry_ltp"]) * LOT for t in closed), default=None)
    kpi(k[4], "Best trade", money(best) if best is not None else "—")

    rows = []
    for i, t in enumerate(closed + ([a] if a else []), 1):
        is_open = t is a
        exit_px = t["opt_ltp"] if is_open else t["exit_ltp"]
        pts = exit_px - t["entry_ltp"]
        rows.append({
            "#": str(i), "Option": t["contract"].replace("NIFTY ", ""), "Setup": t["setup"],
            "Entry": f"{t['entry_time']:%H:%M} · {t['entry_ltp']:,.2f}",
            "Target": _tgt_cell(t), "Stop": _stop_cell(t),
            "Exit": (f"now · {exit_px:,.2f}" if is_open else f"{t['exit_time']:%H:%M} · {exit_px:,.2f}"),
            "Held": f"{((t.get('exit_time') or eng.tape[-1][0]) - t['entry_time']).total_seconds() / 60:.0f}m",
            "Exit reason": "—" if is_open else t["exit_reason"].replace(" (60 min)", "").replace(" (-30%)", ""),
            "P&L pts": f"{pts:+.2f}", "P&L %": f"{100 * pts / t['entry_ltp']:+.1f}%",
            "₹ / lot": f"{pts * LOT:+,.0f}",
            "Result": ("● OPEN" if is_open else "✔ PROFIT" if pts > 0 else "✘ LOSS"),
        })
    if not rows:
        st.markdown("<div class='hint'>No trades yet today. A trade appears here when the Final call "
                    "confirms a setup.</div>", unsafe_allow_html=True)
        return
    tdf = pd.DataFrame(rows)
    def color(v):
        return (f"color:{GREEN}; font-weight:700" if str(v).startswith(("+", "✔")) else
                f"color:{RED}; font-weight:700" if str(v).startswith(("-", "✘")) else
                f"color:{ORANGE}; font-weight:700" if str(v).startswith("●") else "")
    sty = tdf.style.map(color, subset=["P&L pts", "P&L %", "₹ / lot", "Result"])
    st.dataframe(sty, hide_index=True, width="stretch",
                 column_config={"#": st.column_config.TextColumn(width=30)})


# Compact column set: fits a half-width panel on a 1366 px screen
COMPACT = {"short": "Option", "hot_score": "🔥", "buildup": "Buildup", "ltp": "LTP ₹",
           "pchg": "Chg %", "oi_chg": "OI chg", "buy_sell_ratio": "Buy/Sell", "flag": "⚠"}
WIDE = {"contract": "Contract", "hot_score": "🔥 Hot", "signal": "Signal", "buildup": "Buildup",
        "ltp": "LTP ₹", "pchg": "Chg %", "volume": "Vol (lots)", "oi": "OI (lots)",
        "oi_chg": "OI chg (lots)", "vol_oi": "Vol/OI", "buy_qty": "Book buy (qty)",
        "sell_qty": "Book sell (qty)", "buy_sell_ratio": "Buy/Sell", "moneyness": "Money"}
FMT = {"LTP ₹": "{:,.2f}", "Chg %": "{:+.1f}", "Vol (lots)": "{:,.0f}", "OI (lots)": "{:,.0f}",
       "OI chg (lots)": "{:+,.0f}", "Book buy (qty)": "{:,.0f}", "Book sell (qty)": "{:,.0f}",
       "Buy/Sell": "{:.2f}", "Vol/OI": "{:.1f}", "OI chg": "{:+,.0f}", "🔥": "{:.0f}", "🔥 Hot": "{:.0f}"}


def table(df: pd.DataFrame, cols: dict, height: int | None = None):
    df = df.assign(short=df["strike"].astype(int).astype(str) + " " + df["type"],
                   flag=df["extended"].map({True: "⚠", False: ""}) if "extended" in df else "")
    t = df[list(cols)].rename(columns=cols).copy()
    if "Signal" in t:
        t["Signal"] = t["Signal"].map(SIGNAL_SHORT)
    hot = "🔥" if "🔥" in t else "🔥 Hot"
    sty = (t.style.format({k: v for k, v in FMT.items() if k in t}, na_rep="—")
           .background_gradient(subset=[hot], cmap="Oranges", vmin=20, vmax=100))
    for c in ("Chg %", "OI chg (lots)", "OI chg"):
        if c in t:
            sty = sty.map(lambda v: f"color:{GREEN if v > 0 else RED if v < 0 else MUTED}", subset=[c])
    if "Signal" in t:
        inv = {v: SIGNAL_COLORS[k] for k, v in SIGNAL_SHORT.items()}
        sty = sty.map(lambda v: f"color:{inv.get(v, MUTED)};font-weight:700", subset=["Signal"])
    st.dataframe(sty, hide_index=True, width="stretch",
                 column_config={"Contract": st.column_config.TextColumn(pinned=True),
                                "Option": st.column_config.TextColumn(pinned=True, width=80),
                                "🔥": st.column_config.NumberColumn(width=40),
                                "Buildup": st.column_config.TextColumn(width=110),
                                "⚠": st.column_config.TextColumn(width=30, help="Extended: big move "
                                                                 "today that is losing steam")},
                 **({"height": height} if height else {}))


def option_chain(df: pd.DataFrame, atm: float):
    """Simple chain: ITM calls | ITM puts, each read top-down from ATM to deepest ITM."""
    arrow = {"BUYERS IN CONTROL": "▲", "SELLERS IN CONTROL": "▼"}
    left, right = st.columns(2, gap="medium")
    for col, typ, title, asc in ((left, "CE", "Calls", False), (right, "PE", "Puts", True)):
        d = df[df["type"] == typ].sort_values("strike", ascending=asc)
        t = pd.DataFrame({
            "Strike": d["strike"].map(lambda v: f"{v:,.0f}"),
            "LTP ₹": d["ltp"].map(lambda v: f"{v:,.2f}"),
            "Chg %": d["pchg"].map(lambda v: f"{v:+.1f}"),
            "OI chg": d["oi_chg"].map(lambda v: f"{v:+,.0f}"),
            "Signal": [f"{arrow.get(sg, '•')} {b}" for sg, b in zip(d["signal"], d["buildup"])],
        })
        atm_txt = f"{atm:,.0f}"
        sty = (t.style
               .apply(lambda r: ["background-color:rgba(249,115,22,0.18)" if r["Strike"] == atm_txt else ""]
                      * len(r), axis=1)
               .map(lambda v: "font-weight:800", subset=["Strike"])
               .map(lambda v: f"color:{GREEN if v.startswith('+') else RED if v.startswith('-') else MUTED}",
                    subset=["Chg %", "OI chg"])
               .map(lambda v: f"color:{GREEN if v.startswith('▲') else RED if v.startswith('▼') else MUTED};"
                              "font-weight:700", subset=["Signal"]))
        with col:
            st.markdown(f"<div class='section' style='margin-top:4px'>{title} · ATM → deep ITM</div>",
                        unsafe_allow_html=True)
            st.dataframe(sty, hide_index=True, width="stretch", height=35 * (len(t) + 1) + 3,
                         column_config={c: st.column_config.TextColumn(alignment="right")
                                        for c in ("LTP ₹", "Chg %", "OI chg")})


def timing_table(df: pd.DataFrame, info: dict, live: bool):
    """Is the move still happening, is it stretched, are premiums expensive?"""
    w = info["window"]
    if not live:
        note = (f"Market closed: the last-{w}-min columns need live data. "
                "IV is valued at the last close; the extended flag uses today's buildup.")
    elif not info["recent"]:
        note = (f"Collecting history: {info['history_min']:.0f} of {w} min so far "
                "(keep auto-refresh on). Until then the extended flag uses today's buildup.")
    else:
        note = f"Comparing with prices from {info['age']:.0f} min ago."
    st.markdown(f"<div class='hint'>{note} IV vs prev close: ≥ +15% Rich, ≤ −15% Cheap. "
                "IV is blank when the option is nearly all intrinsic value (under ₹15 time value).</div>",
                unsafe_allow_html=True)

    def f(v, fmt):
        return "" if v is None or pd.isna(v) else fmt.format(v)

    t = pd.DataFrame({
        "Option": df["strike"].astype(int).astype(str) + " " + df["type"],
        "Signal": df["signal"].map(SIGNAL_SHORT),
        "Day chg %": df["pchg"].map(lambda v: f(v, "{:+.1f}")),
        f"Last {w}m %": df["recent_pchg"].map(lambda v: f(v, "{:+.1f}")),
        f"Last {w}m OI": df["recent_oi"].map(lambda v: f(v, "{:+,.0f}")),
        "Momentum": df["momentum"],
        "IV %": df["iv"].map(lambda v: f(v, "{:.1f}")),
        "IV vs prev %": df["iv_chg"].map(lambda v: f(v, "{:+.1f}")),
        "Premium": df["premium"],
        "Extended": df["extended_reason"].map(lambda r: f"⚠ {r}" if r else ""),
    })
    sign = lambda v: f"color:{GREEN if v.startswith('+') else RED if v.startswith('-') else MUTED}"
    inv = {v: SIGNAL_COLORS[k] for k, v in SIGNAL_SHORT.items()}
    sty = (t.style
           .map(sign, subset=["Day chg %", f"Last {w}m %", f"Last {w}m OI"])
           .map(lambda v: f"color:{inv.get(v, MUTED)};font-weight:700", subset=["Signal"])
           .map(lambda v: f"color:{MOMENTUM_COLORS.get(v, MUTED)};font-weight:600", subset=["Momentum"])
           .map(lambda v: f"color:{PREMIUM_COLORS.get(v, MUTED)};font-weight:700", subset=["Premium"])
           .map(lambda v: f"color:{ORANGE}", subset=["Extended"]))
    right = ("Day chg %", f"Last {w}m %", f"Last {w}m OI", "IV %", "IV vs prev %")
    st.dataframe(sty, hide_index=True, width="stretch", height=35 * (len(t) + 1) + 3,
                 column_config={**{c: st.column_config.TextColumn(alignment="right") for c in right},
                                "Option": st.column_config.TextColumn(pinned=True),
                                "Extended": st.column_config.TextColumn(width="large")})


def strike_chart(df: pd.DataFrame, typ: str, title: str, atm: float):
    d = df[df["type"] == typ].sort_values("strike")
    fig = go.Figure()
    fig.add_bar(x=d["strike"], y=d["buy_qty"], name="Pending buy", marker_color=GREEN)
    fig.add_bar(x=d["strike"], y=-d["sell_qty"], name="Pending sell", marker_color=RED)
    fig.add_scatter(x=d["strike"], y=d["oi_chg"], name="OI change (lots)", yaxis="y2",
                    mode="lines+markers", line=dict(color=ORANGE, width=2))
    fig.add_vline(x=atm, line_dash="dot", line_color="#aaa", annotation_text="ATM")
    fig.update_layout(title=title, barmode="relative", height=380, template="plotly_dark",
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      yaxis=dict(title="Order book qty (buy + / sell −)"),
                      yaxis2=dict(title="OI change", overlaying="y", side="right", showgrid=False),
                      legend=dict(orientation="h", y=-0.18), margin=dict(t=40, b=10, l=10, r=10))
    st.plotly_chart(fig, width="stretch")


def send_alerts(df: pd.DataFrame):
    hot = df.iloc[0]["contract"]
    last = st.session_state.get("last_hot")
    if last and last != hot:
        st.toast(f"🔥 New hottest option: **{hot}** (was {last})")
    st.session_state.last_hot = hot

    strong = df[(df["hot_score"] >= 75) & (df["pressure"].abs() >= 0.55)]
    seen = st.session_state.setdefault("seen_signals", None)
    current = {f"{r.contract}|{r.signal}" for r in strong.itertuples()}
    if seen is not None:
        for key in sorted(current - seen)[:3]:
            name, sig = key.split("|")
            st.toast(f"{'🟢' if sig.startswith('BUY') else '🔴'} Strong signal: **{name}** — {sig.lower()}")
    st.session_state.seen_signals = current


# ----------------------------------------------------------------------------- main
status, status_c = market_status()
source = get_source()
head_l, head_r = st.columns([3, 1.2], vertical_alignment="center")
head_l.markdown(
    f"<div class='topbar'><span class='title'>🔥 Nifty Options Hot-Scanner</span>"
    f"<span class='badge' style='color:{status_c}'>{status}</span>"
    f"<span class='badge'>{src_name.split(' (')[0]}</span></div>", unsafe_allow_html=True)

if source is None:
    st.info("Enter your broker API credentials (today's access token) in the sidebar.")
    st.stop()

try:
    expiries = st.session_state.get("expiries") or source.expiries()
    st.session_state.expiries = expiries
except Exception as e:  # noqa: BLE001
    st.error(f"Could not reach {src_name}: {e}")
    if src_name.startswith("NSE"):
        st.info("NSE blocks many cloud/VPN IPs. Run the app on your own computer, "
                "use a broker source, or switch to Demo data.")
    st.stop()

expiry = head_r.selectbox("Expiry", expiries, index=expiries.index(default_expiry(expiries)),
                          label_visibility="collapsed",
                          help="On expiry day the next expiry is selected: the expiring contract loses value fast.")


@st.fragment(run_every=refresh or None)
def dashboard():
    try:
        raw, meta = source.fetch(expiry)
    except Exception as e:  # noqa: BLE001
        st.error(f"Fetch failed: {e}")
        return
    full = analyze(raw, meta["spot"], STRIKES_EACH_SIDE)  # both sides, for market-wide KPIs
    df = analyze(raw, meta["spot"], STRIKES_EACH_SIDE, min_volume, itm_only=True)
    if df.empty:
        st.warning("No contracts match the filters (market may be closed or data is empty).")
        return
    live = market_open()
    history = st.session_state.setdefault("history", History())
    if live:
        history.add(df)
    df, tinfo = enrich(df, meta, history, window, live)
    wide = analyze(raw, meta["spot"], 20)  # every strike fetched: OI walls can sit far from ATM
    s, atm = summary(wide, meta["spot"]), df["atm"].iloc[0]
    bias, bias_label = market_bias(df)  # ITM contracts only
    if alerts_on:
        send_alerts(df)

    st.caption(f"Expiry {meta['expiry']} · data time {meta['timestamp']}"
               + (f" · auto-refresh {refresh}s" if refresh else " · auto-refresh off"))

    result, engine = run_engine(wide, {**meta, "flow_bias": bias_label})
    recent_flow = None
    if live:
        label, when = engine.flow_bias(dt.datetime.now(IST), wide, meta["spot"], bias_label)
        recent_flow = label if when != "since the open" else None

    # --- KPI strip ---------------------------------------------------------
    k = st.columns([1.15, 0.9, 0.9, 0.9, 1, 1, 1.5])
    kpi(k[0], "Nifty spot", f"{meta['spot']:,.2f}" if meta["spot"] else "—")
    kpi(k[1], "ATM strike", fmt_int(atm))
    kpi(k[2], "PCR · OI", f"{s['pcr_oi']:.2f}", "> 1 put-heavy")
    kpi(k[3], "PCR · Volume", f"{s['pcr_vol']:.2f}")
    kpi(k[4], "Resistance", fmt_int(s["resistance"]), "nearest call OI wall above")
    kpi(k[5], "Support", fmt_int(s["support"]), "nearest put OI wall below")
    bias_c = GREEN if bias > 0.1 else RED if bias < -0.1 else MUTED
    k[6].markdown(
        f"<div class='kpi'><div class='lbl'>Options flow bias</div>"
        f"<div class='val' style='color:{bias_c}'>{bias_label}</div>"
        f"<div class='biasbar'><div class='dot' style='left:{(bias + 1) * 50:.0f}%'></div></div>"
        + (f"<div class='sub'>Above: since the open. Last 30 min: <b style='color:"
           f"{GREEN if 'ullish' in recent_flow else RED if 'earish' in recent_flow else MUTED}'>{recent_flow}</b>"
           "</div>" if recent_flow else "")
        + "</div>",
        unsafe_allow_html=True)

    # --- Hero cards ----------------------------------------------------------
    buys, sells = top(df, "BUY", 10), top(df, "SELL", 10)
    final_panel(result, live, recent_flow or bias_label)
    pnl_panel(engine)

    st.markdown("<div class='section'>Right now</div>", unsafe_allow_html=True)
    c = st.columns(3)
    card(c[0], "🔥 Hottest option", df.iloc[0], ORANGE)
    card(c[1], "🟢 Most bought · buyers in control", buys.iloc[0] if len(buys) else None, GREEN)
    card(c[2], "🔴 Most sold · sellers / writers in control", sells.iloc[0] if len(sells) else None, RED)

    # --- Buy vs Sell side by side --------------------------------------------
    left, right = st.columns(2, gap="medium")
    with left:
        st.markdown(f"<div class='section' style='color:{GREEN}'>🟢 On BUY</div>"
                    "<div class='hint'>Long buildup or short covering, more pending buyers · OI chg in lots</div>",
                    unsafe_allow_html=True)
        table(buys, COMPACT, height=35 * (max(len(buys), 1) + 1) + 3)
    with right:
        st.markdown(f"<div class='section' style='color:{RED}'>🔴 On SELL</div>"
                    "<div class='hint'>Short buildup (writing) or long unwinding, more pending sellers · OI chg in lots</div>",
                    unsafe_allow_html=True)
        table(sells, COMPACT, height=35 * (max(len(sells), 1) + 1) + 3)

    # --- Deeper views ----------------------------------------------------------
    st.markdown("<div class='section'>Explore</div>", unsafe_allow_html=True)
    tabs = st.tabs(["🔥 Ranked by heat", "⏱️ Timing", "⛓️ Option chain", "📊 Order book by strike",
                    "📋 All contracts"])
    with tabs[0]:
        table(df, WIDE, height=35 * (len(df) + 1) + 3)
    with tabs[1]:
        timing_table(df, tinfo, live)
    with tabs[2]:
        st.markdown("<div class='hint'>Highlighted row = ATM · OI chg in lots · ▲ buyers in control · "
                    "▼ sellers in control</div>", unsafe_allow_html=True)
        option_chain(df, atm)
    with tabs[3]:
        a, b = st.columns(2, gap="medium")
        with a:
            strike_chart(df, "CE", "Calls", atm)
        with b:
            strike_chart(df, "PE", "Puts", atm)
    with tabs[4]:
        table(df.sort_values(["strike", "type"]), WIDE, height=620)


SURGE_COLORS = {"QUIET": MUTED, "WARMING UP": MUTED, "ARMED": ORANGE, "CONFIRMED": GREEN, "TRAP": RED,
                "FIZZLED": MUTED, "FADE": ORANGE}


@st.fragment(run_every=POLL_SEC if market_open() else None)
def surge_watch():
    """Fast loop: every POLL_SEC seconds look for a sudden burst, judge it, and check open-trade stops."""
    import datetime as _dt
    st.markdown("<div class='section'>⚡ Surge watch</div>", unsafe_allow_html=True)
    if not market_open():
        st.markdown("<div class='hint'>Runs every 10 s during market hours: catches a sudden burst of buying or "
                    "selling and judges within 30–90 s whether it is genuine or a trap.</div>",
                    unsafe_allow_html=True)
        return
    try:
        raw, meta = source.fetch(expiry)
    except Exception as e:  # noqa: BLE001
        st.caption(f"Surge watch: fetch failed ({e})")
        return
    wide = analyze(raw, meta["spot"], 20)
    box = shared_engine(src_name, meta["expiry"], _dt.date.today().isoformat())
    with box["lock"]:
        eng, det = box["engine"], box["surge"]
        before = (id(eng.active), len(eng.closed))
        r = det.update(wide, meta)
        eng.manage(wide, meta)
        if r.get("block"):
            eng.set_block(r["block"])
        if r.get("action"):
            flow = market_bias(analyze(raw, meta["spot"], STRIKES_EACH_SIDE, itm_only=True))[1]
            eng.open_fast(r["action"], wide, flow_bias=flow)
        changed = (id(eng.active), len(eng.closed)) != before
        STATE_DIR.mkdir(exist_ok=True)
        box["path"].write_bytes(pickle.dumps(eng))

    status = r["status"]
    colr = SURGE_COLORS.get(status, MUTED)
    if status == "ARMED":
        a = r["armed"]
        body = (f"<b>{'Buying' if a['dir'] == 'up' else 'Selling'} burst at {a['level']:,.0f}</b>: "
                f"{a['move']:+.0f} pts, volume {a['vol_x']:.1f}× normal. Judging genuine vs trap "
                f"(score {a.get('score', 0):+d}"
                + (": " + "; ".join(a.get("why", [])) if a.get("why") else "") + ")")
    elif status in ("QUIET", "WARMING UP"):
        mv = r.get("move")
        body = ("Collecting 5 min of volume history" if status == "WARMING UP" else
                f"No burst. Last {r.get('window', 60):.0f}s: {mv:+.0f} pts, volume {r.get('vol_x', 0):.1f}× normal"
                if mv is not None else "No burst")
    else:
        ev = r["events"][-1] if r["events"] else None
        body = ev["text"] if ev else ""
    blk = getattr(eng, "block", None)
    if blk and _dt.datetime.now(blk["until"].tzinfo) < blk["until"]:
        body += (f" · <span style='color:{RED}'>⚠ Trap: {'buy' if blk['dir'] == 'up' else 'sell'}-side calls "
                 f"blocked until {blk['until']:%H:%M}</span>")
    st.markdown(f"<div class='final' style='--accent:{colr}; padding:10px 16px'>"
                f"<span class='conf' style='margin-left:0'>{status}</span> &nbsp; {body}</div>",
                unsafe_allow_html=True)
    evs = [e for e in r["events"] if e["kind"] != "ARMED"][-5:]
    if evs:
        st.markdown("<div class='hint' style='margin-top:6px'>" + "<br>".join(
            f"<span style='color:{SURGE_COLORS.get(e['kind'], MUTED)}'><b>{e['time']:%H:%M:%S} {e['kind']}</b></span>"
            f" {'↑' if e['dir'] == 'up' else '↓'} {e['level']:,.0f}: {e['text']}" for e in reversed(evs))
            + "</div>", unsafe_allow_html=True)
    if changed:
        st.rerun()  # a call opened or closed: refresh the Final call and P&L at once


surge_watch()
dashboard()

with st.expander("ℹ️ How the signals are calculated"):
    st.markdown("""
**🔥 Hot score (0–100)** ranks each contract against the rest of the chain:
40% volume · 25% size of OI change · 15% size of price move · 10% volume/OI turnover · 10% order-book depth.

| Price | OI | Buildup | Side |
|---|---|---|---|
| ↑ | ↑ | Long buildup: fresh buying | BUY |
| ↑ | ↓ | Short covering: writers buying back | BUY |
| ↓ | ↑ | Short buildup: fresh selling / writing | SELL |
| ↓ | ↓ | Long unwinding: buyers exiting | SELL |

**Pressure (−1 to +1)** = 60% buildup direction (weighted by size of OI change) + 40% order-book imbalance.
≥ +0.25 → buyers in control, ≤ −0.25 → sellers in control.

**Options flow bias** compares calls with puts: buyers in calls and sellers in puts is bullish; the reverse is bearish.
The big label is since the open; the line under it is the last 30 minutes, which is what the Final call filter uses.
Each contract counts in proportion to its hot score.

**⏱️ Timing** answers "is it too late?":
- **Last N min**: price and OI change versus N minutes ago (snapshots taken on each refresh while the page is open
  during market hours). Momentum: *Building* (still moving with the day), *Flat* (under 1%), *Fading* (moving
  against the day), *Reversing* (5% or more against the day).
- **IV**: implied volatility from Black-Scholes (risk-free 6.5%, no dividends), compared with the IV at the
  previous close. ≥ +15% = **Rich** (premiums got expensive), ≤ −15% = **Cheap**. Skipped for deep ITM options
  with under ₹15 of time value, where IV is unreliable.
- **⚠ Extended**: moved 40% or more today and either stalled/fading/reversing in the recent window, or (with no
  recent data) the move came from short covering or long unwinding, i.e. traders exiting, which tends to fade.

**🎯 Final call** is a confirmation engine. It gives a call only when every stage passes:
1. **Regime**: Uptrend, Downtrend or Range, from the open, where Nifty sits in the day's range and the 10-minute slope.
2. **Levels**: support = the nearest significant put-OI wall below spot, resistance = the nearest significant call-OI
   wall above it: the closest strike within 300 pts whose OI is at least half of that side's biggest OI (else the biggest).
3. **OI at levels**: over the last 10 min, are writers adding there (defending the level) or covering/unwinding
   (the level giving way)? A change of 2% or more counts.
4. **Price**: one of four setups:
   - *Support bounce* (Uptrend/Range): near support, put writers adding, price bouncing → **BUY CE**
   - *Breakout* (Uptrend or Range): above a recent resistance while call writers cover there → **BUY CE**.
     In a Range, put writers must also be moving in at that strike.
   - *Resistance reject* (Downtrend/Range): near resistance, call writers adding, price falling → **BUY PE**
   - *Breakdown* (Downtrend or Range): below a recent support while put writers exit there → **BUY PE**.
     In a Range, call writers must also be moving in at that strike.
   - *Reclaim* (any regime): a support that broke in the last 20 minutes is back under price, put writers are adding
     there again and price is rising (a failed breakdown) → **BUY CE**. *Failed breakout* is the mirror → **BUY PE**.
   - *Trend up* (Uptrend): a slow climb with no bounce or break to trade: up 25+ pts over the last hour, higher
     lows, in the top 20% of the day's range, put writers at support not unwinding and call writers at resistance
     not adding → **BUY CE**. Stop under the last 30 minutes' low or half a step under support, whichever is
     closer. If call writers at resistance are covering, the target looks past that wall. *Trend down* is the mirror → **BUY PE**.
   - A level is kept while price is less than 10 points through it, so a small dip doesn't move support away.
   - A broken support or resistance stays on watch for 20 minutes after it was last the level, so a break
     whose writers take a few minutes to leave is still caught (the Levels line shows *watching broken support …*).
5. **Hold**: the same setup for 3 updates in a row. No calls before 9:30 or after 15:10, and none against a
   strong options flow: no PE call while the flow bias is Strongly bullish, no CE call while it is Strongly bearish.
   The flow for this filter is the last 30 minutes (since the open until 30 minutes of history exist), and a call
   against it is still taken if the Buyers check below passes for it.
6. **Buyers** (Support bounce and Resistance reject only): proof that buyers are stepping in, not just writers
   defending. For a bounce (a reject is the mirror): Nifty's low in the last 10 min came within 15 pts of support;
   a higher low formed after the first push; the CE to buy shows long buildup over 5 min (premium and OI both up),
   bids at least 1.5x asks and volume at least the day's pace; and the first ITM PE is unwinding (premium and OI
   both down). Call writing only contests a support when call OI rises while the call premium is not rising.

The call is the first in-the-money strike (one below ATM for a call, one above for a put). It is closed at the first of:
the option target, the option stop, Nifty reaching the target or stop level, a time stop (60 min) or 15:20.
The option stop trails: to entry once the trade is up 0.5× the risk, +0.5× risk locked at 1×, then 1× risk behind
the best price. A thesis watch closes the trade early if the reason for it breaks: price back across the setup's
level for 2 updates, the regime turning against it, writers flipping at the level, or the opposite setup appearing.
Writers count as flipped only when the side against the trade outweighs the side for it (for a CE: call OI change
minus put OI change at the level of at least 2%), so calls +4% while puts +9% keeps the trade.
Stop and target are delta-based: risk = Nifty points from entry to just beyond the setup's level (at least 25),
move = points to the next OI wall (at most 3× the risk; the call is skipped below 1:2). Delta is worked out from
the option's own price, then option target = entry + delta × move and option stop = entry − delta × risk. **💰 Live P&L** lists every trade taken today with entry, exit, result and ₹ per lot.

**⚡ Surge watch** (every 10 s during market hours) catches sudden bursts:
- **Armed** when Nifty moves 25+ pts (or the first ITM option 8%+) within about a minute *and* options volume runs
  at 3× its normal pace over the last 15 min.
- In the next 30–90 s it scores the burst: writers covering at the level crossed (+1) or adding into it (−1); the
  other side's writers adding behind the move (+1) or leaving (−1); price holding past the level (+1) or giving
  back over half the spike (−1); bids vs asks on the ITM option (±1); an IV jump of 15%+ (−1, panic buying).
- **+3 → Confirmed**: a fast Final call (first ITM option, stop just behind the level, target the next OI wall).
- **−3 → Trap**: calls in the spike's direction are blocked for 10 min, and if price falls back through the level
  the Final call fades it (buys the other side, stop just beyond the spike's extreme).
- It also checks the open trade's stops every 10 s. Option OI updates slower than price, so expect ~1 min to judge.

This is a scanner, not trading advice. Order-book quantities can be spoofed and NSE data is delayed.
""")
