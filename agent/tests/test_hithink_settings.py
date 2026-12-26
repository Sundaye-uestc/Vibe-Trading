"""HiThink settings must be independently editable without exporting the API key."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

import api_server
from src.api.settings_routes import HithinkKeyRequest
from src.config.accessor import get_env_config
from src.core.runner import Runner
from src.tools.redaction import redact_tool_result

ENV_KEY = "HITHINK_FINANCE_API_KEY"
SETTINGS = "/settings/data-sources"
KEY = "test-hithink-key"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api_server, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(api_server, "LEGACY_ENV_PATH", tmp_path / "old.env")
    monkeypatch.setattr(api_server, "ENV_EXAMPLE_PATH", tmp_path / "example.env")
    monkeypatch.setattr(api_server, "_API_KEY", "")
    for variable in (ENV_KEY, "API_AUTH_KEY", "VIBE_TRADING_API_KEY", "VIBE_TRADING_DESKTOP_SECURE_CREDENTIALS"):
        monkeypatch.delenv(variable, raising=False)
    return TestClient(api_server.app, client=("127.0.0.1", 50000))


def test_hithink_is_hot_applied_without_changing_other_credentials(client, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TUSHARE_TOKEN=placeholder\n# keep this line\n")
    monkeypatch.setenv("TUSHARE_TOKEN", "running-tushare-key")
    assert not get_env_config().data.hithink_finance_api_key
    assert not client.get(SETTINGS).json()["hithink_api_key_configured"]
    response = client.put(SETTINGS, json={"hithink_api_key": f" {KEY} "})
    assert response.status_code == 200
    assert response.json()["hithink_api_key_configured"]
    assert KEY not in response.text
    assert f"{ENV_KEY}={KEY}\n" in env.read_text()
    assert "TUSHARE_TOKEN=placeholder\n# keep this line\n" in env.read_text()
    assert get_env_config().data.hithink_finance_api_key == KEY
    assert get_env_config().data.tushare_token == "running-tushare-key"
    for body in ({"hithink_api_key": " "}, {"tushare_token": "next"}, {"source_orders": []}):
        response = client.put(SETTINGS, json=body)
        assert response.json()["hithink_api_key_configured"]
        assert KEY not in response.text
        assert get_env_config().data.hithink_finance_api_key == KEY
    assert KEY not in client.get(SETTINGS).text
    assert KEY not in repr(get_env_config())
    assert KEY not in get_env_config().model_dump_json()
    assert KEY not in HithinkKeyRequest(hithink_api_key=KEY).model_dump_json()
    assert KEY not in redact_tool_result(f"{ENV_KEY}={KEY}")
    assert ENV_KEY not in Runner(timeout=1)._build_runtime_env(tmp_path)
    cleared = client.put(SETTINGS, json={"clear_hithink_api_key": True})
    assert not cleared.json()["hithink_api_key_configured"]
    assert not get_env_config().data.hithink_finance_api_key
    assert "TUSHARE_TOKEN=next" in env.read_text()
    assert KEY not in env.read_text()


@pytest.mark.parametrize("value", [f"{KEY}\nOTHER=1", [KEY], {"p": KEY}, f"{KEY}\0"])
def test_malformed_credential_is_not_echoed_or_persisted(client, tmp_path, value):
    for method, path in [(client.put, SETTINGS), (client.post, SETTINGS + "/hithink/test")]:
        response = method(path, json={"hithink_api_key": value})
        assert response.status_code == 400
        assert KEY not in response.text
    assert not (tmp_path / ".env").exists()


def test_validation_error_leaves_credentials_untouched(client, tmp_path):
    response = client.put(SETTINGS, json={
        "hithink_api_key": KEY,
        "source_orders": [{"market": "us_equity", "order": ["not-a-source"]}],
    })
    assert response.status_code == 400
    assert KEY not in response.text
    assert not (tmp_path / ".env").exists()
    assert not get_env_config().data.hithink_finance_api_key


def test_desktop_keeps_encrypted_credential_out_of_dotenv(client, tmp_path, monkeypatch):
    monkeypatch.setenv("VIBE_TRADING_DESKTOP_SECURE_CREDENTIALS", "1")
    monkeypatch.setenv(ENV_KEY, KEY)
    response = client.get(SETTINGS)
    assert response.json()["hithink_api_key_configured"]
    assert KEY not in response.text
    assert client.put(SETTINGS, json={"hithink_api_key": "new"}).status_code == 400
    response = client.put(SETTINGS, json={"tushare_token": "anything"})
    assert response.status_code == 200
    assert response.json()["hithink_api_key_configured"]
    assert KEY not in (tmp_path / ".env").read_text()
    assert get_env_config().data.hithink_finance_api_key == KEY
