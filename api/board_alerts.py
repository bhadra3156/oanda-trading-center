"""
Board alerts: Telegram messages that follow the OANDA Trading Machine's own rules.

After each 4H candle close the server rebuilds the Board (api/live.py), grades every
market with a Python copy of the Machine's confluence engine (score + buildPlan in the
Machine's page), applies the Machine's risk limits from the live OANDA account, and
sends a Telegram alert for each market that has newly become an A or B setup.

Replying "YES <market>" places the trade at market with the Board's stop, split in two
orders (half to T1 = 1.5R, half to T2 = 3R), like the Machine's execute page.
A-grade risks RISK_PCT of the balance, B-grade half of that, never more than the
daily/weekly loss budget left after the open trades' risk.

Settings (Render environment variables, all optional):
  BOARD_ALERTS        on/off   (default on)
  BOARD_RISK_PCT      1        % of balance risked on an A-grade trade (B = half)
  BOARD_DAILY_PCT     6        daily loss limit, % of balance (resets 00:00 London)
  BOARD_WEEKLY_PCT    10       weekly loss limit, % of balance (resets Monday 00:00 London)
  BOARD_MAX_OPEN      3        maximum open trades
  BOARD_REPLY_MIN     30       minutes a YES stays valid
  BOARD_GRADES        A        grades that alert: "A" or "A,B"
  BOARD_OFFER_TRADES  off      on = alerts offer YES-to-trade (off since the backtest lost money)
"""
import os, math, logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    LONDON = ZoneInfo("Europe/London")
except Exception:  # pragma: no cover
    LONDON = timezone.utc


def _env_num(k, d):
    try:
        return float(os.getenv(k, d))
    except (TypeError, ValueError):
        return float(d)


RISK_PCT = _env_num("BOARD_RISK_PCT", 1)
DAILY_PCT = _env_num("BOARD_DAILY_PCT", 6)
WEEKLY_PCT = _env_num("BOARD_WEEKLY_PCT", 10)
MAX_OPEN = int(_env_num("BOARD_MAX_OPEN", 3))
REPLY_MIN = int(_env_num("BOARD_REPLY_MIN", 30))
# Which grades alert: "A" (default, set 15 Dec 2026 at the user's request) or "A,B"
# YES-to-trade switched OFF on 15 Dec 2026: the 2-year backtest of these rules lost money.
# Alerts are information only unless BOARD_OFFER_TRADES=on is set on Render.
OFFER_TRADES = os.getenv("BOARD_OFFER_TRADES", "off").lower() == "on"
GRADES = tuple(g.strip().upper() for g in os.getenv("BOARD_GRADES", "A").split(",") if g.strip())
MOVE_LIMIT_R = 0.3
STATUS = {"version": "board-alerts-1", "lastRun": None, "lastSent": [], "lastGrades": {}, "lock": None}          # YES is refused if price has moved more than 0.3R from the alert's entry

NAMES = {
    "XAU_USD": "Gold", "NATGAS_USD": "Natural Gas", "WTICO_USD": "WTI Oil", "CORN_USD": "Corn",
    "WHEAT_USD": "Wheat", "SUGAR_USD": "Sugar", "SPX500_USD": "S&P 500", "UK100_GBP": "UK 100",
    "GBP_JPY": "GBP/JPY", "GBP_CAD": "GBP/CAD", "USD_JPY": "USD/JPY", "EUR_USD": "EUR/USD", "GBP_USD": "GBP/USD",
}
REPLY_WORD = {
    "XAU_USD": "GOLD", "NATGAS_USD": "NATGAS", "WTICO_USD": "OIL", "CORN_USD": "CORN", "WHEAT_USD": "WHEAT",
    "SUGAR_USD": "SUGAR", "SPX500_USD": "SPX", "UK100_GBP": "FTSE", "GBP_JPY": "GBPJPY", "GBP_CAD": "GBPCAD",
    "USD_JPY": "USDJPY", "EUR_USD": "EURUSD", "GBP_USD": "GBPUSD",
}
DP = {
    "XAU_USD": 3, "NATGAS_USD": 3, "WTICO_USD": 3, "CORN_USD": 3, "WHEAT_USD": 3, "SUGAR_USD": 5,
    "SPX500_USD": 1, "UK100_GBP": 1, "GBP_JPY": 3, "GBP_CAD": 5, "USD_JPY": 3, "EUR_USD": 5, "GBP_USD": 5,
}

# ═══════════════════ the Machine's confluence engine (copy of FIELDS / score / buildPlan) ═══════════════════
FIELDS = [
    ("bias", {"Strong Bull": 2, "Bull": 1, "Neutral": 0, "Bear": -1, "Strong Bear": -2}, 1.5),
    ("trend", {"Bullish": 1, "Bearish": -1}, 1.5),
    ("htf", {"Bullish": 1, "Bearish": -1}, 2),
    ("psar", {"Bull · strengthening": 1, "Bull · weakening": .5, "Bear · weakening": -.5, "Bear · strengthening": -1}, 1),
    ("mom", {"Rising · above 0": 1, "Rising · below 0": .5, "Falling · above 0": -.5, "Falling · below 0": -1}, 1),
    ("vol", {"Buyers in control": 1, "Balanced": 0, "Sellers in control": -1}, 1),
    ("div", {"None": 0, "RSI Regression Bull": 1, "RSI Regression Bear": -1, "Regular Bull": 1, "Regular Bear": -1,
             "Hidden Bull": 1, "Hidden Bear": -1}, 1),
    ("cloud", {"Above cloud": 1, "Inside cloud": 0, "Below cloud": -1}, 2),
    ("kumo", {"Green (bullish)": 1, "Grey/red (bearish)": -1}, .5),
    ("ema200", {"Above": 1, "Below": -1}, 1.5),
    ("bj", {"None": 0, "Buy (blue)": 1, "Sell (red)": -1}, 1),
]
_FMAP = {k: m for k, m, _ in FIELDS}


def _num(x):
    try:
        n = float(x)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def _fv(read, k):
    v = read.get(k)
    if v is None or v == "":
        return None
    return _FMAP[k].get(v)


def build_plan(sg, price, atr, read, stretched):
    sup, res = _num(read.get("sup")), _num(read.get("res"))
    entry = price - sg * 0.75 * atr if stretched else price
    stop_lvl = sup if sg == 1 else res
    dist = (entry - stop_lvl) * sg if stop_lvl is not None else None
    if dist is not None and 0.5 * atr <= dist <= 2.5 * atr:
        stop = stop_lvl - sg * 0.25 * atr
        why = "¼ ATR beyond " + ("support" if sg == 1 else "resistance")
    else:
        stop = entry - sg * 1.5 * atr
        why = "1.5 × ATR from entry"
    R = abs(entry - stop)
    obstacle = res if sg == 1 else sup
    note = None
    if obstacle is not None and 0 < (obstacle - entry) * sg < 1.5 * R:
        note = ("Resistance" if sg == 1 else "Support") + f" at {obstacle} comes before T1 ({(obstacle - entry) * sg / R:.2f}R away)."
    return {"side": "long" if sg == 1 else "short", "entryType": "Limit on pullback" if stretched else "Market",
            "entry": entry, "stop": stop, "stopWhy": why, "t1": entry + sg * 1.5 * R, "t2": entry + sg * 3 * R,
            "R": R, "obstacleNote": note}


def machine_score(read, instrument=None, event_blocks=None, locked=None):
    """Python copy of the Machine's score(read, ctx). Returns net, dir, grade, warnings, blocks, plan, sizeMult."""
    read = read or {}
    S, W, filled = 0.0, 0.0, 0
    for k, m, w in FIELDS:
        v = _fv(read, k)
        if v is None:
            continue
        filled += 1
        mult = 1.0
        if k == "div" and v != 0:
            db = _num(read.get("divBars"))
            if db is not None and db > 15:
                mult = 0.25 if db > 40 else 0.5
        if k == "bj" and v != 0:
            bb = _num(read.get("bjBars"))
            if bb is not None and bb > 20:
                mult = 0.25 if bb > 40 else 0.5
        S += v * w * mult
        W += (2 if k == "bias" else 1) * w
    rsi = _num(read.get("rsi"))
    if rsi is not None:
        S += 0.5 if rsi >= 55 else -0.5 if rsi <= 45 else 0
        W += 0.5
        filled += 1
    total = sum((2 if k == "bias" else 1) * w for k, _, w in FIELDS) + 0.5
    # JS Math.round rounds .5 up (Python's round() rounds half to even), so match the Machine
    net = math.floor(S / total * 100 + 0.5) if W else 0
    d = "long" if net >= 15 else "short" if net <= -15 else "none"
    sg = 1 if d == "long" else -1 if d == "short" else 0

    v = lambda k: _fv(read, k)
    warnings, blocks = [], []
    if filled < 6:
        blocks.append("Chart read incomplete.")
    if read.get("cloud") == "Inside cloud":
        blocks.append("Price is inside the Ichimoku cloud — no-trade zone.")
    if sg and v("htf") is not None and v("htf") == -sg and v("trend") == -sg:
        blocks.append("HTF trend and EMA 50/200 trend both point the other way.")
    if sg and v("htf") == -sg and v("trend") != -sg:
        warnings.append("HTF trend disagrees.")
    if sg and v("trend") == -sg and v("htf") == sg:
        warnings.append("EMA 50/200 trend disagrees with HTF.")
    if sg and v("ema200") == -sg:
        warnings.append("Price on the wrong side of the 200 EMA.")
    if sg and v("vol") == -sg:
        warnings.append(f"Volume pressure opposes ({read.get('vol')}).")
    if sg and v("div") == -sg:
        dbs = _num(read.get("divBars"))
        if dbs is None or dbs <= 15:
            warnings.append(f"Opposing {read.get('div')} divergence.")
    if sg and v("psar") is not None and v("psar") * sg == 0.5:
        warnings.append("PSAR trend weakening.")
    if sg and v("psar") is not None and v("psar") * sg < 0:
        warnings.append("PSAR opposes the trade.")
    if rsi is not None and sg == 1 and rsi >= 70:
        warnings.append(f"RSI {rsi} — stretched.")
    if rsi is not None and sg == -1 and rsi <= 30:
        warnings.append(f"RSI {rsi} — stretched to the downside.")
    if read.get("mcdx") == "Weak / absent" and sg:
        warnings.append("MCDX: little big-money participation.")
    if read.get("mcdx") == "Strong & fading" and sg:
        warnings.append("MCDX strength fading.")
    price, atr = _num(read.get("price")), _num(read.get("atr"))
    res, sup, pdh, pdl = (_num(read.get(k)) for k in ("res", "sup", "pdh", "pdl"))
    if price is not None and atr:
        near = lambda lvl: lvl is not None and abs(lvl - price) <= 0.5 * atr
        if sg == 1 and ((near(res) and res >= price) or (near(pdh) and pdh >= price)):
            warnings.append("Within ½ ATR of resistance/PDH.")
        if sg == -1 and ((near(sup) and sup <= price) or (near(pdl) and pdl <= price)):
            warnings.append("Within ½ ATR of support/PDL.")
    jpy_zone = instrument == "USD_JPY" and price is not None and price >= 157.5 and sg == 1
    if jpy_zone:
        warnings.append("USD/JPY above 157.5 — intervention risk zone.")
    for e in event_blocks or []:
        blocks.append(f"High-impact event: {e}")
    if locked:
        blocks.append(locked)

    mag = abs(net)
    if not sg or blocks:
        g = "SKIP"
    elif (mag >= 55 and v("htf") == sg and v("cloud") == sg and v("ema200") != -sg and v("vol") != -sg
          and not (v("div") == -sg and (_num(read.get("divBars")) is None or _num(read.get("divBars")) <= 15))):
        g = "A"
    elif mag >= 35 and v("htf") != -sg:
        g = "B"
    else:
        g = "C"
    if g == "A" and len(warnings) >= 3:
        g = "B"
    if g == "A" and jpy_zone:
        g = "B"
    stretched = rsi is not None and ((sg == 1 and rsi >= 68) or (sg == -1 and rsi <= 32))
    plan = build_plan(sg, price, atr, read, stretched) if sg and price is not None and atr else None
    return {"net": net, "dir": d, "grade": g, "warnings": warnings, "blocks": blocks, "plan": plan,
            "stretched": stretched, "sizeMult": 1 if g == "A" else 0.5 if g == "B" else 0}


# ═══════════════════ the Machine's risk limits, from the live OANDA account ═══════════════════
def london_keys(now):
    loc = now.astimezone(LONDON)
    today = loc.strftime("%Y-%m-%d")
    week = (loc - timedelta(days=loc.weekday())).strftime("%Y-%m-%d")
    return today, week


def gbp_per_quote(inst, mids):
    """Value in GBP of one unit of the instrument's quote currency."""
    q = inst.split("_")[1]
    if q == "GBP":
        return 1.0
    m = _num(mids.get("GBP_" + q))
    return 1.0 / m if m else None


def trade_risk_gbp(t, mids):
    """GBP lost if an open OANDA trade hits its stop (0 when the stop is at/through breakeven)."""
    try:
        units = float(t.get("currentUnits"))
        entry = float(t["price"])
    except (TypeError, ValueError, KeyError):
        return 0.0
    sl = _num((t.get("stopLossOrder") or {}).get("price"))
    f = gbp_per_quote(t.get("instrument", "_GBP"), mids) or 0.0
    if sl is None:
        return None                                   # unknown: no stop on the trade
    sg = 1 if units > 0 else -1
    return max(0.0, (entry - sl) * sg * abs(units) * f)


def risk_state(balance, closed_trades, open_trades, mids, now, s=None):
    """Mirror of the Machine's riskState, with realised P&L taken from OANDA instead of the journal."""
    s = s or {"riskPct": RISK_PCT, "dailyPct": DAILY_PCT, "weeklyPct": WEEKLY_PCT, "maxOpen": MAX_OPEN}
    today, week = london_keys(now)
    realized = realized_week = 0.0
    for t in closed_trades or []:
        ct = t.get("closeTime")
        if not ct:
            continue
        try:
            day = datetime.fromisoformat(ct[:19].replace("Z", "")).replace(tzinfo=timezone.utc).astimezone(LONDON).strftime("%Y-%m-%d")
        except ValueError:
            continue
        pl = _num(t.get("realizedPL")) or 0.0
        if day == today:
            realized += pl
        if day >= week:
            realized_week += pl
    per_trade = balance * s["riskPct"] / 100
    open_risk, unknown = 0.0, 0
    for t in open_trades or []:
        r = trade_risk_gbp(t, mids)
        if r is None:
            unknown += 1
            r = per_trade                           # no stop: assume a full trade's risk
        open_risk += r
    daily_limit = balance * s["dailyPct"] / 100
    weekly_limit = balance * s["weeklyPct"] / 100
    loss_today, loss_week = max(0.0, -realized), max(0.0, -realized_week)
    budget = max(0.0, min(daily_limit - loss_today, weekly_limit - loss_week) - open_risk)
    allowed = min(per_trade, budget)
    lock = None
    if loss_week >= weekly_limit > 0:
        lock = f"Weekly loss limit hit (−{s['weeklyPct']:g}%). Trading locked until Monday (London time)."
    elif loss_today >= daily_limit > 0:
        lock = f"Daily loss limit hit (−{s['dailyPct']:g}%). Trading locked until tomorrow (London time)."
    elif len(open_trades or []) >= s["maxOpen"]:
        lock = f"Maximum {s['maxOpen']} open trades reached."
    elif allowed <= 0.0001:
        lock = "No daily risk budget left after open risk."
    return {"balance": balance, "realized": realized, "realizedWeek": realized_week, "lossToday": loss_today,
            "lossWeek": loss_week, "dailyLimit": daily_limit, "weeklyLimit": weekly_limit, "openRisk": open_risk,
            "unknownStops": unknown, "perTrade": per_trade, "budget": budget, "allowed": allowed, "lock": lock,
            "open": len(open_trades or [])}


def grade_lock(rk):
    """The Machine passes every lock except 'maximum open trades' into the grade (it then becomes SKIP)."""
    lk = rk.get("lock")
    return lk if lk and not lk.startswith("Maximum") else None


def size(rk, size_mult, stop_dist, inst, mids, corr_mult=1.0):
    """(units, risk_gbp): rounded DOWN so the stop never loses more than the Machine allows."""
    f = gbp_per_quote(inst, mids)
    risk = min(rk["perTrade"] * size_mult * corr_mult, rk["budget"])
    if not (f and stop_dist and stop_dist > 0 and risk > 0):
        return 0, 0.0
    units = int(math.floor(risk / (stop_dist * f)))
    return units, units * stop_dist * f


def split_units(units):
    """Two orders like the execute page: first half (rounded up) to T1, rest to T2."""
    if units >= 2:
        a = math.ceil(units / 2)
        return [(a, "t1"), (units - a, "t2")]
    return [(units, "t1")]


# ═══════════════════ alerts ═══════════════════
def _fmt(x, inst):
    return f"{x:.{DP.get(inst, 5)}f}"


def new_setups(scores, last):
    """Markets whose grade is in GRADES now and was not the same grade+direction at the previous 4H close."""
    out = []
    for inst, sc in scores.items():
        key = (sc["grade"], sc["dir"])
        if sc["grade"] in GRADES and last.get(inst) != key:
            out.append(inst)
    return out


def alert_text(inst, sc, units, risk_gbp, rk, offer, why_no=None, close_label=""):
    p = sc["plan"]
    name = NAMES.get(inst, inst)
    arrow = "🟢" if sc["dir"] == "long" else "🔴"
    lines = [f"{arrow} *{name}* {sc['dir'].upper()} — grade *{sc['grade']}* (score {sc['net']:+d})" + (f" · {close_label}" if close_label else "")]
    if p:
        lines.append(f"Entry {'~' if p['entryType'] == 'Market' else 'limit '}`{_fmt(p['entry'], inst)}` · Stop `{_fmt(p['stop'], inst)}` ({p['stopWhy']})")
        lines.append(f"T1 `{_fmt(p['t1'], inst)}` (1.5R) · T2 `{_fmt(p['t2'], inst)}` (3R)")
        if p.get("obstacleNote"):
            lines.append("⚠️ " + p["obstacleNote"])
    if sc["warnings"]:
        lines.append("Watch: " + " ".join(sc["warnings"][:3]))
    lines.append("---")
    if offer:
        parts = split_units(units)
        how = f"{parts[0][0]:,} to T1, {parts[1][0]:,} to T2" if len(parts) == 2 else "all to T1"
        lines.append(f"*{'BUY' if sc['dir'] == 'long' else 'SELL'} {units:,} units* at market ({how})")
        lines.append(f"Risk ≈ £{risk_gbp:,.2f} ({risk_gbp / rk['balance'] * 100:.2f}% of £{rk['balance']:,.2f})"
                     + (" · B-grade half size" if sc["grade"] == "B" else ""))
        lines.append(f"Reply *YES {REPLY_WORD.get(inst, inst)}* within {REPLY_MIN} min to place it, or *NO* to skip.")
    else:
        lines.append(f"No trade offered: {why_no}")
    return "\n".join(lines)


def run_after_close(board, oanda, live, telegram, last, news_check=None, corr_adjust=None,
                    add_pending=None, now=None, close_label="", dry=False):
    """Grade the Board with the Machine's rules and alert new A/B setups. Updates `last` in place.
    dry=True only records the grades (used after a server restart mid-candle). Returns the instruments alerted."""
    now = now or datetime.now(timezone.utc)
    px = {}
    try:
        px = live.prices(max_age=0) or {}
    except Exception as e:
        logger.warning(f"[board-alerts] prices failed: {e}")
    mids = {k: v.get("mid") for k, v in px.items() if isinstance(v, dict)}
    acct = oanda.get_account_summary()
    balance = float(acct.get("balance", 0))
    open_trades = oanda.get_open_trades()
    closed = oanda.get_trade_history(count=200)
    rk = risk_state(balance, closed, open_trades, mids, now)
    lock = grade_lock(rk)

    scores = {}
    for inst, m in (board.get("markets") or {}).items():
        if not (m and m.get("ok")):
            continue
        ev = []
        if news_check:
            try:
                nb = news_check(inst)
                if nb.get("in_blackout"):
                    ev.append(nb.get("message") or "news window")
            except Exception as e:
                logger.warning(f"[board-alerts] news check {inst}: {e}")
        scores[inst] = machine_score(m.get("read") or {}, inst, ev, lock)

    fresh = new_setups(scores, last)
    STATUS.update(lastRun=now.isoformat(), lock=rk["lock"], dry=dry,
                  lastGrades={i: f"{sc['grade']} {sc['dir']}" for i, sc in scores.items()})
    for inst, sc in scores.items():
        last[inst] = (sc["grade"], sc["dir"])
    if dry or not fresh or getattr(telegram, "_paused", False):
        return []

    sent = []
    open_insts = {t.get("instrument") for t in open_trades}
    for inst in fresh:
        sc = scores[inst]
        p = sc["plan"]
        q = px.get(inst) or {}
        why, units, risk_gbp = None, 0, 0.0
        if not OFFER_TRADES:
            why = "information only — automatic trading is switched off while new strategies are tested."
        elif not p:
            why = "no price/ATR for a plan."
        elif p["entryType"] != "Market":
            why = f"RSI is stretched — the Board says wait for a pullback to `{_fmt(p['entry'], inst)}`. Place it on the Trade page if it gets there."
        elif rk["lock"]:
            why = rk["lock"]
        elif inst in open_insts:
            why = "you already have this market open."
        elif q and q.get("tradeable") is False:
            why = "market closed right now."
        else:
            mult = corr_adjust(inst, open_trades) if corr_adjust else 1.0
            units, risk_gbp = size(rk, sc["sizeMult"], p["R"], inst, mids, mult)
            if units < 1:
                why = "even 1 unit would risk more than your limit allows."
        offer = why is None
        telegram.send(alert_text(inst, sc, units, risk_gbp, rk, offer, why, close_label))
        if offer and add_pending:
            add_pending({"instrument": inst, "signal": "BUY" if sc["dir"] == "long" else "SELL",
                         "entry": round(p["entry"], DP.get(inst, 5)), "sl": round(p["stop"], DP.get(inst, 5)),
                         "tp": round(p["t1"], DP.get(inst, 5)), "tp2": round(p["t2"], DP.get(inst, 5)),
                         "R": p["R"], "grade": sc["grade"], "risk_gbp": round(risk_gbp, 2),
                         "confidence": 100, "atr": p["R"],
                         "session": close_label, "source": "board"}, units, REPLY_MIN)
        sent.append(inst)
    STATUS["lastSent"] = sent
    return sent


def execute(trade, oanda, live, now=None):
    """Re-check the Machine's limits and the price, then place the trade as one or two market orders.
    Returns (ok, message)."""
    inst = trade["instrument"]
    now = now or datetime.now(timezone.utc)
    px = live.prices(max_age=0) or {}
    mids = {k: v.get("mid") for k, v in px.items() if isinstance(v, dict)}
    q = px.get(inst) or {}
    buy = trade["direction"] == "BUY"
    cur = _num(q.get("ask") if buy else q.get("bid"))
    if cur is None:
        return False, "no live price."
    if q.get("tradeable") is False:
        return False, "market is closed."
    if abs(cur - float(trade["entry"])) > MOVE_LIMIT_R * float(trade["R"]):
        return False, (f"price has moved to {_fmt(cur, inst)}, more than {MOVE_LIMIT_R:g}R from the alert's entry "
                       f"{_fmt(float(trade['entry']), inst)}. Re-check the Board.")
    if (float(trade["sl"]) - cur) * (1 if buy else -1) >= 0:
        return False, "price is already through the stop."
    open_trades = oanda.get_open_trades()
    if inst in {t.get("instrument") for t in open_trades}:
        return False, "you already have this market open."
    rk = risk_state(float(oanda.get_account_summary().get("balance", 0)),
                    oanda.get_trade_history(count=200), open_trades, mids, now)
    if rk["lock"]:
        return False, rk["lock"]
    units = int(trade["units"])
    f = gbp_per_quote(inst, mids)
    risk_now = abs(cur - float(trade["sl"])) * units * (f or 0)
    if f and risk_now > rk["allowed"] * 1.05:            # 5% tolerance for price drift
        units = int(math.floor(rk["allowed"] / (abs(cur - float(trade["sl"])) * f)))
        if units < 1:
            return False, "not enough risk budget left for even 1 unit."
    placed, refused = [], None
    for u, which in split_units(units):
        if u < 1:
            continue
        tp = trade["tp"] if which == "t1" else trade.get("tp2") or trade["tp"]
        try:
            oanda.place_order_with_levels(instrument=inst, units=u if buy else -u, stop_loss=trade["sl"], take_profit=tp)
        except Exception as e:
            if not placed:
                raise
            refused = f"The second order was NOT placed: {str(e)[:200]}"    # the first one is live
            break
        placed.append((u, which.upper(), tp))
    lines = [f"*TRADE PLACED* — {trade['direction']} {NAMES.get(inst, inst)} (grade {trade.get('grade')})",
             f"Price ~`{_fmt(cur, inst)}` · Stop `{trade['sl']}`"]
    lines += [f"{u:,} units → {w} `{tp}`" for u, w, tp in placed]
    lines.append(f"Risk ≈ £{abs(cur - float(trade['sl'])) * sum(p[0] for p in placed) * (f or 0):,.2f}")
    if refused:
        lines.append(refused)
    lines.append("Log it in the Trading Machine (Positions → Sync from OANDA) so the journal stays in step.")
    return True, "\n".join(lines)
