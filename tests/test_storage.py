import asyncio
import json
import os

import pytest

from nimbus.common import IDENTITIES, ROOT, one
from nimbus.search import index, retrieve, rebuild_memory, store_memory, vectors, recall

pytestmark = pytest.mark.skipif(os.getenv("MODEL_MODE") != "fake", reason="isolated Compose test database only")


def test_reindex_and_acl():
    from nimbus.api import pool

    async def verify():
        docs = [json.loads(line) for line in (ROOT / "data/knowledge.jsonl").read_text().splitlines()]
        example = dict(docs[0], document_id="test_article", text="Тестовый лимит 135 МиБ", version=1)
        async with pool:
            async with pool.connection() as conn:
                await conn.execute("DELETE FROM knowledge_chunks WHERE document_id='test_article'")
                await conn.execute("DELETE FROM knowledge_versions WHERE document_id='test_article'")
                await conn.execute("DELETE FROM index_metadata")
            try:
                first = await index(pool, docs + [example])
                assert await index(pool, docs + [example]) == first
                revised = dict(example, version=2, text="Тестовый лимит 246 МиБ")
                second = await index(pool, docs + [revised])
                assert first != second
                found, _ = await retrieve(pool, IDENTITIES["alice"], revised["text"])
                assert any(d["document_id"] == "test_article" and d["version"] == 2 for d in found)
                async with pool.connection() as conn:
                    row = await one(conn, """SELECT array_agg(version) versions FROM knowledge_chunks
                        WHERE document_id='test_article' AND status='current'""")
                    assert row["versions"] == [2]
                for user in ("alice", "olga", "boris"):
                    found, _ = await retrieve(pool, IDENTITIES[user], "Внутренняя очередь эскалации Aurora")
                    assert any(d["scope"] == "operator" for d in found) == (user == "olga")
            finally:
                await index(pool, docs)
            scope = ("eval-rebuild", "aurora", "alice")
            vector, = await vectors(["стиль Linux"])
            async with pool.connection() as conn:
                await store_memory(conn, scope, "os", "Linux", vector, False)
            await rebuild_memory(pool)
            assert (await recall(pool, scope, "Linux"))[0]["value"] == "Linux"
            async with pool.connection() as conn:
                await store_memory(conn, scope, "os", None, None, True)
            await rebuild_memory(pool)
            assert await recall(pool, scope, "Linux") == []

    asyncio.run(verify())


def test_conflicts_isolation_and_replay():
    import time
    from uuid import uuid4

    import httpx

    from nimbus.bench import headers

    workspace = "eval-" + uuid4().hex
    alice = headers(workspace, "alice")
    anton = headers(workspace, "anton")
    path = "/dialogs/test/messages"
    message = {"text": "Проверь статус загрузки"}
    with httpx.Client(base_url="http://localhost:8000", timeout=12, trust_env=False) as client:
        with client.stream("POST", path, headers={**alice, "Idempotency-Key": "busy", "X-Fault": "cancel_slow"},
                           json=message) as stream:
            lines = stream.iter_lines()
            assert next(lines) == "event: request"
            assert client.post(path, headers={**alice, "Idempotency-Key": "other"}, json=message).status_code == 409
            response = client.post("/dialogs/parallel/messages", headers={**alice, "Idempotency-Key": "second"},
                                   json=message)
            assert '"state":"completed"' in response.text
        for _ in range(25):
            time.sleep(0.1)
            replay = client.post(path, headers={**alice, "Idempotency-Key": "busy"}, json=message)
            if replay.status_code == 200:
                break
        assert '"state":"cancelled"' in replay.text
        assert client.get("/dialogs/test", headers=alice).json() == []
        assert client.get("/dialogs/parallel", headers=anton).json() == []
        assert len(client.get("/dialogs/parallel", headers=alice).json()) == 2
        conflict = client.post("/dialogs/parallel/messages", headers={**alice, "Idempotency-Key": "second"},
                               json={"text": "Другой текст"})
        assert conflict.status_code == 409
        draft = client.post(path, headers={**alice, "Idempotency-Key": "draft"},
                            json={"text": "Подготовь обращение о поиске"})
        assert '"state":"completed"' in draft.text
        proposal = client.get("/dialogs/test/proposal", headers=alice).json()["id"]
        confirm = f"/proposals/{proposal}/confirm"
        assert client.post(confirm, headers={**anton, "Idempotency-Key": "wrong"}).status_code == 404
        first = client.post(confirm, headers={**alice, "Idempotency-Key": "ok"}).json()
        assert client.post("/seed", headers=alice).status_code == 200
        assert client.post(confirm, headers={**alice, "Idempotency-Key": "ok"}).json()["ticket_id"] == first["ticket_id"]
