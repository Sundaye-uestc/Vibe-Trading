"""FRED REST and keyless CSV contracts."""

from __future__ import annotations

import json
from typing import Any, Dict
from unittest.mock import Mock

import pytest

from src.tools import fred_macro_tool
from src.tools.fred_macro_tool import FredMacroTool


def _response(text):
    return Mock(text=text)


@pytest.fixture(autouse=True)
def _public_series_page(monkeypatch):
    def get(url, **_):
        assert url.startswith("https://fred.stlouisfed.org/series/")
        return _response(f'<meta property="og:url" content="{url}">'
                         '<meta property="og:title" content="Example series">'
                         '<span class="series-meta-value-units">Percent</span>'
                         '<span class="series-meta-value-frequency">Daily</span>')
    monkeypatch.setattr(fred_macro_tool, "throttled_get", get)


def _ok_payload() -> Dict[str, Any]:
    """Three ascending observations with one FRED missing-value gap (".")."""
    return {
        "observations": [
            {"date": "2024-01-01", "value": "100.0"},
            {"date": "2024-02-01", "value": "."},
            {"date": "2024-03-01", "value": "101.5"},
        ]
    }


# ---------------------------------------------------------------------------
# Availability / auth gating
# ---------------------------------------------------------------------------


class TestAvailability:
    """The tool stays registered for both public and keyed transports."""

    def test_available_without_key(self, monkeypatch):
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        assert FredMacroTool.check_available() is True

    def test_available_with_key(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")
        assert FredMacroTool.check_available() is True

    def test_metadata(self):
        assert FredMacroTool.name == "get_macro_series"
        assert FredMacroTool().is_readonly is True


# ---------------------------------------------------------------------------
# execute — success envelope
# ---------------------------------------------------------------------------


class TestExecuteSuccess:
    """execute parses observations into the success envelope."""

    def test_success_envelope(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")
        captured: Dict[str, Any] = {}

        def fake_get_json(url, **kwargs):
            captured["url"] = url
            captured["params"] = kwargs.get("params")
            captured["host_key"] = kwargs.get("host_key")
            return _ok_payload()

        monkeypatch.setattr(fred_macro_tool, "throttled_get_json", fake_get_json)

        raw = FredMacroTool().execute(
            series_id="cpiaucsl",
            start_date="2024-01-01",
            end_date="2024-03-31",
        )
        out = json.loads(raw)

        assert out["ok"] is True
        assert out["market"] == "US"
        assert out["source"] == "fred"
        data = out["data"]
        assert data["series_id"] == "CPIAUCSL"  # upper-cased
        assert data["count"] == 3
        obs = data["observations"]
        assert obs[0] == {"date": "2024-01-01", "value": 100.0}
        assert obs[1] == {"date": "2024-02-01", "value": None}  # "." gap -> None
        assert obs[2] == {"date": "2024-03-01", "value": 101.5}

        # Request was routed through the throttled fred host bucket with auth +
        # date window params.
        assert captured["url"] == fred_macro_tool._OBSERVATIONS_URL
        assert captured["host_key"] == "fred"
        assert captured["params"]["series_id"] == "CPIAUCSL"
        assert captured["params"]["api_key"] == "tok_123"
        assert captured["params"]["file_type"] == "json"
        assert captured["params"]["observation_start"] == "2024-01-01"
        assert captured["params"]["observation_end"] == "2024-03-31"

    def test_limit_keeps_most_recent(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")
        monkeypatch.setattr(
            fred_macro_tool, "throttled_get_json", lambda url, **kw: _ok_payload()
        )

        out = json.loads(FredMacroTool().execute(series_id="UNRATE", limit=1))
        assert out["data"]["count"] == 1
        assert out["data"]["observations"][0]["date"] == "2024-03-01"

    def test_latest_holiday_gap_does_not_hide_previous_measured_value(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "test")
        observations = {"observations": [
            {"date": "2024-01-04", "value": "12.5"},
            {"date": "2024-01-05", "value": "."},
        ]}
        monkeypatch.setattr(fred_macro_tool, "throttled_get_json", lambda *a, **k: observations)
        data = json.loads(FredMacroTool().execute(series_id="EXAMPLE", limit=1))["data"]
        assert data["observations"] == [{"date": "2024-01-04", "value": 12.5}]
        assert data["latest_missing_date"] == "2024-01-05"
        assert not json.loads(FredMacroTool().execute(series_id="EXAMPLE", start_date="2024-01-05"))["ok"]

    def test_omitted_dates_send_no_window_params(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")
        captured: Dict[str, Any] = {}

        def fake_get_json(url, **kwargs):
            captured["params"] = kwargs.get("params")
            return _ok_payload()

        monkeypatch.setattr(fred_macro_tool, "throttled_get_json", fake_get_json)
        FredMacroTool().execute(series_id="DGS10")
        assert "observation_start" not in captured["params"]
        assert "observation_end" not in captured["params"]


# ---------------------------------------------------------------------------
# execute — error envelopes
# ---------------------------------------------------------------------------


class TestExecuteErrors:
    """execute returns a failure envelope and never raises."""

    def test_keyless_csv_validates_identity(self, monkeypatch):
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        monkeypatch.setattr(fred_macro_tool, "throttled_get", lambda *_, **kw: _response("DATE,UNRATE\n2024-01-01,3.0"))
        out = json.loads(FredMacroTool().execute(series_id="CPIAUCSL"))
        assert not out["ok"] and "CPIAUCSL" in out["error"]

    def test_keyless_csv_and_metadata(self, monkeypatch):
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        metadata_get = fred_macro_tool.throttled_get
        def get(url, **options):
            if url == fred_macro_tool._CSV_URL:
                assert options["params"] == {"id": "CPIAUCSL", "cosd": "2024-01-01", "coed": "2024-03-31"}
                return _response("observation_date,CPIAUCSL\n2024-01-01,100\n2024-02-01,NaN\n2024-03-01,101.5\n2024-04-01,150")
            return metadata_get(url, **options)
        monkeypatch.setattr(fred_macro_tool, "throttled_get", get)
        out = json.loads(FredMacroTool().execute(series_id="cpiaucsl", start_date="2024-01-01", end_date="2024-03-31", limit=2))
        assert out["ok"] and out["source_url"].endswith("/series/CPIAUCSL")
        assert out["data"]["unit"] == "Percent" and out["data"]["frequency"] == "Daily"
        assert out["data"]["observations"] == [{"date": "2024-02-01", "value": None}, {"date": "2024-03-01", "value": 101.5}]

    def test_keyless_small_window_keeps_actual_date_and_respects_inclusive_bounds(self, monkeypatch):
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        metadata_get = fred_macro_tool.throttled_get
        def get(url, **opts):
            if url == fred_macro_tool._CSV_URL:
                return _response("observation_date,CPIAUCSL\n2024-01-04,13\n2024-01-05,.\n2024-01-08,20")
            return metadata_get(url, **opts)
        monkeypatch.setattr(fred_macro_tool, "throttled_get", get)
        tool = FredMacroTool()
        result = json.loads(tool.execute(series_id="CPIAUCSL", limit=1, end_date="2024-01-05"))
        assert result["data"]["observations"] == [{"date": "2024-01-04", "value": 13.0}]
        assert result["data"]["latest_missing_date"] == "2024-01-05"
        # Both outside observations are excluded, even if an upstream cache
        # includes them despite the requested window.
        gap_only = json.loads(tool.execute(series_id="CPIAUCSL", start_date="2024-01-05", end_date="2024-01-05"))
        assert not gap_only["ok"] and "data" not in gap_only

    @pytest.mark.parametrize("status", [400, 401, 403])
    def test_rejected_key_falls_back_to_same_public_series_and_window(self, monkeypatch, status):
        from requests import HTTPError, Response
        monkeypatch.setenv("FRED_API_KEY", "unusable-key")
        def reject(*_, **kwargs):
            response = Response()
            response.status_code = status
            raise HTTPError("api_key=unusable-key", response=response)
        metadata_get = fred_macro_tool.throttled_get
        calls = []
        def get(url, **options):
            if url != fred_macro_tool._CSV_URL:
                return metadata_get(url, **options)
            calls.append(options["params"])
            return _response("DATE,UNRATE\n2024-01-01,3.0")
        monkeypatch.setattr(fred_macro_tool, "throttled_get_json", reject)
        monkeypatch.setattr(fred_macro_tool, "throttled_get", get)
        raw = FredMacroTool().execute(series_id="unrate", start_date="2024-01-01", end_date="2024-01-31")
        assert "unusable-key" not in raw
        out = json.loads(raw)
        assert out["ok"] and out["fallback_from"] == f"rest_http_{status}" and out["transport"] == "graph_csv"
        assert calls == [{"id": "UNRATE", "cosd": "2024-01-01", "coed": "2024-01-31"}]
        assert out["data"]["observations"] == [{"date": "2024-01-01", "value": 3.0}]

    def test_misdirected_metadata_cannot_assign_another_series_units(self, monkeypatch):
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        def get(url, **_):
            if url == fred_macro_tool._CSV_URL:
                return _response("DATE,UNRATE\n2024-01-01,3.0")
            return _response('<meta property="og:url" content="https://fred.stlouisfed.org/series/OTHER">'
                             '<span class="series-meta-value-units">Dollars</span>')
        monkeypatch.setattr(fred_macro_tool, "throttled_get", get)
        out = json.loads(FredMacroTool().execute(series_id="UNRATE"))
        assert out["ok"] and out["data"]["observations"][0]["value"] == 3
        assert out["data"]["unit"] is None and out["data"]["title"] is None

    def test_invalid_window_does_not_broaden_query(self):
        assert not json.loads(FredMacroTool().execute(series_id="CPIAUCSL", start_date="tomorrow"))["ok"]

    def test_missing_series_id(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")
        out = json.loads(FredMacroTool().execute(series_id="   "))
        assert out["ok"] is False
        assert "series_id" in out["error"]

    def test_request_failure_becomes_error_envelope(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")

        def boom(url, **kwargs):
            from requests import HTTPError, Response
            response = Response()
            response.status_code = 429
            raise HTTPError("429 rate limited: /observations?api_key=tok_123", response=response)

        monkeypatch.setattr(fred_macro_tool, "throttled_get_json", boom)
        out = json.loads(FredMacroTool().execute(series_id="CPIAUCSL"))
        assert out["ok"] is False
        assert "fred observations request failed" in out["error"]
        assert "429" in out["error"]
        assert "tok_123" not in out["error"]

    def test_empty_observations_becomes_error_envelope(self, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "tok_123")
        monkeypatch.setattr(
            fred_macro_tool, "throttled_get_json", lambda url, **kw: {"observations": []}
        )
        out = json.loads(FredMacroTool().execute(series_id="CPIAUCSL"))
        assert out["ok"] is False
        assert "no observations found" in out["error"]


# ---------------------------------------------------------------------------
# Pure-helper parsing tolerance
# ---------------------------------------------------------------------------


class TestParsing:
    """_parse_observations tolerates malformed bodies."""

    def test_non_dict_payload(self):
        assert fred_macro_tool._parse_observations(None) == []
        assert fred_macro_tool._parse_observations("error") == []

    def test_missing_observations_array(self):
        assert fred_macro_tool._parse_observations({"foo": 1}) == []

    def test_row_without_date_dropped(self):
        payload = {"observations": [{"value": "1.0"}, {"date": "2024-01-01", "value": "2.0"}]}
        rows = fred_macro_tool._parse_observations(payload)
        assert rows == [{"date": "2024-01-01", "value": 2.0}]
