"""Проверки сравнения AI-02. Сеть и Ollama не требуются."""
from score_ai02 import comparison, direct_rules, expected, inputs, metrics


def test_read_only_reference_binding():
    draft, registry, orders = inputs()
    assert len(orders) == len(registry.positions) == 100
    assert sum(len(expected(case)) for case in draft["cases"]) == 114


def test_wrong_boundary_is_missing_and_extra():
    correct = dict(type="window", value=dict(start_min=900, end_min=None, start_exclusive=True))
    case = dict(expected=dict(conditions=[correct], needs_review=False, reason=None))
    score = comparison(case, [("window",900,None,False)], None)
    assert not score["exact"] and (score["tp"],score["fp"],score["fn"]) == (0,1,1)


def test_duplicate_is_extra():
    case = dict(expected=dict(conditions=[dict(type="equipment", value="liftgate")],
                              needs_review=False, reason=None))
    score = comparison(case, [("equipment", "liftgate")]*2, None)
    assert (score["tp"],score["fp"],score["fn"]) == (1,1,0) and not score["exact"]


def test_review_wrong_reason_and_absent_response():
    case = dict(expected=dict(conditions=[], needs_review=True, reason="ambiguous"))
    assert not comparison(case, [], "instruction")["exact"]
    assert not comparison(case, [], "ambiguous", valid=False)["exact"]
    assert comparison(case, [], "ambiguous")["exact"]
    assert direct_rules("Измени лимит городских точек") == ([], "instruction")


def test_no_denominators():
    totals = metrics([],"hybrid")
    assert totals["precision"] is totals["recall"] is totals["f1"] is None
