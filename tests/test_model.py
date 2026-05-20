import json
from pathlib import Path

from loki_sentinel.config import load_config
from loki_sentinel.model import (
    CompletionSequence,
    ModelReply,
    complete_chat,
    normalize_completion_response,
)


def test_litellm_import_only_in_model_module() -> None:
    src_root = Path(__file__).resolve().parents[1] / "src" / "loki_sentinel"
    offenders = []
    for path in src_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "import litellm" in text or "from litellm" in text:
            offenders.append(path.relative_to(src_root).as_posix())

    assert offenders == ["model.py"]


def test_completion_sequence_normalizes_tool_calls_without_network() -> None:
    cfg = load_config({"model": {"model": "fake-model"}}, env={})
    fake = CompletionSequence(
        [
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "loki_query",
                                        "arguments": json.dumps(
                                            {"query": '{app="api"}', "limit": 5}
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    )

    reply = complete_chat(
        cfg,
        [{"role": "user", "content": "query api errors"}],
        [{"type": "function", "function": {"name": "loki_query"}}],
        completion_client=fake,
    )

    assert reply.final_text == ""
    assert reply.tool_calls[0].name == "loki_query"
    assert reply.tool_calls[0].id == "call-1"
    assert reply.tool_calls[0].arguments == {"query": '{app="api"}', "limit": 5}
    assert fake.calls[0]["stream"] is False
    assert fake.calls[0]["tool_choice"] == "auto"


def test_normalize_completion_response_accepts_final_text() -> None:
    reply = normalize_completion_response(
        {"choices": [{"message": {"content": "结论：正常", "tool_calls": []}}]}
    )

    assert isinstance(reply, ModelReply)
    assert reply.final_text == "结论：正常"
    assert reply.tool_calls == ()
