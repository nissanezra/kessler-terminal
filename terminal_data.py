"""
Data engine for the terminal app: fundamentals, price history, company
financials, news, and technical indicators. All sources are free / no-key:

  * Fundamentals  -> CNBC quote webservice (fund=1)
  * Daily history -> StockAnalysis.com (equities/ETFs) · Binance (crypto)
  * Financials    -> SEC EDGAR XBRL company facts
  * News          -> free RSS feeds
"""

import asyncio
import html as _html
import json
import math
import re
import ssl
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import aiohttp

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
SEC_UA = {"User-Agent": "markets-dashboard personal use contact@example.com"}

CRYPTO = {"BTC": "btcusdt", "ETH": "ethusdt", "SOL": "solusdt", "XRP": "xrpusdt",
          "DOGE": "dogeusdt", "ADA": "adausdt", "AVAX": "avaxusdt", "LINK": "linkusdt",
          "BNB": "bnbusdt", "MATIC": "maticusdt", "DOT": "dotusdt", "LTC": "ltcusdt"}


def is_crypto(ticker):
    t = ticker.upper().replace("-USD", "").replace("USDT", "")
    return t in CRYPTO


def binance_pair(ticker):
    t = ticker.upper().replace("-USD", "").replace("USDT", "")
    return CRYPTO.get(t, t.lower() + "usdt")


# ---------------------------------------------------------------------------
# Fundamentals (CNBC)
# ---------------------------------------------------------------------------

CNBC_URL = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"

# CNBC field -> friendly label, for the detail view
FUND_FIELDS = [
    ("name", "Name"), ("exchange", "Exchange"), ("last", "Last"),
    ("change", "Change"), ("change_pct", "Change %"),
    ("open", "Open"), ("high", "Day High"), ("low", "Day Low"),
    ("yrhiprice", "52wk High"), ("yrloprice", "52wk Low"),
    ("volume_alt", "Volume"), ("tendayavgvol", "10d Avg Vol"),
    ("mktcapView", "Market Cap"), ("pe", "P/E (ttm)"), ("fpe", "P/E (fwd)"),
    ("eps", "EPS (ttm)"), ("feps", "EPS (fwd)"), ("psales", "Price/Sales"),
    ("revenuettm", "Revenue (ttm)"), ("GROSMGNTTM", "Gross Margin"),
    ("NETPROFTTM", "Net Margin"), ("ROETTM", "ROE"), ("DEBTEQTYQ", "Debt/Equity"),
    ("TTMEBITD", "EBITDA (ttm)"), ("beta", "Beta"),
    ("dividend", "Dividend"), ("dividendyield", "Div Yield"),
    ("sharesout", "Shares Out"),
]


async def fetch_fundamentals(session, ticker):
    params = {"symbols": ticker.upper(), "requestMethod": "itv", "noform": "1",
              "fund": "1", "exthrs": "1", "output": "json"}
    async with session.get(CNBC_URL, params=params, headers=UA,
                           timeout=aiohttp.ClientTimeout(total=10)) as r:
        data = await r.json(content_type=None)
    items = data.get("FormattedQuoteResult", {}).get("FormattedQuote", [])
    if not items or items[0].get("last") is None:
        return None
    q = items[0]
    out = {"_symbol": q.get("symbol", ticker.upper()),
           "_changetype": q.get("changetype", "")}
    for key, label in FUND_FIELDS:
        if key in q and q[key] not in (None, ""):
            out[label] = str(q[key])
    return out


# ---------------------------------------------------------------------------
# Price history
# ---------------------------------------------------------------------------

SA_URL = "https://stockanalysis.com/api/symbol/s/{t}/history"
BINANCE_KLINES = "https://data-api.binance.vision/api/v3/klines"
NASDAQ_CHART = "https://api.nasdaq.com/api/quote/{t}/chart"
NASDAQ_HDR = {"User-Agent": "Mozilla/5.0", "Accept": "application/json",
              "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"}
# Nasdaq's Akamai edge 403s Python's default TLS handshake (curl/browsers pass). A
# browser-style TLS 1.2 cipher list changes the fingerprint enough to get through.
# Pass ssl=NASDAQ_SSL on every api.nasdaq.com request.
# Circuit breaker: since Dec 2026 Nasdaq often hangs non-browser clients until the
# timeout. After one failure, skip Nasdaq for 15 min so nothing stalls on it repeatedly.
_NASDAQ_DOWN = {"until": 0.0}


def nasdaq_down():
    return time.time() < _NASDAQ_DOWN["until"]


def nasdaq_failed():
    _NASDAQ_DOWN["until"] = time.time() + 900


NASDAQ_SSL = ssl.create_default_context()
NASDAQ_SSL.set_ciphers("ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:"
                       "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:"
                       "ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305")

TF_ORDER = ["1D", "1W", "1M", "3M", "6M", "1Y", "5Y", "10Y", "ALL"]

# crypto (Binance): timeframe -> (interval, limit)
BINANCE_TF = {"1D": ("5m", 288), "1W": ("1h", 168), "1M": ("4h", 180),
              "3M": ("1d", 90), "6M": ("1d", 180), "1Y": ("1d", 365),
              "5Y": ("1w", 260), "10Y": ("1w", 520), "ALL": ("1w", 1000)}
# stocks (StockAnalysis): timeframe -> (api_range, tail) ; tail slices the result
SA_TF = {"1W": ("3M", 5), "1M": ("3M", 22), "3M": ("3M", None), "6M": ("6M", None),
         "1Y": ("1Y", None), "5Y": ("5Y", None), "10Y": ("10Y", None),
         "ALL": ("10Y", None)}


def _intraday_label(interval):
    return ("m" in interval or "h" in interval)


async def _binance_hist(session, ticker, tf):
    interval, limit = BINANCE_TF.get(tf, ("1d", 365))
    params = {"symbol": binance_pair(ticker).upper(), "interval": interval, "limit": limit}
    async with session.get(BINANCE_KLINES, params=params,
                           timeout=aiohttp.ClientTimeout(total=10)) as r:
        rows = await r.json(content_type=None)
    fmt = "%m-%d %H:%M" if _intraday_label(interval) else "%Y-%m-%d"
    bars = []
    for k in rows:
        t = datetime.utcfromtimestamp(k[0] / 1000).strftime(fmt)
        bars.append({"t": t, "o": float(k[1]), "h": float(k[2]),
                     "l": float(k[3]), "c": float(k[4])})
    return bars


async def _binance_custom(session, ticker, fromdate, todate):
    start = int(datetime.strptime(fromdate, "%Y-%m-%d").timestamp() * 1000)
    end = int(datetime.strptime(todate, "%Y-%m-%d").timestamp() * 1000)
    interval = "1d" if (end - start) / 86_400_000 <= 1000 else "1w"
    params = {"symbol": binance_pair(ticker).upper(), "interval": interval,
              "startTime": start, "endTime": end, "limit": 1000}
    async with session.get(BINANCE_KLINES, params=params,
                           timeout=aiohttp.ClientTimeout(total=10)) as r:
        rows = await r.json(content_type=None)
    return [{"t": datetime.utcfromtimestamp(k[0] / 1000).strftime("%Y-%m-%d"),
             "o": float(k[1]), "h": float(k[2]), "l": float(k[3]), "c": float(k[4])}
            for k in rows]


async def _sa_hist(session, ticker, sarange, tail=None):
    params = {"range": sarange, "period": "Daily"}
    async with session.get(SA_URL.format(t=ticker.upper()), params=params,
                           headers=UA, timeout=aiohttp.ClientTimeout(total=10)) as r:
        data = await r.json(content_type=None)
    out = []
    for b in data.get("data", []):
        try:
            out.append({"t": b["t"][:10], "o": float(b["o"]), "h": float(b["h"]),
                        "l": float(b["l"]), "c": float(b["c"])})
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b["t"])   # StockAnalysis returns newest-first
    return out[-tail:] if tail else out


async def _nasdaq_chart(session, ticker, params):
    """GET the Nasdaq chart, trying stock then ETF asset class. Returns raw points."""
    for ac in ("stocks", "etf"):
        try:
            async with session.get(NASDAQ_CHART.format(t=ticker.upper()),
                                   params={**params, "assetclass": ac}, headers=NASDAQ_HDR, ssl=NASDAQ_SSL,
                                   timeout=aiohttp.ClientTimeout(total=15)) as r:
                data = await r.json(content_type=None)
        except Exception:
            continue
        pts = ((data or {}).get("data") or {}).get("chart") or []
        if pts:
            return pts
    return []


async def _nasdaq_intraday(session, ticker):
    bars = []
    for p in await _nasdaq_chart(session, ticker, {}):
        try:
            t = p["z"]["dateTime"].replace(" ET", "")
            bars.append({"t": t, "c": float(p["y"])})
        except (KeyError, TypeError, ValueError):
            continue
    return bars


async def _nasdaq_daily(session, ticker, fromdate, todate):
    bars = []
    for p in await _nasdaq_chart(session, ticker, {"fromdate": fromdate, "todate": todate}):
        try:
            z = p.get("z", {})
            raw = p["z"]["dateTime"]
            try:                                  # normalise M/D/YYYY -> YYYY-MM-DD
                label = datetime.strptime(raw, "%m/%d/%Y").strftime("%Y-%m-%d")
            except ValueError:
                label = raw
            bars.append({"t": label, "c": float(p["y"]),
                         "o": float(z.get("open", p["y"])), "h": float(z.get("high", p["y"])),
                         "l": float(z.get("low", p["y"]))})
        except (KeyError, TypeError, ValueError):
            continue
    return bars


# Index aliases. kind "nasdaq" = real index level via Nasdaq; "proxy" = an ETF that
# tracks it (Dow/S&P/Russell have no free index-level feed). Optional 4th element is a
# SCALE so the proxy chart reads at index level (DIA is ~1/100 of the Dow, SPY ~1/10 of
# the S&P 500, IWM ~1/10 of the Russell 2000). label is shown.
INDEX_ALIAS = {
    "DOW": ("proxy", "DIA", "DOW JONES · DIA", 100), "DJIA": ("proxy", "DIA", "DOW JONES · DIA", 100),
    "DJI": ("proxy", "DIA", "DOW JONES · DIA", 100), ".DJI": ("proxy", "DIA", "DOW JONES · DIA", 100),
    "INDU": ("proxy", "DIA", "DOW JONES · DIA", 100),
    "SPX": ("proxy", "SPY", "S&P 500 · SPY", 10), "SP500": ("proxy", "SPY", "S&P 500 · SPY", 10),
    "GSPC": ("proxy", "SPY", "S&P 500 · SPY", 10), ".SPX": ("proxy", "SPY", "S&P 500 · SPY", 10),
    "SPX500": ("proxy", "SPY", "S&P 500 · SPY", 10),
    "RUT": ("proxy", "IWM", "RUSSELL 2000 · IWM", 10), ".RUT": ("proxy", "IWM", "RUSSELL 2000 · IWM", 10),
    "RUSSELL": ("proxy", "IWM", "RUSSELL 2000 · IWM", 10),
    "NASDAQ": ("nasdaq", "COMP", "NASDAQ COMPOSITE"),
    "COMP": ("nasdaq", "COMP", "NASDAQ COMPOSITE"),
    "IXIC": ("nasdaq", "COMP", "NASDAQ COMPOSITE"), ".IXIC": ("nasdaq", "COMP", "NASDAQ COMPOSITE"),
    "NASDAQCOMP": ("nasdaq", "COMP", "NASDAQ COMPOSITE"),
    "NDX": ("nasdaq", "NDX", "NASDAQ 100"), "NASDAQ100": ("nasdaq", "NDX", "NASDAQ 100"),
    "SOX": ("nasdaq", "SOX", "PHLX SEMICONDUCTOR"), "SOXX": ("nasdaq", "SOX", "PHLX SEMICONDUCTOR"),
}

_TF_DAYS = {"1D": 14, "1W": 14, "1M": 35, "3M": 100, "6M": 190, "1Y": 380,
            "5Y": 1900, "10Y": 3800}


def resolve_index(ticker):
    return INDEX_ALIAS.get(ticker.upper())


# ---- FRED rate / yield charting (Fed funds, Treasury yields, curve spreads) ----
FRED_OBS = "https://api.stlouisfed.org/fred/series/observations"
_FRED_KEY = None


def _fred_key():
    global _FRED_KEY
    if _FRED_KEY is None:
        import os
        from pathlib import Path
        _FRED_KEY = os.environ.get("FRED_API_KEY", "").strip()
        if not _FRED_KEY:
            f = Path(__file__).resolve().parent / ".fred_key"
            _FRED_KEY = f.read_text().strip() if f.exists() else ""
    return _FRED_KEY


FRED_CHART = {
    # FDTR = Bloomberg's fed funds ticker (charts the effective rate, like the rest)
    "FDTR": ("DFF", "FED FUNDS RATE %"),
    "FEDFUNDS": ("DFF", "FED FUNDS RATE %"), "FFR": ("DFF", "FED FUNDS RATE %"),
    "DFF": ("DFF", "FED FUNDS RATE %"), "FED": ("DFF", "FED FUNDS RATE %"),
    "SOFR": ("SOFR", "SOFR %"),
    "US1M": ("DGS1MO", "US 1M YIELD %"), "US3M": ("DGS3MO", "US 3M YIELD %"),
    "US6M": ("DGS6MO", "US 6M YIELD %"), "US1Y": ("DGS1", "US 1Y YIELD %"),
    "US2Y": ("DGS2", "US 2Y YIELD %"), "US3Y": ("DGS3", "US 3Y YIELD %"),
    "US5Y": ("DGS5", "US 5Y YIELD %"), "US7Y": ("DGS7", "US 7Y YIELD %"),
    "US10Y": ("DGS10", "US 10Y YIELD %"), "US20Y": ("DGS20", "US 20Y YIELD %"),
    "US30Y": ("DGS30", "US 30Y YIELD %"),
    "2S10S": ("T10Y2Y", "2s10s SPREAD %"), "10Y2Y": ("T10Y2Y", "2s10s SPREAD %"),
    "10Y3M": ("T10Y3M", "10Y-3M SPREAD %"),
    # --- credit spreads (ICE BofA OAS, shown in bps) ---
    "HY": ("BAMLH0A0HYM2", "HY OAS (bps)"), "HYOAS": ("BAMLH0A0HYM2", "HY OAS (bps)"),
    "IG": ("BAMLC0A0CM", "IG OAS (bps)"), "IGOAS": ("BAMLC0A0CM", "IG OAS (bps)"),
    "CCC": ("BAMLH0A3HYC", "CCC OAS (bps)"), "CCCOAS": ("BAMLH0A3HYC", "CCC OAS (bps)"),
    "EMOAS": ("BAMLEMCBPIOAS", "EM OAS (bps)"),
    # deep-history credit spread (Moody's Baa − 10Y, since 1986, no license limit)
    "CREDIT": ("BAA10Y", "Baa CREDIT SPREAD (bps)"),
    "BAASPREAD": ("BAA10Y", "Baa CREDIT SPREAD (bps)"),
    "AAASPREAD": ("AAA10Y", "Aaa SPREAD (bps)"),
    # --- credit stress: loan delinquency & charge-off rates (Fed, quarterly) ---
    "DELINQ": ("DRALACBS", "DELINQUENCY · ALL LOANS %"),
    "DELINQ-ALL": ("DRALACBS", "DELINQUENCY · ALL LOANS %"),
    "DELINQ-CRE": ("DRCRELEXFACBS", "DELINQUENCY · CRE %"),
    "CRE-DELINQ": ("DRCRELEXFACBS", "DELINQUENCY · CRE %"),
    "DELINQ-MORT": ("DRSFRMACBS", "DELINQUENCY · SF MORTGAGE %"),
    "DELINQ-MTG": ("DRSFRMACBS", "DELINQUENCY · SF MORTGAGE %"),
    "DELINQ-CC": ("DRCCLACBS", "DELINQUENCY · CREDIT CARD %"),
    "DELINQ-CONS": ("DRCLACBS", "DELINQUENCY · CONSUMER %"),
    "DELINQ-BIZ": ("DRBLACBS", "DELINQUENCY · BUSINESS %"),
    "CHARGEOFF": ("CORALACBS", "CHARGE-OFF · ALL LOANS %"),
    "CHARGEOFF-ALL": ("CORALACBS", "CHARGE-OFF · ALL LOANS %"),
    "CHARGEOFF-CC": ("CORCCACBS", "CHARGE-OFF · CREDIT CARD %"),
    "CHARGEOFF-CRE": ("CORCREXFACBS", "CHARGE-OFF · CRE %"),
    # --- BLS economic data (via FRED; CPI/PCE/wages YoY %, payrolls MoM Δ) ---
    "CPI": ("CPIAUCSL", "CPI YoY %"), "INFLATION": ("CPIAUCSL", "CPI YoY %"),
    "CORECPI": ("CPILFESL", "CORE CPI YoY %"),
    "PCE": ("PCEPI", "PCE YoY %"), "COREPCE": ("PCEPILFE", "CORE PCE YoY %"),
    "WAGES": ("CES0500000003", "AVG HOURLY EARNINGS YoY %"),
    "UNEMPLOYMENT": ("UNRATE", "UNEMPLOYMENT %"), "UNRATE": ("UNRATE", "UNEMPLOYMENT %"),
    "PAYROLLS": ("PAYEMS", "NONFARM PAYROLLS MoM (k)"),
    "NFP": ("PAYEMS", "NONFARM PAYROLLS MoM (k)"), "JOBS": ("PAYEMS", "NONFARM PAYROLLS MoM (k)"),
    # --- housing: S&P CoreLogic Case-Shiller (monthly, ~2mo lag; national since 1987) ---
    # level chart = NSA national index; YoY variant rides the SA series so the two can
    # carry different FRED_UNITS (units are keyed per series id, not per ticker)
    "CASESHILLER": ("CSUSHPINSA", "CASE-SHILLER NATIONAL HOME PRICE INDEX"),
    "CASE": ("CSUSHPINSA", "CASE-SHILLER NATIONAL HOME PRICE INDEX"),
    "HOMES": ("CSUSHPINSA", "CASE-SHILLER NATIONAL HOME PRICE INDEX"),
    "HPI": ("CSUSHPINSA", "CASE-SHILLER NATIONAL HOME PRICE INDEX"),
    "CASESHILLER-YOY": ("CSUSHPISA", "CASE-SHILLER HOME PRICES YoY %"),
    "HPI-YOY": ("CSUSHPISA", "CASE-SHILLER HOME PRICES YoY %"),
    "HOMES-YOY": ("CSUSHPISA", "CASE-SHILLER HOME PRICES YoY %"),
    "CS20": ("SPCS20RSA", "CASE-SHILLER 20-CITY INDEX"),
}

FRED_UNITS = {
    "CPIAUCSL": "pc1", "CPILFESL": "pc1", "PCEPI": "pc1", "PCEPILFE": "pc1",
    "CES0500000003": "pc1", "PAYEMS": "chg", "CSUSHPISA": "pc1",
}


def resolve_fred(ticker):
    return FRED_CHART.get(ticker.upper())


async def _fred_hist(session, series_id, tf, custom=None):
    key = _fred_key()
    if not key:
        return []
    if custom:
        start, end = custom
    else:
        start = ("1950-01-01" if tf == "ALL"
                 else (datetime.now() - timedelta(days=_TF_DAYS.get(tf, 380))).strftime("%Y-%m-%d"))
        end = datetime.now().strftime("%Y-%m-%d")
    params = {"series_id": series_id, "api_key": key, "file_type": "json",
              "observation_start": start, "observation_end": end, "sort_order": "asc",
              "units": FRED_UNITS.get(series_id, "lin")}   # pc1 = YoY%, chg = MoM change
    async with session.get(FRED_OBS, params=params,
                           timeout=aiohttp.ClientTimeout(total=15)) as r:
        data = await r.json(content_type=None)
    mult = 100.0 if series_id.startswith("BAML") or series_id in ("BAA10Y", "AAA10Y") else 1.0
    bars = []
    for o in data.get("observations", []):
        v = o.get("value")
        if v in (".", "", None):
            continue
        try:
            bars.append({"t": o["date"], "c": float(v) * mult})
        except (ValueError, KeyError):
            continue
    return bars


# ---- TreasuryDirect auction results (free, public) ----
TD_AUCTIONS = "https://www.treasurydirect.gov/TA_WS/securities/auctioned"


async def fetch_auctions(session, days=150, limit=25):
    """Recent US Treasury auction results (most recent first)."""
    async with session.get(TD_AUCTIONS, params={"days": str(days)},
                           timeout=aiohttp.ClientTimeout(total=15)) as r:
        data = await r.json(content_type=None)
    out = []
    for a in data:
        y = (a.get("highYield") or a.get("highInvestmentRate")
             or a.get("highDiscountRate") or a.get("interestRate") or "")
        out.append({
            "date": (a.get("auctionDate") or "")[:10],
            "type": a.get("securityType", ""),
            "term": a.get("securityTerm", ""),
            "yield": y,
            "btc": a.get("bidToCoverRatio", ""),
            "offering": a.get("offeringAmount", ""),
            "cusip": a.get("cusip", ""),
        })
    out.sort(key=lambda x: x["date"], reverse=True)
    return out[:limit]


async def _nasdaq_index_intraday(session, symbol):
    """Today's minute bars ("9:30 AM" labels) + the live index level."""
    async with session.get(NASDAQ_CHART.format(t=symbol), params={"assetclass": "index"},
                           headers=NASDAQ_HDR, ssl=NASDAQ_SSL,
                           timeout=aiohttp.ClientTimeout(total=15)) as r:
        data = ((await r.json(content_type=None)) or {}).get("data") or {}
    bars = []
    for p in data.get("chart") or []:
        try:
            bars.append({"t": p["z"]["dateTime"].replace(" ET", ""), "c": float(p["y"])})
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    try:
        live = float(str(data.get("lastSalePrice", "")).replace(",", ""))
    except ValueError:
        live = None
    return bars, live


async def _nasdaq_index_hist(session, symbol, tf, custom=None):
    if tf == "1D" and not custom:
        return (await _nasdaq_index_intraday(session, symbol))[0]
    if custom:
        fromdate, today = custom
    else:
        fromdate = ("1970-01-01" if tf == "ALL"
                    else (datetime.now() - timedelta(days=_TF_DAYS.get(tf, 380))).strftime("%Y-%m-%d"))
        today = datetime.now().strftime("%Y-%m-%d")
    async with session.get(NASDAQ_CHART.format(t=symbol),
                           params={"assetclass": "index", "fromdate": fromdate, "todate": today},
                           headers=NASDAQ_HDR, ssl=NASDAQ_SSL,
                           timeout=aiohttp.ClientTimeout(total=15)) as r:
        data = await r.json(content_type=None)
    bars = []
    for p in ((data or {}).get("data", {}) or {}).get("chart") or []:
        try:
            raw = p["z"]["dateTime"]
            try:
                label = datetime.strptime(raw, "%m/%d/%Y").strftime("%Y-%m-%d")
            except ValueError:
                label = raw
            bars.append({"t": label, "c": float(p["y"])})
        except (KeyError, TypeError, ValueError):
            continue
    # Nasdaq stamps YESTERDAY's close onto today's daily bar during the session, so the
    # chart would end flat at yesterday. Put the live index level on today's point.
    if bars and not custom and datetime.now().weekday() < 5:
        try:
            live = (await _nasdaq_index_intraday(session, symbol))[1]
        except Exception:
            live = None
        if live:
            if bars[-1]["t"] == today:
                bars[-1]["c"] = live
            elif bars[-1]["t"] < today:
                bars.append({"t": today, "c": live})
    return bars


# CNBC's own chart API (webql-redesign.cnbcfm.com — note .cnbcfm.com, not .cnbc.com)
# serves daily history for every symbol CNBC quotes: cash indices (".TRAN", ".DXY",
# ".GDAXI" and the other world indices), index futures ("@DJ.1", "@ND.1") and Treasury
# futures ("@TU.1"…) — none of which StockAnalysis/Nasdaq carry. Identity symbol map.
CNBC_CHART = "https://webql-redesign.cnbcfm.com/graphql"
_CNBC_HASH = "9e1670c29a10707c417a1efd327d4b2b1d456b77f1426e7e84fb7d399416bb6b"
# CNBC's timeRange tokens over-deliver (1Y≈2yr daily, 5Y≈10yr weekly); we fetch a token
# that comfortably covers the window, then trim to the requested timeframe below.
# Tokens: 1M≈1yr daily, 3M≈2yr daily, 6M≈3yr daily, 1Y≈2yr daily, 5Y≈10yr weekly, ALL=coarse.
# "1Y" intermittently returns 0 bars (Dec 2026), so lead with "3M" (same 2yr daily) and,
# if a token comes back empty, try the alternates that cover the same window.
_CNBC_TF = {"1D": "1D", "1W": "3M", "1M": "3M", "3M": "3M", "6M": "3M", "1Y": "3M",
            "5Y": "5Y", "10Y": "5Y", "ALL": "ALL"}
_CNBC_ALT = {"1D": ["5D"], "3M": ["1Y", "6M"], "6M": ["3M"], "5Y": ["ALL"], "ALL": ["5Y"]}


async def _cnbc_hist(session, symbol, tf="1Y", custom=None):
    """Daily (or 1D intraday) history for a CNBC-native index/futures symbol."""
    if custom:
        # Pick a token WIDE enough to cover the requested window, then filter below.
        # ("5Y" only reaches ~10yr, so a 1981-start range needs "ALL".)
        # The token is chosen by how far back the window STARTS (each token reaches back
        # from today), not by the window's length: 2007-2009 needs "ALL".
        frm, to = custom
        try:
            back = (datetime.now() - datetime.fromisoformat(frm)).days / 365.25
        except Exception:
            back = 2
        time_range = "3M" if back <= 1.9 else "6M" if back <= 2.9 else "5Y" if back <= 9.5 else "ALL"
    else:
        time_range = _CNBC_TF.get(tf, "1Y")
    params = {"operationName": "getQuoteChartData",
              "variables": json.dumps({"symbol": symbol, "timeRange": time_range}),
              "extensions": json.dumps(
                  {"persistedQuery": {"version": 1, "sha256Hash": _CNBC_HASH}})}
    pbars = []
    # CNBC occasionally 200s with 0 bars: retry the token once, then its alternates
    tokens = [time_range, time_range] + _CNBC_ALT.get(time_range, [])
    for attempt, tok in enumerate(tokens):
        params["variables"] = json.dumps({"symbol": symbol, "timeRange": tok})
        try:
            async with session.get(CNBC_CHART, params=params, headers=UA,
                                   timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 200:
                    d = await r.json(content_type=None)
                    pbars = (((d.get("data") or {}).get("chartData") or {})
                             .get("priceBars")) or []
                    if pbars:
                        break
        except Exception:
            pass
        if attempt == 0:                           # brief pause before the same-token retry
            await asyncio.sleep(0.4)
    intraday = (tf == "1D")

    def _num(v):                                    # yields come as "4.641%"; strip it
        return float(str(v).replace(",", "").rstrip("%"))

    bars = []
    for b in pbars:
        tt = str(b.get("tradeTime") or "")
        if len(tt) < 8 or b.get("close") in (None, ""):
            continue
        try:
            o, h, lo, c = _num(b["open"]), _num(b["high"]), _num(b["low"]), _num(b["close"])
        except (TypeError, ValueError, KeyError):
            continue
        if intraday:
            try:
                label = datetime.strptime(tt[:12], "%Y%m%d%H%M").strftime("%I:%M %p")
            except ValueError:
                continue
            bars.append({"t": label, "day": tt[:8], "o": o, "h": h, "l": lo, "c": c})
        else:
            bars.append({"t": f"{tt[0:4]}-{tt[4:6]}-{tt[6:8]}", "o": o, "h": h, "l": lo, "c": c})
    if intraday:
        # CNBC's 1D token returns ~3 days of minute bars; keep only the latest day so the
        # intraday chart doesn't stack multiple sessions onto today's date.
        if bars:
            lastday = bars[-1]["day"]
            bars = [{k: v for k, v in b.items() if k != "day"}
                    for b in bars if b["day"] == lastday]
        return bars
    if bars:                                       # CNBC can return the current day twice
        _seen = {}                                 # (live session + settled close) — keep the
        for b in bars:                             # latest; a duplicate date blanks the chart
            _seen[b["t"]] = b
        bars = list(_seen.values())
    if custom:                                    # warmup / custom date window
        frm, to = custom
        return [b for b in bars if frm <= b["t"] <= to]
    days = _TF_DAYS.get(tf)                        # trim to the requested timeframe
    if days and bars:
        cutoff = (datetime.fromisoformat(bars[-1]["t"])
                  - timedelta(days=days)).strftime("%Y-%m-%d")
        bars = [b for b in bars if b["t"] >= cutoff]
    return bars


_CNBC_INDEX = {"COMP": ".IXIC", "NDX": ".NDX", "SOX": ".SOX"}


async def _sa_custom(session, ticker, frm, to):
    """Daily bars for a date window from StockAnalysis (fast, reliable), using the
    smallest range token that reaches back to `frm`; CNBC for anything past 10 years."""
    try:
        back = (datetime.now() - datetime.fromisoformat(frm)).days / 365.25
    except ValueError:
        back = 1
    bars = []
    if back <= 9.9:
        try:
            bars = await _sa_hist(session, ticker, "1Y" if back <= 0.95 else "5Y" if back <= 4.9 else "10Y")
        except Exception:
            bars = []
        bars = [b for b in bars if frm <= b["t"] <= to]
    if not bars:
        bars = await _cnbc_hist(session, ticker, "1Y", (frm, to))
    return bars


async def fetch_history(session, ticker, tf="1Y", custom=None):
    """Return list of bars (dicts with t label and c close; o/h/l when available).

    tf is one of TF_ORDER. `custom=(fromdate, todate)` overrides tf with a daily
    range (YYYY-MM-DD)."""
    # US Treasury cash yields (US3M…US30Y): CNBC carries the CURRENT yield and intraday
    # bars, whereas FRED's DGS-series lag a business day and have no 1D. Use CNBC so the
    # chart shows today's yield and 1D works. (FRED still serves fed funds / spreads.)
    if re.fullmatch(r"US\d+[MY]", ticker.upper()):
        # CNBC carries today's yield + intraday but only ~a few years of history. For a
        # custom date window or ALL, use FRED's DGS series (decades of daily data) so deep
        # ranges (e.g. 2007-2009) aren't empty; standard/short ranges stay on CNBC so 1D
        # and today's live yield keep working.
        frd = resolve_fred(ticker.upper())
        if frd and (custom or tf == "ALL"):
            return await _fred_hist(session, frd[0], tf, custom)
        return await _cnbc_hist(session, ticker.upper(), tf, custom)
    fr = resolve_fred(ticker)
    if fr:
        return await _fred_hist(session, fr[0], tf, custom)
    idx = resolve_index(ticker)
    scale = 1
    if idx:
        kind, sym = idx[0], idx[1]
        if kind == "nasdaq":                      # Nasdaq now blocks non-browsers -> CNBC
            return await _cnbc_hist(session, _CNBC_INDEX.get(sym, "." + sym), tf, custom)
        scale = idx[3] if len(idx) > 3 else 1     # proxy ETF -> index-level scale (DIA*100 etc.)
        ticker = sym   # proxy ETF -> fetch like a normal stock below
    elif ticker[:1] in (".", "@") or ticker.upper().endswith(_FOREIGN_SUFFIXES):
        return await _cnbc_hist(session, ticker, tf, custom)   # CNBC index/futures/foreign
    if custom:
        # ticker is already index-resolved above (nasdaq returned, proxy -> ETF symbol)
        if is_crypto(ticker):
            bars = await _binance_custom(session, ticker, custom[0], custom[1])
        else:
            bars = await _sa_custom(session, ticker, custom[0], custom[1])
    elif is_crypto(ticker):
        bars = await _binance_hist(session, ticker, tf)
    elif tf == "1D":
        # CNBC minute bars; keep 4:00 AM on (CNBC also carries the overnight session)
        bars = [b for b in await _cnbc_hist(session, ticker, "1D")
                if datetime.strptime(b["t"], "%I:%M %p").hour >= 4]
    elif tf == "ALL":
        # StockAnalysis daily caps at 10Y; prepend CNBC's coarse full history before that
        bars = await _sa_hist(session, ticker, "10Y")
        try:
            old = await _cnbc_hist(session, ticker, "ALL")
        except Exception:
            old = []
        if bars and old:
            bars = [b for b in old if b["t"] < bars[0]["t"]] + bars
        bars = bars or old
    else:
        sarange, tail = SA_TF.get(tf, ("1Y", None))
        bars = await _sa_hist(session, ticker, sarange, tail)
    if scale != 1 and bars:                       # scale the ETF proxy up to index level
        for b in bars:
            for k in ("o", "h", "l", "c"):
                if b.get(k) is not None:
                    b[k] = b[k] * scale
    return bars


# ---------------------------------------------------------------------------
# Company financials (SEC EDGAR)
# ---------------------------------------------------------------------------

_CIK_CACHE = {}
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
SEC_CONCEPT = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/{tax}/{c}.json"
ANNUAL_FORMS = ("10-K", "20-F", "40-F")   # US, foreign-private-issuer, Canadian

# Grouped into the three financial statements (rendered as separate tables).
STATEMENTS = [
    # Each line lists US-GAAP candidates first, then IFRS ("ifrs-full:") fallbacks
    # for foreign filers (20-F). First concept with data wins.
    ("INCOME STATEMENT", {
        "Revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax",
                    "Revenues", "SalesRevenueNet", "ifrs-full:Revenue"],
        "Gross Profit": ["GrossProfit", "ifrs-full:GrossProfit"],
        "Op. Income": ["OperatingIncomeLoss",
                       "ifrs-full:ProfitLossFromOperatingActivities"],
        "Net Income": ["NetIncomeLoss", "ifrs-full:ProfitLoss"],
        "Dil. EPS": ["EarningsPerShareDiluted", "ifrs-full:DilutedEarningsLossPerShare"],
    }),
    ("BALANCE SHEET", {
        "Assets": ["Assets", "ifrs-full:Assets"],
        "Liabilities": ["Liabilities", "ifrs-full:Liabilities"],
        "Equity": ["StockholdersEquity", "ifrs-full:Equity"],
        "Cash & Equiv.": ["CashAndCashEquivalentsAtCarryingValue",
                          "ifrs-full:CashAndCashEquivalents"],
        "Long-Term Debt": ["LongTermDebtNoncurrent", "LongTermDebt",
                           "ifrs-full:NoncurrentBorrowings"],
    }),
    ("CASH FLOW", {
        "Operating CF": ["NetCashProvidedByUsedInOperatingActivities",
                         "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
                         "ifrs-full:CashFlowsFromUsedInOperatingActivities"],
        "Investing CF": ["NetCashProvidedByUsedInInvestingActivities",
                         "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
                         "ifrs-full:CashFlowsFromUsedInInvestingActivities"],
        "Financing CF": ["NetCashProvidedByUsedInFinancingActivities",
                         "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
                         "ifrs-full:CashFlowsFromUsedInFinancingActivities"],
        "CapEx": ["PaymentsToAcquirePropertyPlantAndEquipment",
                  "PaymentsToAcquireProductiveAssets",
                  "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
        "Dividends Paid": ["PaymentsOfDividendsCommonStock", "PaymentsOfDividends",
                           "ifrs-full:DividendsPaidClassifiedAsFinancingActivities"],
        "Buybacks": ["PaymentsForRepurchaseOfCommonStock"],
    }),
]


async def _load_cik_map(session):
    if _CIK_CACHE:
        return _CIK_CACHE
    async with session.get(SEC_TICKERS, headers=SEC_UA,
                           timeout=aiohttp.ClientTimeout(total=12)) as r:
        data = await r.json(content_type=None)
    for row in data.values():
        _CIK_CACHE[row["ticker"].upper()] = row["cik_str"]
    return _CIK_CACHE


def _annual_year(it):
    """Return the data period's fiscal year for an annual fact, or None.

    SEC's `fy` is the FILING's fiscal year (comparatives share it), so we key by
    the period END date instead. Flows must span ~1 year; instants (balance
    sheet) are taken as-is.
    """
    end = it.get("end")
    if it.get("form") not in ANNUAL_FORMS or not end:
        return None
    start = it.get("start")
    if start and start != end:
        try:
            d0 = datetime.fromisoformat(start); d1 = datetime.fromisoformat(end)
        except ValueError:
            return None
        if not (350 <= (d1 - d0).days <= 380):   # annual flow only
            return None
    return int(end[:4])


def _partial_from_entries(entries, annual):
    """The current (in-progress) fiscal year from filed quarters, or None.
    Flows -> year-to-date cumulative from the latest 10-Q; instants (balance
    sheet) -> latest quarter-end value. Returns (year, value, n_quarters, is_flow)."""
    last_annual = max((y for y, _ in annual), default=None)
    flows = [e for e in entries if e.get("start")]
    if flows:
        qd = [e for e in flows if str(e.get("form", "")).startswith("10-Q")
              and e.get("fy") and e.get("end") and e.get("start")]
        if not qd:
            return None
        maxfy = max(e["fy"] for e in qd)

        def span(e):
            try:
                return (datetime.fromisoformat(e["end"]) - datetime.fromisoformat(e["start"])).days
            except ValueError:
                return 0
        e = max((x for x in qd if x["fy"] == maxfy), key=lambda x: (x["end"], span(x)))
        yr = int(e["end"][:4])
        if last_annual and yr <= last_annual:
            return None
        nq = {"Q1": 1, "Q2": 2, "Q3": 3, "FY": 4}.get(e.get("fp"))
        return (yr, e["val"], nq, True)
    ent = [e for e in entries if e.get("end")]
    if not ent:
        return None
    e = max(ent, key=lambda x: x["end"])
    yr = int(e["end"][:4])
    if last_annual and yr <= last_annual:
        return None
    return (yr, e["val"], None, False)


async def _concept_data(session, cik, candidates):
    """Return (annual_series, partial, ends), MERGED across all candidate tags.
    annual_series = sorted [(end_year, value)] (latest filing wins on collision);
    partial = the most-recent in-progress-year tuple across tags;
    ends = {end_year: period_end_iso_date} (latest filing wins), for pricing P/E."""
    best = {}            # end_year -> (filing_fy, value, end_date)
    best_partial = None  # (year, value, n_quarters, is_flow)
    for c in candidates:
        tax, concept = c.split(":", 1) if ":" in c else ("us-gaap", c)
        try:
            async with session.get(SEC_CONCEPT.format(cik=cik, tax=tax, c=concept),
                                   headers=SEC_UA,
                                   timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status != 200:
                    continue
                data = await r.json(content_type=None)
        except Exception:
            continue
        units = data.get("units", {})
        key = next(iter(units), None)
        if not key:
            continue
        entries = units[key]
        for it in entries:
            yr = _annual_year(it)
            if yr is None:
                continue
            ffy = it.get("fy") or yr
            if yr not in best or ffy > best[yr][0]:
                best[yr] = (ffy, it["val"], it.get("end"))
        p = _partial_from_entries(entries, [])   # validity checked after merge
        if p and (best_partial is None or p[0] > best_partial[0]
                  or (p[0] == best_partial[0] and (p[2] or 0) > (best_partial[2] or 0))):
            best_partial = p
    annual = sorted((yr, v) for yr, (ffy, v, _e) in best.items())
    ends = {yr: e for yr, (ffy, v, e) in best.items() if e}
    if best_partial and annual and best_partial[0] <= max(y for y, _ in annual):
        best_partial = None      # not actually a new in-progress year
    return annual, best_partial, ends


# StockAnalysis serves holdings from a SvelteKit "data" endpoint (their old JSON
# API returns 404). The payload is deduplicated: any integer is an index back into
# the same flat list, so a holding's fields must be dereferenced one level.
SA_ETF_HOLD = ("https://stockanalysis.com/etf/{t}/holdings/"
               "__data.json?x-sveltekit-invalidated=001")
NASDAQ_INST = "https://api.nasdaq.com/api/company/{t}/institutional-holdings"

_ETF_HOLD_CACHE: dict = {}          # ticker -> (epoch, holdings-or-None)
_ETF_HOLD_TTL = 6 * 3600           # holdings change slowly; cache 6h

# StockAnalysis tags a foreign holding with its exchange ("!etr/BAYN" = Bayer on XETRA).
# CNBC quotes/charts those with a "-CC" country suffix (BAYN-DE), so map exchange -> suffix
# and make the clickable symbol that CNBC-resolvable form. Unknown exchanges stay bare.
_EXCH_SUFFIX = {
    "etr": "-DE", "fra": "-DE", "ger": "-DE", "xetra": "-DE",       # Germany
    "lon": "-GB", "tyo": "-JP", "osl": "-NO", "sgx": "-SG", "asx": "-AU",
    "tsx": "-CA", "tsv": "-CA", "cve": "-CA", "epa": "-FR", "ams": "-NL",
    "ebr": "-BE", "swx": "-CH", "vtx": "-CH", "mil": "-IT", "bme": "-ES",
    "sto": "-SE", "cph": "-DK", "hel": "-FI", "lis": "-PT", "vie": "-AT",
}
# symbols ending in one of these are foreign -> chart them via CNBC history
_FOREIGN_SUFFIXES = tuple(sorted(set(_EXCH_SUFFIX.values())))


def _holding_symbols(raw):
    """(display, cnbc_symbol) from a StockAnalysis holdings symbol like '!etr/BAYN', '$DE'."""
    raw = (raw or "").strip()
    if raw.startswith("!"):                       # foreign: "!etr/BAYN"
        parts = raw[1:].split("/")
        tk = parts[-1]
        return tk, tk + _EXCH_SUFFIX.get(parts[0].lower(), "")
    return raw.lstrip("$"), raw.lstrip("$")       # US ("$DE"->DE) or already-suffixed


def _sa_deref_holdings(flat):
    """Pull the holdings list out of StockAnalysis' deduplicated data array."""
    if not isinstance(flat, list) or not flat or not isinstance(flat[0], dict):
        return None
    root = flat[0]
    if "holdings" not in root:
        return None
    hi = root["holdings"]
    idx_list = flat[hi] if isinstance(hi, int) else hi
    if not isinstance(idx_list, list):
        return None
    out = []
    for it in idx_list:
        obj = flat[it] if isinstance(it, int) else it
        if not isinstance(obj, dict):
            continue

        def field(k):
            v = obj.get(k)
            return flat[v] if isinstance(v, int) else v      # one level of indirection

        out.append({"n": field("n"), "s": field("s"),
                    "as": field("as"), "sh": field("sh")})
    return out or None


async def fetch_etf_holdings(session, ticker, top=15):
    """Top constituent holdings of an ETF (name, symbol, weight%). None if not an ETF."""
    key = ticker.upper()
    hit = _ETF_HOLD_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _ETF_HOLD_TTL:
        return hit[1][:top] if hit[1] else None
    result = None
    try:
        async with session.get(
                SA_ETF_HOLD.format(t=key),
                headers={**UA, "Referer": "https://stockanalysis.com/etf/%s/" % key},
                timeout=aiohttp.ClientTimeout(total=12)) as r:
            if r.status == 200:
                d = await r.json(content_type=None)
                hold = None
                for node in (d.get("nodes") or []):
                    if node.get("type") == "data":
                        hold = _sa_deref_holdings(node.get("data"))
                        if hold:
                            break
                if hold:
                    result = []
                    for h in hold:
                        disp, csym = _holding_symbols(h.get("s"))
                        result.append({"name": h.get("n"), "symbol": disp, "csym": csym,
                                       "weight": (h.get("as") or "").rstrip("%") or None,
                                       "shares": h.get("sh")})
    except Exception:
        result = None
    _ETF_HOLD_CACHE[key] = (time.time(), result)
    return result[:top] if result else None


# Business/fund description from StockAnalysis' profile page (same deduped SvelteKit
# payload as holdings). A stock lives under /stocks/, a fund under /etf/, so try both.
SA_DESC = "https://stockanalysis.com/{kind}/{t}/__data.json?x-sveltekit-invalidated=001"
_DESC_CACHE: dict = {}
_DESC_TTL = 24 * 3600           # profiles barely change; cache a day


def _sa_deref_description(flat):
    if not isinstance(flat, list) or not flat or not isinstance(flat[0], dict):
        return None
    di = flat[0].get("description")
    if di is None:
        return None
    v = flat[di] if isinstance(di, int) else di
    return v.strip() if isinstance(v, str) and v.strip() else None


_ETF_PE_CACHE = {}


async def fetch_etf_pe(session, etf):
    """Current P/E of an ETF's holdings, scraped from its StockAnalysis overview page
    (the "PE Ratio" row). Stands in for an index P/E (SPY -> S&P 500). Cached 30 min."""
    key = etf.upper()
    hit = _ETF_PE_CACHE.get(key)
    if hit and (time.time() - hit[0]) < 1800:
        return hit[1]
    pe = None
    try:
        async with session.get(f"https://stockanalysis.com/etf/{key.lower()}/",
                               headers={**UA, "Referer": "https://stockanalysis.com/"},
                               timeout=aiohttp.ClientTimeout(total=12)) as r:
            if r.status == 200:
                m = re.search(r"PE Ratio</td>\s*<td[^>]*>(.*?)</td>", await r.text(), re.S)
                if m:
                    v = re.sub(r"<[^>]+>", "", m.group(1)).strip()
                    pe = v if re.fullmatch(r"[0-9][0-9,.]*", v) else None
    except Exception:
        pe = None
    if pe:
        _ETF_PE_CACHE[key] = (time.time(), pe)
    return pe


async def fetch_description(session, ticker):
    """One-paragraph company/ETF description, or None if the profile has none."""
    key = ticker.upper()
    hit = _DESC_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _DESC_TTL:
        return hit[1]
    result = None
    for kind in ("stocks", "etf"):
        try:
            async with session.get(
                    SA_DESC.format(kind=kind, t=key),
                    headers={**UA, "Referer": "https://stockanalysis.com/"},
                    timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status != 200:
                    continue
                d = await r.json(content_type=None)
            for node in (d.get("nodes") or []):
                if node.get("type") == "data":
                    result = _sa_deref_description(node.get("data"))
                    if result:
                        break
            if result:
                break
        except Exception:
            continue
    _DESC_CACHE[key] = (time.time(), result)
    return result


# ---------------------------------------------------------------------------
# Option chains — FREE via Nasdaq (delayed ~15m, no login/account). Nasdaq gives
# bid/ask/last/volume/OI but no greeks, so we compute IV + greeks (Black-Scholes).
# ---------------------------------------------------------------------------
NASDAQ_OPT = "https://api.nasdaq.com/api/quote/{t}/option-chain"
_OPT_R = 0.045          # risk-free rate assumption for the greeks (approx short rate)
_OPT_CACHE: dict = {}   # symbol -> (epoch, chain); the chain is delayed anyway
_OPT_TTL = 45


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _npdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bs(cp, S, K, T, r, sigma):
    """Black-Scholes -> (price, delta, gamma, theta/day, vega/1%). cp = 'c' or 'p'."""
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return None
    sq = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sq)
    d2 = d1 - sigma * sq
    if cp == "c":
        price = S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
        delta = _ncdf(d1)
        theta = (-(S * _npdf(d1) * sigma) / (2 * sq)
                 - r * K * math.exp(-r * T) * _ncdf(d2)) / 365.0
    else:
        price = K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1)
        delta = _ncdf(d1) - 1.0
        theta = (-(S * _npdf(d1) * sigma) / (2 * sq)
                 + r * K * math.exp(-r * T) * _ncdf(-d2)) / 365.0
    gamma = _npdf(d1) / (S * sigma * sq)
    vega = S * _npdf(d1) * sq / 100.0
    return price, delta, gamma, theta, vega


def _implied_vol(cp, mkt, S, K, T, r):
    """Solve Black-Scholes for implied vol (Newton). None if it can't converge."""
    if not mkt or T <= 0 or S <= 0 or K <= 0:
        return None
    intrinsic = max(0.0, (S - K) if cp == "c" else (K - S))
    if mkt < intrinsic - 0.02:
        return None
    sigma = max(0.1, math.sqrt(2 * math.pi / T) * mkt / S)   # Brenner-Subrahmanyam seed
    for _ in range(24):
        res = _bs(cp, S, K, T, r, sigma)
        if not res:
            return None
        price, _d, _g, _t, vega = res
        diff = price - mkt
        if abs(diff) < 1e-4:
            return sigma
        dvds = vega * 100.0                    # dPrice/dSigma
        if dvds < 1e-8:
            break
        sigma -= diff / dvds
        sigma = min(max(sigma, 1e-4), 5.0)
    return sigma if 1e-4 < sigma < 5.0 else None


def _optnum(x):
    if x in (None, "--", "", "N/A"):
        return None
    try:
        return float(str(x).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _optint(x):
    v = _optnum(x)
    return int(v) if v is not None else None


def _opt_contract(cp, row, pfx, K, S, T):
    bid, ask = _optnum(row.get(pfx + "Bid")), _optnum(row.get(pfx + "Ask"))
    last = _optnum(row.get(pfx + "Last"))
    mid = (bid + ask) / 2 if (bid is not None and ask) else last
    iv = delta = gamma = theta = vega = None
    # greeks only where they're meaningful: near-the-money (0.5x–2x spot) with real
    # time value. Deep ITM/OTM are illiquid and their IV is just bid/ask noise.
    if mid and S and T > 0 and 0.4 * S <= K <= 2.6 * S:
        intrinsic = max(0.0, (S - K) if cp == "c" else (K - S))
        if mid - intrinsic > 0.05:
            sig = _implied_vol(cp, mid, S, K, T, _OPT_R)
            if sig and sig < 2.5:                  # reject implausible IV (>250% = noise)
                res = _bs(cp, S, K, T, _OPT_R, sig)
                if res:
                    _p, delta, gamma, theta, vega = res
                    iv = round(sig * 100, 1)
                    if vega is not None and vega < 0.02:   # too insensitive to vol -> IV
                        iv = gamma = theta = None          # is noise; keep the robust delta
    r3 = lambda v, n=3: round(v, n) if v is not None else None    # noqa: E731
    return {"symbol": None, "strike": K, "bid": bid, "ask": ask, "last": last,
            "mark": r3(mid, 2), "delta": r3(delta), "gamma": r3(gamma, 4),
            "theta": r3(theta), "vega": r3(vega), "iv": iv,
            "oi": _optint(row.get(pfx + "Openinterest")),
            "volume": _optint(row.get(pfx + "Volume")), "dte": round(T * 365)}


# Cboe's own delayed chain (cdn-api.cboe.com): free, no key, every expiration with the
# exchange's IV + greeks. Primary source since Nasdaq's bot filter started dropping
# non-browser clients (Dec 2026). Cloudflare needs the browser UA + cboe.com Origin/Referer.
CBOE_OPT = "https://cdn-api.cboe.com/api/global/delayed_quotes/options/{t}.json"
CBOE_HDR = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.cboe.com", "Referer": "https://www.cboe.com/"}
_CBOE_INDEX = {"SPX", "NDX", "RUT", "VIX", "DJX", "XSP", "OEX", "XND", "MRUT"}   # "_SPX" on Cboe


async def _cboe_option_chain(session, sym):
    """Calls for every live expiration from Cboe, in fetch_option_chain's shape; None on failure."""
    key = sym.lstrip(".$^")
    key = "_" + key if key in _CBOE_INDEX else key
    try:
        async with session.get(CBOE_OPT.format(t=quote(key)), headers=CBOE_HDR,
                               timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status != 200:
                return None
            j = await r.json(content_type=None)
            d = j.get("data") or {}
    except Exception:
        return None
    # Cboe only refreshes busy symbols: thin ones (GDXJ, SIL) can sit weeks old. Flag a
    # file whose last underlying trade is >4 days back so nobody reads it as current.
    asof = (d.get("last_trade_time") or j.get("timestamp") or "")[:10]
    try:
        stale = (datetime.now() - datetime.fromisoformat(asof)).days > 4
    except ValueError:
        stale = False
    opts = d.get("options") or []
    if not opts:
        return None
    today = datetime.now().strftime("%Y-%m-%d")
    exps = {}
    for o in opts:
        m = re.match(r"^(.*?)(\d{6})([CP])(\d{8})$", o.get("option") or "")
        if not m or m.group(3) != "C":           # the Options view shows CALLS only
            continue
        e = m.group(2)
        iso = f"20{e[:2]}-{e[2:4]}-{e[4:]}"
        if iso < today:                          # Cboe keeps just-expired series a few days
            continue
        K = int(m.group(4)) / 1000
        calls = exps.setdefault(iso, {})
        if K in calls:                           # SPX + SPXW share dates: keep the first
            continue
        bid, ask = _optnum(o.get("bid")), _optnum(o.get("ask"))
        last = _optnum(o.get("last_trade_price"))
        mid = (bid + ask) / 2 if (bid is not None and ask) else last
        iv = _optnum(o.get("iv"))
        r3 = lambda v, n=3: round(v, n) if v is not None else None    # noqa: E731
        calls[K] = {"symbol": o.get("option"), "strike": K, "bid": bid, "ask": ask, "last": last,
                    "mark": r3(mid, 2), "delta": r3(_optnum(o.get("delta"))),
                    "gamma": r3(_optnum(o.get("gamma")), 4), "theta": r3(_optnum(o.get("theta"))),
                    "vega": r3(_optnum(o.get("vega"))),
                    "iv": round(iv * 100, 1) if iv else None,   # 0 = Cboe had no IV
                    "oi": _optint(o.get("open_interest")), "volume": _optint(o.get("volume")),
                    "prev": r3(_optnum(o.get("prev_day_close")), 3),
                    "dte": (datetime.fromisoformat(iso) - datetime.fromisoformat(today)).days}
    return {"symbol": sym, "underlyingPrice": _optnum(d.get("current_price")), "isDelayed": True,
            "source": "Cboe (delayed ~15 min)" if not stale else f"Cboe · NOT CURRENT (as of {asof})",
            "stale": stale, "asOf": asof,
            "expirations": [{"exp": e, "calls": [calls[k] for k in sorted(calls)], "puts": []}
                            for e, calls in sorted(exps.items()) if calls]}


async def fetch_option_chain(session, symbol, max_exps=None):
    """Full option chain: Cboe first (free, delayed, exchange greeks), then Nasdaq (free,
    delayed, IV + greeks computed via Black-Scholes). Same shape as the Schwab chain."""
    sym = symbol.upper()
    hit = _OPT_CACHE.get(sym)
    if hit and (time.time() - hit[0]) < _OPT_TTL:
        return hit[1]
    cboe = await _cboe_option_chain(session, sym)
    if cboe and cboe["expirations"] and not cboe.get("stale"):
        if max_exps:
            cboe["expirations"] = cboe["expirations"][:max_exps]
        _OPT_CACHE[sym] = (time.time(), cboe)
        return cboe
    # a symbol is exactly one asset class, but we don't know which — fire all three at
    # once and take whichever returns rows (≈ one request's latency, not three).
    async def _try(ac):
        params = {"assetclass": ac, "limit": "9999", "fromdate": "all",
                  "todate": "undefined", "excode": "oprac", "callput": "callput",
                  "money": "all", "type": "all"}
        try:
            async with session.get(NASDAQ_OPT.format(t=sym), params=params,
                                   headers=NASDAQ_HDR, ssl=NASDAQ_SSL,
                                   timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status != 200:
                    return None
                d = await r.json(content_type=None)
            data = d.get("data") or {}
            rr = ((data.get("table") or {}).get("rows")) or []
            if not rr:
                return None
            m = re.search(r"\$([\d,]+\.?\d*)", str(data.get("lastTrade") or ""))
            return rr, (float(m.group(1).replace(",", "")) if m else None)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            nasdaq_failed()
            return None
        except Exception:
            return None

    rows, under = None, None
    if not nasdaq_down():
        for res in await asyncio.gather(*(_try(ac) for ac in ("stocks", "etf", "index"))):
            if res:
                rows, under = res
                break
    out = {"symbol": sym, "underlyingPrice": under, "isDelayed": True,
           "source": "Nasdaq (delayed ~15 min)", "expirations": []}
    if not rows:
        if cboe and cboe["expirations"]:            # Nasdaq down: old Cboe (flagged stale)
            if max_exps:                            #   beats an empty chain
                cboe["expirations"] = cboe["expirations"][:max_exps]
            return cboe
        return out                                  # not cached: retry next time
    now = datetime.now()
    cur = None
    for row in rows:
        eg = (row.get("expirygroup") or "").strip()
        strike = row.get("strike")
        if eg and not strike:                        # expiration header row
            try:
                iso = datetime.strptime(eg, "%B %d, %Y").strftime("%Y-%m-%d")
            except ValueError:
                iso = None
            cur = {"exp": iso, "calls": [], "puts": []}
            out["expirations"].append(cur)
            continue
        if strike is None or cur is None or not cur["exp"]:
            continue
        try:
            K = float(str(strike).replace(",", ""))
        except ValueError:
            continue
        T = max((datetime.fromisoformat(cur["exp"]) - now).days, 0) / 365.0
        cur["calls"].append(_opt_contract("c", row, "c_", K, under, T))
        # puts intentionally omitted — the terminal's Options view shows CALLS only
    out["expirations"] = [e for e in out["expirations"] if e["exp"] and (e["calls"] or e["puts"])]
    if max_exps:
        out["expirations"] = out["expirations"][:max_exps]
    _OPT_CACHE[sym] = (time.time(), out)
    return out


async def fetch_institutional_holders(session, ticker, top=15):
    """Top institutional holders of a stock + % institutional ownership."""
    if nasdaq_down():
        return None
    try:
        async with session.get(
            NASDAQ_INST.format(t=ticker.upper()),
            params={"limit": str(top), "type": "TOTAL",
                    "sortColumn": "marketValue", "sortOrder": "DESC"},
            headers=NASDAQ_HDR, ssl=NASDAQ_SSL, timeout=aiohttp.ClientTimeout(total=6)) as r:
            if r.status != 200:
                nasdaq_failed()
                return None
            d = await r.json(content_type=None)
        data = d.get("data") or {}
        summ = data.get("ownershipSummary") or {}
        rows = ((data.get("holdingsTransactions") or {}).get("table") or {}).get("rows") or []
        holders = [{"name": h.get("ownerName"), "shares": h.get("sharesHeld"),
                    "value": h.get("marketValue"), "date": h.get("date")} for h in rows[:top]]
        if not holders:
            return None
        return {"inst_pct": (summ.get("SharesOutstandingPCT") or {}).get("value"),
                "holders": holders}
    except (aiohttp.ClientError, asyncio.TimeoutError):
        nasdaq_failed()
        return None
    except Exception:
        return None


def _close_on_or_before(bars, iso_date):
    """Closing price of the last bar on or before iso_date (bars sorted ascending)."""
    px = None
    for b in bars:
        if b.get("t") and b["t"] <= iso_date:
            px = b.get("c")
        else:
            break
    return px


async def fetch_financials(session, ticker, years=None):
    cik_map = await _load_cik_map(session)
    cik = cik_map.get(ticker.upper())
    if not cik:
        return None
    # fetch every concept once: annual history + current partial year
    raw, partials = {}, {}
    all_years = set()
    eps_ends = {}        # fiscal-year -> period-end date, for pricing historical P/E
    for name, concepts in STATEMENTS:
        for label, cands in concepts.items():
            annual, partial, ends = await _concept_data(session, cik, cands)
            if annual:
                raw[(name, label)] = annual
                all_years.update(y for y, _ in annual)
            if partial:
                partials[(name, label)] = partial
            if name == "INCOME STATEMENT" and label == "Dil. EPS":
                eps_ends = ends
    if not all_years and not partials:
        return None
    # `years=None` -> all available history; otherwise the most recent N years
    window = set(all_years) if not years else set(sorted(all_years)[-years:])

    # the in-progress year column (max partial year) + how many quarters are in it
    pcol = max((p[0] for p in partials.values()), default=None)
    pnq = None
    if pcol is not None:
        for p in partials.values():
            if p[0] == pcol and p[3] and p[2]:
                pnq = p[2]
                break

    def with_partial(name, label, series):
        vals = [(y, v) for y, v in (series or []) if y in window]
        p = partials.get((name, label))
        if p and pcol is not None and p[0] == pcol:
            vals.append((pcol, p[1]))
        return vals

    # historical P/E = fiscal-year-end price / diluted EPS, per annual year
    pe_series = []
    eps_raw = dict(raw.get(("INCOME STATEMENT", "Dil. EPS")) or [])
    if eps_raw and eps_ends:
        try:
            bars = await fetch_history(session, ticker, "ALL")
        except Exception:
            bars = []
        for yr in sorted(window):
            eps = eps_raw.get(yr)
            end = eps_ends.get(yr)
            if not eps or eps <= 0 or not end or not bars:
                continue
            px = _close_on_or_before(bars, end)
            if px:
                pe_series.append((yr, px / eps))

    statements = []
    for name, concepts in STATEMENTS:
        metrics = {}
        for label in concepts:
            vals = with_partial(name, label, raw.get((name, label)))
            if vals:
                metrics[label] = vals
        if name == "INCOME STATEMENT" and pe_series:
            metrics["P/E (yr-end)"] = pe_series   # right after Dil. EPS
        if name == "CASH FLOW":
            if "Operating CF" in metrics and "CapEx" in metrics:
                capex = dict(metrics["CapEx"])
                fcf = [(yr, ocf - capex[yr]) for yr, ocf in metrics["Operating CF"]
                       if yr in capex]
                if fcf:
                    metrics["Free Cash Flow"] = fcf
            ni = dict(with_partial("INCOME STATEMENT", "Net Income",
                                   raw.get(("INCOME STATEMENT", "Net Income"))))
            if "Dividends Paid" in metrics and ni:
                pr = [(yr, div / ni[yr] * 100) for yr, div in metrics["Dividends Paid"]
                      if ni.get(yr, 0) > 0]
                if pr:
                    metrics["Payout Ratio"] = pr
        if metrics:
            statements.append((name, metrics))
    return ({"cik": cik, "statements": statements, "partial_year": pcol,
             "partial_nq": pnq} if statements else None)


MULTPL_SP500_PE = "https://www.multpl.com/s-p-500-pe-ratio/table/by-year"


async def fetch_index_pe(session, ticker):
    """Annual P/E history for a stock index. Only the S&P 500 has a free long
    history (multpl.com, trailing P/E back to 1871); other indexes return [].
    Returns [(year, pe)] oldest-first."""
    idx = resolve_index(ticker)
    label = f"{idx[2] if idx else ''} {ticker.upper()}"
    is_sp500 = ("S&P 500" in label or
                ticker.upper() in ("SPX", "SP500", "GSPC", ".SPX", "SPX500", "SPY"))
    if not is_sp500:
        return []
    try:
        async with session.get(MULTPL_SP500_PE, headers=UA,
                               timeout=aiohttp.ClientTimeout(total=15)) as r:
            html = await r.text()
    except Exception:
        return []
    seen = {}
    for m in re.finditer(
            r"<td>\s*[A-Za-z]{3} \d{1,2}, (\d{4})\s*</td>\s*<td>(.*?)</td>", html, re.S):
        yr = int(m.group(1))
        nums = re.findall(r"[0-9]+\.[0-9]+", re.sub(r"<[^>]+>", "", m.group(2)))
        if nums and yr not in seen:        # newest row per year wins
            seen[yr] = float(nums[0])
    return sorted(seen.items())


async def _eps_split_adjusted(session, cik):
    """Diluted EPS per fiscal year, adjusted for stock splits that SEC's older
    filings don't reflect. Splits are detected from EPS restatement overlaps: when
    a year's reported EPS drops by a clean integer ratio between two filings, that's
    a split (e.g. AAPL FY2018 11.91 -> 2.98 = 4:1). Returns {year: (eps, end_date)}
    on a current, fully split-adjusted basis so it lines up with adjusted prices."""
    per_year = {}        # year -> list of (filed, val, end)
    for tax, concept in (("us-gaap", "EarningsPerShareDiluted"),
                         ("ifrs-full", "DilutedEarningsLossPerShare")):
        try:
            async with session.get(SEC_CONCEPT.format(cik=cik, tax=tax, c=concept),
                                   headers=SEC_UA,
                                   timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status != 200:
                    continue
                data = await r.json(content_type=None)
        except Exception:
            continue
        units = data.get("units", {})
        key = next(iter(units), None)
        if not key:
            continue
        for it in units[key]:
            yr = _annual_year(it)
            filed, val = it.get("filed"), it.get("val")
            if yr is None or not filed or val in (None, 0):
                continue
            per_year.setdefault(yr, []).append((filed, float(val), it.get("end")))
        if per_year:
            break        # prefer us-gaap; fall back to IFRS only if it had nothing
    if not per_year:
        return {}
    # detect splits: a clean >1.5x drop in a year's EPS between successive filings
    splits = set()       # (filed_date_of_post_split_filing, factor)
    for entries in per_year.values():
        es = sorted(set(entries))
        for (_f1, v1, _e1), (f2, v2, _e2) in zip(es, es[1:]):
            if v2 > 0 and v1 / v2 > 1.5:
                ratio = v1 / v2
                nice = round(ratio)
                if nice in (2, 3, 4, 5, 6, 7, 8, 10, 15, 20, 30) and abs(ratio - nice) < 0.2:
                    splits.add((f2, float(nice)))
    out = {}
    for yr, entries in per_year.items():
        filed, val, end = max(entries)            # latest filing (most restated)
        factor = 1.0
        for sf, fac in splits:                    # apply splits filed AFTER this value
            if sf > filed:
                factor *= fac
        out[yr] = (val / factor, end)
    return out


async def fetch_pe_history(session, ticker, n=30):
    """Year-by-year P/E = fiscal-year-end close / split-adjusted diluted EPS.
    Returns [(year, pe)] (oldest first, last `n` years), or [] if unavailable
    (ETFs, no SEC data, loss years skipped)."""
    cik_map = await _load_cik_map(session)
    cik = cik_map.get(ticker.upper())
    if not cik:
        return []
    eps = await _eps_split_adjusted(session, cik)
    if not eps:
        return []
    try:
        bars = await fetch_history(session, ticker, "ALL")
    except Exception:
        bars = []
    if not bars:
        return []
    out = []
    for yr in sorted(eps):
        e, end = eps[yr]
        if not e or e <= 0 or not end:
            continue
        px = _close_on_or_before(bars, end)
        if px:
            out.append((yr, px / e))
    return out[-n:]


# ---------------------------------------------------------------------------
# News (RSS)
# ---------------------------------------------------------------------------

GOOGLE_NEWS = "https://news.google.com/rss/search"
CNBC_RSS = "https://www.cnbc.com/id/100003114/device/rss/rss.html"
CRYPTO_NAMES = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana", "XRP": "XRP",
                "DOGE": "Dogecoin", "ADA": "Cardano", "AVAX": "Avalanche",
                "LINK": "Chainlink", "BNB": "Binance Coin", "LTC": "Litecoin",
                "DOT": "Polkadot", "MATIC": "Polygon crypto"}


def _parse_rss(text, limit=20):
    items = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return items
    for it in root.iter("item"):
        title = it.findtext("title") or ""
        pub = it.findtext("pubDate") or ""
        link = it.findtext("link") or ""
        source = (it.findtext("source") or "").strip()   # Google News: publisher
        if title:
            items.append({"title": title.strip(), "pub": pub.strip(),
                          "link": link.strip(), "source": source})
        if len(items) >= limit:
            break
    return items


def _label_sources(items):
    """Strip the trailing ' - Publisher' Google adds, and default source to CNBC."""
    for it in items:
        src = it.get("source", "")
        if src and it["title"].endswith(f" - {src}"):
            it["title"] = it["title"][: -(len(src) + 3)]
        it["source"] = src.removesuffix(".com") if src else "CNBC"
    return items


def _pub_ts(item):
    """Parse an RSS pubDate to a UTC timestamp; 0 if unparseable (sinks to bottom)."""
    pub = item.get("pub", "")
    if not pub:
        return 0.0
    try:
        dt = parsedate_to_datetime(pub)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return 0.0


def _sort_recent(items):
    """Newest first — Google News RSS returns relevance order, which buries fresh
    headlines under evergreen ones."""
    return sorted(items, key=_pub_ts, reverse=True)


async def _gnews(session, query, limit):
    params = {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"}
    async with session.get(GOOGLE_NEWS, params=params, headers=UA,
                           timeout=aiohttp.ClientTimeout(total=10)) as r:
        return _parse_rss(await r.text(), limit)


async def fetch_news(session, ticker=None, limit=20):
    if ticker:
        if is_crypto(ticker):
            t = ticker.upper().replace("-USD", "").replace("USDT", "")
            base = CRYPTO_NAMES.get(t, t) + " crypto"
        else:
            base = ticker.upper() + " stock"
        try:
            # Bias to the last ~45 days so evergreen pieces don't crowd out fresh news…
            items = await _gnews(session, base + " when:45d", limit)
            # …but if coverage is thin, widen to all-time rather than show nothing.
            if len(items) < 5:
                items = await _gnews(session, base, limit)
            if items:
                return _label_sources(_sort_recent(items))
        except Exception:
            pass
    # market news (no ticker, or the ticker query failed)
    async with session.get(CNBC_RSS, headers=UA,
                           timeout=aiohttp.ClientTimeout(total=10)) as r:
        return _label_sources(_sort_recent(_parse_rss(await r.text(), limit)))


# ---- daily market-news dashboard (several CNBC sections at once) -----------

CNBC_RSS_FMT = "https://www.cnbc.com/id/{id}/device/rss/rss.html"
# (heading, source, ref) — source "cnbc" -> section id · "google" -> search query.
# order = display order (alternates left/right column in the board).
NEWS_SECTIONS = [
    ("TOP NEWS", "cnbc", "100003114"),
    ("BLOOMBERG", "google", "site:bloomberg.com markets OR economy OR stocks"),
    ("MARKETS", "cnbc", "15839135"),
    ("ECONOMY", "cnbc", "20910258"),
    ("ECONOMIC RELEASES", "google",
     # national scheduled releases only. NB: no bare "unemployment rate" — it pulls in
     # dozens of state/county BLS stories that bury the real prints. PMI/ISM added.
     'PMI OR ISM OR CPI OR "PCE inflation" OR PPI OR "nonfarm payrolls" '
     'OR "jobless claims" OR JOLTS OR "retail sales" OR "GDP report" '
     'OR "durable goods orders" OR "consumer confidence" OR "housing starts"'),
    ("FINANCE", "cnbc", "10000664"),
    ("TECHNOLOGY", "cnbc", "19854910"),
    ("ENERGY", "cnbc", "19836768"),
    ("CRYPTO", "google", "cryptocurrency markets"),
    ("REAL ESTATE", "google", "real estate market REIT mortgage rates"),
]


def _rss_dt(pub):
    """Parse an RSS pubDate (or Atom ISO date) into a tz-aware UTC datetime, or None."""
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            dt = datetime.strptime(pub, fmt)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))   # Atom feeds (YouTube etc.)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _rss_age(pub):
    """Turn an RSS pubDate into a compact age like '5m', '3h', '2d' (UTC)."""
    if not pub:
        return ""
    dt = _rss_dt(pub)
    if dt is None:
        return pub[:16]
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 0:
        return "now"
    if secs < 3600:
        return f"{int(secs // 60)}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    return f"{int(secs // 86400)}d"


async def _fetch_section(session, heading, source, ref, per):
    if source == "google":
        url = GOOGLE_NEWS                 # when:7d keeps the board to the last week
        params = {"q": f"{ref} when:7d", "hl": "en-US", "gl": "US", "ceid": "US:en"}
        limit = 40                        # over-fetch, then keep the newest `per`
    else:
        url, params, limit = CNBC_RSS_FMT.format(id=ref), {}, per
    try:
        async with session.get(url, params=params, headers=UA,
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
            items = _parse_rss(await r.text(), limit)
    except Exception:
        items = []
    if source == "google":
        items.sort(key=lambda it: _rss_dt(it.get("pub", "")) or datetime.min.replace(
            tzinfo=timezone.utc), reverse=True)             # newest first
        items = items[:per]
    _label_sources(items)                                   # strip " - Publisher" / default CNBC
    for it in items:
        it["age"] = _rss_age(it.get("pub", ""))
    return {"heading": heading, "items": items}


async def fetch_news_dashboard(session, per=7):
    """Fetch every NEWS_SECTIONS feed concurrently. Returns an ordered list of
    {heading, items:[{title, link, pub, age}]} — sections with no items dropped."""
    secs = await asyncio.gather(*[
        _fetch_section(session, h, src, ref, per) for h, src, ref in NEWS_SECTIONS])
    return [s for s in secs if s["items"]]


# ---- in-terminal article reader -------------------------------------------

GNEWS_BATCH = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


async def _resolve_google_news(session, url):
    """Turn a news.google.com/rss/articles/… redirect into the real publisher URL
    (via Google's batchexecute endpoint). Returns the original url on failure."""
    if "news.google.com" not in url:
        return url
    try:
        async with session.get(url, headers=UA,
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
            page = await r.text()
        aid = re.search(r'data-n-a-id="([^"]+)"', page).group(1)
        sig = re.search(r'data-n-a-sg="([^"]+)"', page).group(1)
        ts = re.search(r'data-n-a-ts="([^"]+)"', page).group(1)
        inner = json.dumps(["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1,
                "US:en", None, 1, None, None, None, None, None, 0, 1], "X", "X", 1,
                [1, 1, 1], 1, 1, None, 0, 0, None, 0], aid, int(ts), sig])
        body = "f.req=" + quote(json.dumps([[["Fbv4je", inner, None, "generic"]]]))
        hdr = {**UA, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}
        async with session.post(GNEWS_BATCH, data=body, headers=hdr,
                                timeout=aiohttp.ClientTimeout(total=10)) as r:
            txt = await r.text()
        m = re.search(r'(https?://(?!news\.google)[^"\\]+)', txt)
        return m.group(1) if m else url
    except Exception:
        return url


def _extract_article(html_text):
    """Pull a readable (title, paragraphs) out of an article page with stdlib only."""
    title = ""
    m = (re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html_text)
         or re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.S)
         or re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S))
    if m:
        title = _html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        title = re.split(r"\s+[|]\s+", title)[0].strip()   # drop " | Publisher" suffix
    paras, seen = [], set()
    for raw in re.findall(r"<p[^>]*>(.*?)</p>", html_text, re.S):
        txt = _html.unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        txt = re.sub(r"\s+", " ", txt)
        if len(txt) < 45 or txt in seen:               # too short / duplicate
            continue
        if max((len(w) for w in txt.split()), default=99) > 30:
            continue                                   # glued nav text (no real spaces)
        seen.add(txt)
        paras.append(txt)
        if len(paras) >= 80:
            break
    return title, paras


async def fetch_article(session, url):
    """Resolve (if needed), fetch and extract an article. Returns
    {url, title, paragraphs, paywalled}. paragraphs is [] if nothing readable."""
    real = await _resolve_google_news(session, url)
    # A throwaway session with generous header limits: many publishers (Yahoo,
    # etc.) send huge CSP headers that blow past aiohttp's 8190-byte default and
    # would otherwise raise 400 "Got more than 8190 bytes" and kill the reader.
    try:
        async with aiohttp.ClientSession(max_line_size=65536,
                                         max_field_size=65536) as fs:
            async with fs.get(real, headers=UA, allow_redirects=True,
                              timeout=aiohttp.ClientTimeout(total=12)) as r:
                html_text = await r.text()
                real = str(r.url)
    except Exception:
        return {"url": real, "title": "", "paragraphs": [], "paywalled": False}
    title, paras = _extract_article(html_text)
    paywalled = len(paras) < 3 or sum(len(p) for p in paras) < 600
    return {"url": real, "title": title, "paragraphs": paras, "paywalled": paywalled}


# ---------------------------------------------------------------------------
# Technical indicators (pure python, operate on close-price lists)
# ---------------------------------------------------------------------------


def sma(values, n):
    out = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(values, n):
    out = [None] * len(values)
    k = 2 / (n + 1)
    e = None
    for i, v in enumerate(values):
        e = v if e is None else v * k + e * (1 - k)
        out[i] = e
    return out


def rsi(values, n=14):
    out = [None] * len(values)
    if len(values) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0); losses += max(-d, 0)
    ag, al = gains / n, losses / n
    out[n] = 100 - 100 / (1 + (ag / al if al else 999))
    for i in range(n + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
        out[i] = 100 - 100 / (1 + (ag / al if al else 999))
    return out


def macd(values, fast=12, slow=26, signal=9):
    ef, es = ema(values, fast), ema(values, slow)
    line = [(a - b) if a is not None and b is not None else None for a, b in zip(ef, es)]
    sig = ema([v if v is not None else 0 for v in line], signal)
    hist = [(l - s) if l is not None and s is not None else None for l, s in zip(line, sig)]
    return line, sig, hist


def bollinger(values, n=20, k=2):
    mid = sma(values, n)
    up, lo = [None] * len(values), [None] * len(values)
    for i in range(len(values)):
        if i >= n - 1:
            window = values[i - n + 1:i + 1]
            m = mid[i]
            sd = (sum((x - m) ** 2 for x in window) / n) ** 0.5
            up[i], lo[i] = m + k * sd, m - k * sd
    return up, mid, lo
