"""Strict fail-closed JSON summary schema validation (R13 compliant, stdlib only)."""

from __future__ import annotations

import json
import re
from typing import Any


MAX_SUMMARY_BYTES = 200 * 1024  # 200 KB serialized JSON ceiling
MAX_COMPACT_KEY_CONCEPTS = 5
MAX_COMPACT_TAKEAWAYS = 3
_TAG_RE = re.compile(r"^#?[A-Za-z0-9/_-]{1,64}$")
_TIMESTAMP_RE = re.compile(r"^(?:\d{1,2}:\d{2}(?::\d{2})?)?$")
_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_+-]{0,32}$")

_FORBIDDEN_HOST_YEAR_KEYS: frozenset[str] = frozenset({"year", "published_year", "upload_date"})
_ALLOWED_TOP_KEYS: frozenset[str] = frozenset(
    {
        "overview",
        "key_concepts",
        "detailed_summary",
        "code_snippets",
        "takeaways",
        "suggested_tags",
        "suggested_links",
    }
)
_REQUIRED_TOP_KEYS: frozenset[str] = frozenset(
    {
        "overview",
        "key_concepts",
        "detailed_summary",
        "takeaways",
    }
)
_ALLOWED_CONCEPT_KEYS: frozenset[str] = frozenset({"concept", "timestamp", "explanation", "sub_concepts"})
_REQUIRED_CONCEPT_KEYS: frozenset[str] = frozenset({"concept", "timestamp", "explanation"})
_ALLOWED_SUBCONCEPT_KEYS: frozenset[str] = frozenset({"concept", "timestamp", "explanation"})
_ALLOWED_SNIPPET_KEYS: frozenset[str] = frozenset({"description", "language", "code", "timestamp"})


class SchemaValidationError(ValueError):
    """Structured fail-closed summary schema error."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"REEL_NOTES_ERROR {code}: {message}")


def _check_no_nul(value: Any, loc: str) -> None:
    if isinstance(value, str):
        if "\x00" in value:
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc} contains forbidden NUL byte.")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _check_no_nul(item, f"{loc}[{idx}]")
    elif isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str) or "\x00" in k:
                raise SchemaValidationError("SCHEMA_INVALID", f"{loc} key invalid or contains NUL byte.")
            _check_no_nul(v, f"{loc}.{k}")


def _require_str(obj: dict[str, Any], key: str, loc: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str):
        raise SchemaValidationError("SCHEMA_INVALID", f"{loc}.{key} must be a string.")
    return val


def validate_summary(summary: dict[str, Any], mode: str = "full") -> dict[str, Any]:
    """Validate summary dict strictly (additionalProperties: false, R13 forbids host 'year', compact bounds)."""
    if not isinstance(summary, dict):
        raise SchemaValidationError("SCHEMA_INVALID", "summary must be a JSON object.")

    _check_no_nul(summary, "summary")

    try:
        serialised = json.dumps(summary, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SchemaValidationError("SCHEMA_INVALID", f"summary must be JSON serialisable: {exc}") from exc
    if len(serialised) > MAX_SUMMARY_BYTES:
        raise SchemaValidationError(
            "SCHEMA_INVALID",
            f"summary serialized size ({len(serialised)} bytes) exceeds {MAX_SUMMARY_BYTES} bytes.",
        )

    for forbidden in _FORBIDDEN_HOST_YEAR_KEYS & summary.keys():
        raise SchemaValidationError(
            "SCHEMA_INVALID",
            f"Host-supplied '{forbidden}' field is forbidden (R13: publication year is server-owned).",
        )

    extra = summary.keys() - _ALLOWED_TOP_KEYS
    if extra:
        raise SchemaValidationError("SCHEMA_INVALID", f"Unexpected top-level keys in summary: {sorted(extra)}.")

    missing = _REQUIRED_TOP_KEYS - summary.keys()
    if missing:
        raise SchemaValidationError("SCHEMA_INVALID", f"Missing required keys in summary: {sorted(missing)}.")

    overview = _require_str(summary, "overview", "summary")
    detailed_summary = _require_str(summary, "detailed_summary", "summary")

    raw_concepts = summary.get("key_concepts")
    if not isinstance(raw_concepts, list):
        raise SchemaValidationError("SCHEMA_INVALID", "summary.key_concepts must be an array.")
    if mode == "compact" and len(raw_concepts) > MAX_COMPACT_KEY_CONCEPTS:
        raise SchemaValidationError(
            "SCHEMA_INVALID",
            f"summary.key_concepts exceeds compact mode limit of {MAX_COMPACT_KEY_CONCEPTS} (got {len(raw_concepts)}).",
        )
    norm_concepts: list[dict[str, Any]] = []
    for idx, kc in enumerate(raw_concepts):
        loc = f"summary.key_concepts[{idx}]"
        if not isinstance(kc, dict):
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc} must be an object.")
        if kc.keys() - _ALLOWED_CONCEPT_KEYS:
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc} has unexpected keys: {sorted(kc.keys() - _ALLOWED_CONCEPT_KEYS)}.")
        if _REQUIRED_CONCEPT_KEYS - kc.keys():
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc} missing required keys: {sorted(_REQUIRED_CONCEPT_KEYS - kc.keys())}.")
        concept_name = _require_str(kc, "concept", loc)
        ts = _require_str(kc, "timestamp", loc)
        if not _TIMESTAMP_RE.fullmatch(ts):
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc}.timestamp {ts!r} must match MM:SS or H:MM:SS.")
        explanation = _require_str(kc, "explanation", loc)
        raw_subs = kc.get("sub_concepts", [])
        if not isinstance(raw_subs, list):
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc}.sub_concepts must be an array.")
        norm_subs: list[dict[str, str]] = []
        for sidx, sc in enumerate(raw_subs):
            sloc = f"{loc}.sub_concepts[{sidx}]"
            if not isinstance(sc, dict):
                raise SchemaValidationError("SCHEMA_INVALID", f"{sloc} must be an object.")
            if sc.keys() - _ALLOWED_SUBCONCEPT_KEYS or _ALLOWED_SUBCONCEPT_KEYS - sc.keys():
                raise SchemaValidationError("SCHEMA_INVALID", f"{sloc} must contain exactly concept, timestamp, explanation.")
            sc_ts = _require_str(sc, "timestamp", sloc)
            if not _TIMESTAMP_RE.fullmatch(sc_ts):
                raise SchemaValidationError("SCHEMA_INVALID", f"{sloc}.timestamp {sc_ts!r} must match MM:SS or H:MM:SS.")
            norm_subs.append(
                {
                    "concept": _require_str(sc, "concept", sloc),
                    "timestamp": sc_ts,
                    "explanation": _require_str(sc, "explanation", sloc),
                }
            )
        norm_concepts.append(
            {
                "concept": concept_name,
                "timestamp": ts,
                "explanation": explanation,
                "sub_concepts": norm_subs,
            }
        )

    raw_snippets = summary.get("code_snippets", [])
    if not isinstance(raw_snippets, list):
        raise SchemaValidationError("SCHEMA_INVALID", "summary.code_snippets must be an array.")
    norm_snippets: list[dict[str, str]] = []
    for idx, sn in enumerate(raw_snippets):
        loc = f"summary.code_snippets[{idx}]"
        if not isinstance(sn, dict):
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc} must be an object.")
        if sn.keys() - _ALLOWED_SNIPPET_KEYS or _ALLOWED_SNIPPET_KEYS - sn.keys():
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc} must contain exactly description, language, code, timestamp.")
        lang = _require_str(sn, "language", loc)
        if not _LANGUAGE_RE.fullmatch(lang):
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc}.language {lang!r} is invalid.")
        ts = _require_str(sn, "timestamp", loc)
        if not _TIMESTAMP_RE.fullmatch(ts):
            raise SchemaValidationError("SCHEMA_INVALID", f"{loc}.timestamp {ts!r} must match MM:SS or H:MM:SS.")
        norm_snippets.append(
            {
                "description": _require_str(sn, "description", loc),
                "language": lang,
                "code": _require_str(sn, "code", loc),
                "timestamp": ts,
            }
        )

    raw_takeaways = summary.get("takeaways")
    if not isinstance(raw_takeaways, list) or not all(isinstance(t, str) for t in raw_takeaways):
        raise SchemaValidationError("SCHEMA_INVALID", "summary.takeaways must be an array of strings.")
    if mode == "compact" and len(raw_takeaways) > MAX_COMPACT_TAKEAWAYS:
        raise SchemaValidationError(
            "SCHEMA_INVALID",
            f"summary.takeaways exceeds compact mode limit of {MAX_COMPACT_TAKEAWAYS} (got {len(raw_takeaways)}).",
        )

    out: dict[str, Any] = {
        "overview": overview,
        "key_concepts": norm_concepts,
        "detailed_summary": detailed_summary,
        "code_snippets": norm_snippets,
        "takeaways": list(raw_takeaways),
    }

    if "suggested_tags" in summary:
        raw_tags = summary["suggested_tags"]
        if not isinstance(raw_tags, list) or not all(isinstance(t, str) and _TAG_RE.fullmatch(t) for t in raw_tags):
            raise SchemaValidationError("SCHEMA_INVALID", "summary.suggested_tags must be an array of valid tag strings.")
        out["suggested_tags"] = list(raw_tags)

    if "suggested_links" in summary:
        raw_links = summary["suggested_links"]
        if not isinstance(raw_links, list) or not all(isinstance(l, str) for l in raw_links):
            raise SchemaValidationError("SCHEMA_INVALID", "summary.suggested_links must be an array of strings.")
        out["suggested_links"] = list(raw_links)
    else:
        out["suggested_links"] = []

    return out
