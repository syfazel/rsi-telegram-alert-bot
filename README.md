# RSI Telegram Alert Bot

A small, reliable Python bot that watches **RSI and RSI divergence** on gold, forex pairs and crypto, and sends an **alert to your Telegram chat** the moment a level is crossed. It is **alert-only**: it never places trades and never connects to a broker account.

![Sample Telegram alert (mock rendering of the real message format)](docs/telegram-alert-mock.png)

## Problem it solves
Traders who use RSI levels (e.g. 78 / 26) or RSI divergence have to sit in front of charts all day. This bot checks the charts for you on several symbols and timeframes and pings you on Telegram only when something actually happens: one message per crossing, no spam.

## Features
- Multiple symbols and timeframes at once (1m, 5m, 15m, 30m, 1h, 4h, 1d)
- Wilder RSI (period 14 by default), the same value TradingView and MetaTrader show. Verified against a hand-written textbook formula and against the `ta` library (max difference 0.00000 on 500 real candles)
- Alerts only **on the crossing**, not on every candle that stays above/below the level
- Uses **closed candles only**, so there are no false alerts mid-candle
- Cooldown per symbol/timeframe; state saved to `data/state.json`, so a restart does not re-send old alerts
- Regular bullish / bearish **RSI divergence** alerts (can be switched on/off)
- Control from inside Telegram: `/add`, `/remove`, `/list`, `/set 78 26`, `/tf`, `/div on|off`, `/status`, `/help`. Only the configured chat ids are obeyed
- Auto-retry when the network or a data source fails; the bot keeps running
- Message timezone configurable (`BOT_TIMEZONE`, default UTC)
- systemd service file included for 24/7 running on a cheap VPS

## Price data sources (free, no API key)
| Symbol | Source | Honest note |
|---|---|---|
| `XAUUSD` / `GOLD` | Yahoo Finance `GC=F` | COMEX gold **futures**, delayed about **10–15 minutes**, and a few dollars different from a broker's spot price. Fine for 1h/4h alerts, not for scalping. |
| `PAXGUSDT` | Binance | Gold-backed token: real-time and 24/7, price slightly different from spot gold. |
| `EURUSD`, `GBPUSD`, … | Yahoo `EURUSD=X` | About 1–2 minutes delayed. |
| `BTCUSDT`, `ETHUSDT`, … | Binance | Real-time. |
| any, with `source: mt5` | Your own MetaTrader 5 | **Experimental and untested.** Windows only, needs `pip install MetaTrader5` and a running, logged-in MT5 terminal. |

## How to run
Requirements: Python 3.10+.
```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # then edit .env
```
1. In Telegram, message **@BotFather** → `/newbot` → copy the token into `TELEGRAM_BOT_TOKEN` in `.env`.
2. Send `/start` to your new bot, open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number after `"chat":{"id":` into `TELEGRAM_CHAT_IDS`. (Group ids start with `-100`.)
3. Pick symbols and thresholds in `config.yaml`.

```bash
python rsi_bot.py --once --dry-run --status   # one check, print alerts + RSI table, send nothing
python rsi_bot.py                              # run forever
```
24/7 on Linux: copy the folder to `/opt/rsi-bot`, then `sudo cp rsi-bot.service /etc/systemd/system/ && sudo systemctl enable --now rsi-bot`.

## Sample output
Telegram alert text (format example; numbers are illustrative):
```
🔴 Overbought — RSI ≥ 78
Symbol: XAUUSD (GC=F)
Timeframe: 1h
RSI(14): 78.41
Price: 3,792.10
Candle close: 2026-12-04 21:00 UTC
Source: yahoo
```
Dry run (`--once --dry-run --status`) on real data:

![Dry run](docs/dry-run-terminal.png)

## Tests
```bash
python tests.py              # 18 checks, includes real-data RSI cross-check (needs internet + `pip install ta`)
OFFLINE=1 python tests.py    # 15 offline checks (no network)
```
Covers: RSI vs textbook formula, RSI vs `ta` library on real BTC / gold / EURUSD data, crossing detection, no repeat alerts, restart safety, cooldown, oversold alerts, synthetic bullish/bearish divergence, Telegram commands, settings persistence.

![Test run](docs/tests-terminal.png)

## Tech stack
Python 3, pandas, numpy, requests, PyYAML, yfinance, Telegram Bot API (plain HTTPS, no extra library), systemd.

## Disclaimer
Alerts only, not trading advice.

## License
MIT © 2026 Mikel
