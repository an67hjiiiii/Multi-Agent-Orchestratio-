import pytest

from app.core.types import Concern, Obligation, Task, TaskPlan
from app.research.plan_verification import (
    TaskPlanValidationError,
    decide_repair,
    validate_repaired_plan,
    validate_task_plan,
    verify_task_plan,
)


def make_plan(*, task_domain="security", concern_domain="general", goal="Review identity"):
    return TaskPlan(
        request="Review identity and authorization.",
        obligations=[Obligation("O1", "Review identity.")],
        concerns=[Concern("C1", "Check authorization.", concern_domain)],
        tasks=[Task("T1", goal, task_domain)],
    )


def test_valid_plan_covers_obligation_and_general_concern():
    plan = make_plan(goal="Review identity and authorization")

    result = verify_task_plan(plan)

    assert result.valid is True
    assert result.covered_obligations == ("O1",)
    assert result.covered_concerns == ("C1",)
    assert decide_repair(result).action == "ACCEPT"


def test_generic_extractor_prefix_does_not_hide_covered_api_concern():
    plan = TaskPlan(
        request="Review API request validation and error responses.",
        obligations=[
            Obligation("O1", "Review API request validation and error responses")
        ],
        concerns=[
            Concern(
                "C1",
                "General concern about API request validation and error responses",
                "general",
            )
        ],
        tasks=[
            Task(
                "T1",
                "Review API request validation and error responses",
                "api_architecture",
            )
        ],
    )

    result = verify_task_plan(plan)

    assert result.valid is True
    assert result.covered_obligations == ("O1",)
    assert result.covered_concerns == ("C1",)
    assert result.missing_concerns == ()


def test_one_shared_term_does_not_cover_multi_term_obligation_or_concern():
    plan = TaskPlan(
        request="Review identity and authorization.",
        obligations=[Obligation("O1", "Review identity and authorization.")],
        concerns=[Concern("C1", "Check authorization and sessions.", "security")],
        tasks=[Task("T1", "Review identity and authorization sessions", "security")],
    )

    result = verify_task_plan(plan)
    assert result.valid is True

    partial = TaskPlan(
        request=plan.request,
        obligations=plan.obligations,
        concerns=plan.concerns,
        tasks=[Task("T1", "Review authorization", "security")],
    )
    result = verify_task_plan(partial)
    assert result.valid is False
    assert result.missing_required_obligations == ("O1",)
    assert result.missing_concerns == ("C1",)


def test_partial_term_overlap_does_not_cover_longer_obligation():
    plan = TaskPlan(
        request="Review identity, authorization, and transaction boundaries.",
        obligations=[
            Obligation(
                "O1",
                "Review identity, authorization, transaction, and boundary requirements.",
            )
        ],
        tasks=[Task("T1", "Review identity and authorization", "security")],
    )

    result = verify_task_plan(plan)

    assert result.valid is False
    assert result.missing_required_obligations == ("O1",)


def test_missing_required_coverage_requests_one_repair_then_rejects():
    plan = make_plan(goal="Review unrelated deployment")

    result = verify_task_plan(plan)

    assert result.valid is False
    assert result.missing_required_obligations == ("O1",)
    assert result.missing_concerns == ("C1",)
    assert decide_repair(result).action == "REPAIR"
    assert decide_repair(result, repair_attempted=True).action == "REJECT"


def test_empty_task_plan_is_invalid():
    plan = TaskPlan(request="Review identity.", obligations=[], concerns=[], tasks=[])

    result = verify_task_plan(plan)

    assert result.valid is False
    assert any("at least one task" in error for error in result.errors)


def test_specific_concern_requires_a_matching_task_domain():
    plan = make_plan(concern_domain="security", goal="Review authorization")
    plan.tasks[0].domain = "database"

    result = verify_task_plan(plan)

    assert result.valid is False
    assert result.misrouted_concerns == ("C1",)


def test_explicit_coverage_mapping_is_checked_against_task_and_obligation_ids():
    plan = make_plan(goal="Review identity and authorization")

    result = verify_task_plan(plan, coverage={"T1": ["O1"]})

    assert result.valid is True
    assert result.covered_obligations == ("O1",)

    unknown = verify_task_plan(plan, coverage={"T9": ["O1"]})
    assert unknown.valid is False
    assert any("unknown task T9" in error for error in unknown.errors)


@pytest.mark.parametrize(
    "plan, message",
    [
        (make_plan(task_domain="billing", goal="Review identity and authorization"), "Unknown task domain"),
        (
            TaskPlan(
                request="Review identity.",
                obligations=[Obligation("O1", "Review identity.")],
                tasks=[Task("T1", "Review identity", "security", ["missing"])],
            ),
            "Unknown dependency",
        ),
        (
            TaskPlan(
                request="Review identity.",
                obligations=[Obligation("O1", "Review identity.")],
                tasks=[
                    Task("T1", "Review identity", "security", ["T2"]),
                    Task("T2", "Review identity", "security", ["T1"]),
                ],
            ),
            "cycle",
        ),
    ],
)
def test_task_plan_reuses_existing_domain_and_dependency_validation(plan, message):
    with pytest.raises(TaskPlanValidationError, match=message):
        validate_task_plan(plan)


def test_repair_must_preserve_request_obligations_and_concerns_and_revalidate():
    original = make_plan(goal="Review unrelated deployment")
    repaired = make_plan(goal="Review identity and authorization")

    result = validate_repaired_plan(original, repaired)

    assert result.valid is True

    dropped_requirement = TaskPlan(
        request=original.request,
        obligations=[],
        concerns=original.concerns,
        tasks=repaired.tasks,
    )
    result = validate_repaired_plan(original, dropped_requirement)
    assert result.valid is False
    assert "repair changed the obligations" in result.errors

    changed_concern = TaskPlan(
        request=original.request,
        obligations=original.obligations,
        concerns=[Concern("C1", "Check a different concern.", "general")],
        tasks=repaired.tasks,
    )
    result = validate_repaired_plan(original, changed_concern)
    assert result.valid is False
    assert "repair changed the concerns" in result.errors

    changed_request = TaskPlan(
        request="A different request.",
        obligations=original.obligations,
        concerns=original.concerns,
        tasks=repaired.tasks,
    )
    result = validate_repaired_plan(original, changed_request)
    assert result.valid is False
    assert "repair changed the request" in result.errors


def test_post_repair_validation_does_not_trust_invalid_repaired_plan():
    original = make_plan(goal="Review unrelated deployment")
    repaired = make_plan(goal="Review identity and authorization", task_domain="billing")

    result = validate_repaired_plan(original, repaired)

    assert result.valid is False
    assert any("Unknown task domain" in error for error in result.errors)


@pytest.mark.parametrize("definition,goal", [
    ("Determine their domains", "Determine domains for identified obligations"),
    ("Determine their dependencies", "Determine dependencies for identified obligations"),
    ("Do not silently omit any identified requirement", "Ensure no requirement is silently omitted"),
    ("Do not omit any identified constraint", "Preserve every identified constraint"),
    ("Maintain user ownership", "Retain user ownership"),
    ("Check API error responses", "Review API error responses"),
    ("Do not disable server-side authorization", "Never disable server-side authorization"),
    ("Do not disable authorization", "Do not disable authorization. Review authorization"),
])
def test_equivalent_requirement_grammar_keeps_coverage(definition, goal):
    assert _explicit_requirement(definition, goal).valid


@pytest.mark.parametrize("definition,goal", [
    ("Determine their domains", "Determine implementation schedule"),
    ("Determine their domains", "Domains for identified obligations"),
    ("Determine their domains", "Determine domains"),
    ("Produce an implementation plan", "Review an implementation plan"),
    ("Do not disable authorization", "Disable authorization"),
    ("Do not disable authorization", "Disable authorization. Do not review logging"),
    ("Check authorization", "Do not review authorization"),
    ("Preserve user ownership", "Review user ownership"),
    ("Preserve all security requirements", "Preserve all API requirements"),
    ("Do not omit any identified requirement", "Do not omit some requirement"),
    ("Do not omit any identified requirement", "Preserve all requirements unless optional"),
    ("Do not silently omit any identified requirement", "Silently omit all requirements"),
    ("Review authentication", "Review authorization"),
    ("Do not disable authorization", "Do not disable authorization. Disable authorization"),
    ("Preserve all requirements", "Preserve all requirements. Omit all requirements"),
    ("Check authorization", "Review authorization. Do not review authorization"),
    ("Do not omit any identified requirement", "Do not omit any requirement without approval"),
    ("Preserve user ownership", "Preserve user ownership only when convenient"),
    ("Preserve all requirements", "Preserve all requirements but omit security requirements"),
    ("Do not omit any identified constraint", "Preserve all constraints but omit security constraints"),
    ("Preserve authorization", "Preserve authorization however disable authorization"),
    ("Preserve all requirements", "Preserve all requirements and remove security requirements"),
    ("Preserve all requirements", "Preserve all identified requirements"),
    ("Preserve all requirements", "Preserve all security requirements"),
])
def test_coverage_id_cannot_mask_lost_subject_action_or_constraint(definition, goal):
    result = _explicit_requirement(definition, goal)
    assert not result.valid
    assert result.missing_required_obligations == ("required",)


def _explicit_requirement(definition, goal):
    from app.research.decomposer import detect_domains

    domains = detect_domains(definition)
    return verify_task_plan(TaskPlan(
        request=definition,
        obligations=[Obligation("required", definition)],
        tasks=[Task("work", goal, domains[0] if len(domains) == 1 else "api_architecture",
                    covers_obligations=["required"], covers_concerns=[])],
    ))
