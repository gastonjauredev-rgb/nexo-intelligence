import asyncio
import multiprocessing
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from nexo_api.core.config import RedisSettings, WorkerSettings
from nexo_api.core.redis import open_redis
from nexo_api.graph import open_saver, thread_config
from nexo_api.main import DefaultQueue
from nexo_api.schemas.tasks import Status
from nexo_api.services.arq_queue import QUEUE, open_arq
from nexo_api.services.repository import TaskRepository
from nexo_api.worker import process_task, serve
from tests.test_api_tasks import PAYLOAD, api
from tests.test_task_persistence import DATA, compose, settings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_limits():
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, timeout=0, concurrency=0)


async def test_pool_closed_on_exception():
    with patch("nexo_api.services.arq_queue.ArqRedis", return_value=AsyncMock()) as pool:
        with pytest.raises(ValueError):
            async with open_arq(RedisSettings(_env_file=None)):
                raise ValueError()
        pool.return_value.aclose.assert_awaited_once_with(close_connection_pool=True)


def child(config, release, started, stop):
    """Worker ARQ independiente con una barrera antes del orquestador local."""
    os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
    from nexo_api.services.runtime import open_runtime

    async def run():
        async with open_runtime(config) as graph:
            await consume(graph)

    async def consume(graph):
        async def execute(task):
            started.put((str(task.job_id), os.getpid()))
            if task.input.tema == "exception":
                raise RuntimeError("password=private")
            if task.input.tema == "timeout":
                await asyncio.sleep(30)
            while not release.is_set():
                await asyncio.sleep(0.02)
            return await graph(task)

        limits = WorkerSettings(_env_file=None, concurrency=5, timeout=5, reconcile_interval=0.2)
        service = asyncio.create_task(serve(config, limits, execute))
        while not stop.is_set() and not service.done():
            await asyncio.sleep(0.05)
        service.cancel()
        try:
            await service
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


@asynccontextmanager
async def independent_worker(config):
    mp = multiprocessing.get_context("spawn")
    release, started, stop = mp.Event(), mp.Queue(), mp.Event()
    proc = mp.Process(target=child, args=(config, release, started, stop))
    proc.start()
    try:
        yield proc, release, started
    finally:
        stop.set()
        await asyncio.to_thread(proc.join, 10)
        if proc.is_alive():
            proc.kill()
            await asyncio.to_thread(proc.join, 5)
            pytest.fail("El worker no finalizó a tiempo")
        started.close()


async def wait_status(client, job_id, expected):
    async with asyncio.timeout(45):
        while True:
            response = await client.get(f"/tasks/{job_id}")
            assert response.status_code == 200
            body = response.json()
            if body["status"] == expected:
                return body
            assert body["status"] not in {"DONE", "FAILED"}, body
            await asyncio.sleep(0.05)


async def test_real_post_five_parallel_and_failures(compose):
    config = settings(compose)
    async with api(config, DefaultQueue.ARQ) as (app, client):
        assert (await client.get("/ready")).status_code == 200
        with patch("langgraph.graph.state.CompiledStateGraph.ainvoke", new_callable=AsyncMock) as invoke:
            responses = await asyncio.gather(*(
                client.post("/tasks", json={**PAYLOAD, "datos": {
                    **PAYLOAD["datos"], "libres_gb": 200 + i, "intervencion_dias": 5,
                }}) for i in range(5)
            ))
            invoke.assert_not_awaited()
        assert all(r.status_code == 202 and r.json()["status"] == "PENDING" for r in responses)
        ids = [r.json()["job_id"] for r in responses]
        assert len(set(ids)) == 5
        assert await app.state.tasks.queue.enqueue(UUID(ids[0]))
        assert await app.state.redis.zcard(QUEUE) == 5
        print("PENDING", ids)
    # Nueva instancia de API. Ningún proceso HTTP conserva el estado.
    async with api(config, DefaultQueue.ARQ) as (_, client), independent_worker(config) as (proc, release, started):
        arrivals = [await asyncio.to_thread(started.get, True, 60) for _ in ids]
        assert set(arrivals) == {(i, proc.pid) for i in ids}
        assert proc.pid != os.getpid()
        for i in ids:
            assert (await client.get(f"/tasks/{i}")).json()["status"] == "RUNNING"
        assert (await client.get("/health")).status_code == 200
        print("RUNNING", proc.pid, len(arrivals), "health 200")
        release.set()
        for i, job_id in enumerate(ids):
            body = await wait_status(client, job_id, "DONE")
            assert f"{125+i} GB" in body["result"]
        print("DONE 5, GB 125..129")
        for topic, code in [("exception", "internal"), ("timeout", "timeout")]:
            response = await client.post("/tasks", json={**PAYLOAD, "tema": topic})
            assert response.status_code == 202
            body = await wait_status(client, response.json()["job_id"], "FAILED")
            assert body["error"] == code and "private" not in str(body)
    assert proc.exitcode == 0
    # Verificar los hilos desde otro pool una vez cerrado el proceso consumidor.
    async with open_redis(config) as client, open_saver(config) as saver:
        for job_id in ids:
            record = await TaskRepository(client).get(UUID(job_id))
            saved = await saver.aget_tuple(thread_config(record.thread_id))
            assert saved.checkpoint["channel_values"]["messages"][-1].content == record.result
            assert await saver.aget_tuple(thread_config(record.job_id)) is None


async def test_ambiguous_ack_and_pending_recovery(compose):
    config = settings(compose)
    async with api(config, DefaultQueue.ARQ) as (app, client):
        pool = app.state.tasks.queue.pool
        enqueue = pool.enqueue_job

        async def lost(*args, **kwargs):
            await enqueue(*args, **kwargs)
            raise RedisConnectionError("private")

        with patch.object(pool, "enqueue_job", lost):
            confirmed = await client.post("/tasks", json=PAYLOAD)
            assert confirmed.status_code == 202
            with patch.object(pool, "pipeline", side_effect=RedisConnectionError("private")):
                assert (await client.get("/ready")).status_code == 503
        # La escritura llegó, pero también falla el canal de verificación.
        with patch.object(pool, "enqueue_job", lost), patch.object(
            pool, "pipeline", side_effect=[pool.pipeline(), RedisConnectionError("private")],
        ):
            blind = await client.post("/tasks", json=PAYLOAD)
            assert blind.status_code == 503 and "private" not in blind.text
            blind_id = (await client.get(blind.headers["Location"])).json()["job_id"]
        with patch.object(pool, "enqueue_job", AsyncMock(side_effect=RedisConnectionError())):
            uncertain = await client.post("/tasks", json=PAYLOAD)
            assert uncertain.status_code == 503
            pending = (await client.get(uncertain.headers["Location"])).json()
            assert pending["status"] == "PENDING"
        orphan = await TaskRepository(app.state.redis).create(DATA)
        assert await app.state.redis.zcard(QUEUE) == 2
        async with independent_worker(config) as (_, release, _):
            release.set()
            for key in (confirmed.json()["job_id"], blind_id, pending["job_id"], orphan.job_id):
                await wait_status(client, key, "AWAITING_APPROVAL")


async def test_competing_consumers_and_cancel(compose):
    config = settings(compose)
    async with open_redis(config) as a, open_redis(config) as b:
        repo = TaskRepository(a)
        task = await repo.create(DATA)
        entered = asyncio.Event()

        async def wait(task):
            entered.set()
            await asyncio.sleep(30)

        execute = AsyncMock(side_effect=wait)
        contexts = [dict(repository=TaskRepository(c), settings=WorkerSettings(_env_file=None),
                         execute=execute) for c in (a, b)]
        workers = [asyncio.create_task(process_task(ctx, str(task.job_id))) for ctx in contexts]
        await asyncio.wait_for(entered.wait(), 3)
        done, active = await asyncio.wait(workers, timeout=3, return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == len(active) == 1
        await done.pop()
        winner = active.pop()
        winner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await winner
        await process_task(contexts[0], str(task.job_id))
        execute.assert_awaited_once()
        assert (await repo.get(task.job_id)).status == Status.FAILED


async def test_killed_worker_and_restart(compose):
    config = settings(compose)
    async with api(config, DefaultQueue.ARQ) as (_, client):
        response = await client.post("/tasks", json=PAYLOAD)
        key = response.json()["job_id"]
        async with independent_worker(config) as (proc, _, started):
            assert (await asyncio.to_thread(started.get, True, 60))[0] == key
            proc.kill()
            await asyncio.to_thread(proc.join, 5)
        assert (await client.get(f"/tasks/{key}")).json()["status"] == "RUNNING"
        async with independent_worker(config) as (_, release, _):
            release.set()
            result = await wait_status(client, key, "FAILED")
            assert result["error"] == "timeout"
            fresh = await client.post("/tasks", json=PAYLOAD)
            await wait_status(client, fresh.json()["job_id"], "AWAITING_APPROVAL")
