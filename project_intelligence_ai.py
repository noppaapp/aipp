"""AI-assisted project reconciliation with deterministic validation.

The model proposes. The deterministic layer validates structure and preserves
the Authority Gate. No AI output is ever auto-approved or executed.
"""
import copy
import hashlib
import json
import os
import threading

from ai.executor import execute, ExecutionResult
from ai.providers import configured_adapter, ProviderError
from ai.model_router import DEFAULT_MODELS

SYSTEM = """You are AIPP Project Intelligence.
Analyze ONLY the supplied project material.
Write all user-facing narrative text in Turkish (Türkçe), including finding claims and proposal target descriptions, reasons, and next actions. Preserve exact filenames, task IDs, identifiers, and evidence quotes unchanged; do not translate quoted source evidence. Keep JSON keys and action enum values in English exactly as specified.
Return JSON with exactly:
{"findings":[{"type":string,"claim":string,"evidence":[{"file_name":string,"quote":string}]}],
 "proposals":[{"action":"REVIEW|RECONCILE|ADD","target":string,"reason":string,"next_action":string,
 "evidence":[{"file_name":string,"quote":string}],"requires_authority":true}]}
Never invent files, quotes, tasks, dates, or project facts.
Do not approve, execute, or mutate anything.
Every proposal must have at least one exact evidence quote from supplied material.
"""

# Checkpoints contain validated model outputs only. Source document text is never
# written to disk or Drive; the checkpoint lifetime is the current process.
SEMANTIC_PIPELINE_VERSION = "semantic-resume-v2"
_SEMANTIC_CHECKPOINTS = {}
_SEMANTIC_CHECKPOINTS_LOCK = threading.Lock()


def _bounded_text(documents, limit=60000):
    chunks, used = [], 0
    for doc in documents:
        text = str(doc.get("text") or "")
        if not text:
            continue
        chunk = f'<document file_name="{doc.get("name","")}">\n{text}\n</document>\n'
        if used + len(chunk) > limit:
            remaining = max(0, limit - used)
            chunk = chunk[:remaining]
        if chunk:
            chunks.append(chunk)
            used += len(chunk)
        if used >= limit:
            break
    return "".join(chunks)


def _document_chunks(documents, limit=10000):
    """Split the full Drive corpus into bounded, lossless document chunks."""
    chunks, current, used = [], [], 0
    for doc in documents:
        text = str(doc.get("text") or "")
        if not text:
            continue
        block = f'<document file_name="{doc.get("name","")}">\n{text}\n</document>\n'
        if current and used + len(block) > limit:
            chunks.append("".join(current))
            current, used = [], 0
        if len(block) <= limit:
            current.append(block)
            used += len(block)
            continue
        start = 0
        while start < len(block):
            chunks.append(block[start:start + limit])
            start += limit
        current, used = [], 0
    if current:
        chunks.append("".join(current))
    return chunks


def _validate(result, documents):
    if not isinstance(result, dict):
        raise ValueError("AI result must be an object")
    source_text = {str(d.get("name")): str(d.get("text") or "") for d in documents}
    proposals = result.get("proposals", [])
    if not isinstance(proposals, list):
        raise ValueError("AI proposals must be a list")
    clean = []
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        evidence = proposal.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            continue
        valid_evidence = []
        for item in evidence:
            if not isinstance(item, dict):
                continue
            name = str(item.get("file_name") or "")
            quote = str(item.get("quote") or "")
            if name in source_text and quote and quote in source_text[name]:
                valid_evidence.append({"file_name": name, "quote": quote})
        if not valid_evidence:
            continue
        action = str(proposal.get("action") or "").upper()
        if action not in {"REVIEW", "RECONCILE", "ADD"}:
            continue
        clean.append({
            "action": action,
            "target": str(proposal.get("target") or ""),
            "reason": str(proposal.get("reason") or ""),
            "next_action": str(proposal.get("next_action") or ""),
            "evidence": valid_evidence,
            "requires_authority": True,
            "status": "PROPOSED",
            "source": "ai-semantic-analysis",
        })
    findings = []
    for finding in result.get("findings", []):
        if not isinstance(finding, dict):
            continue
        evidence = finding.get("evidence")
        if not isinstance(evidence, list):
            continue
        valid_evidence = []
        for item in evidence:
            if not isinstance(item, dict):
                continue
            name = str(item.get("file_name") or "")
            quote = str(item.get("quote") or "")
            if name in source_text and quote and quote in source_text[name]:
                valid_evidence.append({"file_name": name, "quote": quote})
        if valid_evidence:
            findings.append({
                "type": str(finding.get("type") or "finding"),
                "claim": str(finding.get("claim") or ""),
                "evidence": valid_evidence,
            })
    if not clean and findings:
        for index, finding in enumerate(findings, start=1):
            clean.append({
                "action": "REVIEW",
                "target": f"Finding {index}: {finding['type']}",
                "reason": finding["claim"],
                "next_action": "Kaynak belgeleri karşılaştırıp gerekli düzeltmeyi hazırlamak ve uygulama öncesinde doğrulamak.",
                "evidence": finding["evidence"],
                "requires_authority": True,
                "status": "PROPOSED",
                "source": "ai-semantic-analysis-finding",
            })
    return {"proposals": clean, "findings": findings}


def _telemetry(**fields):
    safe = " ".join("{}={}".format(key, str(value).replace(chr(10), " ").replace(chr(13), " ")) for key, value in fields.items())
    print(f"AIPP_AI_SEMANTIC {safe}", flush=True)


def _safe_provider_error_hint(detail):
    """Extract allowlisted provider error fields without logging response payloads."""
    if "HTTP " not in detail:
        return ""
    try:
        body = detail.split(":", 1)[1].strip()
        payload = json.loads(body)
        if not isinstance(payload, dict):
            return ""

        error = payload.get("error", payload)
        parts = []

        def add(value):
            if isinstance(value, (str, int, float)):
                text = " ".join(str(value).split())
                if text and text not in parts:
                    parts.append(text)

        if isinstance(error, str):
            add(error)
        elif isinstance(error, dict):
            add(error.get("message"))
            add(error.get("type"))
            add(error.get("code"))
            add(error.get("status"))

            metadata = error.get("metadata")
            if isinstance(metadata, dict):
                add(metadata.get("error_type"))
                add(metadata.get("provider_code"))
                add(metadata.get("limit_source"))
                add(metadata.get("reason"))

            for item in error.get("details", []):
                if not isinstance(item, dict):
                    continue
                add(item.get("reason"))
                detail_metadata = item.get("metadata")
                if isinstance(detail_metadata, dict):
                    add(detail_metadata.get("reason"))
                    add(detail_metadata.get("model"))
                    add(detail_metadata.get("quotaResetDelay"))

            for item in error.get("errors", []):
                if isinstance(item, dict):
                    add(item.get("reason"))
                    add(item.get("message"))
        else:
            add(payload.get("message"))

        return " | ".join(parts)[:180]
    except (ValueError, TypeError, AttributeError):
        # Some upstream gateways return an HTML/plain-text denial page rather
        # than a JSON error object. Classify only known transport markers; do
        # not copy arbitrary response text into application logs.
        body = detail.split(":", 1)[1].strip() if ":" in detail else ""
        lowered = body.lower()
        if "<html" in lowered or "<!doctype html" in lowered:
            if "cloudflare" in lowered and ("error 1010" in lowered or "1010" in lowered):
                return "non_json_html_response | edge=cloudflare | edge_error=1010"
            if "cloudflare" in lowered:
                return "non_json_html_response | edge=cloudflare"
            return "non_json_html_response"
        if len(body) >= 4096:
            return "non_json_or_truncated_response | body_at_diagnostic_limit"
        if body:
            if "forbidden" in lowered:
                return "non_json_text_response | category=forbidden"
            if "access denied" in lowered:
                return "non_json_text_response | category=access_denied"
            return "non_json_text_response"
        return "empty_error_response"


def analyze_with_ai(documents, cache_key=None, max_batches=None):
    """Analyze all chunks, or a bounded non-actionable sample when max_batches is set."""
    if os.environ.get("AIPP_SEMANTIC_ANALYSIS", "").strip().lower() not in {"1", "true", "yes", "on"}:
        _telemetry(enabled=False, available=False, status="DISABLED", reason="semantic_analysis_disabled")
        return {"enabled": False, "available": False, "status": "DISABLED", "complete": False,
                "reason": "semantic analysis disabled"}
    if not documents:
        _telemetry(enabled=True, available=False, status="UNAVAILABLE", reason="no_readable_documents")
        return {"enabled": True, "available": False, "status": "UNAVAILABLE", "complete": False,
                "reason": "no readable documents"}

    all_chunks = _document_chunks(documents)
    pilot_mode = max_batches is not None
    if pilot_mode and (
        isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1
    ):
        raise ValueError("max_batches must be a positive integer")
    chunks = all_chunks[:max_batches] if pilot_mode else all_chunks
    expected_chunk_count = len(all_chunks)
    partials = []
    failed_batches = []
    batch_errors = []
    unavailable_models = set()

    def merge_partials():
        merged = {"findings": [], "proposals": []}
        seen = {"findings": set(), "proposals": set()}
        for partial in partials:
            for key in ("findings", "proposals"):
                for item in partial.get(key, []):
                    fingerprint = json.dumps(item, sort_keys=True, ensure_ascii=False)
                    if fingerprint not in seen[key]:
                        seen[key].add(fingerprint)
                        merged[key].append(item)
        return merged

    try:
        enabled = {
            "gemini": bool(os.environ.get("GEMINI_API_KEY")),
            "groq": bool(os.environ.get("GROQ_API_KEY")),
            "openrouter": bool(os.environ.get("OPENROUTER_API_KEY")),
            "claude": bool(os.environ.get("ANTHROPIC_API_KEY")),
        }
        registry = tuple(model for model in DEFAULT_MODELS if enabled.get(model.provider, False))
        if not registry:
            _telemetry(enabled=True, available=False, status="UNAVAILABLE",
                       provider="NONE", reason="no_configured_provider_key")
            return {"enabled": True, "available": False, "status": "UNAVAILABLE", "complete": False,
                    "reason": "No configured AI provider key"}

        ordered = sorted(registry, key=lambda model: model.priority, reverse=True)
        cache_scope = str(cache_key or "").strip()
        if pilot_mode and cache_scope:
            cache_scope += ":PILOT"
        if cache_scope:
            fingerprint_material = {
                "version": SEMANTIC_PIPELINE_VERSION,
                "system": SYSTEM,
                "chunks": all_chunks,
                "models": [
                    {
                        "provider": model.provider,
                        "model": model.model,
                        "priority": model.priority,
                    }
                    for model in ordered
                ],
            }
            fingerprint = hashlib.sha256(
                json.dumps(fingerprint_material, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            with _SEMANTIC_CHECKPOINTS_LOCK:
                checkpoint = _SEMANTIC_CHECKPOINTS.get(cache_scope)
                if not isinstance(checkpoint, dict) or checkpoint.get("fingerprint") != fingerprint:
                    checkpoint = {"fingerprint": fingerprint, "partials": {}}
                    _SEMANTIC_CHECKPOINTS[cache_scope] = checkpoint
                complete_result = checkpoint.get("complete_result")
                cached_partials = copy.deepcopy(checkpoint.get("partials", {}))
            if isinstance(complete_result, dict) and not pilot_mode:
                _telemetry(
                    enabled=True, available=True, status="COMPLETE",
                    cache="HIT", batches=len(chunks), expected_batches=expected_chunk_count,
                    documents=len(documents),
                )
                return copy.deepcopy(complete_result)
            partials.extend(
                sorted(cached_partials.values(), key=lambda item: int(item.get("batch", 0)))
            )
            if partials:
                _telemetry(
                    event="checkpoint_resume",
                    completed_batches=sorted(item.get("batch") for item in partials),
                    expected_batches=expected_chunk_count,
                )

        def persist_partial(partial):
            if not cache_scope:
                return
            with _SEMANTIC_CHECKPOINTS_LOCK:
                checkpoint = _SEMANTIC_CHECKPOINTS.get(cache_scope)
                if isinstance(checkpoint, dict):
                    checkpoint.setdefault("partials", {})[str(partial["batch"])] = copy.deepcopy(partial)

        def run_model(prompt):
            errors = []
            for model_spec in ordered:
                provider = model_spec.provider
                if (provider, model_spec.model) in unavailable_models:
                    continue
                try:
                    task = {
                        "capabilities": ("text", "reasoning"),
                        "prompt": prompt,
                        "system": SYSTEM,
                        "json_output": True,
                        "max_output_tokens": 1024 if provider in {"groq", "openrouter"} else 2048,
                    }
                    result = ExecutionResult(
                        provider,
                        model_spec.model,
                        configured_adapter(provider).execute(model_spec, task),
                    )
                    _telemetry(event="provider_attempt", provider=provider,
                               model=model_spec.model, outcome="SUCCESS")
                    return result
                except Exception as exc:
                    # Record provider/model outcomes without logging response bodies,
                    # request headers, or credentials. This makes fallback failures
                    # diagnosable without exposing secrets in Render logs.
                    detail = str(exc) or type(exc).__name__
                    http_status = (
                        detail.split("HTTP ", 1)[1].split(":", 1)[0]
                        if "HTTP " in detail else "none"
                    )
                    _telemetry(event="provider_attempt", provider=provider,
                               model=model_spec.model, outcome="FAILED",
                               error_type=type(exc).__name__, http_status=http_status,
                               error_hint=_safe_provider_error_hint(detail))
                    # A specific provider/model pair is quarantined for this scan after a
                    # transport, quota, response-shape, or JSON failure. Other
                    # models from the same provider remain eligible, so a
                    # model-specific outage does not suppress a valid fallback.
                    errors.append(f"{provider}:{type(exc).__name__}:{detail[:240]}")
                    unavailable_models.add((provider, model_spec.model))
            raise ProviderError("all configured AI providers failed: " + " | ".join(errors))

        completed_before_call = {item.get("batch") for item in partials}
        for index, chunk in enumerate(chunks, start=1):
            if index in completed_before_call:
                continue
            prompt = (
                f"Analyze workspace batch {index}/{expected_chunk_count} as evidence for one coherent project. "
                "Do not treat this batch as the whole workspace. Identify concrete contradictions, "
                "overlaps, obsolete decisions, unresolved tensions, dependencies, and meaningful gaps. "
                "Use exact evidence quotes. Do not invent facts. Return only the required JSON.\n\n"
                + chunk
            )
            try:
                result = run_model(prompt)
                batch_validated = _validate(result.output, documents)
                partial = {
                    "batch": index,
                    "provider": result.provider,
                    "model": result.model,
                    "findings": batch_validated["findings"],
                    "proposals": batch_validated["proposals"],
                }
                partials.append(partial)
                persist_partial(partial)
            except (ProviderError, ValueError, TypeError, KeyError, IndexError) as exc:
                failed_batches.append(index)
                batch_errors.append(f"batch={index}:{type(exc).__name__}:{str(exc)[:240]}")
                # If every configured provider is unavailable, later batches
                # cannot succeed in this scan. Mark them explicitly as unprocessed.
                if len(unavailable_models) >= len(ordered):
                    break

        processed_batches = {item["batch"] for item in partials}
        failed_set = set(failed_batches)
        unprocessed_batches = [
            index for index in range(1, expected_chunk_count + 1)
            if index not in processed_batches and index not in failed_set
        ]

        if pilot_mode:
            merged = merge_partials()
            if not partials:
                reason = "semantic pilot unavailable: " + " | ".join(batch_errors)
                _telemetry(
                    enabled=True, available=False, status="UNAVAILABLE",
                    provider="PILOT", batches=0, expected_batches=expected_chunk_count,
                    failed_batches=failed_batches, unprocessed_batches=unprocessed_batches,
                    documents=len(documents), reason=reason[:500],
                )
                return {
                    "enabled": True, "available": False, "status": "UNAVAILABLE",
                    "complete": False, "pilot": True, "reason": reason[:1000],
                    "batches": 0, "expected_batches": expected_chunk_count,
                    "failed_batches": failed_batches, "unprocessed_batches": unprocessed_batches,
                    "documents": len(documents),
                }
            _telemetry(
                enabled=True, available=True, status="PILOT_PARTIAL",
                provider="PILOT_BATCH_SAMPLE", batches=len(partials),
                expected_batches=expected_chunk_count, failed_batches=failed_batches,
                unprocessed_batches=unprocessed_batches, documents=len(documents),
                findings=len(merged["findings"]), proposals=len(merged["proposals"]),
                synthesis="NOT_RUN",
            )
            return {
                "enabled": True, "available": True, "status": "PILOT_PARTIAL",
                "complete": False, "pilot": True,
                "provider": "PILOT_BATCH_SAMPLE", "model": "validated-batch-results",
                "batches": len(partials), "expected_batches": expected_chunk_count,
                "pilot_max_batches": max_batches,
                "failed_batches": failed_batches, "unprocessed_batches": unprocessed_batches,
                "documents": len(documents), "findings": merged["findings"],
                "proposals": merged["proposals"],
                "synthesis_performed": False,
                "warnings": batch_errors[:20],
            }

        # A failed batch makes the corpus analysis incomplete. Do not synthesize
        # a misleading "whole workspace" answer from a partial corpus.
        if failed_batches or unprocessed_batches:
            merged = merge_partials()
            if not partials:
                reason = "semantic analysis unavailable: " + " | ".join(batch_errors)
                _telemetry(enabled=True, available=False, status="UNAVAILABLE",
                           provider="FALLBACK", expected_batches=len(chunks),
                           failed_batches=failed_batches, unprocessed_batches=unprocessed_batches,
                           documents=len(documents), reason=reason[:500])
                return {
                    "enabled": True, "available": False, "status": "UNAVAILABLE", "complete": False,
                    "reason": reason[:1000], "batches": 0, "expected_batches": len(chunks),
                    "failed_batches": failed_batches, "unprocessed_batches": unprocessed_batches,
                    "documents": len(documents),
                }
            _telemetry(enabled=True, available=True, status="PARTIAL",
                       provider="PARTIAL_BATCH_MERGE", batches=len(partials),
                       expected_batches=len(chunks), failed_batches=failed_batches,
                       unprocessed_batches=unprocessed_batches, documents=len(documents),
                       findings=len(merged["findings"]), proposals=len(merged["proposals"]),
                       warning=" | ".join(batch_errors)[:500])
            return {
                "enabled": True, "available": True, "status": "PARTIAL", "complete": False,
                "provider": "PARTIAL_BATCH_MERGE", "model": "validated-batch-results",
                "batches": len(partials), "expected_batches": len(chunks),
                "failed_batches": failed_batches, "unprocessed_batches": unprocessed_batches,
                "documents": len(documents), "findings": merged["findings"],
                "proposals": merged["proposals"], "warnings": batch_errors[:20],
            }

        # Only a complete first pass is eligible for cross-batch synthesis.
        # Reduce at most three batch results per request to bound prompt size.
        synthesis_items = copy.deepcopy(partials)
        synthesis_round = 0
        try:
            while len(synthesis_items) > 3:
                synthesis_round += 1
                reduced_items = []
                for group_index in range(0, len(synthesis_items), 3):
                    group = synthesis_items[group_index:group_index + 3]
                    reduction_prompt = (
                        f"Consolidate analysis group {group_index // 3 + 1} in reduction round {synthesis_round}. "
                        "Merge duplicate findings, preserve meaningful cross-document relationships, "
                        "and retain exact source evidence quotes. Do not invent facts. "
                        "Return only the required JSON.\\n\\n"
                        + json.dumps(group, ensure_ascii=False)
                    )
                    reduced_result = run_model(reduction_prompt)
                    reduced_validated = _validate(reduced_result.output, documents)
                    reduced_items.append({
                        "findings": reduced_validated["findings"],
                        "proposals": reduced_validated["proposals"],
                    })
                synthesis_items = reduced_items

            synthesis_prompt = (
                "Synthesize the ENTIRE supplied Google Drive workspace as one coherent project. "
                "The following are evidence-backed findings from EVERY workspace batch. "
                "Merge duplicates, identify cross-document relationships, distinguish current state "
                "from historical/obsolete material, and produce only the most important actionable "
                "project-level findings and proposals. Do not invent anything. Every final proposal "
                "must retain an exact quote from the original supplied documents. "
                "Explain reasons in plain language for a non-technical project owner. "
                "Return only the required JSON.\\n\\n"
                + json.dumps(synthesis_items, ensure_ascii=False)
            )
            final_result = run_model(synthesis_prompt)
            final_validated = _validate(final_result.output, documents)
            _telemetry(enabled=True, available=True, status="COMPLETE",
                       provider=final_result.provider, model=final_result.model,
                       batches=len(chunks), expected_batches=len(chunks), documents=len(documents),
                       findings=len(final_validated["findings"]), proposals=len(final_validated["proposals"]))
            complete_result = {
                "enabled": True, "available": True, "status": "COMPLETE", "complete": True,
                "provider": final_result.provider, "model": final_result.model,
                "batches": len(chunks), "expected_batches": len(chunks),
                "documents": len(documents), "findings": final_validated["findings"],
                "proposals": final_validated["proposals"],
            }
            if cache_scope:
                with _SEMANTIC_CHECKPOINTS_LOCK:
                    checkpoint = _SEMANTIC_CHECKPOINTS.get(cache_scope)
                    if isinstance(checkpoint, dict):
                        checkpoint["complete_result"] = copy.deepcopy(complete_result)
            return complete_result
        except (ProviderError, ValueError, TypeError, KeyError, IndexError) as synthesis_error:
            merged = merge_partials()
            _telemetry(enabled=True, available=True, status="PARTIAL",
                       provider="PARTIAL_BATCH_MERGE", model="validated-batch-results",
                       synthesis="unavailable", batches=len(partials), expected_batches=len(chunks),
                       documents=len(documents), findings=len(merged["findings"]),
                       proposals=len(merged["proposals"]), warning=str(synthesis_error)[:240])
            return {
                "enabled": True, "available": True, "status": "PARTIAL", "complete": False,
                "provider": "PARTIAL_BATCH_MERGE", "model": "validated-batch-results",
                "batches": len(partials), "expected_batches": len(chunks), "documents": len(documents),
                "findings": merged["findings"], "proposals": merged["proposals"],
                "synthesis_warning": str(synthesis_error)[:500],
            }
    except Exception as exc:
        # Fail closed at the outer boundary, while preserving diagnostics and
        # never claiming the semantic pass completed.
        merged = merge_partials()
        if partials:
            _telemetry(enabled=True, available=True, status="PARTIAL",
                       provider="PARTIAL_BATCH_MERGE", batches=len(partials),
                       expected_batches=len(chunks), documents=len(documents),
                       findings=len(merged["findings"]), proposals=len(merged["proposals"]),
                       warning=f"{type(exc).__name__}:{str(exc)[:240]}")
            return {
                "enabled": True, "available": True, "status": "PARTIAL", "complete": False,
                "provider": "PARTIAL_BATCH_MERGE", "model": "validated-batch-results",
                "batches": len(partials), "expected_batches": len(chunks), "documents": len(documents),
                "findings": merged["findings"], "proposals": merged["proposals"],
                "warning": f"{type(exc).__name__}:{str(exc)[:500]}",
            }
        _telemetry(enabled=True, available=False, status="UNAVAILABLE", provider="FALLBACK",
                   error_type=type(exc).__name__, reason=str(exc)[:500],
                   batches=0, expected_batches=len(chunks), documents=len(documents))
        return {
            "enabled": True, "available": False, "status": "UNAVAILABLE", "complete": False,
            "reason": f"semantic analysis unavailable: {type(exc).__name__}: {str(exc)[:500]}",
            "batches": 0, "expected_batches": len(chunks), "documents": len(documents),
        }
