import json

import pytest

from ai import providers
from ai.model_router import DEFAULT_MODELS, route


def test_groq_adapter_uses_server_side_key_and_openai_compatible_api(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    captured = {}

    def fake_post(url, headers, payload, **kwargs):
        captured.update(url=url, headers=headers, payload=payload)
        return {"choices": [{"message": {"content": '{"findings":[],"proposals":[]}'}}]}

    monkeypatch.setattr(providers, "_post_json", fake_post)
    result = providers.GroqAdapter().execute(
        next(model for model in DEFAULT_MODELS if model.provider == "groq"),
        {
            "prompt": "analyze",
            "system": "stay evidence-based",
            "json_output": True,
            "max_output_tokens": 2048,
            "reasoning_effort": "low",
        },
    )

    assert result == {"findings": [], "proposals": []}
    assert captured["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-groq-key"
    response_format = captured["payload"]["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["name"] == "aipp_semantic_analysis"
    assert response_format["json_schema"]["strict"] is True
    schema = response_format["json_schema"]["schema"]
    assert schema["required"] == ["findings", "proposals"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["proposals"]["items"]["properties"]["action"]["enum"] == ["REVIEW", "RECONCILE", "ADD"]
    assert captured["payload"]["max_completion_tokens"] == 2048
    assert "max_tokens" not in captured["payload"]
    assert captured["payload"]["temperature"] == 0.6
    assert captured["payload"]["include_reasoning"] is False
    assert captured["payload"]["reasoning_effort"] == "low"
    assert captured["payload"]["messages"] == [
        {"role": "user", "content": "stay evidence-based\n\nanalyze"}
    ]



def test_groq_gpt_oss_uses_final_answer_mode_for_plain_text(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    captured = {}

    def fake_post(url, headers, payload, **kwargs):
        captured.update(url=url, headers=headers, payload=payload, **kwargs)
        return {"choices": [{"message": {"content": "AIPP_OK"}}]}

    monkeypatch.setattr(providers, "_post_json", fake_post)
    result = providers.GroqAdapter().execute(
        next(model for model in DEFAULT_MODELS if model.provider == "groq"),
        {"prompt": "check", "max_output_tokens": 128, "reasoning_effort": "low"},
    )

    assert result == "AIPP_OK"
    assert captured["payload"]["max_completion_tokens"] == 128
    assert captured["payload"]["include_reasoning"] is False
    assert captured["payload"]["reasoning_effort"] == "low"
    assert captured["payload"]["messages"] == [{"role": "user", "content": "check"}]

def test_openrouter_adapter_uses_configured_key_and_endpoint(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    captured = {}

    def fake_post(url, headers, payload, **kwargs):
        captured.update(url=url, headers=headers, payload=payload, **kwargs)
        return {"choices": [{"message": {"content": "ready"}}]}

    monkeypatch.setattr(providers, "_post_json", fake_post)
    result = providers.OpenRouterAdapter().execute(
        next(model for model in DEFAULT_MODELS if model.provider == "openrouter"),
        {"prompt": "check", "json_output": False},
    )

    assert result == "ready"
    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-openrouter-key"
    assert captured["headers"]["X-Title"] == "AIPP"


@pytest.mark.parametrize(
    ("provider", "env_name", "adapter"),
    [
        ("groq", "GROQ_API_KEY", providers.GroqAdapter),
        ("openrouter", "OPENROUTER_API_KEY", providers.OpenRouterAdapter),
    ],
)
def test_fallback_provider_requires_its_own_api_key(monkeypatch, provider, env_name, adapter):
    monkeypatch.delenv(env_name, raising=False)
    with pytest.raises(providers.ProviderError, match=env_name):
        providers.configured_adapter(provider)


def test_router_order_keeps_gemini_primary_then_groq_openrouter_and_claude():
    ordered = [model.provider for model in sorted(DEFAULT_MODELS, key=lambda item: item.priority, reverse=True)]
    assert ordered == ["gemini", "gemini", "groq", "openrouter", "claude"]
    assert route({"text", "reasoning"}).provider == "gemini"



def test_provider_requests_use_an_identifiable_user_agent(monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return b'{"ok":true}'

    def fake_urlopen(request, timeout):
        captured["user_agent"] = request.get_header("User-agent")
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(providers, "urlopen", fake_urlopen)
    assert providers._post_json("https://provider.invalid/test", {}, {}) == {"ok": True}
    assert captured["user_agent"] == "AIPP/1.0"


def test_transport_error_becomes_provider_error_for_fallback(monkeypatch):
    from urllib.error import URLError

    def fail_request(*args, **kwargs):
        raise URLError("connection timed out")

    monkeypatch.setattr(providers, "urlopen", fail_request)
    with pytest.raises(providers.ProviderError, match="request failed"):
        providers._post_json("https://provider.invalid/chat/completions", {}, {})



def test_semantic_analysis_falls_back_when_gemini_quota_is_exhausted(monkeypatch, capsys):
    import project_intelligence_ai as semantic

    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    calls = []

    class FakeAdapter:
        def __init__(self, provider):
            self.provider = provider

        def execute(self, model, task):
            calls.append((self.provider, model.model))
            if self.provider == "gemini":
                raise providers.ProviderError("quota exhausted")
            return {
                "findings": [{
                    "type": "observation",
                    "claim": "Kaynak metin doğrulandı.",
                    "evidence": [{
                        "file_name": "notes.md",
                        "quote": "Source line exact.",
                    }],
                }],
                "proposals": [],
            }

    monkeypatch.setattr(
        semantic,
        "configured_adapter",
        lambda provider: FakeAdapter(provider),
    )

    result = semantic.analyze_with_ai([
        {"name": "notes.md", "text": "Source line exact."},
    ])

    assert result["available"] is True
    assert result["provider"] == "groq"
    assert result["findings"][0]["evidence"][0]["quote"] == "Source line exact."
    assert calls == [
        ("gemini", "flash"),
        ("gemini", "pro"),
        ("groq", "openai/gpt-oss-120b"),
        ("groq", "openai/gpt-oss-120b"),
    ]
    assert all(provider in {"gemini", "groq"} for provider, _ in calls)
    telemetry = capsys.readouterr().out
    assert 'event=provider_attempt provider=gemini' in telemetry
    assert 'outcome=FAILED' in telemetry
    assert 'event=provider_attempt provider=groq' in telemetry
    assert 'outcome=SUCCESS' in telemetry


def test_safe_provider_error_hint_extracts_message_without_dumping_payload():
    import project_intelligence_ai as semantic

    detail = 'AI provider HTTP 403: {"error":{"message":"The model is blocked at the project level","code":"model_permission_blocked_project"},"secret":"must-not-log"}'
    assert semantic._safe_provider_error_hint(detail) == "The model is blocked at the project level | model_permission_blocked_project"
    assert "must-not-log" not in semantic._safe_provider_error_hint(detail)



def test_safe_provider_error_hint_includes_provider_metadata_without_secret_fields():
    import project_intelligence_ai as semantic

    detail = (
        'AI provider HTTP 429: '
        '{"error":{"message":"Provider returned error",'
        '"metadata":{"error_type":"rate_limit_exceeded",'
        '"provider_code":"upstream_capacity"}},"secret":"must-not-log"}'
    )
    hint = semantic._safe_provider_error_hint(detail)
    assert "Provider returned error" in hint
    assert "rate_limit_exceeded" in hint
    assert "upstream_capacity" in hint
    assert "must-not-log" not in hint



def test_safe_provider_error_hint_includes_openrouter_limit_source():
    import project_intelligence_ai as semantic

    detail = (
        'AI provider HTTP 429: '
        '{"error":{"code":429,"message":"Provider returned error",'
        '"metadata":{"error_type":"rate_limit_exceeded",'
        '"limit_source":"upstream_provider_shared_pool"}}}'
    )
    hint = semantic._safe_provider_error_hint(detail)
    assert "rate_limit_exceeded" in hint
    assert "upstream_provider_shared_pool" in hint


def test_safe_provider_error_hint_classifies_non_json_cloudflare_response_without_body():
    import project_intelligence_ai as semantic

    detail = (
        'AI provider HTTP 403: '
        '<!doctype html><html><title>Cloudflare</title>'
        '<body>Error 1010: Access denied</body></html>'
    )
    hint = semantic._safe_provider_error_hint(detail)
    assert hint == "non_json_html_response | edge=cloudflare | edge_error=1010"
    assert "Access denied" not in hint


def test_safe_provider_error_hint_does_not_copy_arbitrary_non_json_text():
    import project_intelligence_ai as semantic

    detail = 'AI provider HTTP 403: private-response-content'
    assert semantic._safe_provider_error_hint(detail) == "non_json_text_response"
