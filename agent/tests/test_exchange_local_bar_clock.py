"""Intraday bars are labelled at their open on the exchange's own clock.

Synthetic fixtures exercise provider clocks, local sessions and bar-end
conversion. Daily bars retain their naive session dates.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest.loaders import base, eastmoney_client, yahoo_loader
from backtest.loaders.base import label_intraday_bars
from backtest.loaders.eastmoney_loader import DataLoader as EastmoneyLoader
from backtest.loaders.yahoo_loader import DataLoader as YahooLoader
from backtest.loaders._bar_clock import exchange_timezone

SHANGHAI = "Asia/Shanghai"
NEW_YORK = "America/New_York"


def _frame(index, closes=None) -> pd.DataFrame:
    closes = np.arange(len(index), dtype=float) + 100.0 if closes is None else np.asarray(closes, float)
    return pd.DataFrame(
        {"open": closes, "high": closes + 0.5, "low": closes - 0.5, "close": closes, "volume": 1_000.0},
        index=pd.DatetimeIndex(index, name="trade_date"),
    )


def _a_share_session(day: str, minutes: int) -> tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    """Bar opens and bar ends of one Shanghai session at ``minutes`` per bar."""
    step = f"{minutes}min"
    opens = pd.date_range(f"{day} 09:30", f"{day} 11:30", freq=step, inclusive="left").append(
        pd.date_range(f"{day} 13:00", f"{day} 15:00", freq=step, inclusive="left")
    )
    return opens.tz_localize(SHANGHAI), opens + pd.Timedelta(minutes=minutes)


# --- the clock table --------------------------------------------------------


@pytest.mark.parametrize("source", ["no_such_source", "tencent", "akshare"])
def test_an_undeclared_or_daily_only_source_fails_loudly_for_intraday(source):
    frame = _frame(pd.date_range("2026-01-05 09:30", periods=2, freq="5min"))
    with pytest.raises(ValueError):
        label_intraday_bars(frame, source=source, code="600519.SH", interval="5m")


def test_daily_bars_are_left_as_session_dates():
    frame = _frame(pd.date_range("2026-01-05", periods=3, freq="B"))
    assert label_intraday_bars(frame, source="no_such_source", code="600519.SH", interval="1D") is frame


@pytest.mark.parametrize(
    ("code", "zone"),
    [
        ("600519.SH", SHANGHAI), ("0700.HK", "Asia/Hong_Kong"), ("AAPL.US", NEW_YORK),
        ("RELIANCE.NS", "Asia/Kolkata"), ("005930.KS", "Asia/Seoul"), ("VOD.L", "Europe/London"),
        ("SAP.DE", "Europe/Berlin"), ("BTC-USDT", "UTC"), ("BTCIRT", "UTC"), ("local:AAPL.US", NEW_YORK),
    ],
)
def test_exchange_zone_table(code, zone):
    assert exchange_timezone(code) == zone


def test_a_symbol_no_market_names_uses_the_zone_its_source_declares():
    with pytest.raises(ValueError):
        exchange_timezone("^GSPC")
    assert exchange_timezone("^GSPC", declared=NEW_YORK) == NEW_YORK


# --- the shared helper ------------------------------------------------------


def test_bar_end_minutes_become_bar_opens_across_the_lunch_break():
    opens, ends = _a_share_session("2026-01-05", 1)
    labelled = label_intraday_bars(_frame(ends), source="eastmoney", code="600519.SH", interval="1m")
    assert labelled.index.equals(pd.DatetimeIndex(opens, name="trade_date"))
    assert labelled.index[0] == pd.Timestamp("2026-01-05 09:30", tz=SHANGHAI)
    assert labelled.index[120] == pd.Timestamp("2026-01-05 13:00", tz=SHANGHAI)
    assert labelled.attrs == {"timezone": SHANGHAI, "timestamp_basis": "bar_open"}


@pytest.mark.parametrize(
    ("code", "ends", "opens"),
    [
        # Eastmoney 60m as probed live: a bar never spans the lunch break.
        ("600519.SH", ["10:30", "11:30", "14:00", "15:00"], ["09:30", "10:30", "13:00", "14:00"]),
        ("0700.HK", ["10:30", "11:30", "13:30", "14:30", "15:30", "16:00"],
         ["09:30", "10:30", "12:30", "13:30", "14:30", "15:30"]),
    ],
)
def test_partial_hourly_bars_open_where_the_previous_one_closed(code, ends, opens):
    day = "2026-01-05"
    frame = _frame([f"{day} {t}" for t in ends])
    labelled = label_intraday_bars(frame, source="eastmoney", code=code, interval="1H")
    zone = exchange_timezone(code)
    assert list(labelled.index) == [pd.Timestamp(f"{day} {t}", tz=zone) for t in opens]


@pytest.mark.parametrize(("day", "first_end"), [("2026-01-05", "22:35"), ("2026-07-06", "21:35")])
def test_eastmoney_beijing_labels_of_a_us_session_land_on_one_new_york_day(day, first_end):
    """Probed: 105.AAPL 5m ends run 22:35..05:00 Beijing in winter."""
    start = pd.Timestamp(f"{day} {first_end}")
    ends = pd.date_range(start, periods=78, freq="5min")
    frame = _frame(ends)
    labelled = label_intraday_bars(
        frame, source="eastmoney", code="AAPL.US", interval="5m", start_date=day, end_date=day,
    )
    assert len(labelled) == 78
    assert labelled.index[0] == pd.Timestamp(f"{day} 09:30", tz=NEW_YORK)
    assert labelled.index[-1] == pd.Timestamp(f"{day} 15:55", tz=NEW_YORK)


def test_an_offset_bearing_label_keeps_its_instant():
    instants = pd.date_range("2026-01-05 14:30", periods=3, freq="5min", tz="UTC")
    labelled = label_intraday_bars(_frame(instants), source="yahoo", code="AAPL.US", interval="5m")
    assert labelled.index.equals(pd.DatetimeIndex(instants.tz_convert(NEW_YORK), name="trade_date"))


def test_a_date_window_is_the_exchanges_local_days():
    instants = pd.date_range("2026-01-04 23:00", "2026-01-06 01:00", freq="1h", tz="UTC")
    labelled = label_intraday_bars(
        _frame(instants), source="okx", code="BTC-USDT", interval="1H",
        start_date="2026-01-05", end_date="2026-01-05",
    )
    assert labelled.index[0] == pd.Timestamp("2026-01-05 00:00", tz="UTC")
    assert labelled.index[-1] == pd.Timestamp("2026-01-05 23:00", tz="UTC")


@pytest.mark.parametrize(
    ("source", "code", "native", "interval", "expected"),
    [
        # Tushare stk_mins (probed in paper_trade/data_5m.py T1): Beijing bar ends.
        ("tushare", "600519.SH", "2026-01-05 09:35", "5m", pd.Timestamp("2026-01-05 09:30", tz=SHANGHAI)),
        # Futu: exchange wall time, bar end (from docs).
        ("futu", "00700.HK", "2026-01-05 09:31", "1m", pd.Timestamp("2026-01-05 09:30", tz="Asia/Hong_Kong")),
        ("futu", "AAPL.US", "2026-01-05 09:31", "1m", pd.Timestamp("2026-01-05 09:30", tz=NEW_YORK)),
        # UTC bar opens.
        ("longbridge", "AAPL.US", "2026-01-05 14:30", "5m", pd.Timestamp("2026-01-05 09:30", tz=NEW_YORK)),
        ("okx", "BTC-USDT", "2026-01-05 13:10", "5m", pd.Timestamp("2026-01-05 13:10", tz="UTC")),
        ("binance", "BTC-USDT", "2026-01-05 13:10", "5m", pd.Timestamp("2026-01-05 13:10", tz="UTC")),
        ("ccxt", "ETH-USDT", "2026-01-05 13:10", "5m", pd.Timestamp("2026-01-05 13:10", tz="UTC")),
        ("nobitex", "BTCIRT", "2026-01-05 13:10", "5m", pd.Timestamp("2026-01-05 13:10", tz="UTC")),
        ("wallex", "BTCTMN", "2026-01-05 13:10", "5m", pd.Timestamp("2026-01-05 13:10", tz="UTC")),
        ("mt5", "EURUSD", "2026-01-05 13:10", "5m", pd.Timestamp("2026-01-05 13:10", tz="UTC")),
        ("local", "AAPL.US", "2026-01-05 14:30", "5m", pd.Timestamp("2026-01-05 09:30", tz=NEW_YORK)),
        # Shoonya strings are IST wall time; epochs are converted before.
        ("india_broker", "RELIANCE.NS", "2026-01-05 09:15", "5m", pd.Timestamp("2026-01-05 09:15", tz="Asia/Kolkata")),
        # BaoStock history rows (history_source.py): Beijing bar ends.
        ("baostock", "600519.SH", "2026-01-05 09:35", "5m", pd.Timestamp("2026-01-05 09:30", tz=SHANGHAI)),
    ],
)
def test_each_declared_source_clock(source, code, native, interval, expected):
    frame = _frame([native])
    labelled = label_intraday_bars(frame, source=source, code=code, interval=interval)
    assert labelled.index[0] == expected
    assert str(labelled.index.tz) == str(expected.tz)
    assert labelled.attrs["timestamp_basis"] == "bar_open"


# --- loaders end to end -----------------------------------------------------


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(base, "loader_cache_enabled", lambda: False)
    kline: dict[str, list[dict]] = {}
    chart: dict[str, pd.DataFrame] = {}
    secids = {"AAPL.US": "105.AAPL"}

    def fetch_kline(secid, *, klt, fqt=1, beg="0", end="20500101"):
        return list(kline.get(secid, []))

    def resolve(symbol):
        # A US ticker resolves through Eastmoney's search; the rest are pure.
        return secids.get(symbol) or _ORIGINAL_RESOLVE(symbol)

    def get_chart(code, *, interval, period1, period2, **_):
        frame = chart.get(code)
        if frame is None:
            return [], None
        rows = [
            {"trade_date": int(ts.timestamp()), **{k: float(v) for k, v in row.items()}}
            for ts, row in frame.iterrows()
        ]
        return rows, "CNY" if code.endswith(".SH") else "USD"

    monkeypatch.setattr(eastmoney_client, "fetch_kline", fetch_kline)
    monkeypatch.setattr(eastmoney_client, "resolve_secid", resolve)
    monkeypatch.setattr(yahoo_loader.yahoo_client, "get_chart", get_chart)
    return kline, chart


_ORIGINAL_RESOLVE = eastmoney_client.resolve_secid


def _kline_rows(ends, closes) -> list[dict]:
    return [
        {"trade_date": ts.strftime("%Y-%m-%d %H:%M"), "open": c, "high": c + 0.5, "low": c - 0.5,
         "close": c, "volume": 1_000.0}
        for ts, c in zip(ends, closes)
    ]


def test_eastmoney_a_share_minutes_arrive_as_shanghai_bar_opens(offline):
    kline, _ = offline
    opens, ends = _a_share_session("2026-01-05", 1)
    kline["1.600519"] = _kline_rows(ends, np.arange(len(ends)) + 100.0)

    frame = EastmoneyLoader().fetch(["600519.SH"], "2026-01-05", "2026-01-05", interval="1m")["600519.SH"]

    assert str(frame.index.tz) == SHANGHAI
    assert frame.index.equals(pd.DatetimeIndex(opens, name="trade_date"))
    assert frame.attrs["timestamp_basis"] == "bar_open"


def test_yahoo_and_eastmoney_label_one_a_share_bar_with_one_instant(offline):
    """A-share 5m bars from both sources line up bar for bar."""
    kline, chart = offline
    opens, ends = _a_share_session("2026-01-05", 5)
    closes = np.linspace(100, 110, len(opens))
    kline["1.600519"] = _kline_rows(ends, closes)
    chart["600519.SH"] = _frame(opens.tz_convert("UTC"), closes)

    from_em = EastmoneyLoader().fetch(["600519.SH"], "2026-01-05", "2026-01-05", interval="5m")["600519.SH"]
    from_yahoo = YahooLoader().fetch(["600519.SH"], "2026-01-05", "2026-01-05", interval="5m")["600519.SH"]

    assert from_em.index.equals(from_yahoo.index)
    assert str(from_yahoo.index.tz) == SHANGHAI
    np.testing.assert_allclose(from_em["close"].to_numpy(), from_yahoo["close"].to_numpy())


def test_eastmoney_us_minutes_cross_beijing_midnight_into_one_new_york_day(offline):
    kline, _ = offline
    ends = pd.date_range("2026-01-05 22:35", periods=78, freq="5min")
    kline["105.AAPL"] = _kline_rows(ends, np.arange(78) + 100.0)

    frame = EastmoneyLoader().fetch(["AAPL.US"], "2026-01-05", "2026-01-05", interval="5m")["AAPL.US"]

    assert frame.index[0] == pd.Timestamp("2026-01-05 09:30", tz=NEW_YORK)
    assert frame.index[-1] == pd.Timestamp("2026-01-05 15:55", tz=NEW_YORK)


def test_cache_round_trip_keeps_the_exchange_zone(offline, monkeypatch, tmp_path):
    kline, _ = offline
    monkeypatch.setattr(base, "loader_cache_enabled", lambda: True)
    monkeypatch.setattr(base, "loader_cache_root", lambda: tmp_path)
    opens, ends = _a_share_session("2025-03-03", 5)
    kline["1.600519"] = _kline_rows(ends, np.arange(len(ends)) + 100.0)

    cold = EastmoneyLoader().fetch(["600519.SH"], "2025-03-03", "2025-03-03", interval="5m")["600519.SH"]
    kline.clear()
    warm = EastmoneyLoader().fetch(["600519.SH"], "2025-03-03", "2025-03-03", interval="5m")["600519.SH"]

    assert list(tmp_path.rglob("*.parquet")), "exercise the real cache"
    pd.testing.assert_index_equal(warm.index, cold.index)
    assert str(warm.index.tz) == SHANGHAI
    assert warm.attrs["timezone"] == SHANGHAI
    assert warm.attrs["timestamp_basis"] == "bar_open"


def test_upper_date_and_explicit_midnight_do_not_share_a_cache_key():
    args = dict(source="yahoo", symbol="ABC.US", timeframe="1H", start_date="2026-01-05")
    assert base.make_loader_cache_key(**args, end_date="2026-01-05") != base.make_loader_cache_key(
        **args, end_date="2026-01-05 00:00:00"
    )
    native = _frame(pd.date_range("2026-01-05 14:30", periods=3, freq="5min", tz="UTC"))
    for end in ["2026-01-05", "2026-01-05T14:40:00+00:00"]:
        bars = label_intraday_bars(
            native, source="yahoo", code="ABC.US", interval="5m",
            start_date="2026-01-05 09:35", end_date=end,
        )
        assert list(bars.index) == list(native.index[1:].tz_convert(NEW_YORK))


def test_provider_zone_is_used_for_an_unknown_exchange(monkeypatch):
    stamp = pd.Timestamp("2026-01-05 14:30", tz="UTC")
    payload = {"chart": {"result": [{
        "meta": {"symbol": "^UNLISTED", "exchangeTimezoneName": "America/Toronto"},
        "timestamp": [int(stamp.timestamp())],
        "indicators": {"quote": [{"open": [2], "high": [4], "low": [1], "close": [3], "volume": [10]}]},
    }]}}
    monkeypatch.setattr(yahoo_loader.yahoo_client, "throttled_get_json", lambda *a, **kw: payload)
    loader = YahooLoader()
    bars = loader.fetch(["^UNLISTED"], "2026-01-05", "2026-01-05", interval="5m")["^UNLISTED"]
    assert bars.attrs["timezone"] == "America/Toronto"
    assert bars.index[0] == stamp
    del payload["chart"]["result"][0]["meta"]["exchangeTimezoneName"]
    assert loader.fetch(["^UNLISTED"], "2026-01-05", "2026-01-05", interval="5m") == {}
    assert loader.fetch_errors == {"^UNLISTED": "invalid_data"}


def test_chart_rows_carry_the_offset_for_intraday_and_dates_for_daily():
    from src.ui_services import _flatten_data_map, build_trade_markers, chart_time

    assert chart_time("2026-01-05T09:30:00+08:00") == "2026-01-05T09:30:00+08:00"
    assert chart_time(pd.Timestamp("2026-01-05 09:30", tz=SHANGHAI)) == "2026-01-05T09:30:00+08:00"
    assert chart_time("2026-01-05") == "2026-01-05"
    assert chart_time("2026-01-05 09:30:00") == "2026-01-05"  # a legacy naive label stays a date
    assert chart_time(None) is None

    intraday = _frame(pd.date_range("2026-01-04 14:55", periods=2, freq="5min", tz=SHANGHAI).append(
        pd.date_range("2026-01-05 09:30", periods=2, freq="5min", tz=SHANGHAI)))
    daily = _frame(pd.date_range("2026-01-02", periods=3, freq="B"))
    rows = _flatten_data_map({"600519.SH": intraday, "AAPL.US": daily}, "2026-01-05")
    by_code = {}
    for row in rows:
        by_code.setdefault(row["code"], []).append(row["time"])
    assert by_code["600519.SH"] == ["2026-01-05T09:30:00+08:00", "2026-01-05T09:35:00+08:00"]
    assert by_code["AAPL.US"] == ["2026-01-05", "2026-01-06"]

    markers = build_trade_markers([
        {"code": "600519.SH", "side": "buy", "timestamp": "2026-01-05T09:45:00+08:00", "price": 1, "qty": 1},
        {"code": "AAPL.US", "side": "sell", "timestamp": "2026-01-05", "price": 1, "qty": 1},
    ])
    assert [marker["time"] for marker in markers] == ["2026-01-05T09:45:00+08:00", "2026-01-05"]
    # A composite run records trades on its UTC union; the marker takes the
    # label of the symbol's own bar at that instant.
    union = build_trade_markers(
        [{"code": "600519.SH", "side": "buy", "timestamp": "2026-01-05T01:35:00+00:00", "price": 1, "qty": 1}],
        price_rows=rows,
    )
    assert union[0]["time"] == "2026-01-05T09:35:00+08:00"


def test_persisted_chart_and_markers_align_by_symbol_and_instant(tmp_path):
    from src.ui_services import build_run_analysis

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "ohlcv_600519.SH.csv").write_text(
        "trade_date,open,high,low,close,volume\n"
        "2026-01-05 09:30:00+08:00,1,2,1,2,100\n"
        "2026-01-05 09:35:00+08:00,2,3,2,3,100\n"
    )
    (artifacts / "trades.csv").write_text(
        "timestamp,code,side,price,qty\n2026-01-05T01:35:00Z,600519.SH,buy,2,100\n"
    )
    view = build_run_analysis(tmp_path)
    bars = view["price_series"]["600519.SH"]
    assert [b["time"] for b in bars] == ["2026-01-05T09:30:00+08:00", "2026-01-05T09:35:00+08:00"]
    assert view["indicator_series"]["600519.SH"]["ma5"][1]["time"] == bars[1]["time"]
    assert view["trade_markers"][0]["time"] == bars[1]["time"]
    assert view["trade_markers"][0]["timestamp"] == "2026-01-05T01:35:00Z"


@pytest.mark.parametrize("source", ["futu", "longbridge"])
def test_hk_short_codes_and_invalid_market_are_isolated(monkeypatch, source):
    from types import SimpleNamespace
    import sys

    codes = ["700.HK", "UNKNOWN.OTH", "5.HK", "11.hk"]
    day = "2026-01-05"
    opening = pd.Timestamp(f"{day} 09:30", tz="Asia/Hong_Kong")
    values = dict(open=10.0, high=12.0, low=9.0, close=11.0, volume=100)
    monkeypatch.setattr(base, "loader_cache_enabled", lambda: False)
    if source == "futu":
        from backtest.loaders.futu import FutuLoader

        ctx = SimpleNamespace(
            request_history_kline=lambda *a, **kw: (
                0, pd.DataFrame([dict(time_key=f"{day} 09:35", **values)]), None
            ),
            close=lambda: None,
        )
        monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
            RET_OK=0, KLType=SimpleNamespace(K_5M="5m"), OpenQuoteContext=lambda **kw: ctx,
        ))
        loader = FutuLoader()
    else:
        from backtest.loaders import longbridge

        ctx = SimpleNamespace(history_candlesticks_by_date=lambda *a, **kw: [
            SimpleNamespace(timestamp=opening.tz_convert("UTC"), **values)
        ])
        monkeypatch.setattr(longbridge, "_require_longbridge", lambda: SimpleNamespace(
            Config=lambda *args: args, QuoteContext=lambda cfg: ctx,
            Period=SimpleNamespace(Min_5="5m"), AdjustType=SimpleNamespace(NoAdjust="raw"),
        ))
        loader = object.__new__(longbridge.LongbridgeLoader)
        loader._app_key = loader._app_secret = loader._access_token = "test"

    bars = loader.fetch(codes, day, day, interval="5m")
    assert list(bars) == ["700.HK", "5.HK", "11.hk"]
    assert loader.fetch_errors == {"UNKNOWN.OTH": "invalid_data"}
    for frame in bars.values():
        assert str(frame.index.tz) == "Asia/Hong_Kong"
        assert frame.index[0] == opening


@pytest.mark.parametrize(("source", "codes"), [
    ("mt5_loader", ["EUR/USD", "EURUSDm", "XAUUSDm"]),
    ("ccxt_loader", ["ETH-USDT", "ETH-BTC", "SOL-BTC"]),
    ("okx", ["ETH-USDT", "ETH-BTC", "SOL-BTC"]),
])
def test_native_utc_feeds_keep_cross_pairs_and_broker_suffixes(monkeypatch, source, codes):
    from importlib import import_module

    module = import_module(f"backtest.loaders.{source}")
    native = _frame(["2026-01-05 01:30"])
    monkeypatch.setattr(module, "cached_loader_fetch", lambda **kw: native.copy())
    if source == "okx":
        monkeypatch.setattr(module, "_okx_session", lambda: None)
    bars = module.DataLoader().fetch(codes, "2026-01-05", "2026-01-05", interval="5m")
    assert list(bars) == codes
    for frame in bars.values():
        assert str(frame.index.tz) == frame.attrs["timezone"] == "UTC"
        assert frame.index[0] == pd.Timestamp("2026-01-05 01:30", tz="UTC")
