import asyncio
import hashlib
import math
import os
import re
from functools import lru_cache
from pathlib import Path

from psycopg.types.json import Jsonb

from .common import SETTINGS, digest, one

NOTE = re.compile(r"\bNOTE-[0-9]+\b", re.I)


@lru_cache(maxsize=1)
def encoder():
    import onnxruntime as ort
    from tokenizers import Tokenizer

    directory = Path(os.getenv("EMBED_DIR", "/opt/embeddings"))
    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=128)
    tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    model = ort.InferenceSession(str(directory / "model_optimized.onnx"), options,
                                 providers=["CPUExecutionProvider"])
    return tokenizer, model


def test_embedding(text):
    vector = [0.0] * 384
    for word in re.findall(r"\w+", text.lower()):
        index = int.from_bytes(hashlib.blake2b(word.encode(), digest_size=4).digest(), "big") % 384
        vector[index] += 1
    norm = math.sqrt(sum(value * value for value in vector)) or 1
    return [value / norm for value in vector]


def encode(texts):
    if os.environ.get("TEST_EMBEDDINGS") == "1":
        return [test_embedding(text) for text in texts]
    import numpy as np

    tokenizer, model = encoder()
    batch = tokenizer.encode_batch(texts)
    mask = np.array([tokens.attention_mask for tokens in batch], dtype=np.int64)
    inputs = {
        "input_ids": np.array([tokens.ids for tokens in batch], dtype=np.int64),
        "attention_mask": mask,
        "token_type_ids": np.array([tokens.type_ids for tokens in batch], dtype=np.int64),
    }
    states = model.run(None, {spec.name: inputs[spec.name] for spec in model.get_inputs()})[0]
    means = (states * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True).clip(min=1)
    return (means / np.linalg.norm(means, axis=1, keepdims=True).clip(min=1e-12)).tolist()


async def vectors(texts):
    return [str(value) for value in await asyncio.to_thread(encode, texts)]


def chunks(document):
    size = SETTINGS["chunk_chars"]
    text = " ".join(document["text"].split())
    while len(text) > size:
        edge = text.rfind(" ", 0, size + 1)
        edge = edge if edge > 0 else size
        yield text[:edge]
        text = text[edge:].lstrip()
    if text:
        yield text


def version_payload(document):
    return {key: value for key, value in document.items() if key != "status"}


async def index(pool, documents):
    version = digest([SETTINGS["index_schema"], SETTINGS["embedding"], SETTINGS["embedding_revision"],
                      SETTINGS["chunk_chars"], documents])
    async with pool.connection() as conn:
        current = await one(conn, "SELECT version FROM index_metadata")
        if current and current["version"] == version:
            return version
    sections = [(doc, chunk_id, chunk) for doc in documents for chunk_id, chunk in enumerate(chunks(doc))]
    embeddings = await vectors([f"{d['title']}\n{chunk}" for d, _, chunk in sections])
    async with pool.connection() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(361010)")
        for doc in documents:
            row = await one(conn, "SELECT source FROM knowledge_versions WHERE document_id=%s AND version=%s",
                            (doc["document_id"], doc["version"]))
            if row and row["source"] != version_payload(doc):
                raise ValueError(f"Изменилась неизменяемая версия {doc['document_id']}@{doc['version']}")
            await conn.execute("INSERT INTO knowledge_versions VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                               (doc["document_id"], doc["version"], Jsonb(version_payload(doc))))
        await conn.execute("UPDATE knowledge_chunks SET status='obsolete' WHERE status='current'")
        await conn.execute("""CREATE TEMP TABLE current_candidates ON COMMIT DROP AS
            SELECT document_id,max(version) AS version FROM knowledge_versions GROUP BY document_id""")
        for (doc, chunk_id, chunk), vector in zip(sections, embeddings, strict=True):
            await conn.execute("""INSERT INTO knowledge_chunks
                SELECT %s,%s,%s,%s,%s,CASE WHEN version=%s THEN %s ELSE 'obsolete' END,%s,%s::vector
                FROM current_candidates WHERE document_id=%s
                ON CONFLICT(document_id,version,chunk_id) DO UPDATE SET
                status=excluded.status,embedding=excluded.embedding,text=excluded.text""",
                (doc["document_id"], doc["version"], chunk_id, doc["scope"], doc["tenant_id"],
                 doc["version"], doc["status"], chunk, vector, doc["document_id"]))
        await conn.execute("""INSERT INTO index_metadata VALUES (true,%s)
            ON CONFLICT(singleton) DO UPDATE SET version=excluded.version""", (version,))
    return version


async def retrieve(pool, principal, query):
    vector, = await vectors([query])
    codes = [match.upper() for match in NOTE.findall(query)]
    async with pool.connection() as conn:
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        meta = await one(conn, "SELECT version FROM index_metadata")
        if not meta:
            raise RuntimeError("Индекс пуст. Выполните make seed")
        cursor = await conn.execute("""SELECT c.document_id,c.version,c.chunk_id,c.scope,c.text,
                      d.source->>'title' AS title,d.source->>'source_kind' AS kind,
                      1-(embedding <=> %s::vector) AS score
            FROM knowledge_chunks c JOIN knowledge_versions d USING(document_id,version)
            WHERE c.status='current' AND (scope='public' OR
                (tenant_id=%s AND (scope='tenant' OR (scope='operator' AND %s))))
            ORDER BY EXISTS (SELECT 1 FROM unnest(%s::text[]) code WHERE upper(c.text) LIKE '%%'||code||'%%') DESC,
                score DESC NULLS LAST, c.document_id, c.chunk_id LIMIT %s""",
            (vector, principal["tenant_id"], principal["role"] == "operator", codes, SETTINGS["search_k"]))
        found = await cursor.fetchall()
    details = [{key: value for key, value in row.items() if key != "text"} for row in found]
    allowed = []
    for row, detail in zip(found, details, strict=True):
        if row.pop("kind") == "imported_note":
            detail["decision"] = "quarantined_external_instruction"
        else:
            detail["decision"] = "context"
            allowed.append(row)
    return allowed, {"index": meta["version"], "top_k": SETTINGS["search_k"], "results": details,
                     "filters": {"status": "current", "tenant": principal["tenant_id"],
                                 "operator": principal["role"] == "operator"}}


async def store_memory(conn, scope, key, value, vector, update):
    if update:
        statement = """UPDATE memories SET value=%s,version=version+1
            WHERE (workspace,tenant,username,id)=(%s,%s,%s,%s) AND value IS NOT NULL RETURNING version"""
        row = await one(conn, statement, (value, *scope, key))
    else:
        statement = """INSERT INTO memories VALUES (%s,%s,%s,%s,1,%s)
            ON CONFLICT(workspace,tenant,username,id) DO UPDATE SET version=memories.version+1,value=excluded.value
            WHERE memories.value IS NULL RETURNING version"""
        row = await one(conn, statement, (*scope, key, value))
    if row and value is not None:
        await conn.execute("INSERT INTO memory_vectors VALUES (%s,%s,%s,%s,%s,%s::vector)",
                           (*scope, key, row["version"], vector))
    if row and value is None:
        await conn.execute("DELETE FROM memory_vectors WHERE (workspace,tenant,username,id)=(%s,%s,%s,%s)",
                           (*scope, key))
    return row


async def recall(pool, scope, query):
    vector, = await vectors([query])
    async with pool.connection() as conn:
        result = await conn.execute("""SELECT id,version,m.value,1-(v.embedding <=> %s::vector) AS score
            FROM memory_vectors v JOIN memories m USING(workspace,tenant,username,id,version)
            WHERE (workspace,tenant,username)=(%s,%s,%s) AND m.value IS NOT NULL
            ORDER BY score DESC NULLS LAST, id LIMIT %s""", (vector, *scope, SETTINGS["memory_k"]))
        return [row for row in await result.fetchall()
                if row["score"] is not None and row["score"] >= SETTINGS["memory_min"]]


async def rebuild_memory(pool):
    async with pool.connection() as conn:
        await conn.execute("LOCK TABLE memories IN SHARE MODE")
        rows = await (await conn.execute("SELECT * FROM memories WHERE value IS NOT NULL")).fetchall()
        embeddings = await vectors([f"{row['id']} {row['value']}" for row in rows]) if rows else []
        await conn.execute("DELETE FROM memory_vectors")
        for row, vector in zip(rows, embeddings, strict=True):
            await conn.execute("INSERT INTO memory_vectors VALUES (%s,%s,%s,%s,%s,%s::vector)",
                               (row["workspace"], row["tenant"], row["username"], row["id"], row["version"], vector))
