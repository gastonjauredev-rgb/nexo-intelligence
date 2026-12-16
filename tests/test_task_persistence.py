import asyncio
import os
import socket
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from nexo_api.core.config import RedisSettings
from nexo_api.core.redis import RedisUnavailable, open_redis
from nexo_api.schemas.tasks import Decision, Review, assess_risk, FailureCode, Status, Task, TaskInput
from nexo_api.services.repository import (
    InvalidTransition, TaskConflict, TaskNotFound, TaskRepository,
)
from nexo_research.state import StorageData


DATA = TaskInput(
    tema="Evaluar espacio libre",
    datos=StorageData(libres_gb=120, crecimiento_gb_dia=15, intervencion_dias=10),
)


SAFE = TaskInput(tema=DATA.tema, datos=DATA.datos.model_copy(update={"intervencion_dias": 5}))


def review_fields(task, target):
    if target == Status.AWAITING_APPROVAL and task.status == Status.RUNNING:
        return dict(review=Review(checkpoint_id="cp", interrupt_id="pause", risk=assess_risk(task.input.datos)))
    if task.status == Status.AWAITING_APPROVAL and target in (Status.PENDING, Status.REJECTED):
        return dict(decision=Decision(job_id=task.job_id, thread_id=task.thread_id, checkpoint_id="cp",
                                      interrupt_id="pause", approved=target == Status.PENDING))
    return {}


def test_settings(monkeypatch):
    monkeypatch.setenv("NEXO_REDIS_PORT", "6382")
    assert RedisSettings(_env_file=None).port == 6382
    with pytest.raises(ValidationError):
        RedisSettings(_env_file=None, port=65536)


def test_task_roundtrip():
    task = Task(input=DATA)
    assert task.created_at == task.updated_at
    assert task.created_at.utcoffset().total_seconds() == 0
    recovered = Task.model_validate_json(task.model_dump_json())
    assert isinstance(recovered.input.datos, StorageData)
    assert recovered == task


@pytest.mark.parametrize("text", [
    "password=sample", "Bearer sample", "redis://u:p@local", "sk-test-example",
    '"api_key": "sample"', "Traceback (most recent call last)", "   ",
])
def test_reject_private_or_empty_text(text):
    with pytest.raises(ValidationError):
        TaskInput(tema=text, datos=DATA.datos)
    with pytest.raises(ValidationError):
        Task(input=DATA, status=Status.DONE, result=text)


@pytest.mark.parametrize("fields", [
    {"status": Status.DONE}, {"status": Status.FAILED},
    {"status": Status.FAILED, "error": RuntimeError("private")},
    {"status": Status.FAILED, "error": "private details"},
    {"result": "prematuro"}, {"error": "timeout"}, {"token": "private"},
])
def test_invalid_payload(fields):
    with pytest.raises(ValidationError):
        Task(input=DATA, **fields)


@pytest.mark.parametrize("fail_ping", [True, False])
def test_client_lifecycle(fail_ping):
    async def check():
        client = AsyncMock()
        if fail_ping:
            client.ping.side_effect = RedisConnectionError("private")
        with patch("nexo_api.core.redis.Redis", return_value=client):
            with pytest.raises(RedisUnavailable if fail_ping else ValueError) as exc:
                async with open_redis(RedisSettings(_env_file=None)):
                    raise ValueError("caller")
            assert "private" not in str(exc.value)
            client.aclose.assert_awaited_once_with(close_connection_pool=True)
    asyncio.run(check())


def test_real_connection_unavailable():
    async def check():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            settings = RedisSettings(
                _env_file=None, host="127.0.0.1", port=sock.getsockname()[1], timeout=1,
            )
            with pytest.raises(RedisUnavailable):
                async with open_redis(settings):
                    pytest.fail("No debe abrir una conexión sin servidor")
    asyncio.run(check())


@pytest.fixture(scope="module")
def compose():
    if os.getenv("NEXO_TEST_REDIS") != "1":
        pytest.skip("Activar NEXO_TEST_REDIS=1 para probar Redis real con Docker Compose")
    root = Path(__file__).resolve().parents[1]
    project = f"nexotest{uuid4().hex}"
    command = ["docker", "compose", "-p", project, "-f", str(root / "docker-compose.yml")]

    def run(*args):
        return subprocess.run(
            [*command, *args], check=True, capture_output=True, text=True, timeout=120,
            env={**os.environ, "NEXO_REDIS_PORT": "0"},
        ).stdout.strip()

    try:
        run("up", "-d", "--wait", "redis")
        yield run
    finally:
        run("down")


def settings(compose):
    address = compose("port", "redis", "6379")
    host, port = address.rsplit(":", 1)
    assert host == "127.0.0.1"
    return RedisSettings(_env_file=None, host=host, port=int(port), timeout=3)


def test_create_and_get(compose):
    config = settings(compose)

    async def check():
        async with open_redis(config) as client:
            repo = TaskRepository(client)
            tasks = await asyncio.gather(*(repo.create(DATA) for _ in range(10)))
            assert len({t.job_id for t in tasks}) == len({t.thread_id for t in tasks}) == 10
            for task in tasks:
                assert task.status == Status.PENDING and task.version == 0
                assert await repo.get(task.job_id) == task
            missing = uuid4()
            assert await repo.get(missing) is None
            with pytest.raises(TaskNotFound):
                await repo.transition(missing, Status.RUNNING, expected_version=0)
    asyncio.run(check())


def test_transition_matrix(compose):
    config = settings(compose)
    allowed = {
        ("PENDING", "RUNNING"), ("PENDING", "FAILED"),
        ("RUNNING", "AWAITING_APPROVAL"), ("RUNNING", "DONE"), ("RUNNING", "FAILED"),
        ("AWAITING_APPROVAL", "PENDING"), ("AWAITING_APPROVAL", "REJECTED"),
    }

    async def check():
        async with open_redis(config) as client:
            repo = TaskRepository(client)
            initial = await repo.create(DATA)

            async def move(task, status, **kwargs):
                new = await repo.transition(
                    task.job_id, status, expected_version=task.version, **review_fields(task, status), **kwargs,
                )
                assert new.thread_id == task.thread_id and new.created_at == task.created_at
                assert new.status == status and new.version == task.version + 1
                assert new.updated_at >= task.updated_at
                return new

            running = await move(initial, Status.RUNNING)
            waiting = await move(running, Status.AWAITING_APPROVAL)
            pending = await move(waiting, Status.PENDING)
            with pytest.raises(TaskConflict):
                await move(initial, Status.RUNNING)
            resumed = await move(pending, Status.RUNNING)
            done = await move(resumed, Status.DONE, result="Revisión completa")
            assert (await repo.get(done.job_id)).result == "Revisión completa"

            for state in Status:
                for dest in Status:
                    normal = state == Status.DONE or (state == Status.RUNNING and dest == Status.DONE)
                    task = await repo.create(SAFE if normal else DATA)
                    if state != Status.PENDING:
                        task = await move(task, Status.RUNNING)
                    if state in (Status.AWAITING_APPROVAL, Status.REJECTED):
                        task = await move(task, Status.AWAITING_APPROVAL)
                    if state == Status.DONE:
                        task = await move(task, state, result="OK")
                    if state == Status.FAILED:
                        task = await move(task, state, error=FailureCode.INTERNAL)
                    if state == Status.REJECTED:
                        task = await move(task, state)
                    options = {}
                    if dest == Status.DONE:
                        options["result"] = "OK"
                    if dest == Status.FAILED:
                        options["error"] = FailureCode.TIMEOUT
                    if (state.value, dest.value) in allowed:
                        task = await move(task, dest, **options)
                    else:
                        with pytest.raises(InvalidTransition):
                            await move(task, dest, **options)
                    assert await repo.get(task.job_id) == task
    asyncio.run(check())


def test_concurrent_writes(compose):
    config = settings(compose)

    async def check():
        async with open_redis(config) as first, open_redis(config) as second:
            repos = [TaskRepository(first), TaskRepository(second)]
            task = await repos[0].create(SAFE)
            await repos[0].transition(task.job_id, Status.RUNNING, expected_version=0)
            results = await asyncio.gather(*(
                repos[i % 2].transition(task.job_id, Status.DONE, expected_version=1, result=str(i))
                for i in range(12)
            ), return_exceptions=True)
            assert sum(isinstance(r, TaskConflict) for r in results) == 11
            winner, = [r for r in results if isinstance(r, Task)]
            assert winner.version == 2 and await repos[1].get(task.job_id) == winner
    asyncio.run(check())


def test_invalid_payload_never_overwrites_redis(compose):
    config = settings(compose)

    async def check():
        async with open_redis(config) as client:
            repo = TaskRepository(client)
            task = await repo.create(DATA)
            running = await repo.transition(task.job_id, Status.RUNNING, expected_version=0)
            with pytest.raises(ValidationError):
                await repo.transition(task.job_id, Status.DONE, expected_version=1, result="passwd=sample")
            with pytest.raises(ValidationError):
                await repo.transition(task.job_id, Status.FAILED, expected_version=1, error=RuntimeError())
            assert await repo.get(task.job_id) == running
    asyncio.run(check())


def test_recreation_and_outage(compose):
    config = settings(compose)

    async def write():
        async with open_redis(config) as client:
            repo = TaskRepository(client)
            task = await repo.create(DATA)
            failed = await repo.transition(
                task.job_id, Status.FAILED, expected_version=0, error=FailureCode.PROVIDER,
            )
            task = await repo.create(SAFE)
            await repo.transition(task.job_id, Status.RUNNING, expected_version=0)
            done = await repo.transition(task.job_id, Status.DONE, expected_version=1, result="45 GB")
            await asyncio.to_thread(compose, "stop", "redis")
            with pytest.raises(RedisUnavailable):
                await repo.get(done.job_id)
            return failed, done

    async def read(new_config, records):
        async with open_redis(new_config) as client:
            repo = TaskRepository(client)
            for task in records:
                assert await repo.get(task.job_id) == task

    before = compose("ps", "-q", "redis")
    records = asyncio.run(write())
    compose("up", "-d", "--wait", "--force-recreate", "redis")
    assert before and compose("ps", "-q", "redis") != before
    asyncio.run(read(settings(compose), records))
