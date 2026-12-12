"""Nifty Options Hot-Scanner — run with:  streamlit run app.py"""
from __future__ import annotations

import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from analytics import analyze, summary, top
from sources import DemoSource, IndMoneySource, KiteSource, NSESource

st.set_page_config(page_title="Nifty Options Hot-Scanner", page_icon="🔥", layout="wide")

# ----------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("Data source")
    src_name = st.radio("Source", ["NSE (public option chain)", "INDmoney (broker API)", "Zerodha Kite (broker API)", "Demo data"],
                        help="NSE works without login but only from an Indian/normal network; "
                             "Kite needs an API key + today's access token.")
    api_key = access_token = ""
    if src_name.startswith("Zerodha"):
        api_key = st.text_input("Kite API key", value=os.getenv("KITE_API_KEY", ""))
        access_token = st.text_input("Access token", value=os.getenv("KITE_ACCESS_TOKEN", ""),
                                     type="password")
    if src_name.startswith("INDmoney"):
        access_token = st.text_input("INDstocks access token", value=os.getenv("INDSTOCKS_TOKEN", ""),
                                     type="password", help="Generate at indstocks.com/app/api-trading")

    st.header("Filters")
    strikes_each_side = st.slider("Strikes each side of ATM", 5, 30, 15)
    min_volume = st.number_input("Min volume (contracts)", 0, value=0, step=1000)
    refresh = st.select_slider("Auto-refresh", options=[0, 15, 30, 60, 120, 300], value=60,
                               format_func=lambda s: "Off" if s == 0 else f"{s}s")
    st.caption("NSE updates its chain about every 3 minutes; INDmoney and Kite are real-time.")


def get_source():
    """Keep one source object per session so NSE cookies / Kite baselines persist."""
    key = (src_name, api_key, access_token)
    if st.session_state.get("src_key") != key:
        if src_name.startswith("NSE"):
            st.session_state.src = NSESource("NIFTY")
        elif src_name.startswith("Zerodha"):
            if not (api_key and access_token):
                return None
            st.session_state.src = KiteSource(api_key, access_token, strikes_each_side=30)
        elif src_name.startswith("INDmoney"):
            if not access_token:
                return None
            st.session_state.src = IndMoneySource(access_token, strikes_each_side=30)
        else:
            st.session_state.src = DemoSource()
        st.session_state.src_key = key
    return st.session_state.src


fmt_int = lambda v: f"{v:,.0f}"
SIGNAL_COLORS = {"BUYERS IN CONTROL": "#16a34a", "SELLERS IN CONTROL": "#dc2626", "MIXED": "#6b7280"}


def contract_card(col, title, row, accent):
    with col:
        st.markdown(f"<div style='font-size:0.85rem;color:#888'>{title}</div>", unsafe_allow_html=True)
        if row is None:
            st.markdown("—")
            return
        st.markdown(
            f"<div style='border-left:4px solid {accent};padding:6px 12px'>"
            f"<div style='font-size:1.4rem;font-weight:700'>{row['contract']}</div>"
            f"<div>LTP <b>₹{row['ltp']:,.2f}</b> "
            f"<span style='color:{'#16a34a' if row['pchg'] >= 0 else '#dc2626'}'>"
            f"({row['pchg']:+.1f}%)</span> · {row['moneyness']}</div>"
            f"<div>Vol {fmt_int(row['volume'])} · OI chg {row['oi_chg']:+,.0f}</div>"
            f"<div>Book buy/sell {row['buy_sell_ratio'] if pd.notna(row['buy_sell_ratio']) else '—'}x · "
            f"<b>{row['buildup']}</b></div>"
            f"<div style='color:{SIGNAL_COLORS[row['signal']]};font-weight:600'>"
            f"{row['signal']} · 🔥 {row['hot_score']:.0f}</div></div>",
            unsafe_allow_html=True)


TABLE_COLS = {
    "contract": "Contract", "hot_score": "🔥 Hot", "signal": "Signal", "buildup": "Buildup",
    "ltp": "LTP", "pchg": "Chg %", "volume": "Volume", "oi": "OI", "oi_chg": "OI chg",
    "vol_oi": "Vol/OI", "buy_qty": "Book buy qty", "sell_qty": "Book sell qty",
    "buy_sell_ratio": "Buy/Sell", "iv": "IV", "moneyness": "Moneyness",
}


def show_table(df: pd.DataFrame, height: int | None = None):
    cols = [c for c in TABLE_COLS if not (c == "iv" and df["iv"].isna().all())]  # brokers give no IV
    t = df[cols].rename(columns=TABLE_COLS)
    styled = (t.style
              .format({"LTP": "{:,.2f}", "Chg %": "{:+.1f}", "Volume": "{:,.0f}", "OI": "{:,.0f}",
                       "OI chg": "{:+,.0f}", "Book buy qty": "{:,.0f}", "Book sell qty": "{:,.0f}",
                       "Buy/Sell": "{:.2f}", "Vol/OI": "{:.2f}", **({"IV": "{:.1f}"} if "iv" in cols else {}), "🔥 Hot": "{:.0f}"},
                      na_rep="—")
              .map(lambda v: f"color:{SIGNAL_COLORS.get(v, '')};font-weight:600", subset=["Signal"])
              .background_gradient(subset=["🔥 Hot"], cmap="Oranges", vmin=0, vmax=100))
    st.dataframe(styled, hide_index=True, width="stretch", **({"height": height} if height else {}))


# ----------------------------------------------------------------------------- main
st.title("🔥 Nifty Options Hot-Scanner")
st.caption("Which Nifty option is hottest right now, and is it being bought or sold?")

source = get_source()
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
                "use the Kite source, or switch to Demo data.")
    st.stop()

expiry = st.selectbox("Expiry", expiries, index=0)


@st.fragment(run_every=refresh or None)
def dashboard():
    try:
        raw, meta = source.fetch(expiry)
    except Exception as e:  # noqa: BLE001
        st.error(f"Fetch failed: {e}")
        return
    df = analyze(raw, meta["spot"], strikes_each_side, min_volume)
    if df.empty:
        st.warning("No contracts match the filters (market may be closed or data is empty).")
        return
    s = summary(df)

    m = st.columns(6)
    m[0].metric("Nifty spot", f"{meta['spot']:,.2f}" if meta["spot"] else "—")
    m[1].metric("ATM strike", fmt_int(df["atm"].iloc[0]))
    m[2].metric("PCR (OI)", f"{s['pcr_oi']:.2f}",
                help=">1 more puts written (bullish tilt), <1 more calls written (bearish tilt)")
    m[3].metric("PCR (Volume)", f"{s['pcr_vol']:.2f}")
    m[4].metric("Max CE OI (resistance)", fmt_int(s["resistance"]))
    m[5].metric("Max PE OI (support)", fmt_int(s["support"]))
    st.caption(f"Source: {meta['source']} · Expiry {meta['expiry']} · Data time {meta['timestamp']}"
               + (f" · refreshing every {refresh}s" if refresh else ""))

    st.subheader("Right now")
    hottest = df.iloc[0]
    buys, sells = top(df, "BUY", 10), top(df, "SELL", 10)
    c = st.columns(3)
    contract_card(c[0], "🔥 HOTTEST OPTION", hottest, "#f97316")
    contract_card(c[1], "🟢 MOST BOUGHT (buyers in control)", buys.iloc[0] if len(buys) else None, "#16a34a")
    contract_card(c[2], "🔴 MOST SOLD (sellers / writers in control)", sells.iloc[0] if len(sells) else None, "#dc2626")

    tabs = st.tabs(["🔥 Hottest 15", "🟢 On BUY", "🔴 On SELL", "📊 Buy vs Sell by strike", "Full chain"])
    with tabs[0]:
        show_table(df.head(15))
    with tabs[1]:
        st.caption("Long buildup (price↑ OI↑) or short covering (price↑ OI↓), plus more pending buy "
                   "orders than sell orders.")
        show_table(buys)
    with tabs[2]:
        st.caption("Short buildup / writing (price↓ OI↑) or long unwinding (price↓ OI↓), plus more "
                   "pending sell orders than buy orders.")
        show_table(sells)
    with tabs[3]:
        for typ, name in (("CE", "Calls"), ("PE", "Puts")):
            d = df[df["type"] == typ].sort_values("strike")
            fig = go.Figure()
            fig.add_bar(x=d["strike"], y=d["buy_qty"], name="Pending buy qty", marker_color="#16a34a")
            fig.add_bar(x=d["strike"], y=-d["sell_qty"], name="Pending sell qty", marker_color="#dc2626")
            fig.add_scatter(x=d["strike"], y=d["oi_chg"], name="OI change", yaxis="y2",
                            mode="lines+markers", line=dict(color="#f97316"))
            fig.add_vline(x=df["atm"].iloc[0], line_dash="dot", annotation_text="ATM")
            fig.update_layout(title=f"{name}: order book & OI change", barmode="relative", height=360,
                              yaxis=dict(title="Qty (buy + / sell −)"),
                              yaxis2=dict(title="OI change", overlaying="y", side="right", showgrid=False),
                              legend=dict(orientation="h", y=-0.2), margin=dict(t=40, b=10))
            st.plotly_chart(fig, width="stretch")
    with tabs[4]:
        show_table(df.sort_values(["strike", "type"]), height=600)


dashboard()

with st.expander("How the signals are calculated"):
    st.markdown("""
**🔥 Hot score (0–100)** ranks each contract against the rest of the chain:
40% volume · 25% size of OI change · 15% size of price move · 10% volume/OI turnover · 10% order-book depth.

**Buildup** (price change vs open-interest change today):

| Price | OI | Meaning | Side |
|---|---|---|---|
| ↑ | ↑ | Long buildup: fresh buying | BUY |
| ↑ | ↓ | Short covering: writers buying back | BUY |
| ↓ | ↑ | Short buildup: fresh selling/writing | SELL |
| ↓ | ↓ | Long unwinding: buyers exiting | SELL |

**Pressure (−1 to +1)** = 60% buildup direction (weighted by how big the OI change is) +
40% order-book imbalance `(buy qty − sell qty) / (buy qty + sell qty)`.
≥ +0.25 → **Buyers in control**, ≤ −0.25 → **Sellers in control**.

This is a scanner, not trading advice. Order-book quantities can be spoofed and NSE data is delayed.
""")
