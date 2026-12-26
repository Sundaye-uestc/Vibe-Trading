"""A phrase about likelihood or a run rate must not retype unrelated figures."""

import json

import pytest

from src.agent.grounding import GroundingLedger


@pytest.fixture
def ledger(tmp_path):
    return GroundingLedger(run_dir=tmp_path, user_message="解读报道与股价的关系")


@pytest.mark.parametrize("text", [
    "价格大概率已反映——它最多解释 11 月初那波从 5.09 到 5.75 的反弹。",
    "小概率事件对应股价 0.82 元。",
    "股价大概率在 10.21 附近企稳。",
    "There is a high probability of the price dropping from 120.43 to 107.52.",
    "成交额为上年同期的 1.5 倍（年化销售收入 19.5 亿）。",
    "每股收益为 0.35 元，对应年化EPS约 0.70 元及年化PE为 8.2 倍。",
    "Net profit (annualized) was 1.65 billion.",
    "| 指标 | 数值 | 说明 |\n|---|---|---|\n| PS（年化，派生） | 约 1.6 倍（30.9 亿 ÷ 年化营收约 19.5 亿） | — |",
    "| 年化营收 | 市销率（年化） |\n|---|---|\n| 2.8 亿 | 1.24 |",
    "| Metric | Value |\n|---|---|\n| Annualized free cash flow | 3.2m |",
])
def test_financial_and_price_numbers_are_not_performance_metrics(ledger, text):
    assert not ledger._validate_analysis_claims(text)


@pytest.mark.parametrize(("text", "kind", "value"), [
    ("价格大概率已反映——从 5.09 到 5.75 的反弹概率为 0.73。", "probability", "0.73"),
    ("价格大概率已反映——从 5.09 到 5.75 的反弹概率为 95%。", "probability", "95%"),
    ("股价突破 9.23 的概率从 0.22 升到 0.52。", "probability", "0.22"),
    ("股价上涨的最大概率从 0.13 到 0.25。", "probability", "0.13"),
    ("价格大概率 0.67。", "probability", "0.67"),
    ("股价大概率为 83.5%。", "probability", "83.5%"),
    ("| 指标 | 数值 |\n|---|---|\n| 主观概率 | 40% |", "probability", "40%"),
    ("年化营收约 19.5 亿且策略年化收益率 36.7%。", "return", "36.7%"),
    ("年化营收增长的同时年化波动率达到 34%。", "vol", "34%"),
    ("年化现金流收益率 4.1%。", "return", "4.1%"),
    ("| 指标 | 数值 |\n|---|---|\n| 年化 | 18.2% |", "return", "18.2%"),
    ("Annualized revenue was 1.2 billion and annualized return was 20%.", "return", "20%"),
    ("| 年化净利润 | 最大回撤 |\n|---|---|\n| 5.5 亿 | -18.2% |", "drawdown", "-18.2%"),
])
def test_sibling_measurements_still_require_evidence(ledger, text, kind, value):
    issues = ledger._validate_analysis_claims(text)
    assert [(issue["kind"], issue["value"]) for issue in issues] == [(kind, value)]


def test_likelihood_adverb_never_authorizes_a_fabricated_quote(ledger):
    ledger.ingest_tool_result(
        tool_name="get_market_data", arguments={"codes": ["AAPL.US"]}, call_id="market", success=True,
        result=json.dumps({"AAPL.US": [{"trade_date": "2026-04-02", "close": 18.35}],
                           "_provenance": {"AAPL.US": {"source": "yahoo"}}}),
    )
    verdict = ledger.validate_final_answer("AAPL.US 来源 yahoo，股价大概率已从 18.35 涨到 9999.25 USD。")
    assert any(issue["code"] == "numeric_claim_conflict" and issue["value"] == 9999.25 for issue in verdict.issues)
