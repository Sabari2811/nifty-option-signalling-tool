"""Data sources for the Nifty option chain.

Every source returns a pandas DataFrame with one row per contract and these columns:

    type        "CE" or "PE"
    strike      strike price
    expiry      expiry date string
    ltp         last traded price
    chg         price change vs previous close (points)
    pchg        price change vs previous close (%)
    volume      contracts traded today
    oi          open interest (contracts)
    oi_chg      change in open interest today (contracts)
    iv          implied volatility (%), NaN if unknown
    buy_qty     total pending BUY quantity in the order book
    sell_qty    total pending SELL quantity in the order book
    bid_qty     quantity at best bid
    ask_qty     quantity at best ask

plus a `meta` dict with: spot, expiries, expiry, source, timestamp.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo
import math
import random
import time

import pandas as pd
import requests

_IST = ZoneInfo("Asia/Kolkata")  # data times are shown in Indian market time

COLUMNS = ["type", "strike", "expiry", "ltp", "chg", "pchg", "volume", "oi", "oi_chg",
           "iv", "buy_qty", "sell_qty", "bid_qty", "ask_qty"]


# --------------------------------------------------------------------------- NSE

def default_expiry(expiries: list[str], today: dt.date | None = None) -> str | None:
    """Nearest expiry, except on expiry day itself: then the next one (time decay makes the expiring
    contract a poor buy). Expiries are "%d-%b-%Y" strings, nearest first."""
    if not expiries:
        return None
    today = today or dt.datetime.now(ZoneInfo("Asia/Kolkata")).date()
    first = dt.datetime.strptime(expiries[0], "%d-%b-%Y").date()
    return expiries[1] if first == today and len(expiries) > 1 else expiries[0]


class NSESource:
    """NSE India public option-chain JSON (same data as nseindia.com/option-chain).

    NSE requires browser-like headers and the cookies set by its home page, so we
    warm up a session first. NSE moved to an expiry-specific "v3" endpoint in 2025;
    we try that first and fall back to the older endpoint.
    """

    BASE = "https://www.nseindia.com"
    HEADERS = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/option-chain",
    }

    def __init__(self, symbol: str = "NIFTY"):
        self.symbol = symbol
        self.session = requests.Session()
        self.session.headers.update(self.HEADERS)
        self._warm = 0.0

    def _warmup(self):
        if time.time() - self._warm > 240:  # cookies expire after a few minutes
            self.session.get(self.BASE, timeout=10)
            self.session.get(f"{self.BASE}/option-chain", timeout=10)
            self._warm = time.time()

    def _get(self, path: str, params: dict | None = None) -> dict:
        self._warmup()
        r = self.session.get(f"{self.BASE}{path}", params=params, timeout=15)
        if r.status_code in (401, 403):  # cookie expired: refresh once
            self._warm = 0
            self._warmup()
            r = self.session.get(f"{self.BASE}{path}", params=params, timeout=15)
        r.raise_for_status()
        return r.json()

    def expiries(self) -> list[str]:
        try:
            data = self._get("/api/option-chain-contract-info", {"symbol": self.symbol})
            return data.get("expiryDates", [])
        except Exception:
            data = self._get("/api/option-chain-indices", {"symbol": self.symbol})
            return data.get("records", {}).get("expiryDates", [])

    def fetch(self, expiry: str | None = None) -> tuple[pd.DataFrame, dict]:
        exps = self.expiries()
        expiry = expiry if expiry in exps else (exps[0] if exps else None)
        try:
            data = self._get("/api/option-chain-v3",
                             {"type": "Indices", "symbol": self.symbol, "expiry": expiry})
        except Exception:
            data = self._get("/api/option-chain-indices", {"symbol": self.symbol})

        rec = data.get("records", {})
        rows, spot = [], rec.get("underlyingValue")
        for item in rec.get("data", []):
            for side in ("CE", "PE"):
                d = item.get(side)
                if not d:
                    continue
                if expiry and d.get("expiryDate", expiry) != expiry:
                    continue
                spot = spot or d.get("underlyingValue")
                rows.append({
                    "type": side,
                    "strike": d.get("strikePrice", item.get("strikePrice")),
                    "expiry": d.get("expiryDate", expiry),
                    "ltp": d.get("lastPrice", 0),
                    "chg": d.get("change", 0),
                    "pchg": d.get("pChange", 0),
                    "volume": d.get("totalTradedVolume", 0),
                    "oi": d.get("openInterest", 0),
                    "oi_chg": d.get("changeinOpenInterest", 0),
                    "iv": d.get("impliedVolatility", float("nan")),
                    "buy_qty": d.get("totalBuyQuantity", 0),
                    "sell_qty": d.get("totalSellQuantity", 0),
                    "bid_qty": d.get("buyQuantity1", d.get("bidQty", 0)),
                    "ask_qty": d.get("sellQuantity1", d.get("askQty", 0)),
                })
        df = pd.DataFrame(rows, columns=COLUMNS)
        meta = {"spot": spot, "expiries": exps, "expiry": expiry, "source": "NSE",
                "timestamp": rec.get("timestamp") or dt.datetime.now(_IST).strftime("%d-%b-%Y %H:%M:%S")}
        return df, meta


# --------------------------------------------------------------------------- Zerodha Kite
class KiteSource:
    """Zerodha Kite Connect (needs `pip install kiteconnect`, an API key and a
    daily access token). Kite quotes don't include yesterday's OI, so `oi_chg`
    is measured from the first snapshot this app took today."""

    def __init__(self, api_key: str, access_token: str, strikes_each_side: int = 20):
        from kiteconnect import KiteConnect  # imported lazily so it stays optional

        self.kite = KiteConnect(api_key=api_key)
        self.kite.set_access_token(access_token)
        self.n = strikes_each_side
        self._instruments = None
        self._oi_base: dict[str, int] = {}
        self._base_day = dt.date.today()

    def _nifty_options(self) -> pd.DataFrame:
        if self._instruments is None:
            ins = pd.DataFrame(self.kite.instruments("NFO"))
            ins = ins[(ins["name"] == "NIFTY") & (ins["segment"] == "NFO-OPT")].copy()
            ins["expiry"] = pd.to_datetime(ins["expiry"]).dt.date
            self._instruments = ins
        return self._instruments

    def expiries(self) -> list[str]:
        today = dt.date.today()
        exps = sorted(e for e in self._nifty_options()["expiry"].unique() if e >= today)
        return [e.strftime("%d-%b-%Y") for e in exps]

    def fetch(self, expiry: str | None = None) -> tuple[pd.DataFrame, dict]:
        if dt.date.today() != self._base_day:
            self._oi_base, self._base_day = {}, dt.date.today()
        exps = self.expiries()
        expiry = expiry if expiry in exps else exps[0]
        exp_date = dt.datetime.strptime(expiry, "%d-%b-%Y").date()

        idx = self.kite.quote(["NSE:NIFTY 50"])["NSE:NIFTY 50"]
        spot = idx["last_price"]
        ohlc = idx.get("ohlc") or {}
        spot_prev = ohlc.get("close") or None
        ins = self._nifty_options()
        ins = ins[ins["expiry"] == exp_date]
        strikes = sorted(ins["strike"].unique())
        atm_i = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
        keep = set(strikes[max(0, atm_i - self.n): atm_i + self.n + 1])
        ins = ins[ins["strike"].isin(keep)]

        keys = [f"NFO:{s}" for s in ins["tradingsymbol"]]
        quotes = {}
        for i in range(0, len(keys), 500):  # Kite allows 500 instruments per call
            quotes.update(self.kite.quote(keys[i:i + 500]))

        rows = []
        for _, r in ins.iterrows():
            q = quotes.get(f"NFO:{r['tradingsymbol']}")
            if not q:
                continue
            close = q.get("ohlc", {}).get("close") or 0
            ltp = q.get("last_price", 0)
            oi = q.get("oi", 0)
            self._oi_base.setdefault(r["tradingsymbol"], oi)
            depth = q.get("depth", {})
            bid = (depth.get("buy") or [{}])[0]
            ask = (depth.get("sell") or [{}])[0]
            lot = r.get("lot_size") or 1
            rows.append({
                "type": r["instrument_type"], "strike": r["strike"], "expiry": expiry,
                "ltp": ltp, "chg": ltp - close if close else 0,
                "pchg": (ltp - close) / close * 100 if close else 0,
                # Kite reports quantities in units; convert to contracts like NSE does
                "volume": q.get("volume", 0) / lot,
                "oi": oi / lot, "oi_chg": (oi - self._oi_base[r["tradingsymbol"]]) / lot,
                "iv": float("nan"),
                "buy_qty": q.get("buy_quantity", 0), "sell_qty": q.get("sell_quantity", 0),
                "bid_qty": bid.get("quantity", 0), "ask_qty": ask.get("quantity", 0),
            })
        df = pd.DataFrame(rows, columns=COLUMNS)
        meta = {"spot": spot, "spot_prev": spot_prev, "spot_open": ohlc.get("open"), "spot_high": ohlc.get("high"),
                "spot_low": ohlc.get("low"), "expiries": exps, "expiry": expiry, "source": "Zerodha Kite",
                "timestamp": dt.datetime.now(_IST).strftime("%d-%b-%Y %H:%M:%S")}
        return df, meta


# --------------------------------------------------------------------------- Demo
class DemoSource:
    """Synthetic but realistic-looking chain, for trying the app outside market
    hours or without network access. Numbers drift on each refresh."""

    def __init__(self, spot: float = 24850.0):
        self.spot = spot
        self.rng = random.Random(42)

    def expiries(self) -> list[str]:
        d = dt.date.today()
        d += dt.timedelta(days=(1 - d.weekday()) % 7)  # next Tuesday
        return [(d + dt.timedelta(weeks=i)).strftime("%d-%b-%Y") for i in range(4)]

    def fetch(self, expiry: str | None = None) -> tuple[pd.DataFrame, dict]:
        rng = self.rng
        self.spot += rng.gauss(0, 12)
        exps = self.expiries()
        expiry = expiry if expiry in exps else exps[0]
        atm = round(self.spot / 50) * 50
        rows = []
        for k in range(atm - 1500, atm + 1550, 50):
            for side in ("CE", "PE"):
                m = (self.spot - k) if side == "CE" else (k - self.spot)
                intrinsic = max(m, 0)
                ltp = round(intrinsic + 140 * math.exp(-abs(m) / 380) + 1, 2)
                closeness = math.exp(-abs(k - self.spot) / 300)
                vol = int(rng.uniform(0.3, 1.0) * 900000 * closeness + rng.uniform(500, 5000))
                if rng.random() < 0.05:  # occasional burst of activity
                    vol *= 3
                oi = int(rng.uniform(0.5, 1.2) * 250000 * math.exp(-abs(k - self.spot) / 700))
                oi_chg = int(oi * rng.uniform(-0.35, 0.6))
                pchg = rng.uniform(-45, 45)
                bias = rng.uniform(0.5, 1.8)
                buy = int(rng.uniform(50000, 600000) * closeness + 2000)
                rows.append({
                    "type": side, "strike": k, "expiry": expiry, "ltp": ltp,
                    "chg": round(ltp * pchg / (100 + pchg), 2), "pchg": round(pchg, 2),
                    "volume": vol, "oi": oi, "oi_chg": oi_chg,
                    "iv": round(11 + abs(k - self.spot) / 250 + rng.uniform(-1, 1), 2),
                    "buy_qty": buy, "sell_qty": int(buy / bias),
                    "bid_qty": int(rng.uniform(75, 4000)), "ask_qty": int(rng.uniform(75, 4000)),
                })
        df = pd.DataFrame(rows, columns=COLUMNS)
        meta = {"spot": round(self.spot, 2), "spot_prev": round(self.spot / 1.006, 2), "expiries": exps,
                "expiry": expiry, "source": "Demo",
                "timestamp": dt.datetime.now(_IST).strftime("%d-%b-%Y %H:%M:%S")}
        return df, meta


# --------------------------------------------------------------------------- INDmoney
class IndMoneySource:
    """INDmoney / INDstocks trading API (https://api-docs.indstocks.com).

    Get an access token at indstocks.com/app/api-trading (valid for the day).
    Quotes include `open_interest_change` (% vs yesterday), which gives the OI change;
    if it's missing, the change is counted from this app's first snapshot today.
    """

    BASE = "https://api.indstocks.com"

    def __init__(self, token: str, strikes_each_side: int = 20, symbol: str = "NIFTY"):
        self.session = requests.Session()
        # The raw token, without a "Bearer" prefix.
        self.session.headers.update({"Authorization": token, "Accept": "application/json"})
        self.n = strikes_each_side
        self.symbol = symbol
        self._opts: pd.DataFrame | None = None
        self._spot_code: str | None = None
        self._bad: set[str] = set()
        self._oi_base: dict[str, float] = {}
        self._base_day = dt.date.today()

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _num(v, default=0.0) -> float:
        """INDstocks sends many numbers as strings with Indian grouping ("3,120")."""
        if v is None or v == "":
            return default
        try:
            return float(str(v).replace(",", ""))
        except ValueError:
            return default

    def _get(self, path: str, params: dict | None = None) -> requests.Response:
        for attempt in range(3):
            r = self.session.get(f"{self.BASE}{path}", params=params, timeout=30)
            if r.status_code == 429:  # quote APIs allow 5 requests/second
                time.sleep(1 + attempt)
                continue
            return r
        return r

    def _instruments(self, source: str) -> pd.DataFrame:
        import io

        r = self._get("/market/instruments", {"source": source})
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text), low_memory=False)
        df.columns = df.columns.str.strip()
        return df

    def _load(self):
        if self._opts is not None:
            return
        fno = self._instruments("fno")
        ts = fno["TRADING_SYMBOL"].astype(str)
        opts = fno[(ts.str.split("-").str[0].str.strip().str.upper() == self.symbol)
                   & fno["OPTION_TYPE"].astype(str).str.strip().str.upper().isin(["CE", "PE"])].copy()
        opts["type"] = opts["OPTION_TYPE"].astype(str).str.strip().str.upper()
        opts["strike"] = pd.to_numeric(opts["STRIKE_PRICE"], errors="coerce")
        opts["exp"] = pd.to_datetime(opts["EXPIRY_DATE"], errors="coerce").dt.date
        opts["lot"] = pd.to_numeric(opts.get("LOT_UNITS", 1), errors="coerce").fillna(1)
        opts["code"] = "NFO_" + opts["SECURITY_ID"].astype(str).str.replace(r"\.0$", "", regex=True)
        self._opts = opts.dropna(subset=["strike", "exp"])

        # NIFTY 50 spot: look the index up in the index file (name sits in one of these columns)
        try:
            idx = self._instruments("index")
            for col in ("SEGMENT", "TRADING_SYMBOL", "SYMBOL_NAME", "CUSTOM_SYMBOL"):
                if col in idx.columns:
                    hit = idx[idx[col].astype(str).str.strip().str.upper() == "NIFTY 50"]
                    if not hit.empty:
                        sid = str(hit.iloc[0]["SECURITY_ID"]).removesuffix(".0")
                        self._spot_code = f"NIDX_{sid}"
                        break
        except Exception:
            self._spot_code = None

    def _quotes(self, codes: list[str]) -> dict:
        """Full quotes. The API rejects the WHOLE batch if one code is unquotable,
        so split the batch in half until the bad code is found, and skip it afterwards."""
        codes = [c for c in codes if c not in self._bad]
        if not codes:
            return {}
        out: dict = {}
        for i in range(0, len(codes), 500):
            chunk = codes[i:i + 500]
            r = self._get("/market/quotes/full", {"scrip-codes": ",".join(chunk)})
            if r.ok:
                out.update(r.json().get("data", {}) or {})
            elif r.status_code == 400 and "Invalid scrip" in r.text:
                if len(chunk) == 1:
                    self._bad.add(chunk[0])
                else:
                    mid = len(chunk) // 2
                    out.update(self._quotes(chunk[:mid]))
                    out.update(self._quotes(chunk[mid:]))
            else:
                r.raise_for_status()
        return out

    @staticmethod
    def _depth(q: dict, code: str) -> dict:
        md = q.get("market_depth")
        if not isinstance(md, dict):
            return {}
        if isinstance(md.get(code), dict):  # live API sometimes nests one more level
            return md[code]
        if "depth" in md or "aggregate" in md:
            return md
        if len(md) == 1 and isinstance(next(iter(md.values())), dict):
            return next(iter(md.values()))
        return {}

    # -- public interface -----------------------------------------------------
    def expiries(self) -> list[str]:
        self._load()
        today = dt.date.today()
        return [e.strftime("%d-%b-%Y") for e in sorted(set(self._opts["exp"])) if e >= today]

    def fetch(self, expiry: str | None = None) -> tuple[pd.DataFrame, dict]:
        self._load()
        if dt.date.today() != self._base_day:
            self._oi_base, self._base_day = {}, dt.date.today()
        exps = self.expiries()
        expiry = expiry if expiry in exps else exps[0]
        chain = self._opts[self._opts["exp"] == dt.datetime.strptime(expiry, "%d-%b-%Y").date()]

        spot = spot_prev = None
        day = {}
        if self._spot_code:
            q = self._quotes([self._spot_code]).get(self._spot_code, {})
            spot = self._num(q.get("live_price", q.get("ltp"))) or None
            spot_prev = self._num(q.get("prev_close")) or None
            day = {k: self._num(q.get(f"day_{k}")) or None for k in ("open", "high", "low")}

        strikes = sorted(chain["strike"].unique())
        if spot is None:  # fallback: middle of the chain, refined after quotes arrive
            spot = strikes[len(strikes) // 2]
        atm_i = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
        keep = set(strikes[max(0, atm_i - self.n): atm_i + self.n + 1])
        chain = chain[chain["strike"].isin(keep)]
        quotes = self._quotes(chain["code"].tolist())

        rows = []
        for _, c in chain.iterrows():
            q = quotes.get(c["code"])
            if not q:
                continue
            ltp = self._num(q.get("live_price", q.get("ltp")))
            prev = self._num(q.get("prev_close", q.get("close")))
            oi = self._num(q.get("oi", q.get("open_interest")))
            self._oi_base.setdefault(c["code"], oi)
            book = self._depth(q, c["code"])
            agg = book.get("aggregate") or {}
            levels = book.get("depth") or []
            best = levels[0] if levels and isinstance(levels[0], dict) else {}
            lot = c["lot"] or 1
            # `open_interest_change` is the % change vs yesterday's OI; turn it into contracts.
            oi_pct = q.get("open_interest_change")
            if oi_pct is not None and self._num(oi_pct, None) not in (None, -100.0):
                oi_chg = oi - oi / (1 + self._num(oi_pct) / 100)
            else:  # fall back to change since this app's first snapshot
                oi_chg = oi - self._oi_base[c["code"]]
            chg = self._num(q.get("day_change"), None)
            pchg = self._num(q.get("day_change_percentage"), None)
            rows.append({
                "type": c["type"], "strike": c["strike"], "expiry": expiry,
                "ltp": ltp,
                "chg": chg if chg is not None else (ltp - prev if prev else 0),
                "pchg": pchg if pchg is not None else ((ltp - prev) / prev * 100 if prev else 0),
                "volume": self._num(q.get("volume")) / lot,  # units -> contracts
                "oi": oi / lot, "oi_chg": round(oi_chg / lot),
                "iv": float("nan"),
                "buy_qty": self._num(agg.get("total_buy")),
                "sell_qty": self._num(agg.get("total_sell")),
                "bid_qty": self._num((best.get("buy") or {}).get("quantity")),
                "ask_qty": self._num((best.get("sell") or {}).get("quantity")),
            })
        df = pd.DataFrame(rows, columns=COLUMNS)

        if not self._spot_code and not df.empty:
            # Put-call parity estimate: spot ≈ K + CE − PE at the strike where they're closest
            p = df.pivot_table(index="strike", columns="type", values="ltp").dropna()
            if not p.empty:
                k = (p["CE"] - p["PE"]).abs().idxmin()
                spot = round(k + p.loc[k, "CE"] - p.loc[k, "PE"], 2)

        meta = {"spot": spot, "spot_prev": spot_prev, "spot_open": day.get("open"), "spot_high": day.get("high"),
                "spot_low": day.get("low"), "expiries": exps, "expiry": expiry, "source": "INDmoney",
                "timestamp": dt.datetime.now(_IST).strftime("%d-%b-%Y %H:%M:%S")}
        return df, meta
