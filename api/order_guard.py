"""
Order guard: the single source of truth for trade size, price decimals and order safety.

Every order goes through check_order() inside OandaClient.place_order_with_levels, whichever
page, alert or task sends it. If anything needed for the check is missing, the order is REFUSED.

  MAX_RISK_PCT   15  (set by the user, 17 Dec 2026; lower it on Render with MAX_RISK_PCT) most one market may lose at its stops, as % of account balance (this order
                     plus open trades already held in the same market and direction)
"""
import os, time, logging
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import oandapyV20.endpoints.accounts as accounts
import oandapyV20.endpoints.pricing as pricing

logger = logging.getLogger(__name__)
try:
    MAX_RISK_PCT = min(15.0, max(0.1, float(os.getenv("MAX_RISK_PCT", "15"))))
except ValueError:
    MAX_RISK_PCT = 3.0                                # unreadable setting: fall back to the cautious limit
SPEC_TTL = 3600


class OrderRefused(ValueError):
    """The order is unsafe or invalid. The message is written for the person placing it."""


def _d(x):
    return Decimal(str(x))


def price_text(x, dp):
    """Price with exactly the decimals OANDA accepts for this market."""
    return str(_d(x).quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP))


def floor_units(x, prec):
    """Round a size DOWN to a step OANDA accepts, so risk is never rounded up."""
    return float(_d(x).quantize(Decimal(1).scaleb(-prec), rounding=ROUND_DOWN))


def units_text(x, prec):
    return str(_d(x).quantize(Decimal(1).scaleb(-prec)))


class Market:
    """Live facts about markets, read from OANDA itself."""

    def __init__(self, client, account_id):
        self.client, self.account_id, self._specs = client, account_id, {}

    def spec(self, instrument):
        hit = self._specs.get(instrument)
        if hit and time.time() - hit[0] < SPEC_TTL:
            return hit[1]
        r = accounts.AccountInstruments(accountID=self.account_id, params={"instruments": instrument})
        self.client.request(r)
        x = next((i for i in r.response.get("instruments", []) if i.get("name") == instrument), None)
        if not x:
            raise OrderRefused(f"OANDA does not offer {instrument} on this account.")
        s = {"dp": int(x["displayPrecision"]), "prec": int(x["tradeUnitsPrecision"]),
             "min": float(x["minimumTradeSize"]), "margin": float(x["marginRate"])}
        self._specs[instrument] = (time.time(), s)
        return s

    def quote(self, instrument):
        """Live bid/ask, and what one unit of the quote currency is worth in the account currency."""
        r = pricing.PricingInfo(accountID=self.account_id,
                                params={"instruments": instrument, "includeHomeConversions": "true"})
        self.client.request(r)
        p = next((i for i in r.response.get("prices", []) if i.get("instrument") == instrument), None)
        ccy = instrument.split("_")[1]
        c = next((i for i in r.response.get("homeConversions", []) if i.get("currency") == ccy), None)
        if not p or not p.get("bids") or not p.get("asks"):
            raise OrderRefused(f"No live price for {instrument}.")
        if not c:
            raise OrderRefused(f"No live exchange rate for {ccy}, so the risk cannot be worked out.")
        q = {"bid": float(p["bids"][0]["price"]), "ask": float(p["asks"][0]["price"]),
             "tradeable": p.get("tradeable", True),
             "loss": float(c["accountLoss"]), "value": float(c["positionValue"])}
        if min(q["bid"], q["ask"], q["loss"], q["value"]) <= 0:
            raise OrderRefused("OANDA sent an invalid price or exchange rate.")
        return q


def held_risk(open_trades, instrument, buy, loss_rate):
    """Loss from entry to the stops for trades already open in this market and direction."""
    total = 0.0
    for t in open_trades or []:
        u = float(t.get("currentUnits", 0))
        if t.get("instrument") != instrument or u == 0 or (u > 0) != buy:
            continue
        sl = (t.get("stopLossOrder") or {}).get("price")
        if sl is None:
            raise OrderRefused("You already have a trade in this market with no stop loss. Add a stop to it first.")
        total += max(0.0, (float(t["price"]) - float(sl)) * (1 if buy else -1)) * abs(u) * loss_rate
    return total


def check_order(market, account, open_trades, instrument, units, stop_loss, take_profit):
    """Return the OANDA-ready order values, or raise OrderRefused. units: + buys, - sells."""
    units, sl, tp = float(units), float(stop_loss), float(take_profit)
    if not all(abs(v) < 1e12 for v in (units, sl, tp)):            # also refuses NaN and infinity
        raise OrderRefused("Invalid size or price.")
    buy, size = units > 0, abs(units)
    spec, q = market.spec(instrument), market.quote(instrument)
    cur = str(account.get("currency", ""))
    sym = {"GBP": "£", "USD": "$", "EUR": "€"}.get(cur, cur + " ")
    if size < spec["min"]:
        raise OrderRefused(f"Size {size:g} is below OANDA's minimum of {spec['min']:g} for {instrument}.")
    if abs(floor_units(size, spec["prec"]) - size) > 1e-9:
        raise OrderRefused(f"OANDA accepts sizes to {spec['prec']} decimal places for {instrument}.")
    if not q["tradeable"]:
        raise OrderRefused("This market is closed right now.")
    sl_t, tp_t = price_text(sl, spec["dp"]), price_text(tp, spec["dp"])
    entry, sg = (q["ask"] if buy else q["bid"]), (1 if buy else -1)
    dist = (entry - float(sl_t)) * sg
    if float(sl_t) <= 0 or dist <= 0:
        raise OrderRefused("The stop loss is on the wrong side of the live price.")
    if (float(tp_t) - entry) * sg <= 0:
        raise OrderRefused("The target is on the wrong side of the live price.")
    balance, free = float(account["balance"]), float(account["marginAvailable"])
    risk = dist * size * q["loss"]
    held = held_risk(open_trades, instrument, buy, q["loss"])
    limit = balance * MAX_RISK_PCT / 100
    if not risk + held <= limit:
        extra = f", on top of {sym}{held:,.2f} already at risk in this market" if held else ""
        raise OrderRefused(f"REFUSED: this order could lose {sym}{risk:,.2f}{extra}. "
                           f"Your limit is {MAX_RISK_PCT:g}% of balance, {sym}{limit:,.2f}.")
    margin = entry * size * q["value"] * spec["margin"]
    if not margin <= free:
        raise OrderRefused(f"REFUSED: this order needs about {sym}{margin:,.2f} of margin and you have {sym}{free:,.2f} free.")
    return {"units": ("" if buy else "-") + units_text(size, spec["prec"]), "stop_loss": sl_t, "take_profit": tp_t,
            "risk": risk, "margin": margin}
