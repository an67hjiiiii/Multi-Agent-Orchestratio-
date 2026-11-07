import asyncio
from dataclasses import asdict
import json

import pytest

from app.core.types import Concern, Obligation, ObligationConcernExtraction, ProviderResult, SourceChunk, Task, TaskPlan
from app.research.decomposer import (
    build_semantic_task_plan_repair_prompt,
    build_task_plan_prompt, build_task_plan_repair_prompt, task_plan_response_schema,
    decompose_plan, generate_task_plan, parse_task_plan_output,
)
from app.research.normalizer import normalize_tasks
from app.research.obligation_concern_extraction import parse_obligation_concern_output
from app.research.plan_verification import repair_preservation_contract, verify_task_plan
from app.research.pipeline import ResearchPipeline, _planner_context
from app.research import pipeline as pipeline_module
from app.storage.run_store import RunStore
from app.storage.source_store import SourceStore


def extraction():
    return ObligationConcernExtraction(
        obligations=[
            Obligation("O-API", "Review architecture design"),
            Obligation("O-DB", "Review database design"),
            Obligation("O-SEC", "Review security design"),
            Obligation("O-EVID", "Retrieve supporting planning evidence"),
            Obligation("O-PLAN", "Produce a validated implementation plan"),
            Obligation("O-KEEP", "Do not omit any identified requirement"),
            Obligation("O-OPT", "Review optional deployment constraints", False),
        ],
        concerns=[Concern("C-API", "Architecture design", "api_architecture"),
                  Concern("C-DB", "Database design", "database"),
                  Concern("C-SEC", "Security design", "security")],
    )


def task_payload():
    payload = {"tasks": [
        {"task_id": "api-review", "goal": "Review architecture design. Retrieve supporting planning evidence. Produce a validated implementation plan. Do not omit any identified requirement.", "domain": "api_architecture", "depends_on": [], "evidence_needs": ["architecture design"]},
        {"task_id": "db-review", "goal": "Review database design", "domain": "database", "depends_on": ["api-review"], "evidence_needs": ["database schema design"]},
        {"task_id": "security-review", "goal": "Review security design", "domain": "security", "depends_on": ["db-review"], "evidence_needs": ["security access controls"]},
    ]}
    for task, obligations, concerns in zip(payload["tasks"],
            [["O-API", "O-EVID", "O-PLAN", "O-KEEP"], ["O-DB"], ["O-SEC"]],
            [["C-API"], ["C-DB"], ["C-SEC"]]):
        task["covers_obligations"] = obligations
        task["covers_concerns"] = concerns
    return payload


REQUEST = "Review architecture, database and security design. Retrieve supporting planning evidence, produce a validated implementation plan. Do not omit any identified requirement."


def make_plan(payload=None):
    return parse_task_plan_output(payload or task_payload(), REQUEST, extraction())


def test_complete_plan_retains_domainless_process_coverage_and_execution_input_shape():
    plan = make_plan()
    report = verify_task_plan(plan)
    assert report.valid, report.errors
    assert report.missing_required_obligations == ()
    assert report.covered_concerns == ("C-API", "C-DB", "C-SEC")
    assert "O-KEEP" in report.task_coverage["api-review"]["obligation_ids"]
    assert report.uncovered_optional_obligations == ("O-OPT",)
    for task in plan.tasks:
        assert set(asdict(task)) == {"task_id", "goal", "domain", "depends_on", "evidence_needs", "covers_obligations", "covers_concerns"}


@pytest.mark.parametrize("constraint", [
    "Ensure no identified requirement is omitted",
    "Preserve every required item in the implementation plan",
    "Do not drop any required concern or obligation",
    "Every identified requirement must be represented in the final plan",
])
def test_plan_wide_domainless_constraint_requires_coverage_without_fake_domain(constraint):
    contract = ObligationConcernExtraction(
        obligations=[
            Obligation("O-AUTH", "Review authentication controls"),
            Obligation("O-COMPLETE", constraint),
        ]
    )
    request = f"Review authentication controls. {constraint}."
    prompt = build_task_plan_prompt(request, extraction=contract)
    assert "Keep domainless process/output O domainless" in prompt
    assert "attach it to its deliverable task" in prompt
    assert "O-COMPLETE" in prompt and constraint in prompt

    payload = {"tasks": [{
        "task_id": "auth-review",
        "goal": "Review authentication controls",
        "domain": "security",
        "depends_on": [],
        "evidence_needs": [],
        "covers_obligations": ["O-AUTH"],
        "covers_concerns": [],
    }]}
    incomplete = parse_task_plan_output(payload, request, contract)
    report = verify_task_plan(incomplete)
    assert not report.valid
    assert report.missing_required_obligations == ("O-COMPLETE",)

    payload["tasks"][0]["goal"] += ". " + constraint
    payload["tasks"][0]["covers_obligations"].append("O-COMPLETE")
    complete = parse_task_plan_output(payload, request, contract)
    report = verify_task_plan(complete)
    assert report.valid, report.errors
    normalized, removed = normalize_tasks(complete.tasks)
    assert removed == 0
    assert verify_task_plan(TaskPlan(request, contract.obligations, [], normalized)).valid


def test_planner_schema_and_prompt_separate_planning_locators_from_search_needs():
    planning_context = "[src_planning_arch_c0000] Architecture review guidance."
    prompt = build_task_plan_prompt(REQUEST, planning_context, extraction())
    evidence_section = prompt.split("INPUT JSON:\n", 1)[1]
    needs_schema = task_plan_response_schema(extraction())["properties"]["tasks"]["items"]["properties"]["evidence_needs"]

    assert "[src_planning_arch_c0000] Architecture review guidance." in evidence_section
    assert "P guides only; it adds no requirement and proves no retrieval" in prompt
    assert "short natural-language subject search needs" in prompt
    assert "never source, chunk, or Planning KB IDs" in needs_schema["description"]


def test_planning_context_prompt_representation_is_compact_and_does_not_change_selected_ids():
    hits = [
        SourceChunk(
            chunk_id="src_planning_database_c0000",
            source_id="planning_database",
            source_name="planning_database.md",
            text="Database review separates schema, query access, and transaction consistency.",
            index=0,
            score=0.42,
        )
    ]
    context = _planner_context(hits)
    assert context == (
        "src_planning_database_c0000|database:"
        "Database review separates schema, query access, and transaction consistency."
    )


def test_cross_domain_megatask_cannot_cover_independent_obligations_by_word_overlap():
    plan = TaskPlan(REQUEST, extraction().obligations, [], [Task(
        "one", "Review architecture design, database design and security design. Retrieve supporting planning evidence. Produce a validated implementation plan. Do not omit any identified requirement.",
        "security", evidence_needs=["security design"],
    )])
    report = verify_task_plan(plan)
    assert not report.valid
    assert {"O-API", "O-DB"} <= set(report.missing_required_obligations)


def test_similar_prefix_is_not_semantic_authentication_coverage():
    plan = TaskPlan("Review authentication", [Obligation("O1", "Review authentication")], [], [Task("T1", "Review authorization", "security")])
    assert not verify_task_plan(plan).valid


@pytest.mark.parametrize("coverage", [{}, {"api-review": []}, {"api-review": ["UNKNOWN"]}, {"api-review": ["O-API", "O-API"]}])
def test_explicit_missing_or_unknown_coverage_cannot_fall_back_to_text(coverage):
    report = verify_task_plan(make_plan(), coverage=coverage)
    assert not report.valid
    assert report.missing_required_obligations


@pytest.mark.parametrize("needs", [
    [],
    ["relevant evidence"],
    ["src_1234567890abcdef_c0000"],
    ["chunk_1234567890abcdef"],
    ["database schema", "src_1234567890abcdef_c0000"],
    ["O999"],
])
def test_positive_evidence_request_rejects_empty_or_placeholder_needs(needs):
    payload = task_payload()
    payload["tasks"][1]["evidence_needs"] = needs
    report = verify_task_plan(make_plan(payload))
    assert not report.valid
    assert any("db-review" in error and "evidence_needs" in error for error in report.errors)


def test_evidence_locator_is_rejected_even_without_an_evidence_request():
    plan = TaskPlan(
        "Review database consistency",
        [Obligation("O1", "Review database consistency")],
        [],
        [Task("T1", "Review database consistency", "database", evidence_needs=["src_abc123_c0000"])],
    )

    report = verify_task_plan(plan)
    assert not report.valid
    assert any("src_abc123_c0000" in error and "locator" in error for error in report.errors)


def test_evidence_needs_diagnostic_identifies_task_value_and_expected_semantic_type():
    payload = task_payload()
    payload["tasks"][1]["evidence_needs"] = ["database schema", "src_1234567890abcdef_c0000"]
    report = verify_task_plan(make_plan(payload))

    assert not report.valid
    diagnostic = next(error for error in report.errors if "db-review" in error and "evidence_needs" in error)
    assert 'current value=["database schema", "src_1234567890abcdef_c0000"]' in diagnostic
    assert "plain-language, subject-specific search phrases" in diagnostic
    assert "locator" in diagnostic


def test_simple_request_without_evidence_instruction_does_not_require_needs():
    report = verify_task_plan(TaskPlan("Review authentication", [Obligation("O1", "Review authentication")], [], [Task("T1", "Review authentication", "security")]))
    assert report.valid


@pytest.mark.parametrize("user_request", [
    "Review security and include citations.",
    "Review security and provide sources without omitting required details.",
    "Retrieve supporting evidence for security and do not omit required details.",
])
def test_explicit_citations_and_positive_evidence_clause_still_require_search_needs(user_request):
    report = verify_task_plan(TaskPlan(user_request, [], [], [Task("T1", "Review security", "security")]))
    assert not report.valid
    assert any("evidence_needs" in error for error in report.errors)


def test_negated_evidence_request_does_not_force_retrieval():
    report = verify_task_plan(TaskPlan("Review security. Do not retrieve evidence.", [], [], [Task("T1", "Review security", "security")]))
    assert report.valid


def test_typed_technical_concern_requires_evidence_even_without_domain_keyword():
    report = verify_task_plan(TaskPlan(
        "Review certificate expiry and provide citations.", [],
        [Concern("C1", "Certificate expiry", "security")],
        [Task("T1", "Review certificate expiry", "security")],
    ))
    assert not report.valid
    assert any("evidence_needs" in error for error in report.errors)


@pytest.mark.parametrize("dependencies", [["Review architecture design"], ["missing"], ["db-review"], ["api-review", "api-review"]])
def test_dependency_name_unknown_self_and_duplicate_rejected(dependencies):
    payload = task_payload()
    payload["tasks"][1]["depends_on"] = dependencies
    with pytest.raises(ValueError):
        make_plan(payload)


def test_cyclic_dependency_rejected():
    payload = task_payload()
    payload["tasks"][0]["depends_on"] = ["security-review"]
    with pytest.raises(ValueError, match="cycle"):
        make_plan(payload)


@pytest.mark.parametrize("raw", ['{"tasks":[],"tasks":[]}', '{"tasks":[{"task_id":"A","task_id":"B"}]}', '<think>reasoning</think>{"tasks":[]}'])
def test_ambiguous_or_contaminated_plan_json_rejected(raw):
    with pytest.raises(ValueError):
        parse_task_plan_output(raw)


def test_extraction_duplicate_json_fields_rejected():
    with pytest.raises(ValueError, match="duplicate JSON field"):
        parse_obligation_concern_output('{"obligations":[],"concerns":[],"concerns":[]}')


@pytest.mark.parametrize("mutation", ["general", "missing_goal", "duplicate_id", "invalid_needs", "unknown_coverage"])
def test_invalid_domain_shape_ids_and_unsupported_coverage_rejected(mutation):
    payload = task_payload()
    if mutation == "general":
        payload["tasks"][0]["domain"] = "general"
    elif mutation == "missing_goal":
        del payload["tasks"][0]["goal"]
    elif mutation == "duplicate_id":
        payload["tasks"][1]["task_id"] = payload["tasks"][0]["task_id"]
    elif mutation == "invalid_needs":
        payload["tasks"][0]["evidence_needs"] = None
    else:
        payload["tasks"][0]["covers_obligations"] = ["UNKNOWN"]
    with pytest.raises(ValueError):
        make_plan(payload)


def test_real_adapter_schema_is_shared_by_initial_parse_and_semantic_repair(monkeypatch):
    from app.providers.ollama import OllamaProvider
    from app.research.registry import REGISTRY

    captured = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            captured.append(json)
            output = task_payload()
            if len(captured) == 1:
                output["tasks"][0]["domain"] = "general"

            class Response:
                def raise_for_status(self):
                    pass

                def json(self):
                    import json as codec
                    return {"message": {"content": codec.dumps(output)}}

            return Response()

    monkeypatch.setattr("app.providers.ollama.httpx.AsyncClient", Client)

    async def run():
        provider = OllamaProvider(model="qwen3:4b")
        result = await decompose_plan(provider, REQUEST, extraction=extraction())
        assert result.plan is not None and result.repair_attempted
        await generate_task_plan(
            provider, user="Correct the missing process requirement.",
            extraction=extraction(),
        )

    asyncio.run(run())
    assert len(captured) == 3
    for payload in captured:
        assert payload["format"] == task_plan_response_schema(extraction())
        assert "required definition verbatim" not in payload["messages"][0]["content"]
        assert payload["format"]["properties"]["tasks"]["items"]["properties"]["domain"]["enum"] == list(REGISTRY)
        assert payload["format"]["properties"]["tasks"]["items"]["properties"]["covers_obligations"]["items"]["enum"] == [
            item.obligation_id for item in extraction().obligations
        ]


def test_long_repair_feedback_preserves_exact_obligation_and_dependency_diagnostics():
    diagnostics = "missing obligation " + "O-API " * 120 + "; unknown dependency db-review -> absent-task"
    prompt = build_task_plan_repair_prompt(REQUEST, json.dumps(task_payload()), diagnostics, extraction=extraction(), missing_obligation_ids=("O-KEEP",))
    assert diagnostics in prompt
    plan_input = json.loads(prompt.split("INPUT: ", 1)[1])
    assert plan_input["required_obligations"]["O-KEEP"] == "Do not omit any identified requirement"


def test_semantic_repair_prompt_contains_only_current_plan_diagnostics_and_needed_definitions():
    plan = make_plan()
    diagnostics = [
        "missing required obligation coverage: O-KEEP",
        "missing concern coverage: C-SEC",
    ]

    prompt = build_semantic_task_plan_repair_prompt(
        plan,
        diagnostics,
        missing_obligation_ids=("O-KEEP",),
        missing_concern_ids=("C-SEC",),
    )

    current_plan = json.loads(
        prompt.split("CURRENT TASK PLAN:\n", 1)[1].split("\nVERIFIER DIAGNOSTICS:", 1)[0]
    )
    assert current_plan == {
        "tasks": [
            {
                "task_id": task.task_id,
                "goal": task.goal,
                "domain": task.domain,
                "depends_on": task.depends_on,
                "evidence_needs": task.evidence_needs,
                "covers_obligations": task.covers_obligations,
                "covers_concerns": task.covers_concerns,
            }
            for task in plan.tasks
        ]
    }
    definition_block = prompt.split("REQUIRED DEFINITIONS:\n", 1)[1]
    assert "O-KEEP (required=true): Do not omit any identified requirement" in definition_block
    assert "C-SEC (domain=security): Security design" in definition_block
    assert "O-API" not in definition_block
    assert "C-API" not in definition_block
    diagnostics_text = prompt.split("VERIFIER DIAGNOSTICS:\n", 1)[1].split("\nPRESERVATION JSON:", 1)[0]
    assert diagnostics_text.splitlines() == diagnostics
    assert "CURRENT REQUEST:" not in prompt
    assert "PLANNING EVIDENCE" not in prompt
    assert "OUTPUT PROTOCOL" not in prompt
    assert len(prompt) < 4000


def test_semantic_repair_identifies_bad_evidence_need_and_locks_valid_fields():
    plan = make_plan()
    plan.tasks[1].evidence_needs = ["database schema", "src_1234567890abcdef_c0000"]
    report = verify_task_plan(plan)
    preservation = repair_preservation_contract(plan, report)
    prompt = build_semantic_task_plan_repair_prompt(
        plan, report.errors, preservation=preservation
    )

    assert 'current value=["database schema", "src_1234567890abcdef_c0000"]' in prompt
    assert "replace only invalid values" in prompt
    assert "plain-language, subject-specific search phrases" in prompt
    locks = json.loads(prompt.split("PRESERVATION JSON:\n", 1)[1].split("\nREQUIRED DEFINITIONS:", 1)[0])
    assert locks["db-review"] == ["goal", "domain", "depends_on", "covers_obligations", "covers_concerns"]
    assert locks["api-review"] == ["goal", "domain", "depends_on", "evidence_needs", "covers_obligations", "covers_concerns"]


class PlanningFixture:
    name = "deterministic-planning"
    model = "fixture"
    supports_per_call_output_tokens = True

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.plan_calls = 0
        self.prompts = []
        self.plan_schemas = []
        self.output_budgets = []

    async def generate(self, *, system, user):
        if "OBLIGATION_CONCERN_EXTRACTOR" in system:
            return ProviderResult(json.dumps(extraction().to_dict()))
        if "TASK_PLAN_BUILDER" in system:
            self.plan_calls += 1
            self.prompts.append(user)
            return ProviderResult(json.dumps(self.outputs.pop(0)))
        if "SYNTHESIZER" in system:
            return ProviderResult("No corpus evidence in isolated test.")
        raise AssertionError("Worker must not be invoked without evidence in planning-only fixture")

    async def generate_structured(self, *, system, user, response_schema, max_output_tokens=None):
        if "OBLIGATION_CONCERN_EXTRACTOR" in system:
            return ProviderResult(json.dumps(extraction().to_dict()))
        assert "TASK_PLAN_BUILDER" in system
        self.plan_calls += 1
        self.prompts.append(user)
        self.plan_schemas.append(response_schema)
        self.output_budgets.append(max_output_tokens)
        return ProviderResult(json.dumps(self.outputs.pop(0)))


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_one_semantic_repair_revalidates_all_coverage_before_handoff(tmp_path, monkeypatch, repair_succeeds):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "dev")
    monkeypatch.setenv("MAX_OUTPUT_TOKENS", "700")
    monkeypatch.setenv("TASK_PLAN_MAX_OUTPUT_TOKENS", "900")
    invalid = task_payload()
    invalid["tasks"][0]["goal"] = "Review architecture design"
    provider = PlanningFixture([invalid, task_payload() if repair_succeeds else invalid])
    monkeypatch.setattr(pipeline_module, "get_provider", lambda *_: provider)
    run = asyncio.run(ResearchPipeline(SourceStore(str(tmp_path / "sources")), RunStore(str(tmp_path / "runs"))).run(REQUEST, "C", "fixture"))
    assert provider.plan_calls == 2
    assert provider.output_budgets == [900, 900]
    assert provider.plan_schemas == [task_plan_response_schema(extraction())] * 2
    repairs = [event for event in run["events"] if event["stage"] == "planning_repair"]
    assert len(repairs) == 1 and repairs[0]["attempt"] == 1
    assert "O-KEEP" in provider.prompts[-1]
    handoffs = [event for event in run["events"] if event["stage"] == "validated_plan_handoff"]
    if repair_succeeds:
        assert handoffs and handoffs[0]["verification_valid"]
        api_task = next(task for task in handoffs[0]["tasks"] if task["domain"] == "api_architecture")
        assert handoffs[0]["task_coverage"][api_task["task_id"]]["obligation_ids"]
        assert run["status"] != "FAILED"
        assert all(task["evidence_needs"] for task in handoffs[0]["tasks"])
    else:
        assert not handoffs and run["status"] == "FAILED"
        assert not any(event["stage"] == "task_retrieval" for event in run["events"])


def test_semantic_definition_repair_retains_subject_action_and_preservation(tmp_path, monkeypatch):
    from copy import deepcopy
    from app.research.plan_verification import validate_repaired_plan

    contract = ObligationConcernExtraction(
        [Obligation("scope", "Review API limits"),
         Obligation("ordering", "Determine their dependencies"),
         Obligation("retention", "Do not omit any identified constraint")],
        [Concern("limit", "API limits", "api_architecture")],
    )
    request = "Review API limits, determine their dependencies and do not omit any identified constraint."
    initial = {"tasks": [{
        "task_id": "boundary", "goal": "Review API limits",
        "domain": "api_architecture", "depends_on": [], "evidence_needs": ["API limit contract"],
        "covers_obligations": ["scope", "ordering", "retention"], "covers_concerns": ["limit"],
    }]}
    plan = parse_task_plan_output(initial, request, contract)
    before = verify_task_plan(plan)
    assert set(before.missing_required_obligations) == {"ordering", "retention"}
    repaired = deepcopy(initial)
    repaired["tasks"][0]["goal"] += "; Determine dependencies for identified obligations; Preserve every identified constraint"
    assert validate_repaired_plan(plan, parse_task_plan_output(repaired, request, contract)).valid

    class DefinitionProvider(PlanningFixture):
        async def generate_structured(self, *, system, user, response_schema, max_output_tokens=None):
            if "OBLIGATION_CONCERN_EXTRACTOR" in system:
                return ProviderResult(json.dumps(contract.to_dict()))
            assert "required definition verbatim" not in system
            if self.plan_calls:
                assert "Determine their dependencies" in user
                assert "Do not omit any identified constraint" in user
            return await super().generate_structured(system=system, user=user,
                response_schema=response_schema, max_output_tokens=max_output_tokens)

    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "dev")
    provider = DefinitionProvider([initial, repaired])
    monkeypatch.setattr(pipeline_module, "get_provider", lambda *_: provider)
    run = asyncio.run(ResearchPipeline(SourceStore(str(tmp_path / "sources")), RunStore(str(tmp_path / "runs"))).run(request, "C", "fixture"))
    assert provider.plan_calls == 2
    repair = next(event for event in run["events"] if event["stage"] == "planning_repair")
    assert repair["attempt"] == 1 and repair["accepted"]
    handoff = next(event for event in run["events"] if event["stage"] == "validated_plan_handoff")
    assert handoff["verification_valid"]
    assert set(handoff["task_coverage"]["boundary"]["obligation_ids"]) == {"scope", "ordering", "retention"}
