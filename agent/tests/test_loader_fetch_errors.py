"""Offline provider diagnostics, including successful fallback and error isolation."""

from __future__ import annotations

from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from backtest.loaders import (
    akshare_loader,
    base,
    eastmoney_loader,
    hithink_loader,
    tencent_loader,
    tushare,
    yahoo_loader,
    yfinance_loader,
)


@pytest.fixture(autouse=True)
def _uncached(monkeypatch):
    monkeypatch.setattr(base, "loader_cache_enabled", lambda: False)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (requests.Timeout("private"), "network_failure"),
        (requests.ConnectionError("private"), "network_failure"),
        (ValueError("private"), "invalid_data"),
        (RuntimeError("private"), "fetch_failed"),
        (ImportError("private"), "source_unavailable"),
    ],
)
def test_chart_failures_are_per_symbol_redacted_and_reset(monkeypatch, caplog, error, reason):
    def chart(symbol, **_kwargs):
        if symbol == "FAIL.US":
            raise error
        if symbol == "EMPTY.US":
            return [], ""
        return [dict(trade_date=1704153600, open=2, close=3, low=1, high=4, volume=5)], "USD"

    monkeypatch.setattr(yahoo_loader.yahoo_client, "get_chart", chart)
    loader = yahoo_loader.DataLoader()
    data = loader.fetch(["FAIL.US", "OK.US", "EMPTY.US"], "2024-01-01", "2024-01-03")
    assert set(data) == {"OK.US"}
    assert loader.fetch_errors == {"FAIL.US": reason, "EMPTY.US": "no_data"}
    assert "private" not in caplog.text
    loader.fetch(["OK.US"], "2024-01-01", "2024-01-03")
    assert loader.fetch_errors == {}


def test_tencent_paging_wrap_preserves_timeout_reason(monkeypatch, caplog):
    loader = tencent_loader.DataLoader()
    monkeypatch.setattr(tencent_loader, "_PAGE_RETRIES", 1)
    monkeypatch.setattr(loader, "_request_page", Mock(side_effect=TimeoutError("private")))
    assert loader.fetch(["000001.SZ"], "2024-01-01", "2024-01-03") == {}
    assert loader.fetch_errors == {"000001.SZ": "network_failure"}
    assert "private" not in caplog.text
    assert loader.fetch(["600519.SH"], "2024-01-01", "2024-01-03", interval="5m") == {}
    assert loader.fetch_errors == {"600519.SH": "unsupported_interval"}


def test_yfinance_bulk_retry_does_not_leave_false_failure(monkeypatch, caplog):
    def download(symbol, *_args):
        if isinstance(symbol, list) or symbol == "BAD":
            raise ConnectionError("private")
        return pd.DataFrame(
            {"open": [2], "close": [3], "low": [1], "high": [4], "volume": [5]},
            index=pd.DatetimeIndex(["2024-01-02"]),
        )

    monkeypatch.setattr(yfinance_loader, "_download_history", download)
    loader = yfinance_loader.DataLoader()
    assert set(loader.fetch(["BAD.US", "BAD", "OK.US"], "2024-01-01", "2024-01-03")) == {"OK.US"}
    assert loader.fetch_errors == {"BAD.US": "network_failure", "BAD": "network_failure"}
    assert "private" not in caplog.text
    loader.fetch([], "2024-01-01", "2024-01-03")
    assert loader.fetch_errors == {}


@pytest.mark.parametrize("module", [eastmoney_loader, akshare_loader])
def test_daily_sources_do_not_turn_a_failure_into_no_data(monkeypatch, module):
    loader = module.DataLoader()
    monkeypatch.setattr(loader, "_fetch_one", Mock(side_effect=[ConnectionError("private"), None]))
    assert loader.fetch(["600519.SH", "000001.SZ"], "2024-01-01", "2024-01-03") == {}
    assert loader.fetch_errors == {"600519.SH": "network_failure", "000001.SZ": "no_data"}
    loader.fetch(["600519.SH"], "2024-01-01", "2024-01-03", interval="37m")
    assert loader.fetch_errors == {"600519.SH": "unsupported_interval"}


def test_tushare_failure_and_unconfigured_hithink(monkeypatch):
    loader = object.__new__(tushare.DataLoader)
    loader.api = Mock()
    monkeypatch.setattr(loader, "_fetch_daily_frame", Mock(side_effect=TimeoutError("private")))
    loader.fetch(["600519.SH"], "2024-01-01", "2024-01-03")
    assert loader.fetch_errors == {"600519.SH": "network_failure"}

    loader = hithink_loader.DataLoader()
    monkeypatch.setattr(loader, "is_available", lambda: False)
    assert loader.fetch(["600519.SH"], "2024-01-01", "2024-01-03") == {}
    assert loader.fetch_errors == {"600519.SH": "source_unavailable"}


def test_tushare_without_token_never_calls_the_sdk(monkeypatch):
    import sys
    from types import SimpleNamespace

    from src.config.accessor import get_env_config

    monkeypatch.setattr(get_env_config().data, "tushare_token", "")
    sdk = Mock()
    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=sdk))
    loader = tushare.DataLoader()
    assert not loader.is_available()
    assert loader.fetch(["000001.SZ"], "2026-01-01", "2026-01-02") == {}
    assert loader.fetch_errors == {"000001.SZ": "source_unavailable"}
    sdk.assert_not_called()
