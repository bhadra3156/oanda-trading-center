"""
Strategy research: daily/weekly trend-following candidates for the 13 Board markets.

Runs as a low-priority child process on the server:  python -m api.research
Results go to Supabase otm_kv key "research_daily"; plain-text view at GET /api/research/daily.

Rules and pass marks were fixed BEFORE any results were seen (15 Dec 2026):
  S1 Breakout      enter on a daily close beyond the N1-day high/low, initial stop 2×ATR(20),
                   exit on a close beyond the N2-day opposite channel.   (N1, N2) ∈ {(20,10), (55,20), (100,50)}
  S2 TS-momentum   each Friday: long if the L-day return is positive, short if negative; hold until it flips.
                   L ∈ {63, 126, 252, blend of the three}.  1R = 2×ATR(20) at entry (for sizing and stats).
  S3 Daily trend   enter when the daily trend turns up/down (close vs rising/falling 50-day EMA — the Machine's
                   "D" arrow), trailing stop k×ATR(20) from the best close, exit also on the opposite trend.
                   k ∈ {2, 3, 4}.
  S4 Trend + Board enter on a NEW Board 4H A-grade setup only in the direction of the daily trend, Board stop,
                   then a 3×daily-ATR trailing stop; exit also when the daily trend turns against it.
                   (4H history from 2019, so S4 is trained 2019-2021 and judged on the same 2022+ years.)

Honest split: settings are chosen on TRAIN (entries before 2022-01-01) by the t-statistic of R per trade;
the chosen setting is then judged ONCE on TEST (entries from 2022-01-01 to today).

Costs on every trade: one current typical spread per round trip, and overnight financing at 3% a year of the
position's value for every day held (a rough, conservative stand-in for OANDA's financing either side).

Pass marks (TEST years, chosen setting):  profit factor >= 1.2;  profitable in at least 7 of the markets it traded;
at least 100 trades;  worst drawdown under 20% for a GBP account risking 0.5% per trade.
"""
import os, sys, json, time, math, logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("research")
VERSION = "research-daily-2"
KEY = "research_daily"
DATA_FROM = datetime(2013, 1, 1, tzinfo=timezone.utc)
H4_FROM = datetime(2018, 9, 1, tzinfo=timezone.utc)
TEST_FROM = datetime(2022, 1, 1, tzinfo=timezone.utc)
RISK_PCT = 0.5
HEAT_CAP_PCT = 6.0
FIN_RATE = 0.03
ACCOUNTS = (706.0, 1206.0)
PASS = {"profitFactor": 1.2, "marketsProfitable": 7, "trades": 100, "maxDrawdownPct": 20.0}


# ───────────────────────── helpers ─────────────────────────
def wilder_atr(h, l, c, n=20):
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    out, s = [None] * len(c), None
    for i in range(len(c)):
        if i + 1 < n:
            continue
        s = sum(tr[i + 1 - n:i + 1]) / n if s is None else (s * (n - 1) + tr[i]) / n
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


def trend_series(c, n=50, back=5):
    e = ema(c, n)
    out = []
    for i in range(len(c)):
        if i < back or e[i] is None or e[i - back] is None:
            out.append(0); continue
        out.append(1 if c[i] > e[i] and e[i] > e[i - back] else -1 if c[i] < e[i] and e[i] < e[i - back] else 0)
    return out


def stop_exit(sg, stop, bar):
    """Fill if the bar trades through the stop (gap: the open)."""
    if sg == 1 and bar["low"] <= stop:
        return min(stop, bar["open"])
    if sg == -1 and bar["high"] >= stop:
        return max(stop, bar["open"])
    return None


def mk(inst, sg, d, ei, xi, entry, exit_, R, why):
    return {"inst": inst, "sg": sg, "ei": ei, "xi": xi, "entry": entry, "exit": exit_, "R": R, "why": why,
            "t": d[ei]["t"], "xt": d[xi]["t"]}


# ───────────────────────── strategies (each returns trades for one market) ─────────────────────────
def s1_breakout(inst, d, n1, n2):
    H, L, C = [x["high"] for x in d], [x["low"] for x in d], [x["close"] for x in d]
    A = wilder_atr(H, L, C)
    out, pos = [], None
    for t in range(max(n1, 21), len(d)):
        if pos:
            sg = pos["sg"]
            px = stop_exit(sg, pos["stop"], d[t])
            if px is None:
                if sg == 1 and C[t] < min(L[t - n2:t]): px, why = C[t], "channel"
                elif sg == -1 and C[t] > max(H[t - n2:t]): px, why = C[t], "channel"
                else: why = None
            else:
                why = "stop"
            if px is not None:
                out.append(mk(inst, sg, d, pos["ei"], t, pos["entry"], px, pos["R"], why)); pos = None
            continue
        if A[t] is None:
            continue
        sg = 1 if C[t] > max(H[t - n1:t]) else -1 if C[t] < min(L[t - n1:t]) else 0
        if sg:
            R = 2 * A[t]
            pos = {"sg": sg, "ei": t, "entry": C[t], "R": R, "stop": C[t] - sg * R}
    if pos:
        out.append(mk(inst, pos["sg"], d, pos["ei"], len(d) - 1, pos["entry"], C[-1], pos["R"], "open at end"))
    return out


def s2_tsmom(inst, d, L):
    H, Lo, C = [x["high"] for x in d], [x["low"] for x in d], [x["close"] for x in d]
    A = wilder_atr(H, Lo, C)
    lens = (63, 126, 252) if L == "blend" else (L,)
    out, pos = [], None
    for t in range(253, len(d)):
        last_of_week = t == len(d) - 1 or d[t + 1]["t"].isocalendar()[1] != d[t]["t"].isocalendar()[1]
        if not last_of_week or A[t] is None:
            continue
        s = sum((1 if C[t] > C[t - n] else -1 if C[t] < C[t - n] else 0) for n in lens)
        sig = 1 if s > 0 else -1 if s < 0 else 0
        if pos and sig != pos["sg"]:
            out.append(mk(inst, pos["sg"], d, pos["ei"], t, pos["entry"], C[t], pos["R"], "flip")); pos = None
        if not pos and sig:
            pos = {"sg": sig, "ei": t, "entry": C[t], "R": 2 * A[t]}
    if pos:
        out.append(mk(inst, pos["sg"], d, pos["ei"], len(d) - 1, pos["entry"], C[-1], pos["R"], "open at end"))
    return out


def s3_trend(inst, d, k):
    H, L, C = [x["high"] for x in d], [x["low"] for x in d], [x["close"] for x in d]
    A, T = wilder_atr(H, L, C), trend_series(C)
    out, pos = [], None
    for t in range(60, len(d)):
        if pos:
            sg = pos["sg"]
            px = stop_exit(sg, pos["stop"], d[t]); why = "trail stop"
            if px is None and T[t] == -sg:
                px, why = C[t], "trend turned"
            if px is not None:
                out.append(mk(inst, sg, d, pos["ei"], t, pos["entry"], px, pos["R"], why)); pos = None; continue
            pos["best"] = max(pos["best"], C[t]) if sg == 1 else min(pos["best"], C[t])
            if A[t]:
                new = pos["best"] - sg * k * A[t]
                pos["stop"] = max(pos["stop"], new) if sg == 1 else min(pos["stop"], new)
            continue
        if A[t] and T[t] != 0 and T[t] != T[t - 1]:
            sg, R = T[t], k * A[t]
            pos = {"sg": sg, "ei": t, "entry": C[t], "R": R, "stop": C[t] - sg * R, "best": C[t]}
    if pos:
        out.append(mk(inst, pos["sg"], d, pos["ei"], len(d) - 1, pos["entry"], C[-1], pos["R"], "open at end"))
    return out


def s4_trend_board(inst, d, h4, k=3):
    """New 4H A setups in the daily-trend direction; Board stop; daily k×ATR trail; exit on opposite daily trend."""
    from api.live import analyse
    from api import board_alerts as ba
    H, L, C = [x["high"] for x in d], [x["low"] for x in d], [x["close"] for x in d]
    A, T = wilder_atr(H, L, C), trend_series(C)
    dclose = [x["t"] + timedelta(days=1) for x in d]          # approx daily close time
    out, last, di, pos = [], None, 0, None
    dp = ba.DP.get(inst, 5)
    for i in range(320, len(h4)):
        ct = h4[i]["t"] + timedelta(hours=4)
        while di < len(d) and dclose[di] <= ct:
            di += 1
        dd = di - 1                                            # last completed daily bar
        if dd < 60:
            continue
        if pos:                                                # manage on 4H bars, trail updates at daily closes
            sg = pos["sg"]
            px = stop_exit(sg, pos["stop"], h4[i])
            why = "stop"
            if px is None and dd != pos["dd"]:
                pos["dd"] = dd
                if T[dd] == -sg:
                    px, why = C[dd], "trend turned"
                else:
                    pos["best"] = max(pos["best"], C[dd]) if sg == 1 else min(pos["best"], C[dd])
                    new = pos["best"] - sg * k * A[dd]
                    pos["stop"] = max(pos["stop"], new) if sg == 1 else min(pos["stop"], new)
            if px is not None:
                out.append({"inst": inst, "sg": sg, "entry": pos["entry"], "exit": px, "R": pos["R"], "why": why,
                            "t": pos["t"], "xt": ct, "ei": pos["di"], "xi": dd})
                pos = None
        res = analyse(h4[i - 319:i + 1], d[max(0, dd - 259):dd + 1], [], dp=dp)
        if not res.get("ok"):
            continue
        sc = ba.machine_score(res["read"], inst)
        key = (sc["grade"], sc["dir"])
        new_a = sc["grade"] == "A" and key != last
        last = key
        if pos or not new_a or not sc["plan"] or sc["plan"]["entryType"] != "Market":
            continue
        sg = 1 if sc["dir"] == "long" else -1
        if T[dd] != sg:
            continue
        p = sc["plan"]
        pos = {"sg": sg, "entry": p["entry"], "R": p["R"], "stop": p["stop"], "best": p["entry"], "t": ct, "dd": dd, "di": dd}
        if i % 300 == 0:
            time.sleep(0.01)
    if pos:
        out.append({"inst": inst, "sg": pos["sg"], "entry": pos["entry"], "exit": C[-1], "R": pos["R"], "why": "open at end",
                    "t": pos["t"], "xt": d[-1]["t"], "ei": pos["di"], "xi": len(d) - 1})
    return out


# ───────────────────────── evaluation ─────────────────────────
# Cost views (v2, 15 Dec 2026): v1 charged a flat 3% a year both ways, which proved decisive for trades held
# for weeks. OANDA's real financing depends on market and direction (it can be earned), so every result is now
# shown under four financing views; "oanda" (today's OANDA long/short rates for each market) is the main one.
COST_VIEWS = ("oanda", "none", "1.5%", "3%")
MAIN_VIEW = "oanda"
FINANCING = {}            # inst -> {"long": annual rate, "short": annual rate}; negative = you pay


def fin_rate(inst, sg, view):
    """Annual financing COST rate (positive = you pay) for a position."""
    if view == "none":
        return 0.0
    if view == "1.5%":
        return 0.015
    if view == "3%":
        return 0.03
    f = FINANCING.get(inst)
    if not f:
        return 0.03
    return -(f["long"] if sg == 1 else f["short"])


def add_costs(trades, spreads, view=MAIN_VIEW):
    for tr in trades:
        days = max(0.0, (tr["xt"] - tr["t"]).total_seconds() / 86400)
        gross = (tr["exit"] - tr["entry"]) * tr["sg"] / tr["R"]
        cost = (spreads.get(tr["inst"], 0.0) + fin_rate(tr["inst"], tr["sg"], view) / 365 * days * abs(tr["entry"])) / tr["R"]
        tr["days"], tr["grossR"], tr["r"] = round(days, 1), gross, gross - cost
    return trades


def stats(rs):
    n = len(rs)
    if not n:
        return {"trades": 0}
    w = [r for r in rs if r > 0]; lo = [r for r in rs if r <= 0]
    mean = sum(rs) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in rs) / (n - 1)) if n > 1 else 0
    eq = pk = dd = 0.0; st = ws = 0
    for r in rs:
        eq += r; pk = max(pk, eq); dd = max(dd, pk - eq)
        st = st + 1 if r <= 0 else 0; ws = max(ws, st)
    gl = -sum(lo)
    return {"trades": n, "winRate": round(len(w) / n * 100, 1), "avgR": round(mean, 3), "totalR": round(sum(rs), 1),
            "profitFactor": round(sum(w) / gl, 2) if gl > 0 else None, "avgWinR": round(sum(w) / len(w), 2) if w else None,
            "avgLossR": round(-gl / len(lo), 2) if lo else None, "tStat": round(mean / sd * math.sqrt(n), 2) if sd else None,
            "maxDrawdownR": round(dd, 1), "worstLosingStreak": ws}


def account_sim(trades, data, inst_info, start_gbp):
    """TEST-period account: 0.5% risk of current balance per trade, 6% total open-risk cap,
    OANDA minimum size and unit precision, GBP conversion at the time, daily mark-to-market drawdown."""
    def gbp_factor(inst, t):
        q = inst.split("_")[1]
        if q == "GBP":
            return 1.0
        dd = data.get("GBP_" + q, {}).get("d") or []
        lo, hi = 0, len(dd) - 1
        while lo < hi:
            m = (lo + hi + 1) // 2
            if dd[m]["t"] <= t: lo = m
            else: hi = m - 1
        return 1.0 / dd[lo]["close"] if dd else None

    events = sorted([tr for tr in trades if tr["t"] >= TEST_FROM], key=lambda x: x["t"])
    days = sorted({x["t"] for inst in data for x in data[inst]["d"] if x["t"] >= TEST_FROM})
    closes = {inst: {x["t"]: x["close"] for x in data[inst]["d"]} for inst in data}
    bal = peak = start_gbp; max_dd = 0.0
    open_, taken, skipped = [], [], {"below minimum size": 0, "risk cap": 0}
    ei = 0
    for day in days:
        for op in [o for o in open_ if o["xt"] <= day]:
            bal += op["pnl"]; open_.remove(op); taken.append(op)
        while ei < len(events) and events[ei]["t"] <= day:
            tr = events[ei]; ei += 1
            f = gbp_factor(tr["inst"], tr["t"])
            info = inst_info.get(tr["inst"], {"min": 1.0, "prec": 0})
            risk = bal * RISK_PCT / 100
            heat = sum(o["riskGBP"] for o in open_)
            if heat + risk > bal * HEAT_CAP_PCT / 100:
                skipped["risk cap"] += 1; continue
            raw = risk / (tr["R"] * f) if f else 0
            q = 10 ** info["prec"]
            units = math.floor(raw * q) / q
            if units < info["min"] or units <= 0:
                skipped["below minimum size"] += 1; continue
            rg = units * tr["R"] * f
            open_.append(dict(tr, units=units, riskGBP=rg, pnl=tr["r"] * rg, f=f))
        unreal = 0.0
        for o in open_:
            c = closes[o["inst"]].get(day)
            if c is not None:
                unreal += (c - o["entry"]) * o["sg"] * o["units"] * o["f"]
        eq = bal + unreal
        peak = max(peak, eq); max_dd = max(max_dd, (peak - eq) / peak * 100 if peak > 0 else 0)
    for o in open_:
        bal += o["pnl"]; taken.append(o)
    yrs = max(0.5, (days[-1] - days[0]).days / 365.25) if days else 1
    return {"startGBP": start_gbp, "endGBP": round(bal, 2), "returnPct": round((bal / start_gbp - 1) * 100, 1),
            "annualPct": round(((bal / start_gbp) ** (1 / yrs) - 1) * 100, 1) if bal > 0 else -100.0,
            "maxDrawdownPct": round(max_dd, 1), "tradesTaken": len(taken), "skipped": skipped,
            "marketsTradable": sorted({o["inst"] for o in taken})}


def evaluate(name, grid, make, insts, data, spreads, inst_info, train_from=None):
    """Generate each setting's trades once, then judge them under every cost view."""
    raw = []
    for label, params in grid:
        trades = []
        for inst in insts:
            trades += make(inst, params)
        raw.append((label, trades))
    views = {v: evaluate_view(name, raw, insts, data, spreads, inst_info, train_from, v) for v in COST_VIEWS}
    main = dict(views[MAIN_VIEW])
    main["costViews"] = {v: {"chosen": r["chosen"], "pass": r["pass"], "test": r["test"], "train": r["train"],
                             "marketsProfitable": r["marketsProfitable"], "account706": r["accounts"][0]}
                         for v, r in views.items()}
    return main


def evaluate_view(name, raw, insts, data, spreads, inst_info, train_from, view):
    """Choose on TRAIN by t-stat; judge the chosen one on TEST."""
    rows = []
    for label, trades0 in raw:
        trades = add_costs([dict(t) for t in trades0], spreads, view)
        tr = [t for t in trades if t["t"] < TEST_FROM and (train_from is None or t["t"] >= train_from)]
        te = [t for t in trades if t["t"] >= TEST_FROM]
        rows.append({"setting": label, "train": stats([t["r"] for t in sorted(tr, key=lambda x: x["t"])]),
                     "test": stats([t["r"] for t in sorted(te, key=lambda x: x["t"])]), "_trades": trades})
    best = max(rows, key=lambda r: (r["train"].get("tStat") or -99))
    te = [t for t in best["_trades"] if t["t"] >= TEST_FROM]
    per = {}
    for inst in insts:
        s = stats([t["r"] for t in sorted(te, key=lambda x: x["t"]) if t["inst"] == inst])
        if s["trades"]:
            per[inst] = s
    accts = [account_sim(best["_trades"], data, inst_info, g) for g in ACCOUNTS]
    ts = best["test"]
    checks = {
        "profitFactor>=1.2": bool(ts.get("profitFactor") and ts["profitFactor"] >= PASS["profitFactor"]),
        "profitable in >=7 markets": sum(1 for s in per.values() if s["totalR"] > 0) >= PASS["marketsProfitable"],
        "trades>=100": ts.get("trades", 0) >= PASS["trades"],
        "drawdown<20% (GBP 706)": accts[0]["maxDrawdownPct"] < PASS["maxDrawdownPct"],
    }
    return {"strategy": name, "chosen": best["setting"], "pass": all(checks.values()), "checks": checks,
            "test": ts, "train": best["train"],
            "allSettings": [{"setting": r["setting"], "train": r["train"], "test": r["test"]} for r in rows],
            "perMarketTest": per, "accounts": accts,
            "marketsProfitable": sum(1 for s in per.values() if s["totalR"] > 0),
            "recentTrades": [{"t": t["t"].isoformat()[:10], "inst": t["inst"], "dir": "long" if t["sg"] == 1 else "short",
                              "days": t["days"], "R": round(t["r"], 2), "why": t["why"]} for t in sorted(te, key=lambda x: x["t"])[-15:]]}


def run(client, account_id, spreads, progress=None, now=None, with_s4=True, save=None):
    from api.board_backtest import fetch
    from api.live import BOARD_INSTRUMENTS
    now = now or datetime.now(timezone.utc)
    insts = list(BOARD_INSTRUMENTS)
    inst_info = {}
    try:
        import oandapyV20.endpoints.accounts as accounts
        r = accounts.AccountInstruments(accountID=account_id, params={"instruments": ",".join(insts)})
        client.request(r)
        for x in r.response.get("instruments", []):
            inst_info[x["name"]] = {"min": float(x.get("minimumTradeSize", 1)), "prec": int(x.get("tradeUnitsPrecision", 0))}
            fin = x.get("financing") or {}
            if "longRate" in fin and "shortRate" in fin:
                FINANCING[x["name"]] = {"long": float(fin["longRate"]), "short": float(fin["shortRate"])}
    except Exception as e:
        logger.warning(f"instrument sizes unavailable, assuming whole units: {e}")
    data = {}
    for k, inst in enumerate(insts):
        data[inst] = {"d": fetch(client, inst, "D", DATA_FROM, now)}
        if progress: progress(f"daily history {inst} ({k + 1}/{len(insts)}): {len(data[inst]['d'])} days from {data[inst]['d'][0]['t'].date() if data[inst]['d'] else '-'}")
    result = {"version": VERSION, "status": "running", "finishedAt": None,
              "split": {"trainBefore": TEST_FROM.date().isoformat(), "testTo": now.date().isoformat()},
              "costs": {"spread": "one current typical spread per round trip",
                        "financing": "main view: today's OANDA long/short financing rates per market; also none, 1.5%, 3% a year",
                        "oandaRatesToday": FINANCING},
              "sizing": {"riskPct": RISK_PCT, "openRiskCapPct": HEAT_CAP_PCT, "minimumSizes": inst_info},
              "passMarks": PASS, "history": {i: (data[i]["d"][0]["t"].date().isoformat() if data[i]["d"] else None) for i in insts},
              "strategies": []}
    D = lambda i: data[i]["d"]
    plans = [
        ("S1 Breakout", [(f"{a}/{b}", (a, b)) for a, b in ((20, 10), (55, 20), (100, 50))],
         lambda i, p: s1_breakout(i, D(i), *p), None),
        ("S2 TS-momentum", [(f"L={x}", x) for x in (63, 126, 252, "blend")], lambda i, p: s2_tsmom(i, D(i), p), None),
        ("S3 Daily trend + trail", [(f"k={x}", x) for x in (2, 3, 4)], lambda i, p: s3_trend(i, D(i), p), None),
    ]
    for name, grid, make, tf in plans:
        if progress: progress(f"testing {name}")
        result["strategies"].append(evaluate(name, grid, make, insts, data, spreads, inst_info, tf))
        if save: save(result)
    if with_s4:
        for k, inst in enumerate(insts):
            data[inst]["h4"] = fetch(client, inst, "H4", H4_FROM, now)
            if progress: progress(f"4H history {inst} ({k + 1}/{len(insts)})")
        done = {}
        def make4(inst, p):
            if inst not in done:
                done[inst] = s4_trend_board(inst, D(inst), data[inst]["h4"], 3)
                if progress: progress(f"S4 graded {inst} ({len(done)}/{len(insts)})")
            return [dict(t) for t in done[inst]]
        result["strategies"].append(evaluate("S4 Trend + Board timing", [("k=3", 3)], make4, insts, data, spreads,
                                             inst_info, datetime(2019, 1, 1, tzinfo=timezone.utc)))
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
    from api.live import LiveBoard
    started = datetime.now(timezone.utc).isoformat()
    latest = {"version": VERSION, "status": "running", "startedAt": started, "progress": "starting", "strategies": []}
    put = lambda: bt.kv_put(latest, KEY)
    put()

    def progress(msg):
        latest["progress"] = msg; put(); logger.info(msg)

    def save(res):
        latest.update({k: v for k, v in res.items() if k != "status"}); put()
    try:
        oc = OandaClient()
        px = LiveBoard(oc).prices(max_age=0)
        spreads = {k: v.get("spread") or 0.0 for k, v in px.items()}
        res = run(oc.client, oc.account_id, spreads, progress, save=save)
        res["startedAt"] = started
        bt.kv_put(res, KEY)
    except Exception as e:
        logger.exception("research failed")
        latest.update(status="failed", error=str(e)[:300]); put()


if __name__ == "__main__":
    main()
