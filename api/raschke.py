"""
Research round 3 (15 Dec 2026): Linda Raschke's published setups + trend following on a wider universe.

Runs as a low-priority child process:  python -m api.raschke
Results: Supabase otm_kv key "research_raschke"; plain text at GET /api/research/raschke.

Everything below was FIXED BEFORE ANY RESULT WAS SEEN.

Setups (published settings; nothing is tuned):
  HG   Holy Grail       ADX(14) > 30 and rising, price on the trend side of the 20 EMA; a bar whose low (high)
                        touches the 20 EMA; next bar buy (sell) stop beyond that bar's high (low);
                        stop at the pullback low (high) of the last 3 bars.               time limit 20 bars
  TS1  Turtle Soup +1   day 1 closes at/below the prior 20-day low (that low set >= 4 days earlier);
                        day 2 buy stop at the prior 20-day low; stop = lower of day 1/2 lows. time limit 5 bars
  ANTI The Anti         %D = 10-SMA of 7-bar %K rising 2 bars; %K pulled back >= 2 bars then hooks up while
                        %D still rises; next bar buy stop above the hook bar's high; stop = 3-bar low. 5 bars
  8020 80-20            yesterday opened in its top 20% and closed in its bottom 20%; today (hourly bars)
                        trades below yesterday's low by >= 0.1×ATR, then a buy stop at yesterday's low;
                        stop = today's low so far; flat at the end of the day.          (intraday)
  PIN  Momentum Pinball LBR/RSI = 3-period RSI of the 1-day change; < 30 → next day buy stop above the first
                        hourly bar's high, stop below its low; kept overnight only if in profit at that
                        day's close, out at the next day's close.                       (intraday + 1 day)
  GAP  3-day unfilled gap  gap down (open below yesterday's low, high stays below it); for 3 days a buy stop
                        above the gap day's high; stop at the gap day's low.             time limit 10 bars
  NR7  NR7 breakout     narrowest range of 7 days; next day buy stop above its high / sell stop below its
                        low (if both are hit the same day the loss is assumed); stop = other side.  5 bars
  (all mirrored for shorts)
Trade management for every daily setup: half off at 1.5R and the stop to breakeven, the rest trails
2×ATR(20) from the best close; time limit as above. A stop touch is assumed to come first within a bar.

Trend round (wider universe): T1 55/20 breakout and T3 daily-trend + 2×ATR trail (settings chosen in round 2),
and VT-TSMOM: each week long/short by the sign of the 12-month return, sized to 40% yearly volatility per market
(Moskowitz-Ooi-Pedersen), portfolio scaled to 10% volatility.

Costs: one current spread per round trip; OANDA's current financing rate for the market and direction.
Markets whose spread is more than 6% of their daily ATR are dropped for the short-term setups (costs dominate).

PASS (after costs), strict because many ideas are tested at once:
  a) 2013–2026 average R > 0 with t-statistic >= 2.5
  b) positive average R in each block: 2013–2019, 2020–2022, 2023–2026
  c) 2023–2026 profit factor >= 1.15 from >= 60 trades
  d) profitable in at least half of the markets it traded
  e) 2023–2026 account (GBP 706, 0.5% risk, 1.5% open-risk cap, 1% daily / 2.5% weekly loss stops,
     OANDA minimum sizes): worst drawdown < 20%
  VT-TSMOM (a portfolio, not trades): t-stat of daily returns >= 2.5 over 2013–2026, Sharpe > 0 in every block,
  2023–2026 Sharpe >= 0.5, worst drawdown at 10% volatility < 20%.
"""
import os, sys, math, time, logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("raschke")
VERSION = "raschke-2"
KEY = "research_raschke"
DATA_FROM = datetime(2012, 6, 1, tzinfo=timezone.utc)
EVAL_FROM = datetime(2013, 1, 1, tzinfo=timezone.utc)
BLOCKS = [("2013-2019", datetime(2013, 1, 1, tzinfo=timezone.utc), datetime(2020, 1, 1, tzinfo=timezone.utc)),
          ("2020-2022", datetime(2020, 1, 1, tzinfo=timezone.utc), datetime(2023, 1, 1, tzinfo=timezone.utc)),
          ("2023-2026", datetime(2023, 1, 1, tzinfo=timezone.utc), datetime(2100, 1, 1, tzinfo=timezone.utc))]
HOLDOUT = BLOCKS[2][1]
RISK_PCT, OPEN_CAP_PCT, DAY_LOSS_PCT, WEEK_LOSS_PCT = 0.5, 1.5, 1.0, 2.5
SPREAD_ATR_MAX = 0.06
ACCOUNTS = (706.0, 1206.0)

CANDIDATES = [
    # the Board's 13
    "XAU_USD", "NATGAS_USD", "WTICO_USD", "CORN_USD", "WHEAT_USD", "SUGAR_USD", "SPX500_USD", "UK100_GBP",
    "GBP_JPY", "GBP_CAD", "USD_JPY", "EUR_USD", "GBP_USD",
    # wider universe
    "NAS100_USD", "US30_USD", "DE30_EUR", "JP225_USD", "AU200_AUD", "XAG_USD", "XCU_USD", "BCO_USD",
    "USB10Y_USD", "USB02Y_USD", "DE10YB_EUR", "UK10YB_GBP",
    "AUD_USD", "NZD_USD", "USD_CAD", "USD_CHF", "EUR_JPY", "EUR_GBP", "AUD_JPY", "EUR_CHF",
]


# Round 3b (15 Dec 2026): every strategy is also judged BEFORE costs ("gross") and with Interactive Brokers
# micro-futures costs ("futures"): $1 (or €1) commission per side plus one tick of slippage per side, no financing
# mark-up (the futures price carries the interest difference, which the OANDA price history approximates).
FUTURES = {
    "XAU_USD": ("MGC", 10, 0.1, "USD"), "XAG_USD": ("SIL", 1000, 0.005, "USD"), "WTICO_USD": ("MCL", 100, 0.01, "USD"),
    "XCU_USD": ("MHG", 2500, 0.0005, "USD"), "SPX500_USD": ("MES", 5, 0.25, "USD"), "NAS100_USD": ("MNQ", 2, 0.25, "USD"),
    "US30_USD": ("MYM", 0.5, 1.0, "USD"), "DE30_EUR": ("FDXS", 1, 1.0, "EUR"), "EUR_USD": ("M6E", 12500, 0.0001, "USD"),
    "GBP_USD": ("M6B", 6250, 0.0001, "USD"), "AUD_USD": ("M6A", 10000, 0.0001, "USD"),
}
FUT_COMMISSION = 1.0


def fut_cost(inst):
    sym, mult, tick, ccy = FUTURES[inst]
    return 2 * (FUT_COMMISSION / mult + tick)          # round trip, in price units


# ───────────────────────── indicators ─────────────────────────
def atr(d, n=20):
    out, s = [None] * len(d), None
    for i in range(len(d)):
        tr = d[i]["high"] - d[i]["low"] if i == 0 else max(d[i]["high"] - d[i]["low"], abs(d[i]["high"] - d[i - 1]["close"]),
                                                           abs(d[i]["low"] - d[i - 1]["close"]))
        if i + 1 < n:
            s = (s or 0) + tr; continue
        s = (s + tr) / n if i + 1 == n else (s * (n - 1) + tr) / n
        out[i] = s
    return out


def ema(v, n):
    k, out, e = 2 / (n + 1), [None] * len(v), None
    for i, x in enumerate(v):
        if i + 1 < n:
            continue
        e = sum(v[i + 1 - n:i + 1]) / n if e is None else x * k + e * (1 - k)
        out[i] = e
    return out


def adx(d, n=14):
    pdm, ndm, tr = [0.0], [0.0], [d[0]["high"] - d[0]["low"]]
    for i in range(1, len(d)):
        up, dn = d[i]["high"] - d[i - 1]["high"], d[i - 1]["low"] - d[i]["low"]
        pdm.append(up if up > dn and up > 0 else 0.0); ndm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(d[i]["high"] - d[i]["low"], abs(d[i]["high"] - d[i - 1]["close"]), abs(d[i]["low"] - d[i - 1]["close"])))

    def wil(v):
        out, s = [None] * len(v), None
        for i in range(1, len(v)):
            if i < n:
                continue
            s = sum(v[i - n + 1:i + 1]) if s is None else s - s / n + v[i]
            out[i] = s
        return out
    st, sp, sn = wil(tr), wil(pdm), wil(ndm)
    dx = [None] * len(d)
    for i in range(len(d)):
        if st[i]:
            pdi, ndi = 100 * sp[i] / st[i], 100 * sn[i] / st[i]
            dx[i] = 100 * abs(pdi - ndi) / (pdi + ndi) if pdi + ndi else 0.0
    out, s, cnt = [None] * len(d), None, 0
    for i in range(len(d)):
        if dx[i] is None:
            continue
        cnt += 1
        if cnt < n:
            s = (s or 0) + dx[i]; continue
        s = (s + dx[i]) / n if cnt == n else (s * (n - 1) + dx[i]) / n
        out[i] = s
    return out


def rsi(v, n):
    out = [None] * len(v)
    g = l = None
    for i in range(1, len(v)):
        if v[i] is None or v[i - 1] is None:
            continue
        ch = v[i] - v[i - 1]
        up, dn = max(ch, 0), max(-ch, 0)
        if g is None:
            g, l, cnt = up, dn, 1
            continue
        g, l = (g * (n - 1) + up) / n, (l * (n - 1) + dn) / n
        out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


# ───────────────────────── trade management ─────────────────────────
def manage(bars, A, sg, fill_i, entry, stop0, max_bars, t_key="t", intraday_end=None):
    """Half off at 1.5R (stop to breakeven), rest trails 2×ATR(20) from the best close; time limit.
    Bars after the fill bar are walked; on the fill bar only a close through the stop exits."""
    R = abs(entry - stop0)
    if R <= 0:
        return None
    t1 = entry + sg * 1.5 * R
    stop, best = stop0, bars[fill_i]["close"]
    legs = [None, None]

    def done(px, why, i):
        for k in (0, 1):
            if legs[k] is None:
                legs[k] = (px, why, i)

    fb = bars[fill_i]                     # fill bar: a touch of the stop is assumed to come after the fill
    if (fb["low"] <= stop) if sg == 1 else (fb["high"] >= stop):
        done(stop, "stop", fill_i)
    last = min(len(bars) - 1, fill_i + max_bars) if intraday_end is None else min(len(bars) - 1, intraday_end)
    for j in range(fill_i + 1, last + 1):
        if legs[0] is not None and legs[1] is not None:
            break
        b = bars[j]
        hit = (b["low"] <= stop) if sg == 1 else (b["high"] >= stop)
        if hit:
            done(min(stop, b["open"]) if sg == 1 else max(stop, b["open"]), "stop", j); break
        if legs[0] is None and ((b["high"] >= t1) if sg == 1 else (b["low"] <= t1)):
            legs[0] = (max(t1, b["open"]) if sg == 1 else min(t1, b["open"]), "T1", j)
            stop = max(stop, entry) if sg == 1 else min(stop, entry)
        best = max(best, b["close"]) if sg == 1 else min(best, b["close"])
        if legs[0] is not None and A is not None and A[j]:
            trail = best - sg * 2 * A[j]
            stop = max(stop, trail) if sg == 1 else min(stop, trail)
    if legs[0] is None or legs[1] is None:
        done(bars[last]["close"], "time" if intraday_end is None else "end", last)
    xi = max(legs[0][2], legs[1][2])
    return {"sg": sg, "entry": entry, "R": R, "exits": [legs[0][0], legs[1][0]], "why": [legs[0][1], legs[1][1]],
            "t": bars[fill_i][t_key], "xt": bars[xi][t_key]}


def trigger_fill(b, sg, level):
    """Buy/sell stop at `level`: fill price if bar b trades through it (gap → open)."""
    if sg == 1 and b["high"] >= level:
        return max(level, b["open"])
    if sg == -1 and b["low"] <= level:
        return min(level, b["open"])
    return None


# ───────────────────────── daily setups: signals on daily bars, executed on hourly bars ─────────────────────────
# A signal is (i, [(sg, level), ...], stop, valid_days, max_days): formed at the close of daily bar i; from day i+1
# for `valid_days` days a stop order at `level`; with two candidates (NR7) the first one hit wins (both in the
# same hour = loss assumed). stop = number, or ("ext", base): the lower (higher) of base and the extreme traded
# BEFORE the fill hour (Turtle Soup +1's "lower of day 1 and day 2 lows", known at the time of entry).
def sig_holy_grail(d, A):
    C = [x["close"] for x in d]
    E, X = ema(C, 20), adx(d, 14)
    out = []
    for i in range(30, len(d) - 1):
        if X[i] is None or X[i - 1] is None or E[i] is None or not A[i] or not (X[i] > 30 and X[i] > X[i - 1]):
            continue
        if C[i - 1] > E[i - 1] and d[i]["low"] <= E[i] < d[i]["high"]:
            out.append((i, [(1, d[i]["high"])], min(x["low"] for x in d[i - 2:i + 1]), 1, 20))
        elif C[i - 1] < E[i - 1] and d[i]["high"] >= E[i] > d[i]["low"]:
            out.append((i, [(-1, d[i]["low"])], max(x["high"] for x in d[i - 2:i + 1]), 1, 20))
    return out


def sig_turtle_soup_plus_one(d, A):
    out = []
    for i in range(25, len(d) - 1):
        if not A[i]:
            continue
        prev = d[i - 20:i]
        lo = min(x["low"] for x in prev); lo_k = max(k for k, x in enumerate(prev) if x["low"] == lo)
        hi = max(x["high"] for x in prev); hi_k = max(k for k, x in enumerate(prev) if x["high"] == hi)
        if 20 - lo_k >= 4 and d[i]["close"] <= lo:
            out.append((i, [(1, lo)], ("ext", d[i]["low"]), 1, 5))
        elif 20 - hi_k >= 4 and d[i]["close"] >= hi:
            out.append((i, [(-1, hi)], ("ext", d[i]["high"]), 1, 5))
    return out


def sig_the_anti(d, A):
    K = [None] * len(d)
    for i in range(6, len(d)):
        w = d[i - 6:i + 1]; hh, ll = max(x["high"] for x in w), min(x["low"] for x in w)
        K[i] = 100 * (d[i]["close"] - ll) / (hh - ll) if hh > ll else 50.0
    D = [None] * len(d)
    for i in range(15, len(d)):
        D[i] = sum(K[i - 9:i + 1]) / 10
    out = []
    for i in range(20, len(d) - 1):
        if not A[i] or D[i - 2] is None:
            continue
        for sg in (1, -1):
            if ((D[i] - D[i - 1]) * sg > 0 and (D[i - 1] - D[i - 2]) * sg > 0 and (K[i - 1] - K[i - 2]) * sg < 0
                    and (K[i - 2] - K[i - 3]) * sg < 0 and (K[i] - K[i - 1]) * sg > 0):
                lvl = d[i]["high"] if sg == 1 else d[i]["low"]
                stp = min(x["low"] for x in d[i - 2:i + 1]) if sg == 1 else max(x["high"] for x in d[i - 2:i + 1])
                out.append((i, [(sg, lvl)], stp, 1, 5)); break
    return out


def sig_gap(d, A):
    out = []
    for i in range(21, len(d) - 1):
        y, g = d[i - 1], d[i]
        if not A[i]:
            continue
        if g["open"] < y["low"] and g["high"] < y["low"]:
            out.append((i, [(1, g["high"])], g["low"], 3, 10))
        elif g["open"] > y["high"] and g["low"] > y["high"]:
            out.append((i, [(-1, g["low"])], g["high"], 3, 10))
    return out


def sig_nr7(d, A):
    out = []
    for i in range(21, len(d) - 1):
        rng = d[i]["high"] - d[i]["low"]
        if not A[i] or rng <= 0 or any(d[k]["high"] - d[k]["low"] <= rng for k in range(i - 6, i)):
            continue
        out.append((i, [(1, d[i]["high"]), (-1, d[i]["low"])], None, 1, 5))   # stop = the other side
    return out


def h1_atr(d, A, h1, sl):
    """Daily ATR of the last COMPLETED day for every hourly bar."""
    out = [None] * len(h1)
    for i in range(1, len(d)):
        a, b = sl.get(i, (0, 0))
        for j in range(a, b):
            out[j] = A[i - 1]
    return out


def execute(sig, d, h1, sl, Ah):
    i, cands, stop, valid, max_days = sig
    a = sl.get(i + 1, (0, 0))[0]
    b = sl.get(min(len(d) - 1, i + valid), (0, 0))[1]
    if b <= a:
        return None
    ext = {1: None, -1: None}
    for j in range(a, b):
        bar = h1[j]
        hits = [(sg, lvl) for sg, lvl in cands if trigger_fill(bar, sg, lvl) is not None]
        if len(hits) == 2:                                   # NR7: both sides inside one hour → assume the loss
            sg, lvl = hits[0]
            other = cands[1][1] if sg == 1 else cands[0][1]
            return {"sg": sg, "entry": lvl, "R": abs(lvl - other), "exits": [other, other], "why": ["both", "both"],
                    "t": bar["t"], "xt": bar["t"]}
        if hits:
            sg, lvl = hits[0]
            px = trigger_fill(bar, sg, lvl)
            if stop is None:
                stp = cands[1][1] if sg == 1 else cands[0][1]
            elif isinstance(stop, tuple):
                base = stop[1]; e = ext[sg]
                stp = base if e is None else (min(base, e) if sg == 1 else max(base, e))
            else:
                stp = stop
            if (px - stp) * sg <= 0:
                return None
            end = sl.get(min(len(d) - 1, i + valid + max_days), (0, len(h1)))[1] - 1
            return manage(h1, Ah, sg, j, px, stp, 10 ** 6, intraday_end=end)
        ext[1] = bar["low"] if ext[1] is None else min(ext[1], bar["low"])
        ext[-1] = bar["high"] if ext[-1] is None else max(ext[-1], bar["high"])
    return None


DAILY_SETUPS = [("Holy Grail", sig_holy_grail), ("Turtle Soup +1", sig_turtle_soup_plus_one), ("The Anti", sig_the_anti),
                ("3-day unfilled gap", sig_gap), ("NR7 breakout", sig_nr7)]


# ───────────────────────── intraday setups (hourly bars) ─────────────────────────
def day_slices(d, h1):
    """Map each daily bar index to the hourly bars inside it."""
    out, j = {}, 0
    for i in range(len(d)):
        start = d[i]["t"]; end = d[i + 1]["t"] if i + 1 < len(d) else start + timedelta(days=1)
        while j < len(h1) and h1[j]["t"] < start:
            j += 1
        k = j
        while k < len(h1) and h1[k]["t"] < end:
            k += 1
        out[i] = (j, k)
    return out


def eighty_twenty(d, A, h1, sl):
    out = []
    for i in range(21, len(d) - 1):
        y = d[i]
        rng = y["high"] - y["low"]
        if rng <= 0 or not A[i]:
            continue
        o_pos, c_pos = (y["open"] - y["low"]) / rng, (y["close"] - y["low"]) / rng
        if o_pos >= 0.8 and c_pos <= 0.2:
            sg, level = 1, y["low"]
        elif o_pos <= 0.2 and c_pos >= 0.8:
            sg, level = -1, y["high"]
        else:
            continue
        a, b = sl.get(i + 1, (0, 0))
        if b - a < 3:
            continue
        armed, ext = False, None
        for j in range(a, b):
            bar = h1[j]
            if armed:                                       # stop = today's extreme BEFORE this hour
                px = trigger_fill(bar, sg, level)
                if px is not None:
                    tr = manage(h1, None, sg, j, px, ext, 10 ** 6, intraday_end=b - 1)
                    if tr:
                        out.append(tr)
                    break
            x = bar["low"] if sg == 1 else bar["high"]
            ext = x if ext is None else (min(ext, x) if sg == 1 else max(ext, x))
            if not armed and ((sg == 1 and ext <= level - 0.1 * A[i]) or (sg == -1 and ext >= level + 0.1 * A[i])):
                armed = True
    return out


def pinball(d, A, h1, sl):
    C = [x["close"] for x in d]
    roc = [None] + [C[i] - C[i - 1] for i in range(1, len(C))]
    L = rsi(roc, 3)
    out = []
    for i in range(21, len(d) - 2):
        if L[i] is None or not A[i]:
            continue
        sg = 1 if L[i] < 30 else -1 if L[i] > 70 else 0
        if not sg:
            continue
        a, b = sl.get(i + 1, (0, 0)); a2, b2 = sl.get(i + 2, (0, 0))
        if b - a < 3:
            continue
        fh = h1[a]
        level, stop = (fh["high"], fh["low"]) if sg == 1 else (fh["low"], fh["high"])
        for j in range(a + 1, b):
            px = trigger_fill(h1[j], sg, level)
            if px is None:
                continue
            # first day: managed to that day's close; carried to the next close only if in profit
            tr = manage(h1, None, sg, j, px, stop, 10 ** 6, intraday_end=b - 1)
            if tr and tr["why"][1] == "end" and (h1[b - 1]["close"] - px) * sg > 0 and b2 > a2:
                tr2 = manage(h1, None, sg, j, px, stop, 10 ** 6, intraday_end=b2 - 1)
                if tr2:
                    tr = tr2
            if tr:
                out.append(tr)
            break
    return out


# ───────────────────────── evaluation ─────────────────────────
def r_of(tr, spread, fin_long, fin_short):
    days = max(0.0, (tr["xt"] - tr["t"]).total_seconds() / 86400)
    gross = sum((x - tr["entry"]) * tr["sg"] for x in tr["exits"]) / 2 / tr["R"]
    rate = -(fin_long if tr["sg"] == 1 else fin_short)
    cost = (spread + rate / 365 * days * abs(tr["entry"])) / tr["R"]
    return gross - cost


def stats(rs):
    n = len(rs)
    if not n:
        return {"trades": 0}
    w = [r for r in rs if r > 0]; lo = [r for r in rs if r <= 0]
    m = sum(rs) / n
    sd = math.sqrt(sum((r - m) ** 2 for r in rs) / (n - 1)) if n > 1 else 0
    eq = pk = dd = 0.0; st = ws = 0
    for r in rs:
        eq += r; pk = max(pk, eq); dd = max(dd, pk - eq)
        st = st + 1 if r <= 0 else 0; ws = max(ws, st)
    gl = -sum(lo)
    return {"trades": n, "winRate": round(len(w) / n * 100, 1), "avgR": round(m, 3), "totalR": round(sum(rs), 1),
            "profitFactor": round(sum(w) / gl, 2) if gl > 0 else None, "tStat": round(m / sd * math.sqrt(n), 2) if sd else None,
            "maxDrawdownR": round(dd, 1), "worstLosingStreak": ws}


def account(trades, start, gbp_factor, info, sizer=None):
    """Holdout account: 0.5% risk, 1.5% open-risk cap, 1% daily and 2.5% weekly realised-loss stops, OANDA sizes.
    Drawdown is measured on closed trades (intraday swings of open trades are not marked)."""
    ev = sorted([t for t in trades if t["t"] >= HOLDOUT], key=lambda x: x["t"])
    bal = peak = start; dd = 0.0
    open_, skipped, taken = [], {"size": 0, "open-risk cap": 0, "loss stop": 0}, 0
    day_loss, week_loss, dkey, wkey = 0.0, 0.0, None, None
    for t in ev:
        for o in sorted([o for o in open_ if o["xt"] <= t["t"]], key=lambda o: o["xt"]):
            bal += o["pnl"]; open_.remove(o); peak = max(peak, bal); dd = max(dd, (peak - bal) / peak * 100)
            k, w = o["xt"].date(), o["xt"].isocalendar()[:2]
            if k != dkey: dkey, day_loss = k, 0.0
            if w != wkey: wkey, week_loss = w, 0.0
            day_loss += max(0.0, -o["pnl"]); week_loss += max(0.0, -o["pnl"])
        if (t["t"].date() == dkey and day_loss >= bal * DAY_LOSS_PCT / 100) or \
           (t["t"].isocalendar()[:2] == wkey and week_loss >= bal * WEEK_LOSS_PCT / 100):
            skipped["loss stop"] += 1; continue
        risk = bal * RISK_PCT / 100
        if sum(o["risk"] for o in open_) + risk > bal * OPEN_CAP_PCT / 100:
            skipped["open-risk cap"] += 1; continue
        if sizer:
            rg = sizer(t, risk)
            if not rg:
                skipped["size"] += 1; continue
        else:
            f = gbp_factor(t["inst"], t["t"])
            mn, prec = info.get(t["inst"], (1.0, 0))
            units = math.floor(risk / (t["R"] * f) * 10 ** prec) / 10 ** prec if f else 0
            if units < mn or units <= 0:
                skipped["size"] += 1; continue
            rg = units * t["R"] * f
        open_.append(dict(t, risk=rg, pnl=t["r"] * rg)); taken += 1
    for o in sorted(open_, key=lambda o: o["xt"]):
        bal += o["pnl"]; peak = max(peak, bal); dd = max(dd, (peak - bal) / peak * 100)
    return {"startGBP": start, "endGBP": round(bal, 2), "returnPct": round((bal / start - 1) * 100, 1),
            "maxDrawdownPct": round(dd, 1), "tradesTaken": taken, "skipped": skipped}


def judge(name, trades, gbp_factor, info, sizer=None):
    trades = sorted([t for t in trades if t["t"] >= EVAL_FROM], key=lambda x: x["t"])
    allr = [t["r"] for t in trades]
    full = stats(allr)
    blocks = {b: stats([t["r"] for t in trades if s <= t["t"] < e]) for b, s, e in BLOCKS}
    hold = blocks["2023-2026"]
    per = {}
    for t in trades:
        per.setdefault(t["inst"], []).append(t["r"])
    per = {k: stats(v) for k, v in per.items()}
    prof = sum(1 for s in per.values() if s["totalR"] > 0)
    accts = [account(trades, a, gbp_factor, info, sizer) for a in ACCOUNTS]
    checks = {
        "a) t>=2.5 over 2013-2026": bool(full.get("tStat") and full["tStat"] >= 2.5 and full["avgR"] > 0),
        "b) positive in every block": all(b.get("trades", 0) and b["avgR"] > 0 for b in blocks.values()),
        "c) 2023-26 PF>=1.15 and >=60 trades": bool(hold.get("profitFactor") and hold["profitFactor"] >= 1.15 and hold["trades"] >= 60),
        "d) profitable in >= half of markets": bool(per) and prof * 2 >= len(per),
        "e) account drawdown < 20%": accts[0]["maxDrawdownPct"] < 20,
    }
    return {"strategy": name, "pass": all(checks.values()), "checks": checks, "full": full, "blocks": blocks,
            "marketsProfitable": f"{prof} of {len(per)}",
            "perMarket": {k: {"n": v["trades"], "avgR": v["avgR"], "PF": v["profitFactor"]} for k, v in per.items()},
            "accounts": accts}


def vt_tsmom(data, insts, spreads, fin):
    """Weekly sign of 12-month return, 40%/yr volatility per market, portfolio scaled to 10% yearly volatility."""
    days = sorted({x["t"].date() for i in insts for x in data[i]["d"] if x["t"] >= EVAL_FROM})
    closes = {i: {x["t"].date(): x["close"] for x in data[i]["d"]} for i in insts}
    series = {i: [(x["t"].date(), x["close"]) for x in data[i]["d"]] for i in insts}
    idx = {i: {dt: k for k, (dt, _) in enumerate(series[i])} for i in insts}
    w = {i: 0.0 for i in insts}
    rets = []
    for n, day in enumerate(days):
        r, active = 0.0, 0
        for i in insts:
            k = idx[i].get(day)
            if k is None or k < 253:
                continue
            c, c1 = series[i][k][1], series[i][k - 1][1]
            if w[i]:
                fr = -(fin.get(i, {}).get("long", -0.03) if w[i] > 0 else fin.get(i, {}).get("short", -0.03))
                r += w[i] * (c / c1 - 1) - abs(w[i]) * fr / 365
            active += 1
            last_of_week = n + 1 == len(days) or days[n + 1].isocalendar()[1] != day.isocalendar()[1]
            if last_of_week:
                rs = [math.log(series[i][m][1] / series[i][m - 1][1]) for m in range(k - 59, k + 1)]
                mu = sum(rs) / 60; vol = math.sqrt(sum((x - mu) ** 2 for x in rs) / 59 * 252)
                sig = 1 if c > series[i][k - 252][1] else -1
                nw = sig * 0.40 / vol if vol > 0 else 0.0
                r -= abs(nw - w[i]) * spreads.get(i, 0.0) / c / 2
                w[i] = nw
        rets.append((day, r / max(1, active)))
    import statistics as stt
    def summ(rr):
        if len(rr) < 20:
            return {"days": len(rr)}
        m, s = stt.mean(rr), stt.pstdev(rr)
        return {"days": len(rr), "annualReturnPct": round(m * 252 * 100, 2), "annualVolPct": round(s * math.sqrt(252) * 100, 2),
                "sharpe": round(m / s * math.sqrt(252), 2) if s else None}
    allr = [x for _, x in rets]
    sd = stt.pstdev(allr) or 1e-9
    scale = 0.10 / (sd * math.sqrt(252))
    eq, pk, dd = 1.0, 1.0, 0.0
    for x in allr:
        eq *= 1 + x * scale; pk = max(pk, eq); dd = max(dd, 1 - eq / pk)
    blocks = {b: summ([x for dt, x in rets if s.date() <= dt < e.date()]) for b, s, e in BLOCKS}
    full = summ(allr)
    tstat = round(stt.mean(allr) / sd * math.sqrt(len(allr)), 2)
    checks = {"t>=2.5 over 2013-2026": tstat >= 2.5,
              "Sharpe > 0 in every block": all((b.get("sharpe") or -1) > 0 for b in blocks.values()),
              "2023-26 Sharpe >= 0.5": (blocks["2023-2026"].get("sharpe") or -1) >= 0.5,
              "drawdown at 10% vol < 20%": dd < 0.20}
    return {"strategy": "VT-TSMOM (40%/market, 10% portfolio vol)", "pass": all(checks.values()), "checks": checks,
            "full": dict(full, tStat=tstat), "blocks": blocks, "maxDrawdownPctAt10Vol": round(dd * 100, 1),
            "endEquityAt10Vol": round(eq, 2), "markets": len(insts)}


def run(client, account_id, progress=None, save=None, now=None):
    import oandapyV20.endpoints.accounts as accounts
    import oandapyV20.endpoints.pricing as pricing
    from api.board_backtest import fetch
    from api import research as rs
    now = now or datetime.now(timezone.utc)
    r = accounts.AccountInstruments(accountID=account_id)
    client.request(r)
    avail = {x["name"]: x for x in r.response.get("instruments", [])}
    insts = [i for i in CANDIDATES if i in avail]
    info = {i: (float(avail[i].get("minimumTradeSize", 1)), int(avail[i].get("tradeUnitsPrecision", 0))) for i in insts}
    fin = {}
    for i in insts:
        f = avail[i].get("financing") or {}
        if "longRate" in f:
            fin[i] = {"long": float(f["longRate"]), "short": float(f["shortRate"])}
    conv = [c for c in ("GBP_USD", "GBP_JPY", "GBP_CAD", "EUR_GBP", "GBP_AUD", "GBP_CHF", "GBP_NZD") if c in avail]
    pr = pricing.PricingInfo(accountID=account_id, params={"instruments": ",".join(sorted(set(insts) | set(conv)))})
    client.request(pr)
    spreads = {}
    for p in pr.response.get("prices", []):
        try:
            spreads[p["instrument"]] = float(p["asks"][0]["price"]) - float(p["bids"][0]["price"])
        except (KeyError, IndexError, ValueError):
            pass
    result = {"version": VERSION, "status": "running", "markets": insts, "missing": [i for i in CANDIDATES if i not in avail],
              "risk": {"riskPct": RISK_PCT, "openRiskCapPct": OPEN_CAP_PCT, "dailyLossPct": DAY_LOSS_PCT, "weeklyLossPct": WEEK_LOSS_PCT},
              "spreadsNow": spreads, "results": []}
    data = {}
    for k, i in enumerate(sorted(set(insts) | set(conv))):
        data[i] = {"d": fetch(client, i, "D", DATA_FROM, now)}
        if progress: progress(f"daily {i} ({k + 1})")

    def gbp_factor(inst, t):
        q = inst.split("_")[1]
        if q == "GBP":
            return 1.0
        for pair, inv in (("GBP_" + q, True), (q + "_GBP", False)):
            dd = (data.get(pair) or {}).get("d")
            if dd:
                lo, hi = 0, len(dd) - 1
                while lo < hi:
                    m = (lo + hi + 1) // 2
                    if dd[m]["t"] <= t: lo = m
                    else: hi = m - 1
                return 1 / dd[lo]["close"] if inv else dd[lo]["close"]
        return None

    A = {i: atr(data[i]["d"], 20) for i in insts}
    cheap = []
    for i in insts:
        a = [x for x in A[i][-250:] if x]
        ratio = spreads.get(i, 0) / (sum(a) / len(a)) if a else 1
        if ratio <= SPREAD_ATR_MAX:
            cheap.append(i)
    result["shortTermMarkets"] = cheap
    result["spreadToATR"] = {i: round(spreads.get(i, 0) / (sum(x for x in A[i][-250:] if x) / max(1, len([x for x in A[i][-250:] if x]))), 4) for i in insts}

    def fut_sizer(t, risk):
        """Whole micro contracts; returns the GBP risked, or None when 1 contract is too big."""
        sym, mult, tick, ccy = FUTURES[t["inst"]]
        per = t["R"] * mult * (gbp_factor("X_" + ccy, t["t"]) or 0)
        n = math.floor(risk / per) if per > 0 else 0
        return n * per if n >= 1 else None

    def brief(j):
        return {k: j[k] for k in ("pass", "checks", "full", "blocks", "marketsProfitable", "accounts") if k in j}

    def finish(name, raw):
        for t in raw:
            f = fin.get(t["inst"], {"long": -0.03, "short": -0.03})
            t["r"] = r_of(t, spreads.get(t["inst"], 0.0), f["long"], f["short"])
        main = judge(name, raw, gbp_factor, info)
        gross = [dict(t, r=r_of(t, 0.0, 0.0, 0.0)) for t in raw]
        fut = [dict(t, r=r_of(t, fut_cost(t["inst"]), 0.0, 0.0)) for t in raw if t["inst"] in FUTURES]
        main["views"] = {"before costs": brief(judge(name, gross, gbp_factor, info)),
                         "IBKR micro futures": brief(judge(name, fut, gbp_factor, info, fut_sizer)) if fut else None}
        result["results"].append(main)
        if save: save(result)

    # trend round on the wider universe (all markets; costs matter less for slow trades)
    for name, make in (("Trend: 55/20 breakout", lambda i: rs.s1_breakout(i, data[i]["d"], 55, 20)),
                       ("Trend: daily trend + 2×ATR trail", lambda i: rs.s3_trend(i, data[i]["d"], 2))):
        if progress: progress(f"testing {name}")
        raw = []
        for i in insts:
            for t in make(i):
                raw.append({"inst": i, "sg": t["sg"], "entry": t["entry"], "R": t["R"], "exits": [t["exit"], t["exit"]],
                            "why": [t["why"]] * 2, "t": t["t"], "xt": t["xt"]})
        finish(name, raw)
    if progress: progress("testing VT-TSMOM")
    result["results"].append(vt_tsmom(data, insts, spreads, fin))
    if save: save(result)

    # every short-term setup is executed on hourly bars, one market at a time (memory)
    raw = {name: [] for name, _ in DAILY_SETUPS}
    raw["80-20"], raw["Momentum Pinball"] = [], []
    for k, i in enumerate(cheap):
        d = data[i]["d"]
        h1 = fetch(client, i, "H1", DATA_FROM, now)
        sl = day_slices(d, h1)
        Ah = h1_atr(d, A[i], h1, sl)
        for name, fn in DAILY_SETUPS:
            busy = None
            for sig in fn(d, A[i]):
                if busy is not None and d[sig[0]]["t"] <= busy:
                    continue                                 # one trade at a time per setup and market
                tr = execute(sig, d, h1, sl, Ah)
                if tr:
                    tr["inst"] = i; raw[name].append(tr); busy = tr["xt"]
        for t in eighty_twenty(d, A[i], h1, sl):
            t["inst"] = i; raw["80-20"].append(t)
        for t in pinball(d, A[i], h1, sl):
            t["inst"] = i; raw["Momentum Pinball"].append(t)
        del h1, sl, Ah
        if progress: progress(f"short-term setups {i} ({k + 1}/{len(cheap)})")
    for name in raw:
        finish(name, raw[name])
    result["status"] = "done"; result["finishedAt"] = datetime.now(timezone.utc).isoformat()
    return result


def main():
    logging.basicConfig(level=logging.INFO)
    try:
        os.nice(19)
    except Exception:
        pass
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from api import board_backtest as bt
    from api.oanda import OandaClient
    started = datetime.now(timezone.utc).isoformat()
    latest = {"version": VERSION, "status": "running", "startedAt": started, "progress": "starting", "results": []}
    put = lambda: bt.kv_put(latest, KEY)
    put()

    def progress(msg):
        latest["progress"] = msg; put(); logger.info(msg)

    def save(res):
        latest.update({k: v for k, v in res.items() if k != "status"}); put()
    try:
        oc = OandaClient()
        res = run(oc.client, oc.account_id, progress, save)
        latest.update(res); latest["status"] = "done"; put()
    except Exception as e:
        logger.exception("raschke research failed")
        latest.update(status="failed", error=str(e)[:300]); put()


if __name__ == "__main__":
    main()
