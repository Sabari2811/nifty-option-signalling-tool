# Nifty Options Hot-Scanner 🔥

A live dashboard that answers three questions about Nifty options:

1. **Which option is the hottest right now?** (most activity)
2. **Which options are being BOUGHT?** (buyers in control)
3. **Which options are being SOLD / written?** (sellers in control)

## Layout

Tuned for desktop screens (1366 px and wider), dark theme (`.streamlit/config.toml`):

- Header with market open/closed badge, data source and expiry picker
- KPI strip: spot, ATM, PCR (OI and volume), support/resistance, options-flow bias gauge
- Cards: hottest option, most bought, most sold
- **On BUY** and **On SELL** tables side by side
- Tabs: ranked by heat, classic option chain (calls | strike | puts, ATM highlighted), order book by strike, all contracts
- Pop-up alerts when the hottest contract changes or a new strong signal appears

The scan covers **ATM + 7 in-the-money strikes for both calls and puts** (16 contracts): the ATM call and the 7 call strikes below it, plus the ATM put and the 7 put strikes above it. Rankings, cards and tables use these 16. PCR, support/resistance and the flow bias use both sides of the full ATM ± 7 chain. Change `STRIKES_EACH_SIDE` in `app.py` to widen it.

Screenshots are in `ui-screens/`.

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

This is an analysis tool, not trading advice.
