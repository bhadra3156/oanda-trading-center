"""Tests for the read-only get_candles connector tool. Fake OANDA only; nothing touches a real account."""
import os, sys, json, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api import mcp_server as ms


class FakeClient:
    def __init__(self): self.calls = []

    def request(self, r):
        self.calls.append((str(r), dict(r.params)))
        n = r.params["count"]
        r.response = {"candles": [{"time": f"2026-12-{i + 1:02d}T22:00:00.000000000Z", "complete": i < n - 1, "volume": 5,
                                   "mid": {"o": "1.5", "h": "2.5", "l": "0.5", "c": "2.0"}} for i in range(n)]}


class FakeOanda:
    def __init__(self): self.client, self.account_id = FakeClient(), "x"


def call(name, args):
    return asyncio.run(ms._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}))


def test_candles():
    o = FakeOanda(); ms.init(o)
    res = call("get_candles", {"granularity": "W", "count": 3})["result"]
    d = res["structuredContent"]
    assert not res["isError"] and d["instrument"] == "XAU_USD" and d["granularity"] == "W"
    assert len(d["t"]) == len(d["c"]) == 3 and d["lastComplete"] is False and d["t"] == sorted(d["t"])
    assert d["t"][0] == 1796162400 and d["o"][0] == 1.5 and d["h"][0] == 2.5
    json.dumps(d)
    call("get_candles", {"granularity": "W", "count": 3})
    assert len(o.client.calls) == 1                                   # second call is served from the cache
    assert call("get_candles", {"instrument": "BAD"})["result"]["isError"]
    assert call("get_candles", {"granularity": "S5"})["result"]["isError"]
    assert len(o.client.calls) == 1                                   # bad input never reaches OANDA


def test_listed_and_read_only():
    tools = asyncio.run(ms._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))["result"]["tools"]
    assert [t["name"] for t in tools] == ["get_board", "get_prices", "get_candles", "get_account_state", "get_backtest"]
    assert all(t["annotations"]["readOnlyHint"] for t in tools)


if __name__ == "__main__":
    test_candles(); test_listed_and_read_only(); print("ok")
