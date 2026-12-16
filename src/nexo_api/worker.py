"""Consumidor independiente. Iniciar con python -m nexo_api.worker."""
import asyncio
import json
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from uuid import UUID

from arq.worker import Worker
from opentelemetry.trace import StatusCode
from redis.exceptions import RedisError

from .core.config import RedisSettings, WorkerSettings
from .core.redis import RedisUnavailable, open_redis
from .schemas.tasks import FailureCode, Review, Status
from .services.arq_queue import QUEUE, ArqQueue, open_arq, serialize
from .services.queue import QueueUnavailable
from .services.repository import TaskConflict, TaskRepository
from .services.runtime import open_runtime
from .telemetry import session_id, span, tracer
from .services.inference import infer

log = logging.getLogger(__name__)
FINALIZATION_MARGIN = 10


async def process_task(ctx, job_id: str, interrupt_id: str | None = None) -> None:
    repo = ctx["repository"]
    try:
        key = UUID(job_id)
    except (ValueError, TypeError, AttributeError):
        return
    task = await repo.get(key)
    if task is None or task.status != Status.PENDING:
        return
    expected = task.review.interrupt_id if task.decision and task.decision.approved else None
    if interrupt_id != expected:
        return
    try:
        running = await repo.transition(task.job_id, Status.RUNNING, expected_version=task.version)
    except TaskConflict:
        return  # Otro consumidor ya obtuvo esta versión.

    await run_attempt(ctx, running)


async def run_attempt(ctx, running, *, recovering=False):
    action = "recover" if recovering else "resume" if running.decision else "initial"
    with span("ARQ." + action, running) as current:
        try:
            await _execute(ctx, running, recovering)
        except RedisUnavailable:
            return
        record = await ctx["repository"].get(running.job_id)
        if record:
            current.set_attribute("nexo.status", record.status.value)
            current.set_attribute("nexo.queue_ms", running.queue_ms)
            current.set_attribute("nexo.processing_ms", record.processing_ms)
            current.set_attribute("nexo.human_ms", running.human_ms)
            if record.usage or not record.external:
                current.set_attribute("nexo.input_tokens", record.usage.input_tokens if record.usage else 0)
                current.set_attribute("nexo.output_tokens", record.usage.output_tokens if record.usage else 0)
                current.set_attribute("nexo.estimated_usd", record.usage.usd if record.usage else 0.0)
            if record.error:
                current.set_status(StatusCode.ERROR)
                current.set_attribute("error.type", record.error.value)
            if record.status == Status.AWAITING_APPROVAL:
                with span("HITL.interrupt") as pause:
                    pause.set_attribute("session.id", session_id(running.job_id))


async def _execute(ctx, running, recovering):
    repo = ctx["repository"]

    async def fail(code):
        with suppress(TaskConflict):
            await repo.transition(
                running.job_id, Status.FAILED, expected_version=running.version, error=code,
            )

    try:
        async with asyncio.timeout(ctx["settings"].timeout):
            execute = ctx["execute"]
            if running.external and not running.usage:
                if recovering or running.decision:
                    await fail(FailureCode.PROVIDER)
                    return
                try:
                    usage = await infer(running)
                except Exception:
                    await fail(FailureCode.PROVIDER)
                    return
                running = await repo.record_usage(running, usage)
                if usage.focus == "invalido":
                    await fail(FailureCode.PROVIDER)
                    return
            if recovering:
                result = await execute.recover(running) if hasattr(execute, "recover") else None
            else:
                result = await execute(running)
        if isinstance(result, Review):
            await repo.transition(running.job_id, Status.AWAITING_APPROVAL,
                                  expected_version=running.version, review=result)
        elif result is None:
            await fail(FailureCode.TIMEOUT)
        else:
            await repo.transition(running.job_id, Status.DONE, expected_version=running.version, result=result)
    except asyncio.CancelledError:
        if not hasattr(type(ctx["execute"]), "recover"):
            with suppress(RedisUnavailable):
                await fail(FailureCode.INTERNAL)
        raise
    except TimeoutError:
        await fail(FailureCode.TIMEOUT)
    except (TaskConflict, RedisUnavailable, RedisError):
        # Una escritura puede haber sido confirmada solo por Redis.
        # El barrido resolverá un RUNNING que quede huérfano.
        return
    except Exception:
        await fail(FailureCode.INTERNAL)


async def reconcile(ctx) -> None:
    repo = ctx["repository"]
    deadline = datetime.now(UTC) - timedelta(seconds=ctx["settings"].timeout + FINALIZATION_MARGIN)
    async for task in repo.active():
        try:
            if task.status == Status.PENDING:
                if task.decision:
                    await ctx["queue"].enqueue_resume(task.job_id, task.review.interrupt_id)
                else:
                    await ctx["queue"].enqueue(task.job_id)
            elif task.updated_at < deadline:
                await run_attempt(ctx, await repo.claim_recovery(task), recovering=True)
        except (QueueUnavailable, TaskConflict):
            continue

    if hasattr(ctx["execute"], "close_rejected"):
        async for task in repo.closures():
            try:
                await ctx["execute"].close_rejected(task)
                await repo.closed(task.job_id)
            except Exception:
                log.warning("Cierre pendiente de verificacion.")

    if hasattr(ctx["execute"], "saver"):
        await cleanup(repo, ctx["execute"].saver, datetime.now(UTC))


async def cleanup(repo, saver, now):
    async for task in repo.expired(now):
        try:
            thread = str(task.thread_id)
            cfg = {"configurable": {"thread_id": thread}}
            item = await saver.aget_tuple(cfg)
            if item and item.checkpoint["channel_values"].get("job_id") != str(task.job_id):
                continue
            await saver.adelete_thread(thread)
            if await saver.aget_tuple(cfg) is None:
                await repo.forget(task)
        except Exception:
            log.warning("Limpieza terminal pendiente.")


async def reconcile_loop(ctx):
    while True:
        try:
            await reconcile(ctx)
        except RedisUnavailable:
            log.warning("Persistencia temporalmente indisponible durante la reconciliación.")
        await asyncio.sleep(ctx["settings"].reconcile_interval)


async def serve(redis: RedisSettings, settings: WorkerSettings, execute) -> None:
    async with open_redis(redis) as client, open_arq(redis) as pool:
        ctx = {
            "repository": TaskRepository(client), "queue": ArqQueue(pool),
            "execute": execute, "settings": settings,
        }
        worker = Worker(
            functions=[process_task], redis_pool=pool, queue_name=QUEUE, ctx=ctx,
            job_serializer=serialize, job_deserializer=json.loads, keep_result=0,
            log_results=False, max_jobs=settings.concurrency,
            job_timeout=settings.timeout + FINALIZATION_MARGIN,
            health_check_interval=10, poll_delay=0.2, job_completion_wait=5,
        )
        monitor = asyncio.create_task(reconcile_loop(ctx))
        try:
            await worker.async_run()
        finally:
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor
            await worker.close()


async def main():
    await asyncio.to_thread(tracer)
    redis, settings = RedisSettings(), WorkerSettings()
    while True:
        try:
            async with open_runtime(redis) as execute:
                await serve(redis, settings, execute)
            return
        except (RedisUnavailable, RedisError):
            log.warning("Redis no disponible. Reintentando la conexión.")
            await asyncio.sleep(settings.reconcile_interval)


if __name__ == "__main__":
    with suppress(asyncio.CancelledError, KeyboardInterrupt):
        asyncio.run(main())
