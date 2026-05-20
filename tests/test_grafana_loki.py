import json
from datetime import UTC, datetime

import pytest

from loki_sentinel.config import GrafanaConfig, LimitsConfig
from loki_sentinel.grafana_loki import GrafanaLokiClient, LokiClientError, parse_grafana_time


class FakeResponse:
    def __init__(self, payload=None, *, status_code=200, text="") -> None:
        self.payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class RecordingSession:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls = []

    def get(self, url, *, headers=None, params=None, timeout=None):
        self.calls.append(
            {"url": url, "headers": headers, "params": params or {}, "timeout": timeout}
        )
        return self.responses.pop(0)


def test_query_range_uses_grafana_proxy_path() -> None:
    session = RecordingSession(
        [
            FakeResponse([{"id": 12, "uid": "loki", "name": "Loki", "type": "loki"}]),
            FakeResponse({"status": "success", "data": {"result": []}}),
        ]
    )
    client = _client(session=session)

    client.query_range(
        '{app="api"}',
        start="2024-01-01T00:00:00Z",
        end="2024-01-01T01:00:00Z",
        limit=10,
    )

    assert session.calls[0]["url"] == "https://grafana.test/api/datasources"
    assert session.calls[0]["headers"]["Authorization"] == "Bearer grafana-secret"
    assert session.calls[0]["timeout"] == 7
    assert session.calls[1]["url"] == (
        "https://grafana.test/api/datasources/proxy/12/loki/api/v1/query_range"
    )
    assert session.calls[1]["params"]["query"] == '{app="api"}'
    assert session.calls[1]["params"]["limit"] == 10


def test_query_uses_grafana_proxy_path() -> None:
    session = RecordingSession(
        [
            FakeResponse([{"id": 12, "uid": "loki", "name": "Loki", "type": "loki"}]),
            FakeResponse({"status": "success", "data": {"result": []}}),
        ]
    )

    _client(session=session).query('{app="api"}', time="2024-01-01T00:00:00Z")

    assert (
        session.calls[1]["url"] == "https://grafana.test/api/datasources/proxy/12/loki/api/v1/query"
    )
    assert "time" in session.calls[1]["params"]


def test_labels_and_label_values_use_grafana_proxy_paths() -> None:
    session = RecordingSession(
        [
            FakeResponse([{"id": 12, "uid": "loki", "name": "Loki", "type": "loki"}]),
            FakeResponse({"status": "success", "data": ["app"]}),
            FakeResponse({"status": "success", "data": ["api"]}),
        ]
    )
    client = _client(session=session)

    client.labels()
    client.label_values("app")

    assert (
        session.calls[1]["url"]
        == "https://grafana.test/api/datasources/proxy/12/loki/api/v1/labels"
    )
    assert session.calls[2]["url"] == (
        "https://grafana.test/api/datasources/proxy/12/loki/api/v1/label/app/values"
    )


def test_explicit_uid_and_name_select_datasource_deterministically() -> None:
    datasources = [
        {"id": 1, "uid": "first", "name": "First", "type": "loki"},
        {"id": 2, "uid": "second", "name": "Second", "type": "loki"},
    ]
    uid_session = RecordingSession([FakeResponse(datasources)])
    name_session = RecordingSession([FakeResponse(datasources)])

    uid_client = _client(
        session=uid_session,
        grafana=GrafanaConfig(
            url="https://grafana.test",
            api_key="grafana-secret",
            loki_datasource_uid="second",
        ),
    )
    name_client = _client(
        session=name_session,
        grafana=GrafanaConfig(
            url="https://grafana.test",
            api_key="grafana-secret",
            loki_datasource_name="First",
        ),
    )

    assert uid_client.get_loki_datasource().id == "2"
    assert name_client.get_loki_datasource().id == "1"


def test_multiple_datasources_without_selection_is_error() -> None:
    session = RecordingSession(
        [
            FakeResponse(
                [
                    {"id": 1, "uid": "a", "name": "A", "type": "loki"},
                    {"id": 2, "uid": "b", "name": "B", "type": "loki"},
                ]
            )
        ]
    )

    with pytest.raises(LokiClientError) as exc_info:
        _client(session=session).get_loki_datasource()

    assert exc_info.value.code == "multiple_loki_datasources"
    assert "configure grafana.loki_datasource_uid" in str(exc_info.value)


def test_401_error_redacts_token() -> None:
    token = "grafana-secret"
    session = RecordingSession(
        [
            FakeResponse([{"id": 12, "uid": "loki", "name": "Loki", "type": "loki"}]),
            FakeResponse(
                {"message": f"bad token {token}", "authorization": f"Bearer {token}"},
                status_code=401,
                text=f"Authorization: Bearer {token}",
            ),
        ]
    )

    with pytest.raises(LokiClientError) as exc_info:
        _client(session=session).query('{app="api"}')

    rendered = str(exc_info.value) + json.dumps(exc_info.value.to_dict(), ensure_ascii=False)
    assert token not in rendered
    assert "***REDACTED***" in rendered


def test_parse_grafana_time_supports_relative_iso_and_epoch_values() -> None:
    now = datetime(2024, 1, 1, 1, 0, tzinfo=UTC)

    assert parse_grafana_time("now-1h", now=now) == "1704067200000000000"
    assert parse_grafana_time("2024-01-01T00:00:00Z") == "1704067200000000000"
    assert parse_grafana_time("1704067200") == "1704067200000000000"


def test_log_line_limit_truncates_lines_and_total_count() -> None:
    session = RecordingSession(
        [
            FakeResponse([{"id": 12, "uid": "loki", "name": "Loki", "type": "loki"}]),
            FakeResponse(
                {
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "values": [
                                    ["1", "x" * 50],
                                    ["2", "second"],
                                    ["3", "third"],
                                ]
                            }
                        ]
                    },
                }
            ),
        ]
    )
    client = _client(session=session, limits=LimitsConfig(max_log_lines=2, max_response_chars=30))

    result = client.query_range('{app="api"}')

    assert result["loki_sentinel"]["truncated"] is True
    assert (
        "preview" in result["loki_sentinel"]
        or result["loki_sentinel"]["reason"] == "max_response_chars"
    )


def _client(
    *,
    session: RecordingSession,
    grafana: GrafanaConfig | None = None,
    limits: LimitsConfig | None = None,
) -> GrafanaLokiClient:
    return GrafanaLokiClient(
        grafana
        or GrafanaConfig(
            url="https://grafana.test",
            api_key="grafana-secret",
        ),
        limits
        or LimitsConfig(http_timeout_seconds=7, max_log_lines=100, max_response_chars=20_000),
        session=session,
    )
