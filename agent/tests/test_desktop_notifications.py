"""Local browser opt-in and native completion notification delivery."""

import asyncio
import subprocess
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

import api_server
from src.session import desktop_notifications


@pytest.mark.parametrize(("peer", "origin", "proxy_peer", "enabled", "expected"), [
    ("127.0.0.1", "http://127.0.0.1:5899", "::ffff:127.0.0.1", True, True),
    ("::1", "http://[::1]:5899", None, True, True),
    ("127.0.0.1", "http://localhost:5899", None, None, False),
    ("127.0.0.1", None, None, True, False),
    ("127.0.0.1", "http://localhost:5899", "192.0.2.1", True, False),
    ("192.0.2.1", "http://localhost:5899", None, True, False),
    ("127.0.0.1", "http://testserver", None, True, False),
])
def test_chat_route_only_enables_notifications_for_local_ui(
    monkeypatch, peer, origin, proxy_peer, enabled, expected,
):
    service = AsyncMock()
    service.send_message.return_value = {"message_id": "msg", "attempt_id": "attempt"}
    monkeypatch.setattr(api_server, "_get_session_service", lambda: service)
    monkeypatch.setattr(api_server, "_API_KEY", "test-key")
    client = TestClient(api_server.app, client=(peer, 58910))
    headers = {"Authorization": "Bearer test-key"}
    if origin:
        headers["Origin"] = origin
        headers["Host"] = origin.split("://")[1]
    if proxy_peer:
        headers["X-Vibe-UI-Peer"] = proxy_peer
    body = {"content": "Research"}
    if enabled is not None:
        body["notify_on_completion"] = enabled
    response = client.post("/sessions/abcdef012345/messages", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert service.send_message.await_args.kwargs["notify_on_completion"] is expected


@pytest.mark.parametrize(("degraded", "expected"), [
    (False, "分析已完成"), (True, "分析已结束，部分结果可用"),
])
def test_mac_notification_uses_only_a_fixed_message(monkeypatch, degraded, expected):
    calls = []
    monkeypatch.setattr(desktop_notifications.sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))

    async def run():
        desktop_notifications.notify_analysis_completed(degraded=degraded)

    asyncio.run(run())  # Drains the executor before it closes.
    [(cmd, options)] = calls
    assert cmd == ["/usr/bin/osascript", "-e", f'display notification "{expected}" with title "VibeTrading"']
    assert options["timeout"] > 0
    assert options["check"]


def test_non_mac_does_not_schedule_native_delivery(monkeypatch):
    monkeypatch.setattr(desktop_notifications.sys, "platform", "linux")
    desktop_notifications.notify_analysis_completed(degraded=False)
