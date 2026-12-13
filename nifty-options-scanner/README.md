# Nifty Options Hot-Scanner 🔥

A live dashboard that answers three questions about Nifty options:

1. **Which option is the hottest right now?** (most activity)
2. **Which options are being BOUGHT?** (buyers in control)
3. **Which options are being SOLD / written?** (sellers in control)

## Layout

Tuned for desktop screens (1366 px and wider), dark theme (`.streamlit/config.toml`):

- Header with market open/closed badge, data source and expiry picker
- KPI strip: spot, ATM, PCR (OI and volume), support/resistance, options-flow bias gauge
- 🎯 Final call: one strike to buy and one to write, or WAIT / NO TRADE
- Cards: hottest option, most bought, most sold
- **On BUY** and **On SELL** tables side by side
- Tabs: ranked by heat, timing, option chain, order book by strike, all contracts
- Pop-up alerts when the hottest contract changes or a new strong signal appears

The scan covers **ATM + 7 in-the-money strikes for both calls and puts** (16 contracts): the ATM call and the 7 call strikes below it, plus the ATM put and the 7 put strikes above it. Rankings, cards and tables use these 16. PCR, support/resistance and the flow bias use both sides of the full ATM ± 7 chain. Change `STRIKES_EACH_SIDE` in `app.py` to widen it.

Screenshots are in `ui-screens/`. `8-final-call.png` uses demo data with the bias set to bullish, to show a pick.

## Run it (on your own computer)

```bash
pip install -r requirements.txt
streamlit run app.py
```
Then open http://localhost:8501.

## Data sources (choose one in the sidebar)

| Source | Login needed | Notes |
|---|---|---|
| **NSE public option chain** | No | Same data as nseindia.com/option-chain. Updates about every 3 minutes. NSE blocks many cloud and VPN IPs, so run it from a home or office connection in India. |
| **INDmoney (INDstocks API)** | Daily access token from indstocks.com/app/api-trading | Real time and free to use. Paste the token in the sidebar or set `INDSTOCKS_TOKEN`. OI change comes from the API's own % change vs yesterday. Tested live on 12-Dec-2026. Quote limit: 5 requests/second. |
| **Zerodha Kite** | API key + daily access token | Real time. `pip install kiteconnect`. You can also set `KITE_API_KEY` / `KITE_ACCESS_TOKEN` as environment variables. OI change is measured from the app's first snapshot of the day. |
| **Demo data** | No | Synthetic data, for trying the UI when the market is closed. |

To add another broker (Upstox, Angel One, Dhan, Fyers, …), write a class in `sources.py`
with `expiries()` and `fetch(expiry)` that returns the same DataFrame columns.

## How the signals work

- **Hot score (0–100)**: 40% volume, 25% size of OI change, 15% size of price move, 10% volume/OI, 10% order-book depth. Each contract is ranked against the rest of the chain.
- **Buildup**: price↑OI↑ is long buildup (BUY), price↑OI↓ is short covering (BUY), price↓OI↑ is short buildup or writing (SELL), price↓OI↓ is long unwinding (SELL).
- **Pressure (−1…+1)**: 60% buildup direction, weighted by the size of the OI change, plus 40% order-book imbalance `(buy qty − sell qty)/(buy qty + sell qty)`. A value of +0.25 or more means buyers are in control. A value of −0.25 or less means sellers are in control.

## Timing: is it still moving, or already stretched?

The day's buildup says who has been in control since the open. The **⏱️ Timing** tab, the extra card rows and the ⚠ column add three checks on whether a move is still going:

- **Last N min** (5, 15 or 30, set in the sidebar): price and OI change against the snapshot taken about N minutes earlier. **Momentum** compares this with the day's move:
  - *Building*: still moving the day's way
  - *Flat*: under 1% move
  - *Fading*: moving back against the day
  - *Reversing*: moving back by 5% or more
- **⚠ Extended**: the option is up or down 40% or more today, and either:
  - the recent move has stalled, faded or reversed, or
  - with no recent data, the move came from short covering or long unwinding (traders closing positions rather than opening new ones).
- **IV and premium**: Black-Scholes implied volatility, compared with the same contract's IV at the previous close.
  - **Rich**: +15% or more against the previous close.
  - **Cheap**: −15% or less.
  - IV is left blank for deep in-the-money contracts whose time value is under ₹15, because their IV isn't reliable.

History builds up in the browser session while the market is open and auto-refresh is on. It needs at least half the window before the recent columns show anything. When the market is closed, only the IV checks and the buildup-based ⚠ flag work. INDmoney and Kite supply the index's previous close, which IV vs previous close needs. NSE doesn't, so that column is blank with NSE.

## 🎯 Final call: which strike to buy and which to write

Above the cards, the app picks **one option to buy** and **one option to sell (write)**, each with its strike:

1. **Direction** comes from the options-flow bias.
   - Bullish: buy a call (CE) and write a put (PE).
   - Bearish: buy a put and write a call.
   - Neutral (bias between −0.1 and +0.1): **NO TRADE**.
2. **Candidates**: strikes on the buy side where buyers are in control, and strikes on the write side where sellers are in control. Both come from the 16 ATM + ITM contracts.
3. **Skipped**:
   - strikes flagged ⚠ Extended
   - strikes whose momentum is fading or reversing
   - strikes with a rich premium (for a buy) or a cheap premium (for a write)
4. **Score**: 35% hot score, 30% pressure, 15% fresh buildup (long buildup for buys, short buildup for writes), 10% recent momentum building, 10% closeness to ATM. The highest score wins. If every candidate is skipped, the answer is **WAIT**, and the panel shows why.

Each pick also shows:
- a checklist of what passed (✓), what didn't (✗) and what isn't available yet (–)
- a confidence of High, Medium or Low, based on how strong the bias and pressure are, whether the buildup is fresh, and whether momentum is building
- the Nifty level that would prove the view wrong (support for bullish, resistance for bearish). If Nifty is already past it, confidence drops to Low.

When the market is closed, the call is based on the last close: check it again after the open. Writing options needs margin, and the loss can be large if the market moves against you.

This is an analysis tool, not trading advice.
