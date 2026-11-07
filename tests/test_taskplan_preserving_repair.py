"""Deterministic reproduction of lost process coverage / destructive repair."""
import asyncio
from copy import deepcopy
import json

import pytest

from app.core.types import Concern, Obligation, ObligationConcernExtraction, ProviderResult
from app.research import pipeline as pipeline_module
from app.research.decomposer import (
    build_task_plan_prompt,
    build_task_plan_repair_prompt,
    parse_task_plan_output,
    task_plan_response_schema,
)
from app.research.normalizer import normalize_tasks
from app.research.pipeline import ResearchPipeline
from app.research.plan_verification import validate_repaired_plan, verify_task_plan
from app.storage.run_store import RunStore
from app.storage.source_store import SourceStore


REQUEST = "Review database consistency and security permissions. Explain dependencies, retrieve supporting evidence and preserve every constraint."


def requirements():
    return ObligationConcernExtraction(
        obligations=[
            Obligation("storage", "Review database consistency"),
            Obligation("access", "Review security permissions"),
            Obligation("ordering", "Explain dependency direction"),
            Obligation("grounding", "Retrieve supporting evidence"),
            Obligation("completeness", "Do not omit any identified constraint"),
        ],
        concerns=[Concern("consistency", "Database consistency", "database"),
                  Concern("permissions", "Security permissions", "security")],
    )


def test_parse_repair_keeps_complete_task_prefix_and_compact_request_contract():
    complete_task = initial_payload()["tasks"][0]
    truncated_output = (
        '{"tasks":['
        + json.dumps(complete_task, separators=(",", ":"))
        + ',{"task_id":"access-review","goal":"truncated'
    )
    prompt = build_task_plan_repair_prompt(
        REQUEST,
        truncated_output,
        "task plan output must be exactly one JSON object",
        "src_planning_database_c0000|database:transaction review guidance",
        requirements(),
        preservation={"preserve_tasks": [{"task_id": "storage-review", "domain": "database"}]},
    )

    payload = json.loads(prompt.split("INPUT: ", 1)[1])
    assert payload["valid_partial_tasks"] == [complete_task]
    assert list(payload["required_obligations"]) == [item.obligation_id for item in requirements().obligations]
    assert list(payload["concerns"]) == [item.concern_id for item in requirements().concerns]
    assert payload["planning_context"] == [
        "src_planning_database_c0000|database:transaction review guidance"
    ]
    assert prompt.count(REQUEST) == 1
    assert "security, database or api_architecture" in prompt


def initial_payload():
    return {"tasks": [
        {"task_id": "storage-review", "goal": "Review database consistency", "domain": "database",
         "depends_on": [], "evidence_needs": [], "covers_obligations": ["storage"], "covers_concerns": ["consistency"]},
        {"task_id": "access-review", "goal": "Review security permissions", "domain": "security",
         "depends_on": ["storage-review"], "evidence_needs": [], "covers_obligations": ["access"], "covers_concerns": ["permissions"]},
    ]}


def repaired_payload():
    payload = initial_payload()
    task = payload["tasks"][0]
    task["goal"] += ". Explain dependency direction. Retrieve supporting evidence. Do not omit any identified constraint."
    task["covers_obligations"] += ["ordering", "grounding", "completeness"]
    task["evidence_needs"] = ["database consistency constraints"]
    payload["tasks"][1]["evidence_needs"] = ["security permission boundaries"]
    return payload


class Provider:
    name = "deterministic-plan"
    model = "fixture"

    def __init__(self, repair):
        self.outputs = [initial_payload(), repair]
        self.calls = []

    async def generate_structured(self, *, system, user, response_schema):
        if "OBLIGATION_CONCERN_EXTRACTOR" in system:
            return ProviderResult(json.dumps(requirements().to_dict()))
        self.calls.append((user, response_schema))
        return ProviderResult(json.dumps(self.outputs.pop(0)))

    async def generate(self, *, system, user):
        if "OBLIGATION_CONCERN_EXTRACTOR" in system:
            return ProviderResult(json.dumps(requirements().to_dict()))
        if "SYNTHESIZER" in system:
            return ProviderResult("No corpus evidence in this isolated test.")
        raise AssertionError("No live provider or worker generation permitted")


def test_required_ids_schema_and_no_text_fallback():
    extracted = requirements()
    prompt = build_task_plan_prompt(REQUEST, extraction=extracted)
    obligation_ids = [item.obligation_id for item in extracted.obligations]
    concern_ids = [item.concern_id for item in extracted.concerns]
    assert "REQUIREMENTS JSON" not in prompt
    prompt_input = json.loads(prompt.split("INPUT JSON:\n", 1)[1])
    assert prompt_input["required_obligations"] == {
        item.obligation_id: item.description
        for item in extracted.obligations
        if item.required
    }
    assert prompt_input["optional_obligations"] == {
        item.obligation_id: item.description
        for item in extracted.obligations
        if not item.required
    }
    assert prompt_input["concerns"] == {
        item.concern_id: {"text": item.description, "domain": item.domain}
        for item in extracted.concerns
    }
    assert "Cover every required_obligations key and every concerns key" in prompt
    assert "Use only supplied O/C IDs" in prompt
    fields = task_plan_response_schema(extracted)["properties"]["tasks"]["items"]["properties"]
    assert fields["covers_obligations"]["items"]["enum"] == obligation_ids
    assert fields["covers_concerns"]["items"]["enum"] == concern_ids
    assert "general" not in fields["domain"]["enum"]
    payload = repaired_payload()
    for task in payload["tasks"]:
        del task["covers_obligations"]
        del task["covers_concerns"]
    report = verify_task_plan(parse_task_plan_output(payload, REQUEST, extracted))
    assert not report.valid
    assert set(report.missing_required_obligations) == set(obligation_ids)
    assert set(report.missing_concerns) == set(concern_ids)


@pytest.mark.parametrize("drop_valid_coverage", [False, True])
def test_repair_preserves_good_coverage_or_no_handoff(tmp_path, monkeypatch, drop_valid_coverage):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "dev")
    repair = repaired_payload()
    if drop_valid_coverage:
        # Final union still covers everything, but moving a valid task's claims
        # elsewhere must not disguise destructive repair.
        extra = deepcopy(repair["tasks"][1])
        extra["task_id"] = "replacement"
        repair["tasks"].append(extra)
        repair["tasks"][1]["covers_obligations"] = []
        repair["tasks"][1]["covers_concerns"] = []
        candidate = parse_task_plan_output(repair, REQUEST, requirements())
        assert verify_task_plan(candidate).valid
        assert not validate_repaired_plan(parse_task_plan_output(initial_payload(), REQUEST, requirements()), candidate).valid
    provider = Provider(repair)
    monkeypatch.setattr(pipeline_module, "get_provider", lambda *_: provider)
    result = asyncio.run(ResearchPipeline(SourceStore(str(tmp_path / "sources")), RunStore(str(tmp_path / "runs"))).run(REQUEST, "C", "fixture"))
    assert len(provider.calls) == 2
    assert provider.calls[0][1] == provider.calls[1][1] == task_plan_response_schema(requirements())
    prompt = provider.calls[1][0]
    assert "CURRENT TASK PLAN:" in prompt
    assert "PRESERVATION JSON:" in prompt
    assert "EVIDENCE_NEEDS:" in prompt
    preservation = json.loads(
        prompt.split("PRESERVATION JSON:\n", 1)[1].split("\nREQUIRED DEFINITIONS:", 1)[0]
    )
    assert set(preservation) == {"storage-review", "access-review"}
    assert all("evidence_needs" not in fields for fields in preservation.values())
    current_plan = json.loads(
        prompt.split("CURRENT TASK PLAN:\n", 1)[1].split("\nVERIFIER DIAGNOSTICS:", 1)[0]
    )
    assert current_plan == initial_payload()
    assert "missing required obligation coverage: ordering, grounding, completeness" in prompt
    assert "task storage-review requires subject-specific evidence_needs" in prompt
    assert "task access-review requires subject-specific evidence_needs" in prompt
    handoffs = [event for event in result["events"] if event["stage"] == "validated_plan_handoff"]
    if drop_valid_coverage:
        assert not handoffs
        assert result["status"] == "FAILED"
    else:
        assert len(handoffs) == 1
        handoff = handoffs[0]
        assert handoff["verification_valid"]
        assert {item for task in handoff["tasks"] for item in task["covers_obligations"]} == {item.obligation_id for item in requirements().obligations}
        assert {item for task in handoff["tasks"] for item in task["covers_concerns"]} == {item.concern_id for item in requirements().concerns}
        assert handoff["tasks"] == repair["tasks"]
        assert all(task["evidence_needs"] for task in handoff["tasks"])


@pytest.mark.parametrize("field", ["covers_obligations", "covers_concerns"])
@pytest.mark.parametrize("values", [["unknown"], ["storage", "storage"]])
def test_invalid_coverage_ids_rejected(field, values):
    payload = repaired_payload()
    payload["tasks"][0][field] = values
    with pytest.raises(ValueError):
        parse_task_plan_output(payload, REQUEST, requirements())


def test_normalization_retains_explicit_task_identity_and_distinct_claims():
    tasks = parse_task_plan_output(repaired_payload(), REQUEST, requirements()).tasks
    duplicate_goal = deepcopy(tasks[0])
    duplicate_goal.task_id = "different-obligation"
    duplicate_goal.covers_obligations = ["ordering"]
    normalized, removed = normalize_tasks([*tasks, duplicate_goal])
    assert removed == 0
    assert [task.task_id for task in normalized] == [task.task_id for task in [*tasks, duplicate_goal]]
    assert normalized[0].covers_obligations == tasks[0].covers_obligations


def test_repair_cannot_flip_polarity_of_verified_goal_with_same_words():
    original = parse_task_plan_output(repaired_payload(), REQUEST, requirements())
    payload = repaired_payload()
    payload["tasks"][0]["goal"] = payload["tasks"][0]["goal"].replace(
        "Do not omit any identified constraint.", "Omit any identified constraint. Do not review."
    )
    candidate = parse_task_plan_output(payload, REQUEST, requirements())
    # Semantic verification now rejects the flipped prohibition directly too.
    assert not verify_task_plan(candidate).valid
    result = validate_repaired_plan(original, candidate)
    assert not result.valid
    assert any("lost valid goal content" in error for error in result.errors)


@pytest.mark.parametrize("repair_adds_completeness", [True, False])
def test_repair_corrects_locator_needs_and_preserves_completeness_before_handoff(
    tmp_path, monkeypatch, repair_adds_completeness
):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "dev")
    request = (
        "Review database consistency before security permissions. "
        "Retrieve supporting evidence. Preserve every identified constraint."
    )
    extracted = ObligationConcernExtraction(
        obligations=[
            Obligation("O-DB", "Review database consistency"),
            Obligation("O-SEC", "Review security permissions"),
            Obligation("O-EVID", "Retrieve supporting evidence"),
            Obligation("O-COMPLETE", "Preserve every identified constraint"),
        ],
        concerns=[
            Concern("C-DB", "Database consistency", "database"),
            Concern("C-SEC", "Security permissions", "security"),
        ],
    )

    initial = {"tasks": [
        {
            "task_id": "db-review",
            "goal": "Review database consistency. Retrieve supporting evidence.",
            "domain": "database",
            "depends_on": [],
            "evidence_needs": ["src_planning_database_c0000"],
            "covers_obligations": ["O-DB", "O-EVID"],
            "covers_concerns": ["C-DB"],
        },
        {
            "task_id": "security-review",
            "goal": "Review security permissions.",
            "domain": "security",
            "depends_on": ["db-review"],
            "evidence_needs": ["security permission boundaries"],
            "covers_obligations": ["O-SEC"],
            "covers_concerns": ["C-SEC"],
        },
    ]}
    repaired = deepcopy(initial)
    repaired["tasks"][0]["evidence_needs"] = ["database consistency constraints"]
    if repair_adds_completeness:
        repaired["tasks"][0]["goal"] += " Preserve every identified constraint."
        repaired["tasks"][0]["covers_obligations"].append("O-COMPLETE")

    class ShowcaseRepairProvider:
        name = "fixture"
        model = "fixture"

        def __init__(self):
            self.plan_outputs = [initial, repaired]
            self.plan_prompts = []

        async def generate_structured(self, *, system, user, response_schema, **kwargs):
            if "OBLIGATION_CONCERN_EXTRACTOR" in system:
                return ProviderResult(json.dumps(extracted.to_dict()))
            self.plan_prompts.append(user)
            return ProviderResult(json.dumps(self.plan_outputs.pop(0)))

        async def generate(self, *, system, user):
            return ProviderResult("No source evidence was selected.")

    provider = ShowcaseRepairProvider()
    monkeypatch.setattr(pipeline_module, "get_provider", lambda *_: provider)
    result = asyncio.run(
        ResearchPipeline(
            SourceStore(str(tmp_path / "sources")),
            RunStore(str(tmp_path / "runs")),
        ).run(request, "C", "fixture")
    )

    assert len(provider.plan_prompts) == 2
    repair_prompt = provider.plan_prompts[1]
    assert "task db-review" in repair_prompt
    assert 'current value=["src_planning_database_c0000"]' in repair_prompt
    assert "plain-language, subject-specific search phrases" in repair_prompt
    preservation = json.loads(
        repair_prompt.split("PRESERVATION JSON:\n", 1)[1].split("\nREQUIRED DEFINITIONS:", 1)[0]
    )
    assert preservation["db-review"] == ["goal", "domain", "depends_on", "covers_obligations", "covers_concerns"]
    assert preservation["security-review"] == [
        "goal", "domain", "depends_on", "evidence_needs", "covers_obligations", "covers_concerns"
    ]

    handoffs = [event for event in result["events"] if event["stage"] == "validated_plan_handoff"]
    if repair_adds_completeness:
        assert len(handoffs) == 1
        assert handoffs[0]["verification_valid"] is True
        assert "O-COMPLETE" in handoffs[0]["task_coverage"]["db-review"]["obligation_ids"]
        assert handoffs[0]["tasks"][0]["evidence_needs"] == ["database consistency constraints"]
        assert result["lifecycle_status"] == "COMPLETED"
    else:
        assert not handoffs
        assert result["status"] == "FAILED"
        final_verification = [
            event for event in result["events"]
            if event["stage"] == "plan_verification" and event.get("phase") == "post_repair"
        ][-1]
        assert any("O-COMPLETE" in error for error in final_verification["errors"])


@pytest.mark.parametrize("field,value", [("evidence_needs", ["database transaction boundaries"]), ("depends_on", ["access-review"])])
def test_normalization_keeps_same_coverage_with_distinct_valid_fields(field, value):
    tasks = parse_task_plan_output(repaired_payload(), REQUEST, requirements()).tasks
    other = deepcopy(tasks[0])
    other.task_id = "second-storage-review"
    setattr(other, field, value)
    normalized, removed = normalize_tasks([*tasks, other])
    assert removed == 0
    assert normalized[-1].task_id == other.task_id
    assert getattr(normalized[-1], field) == value
