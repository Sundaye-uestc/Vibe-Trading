"""Regression tests for read_url third-party (Jina) hardening.

Network is mocked; no live r.jina.ai calls. Asserts: HTTP errors surface
the upstream status + body for debugging; a cached snapshot is surfaced
via `cached: true`; `no_cache=True` sends the x-no-cache header while
the default path is byte-identical (no extra header).
"""

from __future__ import annotations

import json

import pytest

import src.tools.web_reader_tool as wr
from src.tools.web_reader_tool import read_url

URL = "https://example.com/page"


class _Resp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


@pytest.fixture
def captured(monkeypatch):
    box = {}

    def fake_get(url, headers=None, timeout=None):
        box["url"] = url
        box["headers"] = headers or {}
        r = box["resp"]
        if isinstance(r, BaseException):
            raise r
        return r

    monkeypatch.setattr(wr.requests, "get", fake_get)
    return box


def test_http_error_surfaces_status_and_body(captured):
    captured["resp"] = _Resp(451, "ParamValidationError: bad input")
    out = json.loads(read_url(URL))
    assert out["status"] == "error"
    assert "451" in out["error"]
    assert "ParamValidationError: bad input" in out["error"]


def test_exception_error_surfaces_exc_text(captured):
    captured["resp"] = RuntimeError("boom: connect failed (10.0.0.1)")
    out = json.loads(read_url(URL))
    assert out["status"] == "error"
    assert "boom: connect failed" in out["error"]


def test_cached_snapshot_is_flagged(captured):
    captured["resp"] = _Resp(200, "Title: X\n\nWarning: This is a cached snapshot\n\nbody")
    out = json.loads(read_url(URL))
    assert out["status"] == "ok"
    assert out.get("cached") is True


def test_fresh_response_has_no_cached_key(captured):
    captured["resp"] = _Resp(200, "Title: X\n\nlive body content")
    out = json.loads(read_url(URL))
    assert out["status"] == "ok"
    assert "cached" not in out  # additive: absent on the normal path


def test_no_cache_header_opt_in_only(captured):
    captured["resp"] = _Resp(200, "Title: X\n\nbody")
    read_url(URL)  # default
    assert "x-no-cache" not in {k.lower() for k in captured["headers"]}
    read_url(URL, no_cache=True)
    assert captured["headers"].get("x-no-cache") == "true"


@pytest.mark.parametrize("no_cache", [False, True])
def test_verification_response_is_not_an_article(captured, no_cache):
    captured["resp"] = _Resp(200, (
        "Title: Weixin Official Accounts Platform\n\nURL Source: https://mp.weixin.qq.com/s/test\n\n"
        "Final URL: https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=private\n\n"
        "Warning: This page maybe requiring CAPTCHA, please make sure you are authorized to access this page.\n\n"
        "Markdown Content:\n## 环境异常\n\n当前环境异常，完成验证后即可继续访问。"
    ))
    result = read_url("https://mp.weixin.qq.com/s/test", no_cache=no_cache)
    out = json.loads(result)
    assert out["status"] == "error"
    assert out["error_code"] == "verification_required"
    assert "screenshot" in out["error"]
    assert "content" not in out and "poc_token" not in result


@pytest.mark.parametrize(("text", "code"), [
    ("\ufeff \r\n\t", "empty_content"),
    ("Title: News\nURL Source: https://example.com/", "empty_content"),
    ("Title: News\r\n\r\nMarkdown Content:\r\n  ", "empty_content"),
    ("Title: Failed\nWarning: Target URL returned error 404: Not Found\n\nMarkdown Content:\nNot found",
     "upstream_http_error"),
    ("Title: Failed\nWarning: Target URL returned HTTP 403\n\nForbidden", "upstream_http_error"),
    ("## 环境异常\n\n当前环境异常，完成验证后即可继续访问。", "verification_required"),
    ("Title: Just a moment...\n\nMarkdown Content:\nVerify you are human to continue.", "verification_required"),
])
def test_reader_http_200_can_still_fail(captured, text, code):
    captured["resp"] = _Resp(200, text)
    out = json.loads(read_url(URL))
    assert out["status"] == "error" and out["error_code"] == code
    assert "content" not in out


def test_article_discussing_errors_is_readable(captured):
    content = ("Title: CAPTCHA troubleshooting\n\nMarkdown Content:\n"
               "Warning: Target URL returned error 404: Not Found\n\n"
               "Verify you are human to continue.\nThis is an example of an error message.")
    captured["resp"] = _Resp(200, content)
    out = json.loads(read_url(URL))
    assert out["status"] == "ok"
    assert out["content"] == content
