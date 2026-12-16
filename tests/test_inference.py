import asyncio
import secrets
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import ValidationError

from nexo_api.core.config import WorkerSettings
from nexo_api.schemas.tasks import Inference, Status
from nexo_api.worker import process_task
from tests.test_api_tasks import ProbeQueue, api
from tests.test_task_persistence import SAFE, compose, settings


def test_metering_and_invalid_usage():
    args = dict(model="gpt-4o-mini", input_tokens=100, output_tokens=10, focus="plazo")
    assert Inference(**args, cached_tokens=40).usd == pytest.approx(0.000018)
    with pytest.raises(ValidationError):
        Inference(**args, cached_tokens=101)


def test_openapi_and_auth(monkeypatch):
    token = secrets.token_urlsafe()
    monkeypatch.setenv("NEXO_EXTERNAL", "1")
    monkeypatch.setenv("NEXO_INFERENCE_TOKEN", token)

    async def run():
        async with api(queue=ProbeQueue()) as (_, client):
            paths = (await client.get("/openapi.json")).json()["paths"]
            for action in ("approval", "approve"):
                assert paths["/tasks/{id}/"+action]["post"]["security"] == [{"HTTPBearer": []}]
            assert (await client.post("/tasks", json=SAFE.model_dump())).status_code == 401
            response = await client.post("/tasks", headers={"X-Inference-Token": token},
                                         json={**SAFE.model_dump(), "tema": token})
            assert response.status_code == 422 and token not in response.text

    asyncio.run(run())


def test_provider_failure_is_terminal(compose, monkeypatch):
    token = secrets.token_urlsafe()
    monkeypatch.setenv("NEXO_EXTERNAL", "1")
    monkeypatch.setenv("NEXO_INFERENCE_TOKEN", token)
    provider = AsyncMock(side_effect=RuntimeError(token))
    monkeypatch.setattr("nexo_api.worker.infer", provider)

    async def run():
        async with api(settings(compose), ProbeQueue()) as (app, client):
            response = await client.post("/tasks", headers={"X-Inference-Token": token}, json=SAFE.model_dump())
            job = response.json()["job_id"]
            repo = app.state.tasks.repository
            ctx = dict(repository=repo, execute=AsyncMock(), settings=WorkerSettings(_env_file=None))
            await process_task(ctx, job)
            await process_task(ctx, job)
            assert (await repo.get(UUID(job))).status == Status.FAILED
            provider.assert_awaited_once()
            ctx["execute"].assert_not_awaited()
            body = await client.get("/tasks/"+job)
            assert body.json()["error"] == "provider" and token not in body.text
            metrics = await client.post("/tasks/metrics", json=[job])
            assert metrics.json()[0]["estimated_usd"] is None

    asyncio.run(run())
