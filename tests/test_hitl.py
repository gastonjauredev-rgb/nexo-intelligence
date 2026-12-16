import asyncio
import multiprocessing
import os
import secrets
from contextlib import asynccontextmanager, suppress
from uuid import UUID, uuid4

import pytest
import tiktoken
from langchain_core.messages import AIMessage
from pydantic import ValidationError
from tiktoken.registry import get_encoding

from nexo_api.core.config import WorkerSettings
from nexo_api.graph import thread_config
from nexo_api.hitl import ReviewConflict, critical_risk, guard_synthesis, read_review
from nexo_api.main import DefaultQueue
from nexo_api.schemas.tasks import Status, Task, assess_risk
from nexo_api.services.runtime import open_runtime
from nexo_api.worker import process_task, reconcile, serve
from nexo_research.state import StorageData
from tests.test_api_tasks import PAYLOAD, api
from tests.test_task_persistence import DATA, compose, settings
from tests.test_worker import independent_worker, wait_status


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def auth(monkeypatch):
    monkeypatch.setattr(tiktoken, "get_encoding", get_encoding)
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("NEXO_APPROVAL_TOKEN", token)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("free,rate,window,critical", [
    (100, 10, 5, False), (100, 10, 10, True), (100, 10, 15, True),
    (0, 10, 1, True), (100, 0, 30, False), (0, 0, 1, True),
])
def test_risk(free, rate, window, critical):
    data = StorageData(libres_gb=free, crecimiento_gb_dia=rate, intervencion_dias=window)
    assert bool(assess_risk(data)) == critical
    if critical:
        with pytest.raises(ReviewConflict):
            critical_risk({"datos": data, "conflicto": None})


def test_no_implicit_authorization():
    for status in (Status.AWAITING_APPROVAL, Status.REJECTED, Status.DONE):
        with pytest.raises(ValidationError):
            Task(input=DATA, status=status, result="prematuro" if status == Status.DONE else None)


def test_synthesis_rejects_forged_authorization():
    projection = {"agotamiento_dias": 8, "faltante_gb": 30}
    state = {
        "datos": DATA.datos, "conflicto": {"proyeccion_indice": 0, "mitigacion_indice": 1},
        "validaciones": [{"agente": "analista", "estado": "aceptada", "contribucion_indice": 0}],
        "contribuciones": [{"agente": "analista", "resultado": projection}],
        "authorization": {"approved": True},
    }
    assert critical_risk(state) == assess_risk(DATA.datos)
    with pytest.raises(ReviewConflict):
        guard_synthesis(state)
    projection["agotamiento_dias"] = 100
    with pytest.raises(ReviewConflict):
        critical_risk(state)


@pytest.mark.anyio
async def test_disabled(monkeypatch):
    monkeypatch.setenv("NEXO_APPROVAL_TOKEN", "")
    async with api() as (_, client):
        assert (await client.post(f"/tasks/{uuid4()}/approval", json={"approved": True})).status_code == 503


@asynccontextmanager
async def consumer(config, runtime):
    limits = WorkerSettings(_env_file=None, timeout=8, reconcile_interval=0.2)
    worker = asyncio.create_task(serve(config, limits, runtime))
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


@pytest.mark.anyio
async def test_real_flow_restart_and_races(compose, auth, caplog):
    config = settings(compose)
    async with api(config, DefaultQueue.ARQ) as (_, client), independent_worker(config) as (_, release, _):
        release.set()
        ids = [(await client.post("/tasks", json=PAYLOAD)).json()["job_id"] for _ in range(4)]
        for key in ids:
            body = await wait_status(client, key, "AWAITING_APPROVAL")
            assert body["result"] is None and body["approval"]["agotamiento_dias"] == 8
            assert not {"checkpoint_id", "interrupt_id", "thread_id"} & body.keys()

    before = compose("ps", "-q", "redis")
    compose("up", "-d", "--wait", "--force-recreate", "redis")
    assert before and compose("ps", "-q", "redis") != before
    config = settings(compose)
    async with api(config, DefaultQueue.ARQ) as (app, client), open_runtime(config) as runtime:
        repo = app.state.tasks.repository

        async def decide(key, approved, headers=auth):
            return await client.post(f"/tasks/{key}/approval", headers=headers, json={"approved": approved})

        for key in ids:
            task = await repo.get(UUID(key))
            assert task.status == Status.AWAITING_APPROVAL and task.decision is None
            assert await read_review(runtime.saver, task) == task.review
            snapshot = await runtime.graph.aget_state(thread_config(task.thread_id))
            assert snapshot.next == ("revision",) and snapshot.interrupts
            assert not any(isinstance(m, AIMessage) for m in snapshot.values["messages"])
        a, b, c, d = ids
        assert (await decide(a, True, {})).status_code == 401
        assert (await decide(a, True, {"Authorization": "Bearer invalid"})).status_code == 401
        assert (await decide(uuid4(), True)).status_code == 404
        assert (await decide(a, "true")).status_code == 422
        assert (await decide(a, True)).status_code == 202
        assert (await decide(b, False)).status_code == 200
        for key in (a, b):
            for value in (True, False):
                assert (await decide(key, value)).status_code == 409
        for key, values in ((c, [True, False]), (d, [True, True])):
            replies = await asyncio.gather(*(decide(key, value) for value in values))
            assert sorted(r.status_code for r in replies) in ([200, 409], [202, 409])
        approved = await repo.get(UUID(a))
        for field in ("job_id", "thread_id", "checkpoint_id", "interrupt_id"):
            bad = approved.decision.model_copy(update={field: uuid4() if field in ("job_id", "thread_id") else "other"})
            with pytest.raises(ValidationError):
                Task.model_validate(approved.model_copy(update={"decision": bad}))
        for key, pause in [(a, None), (a, "other"), (str(uuid4()), "other")]:
            await process_task({"repository": repo}, key, pause)
        assert await repo.get(UUID(a)) == approved
        async with consumer(config, runtime):
            for key in ids:
                record = await repo.get(UUID(key))
                expected = "DONE" if record.decision.approved else "REJECTED"
                body = await wait_status(client, key, expected)
                assert bool(body["result"]) == record.decision.approved
                assert auth["Authorization"].split()[1] not in str(body) + caplog.text
                cfg = thread_config(record.thread_id)
                async with asyncio.timeout(8):
                    while (snapshot := await runtime.graph.aget_state(cfg)).next:
                        await asyncio.sleep(0.1)
                assert not snapshot.interrupts
                assert sum(isinstance(m, AIMessage) for m in snapshot.values["messages"]) == int(record.decision.approved)
                assert (await repo.get(record.job_id)).thread_id == record.thread_id


def crash_resume(config, task):
    async def child():
        async with open_runtime(config) as runtime:
            invoke = runtime.graph.ainvoke

            async def stop_after_review(*args, **kwargs):
                await invoke(*args, **kwargs, interrupt_after=["revision"])
                os._exit(71)  # caída antes de síntesis, sin cierre del pool

            runtime.graph.ainvoke = stop_after_review
            await runtime(task)

    asyncio.run(child())


@pytest.mark.anyio
async def test_recover_boundaries(compose, auth, monkeypatch):
    entries = []

    def observe(state):
        entries.append(state["job_id"])
        guard_synthesis(state)

    monkeypatch.setattr("nexo_api.graph.guard_synthesis", observe)
    config = settings(compose)
    async with api(config) as (app, client), open_runtime(config) as runtime:
        repo = app.state.tasks.repository
        ctx = dict(repository=repo, execute=runtime, settings=WorkerSettings(_env_file=None, timeout=3))
        tasks = []
        for _ in range(3):
            new = await repo.create(DATA)
            running = await repo.transition(new.job_id, Status.RUNNING, expected_version=0)
            await runtime(running)  # pausa durable, aún sin publicar en TaskRepository
            tasks.append(running)
        assert entries == []
        await asyncio.sleep(13.1)
        await reconcile(ctx)
        for task in tasks:
            assert (await repo.get(task.job_id)).status == Status.AWAITING_APPROVAL
            # Sin cola. La decisión debe quedar comprometida antes del 503.
            reply = await client.post(f"/tasks/{task.job_id}/approval", headers=auth, json={"approved": True})
            assert reply.status_code == 503
            pending = await repo.get(task.job_id)
            assert pending.status == Status.PENDING and pending.decision.approved
        first, second, third = tasks
        resumed = await repo.transition(second.job_id, Status.RUNNING, expected_version=4)
        proc = multiprocessing.get_context("spawn").Process(target=crash_resume, args=(config, resumed))
        proc.start()
        await asyncio.to_thread(proc.join, 60)
        if proc.is_alive():
            proc.kill()
            proc.join()
        assert proc.exitcode == 71
        snapshot = await runtime.graph.aget_state(thread_config(second.thread_id))
        assert snapshot.next == ("sintesis",) and len(snapshot.values["messages"]) == 1
        last = await repo.transition(third.job_id, Status.RUNNING, expected_version=4)
        result = await runtime(last)  # caída antes de guardar DONE
        assert entries == [str(last.job_id)]
        cfg = thread_config(last.thread_id)
        completed_id = (await runtime.saver.aget_tuple(cfg)).checkpoint["id"]

    async with api(config, DefaultQueue.ARQ) as (app, client), open_runtime(config) as runtime:
        async with consumer(config, runtime):
            for task in (first, second, third):
                body = await wait_status(client, task.job_id, "DONE")
                assert body["result"]
                final = await app.state.tasks.repository.get(task.job_id)
                assert final.thread_id == task.thread_id and final.decision.approved
                snapshot = await runtime.graph.aget_state(thread_config(task.thread_id))
                assert len(snapshot.values["messages"]) == 2 and not snapshot.next
            assert body["result"] == result
            assert (await runtime.saver.aget_tuple(cfg)).checkpoint["id"] == completed_id
