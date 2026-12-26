"""Distinguish identifiers, dates and deal consideration from observed quotes."""

import json

import pytest

from src.agent.grounding import GroundingLedger


@pytest.fixture
def ledger(tmp_path):
    run = GroundingLedger(run_dir=tmp_path, user_message="分析 600123.SH 的收盘")
    run.ingest_tool_result(
        tool_name="get_market_data", arguments={"codes": ["600123.SH"]}, call_id="prices", success=True,
        result=json.dumps({
            "600123.SH": [
                {"trade_date": "2026-10-08", "close": 6.57},
                {"trade_date": "2026-11-04", "close": 5.09},
                {"trade_date": "2026-11-12", "close": 5.75},
                {"trade_date": "2026-12-10", "close": 5.43},
                {"trade_date": "2026-12-11", "close": 5.25},
            ],
            "_provenance": {"600123.SH": {"source": "tencent"}},
        }),
    )
    return run


@pytest.mark.parametrize(("text", "quotes"), [
    ("前一交易日 12-10 收 5.43，最新收盘 5.25 元", [5.43, 5.25]),
    ("11-04 公告后股价从 5.09 冲至 11-12 的 5.75", [5.09, 5.75]),
    ("股价从5.09到5.75（11-12）", [5.09, 5.75]),
    ("10-20 单日从 4.99 开盘跌至 4.50", [4.99, 4.50]),
    ("4.28 亿现金回笼未能推动股价突破 5.25 元", [5.25]),
    ("年化EPS 0.81 元对应股价 5.25 元", [5.25]),
    ("股价 5.25 元是每股收益 0.53 元的 10 倍", [5.25]),
    ("EPS of $0.53 with a closing price of $5.25", [5.25]),
    ("股票代码：600123 的价格 5.25 元", [5.25]),
    ("“星云转债”（123789）的价格未获取", []),
    ("转债（123789）的价格为 118.02 元", [118.02]),
    ("债券代码 123789，价格 118.02 元", [118.02]),
    ("price for security code: 123789 is 118.02", [118.02]),
])
def test_non_quote_tokens_keep_adjacent_real_prices(text, quotes):
    assert GroundingLedger._direct_price_values(text) == quotes
    assert len(GroundingLedger._masked_candidate_text(text)) == len(text)


@pytest.mark.parametrize("claim", [
    "11-04 公告后股价从 5.09 冲到 5.75(11-12)",
    "收盘从 2026-10-08 的 6.57 下移到 12-11 的 5.25",
    "4.28 亿现金回笼后股价仍未突破箱体",
    "星云转债（123789）的价格、转股价、溢价率未获取",
    "股票代码 600123 收盘 5.25 元",
    "年化EPS 0.81 元对应股价 5.25 元",
    "股价 5.25 元是每股收益 0.53 元的 10 倍",
])
def test_price_scope_keeps_real_observations(ledger, claim):
    result = ledger.validate_final_answer("600123.SH：数据来自腾讯，单位元。\n" + claim)
    assert result.valid, result.issues


@pytest.mark.parametrize("claim", [
    "11-04 公告后股价从 5.09 冲到 9999 元（11-12）",
    "4.28 亿现金回笼后股价至 9999 元",
    "成交价（123789）", "股票价格（123789）", "000123 转债价格 123789 元",
    "股票代码 600123 的价格 123789 元",
    "股价区间为 11-12 元", "股价 08-10 元", "股价区间（11-12）",
    "股价 11-12.5", "价格 $11-12", "收盘（12-11 元）",
    "年化EPS 0.81 元对应股价 8.00 元",
    "股价 0.53 元是每股收益 0.53 元的 10 倍",
    "EPS 数据发布后股票收盘 8.00 元",
])
def test_ranges_and_unrelated_price_digits_still_rejected(ledger, claim):
    result = ledger.validate_final_answer("600123.SH，来源腾讯，单位元。\n" + claim)
    assert any(issue["code"] == "numeric_claim_conflict" for issue in result.issues), result


@pytest.mark.parametrize("claim", [
    "星云转债（123789）的价格为 5.25 元",
    "星云转债（123789）的价格为 118.02 元",
    "600123.SH 价格 5.25 元而星云转债（123789）价格为 5.25 元",
])
def test_unobserved_bond_cannot_borrow_equity_price(ledger, claim):
    issues = ledger._validate_price_claims(claim)
    assert any(i.get("symbol") == "123789" and i["code"] == "numeric_claim_unavailable" for i in issues), issues


def record_terms(ledger, text, tool_name="web_search", success=True):
    ledger.ingest_tool_result(
        tool_name=tool_name, arguments={}, result=json.dumps({
            "status": "ok", "results": [{"snippet": text}],
        }), call_id="report", success=success,
    )


def test_share_transfer_is_distinct_from_a_quote(ledger):
    record_terms(ledger, "星云同日公告称，双方签订《青岛星云科技股份有限公司股份转让协议》，转让价格1.98元/股。")
    text = "媒体摘要提到星云股权转让价格 1.98 元/股"
    assert not ledger._validate_price_claims(text)
    issues = ledger._validate_price_claims(text + "，600123.SH 股价 1.98 元")
    assert any(i["code"] == "numeric_claim_conflict" and i["value"] == 1.98 for i in issues)
    issues = ledger._validate_price_claims("600123.SH 收盘 123.01 元。\n" + text)
    assert any(i["code"] == "numeric_claim_conflict" and i["value"] == 123.01 for i in issues)


@pytest.mark.parametrize(("snippet", "claim"), [
    ("甲方股权转让价格 1.98 元/股", "乙方股权转让价格 1.98 元/股"),
    ("甲方股权转让价格 1.98 美元/股", "甲方股权转让价格 1.98 元/股"),
    ("甲方股权转让价格 1.98 元/股", "甲方股权转让价格 5.25 元/股"),
    ("甲方股权转让价格 1.98 元/股，第二期再商议", "甲方股权转让价格 1.98 元/股"),
    ("甲方股权转让价格 1.98 元/股，乙方股权转让价格 1.96 元/股", "甲方股权转让价格 1.98 元/股"),
    ("甲方股权转让价格 1.98 元/股。甲方股权转让价格 1.99 元/股", "甲方股权转让价格 1.98 元/股"),
    ("股权转让价 9999 元/股", "股权转让价 9999 元/股"),
    ("甲方股份转让价 5.25 元/股", "股权转让价 5.25 元/股"),
    ("甲方股份转让价 5.25 元/股", "| 字段 | 数值 |\n|---|---|\n| 股权转让价 | 5.25 元/股 |"),
])
def test_transfer_requires_an_unambiguous_matching_term(ledger, snippet, claim):
    record_terms(ledger, snippet)
    issues = ledger._validate_price_claims(claim)
    assert any(i.get("field") == "share_transfer_price" for i in issues), issues


@pytest.mark.parametrize(("tool", "ok"), [("read_file", True), ("web_search", False)])
def test_failed_or_arbitrary_tools_cannot_source_deal_terms(ledger, tool, ok):
    term = "星云股权转让价格 5.25 元/股"
    record_terms(ledger, term, tool, ok)
    assert any(i.get("field") == "share_transfer_price" for i in ledger._validate_price_claims(term))


@pytest.mark.parametrize("tool", ["web_search", "get_stock_news", "read_url"])
def test_prices_in_different_table_rows_have_independent_authority(ledger, tool):
    term = "曙光数据科技股份转让价格 8.61 元/股"
    payload = {
        "get_stock_news": {"ok": True, "data": {"articles": [{"snippet": term}]}},
        "web_search": {"status": "ok", "results": [{"snippet": term}]},
        "read_url": {"status": "ok", "content": term},
    }[tool]
    ledger.ingest_tool_result(
        tool_name=tool, arguments={}, result=json.dumps(payload), call_id="terms", success=True,
    )
    table = "| 字段 | 数值 |\n|---|---|\n| 曙光数据科技股份转让价格 | 8.61 元/股 |"
    assert not ledger._validate_price_claims(table)
    assert ledger._validate_price_claims(table.replace("曙光数据科技", "枫叶数据科技"))
    issues = ledger._validate_price_claims(table + "\n| 600123.SH 收盘 | 8.61 元 |")
    assert any(i["code"] == "numeric_claim_conflict" and i["value"] == 8.61 for i in issues)
