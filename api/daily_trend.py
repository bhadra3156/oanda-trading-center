"""
Daily-trend Telegram alerts (replaces the H4 GROQ signals).

Rule, the same "D" arrow the Trading Machine shows on its board:
  BULLISH = last daily close above the 50-day EMA AND the EMA rising over 5 days
  BEARISH = last daily close below the 50-day EMA AND the EMA falling over 5 days
  otherwise FLAT

An alert fires only when a market FLIPS to Bullish or Bearish, judged on
completed daily candles. Flips are sent once per weekday at the London open
(07:00 UTC), because the auto-trader's safety check only allows trades in the
London / New York sessions, and the daily candle closes at 22:00 UTC.

Each alert offers a trade (reply YES / NO on Telegram):
  entry = live price, stop = 1.5 x daily ATR(14), target = 2.5 x daily ATR(14),
  size  = 1% of balance (reduced for correlated open trades), rounded DOWN.
  If even 1 unit would risk more than 1%, no trade is offered.
"""
import math, logging, asyncio
from datetime import datetime, timezone

from api.live import BOARD_INSTRUMENTS, slope_dir, atr
from api.auto_trader import (
    safety_check, add_pending_trade, get_correlation_adjustment, RISK_PERCENT,
)

logger = logging.getLogger(__name__)

DAILY_INSTRUMENTS = list(BOARD_INSTRUMENTS)   # the Trading Machine's 13 markets
SEND_HOUR_UTC   = 7        # London open
SEND_WINDOW_MIN = 45       # send any time 07:00-07:45 UTC (loop runs every few minutes)
REPLY_MINUTES   = 60       # how long a YES stays valid
SL_ATR, TP_ATR  = 1.5, 2.5

NAMES = {
    "XAU_USD": "Gold", "NATGAS_USD": "Natural Gas", "WTICO_USD": "WTI Oil", "CORN_USD": "Corn",
    "WHEAT_USD": "Wheat", "SUGAR_USD": "Sugar", "SPX500_USD": "S&P 500", "UK100_GBP": "UK 100",
    "GBP_JPY": "GBP/JPY", "GBP_CAD": "GBP/CAD", "USD_JPY": "USD/JPY", "EUR_USD": "EUR/USD", "GBP_USD": "GBP/USD",
}
# OANDA price precision per instrument (orders with more decimals are rejected)
DP = {
    "XAU_USD": 3, "NATGAS_USD": 3, "WTICO_USD": 3, "CORN_USD": 3, "WHEAT_USD": 3, "SUGAR_USD": 5,
    "SPX500_USD": 1, "UK100_GBP": 1, "GBP_JPY": 3, "GBP_CAD": 5, "USD_JPY": 3, "EUR_USD": 5, "GBP_USD": 5,
}
WORD = {"up": "BULLISH", "down": "BEARISH", "flat": "FLAT"}
# word to reply with on Telegram, e.g. "YES GOLD"
REPLY_WORD = {
    "XAU_USD": "GOLD", "NATGAS_USD": "NATGAS", "WTICO_USD": "OIL", "CORN_USD": "CORN", "WHEAT_USD": "WHEAT",
    "SUGAR_USD": "SUGAR", "SPX500_USD": "SPX", "UK100_GBP": "FTSE", "GBP_JPY": "GBPJPY", "GBP_CAD": "GBPCAD",
    "USD_JPY": "USDJPY", "EUR_USD": "EURUSD", "GBP_USD": "GBPUSD",
}


# ═══════════════════════════ pure logic (testable) ═══════════════════════════
def detect_flip(closes, lookback=20):
    """closes: completed daily closes, oldest first.
    Returns (now, before) when the trend has just turned up/down, else None.
    'before' is the last non-flat trend in the previous `lookback` days ('flat' if none),
    so Bullish -> Flat -> Bullish wobbles do not alert twice."""
    if len(closes) < 62:
        return None
    now, yday = slope_dir(closes), slope_dir(closes[:-1])
    if now not in ("up", "down") or yday == now:
        return None
    before = "flat"
    for k in range(1, lookback + 1):
        if len(closes) - k < 60:
            break
        t = slope_dir(closes[:-k])
        if t != "flat":
            before = t
            break
    return (now, before) if before != now else None


def gbp_to_quote(inst, mids):
    """How many units of the instrument's quote currency one GBP buys."""
    quote = inst.split("_")[1]
    if quote == "GBP":
        return 1.0
    m = mids.get("GBP_" + quote)
    return float(m) if m else None


def size_units(balance_gbp, risk_pct, stop_dist, gbp_quote, corr_mult=1.0):
    """Units so the stop loses at most risk_pct of the balance. Rounded DOWN, never up."""
    if not (balance_gbp > 0 and stop_dist > 0 and gbp_quote and gbp_quote > 0):
        return 0
    risk_quote = balance_gbp * risk_pct / 100.0 * corr_mult * gbp_quote
    return int(math.floor(risk_quote / stop_dist))


def plan(inst, trend, bid, ask, daily_atr):
    """Entry / stop / target for a market order in the trend direction."""
    dp = DP.get(inst, 5)
    buy = trend == "up"
    entry = ask if buy else bid
    sg = 1 if buy else -1
    return {
        "direction": "BUY" if buy else "SELL",
        "entry": round(entry, dp),
        "sl": round(entry - sg * SL_ATR * daily_atr, dp),
        "tp": round(entry + sg * TP_ATR * daily_atr, dp),
        "stop_dist": SL_ATR * daily_atr,
    }


def due_key(now):
    """The date string to send for, if now is inside the weekday send window, else None."""
    if now.weekday() >= 5:
        return None
    mins = now.hour * 60 + now.minute
    if SEND_HOUR_UTC * 60 <= mins < SEND_HOUR_UTC * 60 + SEND_WINDOW_MIN:
        return now.strftime("%Y-%m-%d")
    return None


# ═══════════════════════════ OANDA + Telegram ═══════════════════════════
def snapshot(live_board):
    """Current daily trend for every market (for the dashboard and the alert job)."""
    out = {}
    for inst in DAILY_INSTRUMENTS:
        try:
            d = live_board.candles(inst, "D", 120)          # completed candles only
            closes = [c["close"] for c in d]
            a = atr([c["high"] for c in d], [c["low"] for c in d], closes, 14)
            flip = detect_flip(closes)
            out[inst] = {
                "name": NAMES.get(inst, inst),
                "trend": WORD[slope_dir(closes)] if len(closes) >= 60 else "FLAT",
                "flippedFrom": WORD[flip[1]] if flip else None,
                "atr": a[-1] if a and a[-1] else None,
                "closes": closes,
                "lastClose": d[-1]["time"] if d else None,
            }
        except Exception as e:
            logger.warning(f"[daily] {inst} candles failed: {e}")
            out[inst] = {"name": NAMES.get(inst, inst), "error": str(e)[:120]}
    return out


def run_daily_check(oanda, live_board, telegram, news_check=None, correlation_checker=None):
    """Find markets whose daily trend just flipped and alert each on Telegram."""
    if getattr(telegram, "_paused", False):
        logger.info("[daily] Telegram alerts paused (PAUSE) — skipping")
        return []
    snap = snapshot(live_board)
    flips = [(i, s) for i, s in snap.items() if s.get("flippedFrom")]
    if not flips:
        logger.info("[daily] no daily trend flips today")
        return []

    try:
        px = live_board.prices(max_age=0)
    except Exception:
        px = {}
    mids = {k: v.get("mid") for k, v in (px or {}).items() if isinstance(v, dict)}
    try:
        balance = float(oanda.get_account_summary().get("balance", 0))
        open_trades = oanda.get_open_trades()
    except Exception as e:
        balance, open_trades = 0.0, []
        logger.error(f"[daily] account read failed: {e}")

    sent = []
    for inst, s in flips:
        trend = "up" if s["trend"] == "BULLISH" else "down"
        name = s["name"]
        head = f"{'🟢' if trend == 'up' else '🔴'} *{name}*: daily trend turned *{s['trend']}* (was {s['flippedFrom'].lower()})"
        q = (px or {}).get(inst) or {}
        bid, ask, a = q.get("bid"), q.get("ask"), s.get("atr")
        if not (bid and ask and a):
            telegram.send(head + "\nNo trade offered: live price or daily ATR unavailable.")
            sent.append(inst); continue

        p = plan(inst, trend, float(bid), float(ask), float(a))
        price_line = f"\nPrice `{p['entry']}` · daily ATR `{round(a, DP.get(inst, 5))}`"

        if news_check:
            try:
                nb = news_check(inst)
                if nb.get("in_blackout"):
                    telegram.send(head + price_line + "\nNo trade offered: high-impact news window. Check again after the release.")
                    sent.append(inst); continue
            except Exception as e:
                logger.warning(f"[daily] news check failed: {e}")

        ok, reason = safety_check({"instrument": inst, "signal": p["direction"], "confidence": 100},
                                  oanda, correlation_checker)
        if not ok:
            telegram.send(head + price_line + f"\nNo trade offered: {reason}")
            sent.append(inst); continue

        mult = get_correlation_adjustment(inst, open_trades)
        units = size_units(balance, RISK_PERCENT, p["stop_dist"], gbp_to_quote(inst, mids), mult)
        if units < 1:
            telegram.send(head + price_line +
                          f"\nNo trade offered: a stop of 1.5 × daily ATR is too wide — even 1 unit would risk more than {RISK_PERCENT:g}% of your £{balance:,.2f} balance.")
            sent.append(inst); continue

        sig = {"instrument": inst, "signal": p["direction"], "entry": p["entry"], "sl": p["sl"], "tp": p["tp"],
               "confidence": 100, "atr": a, "session": "London open", "source": "daily"}
        add_pending_trade(sig, units, expiry_minutes=REPLY_MINUTES)
        short = REPLY_WORD.get(inst, inst.split("_")[0])
        telegram.send(
            head + price_line +
            f"\n---\n*{p['direction']} {units:,} units* at market"
            f"\nStop `{p['sl']}` (1.5×ATR) · Target `{p['tp']}` (2.5×ATR)"
            f"\nRisk ≈ {RISK_PERCENT * mult:g}% of balance" + (" (cut for a correlated open trade)" if mult < 1 else "") +
            f"\n---\nReply *YES {short}* to place it or *NO* to skip. Expires in {REPLY_MINUTES} min."
        )
        sent.append(inst)
    return sent


async def daily_trend_loop(oanda, live_board, telegram, news_check=None, correlation_checker=None):
    """Runs forever: once each weekday at the London open, alert daily-trend flips."""
    loop = asyncio.get_running_loop()
    done = None
    await asyncio.sleep(60)
    while True:
        try:
            key = due_key(datetime.now(timezone.utc))
            if key and key != done:
                done = key
                sent = await loop.run_in_executor(
                    None, lambda: run_daily_check(oanda, live_board, telegram, news_check, correlation_checker))
                logger.info(f"[daily] {key}: alerts for {sent}")
        except Exception as e:
            logger.error(f"[daily] loop error: {e}")
        await asyncio.sleep(180)
