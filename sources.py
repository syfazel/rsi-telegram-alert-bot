"""Pluggable market-data sources. Each returns a DataFrame of CLOSED candles
with UTC DatetimeIndex (candle open time) and columns open/high/low/close."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import pandas as pd
import requests

log = logging.getLogger("rsi_bot.sources")

TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
              "4h": 14400, "1d": 86400}

# Friendly names -> (source, ticker). Users can type XAUUSD and get a working feed.
ALIASES = {
    "XAUUSD": ("yahoo", "GC=F"),        # COMEX gold futures (close to spot, ~10 min delayed)
    "GOLD": ("yahoo", "GC=F"),
    "XAGUSD": ("yahoo", "SI=F"),
    "PAXGUSDT": ("binance", "PAXGUSDT"),  # tokenised gold on Binance, real-time, 24/7
}


def resolve(symbol: str, source: str | None = None):
    s = symbol.upper().replace("/", "")
    if source:
        if source == "yahoo" and len(s) == 6 and s.isalpha() and s not in ALIASES:
            return source, f"{s}=X"           # EURUSD -> EURUSD=X
        if source == "yahoo" and s in ALIASES and ALIASES[s][0] == "yahoo":
            return source, ALIASES[s][1]
        return source, symbol
    if s in ALIASES:
        return ALIASES[s]
    if s.endswith(("USDT", "USDC", "BUSD", "FDUSD")):
        return "binance", s
    if len(s) == 6 and s.isalpha():
        return "yahoo", f"{s}=X"
    return "yahoo", symbol


def _retry(fn, attempts=3, base_delay=2.0):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # network, rate-limit, parse errors
            last = e
            log.warning("fetch failed (%s/%s): %s", i + 1, attempts, e)
            time.sleep(base_delay * (2 ** i))
    raise last


def _drop_open_candle(df: pd.DataFrame, tf: str, delay_min: float = 0) -> pd.DataFrame:
    """Keep only candles that are closed AND whose data has fully arrived
    (Yahoo futures such as GC=F arrive ~10 min late)."""
    now = datetime.now(timezone.utc)
    sec = TF_SECONDS[tf]
    closed = df.index + pd.Timedelta(seconds=sec) + pd.Timedelta(minutes=delay_min) <= now
    return df[closed]


class BinanceSource:
    URL = "https://api.binance.com/api/v3/klines"
    FALLBACK = "https://data-api.binance.vision/api/v3/klines"

    def fetch(self, ticker: str, tf: str, limit: int = 300) -> pd.DataFrame:
        def go():
            last_err = None
            for url in (self.URL, self.FALLBACK):
                try:
                    r = requests.get(url, params={"symbol": ticker, "interval": tf,
                                                  "limit": limit}, timeout=15)
                    r.raise_for_status()
                    return r.json()
                except Exception as e:
                    last_err = e
            raise last_err
        rows = _retry(go)
        df = pd.DataFrame(rows).iloc[:, :7]
        df.columns = ["t", "open", "high", "low", "close", "volume", "close_time"]
        df.index = pd.to_datetime(df["t"], unit="ms", utc=True)
        now_ms = time.time() * 1000
        df = df[df["close_time"] < now_ms]          # closed candles only
        return df[["open", "high", "low", "close"]].astype(float)


class YahooSource:
    PERIOD = {"1m": "5d", "5m": "30d", "15m": "30d", "30m": "30d", "1h": "180d",
              "4h": "180d", "1d": "2y"}

    def fetch(self, ticker: str, tf: str, limit: int = 300) -> pd.DataFrame:
        import yfinance as yf
        yf_tf = "1h" if tf == "4h" else tf
        if yf_tf == "1d":
            yf_tf = "1d"

        def go():
            df = yf.Ticker(ticker).history(period=self.PERIOD[tf], interval=yf_tf,
                                           auto_adjust=False)
            if df is None or df.empty:
                raise RuntimeError(f"no data from Yahoo for {ticker} {tf}")
            return df
        df = _retry(go)
        df = df.rename(columns=str.lower)[["open", "high", "low", "close"]].dropna()
        df.index = df.index.tz_convert("UTC")
        if tf == "4h":  # Yahoo has no 4h bars: build them from 1h, aligned to 00/04/08 UTC
            df = df.resample("4h", origin="epoch").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        delay = 11 if ticker.endswith("=F") else 2   # measured: GC=F ~10.7 min, EURUSD=X ~1 min
        df = _drop_open_candle(df, tf, delay)
        return df.tail(limit)


class MT5Source:
    """Optional: read candles straight from the client's MetaTrader 5 terminal
    (Windows only, `pip install MetaTrader5`, terminal must be open and logged in).
    Gives the exact broker prices the client sees on his chart."""
    TF = {"1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15",
          "30m": "TIMEFRAME_M30", "1h": "TIMEFRAME_H1", "4h": "TIMEFRAME_H4",
          "1d": "TIMEFRAME_D1"}

    def __init__(self):
        import MetaTrader5 as mt5  # noqa: only available on Windows
        if not mt5.initialize():
            raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
        self.mt5 = mt5

    def fetch(self, ticker: str, tf: str, limit: int = 300) -> pd.DataFrame:
        mt5 = self.mt5
        rates = mt5.copy_rates_from_pos(ticker, getattr(mt5, self.TF[tf]), 1, limit)  # pos 1 = skip open bar
        if rates is None:
            raise RuntimeError(f"MT5 no data for {ticker}: {mt5.last_error()}")
        df = pd.DataFrame(rates)
        # NOTE: MT5 times are the broker's server time (often UTC+2/+3), not UTC.
        off = float(__import__("os").environ.get("MT5_SERVER_UTC_OFFSET_HOURS", "0"))
        df.index = pd.to_datetime(df["time"], unit="s", utc=True) - pd.Timedelta(hours=off)
        return df[["open", "high", "low", "close"]].astype(float)


_cache = {}


def get_source(name: str):
    if name not in _cache:
        _cache[name] = {"binance": BinanceSource, "yahoo": YahooSource,
                        "mt5": MT5Source}[name]()
    return _cache[name]
