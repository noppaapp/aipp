"""Small, dependency-free provider adapters for AIPP's AI executor.

Secrets are read only from environment variables. No provider is called unless
the runtime explicitly enables semantic analysis and a matching key exists.
"""
import json
import os
import time
import threading
from collections import deque
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class ProviderError(RuntimeError):
    pass



_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_HISTORY = {}

def _provider_limits(provider):
    key = str(provider or '').upper()
    defaults = {'RPM': 30, 'TPM': 8000} if key == 'GROQ' else {}
    limits = {}
    for suffix in ('RPM', 'TPM'):
        raw = os.environ.get('AIPP_{}_{}_LIMIT'.format(key, suffix), '')
        if not raw and suffix in defaults:
            raw = str(defaults[suffix])
        if raw:
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise ProviderError('Invalid provider limit configuration') from exc
            if value < 1:
                raise ProviderError('Provider limits must be positive')
            limits[suffix] = value
    return limits

def _estimated_request_tokens(payload):
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    output_limit = payload.get('max_completion_tokens', payload.get('max_tokens', 0))
    try:
        output_limit = max(0, int(output_limit))
    except (TypeError, ValueError):
        output_limit = 0
    return (len(encoded) + 1) // 2 + output_limit

def _wait_for_provider_capacity(provider, payload):
    limits = _provider_limits(provider)
    if not limits:
        return
    rpm, tpm = limits.get('RPM'), limits.get('TPM')
    estimate = _estimated_request_tokens(payload)
    if tpm and estimate > tpm:
        raise ProviderError('Request blocked by local provider TPM safety guard')
    history = _RATE_LIMIT_HISTORY.setdefault(provider, deque())
    while True:
        with _RATE_LIMIT_LOCK:
            now = time.monotonic()
            while history and now - history[0][0] >= 60:
                history.popleft()
            request_limited = bool(rpm and len(history) >= rpm)
            token_limited = bool(tpm and sum(item[1] for item in history) + estimate > tpm)
            if not request_limited and not token_limited:
                history.append((now, estimate))
                return
            wait_for = max(0.05, 60 - (now - history[0][0])) if history else 1.0
        time.sleep(wait_for)

def _post_json(url, headers, payload, timeout=None, provider=None):
    if timeout is None:
        # Provider stalls must not consume the runner's full 300-second budget.
        # Allow an operator override, but keep the timeout safely bounded.
        try:
            timeout = int(os.environ.get("AIPP_AI_REQUEST_TIMEOUT_SECONDS", "15"))
        except (TypeError, ValueError):
            timeout = 15
        timeout = max(5, min(timeout, 30))
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "AIPP/1.0", **headers},
        method="POST",
    )
    # Retry only transient upstream failures. A 429 without an explicit
    # Retry-After may represent an exhausted daily quota, so do not loop it.
    for attempt in range(3):
        _wait_for_provider_capacity(provider, payload)
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            delay = None
            if attempt < 2 and exc.code in {500, 502, 503, 504}:
                delay = 2 ** attempt
            elif attempt < 2 and exc.code == 429:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after and "quota" not in detail.lower():
                    try:
                        delay = min(3.0, max(0.0, float(retry_after)))
                    except (TypeError, ValueError):
                        delay = None
            if delay is not None:
                time.sleep(delay)
                continue
            # Provider response details are useful for quota fallback telemetry,
            # but never include request headers or API keys.
            raise ProviderError(f"AI provider HTTP {exc.code}: {detail[:4096]}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            # Convert transport failures to ProviderError so the router can try
            # the next configured provider instead of aborting the whole scan.
            raise ProviderError(f"AI provider request failed: {type(exc).__name__}") from exc


def _task_prompt(task):
    return str(task.get("prompt") or task.get("description") or task.get("input") or "")


def _openai_compatible_execute(api_key, base_url, model_name, task, extra_headers=None, provider=None):
    if not api_key:
        raise ProviderError("AI provider API key is missing")
    is_gpt_oss = str(model_name).startswith("openai/gpt-oss-")
    payload = {
        "model": model_name,
        "messages": [],
        "temperature": 0.1,
        "max_tokens": int(task.get("max_output_tokens", 4096)),
    }
    system = str(task.get("system") or "")
    prompt = _task_prompt(task)
    if is_gpt_oss:
        # Groq GPT-OSS uses max_completion_tokens and includes reasoning by
        # default. Suppress reasoning so AIPP consumes only the final answer.
        payload["max_completion_tokens"] = payload.pop("max_tokens")
        payload["temperature"] = 0.6
        payload["include_reasoning"] = False
        effort = task.get("reasoning_effort")
        if effort in {"low", "medium", "high"}:
            payload["reasoning_effort"] = effort
        # Groq recommends putting instructions in the user message for GPT-OSS.
        if system:
            prompt = f"{system}\n\n{prompt}"
    elif system:
        payload["messages"].append({"role": "system", "content": system})
    payload["messages"].append({"role": "user", "content": prompt})
    if task.get("json_output"):
        if is_gpt_oss and provider == "groq":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "aipp_semantic_analysis",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "findings": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "type": {"type": "string"},
                                        "claim": {"type": "string"},
                                        "evidence": {
                                            "type": "array",
                                            "minItems": 1,
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "file_name": {"type": "string"},
                                                    "quote": {"type": "string"},
                                                },
                                                "required": ["file_name", "quote"],
                                                "additionalProperties": False,
                                            },
                                        },
                                    },
                                    "required": ["type", "claim", "evidence"],
                                    "additionalProperties": False,
                                },
                            },
                            "proposals": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "action": {"type": "string", "enum": ["REVIEW", "RECONCILE", "ADD"]},
                                        "target": {"type": "string"},
                                        "reason": {"type": "string"},
                                        "next_action": {"type": "string"},
                                        "evidence": {
                                            "type": "array",
                                            "minItems": 1,
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "file_name": {"type": "string"},
                                                    "quote": {"type": "string"},
                                                },
                                                "required": ["file_name", "quote"],
                                                "additionalProperties": False,
                                            },
                                        },
                                        "requires_authority": {"type": "boolean"},
                                    },
                                    "required": ["action", "target", "reason", "next_action", "evidence", "requires_authority"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["findings", "proposals"],
                        "additionalProperties": False,
                    },
                },
            }
        else:
            payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}"}
    headers.update(extra_headers or {})
    result = _post_json(base_url.rstrip("/") + "/chat/completions", headers, payload, provider=provider)
    try:
        text = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("AI provider response did not contain message text") from exc
    if not isinstance(text, str) or not text.strip():
        raise ProviderError("AI provider returned empty message text")
    return json.loads(text) if task.get("json_output") else text

class GeminiAdapter:
    """REST adapter for Gemini generateContent."""

    def __init__(self, api_key=None):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "").strip()
        if not self.api_key:
            raise ProviderError("GEMINI_API_KEY is missing")

    def execute(self, model, task):
        model_name = os.environ.get("AIPP_GEMINI_PRO_MODEL" if model.model == "pro" else "AIPP_GEMINI_FLASH_MODEL")
        model_name = model_name or {
            "pro": "gemini-3.1-pro-preview",
            "flash": "gemini-3.8-flash",
        }.get(model.model, model.model)
        payload = {
            "systemInstruction": {"parts": [{"text": str(task.get("system") or "")}]},
            "contents": [{"role": "user", "parts": [{"text": _task_prompt(task)}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": int(task.get("max_output_tokens", 4096)),
                "responseMimeType": "application/json" if task.get("json_output") else "text/plain",
            },
        }
        result = _post_json(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
            {"x-goog-api-key": self.api_key},
            payload,
            provider="gemini",
        )
        try:
            text = result["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("Gemini response did not contain candidate text") from exc
        return json.loads(text) if task.get("json_output") else text


class ClaudeAdapter:
    """REST adapter for Anthropic Messages API."""

    def __init__(self, api_key=None):
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not self.api_key:
            raise ProviderError("ANTHROPIC_API_KEY is missing")

    def execute(self, model, task):
        model_name = os.environ.get("AIPP_CLAUDE_MODEL") or (
            "claude-sonnet-5-5" if model.model == "sonnet" else model.model
        )
        payload = {
            "model": model_name,
            "max_tokens": int(task.get("max_output_tokens", 4096)),
            "messages": [{"role": "user", "content": _task_prompt(task)}],
        }
        system = task.get("system")
        if system:
            payload["system"] = system
        result = _post_json(
            os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com") + "/v1/messages",
            {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            payload,
            provider="claude",
        )
        try:
            text = "".join(
                block["text"] for block in result["content"] if block.get("type") == "text"
            )
        except (KeyError, TypeError) as exc:
            raise ProviderError("Claude response did not contain text content") from exc
        if not text:
            raise ProviderError("Claude returned an empty response")
        return json.loads(text) if task.get("json_output") else text


class GroqAdapter:
    """OpenAI-compatible adapter for Groq's hosted inference API."""

    def __init__(self, api_key=None):
        self.api_key = api_key or os.environ.get("GROQ_API_KEY", "").strip()
        if not self.api_key:
            raise ProviderError("GROQ_API_KEY is missing")

    def execute(self, model, task):
        model_name = os.environ.get("AIPP_GROQ_MODEL") or model.model
        return _openai_compatible_execute(
            self.api_key,
            os.environ.get("AIPP_GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
            model_name,
            task,
            provider="groq",
        )


class OpenRouterAdapter:
    """OpenAI-compatible adapter for OpenRouter model routing."""

    def __init__(self, api_key=None):
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY", "").strip()
        if not self.api_key:
            raise ProviderError("OPENROUTER_API_KEY is missing")

    def execute(self, model, task):
        model_name = os.environ.get("AIPP_OPENROUTER_MODEL") or model.model
        return _openai_compatible_execute(
            self.api_key,
            os.environ.get("AIPP_OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
            model_name,
            task,
            extra_headers={
                "HTTP-Referer": os.environ.get("AIPP_OPENROUTER_SITE_URL", "https://aipp-control-panel.onrender.com"),
                "X-Title": "AIPP",
            },
            provider="openrouter",
        )


def configured_adapter(provider):
    if provider == "gemini":
        return GeminiAdapter()
    if provider == "groq":
        return GroqAdapter()
    if provider == "openrouter":
        return OpenRouterAdapter()
    if provider == "claude":
        return ClaudeAdapter()
    raise ProviderError(f"Unsupported AI provider: {provider}")
