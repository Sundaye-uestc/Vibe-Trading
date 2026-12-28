"""HiThink historical bars, source selection and evidence at the normal entry points."""

import json

import pandas as pd
import pytest

from backtest import runner
from backtest.loaders import base, hithink_client, registry
from backtest.loaders.hithink_loader import DataLoader
from src.agent.grounding import GroundingLedger
from src.market_data import fetch_market_data
from src.tools.market_data_tool import MarketDataTool


def bar(date="2025-12-31", **updates):
    return {
        "date_ms": int(pd.Timestamp(date, tz="Asia/Shanghai").timestamp() * 1000),
        "open_price": 1611.602, "high_price": 1626.602, "low_price": 1601.722,
        "close_price": 1602.612, "volume": 3142572, "turnover": 5401389334.87,
        **updates,
    }


def data(groups):
    return {"interval": "1d", "adjust": "forward", "item": [
        {"thscode": symbol, "item": rows, "timestamp": rows[-1]["date_ms"] if rows else None}
        for symbol, rows in groups.items()
    ]}


@pytest.fixture(autouse=True)
def isolated_market(monkeypatch):
    monkeypatch.setattr(hithink_client, "is_configured", lambda: True)
    monkeypatch.setattr(hithink_client, "get_data", lambda *_: pytest.fail("unexpected live fetch"))
    monkeypatch.setattr(base, "loader_cache_enabled", lambda: False)
    with monkeypatch.context() as env:
        env.delenv("MARKET_DATA_ORDER_A_SHARE", raising=False)
        registry.refresh_source_order_overrides()
        yield env
    registry.refresh_source_order_overrides()


def test_agent_returns_local_dates_native_prices_lots_and_currency(monkeypatch, tmp_path):
    def get(path, params):
        assert path == "/api/a-share/prices/historical-batch"
        assert params == {"thscodes": "600519.SH", "interval": "1d", "adjust": "forward",
                          "start": 1767110400000, "end": 1767196799999}
        return data({"600519.SH": [bar("2025-12-30"), bar()]})

    monkeypatch.setattr(hithink_client, "get_data", get)
    args = dict(codes=["600519.SH"], source="hithink", start_date="2025-12-31", end_date="2025-12-31")
    raw = MarketDataTool().execute(**args)
    result = json.loads(raw)
    assert result["600519.SH"] == [{
        "trade_date": "2025-12-31T00:00:00", "open": 1611.602, "high": 1626.602,
        "low": 1601.722, "close": 1602.612, "volume": 31425.72, "amount": 5401389334.87,
    }]
    provenance = result["_provenance"]["600519.SH"]
    assert provenance == {
        "quote_currency_basis": "source_metadata",
        "source": "hithink", "requested_source": "hithink", "detected_source": "hithink",
        "fallback_used": False, "volume_unit": "lots", "adjustment": "split_dividend",
        "quote_currency": "CNY", "currency_conversion": "none",
    }
    ledger = GroundingLedger(run_dir=tmp_path, user_message="600519.SH 收盘价是多少？")
    ledger.ingest_tool_result(tool_name="get_market_data", arguments=args, result=raw, success=True, call_id="bars")
    assert ledger.validate_final_answer("600519.SH 同花顺 2025-12-31 收盘价 1602.612 元").valid
    assert not ledger.validate_final_answer("600519.SH 同花顺 2025-12-31 收盘价 42 元").valid


@pytest.mark.parametrize("interval", ["1W", "1M"])
def test_aggregates_raw_daily_bars_in_chronological_order(monkeypatch, interval):
    def get(path, params):
        assert params["interval"] == "1d"
        return data({"000001.SZ": [bar("2025-12-31", close_price=1610, volume=350, turnover=None),
                                    bar("2025-12-30", open_price=1621, high_price=1629, volume=200, turnover=None)]})

    monkeypatch.setattr(hithink_client, "get_data", get)
    output = json.loads(MarketDataTool().execute(codes=["000001.SZ"], interval=interval,
        source="hithink", start_date="2025-12-30", end_date="2025-12-31"))
    assert output["000001.SZ"] == [{"trade_date": "2025-12-31T00:00:00", "open": 1621.0,
        "high": 1629.0, "low": 1601.722, "close": 1610.0, "volume": 5.5, "amount": None}]


def test_only_stock_codes_sent_and_groups_identified_by_symbol(monkeypatch):
    requested = [f"600{i:03}.SH" for i in range(11)]
    batches = []

    def get(path, params):
        codes = params["thscodes"].split(",")
        batches.append(codes)
        groups = {code: [bar(volume=100 * i)] for i, code in enumerate(codes)}
        groups.pop("600001.SH", None)
        groups["600002.SH"] = []
        groups["WRONG.US"] = [bar()]
        return data(groups)

    monkeypatch.setattr(hithink_client, "get_data", get)
    codes = requested + ["600000.SH", "600000", "000001.SH", "600519.SZ", "518880.SH", "000001.HK", "AAPL.US"]
    result = DataLoader().fetch(codes, "2025-01-01", "2025-12-31")
    assert batches == [requested[:10], requested[10:]]
    assert set(result) == (set(requested) - {"600001.SH", "600002.SH"}) | {"600000"}
    assert result["600005.SH"].volume.iloc[0] == 5.0


def test_incomplete_windows_do_not_reach_the_cache(monkeypatch):
    windows = []

    def get(path, params):
        windows.append((params["start"], params["end"]))
        if len(windows) == 2:
            raise hithink_client.HithinkError("rate_limited")
        return data({"600519.SH": [bar("2019-02-01")]})

    monkeypatch.setattr(hithink_client, "get_data", get)
    assert DataLoader().fetch(["600519.SH"], "2012-01-01", "2025-12-31") == {}
    assert len(windows) == 2 and windows[0][1] + 1 == windows[1][0]
    assert all(end - start < 3650 * 86_400_000 for start, end in windows)


@pytest.mark.parametrize("bad", [
    {"interval": "1w"}, {"adjust": "none"}, {"item": None},
    {"item": [{"thscode": "600519.SH", "item": [bar(high_price=1)]}]},
    {"item": [{"thscode": "600519.SH", "item": [bar(), bar()]}]},
])
def test_unusable_bars_or_incorrect_response_contract_is_not_served(monkeypatch, bad):
    monkeypatch.setattr(hithink_client, "get_data", lambda *_: {**data({"600519.SH": [bar()]}), **bad})
    assert DataLoader().fetch(["600519.SH"], "2025-01-01", "2025-12-31") == {}


def test_unavailable_key_does_not_use_a_fallback_slot(monkeypatch):
    monkeypatch.setattr(hithink_client, "is_configured", lambda: False)
    attempted = []

    def resolver(name):
        attempted.append(name)
        if name != "eastmoney":
            raise base.NoAvailableSourceError(name)
        return EquityFallback

    window = dict(codes=["600519.SH"], start_date="2025-12-01", end_date="2025-12-31")
    result = fetch_market_data(**window, max_fallback_attempts=2, loader_resolver=resolver)
    assert "600519.SH" in result
    assert attempted == ["tencent", "eastmoney"]
    assert json.loads(MarketDataTool().execute(**window, source="hithink"))["ok"] is False
    with pytest.raises(base.NoAvailableSourceError, match="HITHINK_FINANCE_API_KEY"):
        runner.fetch_data_map({**window, "source": "hithink"})


class EquityFallback:
    volume_units = {"a_share": "lots"}

    def fetch(self, codes, *args, **kwargs):
        return {code: pd.DataFrame({"close": [19.]}, index=pd.DatetimeIndex(["2025-12-31"], name="trade_date"))
                for code in codes}


def test_mixed_query_keeps_the_fallback_budget_for_remaining_nonstocks():
    class StocksOnly(EquityFallback):
        def fetch(self, codes, *args, **kwargs):
            return super().fetch(["600519.SH"])

    attempted = []

    def resolver(name):
        attempted.append(name)
        return {"tencent": StocksOnly, "eastmoney": EquityFallback}[name]

    result = fetch_market_data(
        codes=["600519.SH", "000001.SH", "518880.SH"], start_date="2025-12-01", end_date="2025-12-31",
        loader_resolver=resolver, max_fallback_attempts=2, include_provenance=True,
    )
    assert attempted == ["tencent", "eastmoney"]
    assert result["_provenance"]["000001.SH"]["source"] == "eastmoney"
    assert result["_provenance"]["518880.SH"]["source"] == "eastmoney"


def test_authenticated_backup_then_partial_fallback(monkeypatch):
    class Empty:
        def fetch(self, *args, **kwargs):
            return {}

    def get(path, params):
        assert params["thscodes"] == "600519.SH"
        return data({"600519.SH": [bar()]})

    monkeypatch.setattr(hithink_client, "get_data", get)
    result = fetch_market_data(
        codes=["600519.SH", "518880.SH"], start_date="2025-12-01", end_date="2025-12-31",
        loader_resolver={"tencent": Empty, "hithink": DataLoader, "eastmoney": EquityFallback}.__getitem__,
        include_provenance=True,
    )
    assert result["_provenance"]["600519.SH"]["source"] == "hithink"
    assert result["_provenance"]["600519.SH"]["fallback_used"] is True
    assert result["_provenance"]["518880.SH"]["source"] == "eastmoney"


def test_user_order_resolves_partial_batches_without_cross_symbol_leakage(monkeypatch, isolated_market):
    order = registry.get_default_source_order("a_share")
    order.insert(0, order.pop(order.index("hithink")))
    isolated_market.setenv("MARKET_DATA_ORDER_A_SHARE", ",".join(order))
    monkeypatch.setattr(hithink_client, "get_data", lambda *_: data({"600519.SH": [bar()]}))
    attempted = []

    def resolver(name):
        attempted.append(name)
        return {"hithink": DataLoader, "tencent": EquityFallback}[name]

    window = dict(codes=["600519.SH", "000001.SZ"], start_date="2025-12-01", end_date="2025-12-31")
    result = fetch_market_data(**window, loader_resolver=resolver, include_provenance=True)
    assert attempted == ["hithink", "tencent"]
    assert result["_provenance"]["600519.SH"]["source"] == "hithink"
    assert result["_provenance"]["000001.SZ"]["source"] == "tencent"
    assert result["600519.SH"][0]["close"] == 1602.612
    assert result["000001.SZ"][0]["close"] == 19.0
    with pytest.raises(base.NoAvailableSourceError, match="000001.SZ"):
        runner.fetch_data_map({**window, "source": "hithink"})


def test_previous_source_order_survives_upgrade(isolated_market):
    old = ["tushare", "baostock", "tencent", "eastmoney", "akshare", "local"]
    assert registry.is_valid_source_order("a_share", old)
    assert not registry.is_valid_source_order("a_share", old[:-1])
    isolated_market.setenv("MARKET_DATA_ORDER_A_SHARE", ",".join(old))
    registry.refresh_source_order_overrides()
    assert registry.get_source_order_override("a_share") == [*old[:3], "hithink", *old[3:]]


def test_cache_round_trip_keeps_units_and_shares_daily_input(monkeypatch, tmp_path):
    monkeypatch.setattr(base, "loader_cache_enabled", lambda: True)
    monkeypatch.setattr(base, "loader_cache_root", lambda: tmp_path)
    monkeypatch.setattr(hithink_client, "get_data", lambda *_: data({"600519.SH": [bar()]}))
    loader = DataLoader()
    args = (["600519.SH"], "2025-12-01", "2025-12-31")
    first = loader.fetch(*args)["600519.SH"]
    monkeypatch.setattr(hithink_client, "get_data", lambda *_: pytest.fail("daily cache not reused"))
    again = loader.fetch(*args, interval="1W")["600519.SH"]
    assert first.attrs == again.attrs == {"quote_currency": "CNY"}
    assert again.volume.iloc[-1] == first.volume.iloc[-1] == 31425.72
