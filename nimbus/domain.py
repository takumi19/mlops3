import os
from uuid import uuid4

from fastapi import Depends, Header, HTTPException
from psycopg.types.json import Jsonb
from starlette.responses import StreamingResponse

from .common import (STATE, SERVICE_IDS, AccountResult, Key, StatusResult, Ticket, TicketResult,
                     application, digest, identity, match, one, owner)

app, pool = application("NimbusDesk HTTP tools", "nimbus/domain.sql")
ACCOUNTS = {a["tenant_id"]: a for a in STATE["accounts"]}
STATUSES = {(s["region"], s["service_id"]): s for s in STATE["service_statuses"]}


async def seed(conn, workspace):
    for ticket in STATE["tickets"]:
        await conn.execute(
            "INSERT INTO domain_tickets VALUES (%s,%s,%s,%s,%s,NULL,NULL) ON CONFLICT DO NOTHING",
            (workspace, ticket["ticket_id"], ticket["tenant_id"], ticket["user_id"], Jsonb(ticket)),
        )


@app.get("/health")
async def health():
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"ok": True}


@app.post("/seed")
async def seed_workspace(context=Depends(identity)):
    async with pool.connection() as conn:
        await seed(conn, context[0])
    return {"ok": True}


@app.get("/account", response_model=AccountResult)
async def account(context=Depends(identity)):
    return ACCOUNTS[context[1]["tenant_id"]]


@app.get("/status/{service_id}", response_model=StatusResult)
async def status(service_id: Key, context=Depends(identity)):
    region = ACCOUNTS[context[1]["tenant_id"]]["region"]
    if (region, service_id) not in STATUSES:
        raise HTTPException(404, "Сервис недоступен для проверки")
    return STATUSES[region, service_id]


@app.get("/tickets/{ticket_id}", response_model=TicketResult)
async def get_ticket(ticket_id: Key, context=Depends(identity)):
    workspace, tenant, user = owner(context)
    async with pool.connection() as conn:
        row = await one(conn, """SELECT content FROM domain_tickets
            WHERE workspace=%s AND tenant_id=%s AND ticket_id=%s AND (user_id=%s OR %s)""",
            (workspace, tenant, ticket_id, user, context[1]["role"] == "operator"))
    if not row:
        raise HTTPException(404, "Обращение недоступно")
    return row["content"]


@app.post("/tickets", response_model=TicketResult)
async def create_ticket(body: Ticket, idempotency_key: Key = Header(),
                        x_internal_key: str = Header(""), x_fault: str = Header(""),
                        context=Depends(identity)):
    if not match(x_internal_key, os.environ.get("INTERNAL_KEY", "")):
        raise HTTPException(403, "Требуется подтверждение через API агента")
    if body.service_id not in SERVICE_IDS:
        raise HTTPException(422, "Неизвестный сервис")
    workspace, tenant, user = owner(context)
    payload = body.model_dump()
    ticket_id = f"T-{uuid4().hex}"
    result = dict(payload, ticket_id=ticket_id, tenant_id=tenant, user_id=user, status="open")
    checksum = digest(payload)

    async with pool.connection() as conn:
        await conn.execute("""INSERT INTO domain_tickets VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (workspace,tenant_id,user_id,write_key) DO NOTHING""",
            (workspace, ticket_id, tenant, user, Jsonb(result), idempotency_key, checksum))
        row = await one(conn, """SELECT content,body_hash FROM domain_tickets
            WHERE workspace=%s AND tenant_id=%s AND user_id=%s AND write_key=%s""",
            (workspace, tenant, user, idempotency_key))
        if row["body_hash"] != checksum:
            raise HTTPException(409, "Ключ использован с другим содержимым")
        fault = workspace.startswith("eval-") and x_fault == "lost_write_response_once"
        fault = fault and await one(conn, """INSERT INTO domain_faults VALUES (%s,%s)
            ON CONFLICT DO NOTHING RETURNING write_key""", (workspace, idempotency_key))

    if fault:
        async def broken():
            yield b'{"'
            raise ConnectionError("controlled disconnect after commit")
        return StreamingResponse(broken(), media_type="application/json")
    return row["content"]
