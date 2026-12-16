from ai.executor import ExecutionResult
import project_intelligence_ai as module


def test_ai_proposal_requires_exact_source_quote():
    documents = [{"name": "PROJECT_BOOT.md", "text": "TASK-01 is FUTURE."}]
    result = module._validate({
        "findings": [],
        "proposals": [{
            "action": "ADD",
            "target": "TASK-02",
            "reason": "invented",
            "evidence": [{"file_name": "PROJECT_BOOT.md", "quote": "TASK-02 is missing"}],
        }],
    }, documents)
    assert result["proposals"] == []


def test_ai_proposal_with_exact_quote_is_authority_gated():
    documents = [{"name": "ideas.md", "text": "Next step: implement verification panel."}]
    result = module._validate({
        "findings": [],
        "proposals": [{
            "action": "ADD",
            "target": "verification panel",
            "reason": "The idea is actionable.",
            "evidence": [{"file_name": "ideas.md", "quote": "Next step: implement verification panel."}],
        }],
    }, documents)
    assert result["proposals"][0]["requires_authority"] is True
    assert result["proposals"][0]["status"] == "PROPOSED"


def test_invalid_action_is_discarded():
    documents = [{"name": "notes.md", "text": "Review this."}]
    result = module._validate({
        "findings": [],
        "proposals": [{
            "action": "EXECUTE",
            "target": "x",
            "reason": "x",
            "evidence": [{"file_name": "notes.md", "quote": "Review this."}],
        }],
    }, documents)
    assert result["proposals"] == []


def test_malformed_ai_output_fails_closed(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(
        module,
        "execute",
        lambda *args, **kwargs: ExecutionResult("gemini", "pro", "not-json"),
    )
    result = module.analyze_with_ai([{"name": "ideas.md", "text": "Next step: verify."}])
    assert result["enabled"] is True
    assert result["available"] is False
    assert result["reason"].startswith("semantic analysis unavailable:")


def test_provider_timeout_falls_back_without_aborting_scan(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Model:
        provider = "gemini"
        model = "test-model"
        priority = 1

    class Adapter:
        def execute(self, model_spec, task):
            raise TimeoutError("provider timed out")

    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda provider: Adapter())

    result = module.analyze_with_ai([{"name": "ideas.md", "text": "Next step: verify."}])

    assert result["enabled"] is True
    assert result["available"] is False
    assert "TimeoutError" in result["reason"]

def test_synthesis_failure_preserves_validated_batch_results(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Model:
        provider = "gemini"
        model = "flash"
        priority = 100

    class Adapter:
        calls = 0

        def execute(self, model_spec, task):
            self.calls += 1
            if self.calls == 1:
                return {
                    "findings": [{
                        "type": "verified_observation",
                        "claim": "Kaynak metin doğrulandı.",
                        "evidence": [{
                            "file_name": "ideas.md",
                            "quote": "Next step: verify this source.",
                        }],
                    }],
                    "proposals": [],
                }
            raise module.ProviderError("synthesis timed out")

    adapter = Adapter()
    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda provider: adapter)

    result = module.analyze_with_ai([{
        "name": "ideas.md",
        "text": "Next step: verify this source.",
    }])

    assert result["enabled"] is True
    assert result["available"] is True
    assert result["provider"] == "PARTIAL_BATCH_MERGE"
    assert result["findings"][0]["type"] == "verified_observation"
    assert result["findings"][0]["evidence"][0]["quote"] == "Next step: verify this source."
    assert result["proposals"][0]["requires_authority"] is True
    assert "synthesis timed out" in result["synthesis_warning"]



def test_later_batch_failure_preserves_prior_results_and_marks_analysis_incomplete(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Model:
        provider = "gemini"
        model = "flash"
        priority = 100

    class Adapter:
        calls = 0

        def execute(self, model_spec, task):
            self.calls += 1
            if self.calls == 1:
                return {
                    "findings": [{
                        "type": "verified_observation",
                        "claim": "İlk grup doğrulandı.",
                        "evidence": [{
                            "file_name": "ideas.md",
                            "quote": "Next step: verify this source.",
                        }],
                    }],
                    "proposals": [],
                }
            raise module.ProviderError("provider unavailable on second batch")

    adapter = Adapter()
    monkeypatch.setattr(module, "_document_chunks", lambda documents: ["batch one", "batch two"])
    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda provider: adapter)

    result = module.analyze_with_ai([{
        "name": "ideas.md",
        "text": "Next step: verify this source.",
    }])

    assert result["available"] is True
    assert result["status"] == "PARTIAL"
    assert result["complete"] is False
    assert result["batches"] == 1
    assert result["expected_batches"] == 2
    assert result["failed_batches"] == [2]
    assert result["findings"][0]["claim"] == "İlk grup doğrulandı."
    assert result["findings"][0]["evidence"][0]["quote"] == "Next step: verify this source."


def test_alternate_model_from_same_provider_is_tried_after_model_failure(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Model:
        def __init__(self, model, priority):
            self.provider = "gemini"
            self.model = model
            self.priority = priority

    class Adapter:
        calls = []

        def execute(self, model_spec, task):
            self.calls.append(model_spec.model)
            if model_spec.model == "flash":
                raise module.ProviderError("model temporarily unavailable")
            return {
                "findings": [{
                    "type": "verified_observation",
                    "claim": "Kaynak metin doğrulandı.",
                    "evidence": [{
                        "file_name": "ideas.md",
                        "quote": "Next step: verify this source.",
                    }],
                }],
                "proposals": [],
            }

    adapter = Adapter()
    monkeypatch.setattr(
        module, "DEFAULT_MODELS",
        (Model("flash", 100), Model("pro", 90)),
    )
    monkeypatch.setattr(module, "configured_adapter", lambda provider: adapter)

    result = module.analyze_with_ai([{
        "name": "ideas.md",
        "text": "Next step: verify this source.",
    }])

    assert result["status"] == "COMPLETE"
    assert result["complete"] is True
    assert result["findings"][0]["claim"] == "Kaynak metin doğrulandı."
    assert adapter.calls == ["flash", "pro", "pro"]


def test_semantic_analysis_resumes_completed_batches_and_caches_complete_result(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    module._SEMANTIC_CHECKPOINTS.clear()

    class Model:
        provider = "gemini"
        model = "flash"
        priority = 100

    class Adapter:
        def __init__(self):
            self.calls = []
            self.fail_second_batch_once = True

        def execute(self, model_spec, task):
            prompt = task["prompt"]
            if "Analyze workspace batch 1/2" in prompt:
                self.calls.append("batch-1")
                claim = "İlk paket doğrulandı."
            elif "Analyze workspace batch 2/2" in prompt:
                self.calls.append("batch-2")
                if self.fail_second_batch_once:
                    self.fail_second_batch_once = False
                    raise module.ProviderError("temporary quota failure")
                claim = "İkinci paket doğrulandı."
            elif "Synthesize the ENTIRE" in prompt:
                self.calls.append("synthesis")
                claim = "Bütünsel sentez tamamlandı."
            else:
                raise AssertionError("Unexpected semantic prompt")
            return {
                "findings": [{
                    "type": "verified_observation",
                    "claim": claim,
                    "evidence": [{
                        "file_name": "ideas.md",
                        "quote": "Next step: verify this source.",
                    }],
                }],
                "proposals": [],
            }

    adapter = Adapter()
    monkeypatch.setattr(module, "_document_chunks", lambda _documents: ["batch one", "batch two"])
    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda _provider: adapter)
    documents = [{
        "name": "ideas.md",
        "text": "Next step: verify this source.",
    }]

    first = module.analyze_with_ai(documents, cache_key="resume-test")
    assert first["status"] == "PARTIAL"
    assert first["complete"] is False
    assert first["failed_batches"] == [2]
    assert adapter.calls == ["batch-1", "batch-2"]

    second = module.analyze_with_ai(documents, cache_key="resume-test")
    assert second["status"] == "COMPLETE"
    assert second["complete"] is True
    assert adapter.calls == ["batch-1", "batch-2", "batch-2", "synthesis"]

    third = module.analyze_with_ai(documents, cache_key="resume-test")
    assert third["status"] == "COMPLETE"
    assert third["findings"] == second["findings"]
    assert adapter.calls == ["batch-1", "batch-2", "batch-2", "synthesis"]


def test_semantic_pilot_processes_only_one_batch_and_never_synthesizes(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Model:
        provider = "gemini"
        model = "flash"
        priority = 100

    class Adapter:
        calls = 0

        def execute(self, model_spec, task):
            self.calls += 1
            return {
                "findings": [{
                    "type": "verified_observation",
                    "claim": "Pilot source verified.",
                    "evidence": [{
                        "file_name": "ideas.md",
                        "quote": "Next step: verify this source.",
                    }],
                }],
                "proposals": [],
            }

    adapter = Adapter()
    monkeypatch.setattr(module, "_document_chunks", lambda _documents: ["batch one", "batch two", "batch three"])
    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda _provider: adapter)

    result = module.analyze_with_ai(
        [{"name": "ideas.md", "text": "Next step: verify this source."}],
        cache_key="controlled-pilot-test",
        max_batches=1,
    )

    assert result["status"] == "PILOT_PARTIAL"
    assert result["pilot"] is True
    assert result["complete"] is False
    assert result["batches"] == 1
    assert result["expected_batches"] == 3
    assert result["synthesis_performed"] is False
    assert adapter.calls == 1


def test_document_chunks_respect_default_request_bound_without_losing_source_text():
    source = "A" * 25000
    documents = [{"name": "large.md", "text": source}]
    chunks = module._document_chunks(documents)
    expected = f'<document file_name="large.md">\n{source}\n</document>\n'
    assert len(chunks) > 1
    assert all(len(chunk) <= 10000 for chunk in chunks)
    assert "".join(chunks) == expected


def test_groq_semantic_requests_use_reduced_output_budget(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    class Model:
        provider = "groq"
        model = "openai/gpt-oss-120b"
        priority = 100

    class Adapter:
        budgets = []

        def execute(self, model_spec, task):
            self.budgets.append(task["max_output_tokens"])
            return {
                "findings": [{
                    "type": "verified_observation",
                    "claim": "Kaynak doğrulandı.",
                    "evidence": [{"file_name": "notes.md", "quote": "Source line exact."}],
                }],
                "proposals": [],
            }

    adapter = Adapter()
    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda _provider: adapter)
    result = module.analyze_with_ai([{"name": "notes.md", "text": "Source line exact."}])

    assert result["status"] == "COMPLETE"
    assert adapter.budgets == [1024, 1024]


def test_synthesis_reduces_large_batch_sets_before_final_workspace_pass(monkeypatch):
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    module._SEMANTIC_CHECKPOINTS.clear()

    class Model:
        provider = "gemini"
        model = "flash"
        priority = 100

    class Adapter:
        prompts = []

        def execute(self, model_spec, task):
            prompt = task["prompt"]
            self.prompts.append(prompt)
            if "Analyze workspace batch" in prompt:
                claim = "Пакет doğrulandı."
            elif "Consolidate analysis group" in prompt:
                claim = "Ara sentez doğrulandı."
            elif "Synthesize the ENTIRE" in prompt:
                claim = "Genel sentez doğrulandı."
            else:
                raise AssertionError("Unexpected synthesis stage")
            return {
                "findings": [{
                    "type": "verified_observation",
                    "claim": claim,
                    "evidence": [{"file_name": "notes.md", "quote": "Source line exact."}],
                }],
                "proposals": [],
            }

    adapter = Adapter()
    monkeypatch.setattr(module, "_document_chunks", lambda _documents: ["one", "two", "three", "four"])
    monkeypatch.setattr(module, "DEFAULT_MODELS", (Model(),))
    monkeypatch.setattr(module, "configured_adapter", lambda _provider: adapter)
    result = module.analyze_with_ai(
        [{"name": "notes.md", "text": "Source line exact."}],
        cache_key="hierarchical-synthesis-test",
    )

    assert result["status"] == "COMPLETE"
    assert result["complete"] is True
    assert sum("Analyze workspace batch" in prompt for prompt in adapter.prompts) == 4
    assert sum("Consolidate analysis group" in prompt for prompt in adapter.prompts) == 2
    assert sum("Synthesize the ENTIRE" in prompt for prompt in adapter.prompts) == 1
