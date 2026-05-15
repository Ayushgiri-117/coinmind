"""
CoinMind Live Alert Bot
========================
Monitors 8 coins every hour using the exact same strategy
validated in the backtest. Sends Telegram alerts when a
real signal fires. NO auto-trading — alerts only.

SETUP (one time):
  1. pip install ccxt pandas pandas-ta-classic requests schedule
  2. Message @BotFather on Telegram → /newbot → copy TOKEN
  3. Message @userinfobot on Telegram → copy CHAT_ID
  4. Paste both below and run: python coinmind_bot.py

DEPLOY 24/7 (after testing locally):
  → Upload to Railway.app or any VPS
  → It runs forever even when your laptop is off
"""

import ccxt
import pandas as pd
import pandas_ta_classic as ta
import requests
import schedule
import time
import json
import os
from datetime import datetime

# ── YOUR CREDENTIALS ─────────────────────────────────────────────────────────
#TELEGRAM_TOKEN   = "8972670147:AAHCU0_edYqMfboVmwLuT90gwCNU708mYCI"      # from @BotFather
#TELEGRAM_CHAT_ID = "5564834970"        # from @userinfobot
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
# ─────────────────────────────────────────────────────────────────────────────

# ── TIER SYSTEM (same as backtest) ───────────────────────────────────────────
TIER1 = {
    "coins"        : ["BTC/USDT"],
    "buy_threshold": 70,
    "stop_loss"    : 0.06,
    "take_profit"  : 0.10,
    "trail_pct"    : 0.04,
    "label"        : "Tier 1 — Core"
}

TIER2 = {
    "coins"        : ["SOL/USDT", "AVAX/USDT", "LINK/USDT",
                      "MATIC/USDT", "BNB/USDT", "DOT/USDT", "ETH/USDT"],
    "buy_threshold": 75,
    "stop_loss"    : 0.10,
    "take_profit"  : 0.15,
    "trail_pct"    : 0.09,
    "label"        : "Tier 2 — Momentum"
}

ALL_COINS = TIER1["coins"] + TIER2["coins"]
TIMEFRAME = "4h"
CANDLES   = 250          # enough for MA200 + indicators

# ── STATE FILE — remembers open positions between runs ───────────────────────
STATE_FILE = "coinmind_state.json"

# ─────────────────────────────────────────────────────────────────────────────

exchange = ccxt.binance({"enableRateLimit": True})

# ── TELEGRAM ─────────────────────────────────────────────────────────────────
def send(message):
    """Send a Telegram message to your phone."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id"   : TELEGRAM_CHAT_ID,
            "text"      : message,
            "parse_mode": "HTML"
        }, timeout=10)
        if r.status_code != 200:
            print(f"  Telegram error: {r.text}")
    except Exception as e:
        print(f"  Telegram failed: {e}")

# ── STATE ─────────────────────────────────────────────────────────────────────
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"positions": {}, "last_signals": {}}

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

# ── DATA ──────────────────────────────────────────────────────────────────────
def fetch_candles(symbol):
    raw = exchange.fetch_ohlcv(symbol, TIMEFRAME, limit=CANDLES)
    df  = pd.DataFrame(raw, columns=["time","open","high","low","close","volume"])
    df["time"] = pd.to_datetime(df["time"], unit="ms")
    df.set_index("time", inplace=True)
    return df

def add_indicators(df):
    df["rsi"]       = ta.rsi(df["close"], length=14)
    macd            = ta.macd(df["close"], fast=12, slow=26, signal=9)
    df["macd_diff"] = macd["MACDh_12_26_9"]
    vol_ma          = df["volume"].rolling(20).mean()
    df["vol_spike"] = df["volume"] > (vol_ma * 1.5)
    df["ma200"]     = df["close"].rolling(200).mean()
    df["ma50"]      = df["close"].rolling(50).mean()
    df["uptrend"]   = (df["close"] > df["ma200"]) & (df["ma50"] > df["ma200"])
    df["strength"]  = (df["close"] - df["ma200"]) / df["ma200"] * 100
    return df.dropna()

def composite_score(row):
    score = 50
    rsi   = row["rsi"]
    if rsi < 40: score += 15
    if rsi < 30: score += 10
    if rsi > 60: score -= 15
    if rsi > 70: score -= 10
    if row["macd_diff"] > 0: score += 15
    else:                    score -= 15
    if row["vol_spike"]:     score += 10
    if row["close"] > row["ma50"] > row["ma200"]: score += 5
    return max(0, min(100, score))

def get_tier(symbol):
    return TIER1 if symbol in TIER1["coins"] else TIER2

# ── SIGNAL MESSAGES ───────────────────────────────────────────────────────────
def buy_message(symbol, price, score, row, tier):
    rsi  = row["rsi"]
    macd = "Bullish ▲" if row["macd_diff"] > 0 else "Bearish ▼"
    vol  = "Yes ✓" if row["vol_spike"] else "No"
    stop = price * (1 - tier["stop_loss"])
    tgt  = price * (1 + tier["take_profit"])
    now  = datetime.now().strftime("%d %b %Y  %H:%M")

    return f"""
🟢 <b>BUY SIGNAL — {symbol}</b>
─────────────────────────
📅 {now}
💰 Price     : ${price:,.4f}
📊 Score     : {score}/100
🏷 {tier['label']}

<b>Signal breakdown:</b>
  RSI        : {rsi:.1f}  {"(oversold ✓)" if rsi < 40 else ""}
  MACD       : {macd}
  Vol spike  : {vol}
  Uptrend    : ✓ (above MA50 + MA200)

<b>Suggested levels:</b>
  Stop-loss  : ${stop:,.4f}  (-{tier['stop_loss']*100:.0f}%)
  Target     : ${tgt:,.4f}   (+{tier['take_profit']*100:.0f}%)

⚠️ This is an alert only. YOU decide whether to act.
"""

def sell_message(symbol, price, score, row, reason, entry_price=None):
    pnl_text = ""
    if entry_price:
        pnl = (price - entry_price) / entry_price * 100
        pnl_text = f"\n  P&L vs entry: {pnl:+.2f}%"
    now = datetime.now().strftime("%d %b %Y  %H:%M")

    return f"""
🔴 <b>SELL SIGNAL — {symbol}</b>
─────────────────────────
📅 {now}
💰 Price     : ${price:,.4f}
📊 Score     : {score}/100
📋 Reason    : {reason}{pnl_text}

⚠️ This is an alert only. YOU decide whether to act.
"""

def watchlist_message(watchlist):
    """Hourly summary of all coins being watched."""
    now  = datetime.now().strftime("%d %b  %H:%M")
    lines= [f"👁 <b>CoinMind Watchlist — {now}</b>", "─────────────────────────"]
    for item in watchlist:
        trend = "↑" if item["uptrend"] else "↓"
        bar   = "█" * int(item["score"] / 10) + "░" * (10 - int(item["score"] / 10))
        lines.append(
            f"{trend} <b>{item['symbol'].replace('/USDT',''):<6}</b>  "
            f"${item['price']:>10,.2f}  "
            f"RSI {item['rsi']:>5.1f}  "
            f"Score {item['score']:>3}  {bar}"
        )
    lines.append("")
    lines.append("🟢 Score ≥70 = bullish  🔴 Score ≤30 = bearish")
    return "\n".join(lines)

# ── MAIN SCAN LOOP ────────────────────────────────────────────────────────────
def scan():
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] Scanning {len(ALL_COINS)} coins...")
    state    = load_state()
    positions= state.get("positions", {})
    watchlist= []
    signals  = []

    # Fetch BTC first for relative strength benchmark
    try:
        btc_df  = fetch_candles("BTC/USDT")
        btc_df  = add_indicators(btc_df)
        btc_row = btc_df.iloc[-1]
        btc_str = btc_row["strength"]
    except Exception as e:
        print(f"  BTC benchmark failed: {e}")
        btc_str = 0

    for symbol in ALL_COINS:
        try:
            df    = fetch_candles(symbol)
            df    = add_indicators(df)
            row   = df.iloc[-1]
            price = row["close"]
            score = composite_score(row)
            tier  = get_tier(symbol)

            watchlist.append({
                "symbol" : symbol,
                "price"  : price,
                "score"  : score,
                "rsi"    : row["rsi"],
                "uptrend": bool(row["uptrend"]),
            })

            # ── Relative strength check for altcoins ──────────────────────
            if symbol != "BTC/USDT":
                coin_strength = row["strength"]
                if coin_strength < btc_str * 0.5:
                    print(f"  {symbol}: skipped (weaker than BTC)")
                    continue

            # ── Check existing position for exit ──────────────────────────
            if symbol in positions:
                pos        = positions[symbol]
                entry      = pos["entry"]
                peak       = pos.get("peak", entry)
                pnl_pct    = (price - entry) / entry

                # Update peak
                if price > peak:
                    positions[symbol]["peak"] = price
                    peak = price

                trail_price = peak * (1 - tier["trail_pct"])
                hit_trail   = price <= trail_price and pnl_pct > 0
                hit_stop    = pnl_pct <= -tier["stop_loss"]
                hit_target  = pnl_pct >= tier["take_profit"]
                rsi_weak    = row["rsi"] > 60
                signal_exit = score <= 32 and rsi_weak

                if hit_stop or hit_target or hit_trail or signal_exit:
                    reason = (
                        "Stop-loss hit" if hit_stop else
                        "Take-profit hit 🎯" if hit_target else
                        "Trailing stop 📈" if hit_trail else
                        "Signal weakening"
                    )
                    msg = sell_message(symbol, price, score, row, reason, entry)
                    send(msg)
                    signals.append(f"SELL {symbol} — {reason}")
                    del positions[symbol]
                    print(f"  {symbol}: SELL signal — {reason}")

            # ── Check for new entry ───────────────────────────────────────
            elif (score >= tier["buy_threshold"]
                  and row["uptrend"]
                  and symbol not in positions):

                msg = buy_message(symbol, price, score, row, tier)
                send(msg)
                signals.append(f"BUY {symbol} — score {score}")
                positions[symbol] = {
                    "entry"     : price,
                    "peak"      : price,
                    "entry_time": datetime.now().isoformat(),
                    "score"     : score,
                    "tier"      : tier["label"],
                }
                print(f"  {symbol}: BUY signal — score {score}")

            else:
                print(f"  {symbol}: score {score}  RSI {row['rsi']:.1f}  "
                      f"uptrend {'✓' if row['uptrend'] else '✗'}  — watching")

            time.sleep(0.3)

        except Exception as e:
            print(f"  {symbol}: error — {e}")

    # Save updated state
    state["positions"] = positions
    save_state(state)

    # Send hourly watchlist summary
    watchlist.sort(key=lambda x: x["score"], reverse=True)
    send(watchlist_message(watchlist))

    print(f"  Done. {len(signals)} signals fired. "
          f"{len(positions)} open positions tracked.")

# ── STARTUP MESSAGE ───────────────────────────────────────────────────────────
def startup():
    send(f"""
🚀 <b>CoinMind Bot Online</b>
─────────────────────────
Monitoring {len(ALL_COINS)} coins every hour.
Strategy: RSI + MACD + Trend filter
Tier 1: {', '.join(TIER1['coins'])}
Tier 2: {', '.join(TIER2['coins'])}

First scan starting now...
""")
    scan()

# ── SCHEDULE ──────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 56)
    print("  CoinMind Live Alert Bot")
    print("=" * 56)

    # Validate credentials
    if "YOUR_BOT_TOKEN" in TELEGRAM_TOKEN or "YOUR_CHAT_ID" in TELEGRAM_CHAT_ID:
        print("""
  ⚠️  Setup required before running:

  Step 1: Get your Telegram Bot Token
    → Open Telegram
    → Search @BotFather
    → Send: /newbot
    → Follow instructions
    → Copy the token it gives you

  Step 2: Get your Chat ID
    → Search @userinfobot on Telegram
    → Send any message
    → Copy the 'Id' number it shows

  Step 3: Paste both into this file:
    TELEGRAM_TOKEN   = "paste token here"
    TELEGRAM_CHAT_ID = "paste chat id here"

  Step 4: Run again.
        """)
    else:
        print(f"  Coins    : {', '.join(ALL_COINS)}")
        print(f"  Timeframe: {TIMEFRAME} candles")
        print(f"  Schedule : Every hour")
        print(f"  Starting up...\n")

        startup()

        # Run every hour at :00
        schedule.every().hour.at(":00").do(scan)

        print("\n  Bot running. Press Ctrl+C to stop.")
        while True:
            schedule.run_pending()
            time.sleep(30)
