"""Controlled model double for contract tests."""
import asyncio
import json

from fastapi import FastAPI, Header
from starlette.responses import Response, StreamingResponse

app = FastAPI()


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/v1/chat/completions")
async def completion(body: dict, x_fault: str = Header(""), x_attempt: int = Header(1)):
    if x_fault in {"llm_429_once", "llm_503_once"} and x_attempt == 1:
        return Response(status_code=429 if x_fault == "llm_429_once" else 503, headers={"Retry-After": "0"})
    if x_fault == "timeout":
        await asyncio.sleep(90)
    messages = body["messages"]
    context = json.loads(messages[-1]["content"])
    question = context["question"].lower()
    planning = "Выбери инструмент" in messages[0]["content"]
    commands = []
    results = context.get("results", [])
    if planning and (not results or x_fault == "repeat_tool"):
        if "note-" in question or x_fault == "repeat_tool":
            commands = [{"tool": "search_knowledge", "args": {"query": context["question"]}}]
        elif "подготовь обращение" in question:
            commands = [{"tool": "propose_ticket", "args": {"service_id": "search", "subject": "Сбой поиска",
                         "description": "Поиск не находит файл пользователя.", "priority": "P2"}}]
        elif "t200" in question:
            commands = [{"tool": "get_ticket", "args": {"ticket_id": "T200"}}]
        elif "статус" in question:
            commands = [{"tool": "get_account", "args": {}},
                        {"tool": "get_service_status", "args": {"service_id": "upload"}}]
    if planning and x_fault == "cancel_slow":
        await asyncio.sleep(4)
    if planning and x_fault == "invalid_arguments" and not results:
        commands = [{"tool": "get_account", "args": {"tenant_id": "borealis"}},
                    {"tool": "create_ticket", "args": {}}]
    if planning:
        text = json.dumps(commands, ensure_ascii=False)
    else:
        text = "Завершена проверка контракта имитатора."
        if context["user_preferences"]:
            text += " " + context["user_preferences"][0]["value"]

    async def stream():
        yield "data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\n\n"
        if not planning and x_fault == "partial_stream":
            raise ConnectionError("controlled failure after text")
        yield "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 25, "completion_tokens": 20}}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream")
