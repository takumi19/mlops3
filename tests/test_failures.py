import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from nimbus.agent import Command, run_tool
from nimbus.model import Budget, completion
from nimbus.trace import Trace


@pytest.mark.parametrize("failure", ["timeout", "503"])
def test_llm_retry(failure):
    attempts = []

    def provider(request):
        attempts.append(request)
        if len(attempts) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("controlled")
            return httpx.Response(503)
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n')

    async def verify():
        trace = Trace("retry", "baseline")
        async with httpx.AsyncClient(base_url="http://model", transport=httpx.MockTransport(provider)) as client:
            output = [piece async for piece in completion(client, [], Budget(), trace, "answer", "test")]
        assert output == ["OK"]
        assert len(attempts) == 2
        trace.finish("completed")

    asyncio.run(verify())


def test_unavailable_tools(monkeypatch):
    async def verify():
        trace = Trace("tools", "baseline")
        domain = SimpleNamespace(get=AsyncMock(side_effect=httpx.ConnectError("controlled")))
        runtime = SimpleNamespace(pool=None, domain=domain)
        args = (runtime, ("eval-test", {}), {}, "dialog", "question")
        result = await run_tool(*args, Command(tool="get_account", args={}), trace, set())
        assert "error" in result
        monkeypatch.setattr("nimbus.agent.retrieve", AsyncMock(side_effect=RuntimeError("index offline")))
        with pytest.raises(RuntimeError, match="index offline"):
            await run_tool(*args, Command(tool="search_knowledge", args={"query": "test"}), trace, set())
        assert any(event["stage"] == "search" and "error" in event["details"] for event in trace.events)
        trace.finish("failed")

    asyncio.run(verify())
