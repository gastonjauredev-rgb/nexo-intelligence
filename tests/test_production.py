import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import tiktoken
from tiktoken.registry import get_encoding

from nexo_api.graph import thread_config
from nexo_api.schemas.tasks import Status
from nexo_api.services.runtime import open_runtime
from nexo_api.worker import cleanup, process_task
from nexo_api.core.config import WorkerSettings
from tests.test_api_tasks import api, ProbeQueue
from tests.test_task_persistence import compose, settings, DATA, SAFE
from nexo_api.telemetry import GraphSpans


def test_no_content_callbacks():
    spans = GraphSpans("test")
    spans.on_chain_start({}, {"private": "private"}, name="arbitrary prompt", run_id="x")
    assert not spans.active
    spans.on_tool_start({}, "private", run_id="t")
    assert list(spans.active) == ["t"]
    spans.on_tool_error(ValueError("secret"), run_id="t")
    assert not spans.active


def test_browser_boundaries(monkeypatch):
    import secrets
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("NEXO_APPROVAL_TOKEN", token)

    async def run():
        async with api() as (_, client):
            assert (await client.get("/health", headers={"Host": "untrusted.invalid"})).status_code == 400
            preflight = await client.options("/tasks", headers={
                "Origin": "https://untrusted.invalid", "Access-Control-Request-Method": "POST",
            })
            assert "access-control-allow-origin" not in preflight.headers
            data = SAFE.model_dump()
            data["tema"] = token
            response = await client.post("/tasks", json=data)
            assert response.status_code == 422 and token not in response.text
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-frame-options"] == "DENY"
            assert token not in (await client.get("/openapi.json")).text

    asyncio.run(run())


def test_retention_and_metrics(compose, monkeypatch):
    monkeypatch.setenv("NEXO_RETENTION_DAYS", "7")
    monkeypatch.setattr(tiktoken, "get_encoding", get_encoding)
    config = settings(compose)

    async def run():
        async with api(config, ProbeQueue()) as (app, client), open_runtime(config) as runtime:
            repo = app.state.tasks.repository
            ctx = dict(repository=repo, execute=runtime, settings=WorkerSettings(_env_file=None))
            ids = []
            for data in [SAFE, DATA, SAFE, SAFE]:
                r = await client.post("/tasks", json=data.model_dump())
                ids.append(r.json()["job_id"])
            await asyncio.gather(*(process_task(ctx, key) for key in ids[:2]))
            await repo.transition(UUID(ids[2]), Status.RUNNING, expected_version=0)
            result = await client.post("/tasks/metrics", json=ids)
            rows = result.json()
            assert [r["status"] for r in rows] == ["DONE", "AWAITING_APPROVAL", "RUNNING", "PENDING"]
            assert rows[0]["processing_ms"] > 0 and rows[0]["queue_ms"] > 0
            assert rows[0]["elapsed_ms"] == pytest.approx(rows[0]["processing_ms"] + rows[0]["queue_ms"])
            assert (await client.post("/tasks/metrics", json=ids * 26)).status_code == 422
            assert (await client.get("/tasks")).status_code == 405
            done, waiting = [await repo.get(UUID(key)) for key in ids[:2]]
            await cleanup(repo, runtime.saver, datetime.now(UTC) + timedelta(days=6))
            assert await repo.get(done.job_id) == done
            await cleanup(repo, runtime.saver, datetime.now(UTC) + timedelta(days=8))
            assert await repo.get(done.job_id) is None
            assert await runtime.saver.aget_tuple(thread_config(done.thread_id)) is None
            assert await runtime.saver.aget_tuple(thread_config(waiting.thread_id))
            for key in ids[1:]:
                assert await repo.get(UUID(key))
            assert await repo.get(waiting.job_id) == waiting

    asyncio.run(run())
