import asyncio
import socket
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest

from nexo_api.core.config import RedisSettings
from nexo_api.main import DefaultQueue, create_app
from nexo_api.schemas.tasks import Status
from nexo_api.services.repository import TaskRepository
from tests.test_task_persistence import compose, settings, review_fields

pytestmark = pytest.mark.anyio
DATA = {"libres_gb": 120, "crecimiento_gb_dia": 15, "intervencion_dias": 10}
PAYLOAD = {"tema": "Evaluar espacio libre", "datos": DATA}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class ProbeQueue:
    """Adaptador exclusivo de pruebas. No ejecuta trabajos."""

    def __init__(self, count=1):
        self.ids = []
        self.count = count
        self.all_arrived = asyncio.Event()
        self.release = asyncio.Event()
        if count == 1:
            self.release.set()

    async def enqueue(self, job_id):
        self.ids.append(job_id)
        if len(self.ids) == self.count:
            self.all_arrived.set()
        await asyncio.wait_for(self.release.wait(), timeout=5)
        return True


@asynccontextmanager
async def api(config=None, queue=None):
    app = create_app(settings=config or RedisSettings(_env_file=None), queue=queue)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client


async def test_lifespan_health_docs_and_shutdown():
    with patch("nexo_api.core.redis.Redis", return_value=AsyncMock()) as redis:
        async with api() as (app, client):
            assert (await client.get("/health")).json() == {"status": "ok"}
            assert app.state.redis is redis.return_value
            redis.return_value.ping.assert_not_awaited()
            docs = await client.get("/docs")
            assert docs.status_code == 200 and "SwaggerUIBundle" in docs.text
            schema = (await client.get("/openapi.json")).json()
            assert set(schema["paths"]) == {"/health", "/ready", "/tasks", "/tasks/{id}", "/tasks/{id}/approval", "/tasks/{id}/approve", "/tasks/metrics"}
            assert set(schema["paths"]["/tasks"]["post"]["responses"]) == {"202", "401", "422", "500", "503"}
            assert set(schema["paths"]["/tasks/{id}"]["get"]["responses"]) == {"200", "404", "422", "500", "503"}
        redis.return_value.aclose.assert_awaited_once_with(close_connection_pool=True)
        assert not hasattr(app.state, "tasks")


async def test_redis_down_keeps_health_alive():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = RedisSettings(_env_file=None, host="127.0.0.1", port=sock.getsockname()[1], timeout=1)
        queue = ProbeQueue()
        async with api(config, queue) as (_, client):
            for response in (
                await client.get("/ready"), await client.get(f"/tasks/{uuid4()}"),
                await client.post("/tasks", json=PAYLOAD),
            ):
                assert response.status_code == 503
                assert response.json() == {"detail": "Persistencia no disponible."}
            assert not queue.ids
            assert (await client.get("/health")).status_code == 200


@pytest.mark.parametrize("payload", [
    {}, {**PAYLOAD, "tema": " "}, {**PAYLOAD, "tema": "password=private"},
    {**PAYLOAD, "status": "DONE"}, {**PAYLOAD, "datos": {**DATA, "libres_gb": -1}},
    {**PAYLOAD, "datos": {**DATA, "intervencion_dias": True}},
    {**PAYLOAD, "datos": {**DATA, "token": "private"}},
])
async def test_invalid_request(payload):
    queue = ProbeQueue()
    async with api(queue=queue) as (_, client):
        response = await client.post("/tasks", json=payload)
        assert response.status_code == 422
        assert response.json() == {"detail": "Solicitud inválida."}
        assert not queue.ids


async def test_invalid_id_and_unexpected_error():
    async with api() as (app, client):
        app.state.tasks.get = AsyncMock(side_effect=RuntimeError("password=private"))
        invalid = await client.get("/tasks/private")
        assert invalid.status_code == 422 and "private" not in invalid.text
        error = await client.get(f"/tasks/{uuid4()}")
        assert error.status_code == 500 and error.json() == {"detail": "Error interno."}


async def test_no_production_queue():
    async with api() as (app, client):
        with patch.object(app.state.tasks.repository, "create") as create:
            response = await client.post("/tasks", json=PAYLOAD)
            assert response.status_code == 503
            assert response.json() == {"detail": "Cola no disponible."}
            create.assert_not_called()


async def test_redis_ready_and_not_found(compose):
    async with api(settings(compose), DefaultQueue.ARQ) as (_, client):
        ready = await client.get("/ready")
        assert ready.status_code == 200 and ready.json() == {"status": "ready"}
        response = await client.get(f"/tasks/{uuid4()}")
        assert response.status_code == 404


@pytest.mark.parametrize("ack", [False, None, RuntimeError("token=private")])
async def test_enqueue_failure(compose, ack):
    queue = ProbeQueue()
    queue.enqueue = AsyncMock(side_effect=ack if isinstance(ack, Exception) else None, return_value=ack)
    async with api(settings(compose), queue) as (_, client):
        response = await client.post("/tasks", json=PAYLOAD)
        assert response.status_code == 503 and response.json() == {"detail": "Cola no disponible."}
        job_id = queue.enqueue.await_args.args[0]
        failed = (await client.get(f"/tasks/{job_id}")).json()
        assert failed["status"] == "FAILED" and failed["error"] == "internal"


async def test_five_concurrent_requests_and_isolation(compose):
    queue = ProbeQueue(count=5)
    async with api(settings(compose), queue) as (app, client):
        with patch("langgraph.graph.state.CompiledStateGraph.ainvoke", new_callable=AsyncMock) as invoke:
            requests = [asyncio.create_task(client.post(
                "/tasks", json={**PAYLOAD, "datos": {**DATA, "intervencion_dias": 5}, "tema": f"Volumen {i}"},
            )) for i in range(5)]
            try:
                await asyncio.wait_for(queue.all_arrived.wait(), timeout=3)
                assert not any(r.done() for r in requests)
                assert (await client.get("/health")).status_code == 200
            finally:
                queue.release.set()
                responses = await asyncio.gather(*requests)
            invoke.assert_not_awaited()
        assert len(set(queue.ids)) == 5
        repo = TaskRepository(app.state.redis)
        for i, response in enumerate(responses):
            assert response.status_code == 202
            job_id = UUID(response.json()["job_id"])
            assert response.json() == {"job_id": str(job_id), "status": "PENDING"}
            assert job_id in queue.ids
            record = await repo.get(job_id)
            assert record.input.tema == f"Volumen {i}"
            path = f"/tasks/{job_id}"
            pending = await client.get(path)
            assert pending.status_code == 200 and pending.json()["status"] == "PENDING"
            assert set(pending.json()) == {"job_id", "status", "created_at", "updated_at", "result", "error"}
            await repo.transition(job_id, Status.RUNNING, expected_version=0)
            assert (await client.get(path)).json()["status"] == "RUNNING"
            await repo.transition(job_id, Status.DONE, expected_version=1, result=f"Resultado {i}")
        for i, response in enumerate(responses):
            body = (await client.get("/tasks/" + response.json()["job_id"])).json()
            assert body["status"] == "DONE" and body["result"] == f"Resultado {i}"
            assert body["error"] is None


async def test_public_waiting_and_rejected(compose):
    async with api(settings(compose), ProbeQueue()) as (app, client):
        job_id = UUID((await client.post("/tasks", json=PAYLOAD)).json()["job_id"])
        repo = TaskRepository(app.state.redis)
        for version, status in enumerate((Status.RUNNING, Status.AWAITING_APPROVAL, Status.REJECTED)):
            await repo.transition(job_id, status, expected_version=version, **review_fields(await repo.get(job_id), status))
            assert (await client.get(f"/tasks/{job_id}")).json()["status"] == status
