"""Regression coverage for user, exchange and data-provider clocks."""

from datetime import datetime, timezone

import pandas as pd
import pytest

from src.agent.clock import research_clock, user_time
from src.config.accessor import get_env_config
from src.market_data import fetch_market_data


def _configure(monkeypatch, zone):
    monkeypatch.setattr(get_env_config().agent_tuning, "vibe_trading_user_timezone", zone)


@pytest.mark.parametrize(("month", "offset"), [(1, "-05:00"), (7, "-04:00")])
def test_user_clock_observes_dst_and_displays_calendar_date(month, offset, monkeypatch):
    _configure(monkeypatch, "America/New_York")
    instant = datetime(2026, month, 2, 1, tzinfo=timezone.utc)
    text = research_clock(instant)
    assert f"America/New_York (UTC{offset})" in text
    assert f"2026-{month:02d}-01" in text
    assert "Daily bars are exchange session dates" in text


def test_bad_zone_uses_host_clock(monkeypatch):
    _configure(monkeypatch, "not-a-zone")
    instant = datetime(2026, 1, 1, 22, tzinfo=timezone.utc)
    assert user_time(instant).isoformat() == instant.astimezone().isoformat()


@pytest.mark.parametrize("interval", ["5m", "1D"])
def test_market_data_preserves_exchange_clock_and_daily_session(interval):
    from backtest.loaders.base import label_intraday_bars

    class Loader:
        def fetch(self, codes, start, end, *, interval):
            stamp = "2026-01-02 14:30" if interval == "5m" else "2026-01-02"
            df = pd.DataFrame({"close": [12.0]}, index=pd.DatetimeIndex([stamp], name="trade_date"))
            df.attrs["quote_currency"] = "USD"
            return {codes[0]: label_intraday_bars(df, source="yahoo", code=codes[0], interval=interval)}

    symbol = "EXAMPLE.US"
    response = fetch_market_data(
        codes=[symbol], start_date="2026-01-02", end_date="2026-01-02",
        source="yahoo", interval=interval, include_provenance=True,
        loader_resolver=lambda _: Loader, fallback_chain_provider=lambda _: ["yahoo"],
    )
    meta = response["_provenance"][symbol]
    assert meta["quote_currency"] == "USD"
    if interval == "5m":
        assert meta["timezone"] == "America/New_York"
        assert meta["timestamp_basis"] == "bar_open"
        assert response[symbol][0]["trade_date"] == "2026-01-02T09:30:00-05:00"
    else:
        assert "timezone" not in meta and "timestamp_basis" not in meta
        assert response[symbol][0]["trade_date"] == "2026-01-02T00:00:00"
