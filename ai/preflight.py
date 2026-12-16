"""Pure, network-free estimator for AIPP semantic analysis request volume.

This module never reads credentials, accesses Drive, or calls a model provider.
"""
from math import ceil


def build_semantic_call_plan(
    chunk_count,
    configured_model_count,
    max_http_attempts_per_model=3,
    synthesis_group_size=3,
):
    """Return deterministic call counts for the current batch/reduction pipeline.

    The provider-attempt ceiling accounts for the runtime's per-scan model
    quarantine: each failed model is visited at most once, while a surviving
    model may serve the remaining logical calls. It is a conservative bound,
    not a prediction of actual usage.
    """
    values = {
        "chunk_count": chunk_count,
        "configured_model_count": configured_model_count,
        "max_http_attempts_per_model": max_http_attempts_per_model,
        "synthesis_group_size": synthesis_group_size,
    }
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if synthesis_group_size < 2:
        raise ValueError("synthesis_group_size must be at least 2")
    if max_http_attempts_per_model < 1:
        raise ValueError("max_http_attempts_per_model must be at least 1")

    remaining = chunk_count
    reduction_group_counts = []
    while remaining > synthesis_group_size:
        remaining = ceil(remaining / synthesis_group_size)
        reduction_group_counts.append(remaining)

    batch_calls = chunk_count
    reduction_calls = sum(reduction_group_counts)
    final_synthesis_calls = 1 if chunk_count else 0
    logical_model_calls = batch_calls + reduction_calls + final_synthesis_calls

    if not configured_model_count or not logical_model_calls:
        provider_attempt_upper_bound = 0
    else:
        all_models_fail_bound = configured_model_count * max_http_attempts_per_model
        surviving_model_bound = (
            logical_model_calls
            + (configured_model_count - 1) * max_http_attempts_per_model
        )
        exhausted_on_final_call_bound = (
            max(0, logical_model_calls - 1)
            + configured_model_count * max_http_attempts_per_model
        )
        provider_attempt_upper_bound = max(
            all_models_fail_bound,
            surviving_model_bound,
            exhausted_on_final_call_bound,
        )

    return {
        "plan_type": "LOCAL_ESTIMATE_ONLY",
        "provider_requests_sent": 0,
        "chunk_count": chunk_count,
        "batch_analysis_calls": batch_calls,
        "reduction_group_counts": reduction_group_counts,
        "reduction_calls": reduction_calls,
        "final_synthesis_calls": final_synthesis_calls,
        "logical_model_calls": logical_model_calls,
        "configured_model_candidates": configured_model_count,
        "max_http_attempts_per_model": max_http_attempts_per_model,
        "provider_attempt_upper_bound": provider_attempt_upper_bound,
        "token_estimate": None,
        "token_estimate_note": (
            "Exact token estimation is unavailable; character counts are not "
            "a reliable substitute for provider tokenization."
        ),
        "provider_usage_note": (
            "The attempt ceiling is conservative. Each model can be quarantined "
            "after up to the configured transient HTTP retries; the plan can stop "
            "early if every model is exhausted. Actual usage can be lower."
        ),
    }


def build_semantic_pilot_call_plan(
    chunk_count,
    configured_model_count,
    max_http_attempts_per_model=3,
    max_batches=1,
):
    """Estimate a bounded pilot that analyzes sample batches without synthesis."""
    values = {
        "chunk_count": chunk_count,
        "configured_model_count": configured_model_count,
        "max_http_attempts_per_model": max_http_attempts_per_model,
        "max_batches": max_batches,
    }
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if max_batches < 1:
        raise ValueError("max_batches must be at least 1")
    if max_http_attempts_per_model < 1:
        raise ValueError("max_http_attempts_per_model must be at least 1")

    pilot_batch_count = min(chunk_count, max_batches)
    logical_model_calls = pilot_batch_count
    if not configured_model_count or not logical_model_calls:
        provider_attempt_upper_bound = 0
    else:
        all_models_fail_bound = configured_model_count * max_http_attempts_per_model
        surviving_model_bound = (
            logical_model_calls
            + (configured_model_count - 1) * max_http_attempts_per_model
        )
        exhausted_on_final_call_bound = (
            max(0, logical_model_calls - 1)
            + configured_model_count * max_http_attempts_per_model
        )
        provider_attempt_upper_bound = max(
            all_models_fail_bound,
            surviving_model_bound,
            exhausted_on_final_call_bound,
        )

    return {
        "plan_type": "LOCAL_PILOT_ESTIMATE_ONLY",
        "provider_requests_sent": 0,
        "chunk_count": chunk_count,
        "pilot_max_batches": max_batches,
        "pilot_batch_count": pilot_batch_count,
        "batch_analysis_calls": pilot_batch_count,
        "reduction_group_counts": [],
        "reduction_calls": 0,
        "final_synthesis_calls": 0,
        "logical_model_calls": logical_model_calls,
        "configured_model_candidates": configured_model_count,
        "max_http_attempts_per_model": max_http_attempts_per_model,
        "provider_attempt_upper_bound": provider_attempt_upper_bound,
        "token_estimate": None,
        "token_estimate_note": (
            "Exact token estimation is unavailable; character counts are not "
            "a reliable substitute for provider tokenization."
        ),
        "provider_usage_note": (
            "Pilot analyzes only the first configured sample batches. It does not "
            "run cross-batch synthesis or create actionable proposals. Actual usage "
            "can be lower than this conservative attempt ceiling."
        ),
    }
