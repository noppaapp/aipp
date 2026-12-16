from dataclasses import dataclass
from typing import FrozenSet, Iterable


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    capabilities: FrozenSet[str]
    priority: int
    enabled: bool = True


DEFAULT_MODELS = (
    # Prefer the verified free Groq route first. Fall back to OpenRouter,
    # then Gemini (whose current free-tier quota is exhausted), and Claude
    # only when configured.
    ModelSpec("groq", "openai/gpt-oss-120b", frozenset({"text", "code", "reasoning", "fast"}), 100),
    ModelSpec("openrouter", "openrouter/free", frozenset({"text", "code", "reasoning", "fast"}), 80),
    ModelSpec("gemini", "flash", frozenset({"text", "code", "reasoning", "fast"}), 70),
    ModelSpec("gemini", "pro", frozenset({"text", "code", "reasoning"}), 60),
    ModelSpec("claude", "sonnet", frozenset({"text", "code", "reasoning"}), 50),
)


class RoutingError(RuntimeError):
    pass


def route(required_capabilities: Iterable[str], registry=DEFAULT_MODELS) -> ModelSpec:
    required = frozenset(required_capabilities)
    candidates = [
        model for model in registry
        if model.enabled and required.issubset(model.capabilities)
    ]
    if not candidates:
        raise RoutingError(f"No enabled model matches capabilities: {sorted(required)}")
    return max(candidates, key=lambda model: model.priority)
