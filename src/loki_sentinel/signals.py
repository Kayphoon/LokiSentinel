"""Config-driven extraction of investigation signals from Loki results."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from loki_sentinel.config import SignalExtractionConfig, SignalRuleConfig

LINE_FIELD_NAMES = ("line", "log", "message", "msg", "body")
GENERIC_CODE_SEARCH_TERMS = {"error", "fatal", "critical", "exception", "traceback"}
CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True, slots=True)
class LogRecord:
    """One normalized log entry plus fields merged from Loki labels and JSON lines."""

    line: str
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SignalFinding:
    """Structured finding emitted for a configured signal rule."""

    rule_name: str
    occurrence_count: int
    min_occurrences: int
    window: str
    confidence: str
    trigger_code_search: bool
    matched_fields: dict[str, list[str]] = field(default_factory=dict)
    matched_keywords: list[str] = field(default_factory=list)
    regex_captures: list[dict[str, Any]] = field(default_factory=list)
    field_rule_matches: dict[str, list[str]] = field(default_factory=dict)
    samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation for prompts and tests."""

        return asdict(self)


def extract_signals(
    payloads: Any,
    config: SignalExtractionConfig,
) -> list[SignalFinding]:
    """Extract configured signal findings from Loki tool payloads or raw log lines.

    ``payloads`` may be a Loki tool-result JSON string, a decoded Loki payload, a
    stored agent tool-result mapping, raw log lines, or a sequence mixing those shapes.
    Rules come entirely from ``config.error_types``; no error constants live here.
    """

    records = list(iter_log_records(payloads))
    findings: list[SignalFinding] = []
    for rule_name in sorted(config.error_types):
        finding = _evaluate_rule(rule_name, config.error_types[rule_name], records, config)
        if finding is not None:
            findings.append(finding)
    return findings


def iter_log_records(payloads: Any) -> Iterator[LogRecord]:
    """Yield normalized log records from common Loki and tool-result shapes."""

    if payloads is None:
        return
    if isinstance(payloads, (str, bytes, bytearray, Mapping)):
        yield from _iter_records(payloads)
        return
    if isinstance(payloads, Sequence):
        for item in payloads:
            yield from _iter_records(item)
        return
    yield from _iter_records(payloads)


def triggered_findings(findings: Iterable[SignalFinding]) -> list[SignalFinding]:
    """Return findings that warrant read-only code investigation."""

    return [finding for finding in findings if finding.trigger_code_search]


def build_code_search_query(finding: SignalFinding) -> str:
    """Build a conservative search term from a triggered finding."""

    for capture in finding.regex_captures:
        captures = capture.get("captures")
        if isinstance(captures, Mapping):
            for value in captures.values():
                term = _safe_code_term(value)
                if term:
                    return term
        elif isinstance(captures, Sequence) and not isinstance(captures, (str, bytes, bytearray)):
            for value in captures:
                term = _safe_code_term(value)
                if term:
                    return term

    for keyword in finding.matched_keywords:
        term = _safe_code_term(keyword, allow_generic=False)
        if term:
            return term

    for values in finding.field_rule_matches.values():
        for value in values:
            term = _safe_code_term(value, allow_generic=False)
            if term:
                return term

    return finding.rule_name


def findings_to_dicts(findings: Iterable[SignalFinding]) -> list[dict[str, Any]]:
    """Serialize findings for deterministic prompt/context injection."""

    return [finding.to_dict() for finding in findings]


def _evaluate_rule(
    rule_name: str,
    rule: SignalRuleConfig,
    records: Sequence[LogRecord],
    config: SignalExtractionConfig,
) -> SignalFinding | None:
    min_occurrences = int(rule.min_occurrences or config.thresholds.get("min_occurrences", 1) or 1)
    min_occurrences = max(1, min_occurrences)
    sample_limit = rule.max_log_samples
    if sample_limit is None:
        sample_limit = config.max_log_samples
    sample_limit = max(0, int(sample_limit or 0))
    window = rule.window or config.default_window

    matched_fields: dict[str, set[str]] = {}
    matched_keywords: set[str] = set()
    regex_captures: list[dict[str, Any]] = []
    field_rule_matches: dict[str, set[str]] = {}
    samples: list[dict[str, Any]] = []
    occurrence_count = 0

    compiled_regex = _compile_regex(rule.regex)
    severity_values = {str(value).casefold() for value in rule.severity_values}

    for record in records:
        record_matched = False
        searchable_text = _searchable_text(record)

        for field_name in rule.severity_fields:
            found = _lookup_field(record.fields, field_name, rule.field_aliases)
            if found is None:
                continue
            value = _scalar_text(found)
            if value.casefold() in severity_values:
                matched_fields.setdefault(field_name, set()).add(value)
                record_matched = True

        for keyword in rule.keywords:
            if str(keyword).casefold() in searchable_text.casefold():
                matched_keywords.add(str(keyword))
                record_matched = True

        for pattern, compiled in compiled_regex:
            for match in compiled.finditer(searchable_text):
                captures = _captures(match)
                regex_captures.append({"pattern": pattern, "captures": captures})
                record_matched = True

        for field_name, expression in rule.field_rules.items():
            found = _lookup_field(record.fields, field_name, rule.field_aliases)
            if found is None:
                continue
            if _matches_field_rule(found, expression):
                value = _scalar_text(found)
                field_rule_matches.setdefault(field_name, set()).add(value)
                matched_fields.setdefault(field_name, set()).add(value)
                record_matched = True

        if record_matched:
            occurrence_count += 1
            if len(samples) < sample_limit:
                samples.append(_sample(record))

    if occurrence_count <= 0:
        return None

    confidence = "high" if occurrence_count >= min_occurrences else "medium"
    trigger_code_search = (
        rule.trigger_code_search
        and occurrence_count >= min_occurrences
        and _confidence_meets_threshold(confidence, config.thresholds.get("min_confidence", "high"))
    )
    return SignalFinding(
        rule_name=rule_name,
        occurrence_count=occurrence_count,
        min_occurrences=min_occurrences,
        window=window,
        confidence=confidence,
        trigger_code_search=trigger_code_search,
        matched_fields=_sorted_values(matched_fields),
        matched_keywords=sorted(matched_keywords),
        regex_captures=regex_captures[: max(sample_limit, 1) * 5],
        field_rule_matches=_sorted_values(field_rule_matches),
        samples=samples,
    )


def _iter_records(payload: Any) -> Iterator[LogRecord]:
    if payload is None:
        return
    if isinstance(payload, bytes | bytearray):
        payload = payload.decode("utf-8", errors="replace")
    if isinstance(payload, str):
        loaded = _try_json(payload)
        if loaded is not None:
            yield from _iter_records(loaded)
            return
        yield _record_from_line(payload, {})
        return
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        if _looks_like_loki_value(payload):
            yield _record_from_line(payload[1], {})
            return
        for item in payload:
            yield from _iter_records(item)
        return
    if not isinstance(payload, Mapping):
        yield _record_from_line(str(payload), {})
        return

    if "content" in payload and ("name" in payload or "arguments" in payload):
        yield from _iter_records(payload.get("content"))
        return
    if set(payload) >= {"ok", "data"}:
        yield from _iter_records(payload.get("data"))
        return

    data = payload.get("data")
    if isinstance(data, Mapping) and "result" in data:
        yield from _iter_records(data.get("result"))
        return
    if "result" in payload:
        yield from _iter_records(payload.get("result"))
        return
    if "streams" in payload:
        yield from _iter_records(payload.get("streams"))
        return
    if "values" in payload:
        labels = payload.get("stream") if isinstance(payload.get("stream"), Mapping) else {}
        for value in payload.get("values") or []:
            if _looks_like_loki_value(value):
                yield _record_from_line(value[1], dict(labels))
            else:
                yield from _iter_records(value)
        return
    if "entries" in payload:
        labels = payload.get("stream") if isinstance(payload.get("stream"), Mapping) else {}
        for entry in payload.get("entries") or []:
            if isinstance(entry, Mapping):
                yield _record_from_line(_first_line_value(entry), {**labels, **dict(entry)})
            else:
                yield _record_from_line(entry, dict(labels))
        return

    line_value = _first_line_value(payload)
    if line_value is not None:
        yield _record_from_line(line_value, dict(payload))
        return
    if _mapping_is_scalar(payload):
        rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        yield _record_from_line(rendered, dict(payload))
        return

    for value in payload.values():
        yield from _iter_records(value)


def _record_from_line(line_value: Any, base_fields: Mapping[str, Any]) -> LogRecord:
    if isinstance(line_value, Mapping):
        fields = {**dict(base_fields), **dict(line_value)}
        line = json.dumps(line_value, ensure_ascii=False, sort_keys=True)
        return LogRecord(line=line, fields=fields)
    line = _scalar_text(line_value)
    parsed = _try_json(line)
    fields = dict(base_fields)
    if isinstance(parsed, Mapping):
        fields.update(parsed)
    return LogRecord(line=line, fields=fields)


def _first_line_value(payload: Mapping[str, Any]) -> Any | None:
    for key in LINE_FIELD_NAMES:
        if key in payload:
            return payload[key]
    return None


def _looks_like_loki_value(value: Any) -> bool:
    return (
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes, bytearray))
        and len(value) >= 2
        and isinstance(value[0], (str, int, float))
    )


def _try_json(value: str) -> Any | None:
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None


def _mapping_is_scalar(payload: Mapping[str, Any]) -> bool:
    return all(not isinstance(value, (Mapping, list, tuple, set)) for value in payload.values())


def _lookup_field(
    fields: Mapping[str, Any],
    field_name: str,
    aliases: Mapping[str, list[str]],
) -> Any | None:
    for candidate in (field_name, *(aliases.get(field_name) or [])):
        found = _lookup_one(fields, candidate)
        if found is not None:
            return found
    return None


def _lookup_one(fields: Mapping[str, Any], field_name: str) -> Any | None:
    if field_name in fields:
        return fields[field_name]
    casefolded = {str(key).casefold(): key for key in fields}
    key = casefolded.get(field_name.casefold())
    if key is not None:
        return fields[key]
    current: Any = fields
    for part in field_name.split("."):
        if not isinstance(current, Mapping):
            return None
        if part in current:
            current = current[part]
            continue
        key = {str(item).casefold(): item for item in current}.get(part.casefold())
        if key is None:
            return None
        current = current[key]
    return current


def _matches_field_rule(value: Any, expression: Any) -> bool:
    text_value = _scalar_text(value)
    expression_text = str(expression).strip()
    if not expression_text:
        return False

    comparison = re.fullmatch(r"(>=|<=|>|<|==|!=)\s*(.+)", expression_text)
    if comparison:
        operator, raw_expected = comparison.groups()
        return _compare(text_value, raw_expected, operator)

    regex = re.fullmatch(r"/(.+)/", expression_text)
    if regex:
        return re.search(regex.group(1), text_value) is not None

    return text_value.casefold() == expression_text.casefold()


def _compare(actual: str, expected: str, operator: str) -> bool:
    actual_number = _to_number(actual)
    expected_number = _to_number(expected)
    if actual_number is not None and expected_number is not None:
        left: Any = actual_number
        right: Any = expected_number
    else:
        left = actual
        right = expected
    if operator == ">=":
        return left >= right
    if operator == "<=":
        return left <= right
    if operator == ">":
        return left > right
    if operator == "<":
        return left < right
    if operator == "==":
        return str(left).casefold() == str(right).casefold()
    if operator == "!=":
        return str(left).casefold() != str(right).casefold()
    return False


def _to_number(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _compile_regex(patterns: Sequence[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for pattern in patterns:
        compiled.append((str(pattern), re.compile(str(pattern))))
    return compiled


def _captures(match: re.Match[str]) -> dict[str, str] | list[str] | str:
    if match.groupdict():
        return {key: value for key, value in match.groupdict().items() if value is not None}
    groups = [group for group in match.groups() if group is not None]
    if groups:
        return groups
    return match.group(0)


def _searchable_text(record: LogRecord) -> str:
    fields = json.dumps(record.fields, ensure_ascii=False, sort_keys=True, default=str)
    return f"{record.line}\n{fields}"


def _sample(record: LogRecord) -> dict[str, Any]:
    return {
        "line": _truncate(record.line, 800),
        "fields": _truncate_fields(record.fields),
    }


def _truncate_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in sorted(fields, key=str):
        value = fields[key]
        if isinstance(value, (Mapping, list, tuple)):
            rendered = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
            out[str(key)] = _truncate(rendered, 240)
        else:
            out[str(key)] = _truncate(_scalar_text(value), 240)
        if len(out) >= 12:
            break
    return out


def _scalar_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return str(value)


def _truncate(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 3] + "..."


def _sorted_values(values: Mapping[str, set[str]]) -> dict[str, list[str]]:
    return {key: sorted(items) for key, items in sorted(values.items())}


def _confidence_meets_threshold(confidence: str, threshold: Any) -> bool:
    required = str(threshold or "high").casefold()
    return CONFIDENCE_ORDER.get(confidence, 0) >= CONFIDENCE_ORDER.get(required, 2)


def _safe_code_term(value: Any, *, allow_generic: bool = True) -> str:
    term = str(value or "").strip()
    if len(term) < 3:
        return ""
    if not allow_generic and term.casefold() in GENERIC_CODE_SEARCH_TERMS:
        return ""
    return term[:120]
