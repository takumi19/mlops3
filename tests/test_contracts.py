import pytest
from pydantic import ValidationError

from nimbus.agent import model_context, parse_plan, tool_contracts
from nimbus.common import SETTINGS, Ticket
from nimbus.search import chunks
from nimbus.trace import safe


def test_tool_schemas():
    contracts = tool_contracts()
    assert contracts["get_account"]["arguments"]["additionalProperties"] is False
    assert "priority" in contracts["create_ticket"]["arguments"]["required"]
    assert parse_plan('[{"tool":"get_ticket","args":{"ticket_id":"T100"}}]')[0].args == {"ticket_id": "T100"}
    with pytest.raises(ValidationError):
        parse_plan('[{"tool":"get_account","args":{},"tenant_id":"borealis"}]')
    with pytest.raises(ValidationError):
        Ticket.model_validate({"service_id": "upload", "subject": "x", "description": "x",
                               "priority": "P0", "tenant_id": "borealis"})


def test_context_trim_order():
    history = [{"role": "assistant", "content": "я" * 5200}]
    result = model_context("system", "вопрос", history, [{"value": "Linux"}], [], None)
    assert '"history":[]' in result[1]["content"]
    assert "Linux" in result[1]["content"]
    assert len(history) == 1


def test_chunk_bounds():
    text = "слово " * 300
    parts = list(chunks({"text": text}))
    assert all(len(piece) <= SETTINGS["chunk_chars"] for piece in parts)
    assert " ".join(parts) == text.strip()


def test_trace_redacts_secret(monkeypatch):
    monkeypatch.setenv("TOKEN_ALICE", "example-value-keep-private")
    assert "example-value-keep-private" not in safe({"body": "example-value-keep-private"})
    assert "alice@example.com" not in safe("alice@example.com")
