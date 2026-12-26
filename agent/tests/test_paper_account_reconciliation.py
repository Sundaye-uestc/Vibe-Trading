"""Read-only checks on the persistent ledger, including a tampered revision."""

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import paper_trade_routes
from src.tools.paper_trade.accounts import PaperAccounts, reconcile_saved_account
from src.tools.paper_trade.state_hash import effective_fee_model


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "accounts.db"

    def settle(payload):
        buy = bool(payload["orders"])
        end = {"cash": 98994.99, "positions": [{"symbol": "600519.SH", "qty": 100, "avg_cost": 10}]}
        return json.dumps({
            "tool": "paper_trade_step", "schema_version": "pt-v1.1", "account_id": payload["account_id"],
            "market": "cn_a", "effective_fee_model": effective_fee_model("cn_a", {}),
            "range": {"from": payload["from_date"], "to": payload["to_date"]}, "end_state": end,
            "fills": [{"symbol": "600519.SH", "qty": 100, "price": 10, "fee": 5.01, "side": "buy",
                       "trade_date": payload["to_date"]}] if buy else [],
            "nav_series": [{"date": payload["to_date"], "cash": 98994.99, "position_value": 1000 if buy else 1100,
                            "nav": 99994.99 if buy else 100094.99}],
        })

    service = PaperAccounts(path, clock=lambda: datetime(2026, 11, 23, 10, tzinfo=timezone.utc), step=settle)
    account_id = service.create(market="cn_a", label="test", account_state={"cash": 100000, "positions": []})["id"]
    assert reconcile_saved_account(account_id, path)["summary"]["steps_checked"] == 0
    service.advance(account_id, expected_revision=0, to_date="2026-11-23", orders=[{"symbol": "600519.SH", "side": "buy", "qty": 100}])
    service.clock = lambda: datetime(2026, 11, 24, 10, tzinfo=timezone.utc)
    service.advance(account_id, expected_revision=1, to_date="2026-11-24", orders=[])
    return account_id, path


def test_history_audit_checks_fills_and_no_order_valuation_without_writing(account):
    account_id, path = account
    before = hashlib.sha256(path.read_bytes()).digest()
    report = reconcile_saved_account(account_id, path)
    assert report["reconciled"] is True
    assert report["summary"] == {"steps_checked": 2, "fills_checked": 1, "nav_rows_checked": 2, "issue_count": 0}
    assert hashlib.sha256(path.read_bytes()).digest() == before


def test_history_checks_fees_against_configuration_and_current_account(account):
    account_id, path = account
    with sqlite3.connect(path) as db:
        raw, = db.execute("SELECT document FROM steps WHERE revision = 1").fetchone()
        step = json.loads(raw)
        step["effective_fee_model"]["commission_min"] = 0
        step["fills"][0]["fee"] = 0.26
        db.execute("UPDATE steps SET document = ? WHERE revision = 1", (json.dumps(step),))
        saved = json.loads(db.execute("SELECT document FROM accounts").fetchone()[0])
        saved["account_state"]["cash"] = 100000
        db.execute("UPDATE accounts SET document = ?", (json.dumps(saved),))
    report = reconcile_saved_account(account_id, path)
    assert not report["reconciled"]
    assert {i["code"] for i in report["issues"]} == {"fee_model_mismatch", "fee_mismatch", "account_state_mismatch"}
    assert any(i["path"] == "steps[1].fills[0].fee" for i in report["issues"])


def test_missing_revision_stops_replay(account):
    account_id, path = account
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM steps WHERE revision = 1")
    report = reconcile_saved_account(account_id, path)
    assert report["summary"]["steps_checked"] == 0
    assert {i["code"] for i in report["issues"]} == {"revision_gap", "revision_count_mismatch"}


def test_api_exposes_snapshot_and_handles_absent_accounts(account, monkeypatch):
    account_id, path = account
    monkeypatch.setattr(paper_trade_routes, "reconcile_saved_account", lambda value: reconcile_saved_account(value, path))
    app = FastAPI()
    paper_trade_routes.register_paper_trade_routes(app)
    app.dependency_overrides[paper_trade_routes.require_auth] = lambda: None
    client = TestClient(app)
    assert client.get(f"/api/paper-accounts/{account_id}/reconciliation").json()["reconciled"] is True
    assert client.get("/api/paper-accounts/missing/reconciliation").status_code == 404


def test_read_only_endpoint_does_not_initialize_an_absent_database(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(KeyError):
        reconcile_saved_account("missing", path)
    assert not path.exists()
