import json
import os
import time
from datetime import datetime, timedelta, timezone
import requests

# ==========================================================
# 1. CONFIGURATION (PASTE YOUR TELEGRAM DETAILS BELOW)
# ==========================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "PASTE_YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "PASTE_YOUR_CHAT_ID_HERE")

DEFAULT_CAPITAL = 100.0        # Change anytime in Telegram with: /capital 200
MAX_RISK_PCT = 0.02            # Hard cap: never risk >2% of bankroll on 1 call
MIN_RISK_PCT = 0.01            # Floor: 1% minimum risk (min $1)
KELLY_FRACTION = 0.25          # Quarter-Kelly sizing for smooth drawdown control
DAILY_STOP_LOSS_PCT = 0.03     # Auto-pause for the day at -3% drawdown
MAX_CONSECUTIVE_LOSSES = 2     # Auto-pause after 2 losses in a row
MIN_EDGE = 0.07                # Require at least +7% edge
MIN_LIMIT_PRICE = 0.42         # Skip longshots
MAX_LIMIT_PRICE = 0.54         # Never chase >54c contracts
ENTRY_OFFSET_SEC = 150         # Scan 2m 30s into each 15m candle (:02:30, :17:30...)
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")
QUIET_STARTUP = os.getenv("QUIET_STARTUP", "0") == "1"
MAX_RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", "0"))

BINANCE_BASE = "https://data-api.binance.vision"
GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "BTC15mSniperBot/1.0"})


# ==========================================================
# 2. STATE STORAGE (SAVES BANKROLL & DAILY RESULTS)
# ==========================================================
def utc_now():
    return datetime.now(timezone.utc)


def today_str():
    return utc_now().strftime("%Y-%m-%d")


def default_state():
    return {
        "capital": DEFAULT_CAPITAL,
        "day": today_str(),
        "day_start_capital": DEFAULT_CAPITAL,
        "paused": False,
        "quiet_skips": False,
        "consecutive_losses": 0,
        "last_update_id": 0,
        "last_evaluated_epoch": 0,
        "last_report_day": "",
        "active_call": None,
        "stats": {
            "scanned": 0,
            "calls": 0,
            "skipped": 0,
            "wins": 0,
            "losses": 0,
            "pnl_usd": 0.0,
            "history": [],
        },
    }


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            base = default_state()
            base.update(data)
            return base
        except Exception:
            pass
    return default_state()


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# ==========================================================
# 3. TELEGRAM COMMANDS & ALERTS
# ==========================================================
def tg_send(text, chat_id=None):
    cid = str(chat_id or TELEGRAM_CHAT_ID)
    if "PASTE_YOUR" in TELEGRAM_BOT_TOKEN or "PASTE_YOUR" in cid:
        print(f"\n[PREVIEW]\n{text}\n")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        SESSION.post(
            url,
            json={"chat_id": cid, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        print(f"Telegram send error: {e}")


def poll_telegram_commands(state):
    if "PASTE_YOUR" in TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"timeout": 1, "offset": state["last_update_id"] + 1}
    try:
        r = SESSION.get(url, params=params, timeout=5)
        data = r.json()
        if not data.get("ok"):
            return
        for upd in data.get("result", []):
            state["last_update_id"] = upd["update_id"]
            msg = upd.get("message", {})
            text = (msg.get("text") or "").strip()
            cid = str(msg.get("chat", {}).get("id", ""))
            if not text or (
                str(TELEGRAM_CHAT_ID) != "PASTE_YOUR_CHAT_ID_HERE"
                and cid != str(TELEGRAM_CHAT_ID)
            ):
                continue
            handle_command(text, cid, state)
        save_state(state)
    except Exception:
        pass


def handle_command(text, cid, state):
    parts = text.split()
    cmd = parts[0].lower()

    if cmd in ("/start", "/help"):
        tg_send(
            "<b>BTC 15m Polymarket Sniper Bot</b>\n\n"
            "<b>Commands:</b>\n"
            "/capital 100 — Set your total investment amount ($)\n"
            "/status — Show bankroll, PnL & bot state\n"
            "/report — Show today's Wins, Losses & Net PnL\n"
            "/quiet — Toggle SKIP notifications ON/OFF\n"
            "/pause or /resume — Pause or resume auto calls",
            cid,
        )
    elif cmd in ("/capital", "/bankroll", "/set"):
        if len(parts) < 2:
            tg_send("Usage: <code>/capital 100</code>", cid)
            return
        try:
            amt = float(parts[1].replace("$", "").replace(",", ""))
            if amt < 10:
                tg_send("Minimum bankroll is $10 so sizing stays safe.", cid)
                return
            state["capital"] = round(amt, 2)
            state["day_start_capital"] = round(amt, 2)
            state["consecutive_losses"] = 0
            state["paused"] = False
            save_state(state)
            min_bet = max(1.0, round(amt * MIN_RISK_PCT, 2))
            max_bet = max(1.0, round(amt * MAX_RISK_PCT, 2))
            stop_usd = round(amt * DAILY_STOP_LOSS_PCT, 2)
            tg_send(
                f"<b>Capital Updated: ${amt:,.2f}</b>\n"
                f"• Exact bet per call: <b>${min_bet:.2f} – ${max_bet:.2f}</b> (Quarter-Kelly, max {MAX_RISK_PCT*100:.0f}%)\n"
                f"• Auto Daily Stop-Loss: <b>-${stop_usd:.2f} (-{DAILY_STOP_LOSS_PCT*100:.0f}%)</b>\n"
                f"• Auto-pause after <b>{MAX_CONSECUTIVE_LOSSES}</b> losses in a row.",
                cid,
            )
        except ValueError:
            tg_send("Enter a valid number, e.g. <code>/capital 150</code>", cid)
    elif cmd == "/status":
        s = state["stats"]
        status = "PAUSED" if state["paused"] else "ACTIVE"
        tg_send(
            f"<b>Bot Status: {status}</b>\n"
            f"• Bankroll: <b>${state['capital']:,.2f}</b>\n"
            f"• Today PnL: <b>${s['pnl_usd']:+.2f}</b>\n"
            f"• Calls Today: <b>{s['calls']}</b> (W: {s['wins']} | L: {s['losses']} | Skipped: {s['skipped']})\n"
            f"• Quiet Skip Mode: <b>{'ON' if state['quiet_skips'] else 'OFF'}</b>",
            cid,
        )
    elif cmd == "/report":
        tg_send(format_daily_report(state, header="ON-DEMAND DAILY REPORT"), cid)
    elif cmd == "/pause":
        state["paused"] = True
        save_state(state)
        tg_send("Calls <b>PAUSED</b>. Send <code>/resume</code> anytime.", cid)
    elif cmd == "/resume":
        state["paused"] = False
        state["consecutive_losses"] = 0
        save_state(state)
        tg_send("Calls <b>RESUMED</b>.", cid)
    elif cmd == "/quiet":
        state["quiet_skips"] = not state["quiet_skips"]
        save_state(state)
        mode = "ON (only BUY calls)" if state["quiet_skips"] else "OFF (shows SKIPs too)"
        tg_send(f"Quiet mode is now <b>{mode}</b>.", cid)


# ==========================================================
# 3b. GROK BOT APP PING (WEBHOOK) ON EACH BUY CALL
# ==========================================================
PING_URL = "https://api2.cursor.sh/automations/webhook/3b7df285-2862-5a3e-976e-cb4a23e083d9"
PING_SECRET_FILE = os.getenv("PING_SECRET_FILE", ".webhook_secret")


def ping_app(res, state):
    try:
        secret = os.getenv("PING_SECRET", "").strip()
        if not secret and os.path.exists(PING_SECRET_FILE):
            with open(PING_SECRET_FILE, "r", encoding="utf-8") as f:
                secret = f.read().strip()
        if not secret:
            return
        ist = timezone(timedelta(hours=5, minutes=30))
        t0 = datetime.fromtimestamp(res["candle_epoch"], tz=ist).strftime("%H:%M")
        t1 = datetime.fromtimestamp(res["candle_epoch"] + 900, tz=ist).strftime("%H:%M IST")
        payload = {
            "type": "BUY_CALL",
            "direction": res["direction"],
            "candle_window_ist": f"{t0}-{t1}",
            "stake_usd": res["stake"],
            "risk_pct": res["risk_pct"],
            "bankroll_usd": state["capital"],
            "limit_price": res["maker_price"],
            "live_ask": res["best_ask"],
            "profit_if_win_usd": res["est_profit"],
            "model_prob": res["est_prob"],
            "edge": res["edge"],
            "btc_spot": res["spot"],
            "btc_open": res["open_price"],
            "score": res["score"],
            "reasons": res["reasons"],
            "url": res["url"],
        }
        r = SESSION.post(PING_URL, json=payload, headers={"Authorization": f"Bearer {secret}"}, timeout=10)
        print(f"App ping status: {r.status_code}")
    except Exception as e:
        print(f"App ping error: {e}")


# ==========================================================
# 4. LIVE MARKET DATA (BINANCE + POLYMARKET)
# ==========================================================
def fetch_binance_klines(interval="1m", limit=60):
    url = f"{BINANCE_BASE}/api/v3/klines"
    r = SESSION.get(
        url, params={"symbol": "BTCUSDT", "interval": interval, "limit": limit}, timeout=10
    )
    r.raise_for_status()
    return [
        {
            "open_time": int(k[0]) // 1000,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "vol": float(k[5]),
            "taker_buy_vol": float(k[9]),
        }
        for k in r.json()
    ]


def fetch_binance_orderbook_imbalance(limit=20):
    url = f"{BINANCE_BASE}/api/v3/depth"
    r = SESSION.get(url, params={"symbol": "BTCUSDT", "limit": limit}, timeout=10)
    r.raise_for_status()
    book = r.json()
    bid_vol = sum(float(b[1]) for b in book.get("bids", []))
    ask_vol = sum(float(a[1]) for a in book.get("asks", []))
    total = bid_vol + ask_vol
    return (bid_vol - ask_vol) / total if total > 0 else 0.0


def fetch_polymarket_15m_quotes(candle_epoch):
    """Pulls active 15m BTC Up/Down book from Polymarket Gamma + CLOB APIs."""
    slug = f"btc-updown-15m-{candle_epoch}"
    try:
        ev = SESSION.get(f"{GAMMA_BASE}/events/slug/{slug}", timeout=10)
        if ev.status_code != 200:
            return None
        markets = ev.json().get("markets") or []
        if not markets:
            return None
        mkt = markets[0]
        outcomes = (
            json.loads(mkt["outcomes"])
            if isinstance(mkt.get("outcomes"), str)
            else mkt.get("outcomes", [])
        )
        token_ids = (
            json.loads(mkt["clobTokenIds"])
            if isinstance(mkt.get("clobTokenIds"), str)
            else mkt.get("clobTokenIds", [])
        )
        if len(outcomes) < 2 or len(token_ids) < 2:
            return None

        quotes = {"slug": slug, "url": f"https://polymarket.com/event/{slug}"}
        for name, tid in zip(outcomes, token_ids):
            key = "UP" if ("up" in name.lower() or "yes" in name.lower()) else "DOWN"
            bk = SESSION.get(
                f"{CLOB_BASE}/book", params={"token_id": tid}, timeout=10
            ).json()
            # Explicitly sort bids high->low and asks low->high
            bids = sorted([float(x["price"]) for x in bk.get("bids", [])], reverse=True)
            asks = sorted([float(x["price"]) for x in bk.get("asks", [])])
            best_bid = bids[0] if bids else 0.49
            best_ask = asks[0] if asks else 0.51
            # $0-fee Maker Limit target: step 1c inside spread if spread >= 2c, else join best bid
            maker_limit = (
                round(min(best_ask - 0.01, best_bid + 0.01), 2)
                if (best_ask - best_bid) >= 0.02
                else round(best_bid, 2)
            )
            quotes[key] = {
                "best_bid": round(best_bid, 3),
                "best_ask": round(best_ask, 3),
                "maker_limit": max(0.01, min(0.99, maker_limit)),
            }
        if "UP" in quotes and "DOWN" in quotes:
            return quotes
    except Exception as e:
        print(f"Polymarket fetch warning ({slug}): {e}")
    return None


# ==========================================================
# 5. 5-PILLAR SNIPER ENGINE
# ==========================================================
def calc_ema(values, period):
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def calc_rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(-period, 0)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(-period, 0)]
    avg_g, avg_l = sum(gains) / period, sum(losses) / period
    if avg_l == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + avg_g / avg_l))


def calc_atr(klines, period=14):
    trs = [
        max(
            klines[i]["high"] - klines[i]["low"],
            abs(klines[i]["high"] - klines[i - 1]["close"]),
            abs(klines[i]["low"] - klines[i - 1]["close"]),
        )
        for i in range(1, len(klines))
    ]
    return sum(trs[-period:]) / max(1, len(trs[-period:]))


def calc_vwap(klines):
    pv = sum(((k["high"] + k["low"] + k["close"]) / 3.0) * k["vol"] for k in klines)
    v = sum(k["vol"] for k in klines)
    return pv / v if v > 0 else klines[-1]["close"]


def evaluate_signal(candle_epoch, state):
    k1m = fetch_binance_klines("1m", 60)
    k15m = fetch_binance_klines("15m", 5)
    ob_imb = fetch_binance_orderbook_imbalance(20)
    poly = fetch_polymarket_15m_quotes(candle_epoch)

    curr_15m = next((c for c in k15m if c["open_time"] == candle_epoch), k15m[-1])
    open_price = curr_15m["open"]
    spot = k1m[-1]["close"]
    closes_1m = [k["close"] for k in k1m]

    atr_1m = max(calc_atr(k1m, 14), spot * 0.0002)
    vwap_60 = calc_vwap(k1m)
    ema9 = calc_ema(closes_1m[-30:], 9)
    ema21 = calc_ema(closes_1m[-40:], 21)
    rsi14 = calc_rsi(closes_1m, 14)

    recent_vol = sum(k["vol"] for k in k1m[-3:])
    recent_buy = sum(k["taker_buy_vol"] for k in k1m[-3:])
    taker_buy_ratio = (recent_buy / recent_vol) if recent_vol > 0 else 0.50

    lead_atr = (spot - open_price) / atr_1m
    score, reasons = 0, []

    # Pillar 1: Locked-open early momentum (skip chop <0.35 ATR & extreme spikes >2.2 ATR)
    if 0.35 <= lead_atr <= 2.20:
        score += 1
        reasons.append(f"+{lead_atr:.2f} ATR above open")
    elif -2.20 <= lead_atr <= -0.35:
        score -= 1
        reasons.append(f"{lead_atr:.2f} ATR below open")
    elif abs(lead_atr) > 2.20:
        return {"action": "SKIP", "reason": f"Overextended spike ({lead_atr:+.2f} ATR) — snapback trap", "spot": spot, "open": open_price}
    else:
        return {"action": "SKIP", "reason": f"Flat chop ({lead_atr:+.2f} ATR) — coin-flip zone", "spot": spot, "open": open_price}

    # Pillar 2: 60m VWAP trend
    if spot > vwap_60:
        score += 1
        reasons.append("Above 60m VWAP")
    else:
        score -= 1
        reasons.append("Below 60m VWAP")

    # Pillar 3: Short-term EMA momentum
    if ema9 > ema21:
        score += 1
        reasons.append("EMA9 > EMA21")
    else:
        score -= 1
        reasons.append("EMA9 < EMA21")

    # Pillar 4: Last 3-min aggressive taker flow
    if taker_buy_ratio >= 0.56:
        score += 1
        reasons.append(f"Taker buys {taker_buy_ratio*100:.0f}%")
    elif taker_buy_ratio <= 0.44:
        score -= 1
        reasons.append(f"Taker sells {(1 - taker_buy_ratio)*100:.0f}%")

    # Pillar 5: L2 Order-book depth imbalance
    if ob_imb >= 0.12:
        score += 1
        reasons.append(f"Bid-heavy book ({ob_imb:+.2f})")
    elif ob_imb <= -0.12:
        score -= 1
        reasons.append(f"Ask-heavy book ({ob_imb:+.2f})")

    # Require 4+ of 5 pillars aligned
    if abs(score) < 4:
        return {"action": "SKIP", "reason": f"Mixed confluence ({score:+d}/5) — need 4+/5", "spot": spot, "open": open_price}

    direction = "UP" if score > 0 else "DOWN"

    # Anti-exhaustion RSI guard
    if direction == "UP" and rsi14 > 72:
        return {"action": "SKIP", "reason": f"RSI overbought ({rsi14:.1f}) — trap filter", "spot": spot, "open": open_price}
    if direction == "DOWN" and rsi14 < 28:
        return {"action": "SKIP", "reason": f"RSI oversold ({rsi14:.1f}) — bounce filter", "spot": spot, "open": open_price}

    # Conservative probability estimate (capped at 66%)
    est_prob = round(min(0.66, 0.57 + (0.04 if abs(score) == 5 else 0.0) + min(0.05, abs(lead_atr) * 0.025)), 3)

    if poly and direction in poly:
        maker_price = poly[direction]["maker_limit"]
        best_ask = poly[direction]["best_ask"]
        mkt_url = poly["url"]
    else:
        maker_price, best_ask = 0.50, 0.51
        mkt_url = f"https://polymarket.com/event/btc-updown-15m-{candle_epoch}"

    if not (MIN_LIMIT_PRICE <= maker_price <= MAX_LIMIT_PRICE):
        return {
            "action": "SKIP",
            "reason": f"{direction} ({score:+d}/5), but limit ${maker_price:.2f} outside ${MIN_LIMIT_PRICE:.2f}–${MAX_LIMIT_PRICE:.2f} value zone",
            "spot": spot,
            "open": open_price,
        }

    edge = round(est_prob - maker_price, 3)
    if edge < MIN_EDGE:
        return {
            "action": "SKIP",
            "reason": f"{direction} edge too thin (+{edge*100:.1f}% < +{MIN_EDGE*100:.0f}% min) at ${maker_price:.2f}",
            "spot": spot,
            "open": open_price,
        }

    # Quarter-Kelly sizing
    full_kelly = max(0.0, (est_prob - maker_price) / (1.0 - maker_price))
    risk_pct = min(MAX_RISK_PCT, max(MIN_RISK_PCT, full_kelly * KELLY_FRACTION))
    stake = round(max(1.0, state["capital"] * risk_pct), 2)
    est_profit = round(stake * ((1.0 - maker_price) / maker_price), 2)

    return {
        "action": f"BUY_{direction}",
        "direction": direction,
        "candle_epoch": candle_epoch,
        "open_price": open_price,
        "spot": spot,
        "score": score,
        "est_prob": est_prob,
        "maker_price": maker_price,
        "best_ask": best_ask,
        "edge": edge,
        "stake": stake,
        "risk_pct": round(risk_pct * 100, 2),
        "est_profit": est_profit,
        "reasons": reasons,
        "url": mkt_url,
    }


# ==========================================================
# 6. AUTO-GRADING & END-OF-DAY REPORT
# ==========================================================
def settle_active_call(state):
    call = state.get("active_call")
    if not call or time.time() < call["candle_epoch"] + 915:
        return
    try:
        k15m = fetch_binance_klines("15m", 6)
        settled = next((c for c in k15m if c["open_time"] == call["candle_epoch"]), None)
        if not settled:
            return

        actual = "UP" if settled["close"] >= settled["open"] else "DOWN"
        won = actual == call["direction"]

        if won:
            pnl = round(call["stake"] * ((1.0 - call["maker_price"]) / call["maker_price"]), 2)
            state["stats"]["wins"] += 1
            state["consecutive_losses"] = 0
            badge = "WON"
        else:
            pnl = -call["stake"]
            state["stats"]["losses"] += 1
            state["consecutive_losses"] += 1
            badge = "LOST"

        state["capital"] = round(state["capital"] + pnl, 2)
        state["stats"]["pnl_usd"] = round(state["stats"]["pnl_usd"] + pnl, 2)
        state["active_call"] = None

        daily_dd = (state["capital"] - state["day_start_capital"]) / max(1.0, state["day_start_capital"])
        breaker = ""
        if daily_dd <= -DAILY_STOP_LOSS_PCT:
            state["paused"] = True
            breaker = f"\n\n<b>DAILY STOP-LOSS HIT (-{DAILY_STOP_LOSS_PCT*100:.0f}%).</b> Calls auto-paused until tomorrow."
        elif state["consecutive_losses"] >= MAX_CONSECUTIVE_LOSSES:
            state["paused"] = True
            breaker = f"\n\n<b>{MAX_CONSECUTIVE_LOSSES} LOSSES IN A ROW.</b> Auto-paused. Send /resume if needed."

        save_state(state)
        tg_send(
            f"<b>RESULT: {badge} ({call['direction']})</b>\n"
            f"• Candle: ${settled['open']:,.2f} -> ${settled['close']:,.2f} (<b>{actual}</b>)\n"
            f"• Stake: ${call['stake']:.2f} @ ${call['maker_price']:.2f} Limit\n"
            f"• PnL: <b>${pnl:+.2f}</b> | New Bankroll: <b>${state['capital']:,.2f}</b>"
            f"{breaker}"
        )
    except Exception as e:
        print(f"Settlement error: {e}")


def format_daily_report(state, header="END-OF-DAY REPORT"):
    s = state["stats"]
    finished = s["wins"] + s["losses"]
    wr = (s["wins"] / finished * 100.0) if finished > 0 else 0.0
    roi = (s["pnl_usd"] / max(1.0, state["day_start_capital"])) * 100.0
    return (
        f"<b>{header} ({state['day']})</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• 15m Candles Scanned: <b>{s['scanned']}</b>\n"
        f"• Sniper Calls Fired: <b>{s['calls']}</b>\n"
        f"• Chop Candles Skipped: <b>{s['skipped']}</b>\n"
        f"• Wins: <b>{s['wins']}</b> | Losses: <b>{s['losses']}</b>\n"
        f"• Win Rate: <b>{wr:.1f}%</b>\n"
        f"• Net Day PnL: <b>${s['pnl_usd']:+.2f} ({roi:+.2f}%)</b>\n"
        f"• Ending Bankroll: <b>${state['capital']:,.2f}</b>"
    )


# ==========================================================
# 7. MAIN 24/7 LOOP
# ==========================================================
def main():
    state = load_state()
    print("BTC 15m Polymarket Sniper Bot running...")
    if not QUIET_STARTUP:
        tg_send(
        f"<b>Bot Online!</b>\n"
        f"Bankroll: <b>${state['capital']:,.2f}</b>\n"
        f"Send <code>/capital 100</code> anytime to set your total investment amount."
        )

    start_ts = time.time()
    while True:
        if MAX_RUN_SECONDS > 0 and (time.time() - start_ts) >= MAX_RUN_SECONDS:
            if state["active_call"] is None or (time.time() - start_ts) >= MAX_RUN_SECONDS + 1000:
                print(f"{utc_now().isoformat()} shift end: MAX_RUN_SECONDS reached, exiting cleanly", flush=True)
                save_state(state)
                break
        try:
            poll_telegram_commands(state)
            settle_active_call(state)

            now = utc_now()
            now_ts = int(now.timestamp())

            # Automatic End-of-Day Report at 23:55 UTC
            if now.hour == 23 and now.minute >= 55 and state["last_report_day"] != state["day"]:
                tg_send(format_daily_report(state))
                state["last_report_day"] = state["day"]
                save_state(state)

            # Reset counters at 00:00 UTC
            if today_str() != state["day"]:
                if state["last_report_day"] != state["day"]:
                    tg_send(format_daily_report(state))
                state["day"] = today_str()
                state["day_start_capital"] = state["capital"]
                state["paused"] = False
                state["consecutive_losses"] = 0
                state["stats"] = {"scanned": 0, "calls": 0, "skipped": 0, "wins": 0, "losses": 0, "pnl_usd": 0.0, "history": []}
                save_state(state)

            # Evaluate once per 15m candle at +2m 30s past the open
            candle_epoch = (now_ts // 900) * 900
            elapsed = now_ts - candle_epoch
            if now_ts % 300 < 6:
                print(f"{now.isoformat()} heartbeat elapsed={elapsed} paused={state['paused']} active={state['active_call'] is not None} last_eval={state['last_evaluated_epoch']}", flush=True)

            if (
                not state["paused"]
                and state["active_call"] is None
                and ENTRY_OFFSET_SEC <= elapsed <= ENTRY_OFFSET_SEC + 90
                and state["last_evaluated_epoch"] != candle_epoch
            ):
                state["last_evaluated_epoch"] = candle_epoch
                state["stats"]["scanned"] += 1
                res = evaluate_signal(candle_epoch, state)
                print(f"{now.isoformat()} scan {candle_epoch}: {res.get('action')} {res.get('reason', res.get('direction'))}", flush=True)

                if res["action"] == "SKIP":
                    state["stats"]["skipped"] += 1
                    save_state(state)
                    if not state["quiet_skips"]:
                        tg_send(
                            f"<b>SKIP ({datetime.fromtimestamp(candle_epoch, tz=timezone.utc).strftime('%H:%M UTC')})</b>\n"
                            f"BTC: ${res['spot']:,.2f} (Open ${res['open']:,.2f})\n"
                            f"Reason: {res['reason']}"
                        )
                else:
                    state["stats"]["calls"] += 1
                    state["active_call"] = res
                    save_state(state)
                    t_start = datetime.fromtimestamp(candle_epoch, tz=timezone.utc).strftime("%H:%M")
                    t_end = datetime.fromtimestamp(candle_epoch + 900, tz=timezone.utc).strftime("%H:%M UTC")
                    tg_send(
                        f"<b>SNIPER CALL: BUY {res['direction']}</b> ({t_start}–{t_end})\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"• <b>Exact Bet Size:</b> ${res['stake']:.2f} ({res['risk_pct']}% of ${state['capital']:,.2f})\n"
                        f"• <b>Order Type:</b> LIMIT BUY @ <b>${res['maker_price']:.2f}</b> ($0 Maker Fee)\n"
                        f"• <b>Live Ask:</b> ${res['best_ask']:.2f} (Do NOT market buy!)\n"
                        f"• <b>Profit if Win:</b> +${res['est_profit']:.2f}\n"
                        f"• <b>Model Prob:</b> {res['est_prob']*100:.1f}% | Edge: +{res['edge']*100:.1f}%\n"
                        f"• <b>BTC Live:</b> ${res['spot']:,.2f} (Open: ${res['open_price']:,.2f})\n"
                        f"• <b>Reasons ({abs(res['score'])}/5):</b> {', '.join(res['reasons'])}\n"
                        f"• <a href=\"{res['url']}\">Open Polymarket 15m Market</a>"
                    )
                    ping_app(res, state)
        except Exception as e:
            import traceback; print(f"Loop error: {e}"); traceback.print_exc()

        time.sleep(5)


if __name__ == "__main__":
    main()
