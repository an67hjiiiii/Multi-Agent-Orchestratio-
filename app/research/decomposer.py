from __future__ import annotations
import json
import re
from copy import deepcopy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.core.graph import validate_tasks
from app.core.structured_output import decode_structured_json
from app.core.types import (
    ObligationConcernExtraction,
    RunMetrics,
    Task,
    TaskPlan,
)
from app.research.registry import REGISTRY, validate_domain


def _extract_json(text: str) -> dict:
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError("Planner did not return JSON")
        return json.loads(m.group(0))

async def decompose(provider, query: str, planning_context: str, metrics: RunMetrics) -> list[Task]:
    system = "TASK_DECOMPOSER. Return JSON only. Preserve atomic obligations and dependencies. Do not invent requirements."
    user = f"USER REQUEST:\n{query}\n\nPLANNING CONTEXT:\n{planning_context}\n\nSchema: {{\"tasks\":[{{\"id\":\"T1\",\"goal\":\"...\",\"domain\":\"security|database|api_architecture\",\"depends_on\":[],\"evidence_needs\":[]}}]}}"
    result = await provider.generate(system=system, user=user)
    metrics.add_usage(result.usage)
    obj = _extract_json(result.text)
    tasks = []
    for i, raw in enumerate(obj.get("tasks") or []):
        tasks.append(Task(
            task_id=str(raw.get("id") or f"T{i+1}"),
            goal=str(raw.get("goal") or query),
            domain=str(raw.get("domain") or "api_architecture"),
            depends_on=[str(x) for x in raw.get("depends_on") or []],
            evidence_needs=[str(x) for x in raw.get("evidence_needs") or []],
        ))
    return tasks or [Task(task_id="T1", goal=query)]


# Group A planning contracts.  The legacy ``decompose`` function above remains
# list[Task]-compatible for the existing execution pipeline.  These bounded
# helpers provide the structured Sprint 3 planning seam without moving plan
# verification, normalization, workers, dispatch, or execution into this file.
CANONICAL_TASK_DOMAINS = tuple(REGISTRY)
_DOMAIN_HINTS = {
    "security": (
        "security",
        "auth",
        "authentication",
        "authorization",
        "jwt",
        "token",
        "permission",
        "identity",
        "login",
        "session",
        "đăng nhập",
        "phân quyền",
    ),
    "database": (
        "database",
        "db",
        "schema",
        "query",
        "sql",
        "index",
        "transaction",
        "consistency",
        "table",
        "dữ liệu",
        "truy vấn",
    ),
    "api_architecture": (
        "api",
        "endpoint",
        "rest",
        "service",
        "architecture",
        "integration",
        "contract",
        "response",
        "kiến trúc",
        "giao diện api",
    ),
}
TASK_PLAN_SCHEMA = (
    '{"tasks":[{"task_id":"T1","goal":"...",'
    f'"domain":"{"|".join(CANONICAL_TASK_DOMAINS)}",'
    '"depends_on":[],"evidence_needs":["subject-specific search phrase"],'
    '"covers_obligations":[],"covers_concerns":[]}]}'
)
# Stable public alias for callers that used the schema-oriented name.
TASK_PLAN_JSON_SCHEMA = TASK_PLAN_SCHEMA
TASK_PLAN_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "tasks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "minLength": 1},
                    "goal": {"type": "string", "minLength": 1},
                    "domain": {"type": "string", "enum": list(CANONICAL_TASK_DOMAINS)},
                    "depends_on": {"type": "array", "items": {"type": "string", "minLength": 1}},
                    "evidence_needs": {
                        "type": "array",
                        "description": "Plain-language subject search phrases; never source, chunk, or Planning KB IDs.",
                        "items": {"type": "string", "minLength": 1},
                    },
                    "covers_obligations": {"type": "array", "uniqueItems": True, "items": {"type": "string", "minLength": 1}},
                    "covers_concerns": {"type": "array", "uniqueItems": True, "items": {"type": "string", "minLength": 1}},
                },
                "required": ["task_id", "goal", "domain", "depends_on", "evidence_needs", "covers_obligations", "covers_concerns"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["tasks"],
    "additionalProperties": False,
}
PLANNER_SYSTEM_PROMPT = (
    "TASK_PLAN_BUILDER. Return one concise JSON object matching the supplied "
    "schema. Preserve request meaning. Return JSON only; no prose or extra fields."
)
TASK_PLAN_PROMPT_VERSION = "task-plan-compact-semantic-budget-v9"
_TASK_ROOT_FIELDS = frozenset({"tasks"})
_TASK_FIELDS = frozenset(
    {"task_id", "id", "goal", "domain", "depends_on", "evidence_needs", "covers_obligations", "covers_concerns"}
)


def task_plan_response_schema(extraction: ObligationConcernExtraction | None = None) -> dict:
    schema = deepcopy(TASK_PLAN_RESPONSE_SCHEMA)
    if extraction is not None:
        fields = schema["properties"]["tasks"]["items"]["properties"]
        for name, ids in (
            ("covers_obligations", [item.obligation_id for item in extraction.obligations]),
            ("covers_concerns", [item.concern_id for item in extraction.concerns]),
        ):
            if ids:
                fields[name]["items"]["enum"] = ids
            else:
                fields[name]["maxItems"] = 0
    return schema


@dataclass(frozen=True)
class RequestUnderstanding:
    """Bounded request understanding used to seed planning and routing."""

    request: str
    normalized_request: str
    domains: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request,
            "normalized_request": self.normalized_request,
            "domains": list(self.domains),
        }


@dataclass
class PlanningResult:
    """Outcome of one plan generation plus at most one bounded repair."""

    request: str
    plan: TaskPlan | None = None
    status: str = "FAILED"
    warnings: list[str] = field(default_factory=list)
    repair_attempted: bool = False

    @property
    def tasks(self) -> list[Task]:
        """Expose the plan tasks without making execution part of planning."""

        return list(self.plan.tasks) if self.plan is not None else []


# Compatibility name for clients that use the decomposition-result wording.
DecompositionResult = PlanningResult


def _non_empty_request(request: str) -> str:
    if not isinstance(request, str) or not request.strip():
        raise ValueError("request must be a non-empty string")
    return request.strip()


def _contains_hint(text: str, hint: str) -> bool:
    if " " in hint:
        return hint in text
    return re.search(rf"(?<![\w]){re.escape(hint)}(?![\w])", text) is not None


def detect_domains(request: str) -> list[str]:
    """Return canonical domains explicitly signalled by the current request."""

    text = _non_empty_request(request).casefold()
    return [
        domain
        for domain in CANONICAL_TASK_DOMAINS
        if any(_contains_hint(text, hint) for hint in _DOMAIN_HINTS[domain])
    ]


def understand_request(request: str) -> RequestUnderstanding:
    """Normalize the request and detect only domains named by its text."""

    normalized = " ".join(_non_empty_request(request).split())
    return RequestUnderstanding(
        request=request,
        normalized_request=normalized,
        domains=tuple(detect_domains(normalized)),
    )


def _format_requirements(
    extraction: ObligationConcernExtraction | None,
) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
    if extraction is None:
        return {}, {}, {}
    required_obligations = {
        item.obligation_id: item.description
        for item in extraction.obligations
        if item.required
    }
    optional_obligations = {
        item.obligation_id: item.description
        for item in extraction.obligations
        if not item.required
    }
    concerns = {
        item.concern_id: {"text": item.description, "domain": item.domain}
        for item in extraction.concerns
    }
    return required_obligations, optional_obligations, concerns


def build_task_plan_prompt(
    request: str,
    planning_context: str = "",
    extraction: ObligationConcernExtraction | None = None,
) -> str:
    """Build the bounded task-plan prompt from request-owned inputs."""

    understanding = understand_request(request)
    required_obligations, optional_obligations, concerns = _format_requirements(extraction)
    input_contract = {
        "request": understanding.normalized_request,
        "required_obligations": required_obligations,
        "optional_obligations": optional_obligations,
        "concerns": concerns,
        "planning_context": [
            line.strip() for line in planning_context.splitlines() if line.strip()
        ],
    }
    return (
        "RULES:\n"
        "- Cover every required_obligations key and every concerns key in the matching coverage arrays; optional O may be used without promoting it. Use only supplied O/C IDs. IDs alone are not coverage: goals retain full subject/action/constraint/polarity.\n"
        "- Match technical subjects to security, database or api_architecture; preserve concern domains. Keep domainless process/output O domainless and attach it to its deliverable task without inventing a domain or evidence need.\n"
        "- Use only request-stated dependency edges/direction; depends_on are exact task IDs. No invented ordering.\n"
        "- If support is requested, technical tasks need short natural-language subject search needs based on goal/P. No locator IDs, placeholders or guessed facts. P guides only; it adds no requirement and proves no retrieval.\n"
        "- Input maps O IDs to text and C IDs to text/domain; P rows are ID|name:rule. No fixed task count. Concise goals/needs. JSON only; no reasoning/prose.\n\n"
        "INPUT JSON:\n"
        f"{json.dumps(input_contract, ensure_ascii=False, separators=(',', ':'))}"
    )


def _decode_task_plan_payload(payload: Mapping[str, Any] | str) -> Mapping[str, Any]:
    if isinstance(payload, Mapping):
        return payload
    if not isinstance(payload, str) or not payload.strip():
        raise ValueError("task plan output must be a JSON object")
    text = payload.strip()
    try:
        decoded = decode_structured_json(text)
    except json.JSONDecodeError:
        raise ValueError("task plan output must be exactly one JSON object") from None
    if not isinstance(decoded, Mapping):
        raise ValueError("task plan output must be a JSON object")
    return decoded


def _validate_task_item_fields(raw: Mapping[str, Any], index: int) -> None:
    unsupported = [str(key) for key in raw if key not in _TASK_FIELDS]
    if unsupported:
        raise ValueError(
            f"task {index} contains unsupported fields: "
            + ", ".join(sorted(unsupported))
        )


def _required_string(raw: Mapping[str, Any], key: str, index: int) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"task {index}.{key} must be a non-empty string")
    return value


def _string_list(raw: Mapping[str, Any], key: str, index: int) -> list[str]:
    if key not in raw:
        raise ValueError(f"task {index} must include {key} as a list")
    value = raw[key]
    if not isinstance(value, list):
        raise ValueError(f"task {index}.{key} must be a list")
    values: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"task {index}.{key} must contain non-empty strings")
        values.append(item)
    if len(values) != len(set(values)):
        raise ValueError(f"task {index}.{key} contains duplicate entries")
    return values


def parse_task_plan_output(
    payload: Mapping[str, Any] | str,
    request: str = "",
    extraction: ObligationConcernExtraction | None = None,
) -> TaskPlan:
    """Parse a strict task-only envelope into the existing ``TaskPlan`` contract."""

    obj = _decode_task_plan_payload(payload)
    unsupported = [str(key) for key in obj if key not in _TASK_ROOT_FIELDS]
    if unsupported:
        raise ValueError(
            "task plan contains unsupported root fields: "
            + ", ".join(sorted(unsupported))
        )
    if "tasks" not in obj:
        raise ValueError("task plan must contain a tasks list")
    raw_tasks = obj["tasks"]
    if not isinstance(raw_tasks, list):
        raise ValueError("task plan tasks must be a list")
    if not raw_tasks:
        raise ValueError("task plan tasks must contain at least one task")

    tasks: list[Task] = []
    for index, raw in enumerate(raw_tasks):
        if not isinstance(raw, Mapping):
            raise ValueError(f"task {index} must be an object")
        _validate_task_item_fields(raw, index)
        if "id" in raw and "task_id" in raw:
            raise ValueError(f"task {index} must use only one task ID field")
        id_key = "task_id" if "task_id" in raw else "id"
        identifier = _required_string(raw, id_key, index)
        goal = _required_string(raw, "goal", index)
        domain = _required_string(raw, "domain", index)
        try:
            validate_domain(domain)
        except ValueError as exc:
            raise ValueError(f"task {index}.domain: {exc}") from exc
        tasks.append(
            Task(
                task_id=identifier,
                goal=goal,
                domain=domain,
                depends_on=_string_list(raw, "depends_on", index),
                evidence_needs=_string_list(raw, "evidence_needs", index),
                covers_obligations=(
                    _string_list(raw, "covers_obligations", index) if "covers_obligations" in raw
                    else [] if extraction is not None else None
                ),
                covers_concerns=(
                    _string_list(raw, "covers_concerns", index) if "covers_concerns" in raw
                    else [] if extraction is not None else None
                ),
            )
        )
    if extraction is not None:
        allowed = {
            "covers_obligations": {item.obligation_id for item in extraction.obligations},
            "covers_concerns": {item.concern_id for item in extraction.concerns},
        }
        for task in tasks:
            for name, ids in allowed.items():
                if set(getattr(task, name) or []) - ids:
                    raise ValueError(f"task {task.task_id}.{name} contains unknown IDs")
    validate_tasks(tasks)
    return TaskPlan(
        request=request,
        obligations=list(extraction.obligations) if extraction else [],
        concerns=list(extraction.concerns) if extraction else [],
        tasks=tasks,
    )


parse_task_plan = parse_task_plan_output


def build_task_plan_repair_prompt(
    request: str,
    previous_output: str,
    error: str,
    planning_context: str = "",
    extraction: ObligationConcernExtraction | None = None,
    *,
    missing_concern_ids: tuple[str, ...] = (),
    missing_obligation_ids: tuple[str, ...] = (),
    preservation: dict | None = None,
) -> str:
    """Request one bounded correction without widening the planning scope."""
    required_obligations, optional_obligations, concerns = _format_requirements(extraction)
    valid_tasks = _complete_task_prefix(previous_output)
    input_contract = {
        "request": " ".join(request.split()),
        "required_obligations": required_obligations,
        "optional_obligations": optional_obligations,
        "concerns": concerns,
        "planning_context": [line.strip() for line in planning_context.splitlines() if line.strip()],
        "valid_partial_tasks": valid_tasks,
    }
    preserve = _compact_preservation(preservation)
    return (
        "Repair the invalid/incomplete plan. Return the complete compact JSON object per schema. "
        "Keep every valid partial task and field; restore all required/concern IDs and meanings. "
        "Use only canonical domains: security, database or api_architecture; keep exact request-stated dependency edges and natural-language subject search needs; "
        "never use context/source IDs as evidence_needs. Change only what is needed; invent nothing.\n"
        f"PARSE ERROR: {error}\n"
        f"PRESERVE: {json.dumps(preserve, ensure_ascii=False, separators=(',', ':'))}\n"
        f"INPUT: {json.dumps(input_contract, ensure_ascii=False, separators=(',', ':'))}"
    )


def _complete_task_prefix(previous_output: str) -> list[dict[str, Any]]:
    """Keep only complete task objects from an invalid/truncated JSON prefix."""

    try:
        decoded = json.loads(previous_output)
        tasks = decoded.get("tasks", []) if isinstance(decoded, Mapping) else []
        return [dict(task) for task in tasks if isinstance(task, Mapping)]
    except (TypeError, ValueError):
        pass

    match = re.search(r'"tasks"\s*:\s*\[', previous_output)
    if match is None:
        return []
    tasks: list[dict[str, Any]] = []
    depth = 0
    in_string = False
    escaped = False
    start = None
    for index in range(match.end(), len(previous_output)):
        char = previous_output[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{" and depth == 0:
            start = index
            depth = 1
        elif char == "{" and depth > 0:
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    task = json.loads(previous_output[start:index + 1])
                except ValueError:
                    task = None
                if isinstance(task, dict):
                    tasks.append(task)
                start = None
        elif char == "]" and depth == 0:
            break
    return tasks


def _compact_preservation(preservation: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """Name locked fields; their actual values are already in the plan/input."""

    if not isinstance(preservation, Mapping):
        return {}
    field_names = {
        "goal_must_retain": "goal",
        "domain": "domain",
        "depends_on": "depends_on",
        "evidence_needs": "evidence_needs",
        "covers_obligations": "covers_obligations",
        "covers_concerns": "covers_concerns",
    }
    compact: dict[str, list[str]] = {}
    for lock in preservation.get("preserve_tasks", []):
        if not isinstance(lock, Mapping) or not isinstance(lock.get("task_id"), str):
            continue
        compact[lock["task_id"]] = [field for key, field in field_names.items() if key in lock]
    return compact


def build_semantic_task_plan_repair_prompt(
    plan: TaskPlan,
    verifier_diagnostics: Sequence[str],
    *,
    missing_obligation_ids: Sequence[str] = (),
    missing_concern_ids: Sequence[str] = (),
    preservation: Mapping[str, Any] | None = None,
) -> str:
    """Build a compact, evidence-bounded repair for a parsed TaskPlan.

    The canonical JSON Schema is sent separately through the provider's
    structured ``format`` field.  Only the parsed plan, exact verifier errors,
    and definitions for requirements that need repair belong in this prompt.
    """

    task_plan = {
        "tasks": [
            {
                "task_id": task.task_id,
                "goal": task.goal,
                "domain": task.domain,
                "depends_on": list(task.depends_on),
                "evidence_needs": list(task.evidence_needs),
                "covers_obligations": list(task.covers_obligations or []),
                "covers_concerns": list(task.covers_concerns or []),
            }
            for task in plan.tasks
        ]
    }
    missing_obligations = set(missing_obligation_ids)
    missing_concerns = set(missing_concern_ids)
    definitions = []
    for obligation in plan.obligations:
        if obligation.obligation_id in missing_obligations:
            definitions.append(
                f"{obligation.obligation_id} (required={str(obligation.required).lower()}): "
                f"{obligation.description}"
            )
    for concern in plan.concerns:
        if concern.concern_id in missing_concerns:
            definitions.append(
                f"{concern.concern_id} (domain={concern.domain}): "
                f"{concern.description}"
            )

    diagnostics = "\n".join(dict.fromkeys(verifier_diagnostics)) or "none"
    definition_block = "\n".join(definitions) or "none"
    evidence_need_feedback = ""
    if any("evidence_needs" in item for item in verifier_diagnostics):
        evidence_need_feedback = (
            "EVIDENCE_NEEDS: For diagnosed tasks replace only invalid values with concise "
            "plain-language, subject-specific search phrases; no source/chunk/Planning KB IDs. "
            "Keep every other value.\n"
        )
    compact_preservation = _compact_preservation(preservation)
    requirement_ids = {
        "required_obligation_ids": [item.obligation_id for item in plan.obligations if item.required],
        "concern_ids": [item.concern_id for item in plan.concerns],
    }
    return (
        "Fix only diagnosed fields and return the complete concise plan per schema. Preserve all other values, task IDs, "
        "dependency edges, coverage and requirement polarity; invent nothing.\n"
        f"{evidence_need_feedback}"
        f"REQUIRED IDS: {json.dumps(requirement_ids, separators=(',', ':'))}\n"
        "CURRENT TASK PLAN:\n"
        f"{json.dumps(task_plan, ensure_ascii=False, separators=(',', ':'))}\n"
        "VERIFIER DIAGNOSTICS:\n"
        f"{diagnostics}\n"
        "PRESERVATION JSON:\n"
        f"{json.dumps(compact_preservation, separators=(',', ':'))}\n"
        f"REQUIRED DEFINITIONS:\n{definition_block}"
    )


def _safe_warning(error: BaseException) -> str:
    message = str(error).strip() or type(error).__name__
    message = re.sub(
        r"(?i)(token|password|secret|api[_ -]?key)\s*[:=]\s*\S+",
        r"\1=<redacted>",
        message,
    )
    return f"{type(error).__name__}: {message[:300]}"


async def generate_task_plan(
    provider: Any,
    *,
    user: str,
    extraction: ObligationConcernExtraction | None = None,
    max_output_tokens: int | None = None,
):
    structured = getattr(provider, "generate_structured", None)
    if callable(structured):
        kwargs = {
            "system": PLANNER_SYSTEM_PROMPT,
            "user": user,
            "response_schema": task_plan_response_schema(extraction),
        }
        if (
            max_output_tokens is not None
            and getattr(provider, "supports_per_call_output_tokens", False)
        ):
            kwargs["max_output_tokens"] = max_output_tokens
        return await structured(**kwargs)
    # Keep scripted test providers compatible; live Ollama uses structured output.
    return await provider.generate(system=PLANNER_SYSTEM_PROMPT, user=user)


async def decompose_plan(
    provider: Any,
    request: str,
    planning_context: str = "",
    metrics: RunMetrics | None = None,
    *,
    extraction: ObligationConcernExtraction | None = None,
    max_repairs: int = 1,
    max_output_tokens: int | None = None,
) -> PlanningResult:
    """Build a TaskPlan with one bounded invalid-output repair at most."""

    if max_repairs not in (0, 1):
        raise ValueError("max_repairs must be 0 or 1")
    metrics = metrics or RunMetrics()
    try:
        understanding = understand_request(request)
    except ValueError as error:
        return PlanningResult(request=str(request), warnings=[_safe_warning(error)])

    prompt = build_task_plan_prompt(
        understanding.normalized_request, planning_context, extraction
    )
    try:
        result = await generate_task_plan(
            provider,
            user=prompt,
            extraction=extraction,
            max_output_tokens=max_output_tokens,
        )
        metrics.add_usage(result.usage)
    except Exception as error:
        return PlanningResult(
            request=understanding.normalized_request,
            warnings=[_safe_warning(error)],
        )

    try:
        plan = parse_task_plan_output(
            result.text, understanding.normalized_request, extraction
        )
        return PlanningResult(
            request=understanding.normalized_request,
            plan=plan,
            status="COMPLETE",
        )
    except (TypeError, ValueError) as first_error:
        if max_repairs == 0:
            return PlanningResult(
                request=understanding.normalized_request,
                warnings=[_safe_warning(first_error)],
            )
        repair_prompt = build_task_plan_repair_prompt(
            understanding.normalized_request,
            str(getattr(result, "text", "")),
            str(first_error),
            planning_context,
            extraction,
        )
        try:
            repaired = await generate_task_plan(
                provider,
                user=repair_prompt,
                extraction=extraction,
                max_output_tokens=max_output_tokens,
            )
            metrics.add_usage(repaired.usage)
            plan = parse_task_plan_output(
                repaired.text, understanding.normalized_request, extraction
            )
        except Exception as second_error:
            return PlanningResult(
                request=understanding.normalized_request,
                warnings=[_safe_warning(first_error), _safe_warning(second_error)],
                repair_attempted=True,
            )
        return PlanningResult(
            request=understanding.normalized_request,
            plan=plan,
            status="COMPLETE",
            repair_attempted=True,
        )


# Descriptive alias for callers that use the planning rather than decomposition
# vocabulary.  It remains bounded by ``decompose_plan``'s single repair.
build_task_plan = decompose_plan
