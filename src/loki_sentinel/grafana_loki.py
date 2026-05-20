"""Grafana Proxy client for bounded Loki reads."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import requests

from loki_sentinel.config import GrafanaConfig, LimitsConfig, LokiSentinelConfig
from loki_sentinel.redaction import MASK, redact_text, redact_value

NANOSECONDS_PER_SECOND = 1_000_000_000
NANOSECONDS_PER_MILLISECOND = 1_000_000
NANOSECONDS_PER_MICROSECOND = 1_000
DEFAULT_LINE_CHAR_LIMIT = 2_000
TRUNCATION_MARKER = "...[truncated]"

_DURATION_PART_RE = re.compile(r"(?P<amount>\d+)(?P<unit>ms|s|m|h|d|w)")


@dataclass(frozen=True, slots=True)
class LokiDatasource:
    """Selected Loki datasource identity for Grafana proxy requests."""

    id: str
    uid: str | None
    name: str | None


class LokiClientError(Exception):
    """Structured, token-safe error raised by the Grafana Loki client."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "loki_client_error",
        operation: str | None = None,
        status_code: int | None = None,
        detail: Any = None,
    ) -> None:
        self.code = code
        self.message = redact_text(message)
        self.operation = operation
        self.status_code = status_code
        self.detail = redact_value(detail)
        super().__init__(self.message)

    def __str__(self) -> str:
        parts = [f"{self.code}: {self.message}"]
        if self.operation:
            parts.append(f"operation={self.operation}")
        if self.status_code is not None:
            parts.append(f"status_code={self.status_code}")
        if self.detail not in (None, ""):
            parts.append(f"detail={self.detail}")
        return redact_text("; ".join(parts))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable structured error payload."""

        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.operation:
            payload["operation"] = self.operation
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.detail not in (None, ""):
            payload["detail"] = self.detail
        return redact_value(payload)


def parse_grafana_time(value: str | int | float, *, now: datetime | None = None) -> str:
    """Parse Grafana-style time values into Unix nanoseconds.

    Supports ``now``, relative values such as ``now-1h`` or ``now-30m``, ISO/RFC3339
    timestamps, and Unix second/millisecond/microsecond/nanosecond values.
    """

    if isinstance(value, int):
        return str(_integer_epoch_to_nanoseconds(value))
    if isinstance(value, float):
        return str(int(value * NANOSECONDS_PER_SECOND))

    text = str(value).strip()
    if not text:
        raise ValueError("time value cannot be empty")

    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    else:
        reference = reference.astimezone(UTC)

    if text == "now":
        return str(_datetime_to_nanoseconds(reference))
    if text.startswith("now-") or text.startswith("now+"):
        sign = -1 if text[3] == "-" else 1
        delta = _parse_duration(text[4:])
        target = reference + (delta if sign > 0 else -delta)
        return str(_datetime_to_nanoseconds(target))

    if re.fullmatch(r"-?\d+", text):
        return str(_integer_epoch_to_nanoseconds(int(text)))
    if re.fullmatch(r"-?\d+\.\d+", text):
        return str(int(float(text) * NANOSECONDS_PER_SECOND))

    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"unsupported Grafana time value: {value!r}") from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    else:
        parsed = parsed.astimezone(UTC)
    return str(_datetime_to_nanoseconds(parsed))


class GrafanaLokiClient:
    """Read-only Loki client that talks only through Grafana datasource proxy paths."""

    def __init__(
        self,
        grafana: GrafanaConfig | LokiSentinelConfig,
        limits: LimitsConfig | None = None,
        *,
        session: requests.Session | None = None,
    ) -> None:
        if isinstance(grafana, LokiSentinelConfig):
            limits = limits or grafana.limits
            grafana = grafana.grafana

        self.grafana = grafana
        self.limits = limits or LimitsConfig()
        self.base_url = grafana.url.rstrip("/")
        self._session = session or requests.Session()
        self._loki_datasource: LokiDatasource | None = None

    @classmethod
    def from_config(
        cls,
        config: LokiSentinelConfig,
        *,
        session: requests.Session | None = None,
    ) -> GrafanaLokiClient:
        """Build a client from the top-level application config."""

        return cls(config.grafana, config.limits, session=session)

    def discover_datasources(self) -> list[dict[str, Any]]:
        """Fetch Grafana datasources through ``/api/datasources``."""

        payload = self._request_json("discover_datasources", "/api/datasources")
        if isinstance(payload, list):
            datasources = payload
        elif isinstance(payload, dict) and isinstance(payload.get("datasources"), list):
            datasources = payload["datasources"]
        else:
            raise LokiClientError(
                "Grafana /api/datasources returned an unexpected shape",
                code="invalid_datasource_response",
                operation="discover_datasources",
                detail=payload,
            )
        return [item for item in datasources if isinstance(item, dict)]

    def get_loki_datasource(self) -> LokiDatasource:
        """Return the deterministically selected Loki datasource."""

        if self._loki_datasource is None:
            self._loki_datasource = self._select_loki_datasource(self.discover_datasources())
        return self._loki_datasource

    def query(
        self,
        query: str,
        *,
        time: str | int | float | None = None,
        limit: int | None = None,
        direction: str = "backward",
    ) -> dict[str, Any]:
        """Run an instant Loki query through Grafana proxy."""

        params: dict[str, Any] = {
            "query": self._require_non_empty("query", query),
            "limit": self._bounded_limit(limit),
            "direction": self._validate_direction(direction),
        }
        if time is not None:
            params["time"] = parse_grafana_time(time)
        payload = self._request_json("query", self._proxy_path("query"), params=params)
        return self._apply_limits(payload)

    def query_range(
        self,
        query: str,
        *,
        start: str | int | float | None = None,
        end: str | int | float | None = None,
        limit: int | None = None,
        direction: str = "backward",
        step: str | int | float | None = None,
    ) -> dict[str, Any]:
        """Run a Loki range query through Grafana proxy."""

        if start is None and end is None:
            start = "now-1h"
            end = "now"
        elif start is not None and end is None:
            end = "now"

        params: dict[str, Any] = {
            "query": self._require_non_empty("query", query),
            "limit": self._bounded_limit(limit),
            "direction": self._validate_direction(direction),
        }
        if start is not None:
            params["start"] = parse_grafana_time(start)
        if end is not None:
            params["end"] = parse_grafana_time(end)
        if step is not None:
            params["step"] = step

        payload = self._request_json("query_range", self._proxy_path("query_range"), params=params)
        return self._apply_limits(payload)

    def labels(
        self,
        *,
        start: str | int | float | None = None,
        end: str | int | float | None = None,
    ) -> dict[str, Any]:
        """List Loki label names through Grafana proxy."""

        params = self._time_range_params(start=start, end=end)
        payload = self._request_json("labels", self._proxy_path("labels"), params=params)
        return self._apply_limits(payload)

    def label_values(
        self,
        label: str,
        *,
        start: str | int | float | None = None,
        end: str | int | float | None = None,
    ) -> dict[str, Any]:
        """List values for a Loki label through Grafana proxy."""

        label_name = self._require_non_empty("label", label)
        params = self._time_range_params(start=start, end=end)
        path = self._proxy_path(f"label/{quote(label_name, safe='')}/values")
        payload = self._request_json("label_values", path, params=params)
        return self._apply_limits(payload)

    def _request_json(
        self,
        operation: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        self._validate_config(operation)
        url = f"{self.base_url}{path}"
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
        try:
            response = self._session.get(
                url,
                headers=self._headers(),
                params=clean_params,
                timeout=self.limits.http_timeout_seconds,
            )
        except requests.exceptions.Timeout as exc:
            raise LokiClientError(
                "Grafana request timed out",
                code="http_timeout",
                operation=operation,
                detail=self._redact(str(exc)),
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise LokiClientError(
                "Grafana request failed",
                code="http_request_error",
                operation=operation,
                detail=self._redact(str(exc)),
            ) from exc

        status_code = getattr(response, "status_code", None)
        if status_code is not None and int(status_code) >= 400:
            raise LokiClientError(
                f"Grafana request failed with status {status_code}",
                code="http_error",
                operation=operation,
                status_code=int(status_code),
                detail=self._response_detail(response),
            )

        try:
            return response.json()
        except ValueError as exc:
            raise LokiClientError(
                "Grafana response was not valid JSON",
                code="invalid_json",
                operation=operation,
                status_code=int(status_code) if status_code is not None else None,
                detail=self._response_text(response),
            ) from exc

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.grafana.api_key}", "Accept": "application/json"}

    def _validate_config(self, operation: str) -> None:
        if not self.base_url:
            raise LokiClientError(
                "Grafana URL is required",
                code="missing_grafana_url",
                operation=operation,
            )
        if not self.grafana.api_key:
            raise LokiClientError(
                "Grafana API key is required",
                code="missing_grafana_api_key",
                operation=operation,
            )

    def _select_loki_datasource(self, datasources: list[dict[str, Any]]) -> LokiDatasource:
        loki_datasources = [
            datasource
            for datasource in datasources
            if str(datasource.get("type", "")).lower() == "loki"
        ]
        uid = (self.grafana.loki_datasource_uid or "").strip()
        name = (self.grafana.loki_datasource_name or "").strip()

        if uid:
            matches = [item for item in loki_datasources if str(item.get("uid", "")) == uid]
            return self._single_explicit_match(matches, "uid", uid)
        if name:
            matches = [item for item in loki_datasources if str(item.get("name", "")) == name]
            return self._single_explicit_match(matches, "name", name)

        if len(loki_datasources) == 1:
            return self._datasource_from_dict(loki_datasources[0])
        if not loki_datasources:
            raise LokiClientError(
                "No Loki datasource found in Grafana",
                code="no_loki_datasource",
                operation="select_loki_datasource",
            )
        raise LokiClientError(
            "Multiple Loki datasources found; configure grafana.loki_datasource_uid or "
            "grafana.loki_datasource_name",
            code="multiple_loki_datasources",
            operation="select_loki_datasource",
            detail={"candidates": [_safe_datasource_summary(item) for item in loki_datasources]},
        )

    def _single_explicit_match(
        self,
        matches: list[dict[str, Any]],
        field: str,
        value: str,
    ) -> LokiDatasource:
        if len(matches) == 1:
            return self._datasource_from_dict(matches[0])
        if not matches:
            raise LokiClientError(
                f"Configured Loki datasource {field} was not found: {value}",
                code="loki_datasource_not_found",
                operation="select_loki_datasource",
                detail={field: value},
            )
        raise LokiClientError(
            f"Configured Loki datasource {field} is ambiguous: {value}",
            code="multiple_matching_loki_datasources",
            operation="select_loki_datasource",
            detail={"candidates": [_safe_datasource_summary(item) for item in matches]},
        )

    def _datasource_from_dict(self, datasource: dict[str, Any]) -> LokiDatasource:
        datasource_id = datasource.get("id", datasource.get("uid"))
        if datasource_id in (None, ""):
            raise LokiClientError(
                "Selected Loki datasource has no id or uid for Grafana proxy routing",
                code="loki_datasource_missing_identifier",
                operation="select_loki_datasource",
                detail=_safe_datasource_summary(datasource),
            )
        return LokiDatasource(
            id=str(datasource_id),
            uid=str(datasource["uid"]) if datasource.get("uid") not in (None, "") else None,
            name=str(datasource["name"]) if datasource.get("name") not in (None, "") else None,
        )

    def _proxy_path(self, endpoint: str) -> str:
        datasource_id = quote(self.get_loki_datasource().id, safe="")
        return f"/api/datasources/proxy/{datasource_id}/loki/api/v1/{endpoint.lstrip('/')}"

    def _time_range_params(
        self,
        *,
        start: str | int | float | None,
        end: str | int | float | None,
    ) -> dict[str, str]:
        params: dict[str, str] = {}
        if start is not None:
            params["start"] = parse_grafana_time(start)
        if end is not None:
            params["end"] = parse_grafana_time(end)
        return params

    def _bounded_limit(self, limit: int | None) -> int:
        max_log_lines = max(0, int(self.limits.max_log_lines))
        if limit is None:
            return max_log_lines
        try:
            requested = int(limit)
        except (TypeError, ValueError) as exc:
            raise LokiClientError("limit must be an integer", code="invalid_limit") from exc
        if requested < 1:
            raise LokiClientError("limit must be at least 1", code="invalid_limit")
        return min(requested, max_log_lines)

    def _validate_direction(self, direction: str) -> str:
        if direction not in {"forward", "backward"}:
            raise LokiClientError(
                "direction must be 'forward' or 'backward'",
                code="invalid_direction",
            )
        return direction

    def _require_non_empty(self, field: str, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise LokiClientError(f"{field} must be a non-empty string", code="invalid_argument")
        return value.strip()

    def _apply_limits(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise LokiClientError(
                "Loki response was not a JSON object",
                code="invalid_loki_response",
                operation="apply_limits",
                detail=payload,
            )
        limited = copy.deepcopy(payload)
        self._limit_log_lines(limited)
        return self._cap_response_chars(limited)

    def _limit_log_lines(self, payload: dict[str, Any]) -> None:
        data = payload.get("data")
        if not isinstance(data, dict):
            return
        result = data.get("result")
        if not isinstance(result, list):
            return

        max_lines = max(0, int(self.limits.max_log_lines))
        returned = 0
        seen = 0
        line_truncated = False
        dropped_lines = False
        line_char_limit = max(1, min(DEFAULT_LINE_CHAR_LIMIT, int(self.limits.max_response_chars)))

        for stream in result:
            if not isinstance(stream, dict):
                continue
            if isinstance(stream.get("values"), list):
                new_values = []
                for value in stream["values"]:
                    seen += 1
                    if returned >= max_lines:
                        dropped_lines = True
                        continue
                    new_values.append(self._truncate_loki_value(value, line_char_limit))
                    if new_values[-1] is not value:
                        line_truncated = True
                    returned += 1
                stream["values"] = new_values
            elif isinstance(stream.get("value"), list):
                seen += 1
                if returned >= max_lines:
                    stream.pop("value", None)
                    dropped_lines = True
                else:
                    original = stream["value"]
                    stream["value"] = self._truncate_loki_value(original, line_char_limit)
                    if stream["value"] is not original:
                        line_truncated = True
                    returned += 1

        if dropped_lines or line_truncated:
            metadata = payload.setdefault("loki_sentinel", {})
            metadata["truncated"] = True
            metadata["lines_seen"] = seen
            metadata["lines_returned"] = returned
            if dropped_lines:
                metadata["max_log_lines"] = max_lines
            if line_truncated:
                metadata["max_chars_per_line"] = line_char_limit

    def _truncate_loki_value(self, value: Any, line_char_limit: int) -> Any:
        if not isinstance(value, list) or len(value) < 2 or not isinstance(value[1], str):
            return value
        truncated = _truncate_text(value[1], line_char_limit)
        if truncated == value[1]:
            return value
        new_value = list(value)
        new_value[1] = truncated
        return new_value

    def _cap_response_chars(self, payload: dict[str, Any]) -> dict[str, Any]:
        max_chars = int(self.limits.max_response_chars)
        if max_chars <= 0:
            return {"loki_sentinel": {"truncated": True, "reason": "max_response_chars"}}

        rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if len(rendered) <= max_chars:
            return payload

        capped: dict[str, Any] = {
            "status": payload.get("status"),
            "loki_sentinel": {
                "truncated": True,
                "reason": "max_response_chars",
                "max_response_chars": max_chars,
                "preview": "",
            },
        }
        overhead = len(json.dumps(capped, ensure_ascii=False, sort_keys=True))
        preview_size = max(0, max_chars - overhead)
        capped["loki_sentinel"]["preview"] = rendered[:preview_size]

        while len(json.dumps(capped, ensure_ascii=False, sort_keys=True)) > max_chars:
            preview = capped["loki_sentinel"]["preview"]
            if not preview:
                capped["loki_sentinel"].pop("preview", None)
                break
            capped["loki_sentinel"]["preview"] = preview[:-1]
        return capped

    def _response_detail(self, response: Any) -> Any:
        try:
            return self._redact(response.json())
        except ValueError:
            return self._response_text(response)

    def _response_text(self, response: Any) -> str:
        return self._redact(getattr(response, "text", ""))

    def _redact(self, value: Any) -> Any:
        redacted = redact_value(value)
        if not self.grafana.api_key:
            return redacted
        if isinstance(redacted, str):
            return redacted.replace(self.grafana.api_key, MASK)
        rendered = json.dumps(redacted, ensure_ascii=False)
        rendered = rendered.replace(self.grafana.api_key, MASK)
        try:
            return json.loads(rendered)
        except json.JSONDecodeError:
            return redact_text(rendered)


GrafanaClient = GrafanaLokiClient


def _integer_epoch_to_nanoseconds(value: int) -> int:
    absolute = abs(value)
    if absolute >= 10**17:
        return value
    if absolute >= 10**14:
        return value * NANOSECONDS_PER_MICROSECOND
    if absolute >= 10**11:
        return value * NANOSECONDS_PER_MILLISECOND
    return value * NANOSECONDS_PER_SECOND


def _datetime_to_nanoseconds(value: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    delta = value.astimezone(UTC) - epoch
    return (
        delta.days * 24 * 60 * 60 * NANOSECONDS_PER_SECOND
        + delta.seconds * NANOSECONDS_PER_SECOND
        + delta.microseconds * NANOSECONDS_PER_MICROSECOND
    )


def _parse_duration(value: str) -> timedelta:
    if not value:
        raise ValueError("relative time duration cannot be empty")
    position = 0
    delta = timedelta()
    for match in _DURATION_PART_RE.finditer(value):
        if match.start() != position:
            raise ValueError(f"unsupported relative time duration: {value!r}")
        amount = int(match.group("amount"))
        unit = match.group("unit")
        if unit == "ms":
            delta += timedelta(milliseconds=amount)
        elif unit == "s":
            delta += timedelta(seconds=amount)
        elif unit == "m":
            delta += timedelta(minutes=amount)
        elif unit == "h":
            delta += timedelta(hours=amount)
        elif unit == "d":
            delta += timedelta(days=amount)
        elif unit == "w":
            delta += timedelta(weeks=amount)
        position = match.end()
    if position != len(value):
        raise ValueError(f"unsupported relative time duration: {value!r}")
    return delta


def _safe_datasource_summary(datasource: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": datasource.get("id"),
        "uid": datasource.get("uid"),
        "name": datasource.get("name"),
        "type": datasource.get("type"),
    }


def _truncate_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= len(TRUNCATION_MARKER):
        return value[:limit]
    return value[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
