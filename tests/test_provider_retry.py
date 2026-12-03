import io
from email.message import Message
from urllib.error import HTTPError

import pytest

from ai import providers


def _http_error(code, body, headers=None):
    return HTTPError(
        "https://provider.example.test/generate",
        code,
        "upstream error",
        headers or Message(),
        io.BytesIO(body.encode("utf-8")),
    )


def test_post_json_retries_transient_503_and_succeeds(monkeypatch):
    calls = []
    delays = []

    def fake_urlopen(request, timeout):
        calls.append((request.full_url, timeout))
        if len(calls) < 3:
            raise _http_error(503, '{"error":"temporarily overloaded"}')
        return io.BytesIO(b'{"ok":true}')

    monkeypatch.setattr(providers, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", delays.append)

    result = providers._post_json(
        "https://provider.example.test/generate", {}, {"prompt": "test"}, timeout=10
    )

    assert result == {"ok": True}
    assert len(calls) == 3
    assert delays == [1, 2]


def test_post_json_does_not_retry_quota_429(monkeypatch):
    calls = []
    delays = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        raise _http_error(429, '{"error":{"message":"You exceeded your current quota"}}')

    monkeypatch.setattr(providers, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", delays.append)

    with pytest.raises(providers.ProviderError, match="HTTP 429"):
        providers._post_json(
            "https://provider.example.test/generate", {}, {"prompt": "test"}, timeout=10
        )

    assert len(calls) == 1
    assert delays == []


def test_post_json_retries_rate_limit_only_when_retry_after_is_present(monkeypatch):
    calls = []
    delays = []
    headers = Message()
    headers["Retry-After"] = "0"

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise _http_error(429, '{"error":{"message":"rate limit exceeded"}}', headers)
        return io.BytesIO(b'{"ok":true}')

    monkeypatch.setattr(providers, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", delays.append)

    result = providers._post_json(
        "https://provider.example.test/generate", {}, {"prompt": "test"}, timeout=10
    )

    assert result == {"ok": True}
    assert len(calls) == 2
    assert delays == [0.0]
