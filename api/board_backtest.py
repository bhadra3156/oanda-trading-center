"""
Backtest of the Board's A-grade setups (the rules the live Telegram alerts use).

Runs as a low-priority child process on the server:   python -m api.board_backtest
and saves progress and results in Supabase table otm_kv, key "backtest_board".

Replays OANDA 4H history candle by candle with NO look-ahead: at each 4H close it runs
the same analyse() the Board uses on the 320 candles up to that close and the daily
candles completed by then, grades with board_alerts.machine_score, and enters a NEW
A-grade setup (grade/direction changed since the previous close) at that close's price
with the Board's stop, half to T1 (1.5R) and half to T2 (3R).

Two views:
  "edge"    — every new A setup taken, ignoring the account (pure rule quality, in R)
  "account" — a £START account at 1% risk with the live limits (daily 6%, weekly 10%,
              max 3 open, one trade per market, correlation sizing, whole units)

Known simplifications (shown in the results):
  * mid prices; a cost of one current typical spread is charged on every leg
  * if a 4H candle touches both the stop and a target, the stop is assumed first
  * no historical news calendar, so news windows are not applied
  * no overnight financing; no breakeven stop moves; the AI check cannot be replayed
"""
import os, sys, json, time, math, logging, urllib.request
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("board_backtest")
VERSION = "board-bt-1"
KEY = "backtest_board"
YEARS = float(os.getenv("BACKTEST_YEARS", "2"))
START_BALANCE = float(os.getenv("BACKTEST_START_GBP", "706"))
WARMUP_H4, WARMUP_D = 320, 260


# ───────────────────────── Supabase (otm_kv) ─────────────────────────
def kv_put(value, key_name=None):
    url, key = os.getenv("SUPABASE_URL", "").rstrip("/"), os.getenv("SUPABASE_KEY", "")
    if not url or not key:
        logger.warning("Supabase not configured"); return False
    body = json.dumps([{"key": key_name or KEY, "value": value, "updated_at": datetime.now(timezone.utc).isoformat()}]).encode()
    req = urllib.request.Request(f"{url}/rest/v1/otm_kv?on_conflict=key", data=body, method="POST", headers={
        "apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal"})
    try:
        urllib.request.urlopen(req, timeout=15).read(); return True
    except Exception as e:
        logger.error(f"otm_kv write failed: {e}"); return False


def kv_get(key_name=None):
    url, key = os.getenv("SUPABASE_URL", "").rstrip("/"), os.getenv("SUPABASE_KEY", "")
    if not url or not key:
        return None
    req = urllib.request.Request(f"{url}/rest/v1/otm_kv?key=eq.{key_name or KEY}&select=value,updated_at",
                                 headers={"apikey": key, "Authorization": f"Bearer {key}"})
    try:
        rows = json.loads(urllib.request.urlopen(req, timeout=15).read() or b"[]")
        return rows[0] if rows else None
    except Exception as e:
        logger.error(f"otm_kv read failed: {e}"); return None


# ───────────────────────── OANDA history ─────────────────────────
def _ts(s):
    return datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc)


def fetch(client, inst, gran, start, end):
    """All completed mid candles from start to end (paged, 5000 per request)."""
    import oandapyV20.endpoints.instruments as instruments
    out, frm = [], start
    while frm < end:
        r = instruments.InstrumentsCandles(instrument=inst, params={
            "granularity": gran, "price": "M", "from": frm.strftime("%Y-%m-%dT%H:%M:%SZ"), "count": 5000})
        client.request(r)
        cs = [c for c in r.response.get("candles", []) if c.get("complete", True)]
        if not cs:
            break
        for c in cs:
            m = c["mid"]
            out.append({"time": c["time"], "t": _ts(c["time"]), "open": float(m["o"]), "high": float(m["h"]),
                        "low": float(m["l"]), "close": float(m["c"]), "volume": int(c.get("volume", 0))})
        nxt = out[-1]["t"] + timedelta(seconds=1)
        if nxt <= frm:
            break
        frm = nxt
        if len(cs) < 5000:
            break
        time.sleep(0.3)
    return out


# ───────────────────────── simulation ─────────────────────────
def leg_exit(sg, stop, target, c):
    """Exit price for one open leg inside candle c, or None. Stop assumed first when both are touched."""
    if sg == 1:
        if c["low"] <= stop:
            return min(stop, c["open"]), "stop"
        if c["high"] >= target:
            return max(target, c["open"]), "target"
    else:
        if c["high"] >= stop:
            return max(stop, c["open"]), "stop"
        if c["low"] <= target:
            return min(target, c["open"]), "target"
    return None


def stats(rs):
    n = len(rs)
    if not n:
        return {"trades": 0}
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    eq = peak = dd = 0.0
    streak = worst_streak = 0
    for r in rs:
        eq += r; peak = max(peak, eq); dd = max(dd, peak - eq)
        streak = streak + 1 if r <= 0 else 0
        worst_streak = max(worst_streak, streak)
    gw, gl = sum(wins), -sum(losses)
    return {"trades": n, "winRate": round(len(wins) / n * 100, 1), "avgR": round(sum(rs) / n, 3),
            "totalR": round(sum(rs), 2), "profitFactor": round(gw / gl, 2) if gl > 0 else None,
            "avgWinR": round(gw / len(wins), 2) if wins else None,
            "avgLossR": round(-gl / len(losses), 2) if losses else None,
            "maxDrawdownR": round(dd, 2), "worstLosingStreak": worst_streak}


def run(client, spreads, progress=None, now=None):
    from api.live import analyse, BOARD_INSTRUMENTS
    from api import board_alerts as ba
    from api.auto_trader import get_correlation_adjustment

    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=int(365 * YEARS))
    h4_from = start - timedelta(days=WARMUP_H4 // 6 * 7 // 5 + 30)
    d_from = start - timedelta(days=WARMUP_D * 7 // 5 + 30)

    data = {}
    for k, inst in enumerate(BOARD_INSTRUMENTS):
        data[inst] = {"h4": fetch(client, inst, "H4", h4_from, now), "d": fetch(client, inst, "D", d_from, now)}
        if progress: progress(f"downloaded {inst} ({k + 1}/{len(BOARD_INSTRUMENTS)})")

    # 1) signals: every 4H close from `start`, per market, no look-ahead
    events = []                     # (close_time, inst, score, i)
    skipped = {"stretched": 0}
    for k, inst in enumerate(BOARD_INSTRUMENTS):
        h4, d = data[inst]["h4"], data[inst]["d"]
        dp = ba.DP.get(inst, 5)
        last = None
        di = 0
        for i in range(WARMUP_H4, len(h4)):
            close_t = h4[i]["t"] + timedelta(hours=4)
            if close_t < start:
                continue
            while di < len(d) and d[di]["t"] + timedelta(days=1) <= close_t:
                di += 1
            res = analyse(h4[i - WARMUP_H4 + 1:i + 1], d[max(0, di - WARMUP_D):di], [], price=None, dp=dp)
            if not res.get("ok"):
                continue
            sc = ba.machine_score(res["read"], inst)            # account lock is applied in pass 2
            key = (sc["grade"], sc["dir"])
            if sc["grade"] == "A" and key != last:
                if sc["plan"] and sc["plan"]["entryType"] == "Market":
                    events.append((close_t, inst, sc, i))
                else:
                    skipped["stretched"] += 1
            last = key
            if i % 400 == 0:
                time.sleep(0.01)
        if progress: progress(f"graded {inst} ({k + 1}/{len(BOARD_INSTRUMENTS)}), {len(events)} A setups so far")
    events.sort(key=lambda e: e[0])

    # 2) walk each setup forward on later 4H candles
    def walk(inst, sc, i):
        h4 = data[inst]["h4"]
        p = sc["plan"]; sg = 1 if sc["dir"] == "long" else -1
        legs = [{"target": p["t1"], "exit": None}, {"target": p["t2"], "exit": None}]
        for j in range(i + 1, len(h4)):
            c = h4[j]
            for lg in legs:
                if lg["exit"] is None:
                    x = leg_exit(sg, p["stop"], lg["target"], c)
                    if x:
                        lg["exit"] = (x[0], x[1], h4[j]["t"] + timedelta(hours=4))
            if all(lg["exit"] for lg in legs):
                break
        cost = spreads.get(inst, 0.0)
        out = []
        for lg in legs:
            if lg["exit"] is None:              # still open at the end of the data: mark at last close
                lg["exit"] = (h4[-1]["close"], "open at end", h4[-1]["t"] + timedelta(hours=4))
            px, why, t = lg["exit"]
            out.append({"px": px, "why": why, "t": t, "r": ((px - p["entry"]) * sg - cost) / p["R"]})
        return out

    trades = []
    for close_t, inst, sc, i in events:
        legs = walk(inst, sc, i)
        trades.append({"t": close_t, "inst": inst, "dir": sc["dir"], "net": sc["net"], "plan": sc["plan"], "legs": legs,
                       "r": sum(l["r"] for l in legs) / 2, "end": max(l["t"] for l in legs)})

    edge = stats([t["r"] for t in trades])
    per_market = {}
    for inst in BOARD_INSTRUMENTS:
        s = stats([t["r"] for t in trades if t["inst"] == inst])
        if s["trades"]:
            per_market[inst] = s

    # 3) account simulation: £START, live limits, whole units, GBP conversion at the time
    def gbp_mid(q, t):
        if q == "GBP":
            return 1.0
        h4 = data.get("GBP_" + q, {}).get("h4") or []
        lo, hi = 0, len(h4) - 1
        while lo < hi:                                          # last candle closing at or before t
            mid = (lo + hi + 1) // 2
            if h4[mid]["t"] + timedelta(hours=4) <= t: lo = mid
            else: hi = mid - 1
        return h4[lo]["close"] if h4 else None

    bal, peak, max_dd = START_BALANCE, START_BALANCE, 0.0
    open_pos, closed_ot, acct = [], [], []
    why_skip = {"limit": 0, "max open": 0, "same market open": 0, "size below 1 unit": 0}
    for tr in trades:
        t = tr["t"]
        # settle positions whose legs have all closed by now
        still = []
        for op in open_pos:
            if op["end"] <= t:
                bal += op["pnl"]; peak = max(peak, bal); max_dd = max(max_dd, (peak - bal) / peak * 100)
                closed_ot.append({"closeTime": op["end"].isoformat(), "realizedPL": op["pnl"]})
                acct.append(op)
            else:
                still.append(op)
        open_pos = still
        mids = {"GBP_USD": gbp_mid("USD", t), "GBP_JPY": gbp_mid("JPY", t), "GBP_CAD": gbp_mid("CAD", t)}
        ot = [{"instrument": o["inst"], "currentUnits": str(o["units"] * (1 if o["dir"] == "long" else -1)),
               "price": str(o["plan"]["entry"]), "stopLossOrder": {"price": str(o["plan"]["stop"])}} for o in open_pos]
        rk = ba.risk_state(bal, closed_ot[-300:], ot, mids, t)
        if tr["inst"] in {o["inst"] for o in open_pos}:
            why_skip["same market open"] += 1; continue
        if rk["lock"]:
            why_skip["max open" if rk["lock"].startswith("Maximum") else "limit"] += 1; continue
        units, risk = ba.size(rk, 1, tr["plan"]["R"], tr["inst"], mids, get_correlation_adjustment(tr["inst"], ot))
        if units < 1:
            why_skip["size below 1 unit"] += 1; continue
        f = ba.gbp_per_quote(tr["inst"], mids) or 0
        parts = ba.split_units(units)
        pnl = sum(u * l["r"] * tr["plan"]["R"] * f for (u, _), l in zip(parts, tr["legs"]))
        if len(parts) == 1:
            pnl = parts[0][0] * tr["legs"][0]["r"] * tr["plan"]["R"] * f
        open_pos.append(dict(tr, units=units, risk=risk, pnl=pnl))
    for op in sorted(open_pos, key=lambda o: o["end"]):
        bal += op["pnl"]; peak = max(peak, bal); max_dd = max(max_dd, (peak - bal) / peak * 100); acct.append(op)

    months = max(1.0, (now - start).days / 30.44)
    def brief(t):
        p = t["plan"]
        return {"time": t["t"].isoformat()[:16], "market": t["inst"], "dir": t["dir"], "score": t["net"],
                "entry": round(p["entry"], 5), "stop": round(p["stop"], 5), "R": round(t["r"], 2),
                "exits": [l["why"] for l in t["legs"]], **({"units": t["units"], "pnlGBP": round(t["pnl"], 2)} if "units" in t else {})}
    return {
        "version": VERSION, "status": "done", "finishedAt": datetime.now(timezone.utc).isoformat(),
        "period": {"from": start.date().isoformat(), "to": now.date().isoformat(), "years": YEARS},
        "rules": "New A-grade Board setup at a 4H close, market entry, Board stop, half to T1 (1.5R) half to T2 (3R); no AI check",
        "edge": dict(edge, setupsPerMonth=round(len(trades) / months, 1), skippedStretched=skipped["stretched"]),
        "perMarket": per_market,
        "account": {"startGBP": START_BALANCE, "endGBP": round(bal, 2), "returnPct": round((bal / START_BALANCE - 1) * 100, 1),
                    "maxDrawdownPct": round(max_dd, 1), "tradesTaken": len(acct), "skipped": why_skip,
                    **{k: v for k, v in stats([t["r"] for t in sorted(acct, key=lambda x: x['t'])]).items() if k != "trades"}},
        "spreadCost": {k: v for k, v in spreads.items()},
        "caveats": ["Mid prices with one current typical spread charged per leg",
                    "Stop assumed hit first when a 4H candle touches both stop and target",
                    "No historical news calendar: news windows not applied",
                    "No overnight financing, no breakeven stop moves, AI check not replayed",
                    "Today's spreads used for the whole period"],
        "lastTrades": [brief(t) for t in trades[-40:]],
        "accountTrades": [brief(t) for t in sorted(acct, key=lambda x: x["t"])[-40:]],
    }


def main():
    logging.basicConfig(level=logging.INFO)
    try:
        os.nice(19)                                   # lowest CPU priority: alerts and replies come first
    except Exception:
        pass
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from api.oanda import OandaClient
    from api.live import LiveBoard
    started = datetime.now(timezone.utc).isoformat()
    state = {"version": VERSION, "status": "running", "startedAt": started, "progress": "starting"}
    kv_put(state)

    def progress(msg):
        state["progress"] = msg; kv_put(state); logger.info(msg)
    try:
        oc = OandaClient()
        px = LiveBoard(oc).prices(max_age=0)
        spreads = {k: v.get("spread") or 0.0 for k, v in px.items()}
        res = run(oc.client, spreads, progress)
        res["startedAt"] = started
        kv_put(res)
        logger.info(f"backtest done: {res['edge']}")
    except Exception as e:
        logger.exception("backtest failed")
        kv_put({"version": VERSION, "status": "failed", "startedAt": started, "error": str(e)[:300]})


if __name__ == "__main__":
    main()
