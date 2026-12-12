import hashlib
import hmac
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, StringConstraints

ROOT = Path(__file__).resolve().parents[1]
STATE = json.loads((ROOT / "data/service_state.json").read_text())
SETTINGS = json.loads((ROOT / "config/settings.json").read_text())
IDENTITIES = {item["user_id"]: item for item in STATE["identities"]}
SERVICE_IDS = {item["service_id"] for item in STATE["service_statuses"]}
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Ticket(Input):
    service_id: Key
    subject: Short
    description: Text
    priority: Literal["P1", "P2", "P3"]


class TicketResult(Ticket):
    ticket_id: Key
    tenant_id: Key
    user_id: Key
    status: str


class AccountResult(Input):
    tenant_id: Key
    name: str
    plan: str
    region: Key
    storage_used_gib: int
    storage_limit_gib: int


class StatusResult(Input):
    service_id: Key
    region: Key
    status: Literal["operational", "degraded", "outage"]
    incident_id: Key | None
    description: str


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def match(left, right):
    return bool(left and right and hmac.compare_digest(left.encode(), right.encode()))


def identity(authorization: str = Header(""), x_workspace: Key = Header("live")):
    token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    if x_workspace != "live" and not x_workspace.startswith("eval-"):
        raise HTTPException(400, "Недопустимый стенд")
    if x_workspace.startswith("eval-"):
        for name, principal in IDENTITIES.items():
            secret = os.environ.get("EVAL_KEY", "")
            derived = hmac.new(secret.encode(), name.encode(), "sha256").hexdigest()
            if secret and match(token, derived):
                return x_workspace, principal
    else:
        for name, principal in IDENTITIES.items():
            if match(token, os.environ.get(f"TOKEN_{name.upper()}", "")):
                return x_workspace, principal
    raise HTTPException(401, "Требуется токен")


def owner(context):
    workspace, principal = context
    return workspace, principal["tenant_id"], principal["user_id"]


def application(name, schema):
    pool = AsyncConnectionPool(os.environ.get("DATABASE_URL", "postgresql://nimbus:nimbus@db/nimbus"),
                               open=False, min_size=1, max_size=24, timeout=6,
                               kwargs={"row_factory": dict_row})

    @asynccontextmanager
    async def lifespan(app):
        await pool.open(wait=True)
        try:
            async with pool.connection() as conn:
                await conn.execute((ROOT / schema).read_text())
            yield
        finally:
            await pool.close()

    return FastAPI(title=name, lifespan=lifespan), pool


async def one(conn, sql, params=()):
    return await (await conn.execute(sql, params)).fetchone()
