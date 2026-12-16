import pytest

from ai.preflight import build_semantic_call_plan, build_semantic_pilot_call_plan


@pytest.mark.parametrize(
    ("chunks", "groups", "expected_calls"),
    [
        (0, [], 0),
        (1, [], 2),
        (2, [], 3),
        (3, [], 4),
        (4, [2], 7),
        (10, [4, 2], 17),
        (12, [4, 2], 19),
        (27, [9, 3], 40),
    ],
)
def test_semantic_call_plan_matches_batch_and_hierarchical_synthesis(
    chunks, groups, expected_calls
):
    plan = build_semantic_call_plan(chunks, configured_model_count=5)

    assert plan["reduction_group_counts"] == groups
    assert plan["logical_model_calls"] == expected_calls
    assert plan["batch_analysis_calls"] == chunks
    assert plan["reduction_calls"] == sum(groups)
    assert plan["final_synthesis_calls"] == (1 if chunks else 0)
    assert plan["provider_requests_sent"] == 0


def test_noppa_and_aipp_known_call_estimates():
    noppa = build_semantic_call_plan(12, configured_model_count=5)
    aipp = build_semantic_call_plan(3, configured_model_count=5)

    assert noppa["logical_model_calls"] == 19
    assert aipp["logical_model_calls"] == 4
    assert noppa["logical_model_calls"] + aipp["logical_model_calls"] == 23


def test_provider_attempt_upper_bound_accounts_for_model_quarantine():
    plan = build_semantic_call_plan(12, configured_model_count=5)

    # The plan may exhaust all five models on its final logical call:
    # 18 successful calls plus up to 15 transient HTTP attempts.
    assert plan["provider_attempt_upper_bound"] == 33
    assert plan["max_http_attempts_per_model"] == 3


def test_semantic_pilot_plan_limits_each_workspace_to_one_batch_without_synthesis():
    plan = build_semantic_pilot_call_plan(12, configured_model_count=4, max_batches=1)

    assert plan["plan_type"] == "LOCAL_PILOT_ESTIMATE_ONLY"
    assert plan["pilot_batch_count"] == 1
    assert plan["logical_model_calls"] == 1
    assert plan["reduction_calls"] == 0
    assert plan["final_synthesis_calls"] == 0
    assert plan["provider_attempt_upper_bound"] == 12
    assert plan["provider_requests_sent"] == 0


def test_semantic_pilot_plan_rejects_zero_batch_limit():
    with pytest.raises(ValueError):
        build_semantic_pilot_call_plan(3, configured_model_count=2, max_batches=0)


def test_no_configured_models_means_no_provider_attempts():
    plan = build_semantic_call_plan(12, configured_model_count=0)

    assert plan["logical_model_calls"] == 19
    assert plan["provider_attempt_upper_bound"] == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"chunk_count": -1, "configured_model_count": 1},
        {"chunk_count": True, "configured_model_count": 1},
        {"chunk_count": 1, "configured_model_count": -1},
        {"chunk_count": 1, "configured_model_count": 1, "synthesis_group_size": 1},
        {"chunk_count": 1, "configured_model_count": 1, "max_http_attempts_per_model": 0},
    ],
)
def test_semantic_call_plan_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        build_semantic_call_plan(**kwargs)
