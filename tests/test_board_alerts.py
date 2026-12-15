"""Tests for api/board_alerts.py — run with:  python -m pytest tests/  (or python tests/test_board_alerts.py)
Uses fake OANDA / Telegram / price objects; nothing touches a real account."""
import os, sys
from datetime import datetime, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api import board_alerts as ba
ba.OFFER_TRADES = True          # the order tests below exercise the YES path; live default is off

NOW = datetime(2026, 12, 16, 10, 5, tzinfo=timezone.utc)          # Wednesday 10:05 London
STRONG_BULL = {"bias": "Strong Bull", "trend": "Bullish", "htf": "Bullish", "psar": "Bull · strengthening",
               "mom": "Rising · above 0", "vol": "Buyers in control", "div": "None", "cloud": "Above cloud",
               "kumo": "Green (bullish)", "ema200": "Above", "bj": "None", "mcdx": "Strong & rising",
               "rsi": 60, "price": 2650.0, "atr": 10.0, "sup": 2635.0, "res": 2700.0, "pdh": 2690.0, "pdl": 2600.0}


class FakeOanda:
    def __init__(self, balance=1000.0, open_trades=None, closed=None):
        self.balance, self.open, self.closed, self.orders = balance, open_trades or [], closed or [], []

    def get_account_summary(self): return {"balance": str(self.balance)}
    def get_open_trades(self): return list(self.open)
    def get_trade_history(self, count=200): return list(self.closed)

    def place_order_with_levels(self, instrument, units, stop_loss, take_profit):
        self.orders.append((instrument, units, stop_loss, take_profit)); return {"ok": True}


class FakeLive:
    def __init__(self, px): self.px = px
    def prices(self, max_age=0): return self.px


class FakeTG:
    def __init__(self): self.sent, self._paused = [], False
    def send(self, m): self.sent.append(m); return True


PX = {"XAU_USD": {"bid": 2649.8, "ask": 2650.2, "mid": 2650.0, "tradeable": True},
      "GBP_USD": {"mid": 1.25}, "GBP_JPY": {"mid": 190.0}, "GBP_CAD": {"mid": 1.7}}


def board(read=STRONG_BULL, inst="XAU_USD"):
    return {"markets": {inst: {"ok": True, "read": dict(read)}}}


def test_grade_and_plan():
    s = ba.machine_score(STRONG_BULL, "XAU_USD")
    assert s["grade"] == "A" and s["dir"] == "long" and s["sizeMult"] == 1
    p = s["plan"]                                     # support 15 below = 1.5 ATR → stop ¼ ATR beyond it
    assert abs(p["stop"] - 2632.5) < 1e-9 and abs(p["R"] - 17.5) < 1e-9
    assert abs(p["t1"] - (2650 + 1.5 * 17.5)) < 1e-9 and abs(p["t2"] - (2650 + 3 * 17.5)) < 1e-9


def test_lock_turns_grade_to_skip_but_max_open_does_not():
    assert ba.machine_score(STRONG_BULL, "XAU_USD", locked="Weekly loss limit hit")["grade"] == "SKIP"
    rk = {"lock": "Maximum 3 open trades reached."}
    assert ba.grade_lock(rk) is None


def test_risk_state_weekly_and_daily_locks():
    closed = [{"closeTime": "2026-12-14T09:00:00.000Z", "realizedPL": "-101"}]      # Monday, this week
    rk = ba.risk_state(1000, closed, [], {"GBP_USD": 1.25}, NOW)
    assert rk["lock"] and rk["lock"].startswith("Weekly")
    closed = [{"closeTime": "2026-12-16T08:00:00.000Z", "realizedPL": "-61"}]       # today
    rk = ba.risk_state(1000, closed, [], {"GBP_USD": 1.25}, NOW)
    assert rk["lock"].startswith("Daily")
    closed = [{"closeTime": "2026-12-11T08:00:00.000Z", "realizedPL": "-500"}]      # last week: ignored
    rk = ba.risk_state(1000, closed, [], {"GBP_USD": 1.25}, NOW)
    assert rk["lock"] is None and rk["allowed"] == 10


def test_open_risk_reduces_budget():
    # long 100 units of a USD-quoted market, 0.5 below entry to stop → 50 USD = £40 at 1.25
    t = {"instrument": "EUR_USD", "currentUnits": "100", "price": "1.5", "stopLossOrder": {"price": "1.0"}}
    rk = ba.risk_state(1000, [], [t], {"GBP_USD": 1.25}, NOW)
    assert abs(rk["openRisk"] - 40) < 1e-9 and rk["allowed"] == 10
    rk = ba.risk_state(1000, [{"closeTime": "2026-12-16T08:00:00Z", "realizedPL": "-15"}], [t], {"GBP_USD": 1.25}, NOW)
    assert abs(rk["budget"] - 5) < 1e-9 and abs(rk["allowed"] - 5) < 1e-9     # 60 − 15 − 40


def test_size_rounds_down_and_b_is_half():
    rk = ba.risk_state(1000, [], [], {"GBP_USD": 1.25}, NOW)
    u, r = ba.size(rk, 1, 17.5, "XAU_USD", {"GBP_USD": 1.25})            # £10 = $12.5 ÷ $17.5 per unit
    assert u == 0
    rk = ba.risk_state(10000, [], [], {"GBP_USD": 1.25}, NOW)              # £100 = $125 → 7 units
    u, r = ba.size(rk, 1, 17.5, "XAU_USD", {"GBP_USD": 1.25})
    assert u == 7 and r <= 100
    u2, _ = ba.size(rk, 0.5, 17.5, "XAU_USD", {"GBP_USD": 1.25})
    assert u2 == 3
    assert ba.split_units(7) == [(4, "t1"), (3, "t2")] and ba.split_units(1) == [(1, "t1")]


def test_alert_offers_trade_and_yes_places_two_orders():
    oa, tg, pend = FakeOanda(balance=10000), FakeTG(), []
    last = {}
    sent = ba.run_after_close(board(), oa, FakeLive(PX), tg, last, add_pending=lambda s, u, m: pend.append((s, u, m)), now=NOW)
    assert sent == ["XAU_USD"] and "YES GOLD" in tg.sent[0] and "grade *A*" in tg.sent[0]
    sig, units, mins = pend[0]
    assert units == 7 and mins == ba.REPLY_MIN and sig["source"] == "board"
    # same grade at the next close: no repeat
    assert ba.run_after_close(board(), oa, FakeLive(PX), tg, last, add_pending=lambda *a: None, now=NOW) == []
    trade = dict(sig, direction=sig["signal"], units=units)
    ok, msg = ba.execute(trade, oa, FakeLive(PX), now=NOW)
    assert ok, msg
    assert [o[1] for o in oa.orders] == [4, 3]
    assert oa.orders[0][3] == sig["tp"] and oa.orders[1][3] == sig["tp2"] and oa.orders[0][2] == sig["sl"]


def test_yes_refused_when_price_moved_or_locked():
    oa, tg, pend = FakeOanda(balance=10000), FakeTG(), []
    ba.run_after_close(board(), oa, FakeLive(PX), tg, {}, add_pending=lambda s, u, m: pend.append((s, u)), now=NOW)
    sig, units = pend[0]
    trade = dict(sig, direction=sig["signal"], units=units)
    moved = dict(PX, XAU_USD={"bid": 2659.8, "ask": 2660.2, "mid": 2660.0, "tradeable": True})
    ok, msg = ba.execute(trade, oa, FakeLive(moved), now=NOW)
    assert not ok and "moved" in msg and not oa.orders
    oa.closed = [{"closeTime": "2026-12-16T08:00:00Z", "realizedPL": "-700"}]
    ok, msg = ba.execute(trade, oa, FakeLive(PX), now=NOW)
    assert not ok and "Daily" in msg and not oa.orders


def test_no_offer_when_locked_or_paused():
    oa, tg = FakeOanda(balance=10000, closed=[{"closeTime": "2026-12-14T09:00:00Z", "realizedPL": "-1500"}]), FakeTG()
    assert ba.run_after_close(board(), oa, FakeLive(PX), tg, {}, add_pending=lambda *a: None, now=NOW) == []   # SKIP
    oa, tg = FakeOanda(balance=10000), FakeTG()
    tg._paused = True
    assert ba.run_after_close(board(), oa, FakeLive(PX), tg, {}, add_pending=lambda *a: None, now=NOW) == []
    tg._paused = False
    last = {}
    assert ba.run_after_close(board(), oa, FakeLive(PX), tg, last, dry=True, now=NOW) == [] and last["XAU_USD"] == ("A", "long")


def test_b_setups_do_not_alert_by_default():
    b_read = dict(STRONG_BULL, htf="Bearish", trend="Bullish")      # HTF disagrees: max grade B
    s = ba.machine_score(b_read, "XAU_USD")
    assert s["grade"] in ("B", "C")
    oa, tg = FakeOanda(balance=10000), FakeTG()
    assert ba.GRADES == ("A",)
    assert ba.run_after_close(board(b_read), oa, FakeLive(PX), tg, {}, add_pending=lambda *a: None, now=NOW) == []


def test_offer_switched_off_sends_information_only():
    ba.OFFER_TRADES = False
    try:
        oa, tg, pend = FakeOanda(balance=10000), FakeTG(), []
        sent = ba.run_after_close(board(), oa, FakeLive(PX), tg, {}, add_pending=lambda *a: pend.append(a), now=NOW)
        assert sent == ["XAU_USD"] and not pend and "information only" in tg.sent[0] and "YES" not in tg.sent[0]
    finally:
        ba.OFFER_TRADES = True


def test_max_open_alerts_without_offer():
    opens = [{"instrument": i, "currentUnits": "1", "price": "1", "stopLossOrder": {"price": "1"}} for i in ("EUR_USD", "GBP_USD", "USD_JPY")]
    oa, tg, pend = FakeOanda(balance=10000, open_trades=opens), FakeTG(), []
    sent = ba.run_after_close(board(), oa, FakeLive(PX), tg, {}, add_pending=lambda *a: pend.append(a), now=NOW)
    assert sent == ["XAU_USD"] and not pend and "No trade offered: Maximum 3" in tg.sent[0]


if __name__ == "__main__":
    n = 0
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); n += 1; print("ok", k)
    print(n, "tests passed")
