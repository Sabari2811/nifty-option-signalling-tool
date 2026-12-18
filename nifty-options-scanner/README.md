# Nifty Options Hot-Scanner 🔥

A live dashboard that answers three questions about Nifty options:

1. **Which option is the hottest right now?** (most activity)
2. **Which options are being BOUGHT?** (buyers in control)
3. **Which options are being SOLD / written?** (sellers in control)

## Layout

Tuned for desktop screens (1366 px and wider), dark theme (`.streamlit/config.toml`):

- Header with market open/closed badge, data source and expiry picker
- KPI strip: spot, ATM, PCR (OI and volume), support/resistance, options-flow bias gauge
- 🎯 Final call: regime → OI levels → writers' action → price → hold, then BUY CE / BUY PE, or WAIT
- ⚡ Surge watch (every 10 s): catches sudden bursts and judges genuine vs trap within 30–90 s
- 💰 Live P&L: open trade, today's realised/total P&L, win rate and a table of every trade
- Cards: hottest option, most bought, most sold
- **On BUY** and **On SELL** tables side by side
- Tabs: ranked by heat, timing, option chain, order book by strike, all contracts
- Pop-up alerts when the hottest contract changes or a new strong signal appears

The scan covers **7 in-the-money strikes each for calls and puts** (14 contracts, no ATM or OTM): the 7 call strikes below ATM and the 7 put strikes above it. Signals, rankings, cards, tables, the flow bias and the Final call use only these. PCR and support/resistance read OI across the whole chain, because the OI walls that make support and resistance sit out of the money. Change `STRIKES_EACH_SIDE` in `app.py` to widen it.

Screenshots are in `ui-screens/`. `9-live-pnl.png` shows the P&L panel with sample trades.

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

## 🎯 Final call: confirmed buy or sell calls

The Final call is a confirmation engine. It gives a call only when every stage passes:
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
the option's own price, then option target = entry + delta × move and option stop = entry − delta × risk.

**💰 Live P&L** (below the Final call) shows the open trade's live P&L, today's realised and total P&L, the win
rate, and a table of every trade: option, setup, entry and exit time and price, exit reason, P&L and Profit/Loss.
The engine and its trades are shared by every open tab and saved in `.state/`, so a page reload keeps them.

The engine needs live data: it builds its own minute-by-minute history while the dashboard is open with
auto-refresh on, so allow about 10 minutes after opening the page before the first call is possible.

`papertrade.py --engine regime` paper-trades these calls and reports how many made a profit.

## ⚡ Surge watch: genuine move or trap?

Every 10 seconds during market hours (INDmoney or Kite), the app looks for a sudden burst:

1. **Armed**: Nifty moves 25+ points (or the first ITM option 8%+) within about a minute, *and* options volume runs
   at 3× its normal pace over the last 15 minutes.
2. **Judged** over the next 30–90 seconds, each check +1 (genuine) or −1 (trap):
   - writers at the strike just crossed: covering (+1) or adding into the move (−1)
   - the other side's writers one strike behind the move: adding (+1) or leaving (−1)
   - price holding past the level, giving back under 40% of the spike (+1), or giving back over half (−1)
   - bids vs asks on the first ITM option on the move's side (±1)
   - that option's IV jumping 15%+ (−1: buyers overpaying in a panic)
3. **Confirmed** (+3): a fast Final call: first ITM option, stop just behind the level, target the next OI wall.
   **Trap** (−3): calls in the spike's direction are blocked for 10 minutes, and if price falls back through the
   level the Final call fades it (buys the other side, stop just beyond the spike's extreme).
   Neither within 90 seconds: **fizzled**. After a decision there is a 2-minute cooldown.

The open trade's stops are also checked every 10 seconds. Option OI updates slower than price (roughly every
30–60 s), so a burst usually takes about a minute to judge. `papertrade.py --engine regime --fast 10` paper-trades
the Final call with the surge watch on.

This is an analysis tool, not trading advice.
