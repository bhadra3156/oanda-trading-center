"""
Position Size Calculator
Size = money at risk / (stop distance x value of a 1.0 price move in the account currency).
Exchange rates, size steps, decimals and margin rates come live from OANDA (see order_guard.py).
"""
import logging
from api.order_guard import MAX_RISK_PCT, floor_units, price_text
logger = logging.getLogger(__name__)

PIPS = {"JPY": 0.01, "XAU": 0.1, "XAG": 0.01, "XPD": 0.1, "BCO": 0.01, "WTICO": 0.01, "NATGAS": 0.001,
        "CORN": 0.001, "SUGAR": 0.0001, "WHEAT": 0.001, "SOYBN": 0.001, "SPX": 1.0, "NAS": 1.0, "UK1": 1.0, "DE3": 1.0}


def pip_size(instrument):                                           # display only, never used for sizing
    return next((v for k, v in PIPS.items() if k in instrument), 0.0001)


class PositionCalculator:
    def __init__(self, oanda_client):
        self.client = oanda_client

    def calculate(self, instrument, direction, risk_percent=1.0):
        if direction not in ("BUY", "SELL"):
            raise ValueError("Direction must be BUY or SELL")
        # At the cap, size slightly under it so a small price move before you confirm does not trip the check
        risk_percent = min(max(float(risk_percent), 0.1), MAX_RISK_PCT * 0.97)
        buy = direction == "BUY"
        spec, q = self.client.market.spec(instrument), self.client.market.quote(instrument)
        acc = self.client.get_account_summary()
        balance, free = float(acc["balance"]), float(acc["marginAvailable"])
        nav = float(acc.get("NAV", balance))
        entry = q["ask"] if buy else q["bid"]

        candles = self.client.get_candles(instrument, granularity="H4", count=30)
        if len(candles) < 15:
            raise ValueError("Not enough price history to set a stop")
        trs = [max(c["high"] - c["low"], abs(c["high"] - candles[i - 1]["close"]), abs(c["low"] - candles[i - 1]["close"]))
               for i, c in enumerate(candles[1:], 1)]
        atr = sum(trs[-14:]) / 14
        sg = 1 if buy else -1
        sl = float(price_text(entry - sg * atr * 1.5, spec["dp"]))
        tp = float(price_text(entry + sg * atr * 2.5, spec["dp"]))
        sl_distance, tp_distance = abs(entry - sl), abs(tp - entry)
        if sl_distance <= 0:
            raise ValueError("Could not set a stop for this market")

        budget = max(0.0, min(nav, balance)) * risk_percent / 100
        per_unit, margin_unit = sl_distance * q["loss"], entry * q["value"] * spec["margin"]
        units = floor_units(budget / per_unit, spec["prec"])
        warning = None
        if units < spec["min"]:
            units = 0
            warning = (f"Too big for your risk limit: the smallest size, {spec['min']:g}, could lose "
                       f"{spec['min'] * per_unit:,.2f} and your limit is {budget:,.2f}.")
        elif units * margin_unit > free:
            warning = f"Not enough free margin: this needs about {units * margin_unit:,.2f} and you have {free:,.2f}."
        pip = pip_size(instrument)
        return {
            "instrument": instrument, "direction": direction, "currency": acc.get("currency", ""),
            "balance": round(balance, 2), "nav": round(nav, 2), "risk_percent": round(risk_percent, 2),
            "risk_amount": round(units * per_unit, 2), "risk_budget": round(budget, 2),
            "entry": entry, "bid": q["bid"], "ask": q["ask"], "stop_loss": sl, "take_profit": tp,
            "sl_pips": round(sl_distance / pip, 1), "tp_pips": round(tp_distance / pip, 1),
            "sl_distance": round(sl_distance, 5), "tp_distance": round(tp_distance, 5),
            "units": int(units) if units == int(units) else units, "min_units": spec["min"],
            "rr_ratio": round(tp_distance / sl_distance, 2), "atr": round(atr, 5),
            "margin_required": round(units * margin_unit, 2), "margin_available": round(free, 2),
            "blocked": warning is not None, "warning": warning,
        }
