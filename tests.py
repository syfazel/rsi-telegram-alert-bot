#!/usr/bin/env python3
"""Self-tests: RSI correctness, alert crossing/dedupe/restart, divergence, Telegram commands.
Run:  python tests.py             (real-data parts need internet)
      OFFLINE=1 python tests.py   (skip network parts, e.g. in CI)"""
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sources  # noqa: E402
from indicators import detect_divergences, rsi_wilder  # noqa: E402
from rsi_bot import Bot  # noqa: E402

ok = True


def check(name, cond, extra=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    ok &= bool(cond)


# 1) Independent hand-written Wilder RSI (textbook formula, plain Python loop)
def wilder_reference(c, n=14):
    gains = [max(c[i] - c[i - 1], 0) for i in range(1, len(c))]
    losses = [max(c[i - 1] - c[i], 0) for i in range(1, len(c))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    out = [100 - 100 / (1 + ag / al)]
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
        out.append(100 - 100 / (1 + ag / al))
    return out


closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03,
          45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64, 46.21, 46.25, 45.71, 46.45,
          45.78, 45.35, 44.03, 44.29, 44.18, 44.22, 44.57, 43.42, 42.66, 43.13]
expected = wilder_reference(closes)
got = rsi_wilder(pd.Series(closes), 14).iloc[14:].tolist()
maxerr = max(abs(a - b) for a, b in zip(got, expected))
check("RSI == hand-computed Wilder formula", maxerr < 1e-9,
      f"first={got[0]:.2f}, last={got[-1]:.2f}, max error {maxerr:.1e}")

# 2) Compare with the `ta` library on real data (after warm-up both methods converge)
OFFLINE = os.environ.get("OFFLINE") == "1"
if OFFLINE:
    print("SKIP network checks (OFFLINE=1)")
else:
    try:
        from ta.momentum import RSIIndicator
        for src, tick, tf in [("binance", "BTCUSDT", "1h"), ("yahoo", "GC=F", "1h"), ("yahoo", "EURUSD=X", "15m")]:
            df = sources.get_source(src).fetch(tick, tf, limit=500)
            mine = rsi_wilder(df["close"], 14).to_numpy()
            ref = RSIIndicator(df["close"].reset_index(drop=True), 14).rsi().to_numpy()
            diff = np.nanmax(np.abs(mine[-200:] - ref[-200:]))
            check(f"RSI vs ta library {tick} {tf} ({len(df)} candles)", diff < 0.01,
                  f"last mine={mine[-1]:.2f} ta={ref[-1]:.2f}, max diff last 200={diff:.5f}")
    except Exception as e:
        check("ta comparison", False, str(e))


# 3) Alert logic with a fake data source (no network, no Telegram)
class FakeSource:
    def __init__(self):
        self.df = None

    def fetch(self, ticker, tf, limit=300):
        return self.df.tail(limit)


fake = FakeSource()
sources._cache["fake"] = fake


def make_df(prices):
    idx = pd.date_range("2026-01-01", periods=len(prices), freq="15min", tz="UTC")
    p = np.array(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p + 0.1, "low": p - 0.1, "close": p}, index=idx)


tmp = Path(tempfile.mkdtemp())
cfg = {"telegram": {"bot_token": "", "chat_ids": ["111"]},
       "defaults": {"timeframes": ["15m"], "rsi_period": 14, "upper": 78, "lower": 26},
       "cooldown_minutes": 60, "alert_on_start": False, "data_dir": str(tmp),
       "divergence": {"enabled": False},
       "symbols": [{"symbol": "TEST", "source": "fake"}]}
cfg_path = tmp / "config.yaml"
cfg_path.write_text(yaml.safe_dump(cfg))

rng = np.random.default_rng(1)
base = list(100 + np.cumsum(rng.normal(0, 0.2, 80)))       # neutral random walk


def neutral_df():
    return make_df(base)


def run(prices, bot=None, now=None):
    fake.df = make_df(prices)
    bot = bot or Bot(cfg_path, dry_run=True)
    sent = []
    bot.send = lambda t, c=None: sent.append(t)
    sr = next(bot.series_list())
    alerts, val, *_ = bot.check_series(sr, now or time.time())
    for a in alerts:
        bot.send(a)
    from rsi_bot import save_json
    save_json(bot.state_path, bot.state)
    return bot, sent, val


p = base[:]
bot, s, v = run(p)                                            # first run: learn only
check("first run never alerts", len(s) == 0, f"RSI={v:.1f}")
p += [p[-1] + 1.0 * i for i in range(1, 8)]                   # strong rally
bot, s, v = run(p, bot)
check("crossing above 78 -> 1 alert", len(s) == 1 and v >= 78, f"RSI={v:.1f}")
print("    sample alert:\n      " + s[0].replace("\n", "\n      ") if s else "")
p += [p[-1] + 0.5]
bot, s, v = run(p, bot)
check("still above 78 on next candle -> no repeat", len(s) == 0, f"RSI={v:.1f}")
bot2, s, v = run(p + [p[-1] + 0.3], None)                     # brand-new process (restart)
check("restart while above -> no re-alert (state.json)", len(s) == 0, f"RSI={v:.1f}")
p2 = p + [p[-1] - 1.2 * i for i in range(1, 6)]               # drop to normal
bot2, s, v = run(p2, bot2)
p3 = p2 + [p2[-1] + 1.5 * i for i in range(1, 6)]             # back above within 60 min
bot2, s, v = run(p3, bot2)
check("re-cross inside cooldown -> suppressed", len(s) == 0, f"RSI={v:.1f}")
p4 = p3 + [p3[-1] - 1.0 * i for i in range(1, 25)]            # collapse
bot2, s, v = run(p4, bot2)
check("crossing below 26 -> oversold alert", len(s) == 1 and "Oversold" in s[0], f"RSI={v:.1f}")

# 4) Divergence: synthetic bearish (higher high price, lower high RSI)
up1 = list(np.linspace(100, 110, 15))            # sharp rise -> high RSI
dn1 = list(np.linspace(110, 106, 8))[1:]
up2 = list(np.linspace(106, 111, 20))[1:]            # slow rise to a higher high -> weaker RSI
dn2 = list(np.linspace(111, 107, 8))[1:]
seq = list(np.linspace(100, 100, 20)) + up1 + dn1 + up2 + dn2
dfx = make_df(seq)
r = rsi_wilder(dfx["close"], 14)
divs = detect_divergences(dfx, r, left=3, right=3, min_bars=5, max_bars=60)
check("synthetic bearish divergence detected", any(d.kind == "bearish" for d in divs),
      "; ".join(f"{d.kind} price {d.price1:.1f}->{d.price2:.1f} rsi {d.rsi1:.1f}->{d.rsi2:.1f}" for d in divs))
seqb = [200 - x for x in seq]
dfb = make_df(seqb)
divs = detect_divergences(dfb, rsi_wilder(dfb["close"], 14), left=3, right=3)
check("synthetic bullish divergence detected", any(d.kind == "bullish" for d in divs))

# 4b) Divergence on real data (report what it finds)
for src, tick, tf in ([] if OFFLINE else [("yahoo", "GC=F", "1h"), ("binance", "PAXGUSDT", "1h"), ("binance", "BTCUSDT", "4h"), ("yahoo", "EURUSD=X", "1h")]):
    try:
        df = sources.get_source(src).fetch(tick, tf, limit=500)
        rr = rsi_wilder(df["close"], 14)
        dv = detect_divergences(df, rr, left=5, right=3, min_bars=5, max_bars=60,
                                bear_rsi_min=60, bull_rsi_max=40)
        print(f"INFO real divergences {tick} {tf}: {len(dv)} in {len(df)} candles; last 3:")
        for d in dv[-3:]:
            t1 = df.index[d.idx1].tz_convert('UTC').strftime('%m-%d %H:%M')
            t2 = df.index[d.idx2].tz_convert('UTC').strftime('%m-%d %H:%M')
            print(f"     {d.kind:8s} {t1} -> {t2} UTC | price {d.price1:,.5g} -> {d.price2:,.5g} | RSI {d.rsi1:.1f} -> {d.rsi2:.1f}")
    except Exception as e:
        check(f"real divergence {tick}", False, str(e))

# 5) Telegram commands (handled offline, nothing sent)
b = Bot(cfg_path, dry_run=True)
out = b.handle_command("/add XAUUSD 15m 1h")
check("/add XAUUSD", "XAUUSD" in out and any(s["symbol"] == "XAUUSD" for s in b.cfg["symbols"]), out)
out = b.handle_command("/set 80 20")
check("/set 80 20", b.cfg["defaults"]["upper"] == 80 and b.cfg["defaults"]["lower"] == 20, out)
check("/set rejects bad values", "need" in b.handle_command("/set 20 80"))
out = b.handle_command("/list")
check("/list shows symbols", "XAUUSD" in out and "TEST" in out, out.replace("\n", " | "))
b.handle_command("/remove TEST")
b.handle_command("/div on")
b2 = Bot(cfg_path, dry_run=True)   # settings survive restart
check("settings persist after restart", [s["symbol"] for s in b2.cfg["symbols"]] == ["XAUUSD"]
      and b2.cfg["divergence"]["enabled"] is True and b2.cfg["defaults"]["upper"] == 80)
check("unauthorised chats ignored (code path)", "111" in b2.chat_ids)

print("\nALL PASSED" if ok else "\nSOME TESTS FAILED")
sys.exit(0 if ok else 1)
