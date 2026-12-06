"""RSI (Wilder) and RSI divergence detection."""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import numpy as np
import pandas as pd


def rsi_wilder(close: pd.Series, period: int = 14) -> pd.Series:
    """Classic Wilder RSI (same method as TradingView / MetaTrader).

    Seed = simple average of the first `period` gains/losses, then
    avg = (prev_avg * (period - 1) + current) / period.
    """
    close = pd.Series(close, dtype="float64").reset_index(drop=True)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    n = len(close)
    avg_gain = np.full(n, np.nan)
    avg_loss = np.full(n, np.nan)
    if n <= period:
        return pd.Series(np.full(n, np.nan))
    avg_gain[period] = gain.iloc[1:period + 1].mean()
    avg_loss[period] = loss.iloc[1:period + 1].mean()
    for i in range(period + 1, n):
        avg_gain[i] = (avg_gain[i - 1] * (period - 1) + gain.iloc[i]) / period
        avg_loss[i] = (avg_loss[i - 1] * (period - 1) + loss.iloc[i]) / period
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = avg_gain / avg_loss
        rsi = 100.0 - 100.0 / (1.0 + rs)
    rsi = np.where((avg_loss == 0) & ~np.isnan(avg_gain), 100.0, rsi)
    rsi = np.where((avg_loss == 0) & (avg_gain == 0), 50.0, rsi)
    return pd.Series(rsi)


def find_pivots(values: np.ndarray, left: int, right: int, kind: str) -> List[int]:
    """Indices of swing highs ('high') or swing lows ('low').

    A pivot at i needs `left` bars before and `right` bars after it that are
    all strictly lower (high) / higher (low). The last `right` bars can never be
    pivots yet, so a divergence is confirmed `right` bars after the swing.
    """
    out = []
    for i in range(left, len(values) - right):
        v = values[i]
        if np.isnan(v):
            continue
        win = np.concatenate([values[i - left:i], values[i + 1:i + 1 + right]])
        if np.isnan(win).any():
            continue
        if kind == "high" and (v > win).all():
            out.append(i)
        elif kind == "low" and (v < win).all():
            out.append(i)
    return out


@dataclass
class Divergence:
    kind: str            # "bullish" or "bearish"
    idx1: int            # older pivot index
    idx2: int            # newer pivot index
    price1: float
    price2: float
    rsi1: float
    rsi2: float


def detect_divergences(df: pd.DataFrame, rsi: pd.Series, left: int = 5, right: int = 3,
                       min_bars: int = 5, max_bars: int = 60,
                       bull_rsi_max: Optional[float] = None,
                       bear_rsi_min: Optional[float] = None) -> List[Divergence]:
    """Regular divergences between consecutive price pivots.

    Bearish: price higher high, RSI lower high (pivots on candle highs).
    Bullish: price lower low,  RSI higher low  (pivots on candle lows).
    Optional filters: bullish only if the older RSI low <= bull_rsi_max (e.g. 40),
    bearish only if the older RSI high >= bear_rsi_min (e.g. 60).
    """
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    r = rsi.to_numpy(dtype=float)
    res: List[Divergence] = []

    hs = [i for i in find_pivots(high, left, right, "high") if not np.isnan(r[i])]
    for a, b in zip(hs, hs[1:]):
        if not (min_bars <= b - a <= max_bars):
            continue
        if high[b] > high[a] and r[b] < r[a]:
            if bear_rsi_min is None or r[a] >= bear_rsi_min:
                res.append(Divergence("bearish", a, b, high[a], high[b], r[a], r[b]))

    ls = [i for i in find_pivots(low, left, right, "low") if not np.isnan(r[i])]
    for a, b in zip(ls, ls[1:]):
        if not (min_bars <= b - a <= max_bars):
            continue
        if low[b] < low[a] and r[b] > r[a]:
            if bull_rsi_max is None or r[a] <= bull_rsi_max:
                res.append(Divergence("bullish", a, b, low[a], low[b], r[a], r[b]))
    res.sort(key=lambda d: d.idx2)
    return res
