from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from app.research.registry import REGISTRY, validate_domain
from app.research.decomposer import detect_domains
from app.core.structured_output import decode_structured_json

from app.core.types import (
    Concern,
    Obligation,
    ObligationConcernExtraction,
    RunMetrics,
)


EXTRACTION_PROMPT_VERSION = "extract-v6-fail-closed-domainless-completeness"
EXTRACTION_SYSTEM_PROMPT = (
    "OBLIGATION_CONCERN_EXTRACTOR. Return exactly one JSON object containing "
    f"obligations and concerns. Contract={EXTRACTION_PROMPT_VERSION}. "
    "Extract independently checkable requirements, not a summary of the request. "
    "Separate technical subjects from process and output instructions; "
    "an explicit completeness or no-omission constraint is a distinct required "
    "domainless obligation, only when the request states it. "
    "do not invent requirements, return tasks, or add unsupported fields."
)
EXTRACTION_SCHEMA = (
    '{"obligations":[{"obligation_id":"O1","description":"...",'
    '"required":true}],'
    '"concerns":[{"concern_id":"C1","description":"...",'
    f'"domain":"{"|".join(REGISTRY)}"}}]}}'
)
EXTRACTION_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "obligations": {
            "description": (
                "Explicit actions, outputs and process constraints. An explicit universal "
                "completeness/no-omission constraint is a distinct domainless obligation with required=true; "
                "never synthesize it when absent."
            ),
            "type": "array",
            "items": {
                "type": "object",
                "description": "One explicit request-derived obligation; preserve required meaning.",
                "properties": {
                    "obligation_id": {"type": "string", "minLength": 1},
                    "description": {"type": "string", "minLength": 1},
                    "required": {"type": "boolean"},
                },
                "required": ["obligation_id", "description", "required"],
                "additionalProperties": False,
            },
        },
        "concerns": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "concern_id": {"type": "string", "minLength": 1},
                    "description": {"type": "string", "minLength": 1},
                    "domain": {"type": "string", "enum": list(REGISTRY)},
                },
                "required": ["concern_id", "description", "domain"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["obligations", "concerns"],
    "additionalProperties": False,
}
_ROOT_FIELDS = frozenset({"obligations", "concerns"})
_OBLIGATION_FIELDS = frozenset({"obligation_id", "description", "required"})
_CONCERN_FIELDS = frozenset({"concern_id", "description", "domain"})

_COMPLETENESS_SUBJECT = re.compile(
    r"\b(?:requirements?|obligations?|concerns?|constraints?|items?|criteria|findings?)\b",
    re.IGNORECASE,
)
_COMPLETENESS_ACTION = re.compile(
    r"\b(?:omit(?:ted|ting|s)?|drop(?:ped|ping|s)?|exclude(?:d|s|ing)?|"
    r"leave\s+out|left\s+out|represent(?:ed|s|ing)?|preserve(?:d|s|ing)?|"
    r"retain(?:ed|s|ing)?|cover(?:ed|s|ing)?|include(?:d|s|ing)?|"
    r"account(?:ed\s+for)?|lose|lost|losing|satisf(?:y|ies|ied|ying)|address(?:ed|es|ing)?)\b",
    re.IGNORECASE,
)
_UNIVERSAL_QUANTIFIER = re.compile(r"\b(?:all|every|each|any|no|required)\b", re.IGNORECASE)


def _is_plan_wide_completeness_constraint(text: str) -> bool:
    """Recognize universal preservation/coverage clauses without matching negatives generally."""

    return bool(
        _UNIVERSAL_QUANTIFIER.search(text)
        and _COMPLETENESS_SUBJECT.search(text)
        and _COMPLETENESS_ACTION.search(text)
    )


def _explicit_completeness_domains(request: str) -> set[str]:
    """Return domains explicitly attached to a universal completeness clause."""

    domains: set[str] = set()
    clauses = re.split(r"(?<=[.!?;])\s+|[\r\n]+", request)
    domain_subject = _COMPLETENESS_SUBJECT
    for clause in clauses:
        if not _is_plan_wide_completeness_constraint(clause):
            continue
        # A domain must qualify the set whose coverage is required. Merely
        # mentioning a domain elsewhere in the request is not such a relation.
        subjects = [match.start() for match in domain_subject.finditer(clause)]
        if not subjects:
            continue
        subject_start = subjects[0]
        scope = clause[max(0, subject_start - 45): min(len(clause), subject_start + 70)]
        domains.update(detect_domains(scope))
    return domains


def build_extraction_prompt(request: str) -> str:
    """Build the bounded request-understanding prompt for this extraction step."""

    if not isinstance(request, str) or not request.strip():
        raise ValueError("request must be a non-empty string")
    request_domains = detect_domains(request)
    domain_guidance = "\n".join(
        f"- {domain}: {REGISTRY[domain]['scope']}; "
        f"subjects: {', '.join(REGISTRY[domain]['capabilities'])}"
        for domain in request_domains
    ) or "none"
    return (
        "OUTPUT PROTOCOL:\n"
        f"Schema: {EXTRACTION_SCHEMA}\n\n"
        "Rules:\n"
        "- Derive both arrays only from this request. O = an independently checkable requested action, output or process requirement; C = a technical subject/risk with a subject-supported canonical domain. Keep independent subjects separate. Domain hints alone add no requirements.\n"
        "NEGATIVE / PRESERVATION CONSTRAINTS:\n"
        "- Count a negative only when it affects requested correctness; do not map every 'do not' to an obligation.\n"
        "- If the request universally requires identified requirements/items/concerns to be preserved, represented, included, covered or accounted for, or forbids their omission/drop/loss, add a distinct required domainless O preserving subject, quantifier and polarity. Do so only when explicit; never convert it to C because technical domains appear elsewhere. A domain-specific concern needs an explicit domain relation in that request clause.\n"
        "- Keep requested dependency/evidence/validation duties as distinct domainless O when independently checkable. Do not invent facts, IDs, subjects or domain relations; do not merge independent O/C. No task plan or extra output fields. Return JSON only.\n\n"
        "REQUEST DOMAINS (scope hints only):\n"
        f"{', '.join(request_domains) or 'none'}\n\n"
        "SUBJECT-DOMAIN GUIDANCE (existing registry, not new requirements):\n"
        f"{domain_guidance}\n\n"
        "CURRENT REQUEST:\n"
        f"{request}"
    )


def _decode_payload(payload: Mapping[str, Any] | str) -> Mapping[str, Any]:
    if isinstance(payload, Mapping):
        return payload
    if not isinstance(payload, str) or not payload.strip():
        raise ValueError("extractor output must be a JSON object")

    text = payload.strip()
    try:
        decoded = decode_structured_json(text)
    except json.JSONDecodeError:
        raise ValueError("extractor output must be exactly one JSON object") from None

    if not isinstance(decoded, Mapping):
        raise ValueError("extractor output must be a JSON object")
    return decoded


def _validate_envelope(payload: Mapping[str, Any]) -> None:
    unsupported = [str(key) for key in payload if key not in _ROOT_FIELDS]
    if unsupported:
        raise ValueError(
            "extractor output contains unsupported root fields: "
            + ", ".join(sorted(unsupported))
        )
    missing = [key for key in _ROOT_FIELDS if key not in payload]
    if missing:
        raise ValueError(
            "extractor output must contain root arrays: " + ", ".join(sorted(missing))
        )


def _as_text(value: Any, field_name: str, item_kind: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{item_kind}.{field_name} must be a non-empty string")
    return value


def _validate_record_fields(
    record: Mapping[str, Any], allowed: frozenset[str], item_kind: str
) -> None:
    unsupported = [str(key) for key in record if key not in allowed]
    if unsupported:
        raise ValueError(
            f"{item_kind} contains unsupported fields: "
            + ", ".join(sorted(unsupported))
        )


def _records(payload: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    if key not in payload:
        raise ValueError(f"{key} must be present as a list")
    raw = payload[key]
    if not isinstance(raw, list):
        raise ValueError(f"{key} must be a list")
    records: list[Mapping[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValueError(f"{key}[{index}] must be an object")
        records.append(item)
    return records


def parse_obligation_concern_output(
    payload: Mapping[str, Any] | str,
    *,
    request: str | None = None,
) -> ObligationConcernExtraction:
    """Parse structured obligations and concerns without creating task plans.

    The parser is deliberately strict about the envelope and item fields.
    Optional fields keep the existing Sprint 1 defaults (`required=True` and
    `domain="general"`).
    """

    obj = _decode_payload(payload)
    _validate_envelope(obj)
    obligations: list[Obligation] = []
    obligation_ids: set[str] = set()
    for record in _records(obj, "obligations"):
        _validate_record_fields(record, _OBLIGATION_FIELDS, "obligation")
        identifier = _as_text(record.get("obligation_id"), "obligation_id", "obligation")
        if identifier in obligation_ids:
            raise ValueError(f"duplicate obligation_id: {identifier}")
        obligation_ids.add(identifier)
        description = _as_text(record.get("description"), "description", "obligation")
        required = record.get("required", True)
        if not isinstance(required, bool):
            raise ValueError("obligation.required must be a boolean")
        item = Obligation(identifier, description, required)
        obligations.append(item)

    concerns: list[Concern] = []
    concern_ids: set[str] = set()
    for record in _records(obj, "concerns"):
        _validate_record_fields(record, _CONCERN_FIELDS, "concern")
        identifier = _as_text(record.get("concern_id"), "concern_id", "concern")
        if identifier in concern_ids:
            raise ValueError(f"duplicate concern_id: {identifier}")
        concern_ids.add(identifier)
        description = _as_text(record.get("description"), "description", "concern")
        domain = record.get("domain", "general")
        if not isinstance(domain, str) or not domain.strip():
            raise ValueError("concern.domain must be a non-empty string")
        if domain != "general":
            try:
                validate_domain(domain)
            except ValueError as exc:
                raise ValueError(f"concern.domain: {exc}") from exc
        item = Concern(identifier, description, domain)
        concerns.append(item)

    if request is not None:
        explicitly_scoped_domains = _explicit_completeness_domains(request)
        for concern in concerns:
            if not _is_plan_wide_completeness_constraint(concern.description):
                continue
            if concern.domain not in explicitly_scoped_domains:
                raise ValueError(
                    f"concern {concern.concern_id} classifies a plan-wide completeness "
                    "constraint as a technical concern with no request-supported domain; "
                    "represent it as a required domainless obligation"
                )

    return ObligationConcernExtraction(obligations=obligations, concerns=concerns)


async def extract_obligations_and_concerns(
    provider: Any,
    request: str,
    metrics: RunMetrics | None = None,
) -> ObligationConcernExtraction:
    """Ask the configured provider for obligations/concerns only."""

    prompt = build_extraction_prompt(request)
    structured = getattr(provider, "generate_structured", None)
    result = (
        await structured(
            system=EXTRACTION_SYSTEM_PROMPT, user=prompt,
            response_schema=EXTRACTION_RESPONSE_SCHEMA,
        )
        if callable(structured)
        else await provider.generate(system=EXTRACTION_SYSTEM_PROMPT, user=prompt)
    )
    if metrics is not None:
        metrics.add_usage(result.usage)
    extraction = parse_obligation_concern_output(result.text, request=request)
    request_domains = set(detect_domains(request))
    for concern in extraction.concerns:
        validate_domain(concern.domain)
        subject_domains = detect_domains(concern.description)
        # Enforce only a request-supported, unambiguous existing detector result.
        # Ambiguous subjects are not relabeled to the first matching domain.
        if len(subject_domains) == 1 and subject_domains[0] in request_domains:
            expected = subject_domains[0]
            if concern.domain != expected:
                raise ValueError(
                    f"concern {concern.concern_id} subject-domain mismatch: "
                    f"expected {expected}, received {concern.domain}"
                )
    return extraction


# Singular/plural aliases make the narrow extraction seam discoverable without
# coupling it to the later TaskPlan decomposition API.
parse_obligation_concerns = parse_obligation_concern_output
extract_obligation_concerns = extract_obligations_and_concerns


__all__ = [
    "EXTRACTION_SCHEMA",
    "EXTRACTION_SYSTEM_PROMPT",
    "build_extraction_prompt",
    "extract_obligation_concerns",
    "extract_obligations_and_concerns",
    "parse_obligation_concern_output",
    "parse_obligation_concerns",
]
