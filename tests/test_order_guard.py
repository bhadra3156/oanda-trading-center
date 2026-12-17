"""Tests for order sizing and the order safety check. Fake OANDA only; nothing touches a real account."""
import os, sys, re, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("OANDA_API_KEY", "test"); os.environ.setdefault("OANDA_ACCOUNT_ID", "test")
import pytest
from api import order_guard as g, oanda as om
from api.calculator import PositionCalculator

FX = {"GBP": 1.0, "USD": 1 / 1.274655, "JPY": 1 / 205.638, "CAD": 1 / 1.84205}
#        bid       ask       dp prec min  margin 4h-ATR
M = {"XAU_USD": (3670.11, 3670.52, 3, 1, .1, .05, 30.79), "XAG_USD": (45.10, 45.13, 5, 0, 1, .10, .6),
     "EUR_USD": (1.06953, 1.0696, 5, 0, 1, .0333, .0025), "USD_JPY": (161.322, 161.336, 3, 0, 1, .0333, .45),
     "GBP_JPY": (205.619, 205.657, 3, 0, 1, .0333, .6), "GBP_CAD": (1.84183, 1.84227, 5, 0, 1, .0333, .004),
     "NATGAS_USD": (3.551, 3.557, 3, 0, 1, .10, .06), "WTICO_USD": (81.201, 81.241, 3, 0, 1, .10, .9),
     "CORN_USD": (4.285, 4.295, 3, 0, 1, .10, .03), "SUGAR_USD": (.1713, .1716, 5, 0, 1, .10, .002),
     "WHEAT_USD": (5.333, 5.344, 3, 0, 1, .10, .04), "SPX500_USD": (7049.8, 7050.2, 1, 1, .1, .05, 35.),
     "UK100_GBP": (10540.2, 10541.3, 1, 1, .1, .05, 45.)}


class Client:
    def __init__(self, fx=True, cancel=None): self.sent, self.fx, self.cancel = [], fx, cancel

    def request(self, r):
        p, kind = getattr(r, "params", None) or {}, type(r).__name__
        if kind == "AccountInstruments":
            i = p["instruments"]; m = M[i]
            r.response = {"instruments": [{"name": i, "displayPrecision": m[2], "tradeUnitsPrecision": m[3],
                                           "minimumTradeSize": str(m[4]), "marginRate": str(m[5])}]}
        elif kind == "PricingInfo":
            i = p["instruments"]; m = M[i]; c = i[-3:]
            r.response = {"prices": [{"instrument": i, "tradeable": True, "bids": [{"price": str(m[0])}], "asks": [{"price": str(m[1])}]}],
                          "homeConversions": [{"currency": c, "accountLoss": str(FX[c]), "positionValue": str(FX[c])}] if self.fx else []}
        elif kind == "OrderCreate":
            self.sent.append(r.data["order"])
            r.response = {"orderCancelTransaction": {"reason": self.cancel}} if self.cancel else {"orderFillTransaction": {"price": "1"}}
        else:
            raise AssertionError("unexpected call " + kind)


def oanda(balance=702.54, nav=555.52, free=73.38, trades=(), **kw):
    o = object.__new__(om.OandaClient)
    o.account_id, o.client = "test", Client(**kw)
    o.market = g.Market(o.client, "test")
    o.get_account_summary = lambda: {"balance": str(balance), "NAV": str(nav), "marginAvailable": str(free), "currency": "GBP"}
    o.get_open_trades = lambda: list(trades)
    o.get_candles = lambda i, granularity="H4", count=30: [{"high": M[i][0] + M[i][6] / 2, "low": M[i][0] - M[i][6] / 2, "close": M[i][0]}] * 29
    return o


def refused(o, *a):
    with pytest.raises(g.OrderRefused) as e:
        o.place_order_with_levels(*a)
    assert o.client.sent == []                        # nothing may reach OANDA
    return str(e.value)


def test_the_360_oz_order_is_refused():
    msg = refused(oanda(), "XAU_USD", -360, 3715.24643, 3592.10929)
    assert "could lose" in msg and "£105.38" in msg
    assert "margin" in refused(oanda(balance=1e6), "XAU_USD", -360, 3715.24643, 3592.10929)


@pytest.mark.parametrize("inst", list(M))
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("pct", [.5, 1, 3, 15, 50])
def test_calculator_never_exceeds_the_risk_and_its_orders_pass(inst, side, pct):
    o = oanda(balance=20000, nav=20000, free=1e7)
    c = PositionCalculator(o).calculate(inst, side, pct)
    dist = abs(c["entry"] - c["stop_loss"]); loss = c["units"] * dist * FX[inst[-3:]]        # worked out separately
    want = 20000 * min(pct, 14.55) / 100
    step = 10 ** -M[inst][3] * dist * FX[inst[-3:]]
    assert want - step - .01 <= loss <= want + .01 and not c["blocked"]
    o.place_order_with_levels(inst, c["units"] if side == "BUY" else -c["units"], c["stop_loss"], c["take_profit"])
    s = o.client.sent[0]
    for k in ("stopLossOnFill", "takeProfitOnFill"):
        assert re.fullmatch(r"\d+\.\d{%d}" % M[inst][2], s[k]["price"])
    assert s["units"].startswith("-") == (side == "SELL") and abs(float(s["units"])) == c["units"]


def test_small_account_gold_is_blocked_or_tenths():
    c = PositionCalculator(oanda()).calculate("XAU_USD", "SELL", 3)
    assert c["units"] == .4 and not c["blocked"] and c["risk_amount"] < 16.2
    c = PositionCalculator(oanda(nav=150)).calculate("XAU_USD", "SELL", 1)
    assert c["units"] == 0 and c["blocked"] and "Too big" in c["warning"]
    assert PositionCalculator(oanda(free=20)).calculate("XAU_USD", "SELL", 3)["blocked"]


def test_risk_limit_counts_trades_already_open():
    o = oanda(free=500); o.place_order_with_levels("XAU_USD", 2, 3631.52, 3750)              # about £61
    t = {"instrument": "XAU_USD", "currentUnits": "2", "price": "3670.52", "stopLossOrder": {"price": "3631.52"}}
    assert "already at risk" in refused(oanda(free=500, trades=[t]), "XAU_USD", 2, 3631.52, 3750)
    assert "no stop loss" in refused(oanda(free=500, trades=[{**t, "stopLossOrder": None}]), "XAU_USD", .1, 3631.52, 3750)
    o = oanda(free=500, trades=[{**t, "instrument": "CORN_USD"}]); o.place_order_with_levels("XAU_USD", .5, 3631.52, 3750)


def test_bad_orders_never_reach_oanda():
    for a in [("XAU_USD", .05, 3650, 3700), ("XAU_USD", .15, 3650, 3700), ("XAU_USD", 0, 3650, 3700), ("CORN_USD", 10.5, 4.2, 4.5),
              ("XAU_USD", .1, 3700, 3750), ("XAU_USD", .1, 3650, 3660), ("XAU_USD", -.1, 3650, 3600), ("XAU_USD", .1, 0, 3700),
              ("XAU_USD", float("nan"), 3650, 3700), ("XAU_USD", .1, float("nan"), 3700), ("XAU_USD", .1, 3650, float("inf"))]:
        refused(oanda(), *a)
    assert "exchange rate" in refused(oanda(fx=False), "XAU_USD", .1, 3650, 3700)             # no data = no trade


def test_order_oanda_cancelled_is_not_reported_as_placed():
    with pytest.raises(g.OrderRefused, match="INSUFFICIENT_MARGIN"):
        oanda(cancel="INSUFFICIENT_MARGIN").place_order_with_levels("XAU_USD", .1, 3650, 3700)


def test_web_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    import api.main as m
    o = oanda(); monkeypatch.setattr(m, "oanda", o); monkeypatch.setattr(m, "calc", PositionCalculator(o)); monkeypatch.setattr(m, "TRADE_KEY", "")
    monkeypatch.setattr(m.db, "save_trade", lambda *_: None); monkeypatch.setattr(m.telegram, "send_trade_confirmation", lambda *_: None)
    c = TestClient(m.app)                             # not used as a context manager, so no background tasks start
    b = {"instrument": "XAU_USD", "direction": "SELL", "units": 360, "stop_loss": 3715.24643, "take_profit": 3592.10929}
    r = c.post("/api/place-order", json=b); assert r.status_code == 400 and "REFUSED" in r.json()["detail"]
    for bad in ({"direction": "sell"}, {"units": -1}, {"units": 0}):
        assert c.post("/api/place-order", json={**b, **bad}).status_code == 422
    assert o.client.sent == []
    r = c.post("/api/place-order", json={**b, "units": .4}); assert r.json()["ok"]
    assert o.client.sent[0]["units"] == "-0.4" and o.client.sent[0]["stopLossOnFill"]["price"] == "3715.246"
    assert c.post("/api/calculator", json={"instrument": "XAU_USD", "direction": "SELL", "risk_percent": 3}).json()["calculation"]["units"] == .4


def test_second_alert_order_refused_is_reported():
    from api import board_alerts as ba
    import tests.test_board_alerts as tb
    class O(tb.FakeOanda):
        def place_order_with_levels(self, **k):
            if self.orders: raise g.OrderRefused("no margin")
            return super().place_order_with_levels(**k)
    o = O(); t = {"instrument": "XAU_USD", "direction": "BUY", "entry": 2650.2, "sl": 2648.2, "tp": 2653, "tp2": 2656, "R": 2, "units": 4, "grade": "A"}
    ok, msg = ba.execute(t, o, tb.FakeLive(tb.PX), tb.NOW)
    assert ok and len(o.orders) == 1 and "NOT placed" in msg
