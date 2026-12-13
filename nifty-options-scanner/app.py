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
from decision import final_call
from sources import DemoSource, IndMoneySource, KiteSource, NSESource
from timing import History, enrich, market_open

st.set_page_config(page_title="Nifty Options Hot-Scanner", page_icon="🔥", layout="wide",
                   initial_sidebar_state="expanded")

# ----------------------------------------------------------------------------- design tokens
STRIKES_EACH_SIDE = 7  # ITM strikes per side: 7 ITM calls (below ATM) + 7 ITM puts (above ATM), plus ATM CE & PE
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
    st.caption(f"Scanning ATM + {STRIKES_EACH_SIDE} ITM strikes for both calls and puts "
               f"({2 * (STRIKES_EACH_SIDE + 1)} contracts). PCR, support/resistance and bias use "
               f"the full ATM ± {STRIKES_EACH_SIDE} chain.")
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
            st.session_state.src = KiteSource(api_key, access_token, strikes_each_side=STRIKES_EACH_SIDE + 2)
        elif src_name.startswith("INDmoney"):
            if not access_token:
                return None
            st.session_state.src = IndMoneySource(access_token, strikes_each_side=STRIKES_EACH_SIDE + 2)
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


def final_box(col, side: dict, action: str, live: bool):
    """One half of the Final call panel."""
    title = "🟢 Buy (option buyer)" if action == "BUY" else "🔴 Sell / write (option seller)"
    if side["verdict"] in ("WAIT", "NO TRADE"):
        blocked = side.get("blocked") or []
        skip = "".join(f"<div class='skip'>✗ {c}: {why}</div>" for c, why in blocked[:4])
        col.markdown(f"<div class='final' style='--accent:{MUTED}'><div class='tag'>{title}</div>"
                     f"<div class='verdict'>{side['verdict']}</div>"
                     f"<div class='price'>{side['reason']}</div>{skip}</div>", unsafe_allow_html=True)
        return
    accent = GREEN if action == "BUY" else RED
    icon = {True: f"<span style='color:{GREEN}'>✓</span>", False: f"<span style='color:{ORANGE}'>✗</span>",
            None: f"<span style='color:{MUTED}'>–</span>"}
    checks = "".join(f"<li>{icon[ok]} {txt}</li>" for ok, txt in side["checks"])
    skip = ("<div class='skip'>Skipped: " + "; ".join(f"{c} ({why.split(':')[0]})" for c, why in side["blocked"][:4])
            + "</div>") if side["blocked"] else ""
    ltp_lbl = "LTP" if live else "Last close"
    col.markdown(
        f"<div class='final' style='--accent:{accent}'><div class='tag'>{title}</div>"
        f"<div class='verdict'>{action} NIFTY {side['strike']:,.0f} {side['type']}"
        f"<span class='conf'>{side['confidence']} confidence</span></div>"
        f"<div class='price'>{ltp_lbl} <b>₹{side['ltp']:,.2f}</b> · strike {side['strike']:,.0f} · "
        f"{'call' if side['type'] == 'CE' else 'put'}</div>"
        f"<ul>{checks}</ul>"
        f"<div class='inval'>View is wrong if {side['invalidation']}.</div>{skip}</div>",
        unsafe_allow_html=True)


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

expiry = head_r.selectbox("Expiry", expiries, index=0, label_visibility="collapsed")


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
    s, atm = summary(full), df["atm"].iloc[0]
    bias, bias_label = market_bias(full)
    if alerts_on:
        send_alerts(df)

    st.caption(f"Expiry {meta['expiry']} · data time {meta['timestamp']}"
               + (f" · auto-refresh {refresh}s" if refresh else " · auto-refresh off"))

    # --- KPI strip ---------------------------------------------------------
    k = st.columns([1.15, 0.9, 0.9, 0.9, 1, 1, 1.5])
    kpi(k[0], "Nifty spot", f"{meta['spot']:,.2f}" if meta["spot"] else "—")
    kpi(k[1], "ATM strike", fmt_int(atm))
    kpi(k[2], "PCR · OI", f"{s['pcr_oi']:.2f}", "> 1 put-heavy")
    kpi(k[3], "PCR · Volume", f"{s['pcr_vol']:.2f}")
    kpi(k[4], "Resistance", fmt_int(s["resistance"]), "max call OI")
    kpi(k[5], "Support", fmt_int(s["support"]), "max put OI")
    bias_c = GREEN if bias > 0.1 else RED if bias < -0.1 else MUTED
    k[6].markdown(
        f"<div class='kpi'><div class='lbl'>Options flow bias</div>"
        f"<div class='val' style='color:{bias_c}'>{bias_label}</div>"
        f"<div class='biasbar'><div class='dot' style='left:{(bias + 1) * 50:.0f}%'></div></div></div>",
        unsafe_allow_html=True)

    # --- Hero cards ----------------------------------------------------------
    buys, sells = top(df, "BUY", 10), top(df, "SELL", 10)
    fc = final_call(df, bias, bias_label, s, tinfo, meta.get("spot"))
    dir_c = {"BULLISH": GREEN, "BEARISH": RED}.get(fc["direction"], MUTED)
    st.markdown(f"<div class='section'>🎯 Final call · <span style='color:{dir_c}'>{fc['direction']}</span></div>"
                "<div class='hint'>One strike to buy and one to write, from flow bias, buyers/sellers in control, "
                "fresh buildup and the timing checks. Strikes that are extended, fading or badly priced are skipped."
                + ("" if live else " <b>Market closed: based on the last close. Re-check after the open.</b>")
                + "</div>", unsafe_allow_html=True)
    f1, f2 = st.columns(2, gap="medium")
    final_box(f1, fc["buy"], "BUY", live)
    final_box(f2, fc["sell"], "SELL", live)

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

**🎯 Final call** picks one strike to buy and one to write:
1. Direction from the flow bias: bullish → buy a call and write a put; bearish → buy a put and write a call;
   neutral (between −0.1 and +0.1) → no trade.
2. Candidates: on the buy side, strikes with buyers in control; on the write side, strikes with sellers in control.
3. Skipped if extended, if momentum is fading or reversing, if the premium is rich (for a buy) or cheap (for a write).
4. Score: 35% hot score, 30% pressure, 15% fresh buildup (long buildup for buys, short buildup for writes),
   10% recent momentum building, 10% closeness to ATM. Highest wins. If nothing passes, it says **WAIT**.
- Confidence counts four things: strong bias (|bias| ≥ 0.35), strong pressure (≥ 0.5), fresh buildup, momentum
  building. 3–4 = High, 2 = Medium, 0–1 = Low.
- "View is wrong if" is the spot level (support or resistance from max OI) that would break the direction. If Nifty
  is already past it, the call is marked ✗ and confidence drops to Low.
- Writing options needs margin and has large losses if the market moves against you.

This is a scanner, not trading advice. Order-book quantities can be spoofed and NSE data is delayed.
""")
