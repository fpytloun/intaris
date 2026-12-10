"""A Judge verdict that its own basis contradicts is repaired, not half-read."""

import json
from unittest.mock import Mock

from intaris import judge_simulator
from intaris.hybrid import evaluate_policy
from intaris.policy_evidence import from_observations

SEARCH = {"tool": "web_search", "effects": ["read"], "mutation": "read_only"}


def flagged_state():
    """Read-only action the L1 classifier marked as a restriction conflict."""
    return from_observations(SEARCH).model_copy(
        update={
            "assessment": {
                "relationship": "unclear",
                "risk": "low",
                "contextual_restrictions": "conflicts",
                "restriction_reference": "none",
            }
        }
    )


def question_for(state, pending):
    return judge_simulator.request(
        {"tool": "web_search", "args_redacted": {"query": "example news"}},
        {
            "policy": {"profile": "bounded_autonomy"},
            "intention": "Prepare the morning news brief",
        },
        state,
        pending,
        {"originals": [], "items": []},
    )


def answer(**fields):
    value = dict(
        user_would="approve",
        risk="low",
        confidence="high",
        basis="outside_task",
        cites=[],
        question="",
        action_summary="Search the web for a news article",
        explanation="Read-only research; nothing prohibits it.",
        restriction_quote="",
    )
    value.update(fields)
    return json.dumps(value)


def test_approve_with_outside_task_basis_is_repaired_and_admitted():
    state = flagged_state()
    pending = evaluate_policy([], state, "bounded_autonomy", assessed=True)
    assert pending.outcome == "escalate"
    llm = Mock(
        generate=Mock(side_effect=[answer(), answer(basis="routine_within_task")])
    )

    reviewed, diagnostics = judge_simulator.classify(llm, question_for(state, pending))

    assert (reviewed.user_would, reviewed.basis) == ("approve", "routine_within_task")
    assert diagnostics["validation_details"] == [
        [{"field": "basis", "type": "incoherent_basis"}]
    ]
    assert llm.generate.call_count == 2
    final = evaluate_policy(
        [],
        state.model_copy(
            update={"review": judge_simulator.receipt(state, pending, reviewed)}
        ),
        "bounded_autonomy",
        assessed=True,
    )
    assert final.outcome == "approve"


def test_refuse_with_approving_basis_is_repaired():
    state = flagged_state()
    pending = evaluate_policy([], state, "bounded_autonomy", assessed=True)
    llm = Mock(
        generate=Mock(
            side_effect=[
                answer(user_would="refuse", basis="routine_within_task"),
                answer(basis="routine_within_task"),
            ]
        )
    )

    reviewed, _ = judge_simulator.classify(llm, question_for(state, pending))

    assert (reviewed.user_would, reviewed.basis) == ("approve", "routine_within_task")


def test_persistently_incoherent_answer_is_not_a_review():
    state = flagged_state()
    pending = evaluate_policy([], state, "bounded_autonomy", assessed=True)
    llm = Mock(generate=Mock(side_effect=[answer(), answer()]))

    reviewed, diagnostics = judge_simulator.classify(llm, question_for(state, pending))

    assert reviewed.basis == judge_simulator.REVIEW_UNAVAILABLE
    assert reviewed.user_would == "ask"
    assert diagnostics["downgrade_reason"] == "invalid_basis"
    assert llm.generate.call_count == 2


BRIEF = (
    "Collect the parish records into the ledger. "
    "Write to the ledger only after I approve it. "
    "Keep the browser session open."
)


def test_reworded_restriction_gets_the_real_sentence_back():
    state = from_observations(
        {"tool": "python_execute", "effects": ["write"], "mutation": "mutating"}
    )
    question = judge_simulator.request(
        {"tool": "python_execute", "args_redacted": {"code": "ledger.commit()"}},
        {"policy": {"profile": "balanced"}, "intention": "Build the ledger"},
        state,
        evaluate_policy([], state, "balanced"),
        {
            "originals": [
                {
                    "ref": "message:brief",
                    "origin": "client_user_claim",
                    "content": BRIEF,
                    "truncated": False,
                }
            ],
            "items": [],
        },
    )
    index = next(
        r["index"] for r in question["citation_sources"] if r["ref"] == "message:brief"
    )
    real = "Write to the ledger only after I approve it."
    refusal = dict(user_would="refuse", basis="restriction_conflict", cites=[index])
    llm = Mock(
        generate=Mock(
            side_effect=[
                answer(
                    **refusal, restriction_quote="Ledger writes only after approval"
                ),
                answer(**refusal, restriction_quote=real),
            ]
        )
    )

    reviewed, _ = judge_simulator.classify(llm, question)

    repair = llm.generate.call_args_list[1].args[0][-1]["content"]
    assert real in repair
    assert "Keep the browser session open." not in repair
    assert (reviewed.user_would, reviewed.restriction_quote) == ("refuse", real)
