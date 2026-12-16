from ai.model_router import DEFAULT_MODELS, route


def test_free_provider_order_prefers_verified_groq_before_gemini():
    providers = [model.provider for model in sorted(DEFAULT_MODELS, key=lambda item: item.priority, reverse=True)]
    assert providers == ["groq", "openrouter", "gemini", "gemini", "claude"]
    assert route({"text", "reasoning"}).provider == "groq"


def test_gemini_remains_available_as_fallback():
    registry = tuple(model for model in DEFAULT_MODELS if model.provider == "gemini")
    assert route({"text", "reasoning"}, registry=registry).provider == "gemini"
