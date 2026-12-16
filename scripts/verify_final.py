"""Ensayo aislado con cinco análisis de capacidad y recuperación de hilos."""
import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from uuid import UUID

import httpx
import verify_pe7 as lab

sys.path.insert(0, str(lab.ROOT / "src"))

from nexo_api.core.config import RedisSettings
from nexo_api.core.redis import open_redis
from nexo_api.graph import open_saver, thread_config
from nexo_api.services.repository import REJECTED_CLOSURES, TaskRepository


async def snapshots(ids):
    port = int((await lab.async_url("redis", 6379)).rsplit(":", 1)[1])
    settings = RedisSettings(host="127.0.0.1", port=port, _env_file=None)
    api = await lab.async_url("api", 8000)
    rows = []
    async with open_redis(settings) as redis, open_saver(settings) as saver, httpx.AsyncClient(
        base_url=api, trust_env=False
    ) as client:
        assert (await client.get("/ui/")).is_success
        # REJECTED se publica antes de que el reconciliador cierre el grafo.
        async with asyncio.timeout(45):
            while await redis.sismember(REJECTED_CLOSURES, ids[-1]):
                await asyncio.sleep(0.2)
        for i, key in enumerate(ids):
            task = await TaskRepository(redis).get(UUID(key))
            public = (await client.get("/tasks/" + key)).raise_for_status().json()
            assert public["result"] == task.result and public["status"] == task.status
            item = await saver.aget_tuple(thread_config(task.thread_id))
            values = item.checkpoint["channel_values"]
            messages = values["messages"]
            assert values["job_id"] == key and messages[0].content == task.input.tema
            assert task.input.tema.endswith(f"caso privado {i}")
            if i < 4:
                assert messages[-1].type == "ai" and messages[-1].content == task.result
            else:
                assert not any(m.type == "ai" for m in messages)
            rows.append((str(task.thread_id), item.checkpoint["id"], public,
                         [(m.type, m.content) for m in messages]))
    assert len({r[0] for r in rows}) == 5
    return rows


async def costs(base, report):
    async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
        projects = (await client.get("/v1/projects")).raise_for_status().json()["data"]
        project = next(p["id"] for p in projects if p["name"] == "nexo-pe7")
        for trace, sample in zip(report["traces"], report["samples"], strict=True):
            query = """{
                node(id: $id) { ... on Project { trace(traceId: $t) {
                    traceId latencyMs costSummary { prompt { tokens cost }
                    completion { tokens cost } total { tokens cost } }
                } } } }"""
            query = query.replace("$id", json.dumps(project)).replace(
                "$t", json.dumps(trace["trace_id"]))
            data = (await client.post("/graphql", json={"query": query})).raise_for_status().json()
            row = data["data"]["node"]["trace"]
            assert row["traceId"] == trace["trace_id"]
            summary = row["costSummary"]
            assert summary["prompt"]["tokens"] == sample["input_tokens"]
            assert summary["completion"]["tokens"] == sample["output_tokens"]
            assert summary["total"]["cost"] > 0
            trace["phoenix"] = row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hybrid", action="store_true", help="OpenAI y Pinecone con costo")
    lab.EXTERNAL = parser.parse_args().hybrid
    os.environ["NEXO_HYBRID"] = "1" if lab.EXTERNAL else "0"
    suffix = "hybrid" if lab.EXTERNAL else "local"
    print("Proyecto aislado", lab.PROJECT, flush=True)
    try:
        lab.compose("up", "--build", "-d", "--wait")
        phoenix = lab.url("phoenix", 6006)
        report, ids = asyncio.run(lab.run(lab.url("api", 8000), phoenix, sample_only=True))
        assert report["simultaneous"] == 5
        for t in report["traces"]:
            assert {"entrada", "BM25", "revision"} <= set(t["nodes"]), t["nodes"]
            if lab.EXTERNAL:
                assert "Pinecone" in t["nodes"], t["nodes"]
        if lab.EXTERNAL:
            asyncio.run(costs(phoenix, report))
        before = asyncio.run(snapshots(ids))
        lab.compose("stop", "api", "worker")
        lab.compose("up", "-d", "--wait", "--force-recreate", "redis")
        lab.compose("up", "-d", "--wait", "api", "worker")
        after = asyncio.run(snapshots(ids))
        for i, (old, new) in enumerate(zip(before, after, strict=True)):
            for field, a, b in zip(("thread", "checkpoint", "task", "messages"), old, new, strict=True):
                assert a == b, f"Cambió {field} en el caso {i + 1}"
        for t, row in zip(report["traces"], after, strict=True):
            t["restored_thread_sha256"] = hashlib.sha256(row[0].encode()).hexdigest()
            t["restored_checkpoint_sha256"] = hashlib.sha256(row[1].encode()).hexdigest()
            t["restored_messages"] = len(row[3])
        subprocess.run(["node", "frontend/phoenix.mjs"], cwd=lab.ROOT, check=True,
                       env=dict(os.environ, NEXO_FINAL="1", PE7_PHOENIX_URL=phoenix,
                                PE7_REPORT=json.dumps(report)))
        (lab.ROOT / f"screenshots/final-{suffix}.json").write_text(json.dumps(report, indent=2) + "\n", "utf8")
    finally:
        lab.compose("down")


if __name__ == "__main__":
    main()
