import argparse
import asyncio
import json

from .api import pool
from .common import ROOT
from .search import index, rebuild_memory


async def run(args):
    async with pool:
        if args.rebuild_memory:
            await rebuild_memory(pool)
        else:
            if args.if_empty:
                async with pool.connection() as conn:
                    cursor = await conn.execute("SELECT version FROM index_metadata")
                    if await cursor.fetchone():
                        return
            with open(args.corpus, encoding="utf-8") as handle:
                documents = [json.loads(line) for line in handle if line.strip()]
            print(await index(pool, documents))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", default=ROOT / "data/knowledge.jsonl")
    parser.add_argument("--if-empty", action="store_true")
    parser.add_argument("--rebuild-memory", action="store_true")
    asyncio.run(run(parser.parse_args()))
