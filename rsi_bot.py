#!/usr/bin/env python3
"""RSI alert bot -> Telegram. Alert-only (no trading).

Usage:
  python rsi_bot.py                 # run forever
  python rsi_bot.py --once          # one check, then exit
  python rsi_bot.py --dry-run       # print alerts instead of sending to Telegram
  python rsi_bot.py --once --dry-run --status   # also print current RSI table
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

from indicators import detect_divergences, rsi_wilder
from sources import TF_SECONDS, get_source, resolve

BASE = Path(__file__).resolve().parent


def load_dotenv(path: Path = BASE / ".env"):
    """Tiny .env loader (no extra dependency). Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()
log = logging.getLogger("rsi_bot")
DISPLAY_TZ = ZoneInfo(os.environ.get("BOT_TIMEZONE", "UTC"))
_stop = False


# ---------------------------------------------------------------- config/state
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as e:
        log.error("could not read %s (%s) - starting fresh", path, e)
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic


class Bot:
    def __init__(self, cfg_path: Path, dry_run: bool):
        self.cfg_path = cfg_path
        self.base_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        data_dir = BASE / self.base_cfg.get("data_dir", "data")
        self.state_path = data_dir / "state.json"
        self.settings_path = data_dir / "settings.json"   # changes made via Telegram
        self.state = load_json(self.state_path, {"series": {}, "tg_offset": 0})
        self.dry_run = dry_run
        tg = self.base_cfg.get("telegram", {})
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN") or tg.get("bot_token", "")
        env_ids = os.environ.get("TELEGRAM_CHAT_IDS")
        ids = env_ids.split(",") if env_ids else tg.get("chat_ids", [])
        self.chat_ids = [str(i).strip() for i in ids if str(i).strip()]
        if "PUT_" in self.token:
            self.token = ""
        if not dry_run and (not self.token or not self.chat_ids):
            sys.exit("Telegram bot_token / chat_ids missing (config.yaml or env "
                     "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_IDS). Use --dry-run to test.")
        self.cfg = self._merged_cfg()

    # settings.json (from Telegram commands) overrides config.yaml
    def _merged_cfg(self):
        cfg = copy.deepcopy(self.base_cfg)
        ov = load_json(self.settings_path, {})
        for k in ("symbols", "defaults", "divergence"):
            if k in ov:
                if isinstance(ov[k], dict):
                    cfg.setdefault(k, {}).update(ov[k])
                else:
                    cfg[k] = ov[k]
        return cfg

    def _save_override(self, key, value):
        ov = load_json(self.settings_path, {})
        ov[key] = value
        save_json(self.settings_path, ov)
        self.cfg = self._merged_cfg()

    # ------------------------------------------------------------- telegram
    def send(self, text: str, chat_ids=None):
        targets = chat_ids or self.chat_ids
        if self.dry_run:
            print("\n----- [DRY-RUN ALERT] -----\n" + text + "\n---------------------------", flush=True)
            return
        for cid in targets:
            for attempt in range(3):
                try:
                    r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                      json={"chat_id": cid, "text": text,
                                            "disable_web_page_preview": True}, timeout=15)
                    if r.status_code == 429:
                        wait = r.json().get("parameters", {}).get("retry_after", 5)
                        time.sleep(wait)
                        continue
                    r.raise_for_status()
                    break
                except Exception as e:
                    log.warning("telegram send failed (%s/3) to %s: %s", attempt + 1, cid, e)
                    time.sleep(2 * (attempt + 1))

    def poll_commands(self):
        if self.dry_run or not self.cfg.get("telegram", {}).get("allow_commands", True):
            return
        try:
            r = requests.get(f"https://api.telegram.org/bot{self.token}/getUpdates",
                             params={"offset": self.state.get("tg_offset", 0), "timeout": 0},
                             timeout=20)
            r.raise_for_status()
            updates = r.json().get("result", [])
        except Exception as e:
            log.warning("getUpdates failed: %s", e)
            return
        for u in updates:
            self.state["tg_offset"] = u["update_id"] + 1
            msg = u.get("message") or u.get("channel_post") or {}
            text = (msg.get("text") or "").strip()
            cid = str(msg.get("chat", {}).get("id", ""))
            if not text.startswith("/"):
                continue
            if cid not in self.chat_ids:
                log.info("ignored command from unauthorised chat %s", cid)
                continue
            reply = self.handle_command(text)
            self.send(reply, [cid])
        save_json(self.state_path, self.state)

    def handle_command(self, text: str) -> str:
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        d = self.cfg.setdefault("defaults", {})
        syms = list(self.cfg.get("symbols", []))
        if cmd in ("/start", "/help"):
            return ("Commands:\n"
                    "/list  show symbols\n/add XAUUSD [15m 1h] [yahoo|binance|mt5]  add symbol\n"
                    "/remove XAUUSD  remove symbol\n/set 78 26  change RSI upper/lower\n"
                    "/tf 15m 1h  default timeframes\n/div on|off  divergence alerts\n"
                    "/status  current RSI values")
        if cmd == "/list":
            if not syms:
                return "No symbols configured."
            lines = [f"{s['symbol']} [{s.get('source') or resolve(s['symbol'])[0]}] "
                     f"{','.join(s.get('timeframes') or d.get('timeframes', ['1h']))}" for s in syms]
            return (f"RSI {d.get('rsi_period', 14)} | upper {d.get('upper', 78)} | "
                    f"lower {d.get('lower', 26)} | div "
                    f"{'on' if self.cfg.get('divergence', {}).get('enabled') else 'off'}\n" + "\n".join(lines))
        if cmd == "/add" and args:
            sym = args[0].upper()
            tfs = [a for a in args[1:] if a in TF_SECONDS]
            src = next((a for a in args[1:] if a in ("yahoo", "binance", "mt5")), None)
            syms = [s for s in syms if s["symbol"].upper() != sym]
            entry = {"symbol": sym}
            if tfs:
                entry["timeframes"] = tfs
            if src:
                entry["source"] = src
            syms.append(entry)
            self._save_override("symbols", syms)
            return f"✅ {sym} added ({resolve(sym, src)[0]}:{resolve(sym, src)[1]})"
        if cmd == "/remove" and args:
            sym = args[0].upper()
            new = [s for s in syms if s["symbol"].upper() != sym]
            if len(new) == len(syms):
                return f"{sym} not in list"
            self._save_override("symbols", new)
            return f"🗑 {sym} removed"
        if cmd == "/set" and len(args) == 2:
            try:
                up, lo = float(args[0]), float(args[1])
            except ValueError:
                return "example: /set 78 26"
            if not (0 < lo < up < 100):
                return "need 0 < lower < upper < 100"
            self._save_override("defaults", {"upper": up, "lower": lo})
            return f"✅ upper={up:g}  lower={lo:g}"
        if cmd == "/tf" and args:
            tfs = [a for a in args if a in TF_SECONDS]
            if not tfs:
                return "allowed timeframes: " + " ".join(TF_SECONDS)
            self._save_override("defaults", {"timeframes": tfs})
            return "✅ timeframes: " + " ".join(tfs)
        if cmd == "/div" and args and args[0].lower() in ("on", "off"):
            self._save_override("divergence", {"enabled": args[0].lower() == "on"})
            return f"✅ divergence: {args[0].lower()}"
        if cmd == "/status":
            return self.status_text()
        return "Unknown command - try /help"

    # ------------------------------------------------------------- checking
    def series_list(self):
        d = self.cfg.get("defaults", {})
        for s in self.cfg.get("symbols", []):
            src, ticker = resolve(s["symbol"], s.get("source"))
            for tf in s.get("timeframes") or d.get("timeframes", ["1h"]):
                yield {
                    "symbol": s["symbol"].upper(), "source": src, "ticker": ticker, "tf": tf,
                    "period": int(s.get("rsi_period", d.get("rsi_period", 14))),
                    "upper": float(s.get("upper", d.get("upper", 78))),
                    "lower": float(s.get("lower", d.get("lower", 26))),
                }

    def fetch_rsi(self, sr):
        df = get_source(sr["source"]).fetch(sr["ticker"], sr["tf"], limit=500)
        if len(df) < sr["period"] * 3:
            raise RuntimeError(f"only {len(df)} candles")
        rsi = rsi_wilder(df["close"], sr["period"])
        rsi.index = df.index
        return df, rsi

    def check_series(self, sr, now):
        key = f"{sr['symbol']}|{sr['tf']}|{sr['source']}"
        st = self.state["series"].setdefault(key, {})
        df, rsi = self.fetch_rsi(sr)
        last_ts = df.index[-1]
        val = float(rsi.iloc[-1])
        price = float(df["close"].iloc[-1])
        zone = "over" if val >= sr["upper"] else "under" if val <= sr["lower"] else "normal"
        first_time = "zone" not in st
        prev_zone = st.get("zone")
        alerts = []
        cooldown = float(self.cfg.get("cooldown_minutes", 0)) * 60
        if st.get("last_candle") != last_ts.isoformat():
            if zone != "normal" and zone != prev_zone and (not first_time or self.cfg.get("alert_on_start", False)):
                last_alert = st.get(f"alert_{zone}", 0)
                if now - last_alert >= cooldown:
                    alerts.append(self.fmt_threshold(sr, zone, val, price, last_ts))
                    st[f"alert_{zone}"] = now
                else:
                    log.info("%s %s cooldown, skip", key, zone)
            st["zone"] = zone
            st["last_candle"] = last_ts.isoformat()
            st["rsi"] = round(val, 2)
            st["price"] = price

            dv = self.cfg.get("divergence", {})
            if dv.get("enabled"):
                right = int(dv.get("right", 3))
                divs = detect_divergences(df, rsi, left=int(dv.get("left", 5)), right=right,
                                          min_bars=int(dv.get("min_bars", 5)),
                                          max_bars=int(dv.get("max_bars", 60)),
                                          bull_rsi_max=dv.get("bull_rsi_max"),
                                          bear_rsi_min=dv.get("bear_rsi_min"))
                n = len(df)
                recent = [x for x in divs if x.idx2 >= n - right - 1 - int(dv.get("recent_bars", 2))]
                for x in recent:
                    t2 = df.index[x.idx2].isoformat()
                    k = f"div_{x.kind}"            # remember newest pivot alerted per kind
                    if st.get(k, "") >= t2:
                        continue                   # already alerted (survives restarts)
                    st[k] = t2
                    if first_time and not self.cfg.get("alert_on_start", False):
                        continue                   # first run: just learn, don't spam
                    alerts.append(self.fmt_div(sr, x, df, price))
        return alerts, val, price, last_ts

    # ------------------------------------------------------------- messages
    @staticmethod
    def fmt_time(ts):
        return ts.tz_convert(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z")  # BOT_TIMEZONE env, default UTC

    def fmt_threshold(self, sr, zone, val, price, ts):
        candle_close = ts + pd_timedelta(sr["tf"])
        if zone == "over":
            head = f"🔴 Overbought — RSI ≥ {sr['upper']:g}"
        else:
            head = f"🟢 Oversold — RSI ≤ {sr['lower']:g}"
        return (f"{head}\n"
                f"Symbol: {sr['symbol']} ({sr['ticker']})\n"
                f"Timeframe: {sr['tf']}\n"
                f"RSI({sr['period']}): {val:.2f}\n"
                f"Price: {fp(price)}\n"
                f"Candle close: {self.fmt_time(candle_close)}\n"
                f"Source: {sr['source']}")

    def fmt_div(self, sr, x, df, price):
        t1 = self.fmt_time(df.index[x.idx1])
        t2 = self.fmt_time(df.index[x.idx2])
        if x.kind == "bearish":
            head = "🔻 Bearish RSI divergence"
            desc = (f"Price higher high, RSI lower high\n"
                    f"Price: {fp(x.price1)} → {fp(x.price2)}\n")
        else:
            head = "🔺 Bullish RSI divergence"
            desc = (f"Price lower low, RSI higher low\n"
                    f"Price: {fp(x.price1)} → {fp(x.price2)}\n")
        return (f"{head}\nSymbol: {sr['symbol']} ({sr['ticker']}) | {sr['tf']}\n{desc}"
                f"RSI: {x.rsi1:.2f} → {x.rsi2:.2f}\n"
                f"Pivots: {t1}  →  {t2}\n"
                f"Now: {fp(price)}\n"
                f"⚠️ Alert only, not trading advice")

    def status_text(self):
        lines = ["Current RSI:"]
        for sr in self.series_list():
            try:
                df, rsi = self.fetch_rsi(sr)
                lines.append(f"{sr['symbol']} {sr['tf']}: RSI {rsi.iloc[-1]:.2f} | "
                             f"{fp(df['close'].iloc[-1])} | {self.fmt_time(df.index[-1] + pd_timedelta(sr['tf']))}")
            except Exception as e:
                lines.append(f"{sr['symbol']} {sr['tf']}: error ({e})")
        return "\n".join(lines)

    # ------------------------------------------------------------- loop
    def run_once(self):
        now = time.time()
        self.poll_commands()
        for sr in self.series_list():
            try:
                alerts, val, price, ts = self.check_series(sr, now)
                log.info("%-9s %-4s %-7s RSI=%6.2f price=%s last_closed=%s alerts=%d",
                         sr["symbol"], sr["tf"], sr["source"], val, f"{fp(price)}",
                         self.fmt_time(ts + pd_timedelta(sr["tf"])), len(alerts))
                for a in alerts:
                    self.send(a)
            except Exception as e:
                log.error("%s %s failed: %s", sr["symbol"], sr["tf"], e)
        save_json(self.state_path, self.state)

    def run_forever(self):
        interval = int(self.cfg.get("check_interval_seconds", 60))
        log.info("started: %d series, every %ss, dry_run=%s",
                 len(list(self.series_list())), interval, self.dry_run)
        while not _stop:
            self.run_once()
            for _ in range(interval):
                if _stop:
                    break
                time.sleep(1)
                if not self.dry_run and _ % 5 == 4:
                    self.poll_commands()   # answer Telegram commands quickly
        log.info("stopped")


def fp(x):
    """Price format: 5 decimals for forex, 2 for gold/indices/crypto."""
    return f"{x:,.5f}" if abs(x) < 20 else f"{x:,.2f}"


def pd_timedelta(tf):
    import pandas as pd
    return pd.Timedelta(seconds=TF_SECONDS[tf])


def main():
    ap = argparse.ArgumentParser(description="RSI → Telegram alert bot")
    ap.add_argument("--config", default=str(BASE / "config.yaml"))
    ap.add_argument("--once", action="store_true", help="run one check and exit")
    ap.add_argument("--dry-run", action="store_true", help="print alerts, do not send")
    ap.add_argument("--status", action="store_true", help="print current RSI table")
    ap.add_argument("--log-level", default="INFO")
    a = ap.parse_args()
    logging.basicConfig(level=a.log_level, format="%(asctime)s %(levelname)s %(message)s")

    def _sig(*_):
        global _stop
        _stop = True
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    bot = Bot(Path(a.config), a.dry_run)
    if a.status:
        print(bot.status_text())
    if a.once:
        bot.run_once()
    else:
        bot.run_forever()


if __name__ == "__main__":
    main()
