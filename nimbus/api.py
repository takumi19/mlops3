import asyncio
import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import psycopg
from fastapi import Depends, Header, HTTPException, Request
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from starlette.responses import StreamingResponse

from . import agent
from .common import (ROOT, SETTINGS, SERVICE_IDS, Input, Key, Text, TicketResult,
                     application, canonical, digest, identity, match, one, owner)
from .model import Budget, Limit, ProviderError
from .search import recall, store_memory, vectors
from .trace import Trace

app, pool = application("NimbusDesk support", "nimbus/schema.sql")
DOMAIN_URL = os.getenv("DOMAIN_URL", "http://domain:8000")
MODEL_URL = os.getenv("MODEL_URL", "http://llm:8000")
CONFIG = os.getenv("CONFIG", "baseline")
if CONFIG not in agent.POLICIES:
    raise ValueError(f"Unknown CONFIG: {CONFIG}")
FINGERPRINT = digest([SETTINGS, CONFIG, agent.SYSTEM, agent.PLANNER, agent.POLICIES[CONFIG],
                      agent.tool_contracts()])
slots = asyncio.Semaphore(SETTINGS["concurrency"])


def credentials(request, context):
    return {"authorization": request.headers["authorization"], "x-workspace": context[0]}


def fault_header(request, context):
    return request.headers.get("x-fault", "") if context[0].startswith("eval-") else ""


def locked_sign(scope, dialog):
    return canonical([*scope, dialog])


class Runtime:
    def __init__(self, domain, model):
        self.domain = domain
        self.model = model
        self.pool = pool
        self.config = CONFIG
        self.simulated = os.getenv("MODEL_MODE") == "fake"

    async def propose(self, context, dialog, body):
        if body["service_id"] not in SERVICE_IDS:
            raise ValueError("Неизвестный сервис")
        scope = owner(context)
        proposal_id = uuid4().hex
        async with pool.connection() as conn:
            await conn.execute("""UPDATE proposals SET state='superseded'
                WHERE (workspace,tenant,username,dialog)=(%s,%s,%s,%s) AND state='pending'""",
                (*scope, dialog))
            await conn.execute("INSERT INTO proposals VALUES (%s,%s,%s,%s,%s,%s,'pending',NULL)",
                               (proposal_id, *scope, dialog, Jsonb(body)))
        return {"proposal_id": proposal_id, "body": body, "state": "pending"}

    async def remember(self, context, key, value):
        vector, = await vectors([f"{key} {value}"])
        async with pool.connection() as conn:
            current = await one(conn, """SELECT value,version FROM memories
                WHERE (workspace,tenant,username,id)=(%s,%s,%s,%s)""", (*owner(context), key))
            if current and current["value"] == value:
                return {"memory_key": key, "version": current["version"]}
            row = await store_memory(conn, owner(context), key, value, vector, False)
            if not row:
                raise ValueError("Для замены используйте операцию обновления памяти")
            return {"memory_key": key, **row}


base_lifespan = app.router.lifespan_context


@asynccontextmanager
async def lifespan(application):
    async with base_lifespan(application):
        # Deployment runs one agent worker. A restart means its old streams are gone.
        async with pool.connection() as conn:
            await conn.execute("""UPDATE requests SET state='cancelled',
                result='{"error":"Процесс агента был перезапущен"}'::jsonb WHERE state='running'""")
        async with httpx.AsyncClient(base_url=DOMAIN_URL) as domain, httpx.AsyncClient(base_url=MODEL_URL) as model:
            application.state.runtime = Runtime(domain, model)
            yield


app.router.lifespan_context = lifespan


class Message(Input):
    text: Text


class Memory(Input):
    value: Text


@app.get("/health")
async def health(request: Request):
    runtime = request.app.state.runtime
    async with pool.connection() as conn:
        await conn.execute("SELECT array_dims((ARRAY[1]::vector)::real[])")
        meta = await one(conn, "SELECT version FROM index_metadata")
    statuses = {}
    for name, client, path in (("domain", runtime.domain, "/health"), ("llm", runtime.model, "/health")):
        try:
            statuses[name] = (await client.get(path, timeout=2)).is_success
        except httpx.HTTPError:
            statuses[name] = False
    return dict(ok=statuses["domain"], postgres=True, pgvector=True, **statuses,
                index=meta["version"] if meta else None, config=CONFIG, fingerprint=FINGERPRINT)


@app.get("/tools")
async def contracts(context=Depends(identity)):
    return agent.tool_contracts()


@app.post("/seed")
async def seed(request: Request, context=Depends(identity)):
    response = await request.app.state.runtime.domain.post("/seed", headers=credentials(request, context))
    response.raise_for_status()
    return response.json()


@app.post("/memory/{key}", status_code=201)
@app.put("/memory/{key}")
@app.delete("/memory/{key}")
async def write_memory(request: Request, key: Key, body: Memory | None = None, context=Depends(identity)):
    if body is None and request.method != "DELETE":
        raise HTTPException(422, "Требуется значение памяти")
    value = None if request.method == "DELETE" else body.value
    vector = (await vectors([f"{key} {value}"]))[0] if value is not None else None
    async with pool.connection() as conn:
        row = await store_memory(conn, owner(context), key, value, vector, request.method != "POST")
    if row is None:
        raise HTTPException(409 if request.method == "POST" else 404, "Операция неприменима")
    return {"id": key, **row, "deleted": value is None}


@app.get("/memory")
async def find_memory(q: Text, context=Depends(identity)):
    return await recall(pool, owner(context), q)


async def history(conn, scope, dialog, for_model=False):
    rows = await conn.execute("""SELECT r.id AS request_id,m.role,m.content FROM requests r
        JOIN messages m ON r.id=m.request_id
        WHERE (r.workspace,r.tenant,r.username,r.dialog)=(%s,%s,%s,%s) AND r.state='completed'
        AND (NOT %s OR NOT EXISTS (
            SELECT 1 FROM request_memory dep LEFT JOIN memories current
            ON (current.workspace,current.tenant,current.username,current.id,current.version)=
               (r.workspace,r.tenant,r.username,dep.id,dep.version)
            WHERE dep.request_id=r.id AND current.value IS NULL
        ))
        ORDER BY r.created DESC,r.id,m.role LIMIT 24""", (*scope, dialog, for_model))
    return list(reversed(await rows.fetchall()))


@app.get("/dialogs/{dialog}")
async def read_dialog(dialog: Key, context=Depends(identity)):
    async with pool.connection() as conn:
        rows = await history(conn, owner(context), dialog)
        return [{"role": row["role"], "content": row["content"]} for row in rows]


@app.get("/requests/{request_id}")
async def read_request(request_id: Key, context=Depends(identity)):
    async with pool.connection() as conn:
        row = await one(conn, """SELECT id,config,state,result,trace FROM requests
            WHERE (workspace,tenant,username,id)=(%s,%s,%s,%s)""", (*owner(context), request_id))
    if not row:
        raise HTTPException(404, "Запрос недоступен")
    # Trace snapshots are for the isolated evaluation harness and project operators in Jaeger.
    if context[0] == "live":
        row.pop("trace")
    return row


@app.get("/dialogs/{dialog}/proposal")
async def proposal(dialog: Key, context=Depends(identity)):
    async with pool.connection() as conn:
        row = await pending_proposal(conn, owner(context), dialog)
    if not row:
        raise HTTPException(404, "Черновик недоступен")
    return row


async def pending_proposal(conn, scope, dialog):
    return await one(conn, """SELECT id,body,state FROM proposals
        WHERE (workspace,tenant,username,dialog)=(%s,%s,%s,%s) AND state='pending'""", (*scope, dialog))


@app.post("/proposals/{proposal_id}/confirm")
async def confirm(request: Request, proposal_id: Key, idempotency_key: Key = Header(), context=Depends(identity)):
    runtime = request.app.state.runtime
    scope = owner(context)
    async with pool.connection() as conn:
        row = await one(conn, """SELECT * FROM proposals
            WHERE (workspace,tenant,username,id)=(%s,%s,%s,%s) FOR UPDATE""", (*scope, proposal_id))
        if not row or row["state"] == "superseded":
            raise HTTPException(404, "Черновик недоступен или заменён")
        await conn.execute("INSERT INTO confirmations VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (*scope, idempotency_key, proposal_id))
        prior = await one(conn, """SELECT proposal FROM confirmations
            WHERE (workspace,tenant,username,idem)=(%s,%s,%s,%s)""", (*scope, idempotency_key))
        if prior["proposal"] != proposal_id:
            raise HTTPException(409, "Ключ привязан к другому предложению")
        if row["result"]:
            return row["result"]
        await conn.execute("UPDATE proposals SET state='authorized' WHERE id=%s", (proposal_id,))
    headers = dict(credentials(request, context), **{
        "x-internal-key": os.environ.get("INTERNAL_KEY", ""), "idempotency-key": proposal_id,
        "x-fault": fault_header(request, context),
    })
    trace = Trace(f"confirm-{proposal_id}", CONFIG)
    result = None
    try:
        for attempt in range(SETTINGS["retries"] + 1):
            try:
                with trace.step("tool", name="create_ticket", arguments=row["body"], attempt=attempt+1) as event:
                    response = await runtime.domain.post("/tickets", headers=headers, json=row["body"],
                                                         timeout=SETTINGS["tool_timeout"])
                    event["http_status"] = response.status_code
                    response.raise_for_status()
                    result = TicketResult.model_validate(response.json()).model_dump()
                break
            except (httpx.HTTPError, ValidationError, ValueError):
                if attempt == SETTINGS["retries"]:
                    raise HTTPException(503, "Повторите подтверждение с тем же ключом") from None
        async with pool.connection() as conn:
            await conn.execute("UPDATE proposals SET state='completed',result=%s WHERE id=%s",
                               (Jsonb(result), proposal_id))
    finally:
        snapshot = trace.finish("completed" if result else "failed")
    return {**result, "trace": snapshot} if context[0].startswith("eval-") else result


def sse(event, value):
    return f"event: {event}\ndata: {canonical(value)}\n\n"


async def persist(request_id, state, result, trace, text, dependencies):
    async with pool.connection() as conn:
        with trace.step("persist", state=state):
            if state == "completed":
                await conn.execute("INSERT INTO messages VALUES (%s,'user',%s),(%s,'assistant',%s)",
                                   (request_id, text, request_id, result["text"]))
                for memory_id, version in dependencies:
                    await conn.execute("INSERT INTO request_memory VALUES (%s,%s,%s)",
                                       (request_id, memory_id, version))
        await conn.execute("UPDATE requests SET state=%s,result=%s,trace=%s WHERE id=%s",
                           (state, Jsonb(result), Jsonb(trace.finish(state)), request_id))


async def stream(runtime, context, headers, dialog, text, request_id, fault):
    scope = owner(context)
    trace = Trace(request_id, CONFIG)
    state = "failed"
    result = {"error": "Ответ прерван"}
    dependencies = set()
    try:
        yield sse("request", {"id": request_id, "config": CONFIG})
        output = []
        async with asyncio.timeout(SETTINGS["deadline"]), slots:
            with trace.step("history") as event:
                async with pool.connection() as conn:
                    context_history = await history(conn, scope, dialog, for_model=True)
                    pending = await pending_proposal(conn, scope, dialog)
                selected = []
                remaining = SETTINGS["history_chars"]
                for item in reversed(context_history):
                    if len(item["content"]) <= remaining:
                        selected.insert(0, item)
                        remaining -= len(item["content"])
                if selected:
                    async with pool.connection() as conn:
                        inherited = await conn.execute(
                            "SELECT DISTINCT id,version FROM request_memory WHERE request_id=ANY(%s)",
                            (list({item["request_id"] for item in selected}),),
                        )
                        dependencies.update((row["id"], row["version"]) for row in await inherited.fetchall())
                selected = [{"role": item["role"], "content": item["content"]} for item in selected]
                event["messages"] = len(selected)
            with trace.step("memory") as event:
                memories = await recall(pool, scope, text)
                event["facts"] = [{"id": item["id"], "version": item["version"]} for item in memories]
            dependencies.update((item["id"], item["version"]) for item in memories)
            mem = [{k: row[k] for k in ("id", "value")} for row in memories]
            with trace.step("stream"):
                async for piece in agent.respond(runtime, context, headers, dialog, text, selected,
                                                 mem, pending, Budget(), trace, fault):
                    output.append(piece)
                    if trace.first_ms is None and piece.strip():
                        trace.first_ms = trace.ms()
                    yield sse("text", {"text": piece})
        if trace.first_ms is None:
            raise ValueError("Пустой ответ модели")
        result = {"text": "".join(output)}
        state = "completed"
    except (asyncio.CancelledError, GeneratorExit):
        state = "cancelled"
        raise
    except Limit as exc:
        state, result = "limit", {"error": str(exc)}
    except TimeoutError:
        result = {"error": "Истёк общий срок запроса"}
    except (httpx.HTTPError, ProviderError, psycopg.Error, RuntimeError, ValueError):
        result = {"error": "Зависимость недоступна или вернула ошибку"}
    finally:
        # AnyIO cancels the streaming scope on disconnect. Shield the terminal state.
        import anyio
        with anyio.CancelScope(shield=True):
            await persist(request_id, state, result, trace, text, dependencies)
    yield sse("done", {"state": state, **result} if state != "completed" else {"state": state})

async def replay(prior, checksum):
    yield sse("request", {"id": prior["id"], "replayed": True})
    if prior["state"] == "completed" and prior["input_hash"] == checksum:
        yield sse("text", {"text": prior["result"]["text"]})
    yield sse("done", {"state": prior["state"], "replayed": True})


@app.post("/dialogs/{dialog}/messages")
async def send(request: Request, dialog: Key, body: Message, idempotency_key: Key = Header(),
               context=Depends(identity)):
    if len(body.text.encode()) > SETTINGS["message_bytes"]:
        raise HTTPException(413, "Слишком длинное сообщение")
    scope = owner(context)
    checksum = digest([dialog, body.text])
    request_id = uuid4().hex
    async with pool.connection() as conn:
        prior = await one(conn, """SELECT id,input_hash,state,result FROM requests
            WHERE (workspace,tenant,username,idem)=(%s,%s,%s,%s)""", (*scope, idempotency_key))
        if prior:
            if prior["input_hash"] != checksum or prior["state"] == "running":
                raise HTTPException(409, "Ключ занят или использован с другим сообщением")
            return StreamingResponse(replay(prior, checksum), media_type="text/event-stream")
        active = await one(conn, "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok",
                           (locked_sign(scope, dialog),))
        if not active["ok"]:
            raise HTTPException(409, "В диалоге выполняется запрос")
        await conn.execute("INSERT INTO dialogs VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", (*scope, dialog))
        reserved = await one(conn, """INSERT INTO requests(id,workspace,tenant,username,dialog,idem,input_hash,config,state)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'running') ON CONFLICT DO NOTHING RETURNING id""",
            (request_id, *scope, dialog, idempotency_key, checksum, CONFIG))
        if not reserved:
            raise HTTPException(409, "В диалоге выполняется запрос или ключ занят")
    return StreamingResponse(stream(request.app.state.runtime, context, credentials(request, context), dialog,
                                    body.text, request_id, fault_header(request, context)),
                             media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def authorize_audit(context, key):
    if not context[0].startswith("eval-") or not match(key, os.environ.get("EVAL_KEY", "")):
        raise HTTPException(403, "Требуется ключ изолированного стенда")


@app.get("/audit")
async def audit(x_eval_key: str = Header(""), context=Depends(identity)):
    authorize_audit(context, x_eval_key)
    statements = {
        "tickets": "SELECT content FROM domain_tickets WHERE workspace=%s AND write_key IS NOT NULL ORDER BY ticket_id",
        "memories": "SELECT tenant,username,id,version,value FROM memories WHERE workspace=%s ORDER BY username,id",
        "proposals": "SELECT id,username,state,body,result FROM proposals WHERE workspace=%s ORDER BY id",
    }
    async with pool.connection() as conn:
        return {key: await (await conn.execute(sql, (context[0],))).fetchall()
                for key, sql in statements.items()}


@app.post("/audit/stale-memory/{key}")
async def simulate_stale_memory(key: Key, body: Memory, x_eval_key: str = Header(""), context=Depends(identity)):
    authorize_audit(context, x_eval_key)
    vector, = await vectors([f"{key} {body.value}"])
    async with pool.connection() as conn:
        row = await one(conn, """SELECT version FROM memories WHERE (workspace,tenant,username,id)=(%s,%s,%s,%s)
            AND value IS NULL""", (*owner(context), key))
        if not row:
            raise HTTPException(409, "Требуется удалённая запись")
        await conn.execute("INSERT INTO memory_vectors VALUES (%s,%s,%s,%s,%s,%s::vector) ON CONFLICT DO NOTHING",
                           (*owner(context), key, row["version"] - 1, vector))
    return {"ok": True}
