from datetime import date
import json

from bs4 import BeautifulSoup
import pytest

from src.swarm.presets import load_preset
from src.tools import public_series_tool as public


def page(html):
    return BeautifulSoup("<main>" + html + "</main>", "html.parser")


@pytest.mark.parametrize(("key", "headline", "body", "expected"), [
    ("WGC_CENTRAL_BANK_NET_PURCHASES", "Central Bank Gold Statistics: September 2025",
     "Central banks continued to accumulate gold in September, reporting 61t of net purchases.", 61),
    ("WGC_CENTRAL_BANK_NET_PURCHASES", "Central Bank Gold Statistics: September 2025",
     "Central banks recorded 8 tonnes of net sales in September.", -8),
    ("WGC_GOLD_ETF_NET_FLOWS", "Gold ETF Flows: September 2025",
     "Global physically-backed gold ETFs attracted US$2.7bn in September.", 2.7e9),
    ("WGC_GOLD_ETF_NET_FLOWS", "Gold ETF Flows: September 2025",
     "Global gold ETFs posted net outflows of US$12mn during September.", -12e6),
])
def test_dated_observation_from_published_monthly_release(monkeypatch, key, headline, body, expected):
    etf = key.endswith("FLOWS")
    path = ("/goldhub/research/gold-etfs-holdings-and-flows/2025/11" if etf else
            "/goldhub/gold-focus/2025/11/central-bank-gold-statistics-september-2025")
    index = page(f'<a href="{path.replace("/11", "/09")}">Old</a><a href="{path}">Newest</a>')
    release = page(f"<h1>{headline}</h1><p>4 November, 2025</p><p>{body}</p>")
    monkeypatch.setattr(public, "_page", lambda url: release if url.endswith(path) else index)
    result = json.loads(public.PublicSeriesTool().execute(series_id=key))
    assert result["ok"] and result["source_url"].endswith(path)
    assert result["data"]["observations"] == [{"date": "2025-09-30", "value": expected}]
    assert result["data"]["published_at"] == "2025-11-04"


@pytest.mark.parametrize(("key", "body"), [
    ("WGC_GOLD_ETF_NET_FLOWS", "Global gold ETFs held US$72bn in September."),
    ("WGC_GOLD_ETF_NET_FLOWS", "Global gold ETFs added US$5bn in July, before selling in September."),
    ("WGC_GOLD_ETF_NET_FLOWS", "Global gold ETFs attracted US$9bn in September 2024."),
    ("WGC_GOLD_ETF_NET_FLOWS", "Global gold ETFs added US$9bn in September last year."),
    ("WGC_GOLD_ETF_NET_FLOWS", "European gold ETFs attracted US$42bn in September."),
    ("WGC_CENTRAL_BANK_NET_PURCHASES", "Central banks cut purchases in September, with one bank reporting 9t of net purchases."),
    ("WGC_CENTRAL_BANK_NET_PURCHASES", "Central banks reported 3t of net purchases year to date as of September."),
])
def test_aum_other_periods_and_subgroups_cannot_supply_global_flow(key, body):
    with pytest.raises(ValueError):
        public._value(page(f"<p>{body}</p>"), public._CATALOG[key], date(2025, 9, 30))


def test_committee_has_public_sources_and_chair_sees_all_roles():
    preset = load_preset("investment_committee")
    for member in preset["agents"]:
        assert {"get_market_data", "get_macro_series", "get_cot_positions", "get_public_series"} <= set(member["tools"])
    tasks = preset["tasks"]
    assert set(tasks[-1]["input_from"].values()) == {task["id"] for task in tasks[:-1]}
