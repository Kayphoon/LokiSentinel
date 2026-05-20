import json

from loki_sentinel.grafana_loki import LokiClientError
from loki_sentinel.tools import registry


class FakeLokiClient:
    def __init__(self) -> None:
        self.calls = []

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        return {"status": "success", "data": kwargs}

    def query_range(self, **kwargs):
        self.calls.append(("query_range", kwargs))
        return {"status": "success", "data": kwargs}

    def labels(self, **kwargs):
        self.calls.append(("labels", kwargs))
        return {"status": "success", "data": ["app"]}

    def label_values(self, **kwargs):
        self.calls.append(("label_values", kwargs))
        return {"status": "success", "data": ["api"]}


def test_tool_definitions_include_exactly_loki_tools() -> None:
    definitions = registry.get_tool_definitions()
    names = {definition["function"]["name"] for definition in definitions}

    assert names == {"loki_query", "loki_query_range", "loki_labels", "loki_label_values"}
    assert len(definitions) == 4
    assert all(definition["type"] == "function" for definition in definitions)
    assert all(
        definition["function"]["parameters"]["type"] == "object" for definition in definitions
    )


def test_unknown_tool_returns_structured_error() -> None:
    result = json.loads(registry.dispatch_tool("not_a_tool", {}))

    assert result == {
        "ok": False,
        "error": {"code": "unknown_tool", "message": "Unknown tool: not_a_tool"},
    }


def test_dispatch_coerces_arguments_and_returns_json_string() -> None:
    client = FakeLokiClient()

    rendered = registry.dispatch_tool(
        "loki_query_range",
        {"query": '{app="api"}', "limit": "2", "direction": "forward"},
        client=client,
    )
    result = json.loads(rendered)

    assert result["ok"] is True
    assert client.calls == [
        (
            "query_range",
            {"query": '{app="api"}', "limit": 2, "direction": "forward"},
        )
    ]


def test_dispatch_rejects_unknown_args_without_calling_client() -> None:
    client = FakeLokiClient()

    result = json.loads(
        registry.dispatch_tool("loki_query", {"query": '{app="api"}', "extra": "no"}, client=client)
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_args"
    assert client.calls == []


def test_client_errors_are_returned_as_structured_json_and_redacted() -> None:
    class FailingClient:
        def query(self, **kwargs):
            raise LokiClientError(
                "Grafana said no",
                code="http_error",
                operation="query",
                status_code=401,
                detail="Authorization: Bearer secret-token",
            )

    result = json.loads(
        registry.dispatch_tool("loki_query", {"query": '{app="api"}'}, client=FailingClient())
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "http_error"
    assert result["error"]["status_code"] == 401
    assert "secret-token" not in json.dumps(result, ensure_ascii=False)
