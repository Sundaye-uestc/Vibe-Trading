"""HiThink REST boundary, connection check, and research tool contracts."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
import requests

import api_server
from backtest.loaders import hithink_client as client
from src.tools.ashare_disclosures_tool import AShareAnnouncementsTool
from src.tools.ashare_quote_tool import AShareQuoteTool
from src.tools.stock_news_tool import StockNewsTool

CODE = "300033.SZ"
CHECK = "/settings/data-sources/hithink/test"
CURSOR = "1.792685248233885E9"


def response(code=0, data=None, http=200):
    return SimpleNamespace(status_code=http, json=lambda: {"code": code, "data": data, "message": "sensitive upstream text"})


def quote(code=CODE, price=12.34):
    return {"item": [{"thscode": code, "last_price": price, "open_price": 12.0, "turnover": None,
                      "volume": 15903}], "timestamp": 1784275991000}


@pytest.fixture
def transport(monkeypatch):
    read = Mock()
    monkeypatch.setattr(client, "throttled_get", read)
    monkeypatch.setattr(client, "_configured_key", lambda: "mock-key")
    monkeypatch.setattr(client, "time", SimpleNamespace(sleep=lambda _: None))
    return read


def test_snapshot_correct_identity_time_units_and_header_only_auth(transport):
    transport.return_value = response(data=quote())
    out = json.loads(AShareQuoteTool().execute(code=CODE, source="hithink"))
    assert out["ok"] and out["source"] == "hithink"
    assert out["data"]["code"] == CODE and out["data"]["last_price"] == 12.34
    assert out["data"]["as_of"].endswith("+08:00")
    assert out["data"]["volume"] == 15903 and out["data"]["volume_unit"] == "shares"
    assert out["data"]["turnover"] is None
    args, kwargs = transport.call_args
    assert args == ("https://fuyao.aicubes.cn/api/a-share/prices/snapshot",)
    assert kwargs["params"] == {"thscodes": CODE} and not kwargs["allow_redirects"]
    assert kwargs["headers"]["X-api-key"] == "mock-key"


@pytest.mark.parametrize(("error", "http", "expected", "calls"), [
    (2003, 200, "invalid_key", 1), (2004, 200, "forbidden", 1),
    (3002, 200, "no_data", 1), (1002, 200, "invalid_request", 1),
    (4001, 200, "rate_limited", 2), (5001, 200, "unavailable", 2),
    (0, 429, "rate_limited", 2), (0, 302, "unavailable", 1),
    (0, 403, "forbidden", 1), (False, 200, "unavailable", 1),
])
def test_error_payloads_are_failures_even_with_data(transport, error, http, expected, calls):
    transport.return_value = response(error, quote(), http)
    result = AShareQuoteTool().execute(code=CODE, source="hithink")
    assert "mock-key" not in result and "sensitive upstream text" not in result
    assert not json.loads(result)["ok"] and json.loads(result)["error_code"] == expected
    assert transport.call_count == calls


def test_network_errors_cannot_echo_headers(transport):
    transport.side_effect = requests.ConnectionError("X-api-key: mock-key")
    actual = AShareQuoteTool().execute(code=CODE, source="hithink")
    assert "mock-key" not in actual
    assert json.loads(actual)["error_code"] == "unavailable"


@pytest.mark.parametrize("bad", ["300033.SH", "600519.SZ", "000001.SH", "AAPL.US", "512000.SH", "600519.SH&foo=1"])
def test_invalid_stock_never_sends_credentials(transport, bad):
    with pytest.raises(ValueError):
        client.stock_code(bad)
    with pytest.raises(client.HithinkError):
        client.get_data("https://example.org/unsafe", {})
    transport.assert_not_called()


@pytest.mark.parametrize("body", [None, {}, quote("600519.SH"), quote(price=None), quote(price=False), quote(price=0)])
def test_empty_and_mismatched_snapshots_never_become_quotes(transport, body):
    transport.return_value = response(data=body)
    assert not json.loads(AShareQuoteTool().execute(code=CODE, source="hithink"))["ok"]


def test_settings_probe_is_readonly_and_honors_proposed_key(transport, tmp_path, monkeypatch):
    monkeypatch.setattr(api_server, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(api_server, "_API_KEY", "")
    web = TestClient(api_server.app, client=("127.0.0.1", 50000))
    transport.side_effect = [response(2003), response(data=quote("600519.SH")), response(data=quote())]
    assert web.post(CHECK, json={"hithink_api_key": "proposed"}).json() == {"ok": False, "error_code": "invalid_key"}
    assert web.post(CHECK, json={}).json() == {"ok": True}
    assert not web.post(CHECK, json={}).json()["ok"]
    assert [call.kwargs["headers"]["X-api-key"] for call in transport.call_args_list] == [
        "proposed", "mock-key", "mock-key",
    ]
    assert not (tmp_path / ".env").exists()
    assert web.post(CHECK, json={}, headers={"Origin": "https://unrelated.example"}).status_code == 403
    assert transport.call_count == 3


def test_announcements_bind_details_to_the_matching_listing_and_page(transport):
    announcement = {"seq": "09001", "title": "年度报告", "date": "2026-04-01",
                    "pc_url": "https://news.10jqka.com.cn/field/sn/20260401/09001.shtml"}
    listing = response(data={"items": [announcement], "next_ctime": CURSOR})
    detail = response(data={"seq": "09001", "summary": {"items": [{"title": "业绩", "content": "收入上升"}]}})
    transport.side_effect = [listing, listing, detail, listing, listing, response(data={"seq": "unrelated"})]
    tool = AShareAnnouncementsTool()
    page = json.loads(tool.execute(code=CODE))
    assert page["source"] == "hithink" and page["data"]["next_ctime"] == CURSOR
    result = json.loads(tool.execute(code=CODE, ctime=CURSOR, seq="09001"))
    assert result["ok"] and result["data"]["summary"]["items"][0]["content"] == "收入上升"
    assert result["data"]["announcement"]["url"] == announcement["pc_url"]
    assert transport.call_args_list[1].kwargs["params"]["ctime"] == CURSOR
    assert transport.call_args_list[2].kwargs["params"] == {"seq": "09001"}
    assert not json.loads(tool.execute(code=CODE, seq="other"))["ok"]
    assert not json.loads(tool.execute(code=CODE, seq="09001"))["ok"]
    assert transport.call_count == 6


def test_automatic_fallback_and_explicit_cursor_errors(transport, monkeypatch):
    from src.tools.cninfo_announcements_tool import CninfoAnnouncementsTool
    transport.return_value = response(2004)
    monkeypatch.setattr(CninfoAnnouncementsTool, "execute", lambda *a, **kw: json.dumps(
        {"source": "cninfo", "data": {"code": kw["code"], "announcements": []}, "ok": True}))
    notices = AShareAnnouncementsTool()
    result = json.loads(notices.execute(code=CODE))
    assert result["source"] == "cninfo" and result["data"]["code"] == CODE
    assert result["fallback"]["reason"] == "forbidden"
    for extra in ({"source": "hithink"}, {"ctime": CURSOR}, {"seq": "09001"}):
        assert json.loads(notices.execute(code=CODE, **extra))["error_code"] == "forbidden"


def test_news_preserves_cursor_nulls_and_publication_time(transport):
    story = {"id": "1_001", "title": "分时新闻", "summary": None,
             "publish_time_ms": 1796429352000, "jump_url": "https://news.10jqka.com.cn/1.shtml"}
    transport.return_value = response(data={"items": [story, story], "offset": CURSOR, "has_more": True})
    tool = StockNewsTool()
    result = json.loads(tool.execute(code=CODE))
    assert result["source"] == "hithink" and result["data"]["next_offset"] == CURSOR
    [item] = result["data"]["articles"]
    assert item["snippet"] is None and item["published"].startswith("2026-12-05")
    assert item["url"] == story["jump_url"]
    transport.return_value = response(2003)
    assert not json.loads(tool.execute(code=CODE, offset=CURSOR))["ok"]
    assert transport.call_args.kwargs["params"]["offset"] == CURSOR
    assert not json.loads(tool.execute(code="AAPL.US", source="hithink"))["ok"]
    assert transport.call_count == 2


def test_no_key_never_calls_hithink_or_disables_auto_news(transport, monkeypatch):
    monkeypatch.setattr(client, "_configured_key", lambda: "")
    monkeypatch.setattr("src.tools.stock_news_tool._fetch_eastmoney_news", lambda *_: [{"title": "headline"}])
    assert json.loads(StockNewsTool().execute(code=CODE))["source"] == "eastmoney"
    for tool in (AShareQuoteTool(), AShareAnnouncementsTool(), StockNewsTool()):
        assert json.loads(tool.execute(code=CODE, source="hithink"))["error_code"] == "missing_key"
    transport.assert_not_called()


def test_mcp_tools_keep_source_selection_and_opaque_ids(monkeypatch):
    import mcp_server
    registry = Mock()
    monkeypatch.setattr(mcp_server, "_get_registry", lambda: registry)
    for name, params in [
        ("get_ashare_quote", {"code": CODE}), ("get_stock_news", {"code": CODE, "offset": CURSOR}),
        ("get_ashare_announcements", {"code": CODE, "ctime": CURSOR, "seq": "09001"}),
        ("get_financial_statements", {"code": CODE, "period": "quarter"}),
    ]:
        tool = getattr(mcp_server, name)
        getattr(tool, "fn", tool)(source="hithink", **params)
        assert registry.execute.call_args.args[0] == name
        forwarded = registry.execute.call_args.args[1]
        assert forwarded["source"] == "hithink"
        assert all(forwarded[key] == value for key, value in params.items())
