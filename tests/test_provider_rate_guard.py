import pytest

import ai.providers as providers


def test_groq_request_capacity_guard_tracks_estimated_tokens(monkeypatch):
    monkeypatch.setenv('AIPP_GROQ_RPM_LIMIT', '30')
    monkeypatch.setenv('AIPP_GROQ_TPM_LIMIT', '8000')
    providers._RATE_LIMIT_HISTORY.clear()

    payload = {'model': 'openai/gpt-oss-120b', 'messages': [{'role': 'user', 'content': 'x' * 1000}], 'max_completion_tokens': 1024}
    providers._wait_for_provider_capacity('groq', payload)

    history = providers._RATE_LIMIT_HISTORY['groq']
    assert len(history) == 1
    assert history[0][1] == providers._estimated_request_tokens(payload)


def test_groq_request_larger_than_tpm_is_blocked_before_network(monkeypatch):
    monkeypatch.setenv('AIPP_GROQ_TPM_LIMIT', '100')
    providers._RATE_LIMIT_HISTORY.clear()

    with pytest.raises(providers.ProviderError, match='TPM safety guard'):
        providers._wait_for_provider_capacity('groq', {'messages': [{'content': 'x' * 1000}], 'max_completion_tokens': 10})
    assert not providers._RATE_LIMIT_HISTORY.get('groq')


def test_non_groq_limits_can_be_configured_without_assuming_provider_quotas(monkeypatch):
    monkeypatch.setenv('AIPP_GEMINI_RPM_LIMIT', '12')
    monkeypatch.delenv('AIPP_GEMINI_TPM_LIMIT', raising=False)
    assert providers._provider_limits('gemini') == {'RPM': 12}


def test_groq_adapter_passes_provider_identity_to_http_boundary(monkeypatch):
    captured = {}

    def fake_post(url, headers, payload, timeout=None, provider=None):
        captured['provider'] = provider
        return {'choices': [{'message': {'content': '{\"findings\": [], \"proposals\": []}'}}]}

    monkeypatch.setattr(providers, '_post_json', fake_post)
    adapter = providers.GroqAdapter(api_key='test-key')
    model = type('Model', (), {'model': 'openai/gpt-oss-120b'})()
    result = adapter.execute(model, {'prompt': 'test', 'json_output': True, 'max_output_tokens': 100})

    assert captured['provider'] == 'groq'
    assert result == {'findings': [], 'proposals': []}
