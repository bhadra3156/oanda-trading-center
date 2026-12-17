"""
Oanda Trading Center — FastAPI Backend v2
8 instruments: GBP/JPY, EUR/USD, XAU/USD, SUGAR, WHEAT, SPX500, WTI, NATGAS
Mode 1 Semi-Auto Trading: Signal → Telegram YES/NO → Execute
"""
import os, re, hmac, asyncio, logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import List, Literal, Optional

load_dotenv()

from api.oanda           import OandaClient
from api.signals         import SignalEngine
from api.ai              import GeminiAnalyst
from api.telegram        import TelegramBot
from api.supabase_client import SupabaseClient
from api.order_guard     import OrderRefused
from api.calculator      import PositionCalculator
from api.news_check      import get_all_upcoming_events, check_news_blackout
from api.backtest        import run_backtest
from api                 import daily_trend
from api.auto_trader     import (
    check_new_signals, safety_check, add_pending_trade,
    check_expired_trades, process_telegram_reply,
    calculate_units, get_all_pending, clear_pending_trade,
    register_active_trade, unlock_instrument, is_instrument_locked,
    _last_update_id
)

try:
    from api.correlation import check_correlation, get_correlation_map_for_instrument
    CORRELATION_AVAILABLE = True
except ImportError:
    CORRELATION_AVAILABLE = False

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Oanda Trading Center", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_origin_regex=".*",
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["*"],
    allow_credentials=False,
    max_age=86400,
)

oanda    = OandaClient()
signals  = SignalEngine(oanda)
gemini   = GeminiAnalyst()
telegram = TelegramBot()
db       = SupabaseClient()
calc     = PositionCalculator(oanda)

# ── Live board + read-only Claude connector (/mcp/<MCP_SECRET>) ────────────────
from api import mcp_server
mcp_server.init(oanda)
app.include_router(mcp_server.router)

_alerted  = set()
_executor = ThreadPoolExecutor(max_workers=8)

# ── 8 instruments only ────────────────────────────────────────────────────────
INSTRUMENTS = [
    "GBP_JPY",
    "EUR_USD",
    "XAU_USD",
    "SUGAR_USD",
    "WHEAT_USD",
    "SPX500_USD",
    "WTICO_USD",
    "NATGAS_USD",
]

# ── Auto-trader state ─────────────────────────────────────────────────────────
_auto_trader_running = False
_last_tg_update_id   = 0

# ── TRADE KEY (protects order / close / stop-change endpoints) ────────────────
# Set TRADE_KEY in your Render environment to turn protection on.
# Until it is set, these endpoints behave exactly as before.
TRADE_KEY = os.getenv("TRADE_KEY", "").strip()

def _oanda_http_error(e):
    """Turn an OANDA failure into a clear HTTP error the pages can show.
    A rejected token used to come back as a bare 500 the pages ignored."""
    code = getattr(e, "code", None)
    msg = str(e)
    if code in (401, 403) or "Insufficient authorization" in msg:
        return HTTPException(status_code=502, detail=(
            "OANDA rejected the API token (" + msg[:200] + "). "
            "The OANDA_API_KEY on Render is expired, revoked, or does not match "
            "OANDA_ACCOUNT_ID / OANDA_ENVIRONMENT. Generate a new token in OANDA "
            "and update it in Render's Environment settings."))
    if "timed out" in msg.lower() or "timeout" in type(e).__name__.lower():
        return HTTPException(status_code=504, detail="OANDA did not respond in time. Try again shortly.")
    return HTTPException(status_code=502, detail="OANDA error: " + msg[:300])


def _require_trade_key(x_trade_key):
    if TRADE_KEY and not hmac.compare_digest((x_trade_key or "").strip(), TRADE_KEY):
        raise HTTPException(status_code=401, detail="Trade key required")

# ── MODELS ────────────────────────────────────────────────────────────────────
class OrderRequest(BaseModel):
    instrument:  str
    direction:   Literal["BUY", "SELL"]
    units:       float = Field(gt=0)
    stop_loss:   float
    take_profit: float

class CalculatorRequest(BaseModel):
    instrument:   str
    direction:    str
    risk_percent: float = 1.0

class CloseRequest(BaseModel):
    trade_id: str
    units:    Optional[float] = Field(default=None, gt=0)

class ModifySlRequest(BaseModel):
    trade_id:     str
    new_sl_price: float

class OpenPosition(BaseModel):
    instrument: str
    direction:  str

class CorrelationCheckRequest(BaseModel):
    new_instrument: str
    new_direction:  str
    open_positions: List[OpenPosition]

class AIChatRequest(BaseModel):
    message:  str
    history:  list = []   # last N turns for context

class DebriefRequest(BaseModel):
    trades: list
    prompt: str


# ── HEALTH ────────────────────────────────────────────────────────────────────
@app.get("/")
@app.get("/health")
@app.get("/api/health")
async def health():
    now  = datetime.utcnow()
    hour = now.hour
    if 7 <= hour < 17:
        session, in_session = "London",   True
    elif 13 <= hour < 22:
        session, in_session = "New York", True
    else:
        session, in_session = "Asian",    False
    return {
        "status":           "ok",
        "time":             now.isoformat() + "+00:00",
        "version":          "2.0.0",
        "session":          session,
        "in_session":       in_session,
        "instruments":      len(INSTRUMENTS),
        "auto_trader":      "running" if _auto_trader_running else "stopped",
        "pending_trades":   len(get_all_pending()),
    }


# ── ACCOUNT ───────────────────────────────────────────────────────────────────
@app.get("/api/account")
def get_account():
    # Plain "def": FastAPI runs it in a worker thread, so slow OANDA calls
    # no longer block every other request (they did as "async def").
    try:
        summary = oanda.get_account_summary()
        pnl     = oanda.get_daily_pnl()
        return {"ok": True, "account": summary, "pnl": pnl}
    except Exception as e:
        raise _oanda_http_error(e)


# ── PRICES ────────────────────────────────────────────────────────────────────
@app.get("/api/prices")
def get_prices(instruments: Optional[str] = None):
    wanted = INSTRUMENTS
    if instruments:
        wanted = [i for i in instruments.split(",") if re.fullmatch(r"[A-Z0-9]{2,8}_[A-Z]{3}", i)][:40] or INSTRUMENTS
    try:
        prices = oanda.get_live_prices(wanted)
    except Exception as e:
        # Report the failure instead of returning ok:true with no prices.
        err = _oanda_http_error(e)
        return {"ok": False, "prices": {}, "detail": err.detail, "timestamp": datetime.utcnow().isoformat()}
    return {"ok": True, "prices": prices, "timestamp": datetime.utcnow().isoformat()}


# ── SINGLE LIVE PRICE (used by execute.html) ─────────────────────────────────
@app.get("/api/price/{instrument}")
def get_price(instrument: str):
    if not re.fullmatch(r"[A-Z0-9]{2,8}_[A-Z]{3}", instrument or ""):
        raise HTTPException(status_code=400, detail="Bad instrument")
    try:
        return {"ok": True, "price": oanda.get_live_price(instrument)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── TRADES ────────────────────────────────────────────────────────────────────
@app.get("/api/trades")
def get_trades():
    try:
        trades = oanda.get_open_trades()
        return {"ok": True, "trades": trades}
    except Exception as e:
        raise _oanda_http_error(e)


# ── CLOSED TRADE HISTORY (read-only) ──────────────────────────────────────────
@app.get("/api/history")
def get_history(count: int = 50):
    try:
        return {"ok": True, "trades": oanda.get_trade_history(count=max(1, min(int(count), 500)))}
    except Exception as e:
        raise _oanda_http_error(e)


# ── DAILY TREND (read-only; dashboard panel) ─────────────────────────────────
_daily_cache = {"t": 0, "data": None}

@app.get("/api/daily-trend")
def get_daily_trend():
    import time as _t
    try:
        if not _daily_cache["data"] or _t.time() - _daily_cache["t"] > 900:
            snap = daily_trend.snapshot(mcp_server._live)
            _daily_cache["data"] = {i: {k: v for k, v in d.items() if k != "closes"} for i, d in snap.items()}
            _daily_cache["t"] = _t.time()
        return {"ok": True, "markets": _daily_cache["data"],
                "rule": "Bullish = daily close above a rising 50-day EMA; Bearish = below a falling one",
                "alertTime": "Weekdays 07:00 UTC (London open)"}
    except Exception as e:
        raise _oanda_http_error(e)


# ── SYNC SNAPSHOT (read-only; for the "Send to Trading Machine" button) ──────
@app.get("/api/sync-snapshot")
def sync_snapshot(closed: int = 100):
    from api.sync import build_snapshot
    try:
        account = oanda.get_account_summary()
        open_tr = oanda.get_open_trades()
        closed_tr = oanda.get_trade_history(count=max(1, min(int(closed), 500)))
    except Exception as e:
        raise _oanda_http_error(e)
    prices = {}
    wanted = sorted({t.get("instrument") for t in open_tr if t.get("instrument")} | {"GBP_USD", "EUR_USD", "USD_JPY"})
    try:
        for inst, p in oanda.get_live_prices(wanted).items():
            if p and p.get("mid"):
                prices[inst] = p["mid"]
    except Exception:
        pass
    return {"ok": True, "snapshot": build_snapshot(account, open_tr, closed_tr, prices)}


# ── ANALYSE ONE INSTRUMENT ────────────────────────────────────────────────────
def _analyse_one(inst: str) -> dict:
    try:
        sig = signals.analyse(inst)
    except Exception as e:
        return {
            "instrument": inst, "signal": "ERROR",
            "error": str(e), "reasons": [str(e)],
            "confidence": 0, "price": 0, "ai": None,
        }

    if sig.get("signal") in ("BUY", "SELL"):
        try:
            sig["ai"] = gemini.analyse(inst, sig)
        except Exception as e:
            sig["ai"] = None

        try:
            db.save_signal(inst, sig)
        except Exception as e:
            logger.error(f"Supabase save error: {e}")

        # H4 signals no longer send Telegram alerts (daily-trend alerts replace them).
    else:
        sig["ai"] = None

    return sig


# ── SIGNALS ───────────────────────────────────────────────────────────────────
@app.get("/api/signals")
async def get_signals():
    try:
        loop  = asyncio.get_running_loop()
        tasks = [
            loop.run_in_executor(_executor, _analyse_one, inst)
            for inst in INSTRUMENTS
        ]
        results_list = await asyncio.gather(*tasks, return_exceptions=True)

        results = {}
        for inst, result in zip(INSTRUMENTS, results_list):
            if isinstance(result, Exception):
                results[inst] = {
                    "instrument": inst, "signal": "ERROR",
                    "error": str(result), "confidence": 0,
                    "price": 0, "ai": None,
                }
            else:
                results[inst] = result

        # H4 signals no longer trigger the YES/NO auto-trader; see api/daily_trend.py.

        # Save daily account snapshot (once per scan)
        try:
            hour = datetime.utcnow().hour
            if hour % 4 == 0:  # Save every 4 hours
                summary = oanda.get_account_summary()
                db.save_account_snapshot(summary)
        except Exception as e:
            logger.debug(f"Snapshot save skipped: {e}")

        return {"ok": True, "signals": results, "timestamp": datetime.utcnow().isoformat()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── BACKGROUND TASK: Poll Telegram for replies ────────────────────────────────
async def telegram_polling_loop():
    """
    Runs forever in background.
    Checks Telegram every 30 seconds for YES/NO replies.
    Also clears expired pending trades.
    """
    global _auto_trader_running, _last_tg_update_id
    _auto_trader_running = True
    logger.info("Auto-trader polling loop started")

    corr_checker = check_correlation if CORRELATION_AVAILABLE else None

    while True:
        try:
            # 1. Check for expired pending trades
            expired = check_expired_trades()
            for trade in expired:
                telegram.send_expired(trade.get("instrument",""), trade.get("direction",""))
                logger.info(f"Expired trade notified: {trade.get('instrument')}")

            # 2. Poll Telegram for new messages
            updates = telegram.get_updates(offset=_last_tg_update_id + 1)

            for update in updates:
                _last_tg_update_id = update.get("update_id", _last_tg_update_id)
                message = update.get("message", {})
                text    = message.get("text", "").strip()

                if not text:
                    continue

                # Only process messages from YOUR chat ID
                from_id = str(message.get("chat", {}).get("id", ""))
                if from_id != str(telegram.chat_id):
                    logger.warning(f"Message from unknown chat {from_id} — ignored")
                    continue

                logger.info(f"Telegram reply received: '{text}'")

                # Handle STOP/RESUME specially
                text_upper = text.upper()
                if text_upper == "STOP" or text_upper == "PAUSE":
                    telegram.pause()
                    telegram.send("*Auto-trader paused.*\nSend RESUME to restart.")
                    continue
                elif text_upper == "RESUME":
                    telegram.resume()
                    telegram.send("*Auto-trader resumed.*\nWatching for signals.")
                    continue

                # Process YES/NO/STATUS
                process_telegram_reply(
                    text, oanda, telegram, corr_checker
                )

        except Exception as e:
            logger.error(f"Telegram polling error: {e}")

        await asyncio.sleep(30)


# ── STARTUP: Launch background tasks ─────────────────────────────────────────
@app.on_event("startup")
async def startup_event():
    asyncio.create_task(telegram_polling_loop())
    asyncio.create_task(mcp_server.live_loop(telegram))
    # Daily-trend flip alerts were replaced by Board alerts (api/board_alerts.py) on 15 Dec 2026.
    # Set DAILY_TREND_ALERTS=on on Render to bring them back alongside.
    if os.getenv("DAILY_TREND_ALERTS", "off").lower() == "on":
        asyncio.create_task(daily_trend.daily_trend_loop(
            oanda, mcp_server._live, telegram, check_news_blackout,
            check_correlation if CORRELATION_AVAILABLE else None))
    logger.info("Auto-trader background task launched")
    asyncio.create_task(_maybe_start_backtest())


# ── BOARD BACKTEST: runs once per rules version, as a low-priority child process ──
_backtest_proc = None
_PROCESS_START = datetime.utcnow().isoformat()


async def _maybe_start_backtest():
    """Start the Board backtest after a deploy if this version has no finished result yet."""
    global _backtest_proc
    await asyncio.sleep(90)                       # let the server settle first
    try:
        from api import board_backtest as bt
        row = await asyncio.get_running_loop().run_in_executor(None, bt.kv_get)
        v = (row or {}).get("value") or {}
        # a run started before this server process began was killed by the restart: start again
        stale_run = v.get("status") == "running" and v.get("startedAt", "") < _PROCESS_START
        import subprocess, sys as _sys
        if not (v.get("version") == bt.VERSION and v.get("status") in ("done", "running") and not stale_run):
            _backtest_proc = subprocess.Popen([_sys.executable, "-m", "api.board_backtest"])
            logger.info(f"Board backtest started (pid {_backtest_proc.pid})")
            return
        # strategy research (daily/weekly candidates): once per research version
        from api import research as rs
        row = await asyncio.get_running_loop().run_in_executor(None, lambda: bt.kv_get(rs.KEY))
        r = (row or {}).get("value") or {}
        stale = r.get("status") == "running" and r.get("startedAt", "") < _PROCESS_START
        if not (r.get("version") == rs.VERSION and r.get("status") in ("done", "running") and not stale):
            _backtest_proc = subprocess.Popen([_sys.executable, "-m", "api.research"])
            logger.info(f"Strategy research started (pid {_backtest_proc.pid})")
            return
        # round 3: Raschke setups + wider-universe trend
        from api import raschke as rk
        row = await asyncio.get_running_loop().run_in_executor(None, lambda: bt.kv_get(rk.KEY))
        q = (row or {}).get("value") or {}
        stale = q.get("status") == "running" and q.get("startedAt", "") < _PROCESS_START
        if not (q.get("version") == rk.VERSION and q.get("status") in ("done", "running") and not stale):
            _backtest_proc = subprocess.Popen([_sys.executable, "-m", "api.raschke"])
            logger.info(f"Raschke research started (pid {_backtest_proc.pid})")
    except Exception as e:
        logger.warning(f"Board backtest not started: {e}")


@app.get("/api/backtest/board")
async def board_backtest_results():
    """Plain-text summary of the Board backtest (read-only)."""
    from fastapi.responses import PlainTextResponse
    from api import board_backtest as bt
    row = await asyncio.get_running_loop().run_in_executor(None, bt.kv_get)
    v = (row or {}).get("value") or {}
    if not v:
        return PlainTextResponse("No backtest result yet.")
    if v.get("status") != "done":
        return PlainTextResponse(f"Backtest {v.get('status')}: {v.get('progress') or v.get('error')} (started {v.get('startedAt')})")
    L = [f"BOARD BACKTEST {v['version']} | {v['period']['from']} to {v['period']['to']} | finished {v['finishedAt'][:16]}",
         "RULES: " + v["rules"], "EDGE (every new A setup):"]
    L += [f"  {k}: {x}" for k, x in v["edge"].items()]
    L.append("ACCOUNT (GBP, live limits):")
    L += [f"  {k}: {x}" for k, x in v["account"].items()]
    L.append("PER MARKET (trades / win% / avgR / totalR / PF / maxDD R):")
    for m, s in sorted(v["perMarket"].items(), key=lambda kv: -kv[1].get("totalR", 0)):
        L.append(f"  {m}: {s['trades']} / {s['winRate']} / {s['avgR']} / {s['totalR']} / {s['profitFactor']} / {s['maxDrawdownR']}")
    L.append("SPREAD COST USED: " + ", ".join(f"{k} {x}" for k, x in v.get("spreadCost", {}).items()))
    L.append("CAVEATS: " + " | ".join(v.get("caveats", [])))
    return PlainTextResponse("\n".join(L))


@app.get("/api/research/daily")
async def research_results():
    """Plain-text summary of the daily/weekly strategy research (read-only)."""
    from fastapi.responses import PlainTextResponse
    from api import board_backtest as bt, research as rs
    row = await asyncio.get_running_loop().run_in_executor(None, lambda: bt.kv_get(rs.KEY))
    v = (row or {}).get("value") or {}
    if not v:
        return PlainTextResponse("No research result yet.")
    L = [f"STRATEGY RESEARCH {v.get('version')} | status {v.get('status')} | {v.get('progress', '')} | started {v.get('startedAt')} | finished {v.get('finishedAt')}"]
    if v.get("error"):
        L.append("ERROR: " + v["error"])
    if v.get("split"):
        L.append(f"TRAIN: entries before {v['split']['trainBefore']} | TEST: {v['split']['trainBefore']} to {v['split']['testTo']} | "
                 f"risk {v['sizing']['riskPct']}% per trade, open-risk cap {v['sizing']['openRiskCapPct']}% | costs: {v['costs']}")
        L.append("HISTORY STARTS: " + ", ".join(f"{k} {x}" for k, x in (v.get("history") or {}).items()))
    for st in v.get("strategies", []):
        L.append("")
        L.append(f"=== {st['strategy']} | chosen on train: {st['chosen']} | PASS: {'YES' if st['pass'] else 'NO'} | checks: {st['checks']}")
        L.append(f"  TRAIN: {st['train']}")
        L.append(f"  TEST : {st['test']}")
        L.append(f"  markets profitable in test: {st['marketsProfitable']} of {len(st['perMarketTest'])}")
        for cv, x in (st.get("costViews") or {}).items():
            t = x["test"]; a6 = x["account706"]
            L.append(f"  COSTS {cv}: chosen {x['chosen']} pass {'YES' if x['pass'] else 'NO'} | test n {t.get('trades')} avgR {t.get('avgR')} "
                     f"PF {t.get('profitFactor')} tStat {t.get('tStat')} | train avgR {x['train'].get('avgR')} PF {x['train'].get('profitFactor')} | "
                     f"markets+ {x['marketsProfitable']} | £706 -> £{a6['endGBP']} DD {a6['maxDrawdownPct']}%")
        for a in st["accounts"]:
            L.append(f"  ACCOUNT £{a['startGBP']:.0f}: end £{a['endGBP']} ({a['returnPct']}%, {a['annualPct']}%/yr), max DD {a['maxDrawdownPct']}%, "
                     f"{a['tradesTaken']} trades, skipped {a['skipped']}, tradable: {', '.join(a['marketsTradable'])}")
        L.append("  ALL SETTINGS (train avgR/PF/n -> test avgR/PF/n): " + " | ".join(
            f"{x['setting']}: {x['train'].get('avgR')}/{x['train'].get('profitFactor')}/{x['train'].get('trades')} -> "
            f"{x['test'].get('avgR')}/{x['test'].get('profitFactor')}/{x['test'].get('trades')}" for x in st["allSettings"]))
        L.append("  PER MARKET TEST (n / win% / avgR / totalR / PF): " + " | ".join(
            f"{m} {x['trades']}/{x['winRate']}/{x['avgR']}/{x['totalR']}/{x['profitFactor']}" for m, x in st["perMarketTest"].items()))
    return PlainTextResponse("\n".join(L))


@app.get("/api/research/raschke")
async def raschke_results():
    """Plain-text summary of research round 3 (read-only)."""
    from fastapi.responses import PlainTextResponse
    from api import board_backtest as bt, raschke as rk
    row = await asyncio.get_running_loop().run_in_executor(None, lambda: bt.kv_get(rk.KEY))
    v = (row or {}).get("value") or {}
    if not v:
        return PlainTextResponse("No result yet.")
    L = [f"ROUND 3 {v.get('version')} | status {v.get('status')} | {v.get('progress', '')} | started {v.get('startedAt')} | finished {v.get('finishedAt')}"]
    if v.get("error"):
        L.append("ERROR: " + v["error"])
    if v.get("markets"):
        L.append(f"MARKETS ({len(v['markets'])}): {', '.join(v['markets'])}")
        L.append(f"NOT OFFERED ON THIS ACCOUNT: {', '.join(v.get('missing', [])) or 'none'}")
        L.append(f"SHORT-TERM MARKETS (spread <= 6% of daily ATR, {len(v.get('shortTermMarkets', []))}): {', '.join(v.get('shortTermMarkets', []))}")
        L.append(f"RISK: {v.get('risk')}")
    for r in v.get("results", []):
        L.append("")
        L.append(f"=== {r['strategy']} | PASS: {'YES' if r['pass'] else 'NO'} | {r['checks']}")
        L.append(f"  2013-2026: {r['full']}")
        for b, x in r.get("blocks", {}).items():
            L.append(f"  {b}: {x}")
        if "accounts" in r:
            L.append(f"  markets profitable: {r['marketsProfitable']}")
            for a in r["accounts"]:
                L.append(f"  ACCOUNT £{a['startGBP']:.0f} (2023-26): end £{a['endGBP']} ({a['returnPct']}%), max DD {a['maxDrawdownPct']}%, "
                         f"{a['tradesTaken']} trades, skipped {a['skipped']}")
            L.append("  PER MARKET (n/avgR/PF): " + " | ".join(f"{m} {x['n']}/{x['avgR']}/{x['PF']}" for m, x in r["perMarket"].items()))
            for vn, vv in (r.get("views") or {}).items():
                if not vv:
                    L.append(f"  VIEW {vn}: no markets"); continue
                f = vv["full"]; h = vv["blocks"].get("2023-2026", {})
                acc = " ; ".join(f"£{x['startGBP']:.0f}->£{x['endGBP']} DD {x['maxDrawdownPct']}% trades {x['tradesTaken']} skipped {x['skipped']}" for x in vv["accounts"])
                L.append(f"  VIEW {vn}: PASS {'YES' if vv['pass'] else 'NO'} | 2013-26 n {f.get('trades')} avgR {f.get('avgR')} PF {f.get('profitFactor')} t {f.get('tStat')} | "
                         f"2023-26 PF {h.get('profitFactor')} avgR {h.get('avgR')} | blocks avgR " + "/".join(str(b.get('avgR')) for b in vv['blocks'].values()) +
                         f" | markets+ {vv['marketsProfitable']} | {acc}")
        else:
            L.append(f"  max DD at 10% vol {r.get('maxDrawdownPctAt10Vol')}%, equity x{r.get('endEquityAt10Vol')}, markets {r.get('markets')}")
    return PlainTextResponse("\n".join(L))


# ── BOARD ALERTS STATUS (read-only) ──────────────────────────────────────────
@app.get("/api/board-alerts")
async def board_alerts_status():
    from api import board_alerts as ba
    return {"ok": True, "enabled": os.getenv("BOARD_ALERTS", "on").lower() != "off",
            "settings": {"riskPct": ba.RISK_PCT, "dailyPct": ba.DAILY_PCT, "weeklyPct": ba.WEEKLY_PCT,
                         "maxOpen": ba.MAX_OPEN, "replyMinutes": ba.REPLY_MIN, "grades": list(ba.GRADES),
                         "offerTrades": ba.OFFER_TRADES},
            "dailyTrendAlerts": os.getenv("DAILY_TREND_ALERTS", "off").lower() == "on", **ba.STATUS}


# ── PLACE ORDER (manual) ──────────────────────────────────────────────────────
@app.post("/api/place-order")
async def place_order(order: OrderRequest, x_trade_key: Optional[str] = Header(default=None)):
    _require_trade_key(x_trade_key)
    try:
        units  = order.units if order.direction == "BUY" else -order.units
        result = oanda.place_order_with_levels(
            instrument=order.instrument,
            units=units,
            stop_loss=order.stop_loss,
            take_profit=order.take_profit,
        )
        try:
            db.save_trade({
                "instrument": order.instrument,
                "signal":     order.direction,
                "units":      order.units,
                "stop_loss":  order.stop_loss,
                "take_profit":order.take_profit,
            })
        except Exception:
            pass
        try:
            price = oanda.get_live_price(order.instrument)
            entry = price.get("ask" if order.direction == "BUY" else "bid", 0)
            telegram.send_trade_confirmation(
                order.instrument, order.direction,
                order.units, entry,
                order.stop_loss, order.take_profit,
            )
        except Exception:
            pass
        return {"ok": True, "result": result}
    except OrderRefused as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── CLOSE TRADE ───────────────────────────────────────────────────────────────
@app.post("/api/close-trade")
async def close_trade(req: CloseRequest, x_trade_key: Optional[str] = Header(default=None)):
    _require_trade_key(x_trade_key)
    try:
        if req.units is not None:
            result = oanda.close_trade_partial(req.trade_id, req.units)
        else:
            result = oanda.close_trade(req.trade_id)
        return {"ok": True, "result": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── MODIFY STOP LOSS ──────────────────────────────────────────────────────────
@app.post("/api/modify-sl")
async def modify_sl(req: ModifySlRequest, x_trade_key: Optional[str] = Header(default=None)):
    _require_trade_key(x_trade_key)
    try:
        result = oanda.modify_trade_sl(req.trade_id, req.new_sl_price)
        return {"ok": True, "result": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── CALCULATOR ────────────────────────────────────────────────────────────────
@app.post("/api/calculator")
async def calculate_position(req: CalculatorRequest):
    try:
        result = calc.calculate(req.instrument, req.direction, req.risk_percent)
        return {"ok": True, "calculation": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── CANDLES ───────────────────────────────────────────────────────────────────
@app.get("/api/candles/{instrument}")
async def get_candles(instrument: str, granularity: str = "H4", count: int = 60):
    try:
        candles = oanda.get_candles(instrument, granularity=granularity, count=count)
        return {"ok": True, "candles": candles, "instrument": instrument}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── PERFORMANCE ──────────────────────────────────────────────────────────────
@app.get("/api/performance")
async def get_performance():
    try:
        stats = db.get_performance_stats()
        # Add live account data
        try:
            acc   = oanda.get_account_summary()
            pnl   = oanda.get_daily_pnl()
            stats["live_balance"] = float(acc.get("balance", 0))
            stats["live_nav"]     = float(acc.get("NAV", 0))
            stats["live_upl"]     = float(acc.get("unrealizedPL", 0))
            stats["daily_pnl"]    = pnl.get("daily_pnl", 0)
            stats["open_trades"]  = int(acc.get("openTradeCount", 0))
        except Exception:
            pass
        return {"ok": True, "stats": stats}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── JOURNAL ───────────────────────────────────────────────────────────────────
@app.get("/api/journal")
async def get_journal():
    try:
        stats = db.get_journal_stats()
        return {"ok": True, "stats": stats}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── RISK STATUS ──────────────────────────────────────────────────────────────
@app.get("/api/risk-status")
async def get_risk_status():
    """
    Returns full drawdown protection status.
    Frontend uses this to enforce hard trade blocks.
    """
    try:
        pnl     = oanda.get_daily_pnl()
        trades  = oanda.get_open_trades()
        account = oanda.get_account_summary()
        return {
            "ok":              True,
            "daily_pnl":       pnl.get("daily_pnl", 0),
            "daily_loss":      pnl.get("daily_loss", 0),
            "daily_used_pct":  pnl.get("daily_used_pct", 0),
            "daily_warning":   pnl.get("daily_warning", False),
            "daily_lockout":   pnl.get("daily_lockout", False),
            "daily_soft_limit":pnl.get("daily_soft_limit", 0),
            "daily_hard_limit":pnl.get("daily_hard_limit", 0),
            "weekly_pnl":      pnl.get("weekly_pnl", 0),
            "weekly_loss":     pnl.get("weekly_loss", 0),
            "weekly_used_pct": pnl.get("weekly_used_pct", 0),
            "weekly_warning":  pnl.get("weekly_warning", False),
            "weekly_lockout":  pnl.get("weekly_lockout", False),
            "weekly_soft_limit":pnl.get("weekly_soft_limit", 0),
            "weekly_hard_limit":pnl.get("weekly_hard_limit", 0),
            "margin_available":pnl.get("margin_available", 0),
            "margin_warning":  pnl.get("margin_warning", False),
            "margin_min":      pnl.get("margin_min", 50),
            "any_lockout":     pnl.get("any_lockout", False),
            "open_trades":     len(trades),
            "max_trades":      3,
            "trades_full":     len(trades) >= 3,
            "balance":         pnl.get("balance", 0),
        }
    except Exception as e:
        logger.error(f"Risk status error: {e}")
        return {"ok": False, "error": str(e), "any_lockout": False}


# ── NEWS ──────────────────────────────────────────────────────────────────────
@app.get("/api/news")
async def get_news():
    try:
        events = get_all_upcoming_events(hours=24)
        return {"ok": True, "news": events, "count": len(events)}
    except Exception as e:
        now   = datetime.utcnow()
        today = now.strftime("%Y-%m-%d")
        return {
            "ok":    True,
            "news":  [{"title": "US Economic Data", "country": "USD",
                       "date": f"{today} 13:30 UTC", "impact": "High"}],
            "error": str(e), "source": "fallback",
        }


# ── AUTO-TRADER STATUS ────────────────────────────────────────────────────────
@app.get("/api/auto-trader/status")
async def auto_trader_status():
    return {
        "ok":             True,
        "running":        _auto_trader_running,
        "paused":         telegram.is_paused,
        "pending_trades": get_all_pending(),
        "last_update_id": _last_tg_update_id,
    }


# ── NEWS CHECK ────────────────────────────────────────────────────────────────
@app.get("/api/news-check/{instrument}")
async def news_check_instrument(instrument: str):
    try:
        result = check_news_blackout(instrument)
        return {"ok": True, "result": result}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── CORRELATION ───────────────────────────────────────────────────────────────
@app.post("/api/check-correlation")
async def check_correlation_endpoint(request: CorrelationCheckRequest):
    if not CORRELATION_AVAILABLE:
        return {"safe": True, "warnings": [], "block_trade": False, "summary": ""}
    positions_dicts = [
        {"instrument": p.instrument, "direction": p.direction}
        for p in request.open_positions
    ]
    return check_correlation(
        new_instrument=request.new_instrument,
        new_direction=request.new_direction,
        open_positions=positions_dicts,
    )


@app.get("/api/correlation-map/{instrument}")
async def correlation_map_endpoint(instrument: str):
    if not CORRELATION_AVAILABLE:
        return {"instrument": instrument, "correlations": []}
    return {
        "instrument":   instrument,
        "correlations": get_correlation_map_for_instrument(instrument),
    }


# ── BACKTEST ──────────────────────────────────────────────────────────────────
class BacktestRequest(BaseModel):
    instruments:      list
    starting_balance: float = 627.0
    risk_pct:         float = 1.0
    max_hold_bars:    int   = 20
    signal_threshold: int   = 55
    candle_count:     int   = 5000  # ~2.3 years of H4

@app.post("/api/backtest")
async def run_backtest_endpoint(req: BacktestRequest):
    """
    Run H4 confluence backtest on selected instruments.
    Fetches historical candles from Oanda and runs the exact
    same scoring logic as the live signal engine.
    """
    try:
        if not req.instruments:
            raise HTTPException(status_code=400, detail="Select at least one instrument")
        if len(req.instruments) > 8:
            raise HTTPException(status_code=400, detail="Max 8 instruments")

        results = {}
        loop    = asyncio.get_running_loop()

        async def backtest_one(instrument: str):
            try:
                # Fetch historical candles
                candles = await loop.run_in_executor(
                    _executor,
                    lambda: oanda.get_candles(
                        instrument,
                        granularity="H4",
                        count=req.candle_count
                    )
                )
                if not candles:
                    return instrument, {"error": "No candle data returned", "instrument": instrument}

                # Run backtest
                result = await loop.run_in_executor(
                    _executor,
                    lambda: run_backtest(
                        instrument=instrument,
                        candles=candles,
                        starting_balance=req.starting_balance,
                        risk_pct=req.risk_pct,
                        max_hold_bars=req.max_hold_bars,
                        signal_threshold=req.signal_threshold,
                    )
                )
                return instrument, result
            except Exception as e:
                logger.error(f"Backtest error {instrument}: {e}")
                return instrument, {"error": str(e), "instrument": instrument}

        # Run all instruments concurrently
        tasks = [backtest_one(inst) for inst in req.instruments]
        pairs = await asyncio.gather(*tasks, return_exceptions=True)

        for pair in pairs:
            if isinstance(pair, Exception):
                continue
            inst, result = pair
            results[inst] = result

        # Aggregate summary across all instruments
        all_trades = []
        for r in results.values():
            if isinstance(r, dict) and "trades" in r:
                all_trades.extend(r.get("trades", []))

        total_wins   = sum(1 for t in all_trades if t["outcome"] == "WIN")
        total_losses = sum(1 for t in all_trades if t["outcome"] == "LOSS")
        total_count  = len(all_trades)
        overall_wr   = round(total_wins/total_count*100, 1) if total_count else 0
        overall_rs   = [t["r_multiple"] for t in all_trades]
        overall_avgr = round(sum(overall_rs)/len(overall_rs), 3) if overall_rs else 0

        return {
            "ok":              True,
            "results":         results,
            "summary": {
                "total_trades":  total_count,
                "total_wins":    total_wins,
                "total_losses":  total_losses,
                "overall_win_rate": overall_wr,
                "overall_avg_r":    overall_avgr,
                "instruments_run":  len(results),
            },
            "params": {
                "starting_balance": req.starting_balance,
                "risk_pct":         req.risk_pct,
                "max_hold_bars":    req.max_hold_bars,
                "signal_threshold": req.signal_threshold,
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Backtest endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── AI CHAT ───────────────────────────────────────────────────────────────────
@app.post("/api/ai-chat")
async def ai_chat(req: AIChatRequest):
    """AI Chat Assistant with live trading context."""
    try:
        ctx = {}
        try:
            acc         = oanda.get_account_summary()
            pnl         = oanda.get_daily_pnl()
            open_trades = oanda.get_open_trades()
            ctx["balance"]      = float(acc.get("balance", 0))
            ctx["nav"]          = float(acc.get("NAV", 0))
            ctx["margin_avail"] = float(acc.get("marginAvailable", 0))
            ctx["open_trades"]  = len(open_trades)
            ctx["daily_pnl"]    = pnl.get("daily_pnl", 0)
            ctx["daily_loss"]   = pnl.get("daily_loss", 0)
            ctx["daily_warning"]= pnl.get("daily_warning", False)
            ctx["margin_warn"]  = pnl.get("margin_warning", False)
            ctx["positions"]    = [
                {
                    "instrument": t.get("instrument","").replace("_","/"),
                    "direction":  "LONG" if float(t.get("currentUnits",0))>0 else "SHORT",
                    "units":      abs(float(t.get("currentUnits",0))),
                    "entry":      t.get("price",""),
                    "pnl":        float(t.get("unrealizedPL",0)),
                    "sl":         t.get("stopLossOrder",{}).get("price","none"),
                    "tp":         t.get("takeProfitOrder",{}).get("price","none"),
                }
                for t in open_trades
            ]
        except Exception as e:
            logger.debug(f"AI chat context error: {e}")

        signal_summary = []
        try:
            for inst in INSTRUMENTS:
                sig = signals._last_signals.get(inst, "WAIT")
                signal_summary.append(f"{inst.replace('_','/')}: {sig}")
        except Exception:
            pass

        news_summary = []
        try:
            from api.news_check import get_all_upcoming_events
            events = get_all_upcoming_events(hours=8)
            news_summary = [
                f"{e.get('title','')} ({e.get('country','')}) at {e.get('time_utc','')}"
                for e in events[:4]
            ]
        except Exception:
            pass

        # Build conversation history
        history_parts = []
        for turn in req.history[-6:]:
            role = turn.get("role", "")
            msg  = turn.get("content", "")
            history_parts.append(f"{role.upper()}: {msg}")
        history_text = "\n".join(history_parts)

        # Build context strings
        pos_lines = [
            f"  - {p['instrument']} {p['direction']}: {p['units']:.0f} units, "
            f"entry {p['entry']}, P&L ${p['pnl']:.2f}, SL {p['sl']}, TP {p['tp']}"
            for p in ctx.get("positions", [])
        ]
        positions_text = "\n".join(pos_lines) or "  None"
        signals_text   = "\n".join(f"  - {s}" for s in signal_summary) or "  No recent scan"
        news_text      = "\n".join(f"  - {n}" for n in news_summary) or "  None upcoming"

        balance_str    = f"{ctx.get('balance',0):.2f}"
        nav_str        = f"{ctx.get('nav',0):.2f}"
        margin_str     = f"{ctx.get('margin_avail',0):.2f}"
        dpnl_str       = f"{ctx.get('daily_pnl',0):.2f}"
        dloss_str      = f"{ctx.get('daily_loss',0):.2f}"
        dwarning_str   = str(ctx.get('daily_warning', False))
        mwarn_str      = str(ctx.get('margin_warn', False))
        open_ct        = str(ctx.get('open_trades', 0))

        system_prompt = (
            "You are an expert trading assistant for a retail Oanda trader. "
            "You have real-time access to their account data and trading system. "
            "Be direct, specific, and actionable. Never vague. Real money is at stake.\n\n"
            "LIVE ACCOUNT DATA:\n"
            f"  Balance:          GBP {balance_str}\n"
            f"  NAV:              GBP {nav_str}\n"
            f"  Margin available: GBP {margin_str}\n"
            f"  Daily P&L:        USD {dpnl_str}\n"
            f"  Daily loss:       USD {dloss_str}\n"
            f"  Daily warning:    {dwarning_str}\n"
            f"  Margin warning:   {mwarn_str}\n\n"
            f"OPEN POSITIONS ({open_ct}/3 max):\n"
            f"{positions_text}\n\n"
            "LATEST H4 SIGNALS:\n"
            f"{signals_text}\n\n"
            "UPCOMING NEWS (next 8h):\n"
            f"{news_text}\n\n"
            "TRADING RULES:\n"
            "  - 8 instruments: GBP/JPY, EUR/USD, XAU/USD, SUGAR, WHEAT, SPX500, WTI, NATGAS\n"
            "  - H4 confluence: RSI + EMA + MACD + Donchian + ATR + Weekly + Volume gate\n"
            "  - 1% risk, max 3 positions, 1.5xATR stop, 2.5xATR target\n"
            "  - Signal threshold: 55pts, 3/5 indicator groups required\n"
            "  - Auto-trade: 65%+ confidence, 5-gate quality check\n"
            "  - Daily lockout 8%, weekly lockout 15%\n\n"
            "Keep responses under 200 words. Be specific, reference actual data."
        )
        full_prompt = (
            (history_text + "\nUSER: " + req.message + "\nASSISTANT:")
            if history_text
            else ("USER: " + req.message + "\nASSISTANT:")
        )
        response = gemini.analyse_debrief(system_prompt + "\n\nCONVERSATION:\n" + full_prompt)
        return {"ok": True, "response": response, "context_loaded": bool(ctx)}

    except Exception as e:
        logger.error(f"AI chat error: {e}")
        raise HTTPException(status_code=500, detail=str(e))



# ── AI DEBRIEF ────────────────────────────────────────────────────────────────
@app.post("/api/ai-debrief")
async def ai_debrief(req: DebriefRequest):
    try:
        analysis = gemini.analyse_debrief(req.prompt)
        return {"ok": True, "analysis": analysis}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── ENTRY POINT ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("api.main:app", host="0.0.0.0", port=port, reload=False)