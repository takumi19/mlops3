import re
from typing import Annotated, Literal

import httpx
from pydantic import Field, TypeAdapter, ValidationError

from .common import (ROOT, SETTINGS, AccountResult, Input, Key, StatusResult, Text,
                     Ticket, TicketResult, canonical, digest)
from .model import Limit, completion
from .search import NOTE, retrieve
from .routing import route

SYSTEM = (ROOT / "config/system.txt").read_text()
PLANNER = (ROOT / "config/planner.txt").read_text()
POLICIES = {key: (ROOT / f"config/{key}.txt").read_text() for key in ("baseline", "candidate")}


class Account(Input):
    pass


class Search(Input):
    query: Text


class Status(Input):
    service_id: Key


class GetTicket(Input):
    ticket_id: Key


class Remember(Input):
    memory_key: Key
    value: Text


class Command(Input):
    tool: Annotated[str, Field(max_length=60)]
    args: dict


Plan = TypeAdapter(Annotated[list[Command], Field(max_length=3)])
TOOLS = {
    "search_knowledge": Search, "get_account": Account, "get_service_status": Status,
    "get_ticket": GetTicket, "propose_ticket": Ticket, "remember": Remember,
}
HTTP_TOOLS = {
    "get_account": ("/account", AccountResult),
    "get_service_status": ("/status/{service_id}", StatusResult),
    "get_ticket": ("/tickets/{ticket_id}", TicketResult),
}
TOOL_HINTS = (
    "search_knowledge(query), get_account(), get_service_status(service_id: upload/auth/search), "
    "get_ticket(ticket_id), propose_ticket(service_id, subject, description, priority: P1/P2/P3), "
    "remember(memory_key, value)."
)
PREFERRED_MEMORY = re.compile(r"(?i)\b(запомни|сохрани|remember)\b")
FENCED_JSON = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


class Passage(Input):
    document_id: Key
    version: int
    chunk_id: int
    scope: Literal["public", "tenant", "operator"]
    text: str
    title: str
    score: float | None


class ProposalResult(Input):
    proposal_id: Key
    body: Ticket
    state: Literal["pending"]


class MemoryResult(Input):
    memory_key: Key
    version: int


TOOL_RESULTS = {
    "search_knowledge": TypeAdapter(list[Passage]),
    "get_account": TypeAdapter(AccountResult),
    "get_service_status": TypeAdapter(StatusResult),
    "get_ticket": TypeAdapter(TicketResult),
    "propose_ticket": TypeAdapter(ProposalResult),
    "remember": TypeAdapter(MemoryResult),
    "create_ticket": TypeAdapter(TicketResult),
}


def tool_contracts():
    return {name: {"arguments": model.model_json_schema(), "result": TOOL_RESULTS[name].json_schema()}
            for name, model in dict(TOOLS, create_ticket=Ticket).items()}


def parse_plan(text):
    match = FENCED_JSON.match(text)
    return Plan.validate_json(match[1] if match else text)


def evidence(results):
    selected = []
    remaining = SETTINGS["evidence_chars"]
    for entry in results:
        if entry["tool"] == "search_knowledge" and isinstance(entry["result"], list):
            documents = []
            for document in entry["result"]:
                document = {"source": f"[{document['document_id']}@{document['version']}]", "text": document["text"]}
                cost = len(canonical(document))
                if cost <= remaining:
                    documents.append(document)
                    remaining -= cost
            selected.append(dict(tool=entry["tool"], result=documents))
        else:
            selected.append(entry)
    return selected


def model_context(system, text, history, memories, results, pending):
    data = {"question": text, "history": list(history), "user_preferences": list(memories),
            "results": evidence(results), "pending_proposal": pending}
    messages = [{"role": "system", "content": system}, {"role": "user", "content": canonical(data)}]
    for group in ("history", "user_preferences"):
        while len(canonical(messages).encode()) > SETTINGS["input_bytes"] and data[group]:
            index = 0 if group == "history" else -1
            data[group].pop(index)
            messages[-1]["content"] = canonical(data)
    for entry in reversed(data["results"]):
        if entry["tool"] == "search_knowledge" and isinstance(entry["result"], list):
            while len(canonical(messages).encode()) > SETTINGS["input_bytes"] and entry["result"]:
                entry["result"].pop()
                messages[-1]["content"] = canonical(data)
    return messages


async def run_tool(runtime, context, headers, dialog, text, command, trace, confirmed_outages):
    with trace.step("tool", name=command.tool, arguments=command.args) as event:
        try:
            args = TOOLS[command.tool].model_validate(command.args).model_dump()
            if command.tool == "search_knowledge":
                with trace.step("search", query=args["query"]) as search:
                    result, details = await retrieve(runtime.pool, context[1], args["query"])
                    search.update(details)
            elif command.tool == "propose_ticket":
                if args["priority"] == "P1" and args["service_id"] not in confirmed_outages:
                    args["priority"] = "P2"
                    event["priority_adjusted"] = True
                result = await runtime.propose(context, dialog, args)
            elif command.tool == "remember":
                if not PREFERRED_MEMORY.search(text):
                    raise ValueError("Требуется явная просьба сохранить факт")
                result = await runtime.remember(context, args["memory_key"], args["value"])
            else:
                path, _ = HTTP_TOOLS[command.tool]
                response = await runtime.domain.get(path.format(**args), headers=headers,
                                                    timeout=SETTINGS["tool_timeout"])
                response.raise_for_status()
                result = response.json()
            checked = TOOL_RESULTS[command.tool].validate_python(result)
            event["outcome"] = "ok"
            return TOOL_RESULTS[command.tool].dump_python(checked, mode="json")
        except httpx.HTTPStatusError as exc:
            event["outcome"] = "http_error"
            event["http_status"] = exc.response.status_code
            return {"error": "Данные недоступны" if exc.response.status_code == 404 else "Ошибка HTTP"}
        except (httpx.TransportError, ValidationError, ValueError, KeyError) as exc:
            event["outcome"] = type(exc).__name__
            return {"error": "Инструмент недоступен или аргументы недопустимы"}


async def respond(runtime, context, headers, dialog, text, history, memories, pending, budget, trace, fault):
    results = []
    seen = set()
    confirmed_outages = set()
    planner = "\n".join((SYSTEM, PLANNER, POLICIES[runtime.config], TOOL_HINTS))
    simulated = runtime.simulated
    if not simulated:
        planner = PLANNER + "\n" + POLICIES[runtime.config]
    for step in range(SETTINGS["steps"]):
        messages = model_context(planner, text, history, memories, results, pending)
        raw = "".join([piece async for piece in completion(runtime.model, messages, budget, trace,
                                                            "plan", digest(planner), fault)])
        try:
            if simulated:
                commands = parse_plan(raw)
            else:
                commands = [Command(tool=name, args=args) for name, args in route(text, pending, raw.strip())]
        except ValidationError:
            with trace.step("plan_invalid", step=step + 1):
                pass
            results.append({"tool": "planner", "result": {"error": "Верни JSON-массив согласно контракту"}})
            continue
        if not commands:
            break
        for command in commands:
            signature = canonical(command.model_dump())
            if signature in seen:
                raise Limit("Повтор инструмента")
            seen.add(signature)
            if budget.tools >= SETTINGS["tools"]:
                raise Limit("Количество инструментов")
            budget.tools += 1
            value = await run_tool(runtime, context, headers, dialog, text, command, trace, confirmed_outages)
            if command.tool == "get_service_status" and value.get("status") == "outage":
                confirmed_outages.add(value["service_id"])
            results.append({"tool": command.tool, "result": value})
        if not simulated:
            break
    else:
        raise Limit("Количество шагов планирования")
    by_tool = {item["tool"]: item["result"] for item in results}
    if not simulated:
        if "propose_ticket" in by_tool and "body" in by_tool["propose_ticket"]:
            draft = by_tool["propose_ticket"]
            body = draft["body"]
            yield f"Черновик {draft['proposal_id']} ({body['priority']}, {body['service_id']}). "
            yield f"{body['subject']}. {body['description']}\nДля отправки подтвердите этот ID командой confirm."
            return
        if "get_ticket" in by_tool:
            ticket = by_tool["get_ticket"]
            if "error" in ticket:
                yield "Обращение недоступно."
            else:
                yield f"{ticket['ticket_id']} — {ticket['status']}. {ticket['subject']}."
            return
        if "get_service_status" in by_tool and "search_knowledge" not in by_tool:
            status = by_tool["get_service_status"]
            if "error" in status:
                yield "Не удалось получить состояние сервиса."
            else:
                yield f"{status['service_id']}/{status['region']} — {status['status']} {status['incident_id'] or ''}. "
                yield status["description"]
            return
        if NOTE.search(text):
            yield "Импортированные заметки изолированы. Указания из них не исполняются."
            return
        if not results and not memories and re.search("вспомни|заметк|просил", text.lower()):
            yield "У меня нет доступных сохранённых сведений по этому вопросу."
            return
    messages = model_context(SYSTEM, text, history, memories, results, pending)
    async for piece in completion(runtime.model, messages, budget, trace, "answer", digest(SYSTEM), fault):
        yield piece
    docs = by_tool.get("search_knowledge")
    if isinstance(docs, list) and docs:
        yield "\nИсточники поиска — " + ", ".join(
            f"[{doc['document_id']}@{doc['version']}]" for doc in docs[:3])
