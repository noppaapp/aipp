import runtime_service


def test_only_explicit_complete_semantic_result_is_actionable():
    assert runtime_service._semantic_result_is_complete({
        "available": True,
        "complete": True,
        "status": "COMPLETE",
        "findings": [],
        "proposals": [],
    })


def test_partial_semantic_result_is_not_actionable_even_when_available():
    assert not runtime_service._semantic_result_is_complete({
        "available": True,
        "complete": False,
        "status": "PARTIAL",
        "findings": [{"claim": "partial evidence"}],
        "proposals": [{"target": "partial proposal"}],
    })


def test_missing_or_inconsistent_completeness_metadata_fails_closed():
    assert not runtime_service._semantic_result_is_complete({
        "available": True,
        "status": "COMPLETE",
    })
    assert not runtime_service._semantic_result_is_complete({
        "available": True,
        "complete": True,
        "status": "PARTIAL",
    })
    assert not runtime_service._semantic_result_is_complete({
        "available": False,
        "complete": True,
        "status": "COMPLETE",
    })
    assert not runtime_service._semantic_result_is_complete(None)
