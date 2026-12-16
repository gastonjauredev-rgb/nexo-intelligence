import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import WatchError

from ..core.redis import redis_errors
from ..telemetry import parent
from ..schemas.tasks import TRANSITIONS, Decision, FailureCode, Inference, Review, Status, Task, TaskInput

EXPIRY = "nexo:pe7:expiry"
REJECTED_CLOSURES = "nexo:pe7:rejected_closures"


class TaskConflict(RuntimeError):
    """La versión ya cambió o el identificador está ocupado."""


class InvalidTransition(ValueError):
    pass


class TaskNotFound(LookupError):
    pass


class InvalidRecord(RuntimeError):
    pass


def _key(job_id: UUID) -> str:
    return f"nexo:pe7:task:{job_id}"


def _decode(raw: str | bytes, job_id: UUID) -> Task:
    try:
        task = Task.model_validate_json(raw)
    except ValidationError:
        raise InvalidRecord("Registro de tarea inválido.") from None
    if task.job_id != job_id:
        raise InvalidRecord("Identificador inconsistente.")
    return task


class TaskRepository:
    def __init__(self, client: Redis):
        self.client = client

    async def create(self, data: TaskInput) -> Task:
        task = Task(input=data, external=os.getenv('NEXO_EXTERNAL') == '1', traceparent=parent(), retention_days=os.getenv("NEXO_RETENTION_DAYS") or None)
        with redis_errors():
            if not await self.client.set(_key(task.job_id), task.model_dump_json(), nx=True):
                raise TaskConflict(task.job_id)
        return task

    async def get(self, job_id: UUID) -> Task | None:
        with redis_errors():
            raw = await self.client.get(_key(job_id))
        return None if raw is None else _decode(raw, job_id)

    async def active(self) -> AsyncIterator[Task]:
        """SCAN incremental. El consumidor vuelve a comprobar versión al escribir."""
        with redis_errors():
            async for key in self.client.scan_iter(match="nexo:pe7:task:*", count=100):
                try:
                    task = await self.get(UUID(key.rsplit(":", 1)[1]))
                except (ValueError, InvalidRecord):
                    continue
                if task and task.status in (Status.PENDING, Status.RUNNING):
                    yield task

    async def closures(self) -> AsyncIterator[Task]:
        with redis_errors():
            async for key in self.client.sscan_iter(REJECTED_CLOSURES):
                task = await self.get(UUID(key))
                if task and task.status == Status.REJECTED:
                    yield task

    async def closed(self, job_id: UUID):
        with redis_errors():
            await self.client.srem(REJECTED_CLOSURES, str(job_id))

    async def expired(self, now: datetime) -> AsyncIterator[Task]:
        with redis_errors():
            for key in await self.client.zrangebyscore(EXPIRY, 0, now.timestamp(), start=0, num=100):
                task = await self.get(UUID(key))
                if not task or TRANSITIONS[task.status] or not task.retention_days:
                    continue
                if (now - task.updated_at).total_seconds() < task.retention_days * 86400:
                    continue
                if not await self.client.sismember(REJECTED_CLOSURES, key):
                    yield task

    async def forget(self, task: Task):
        # Los terminales son inmutables. Comparar otra vez antes de retirar el registro.
        if TRANSITIONS[task.status] or not task.retention_days:
            raise TaskConflict(task.job_id)
        key = _key(task.job_id)
        with redis_errors():
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if not raw or _decode(raw, task.job_id) != task:
                        return
                    pipe.multi()
                    pipe.delete(key)
                    pipe.zrem(EXPIRY, str(task.job_id))
                    await pipe.execute()
            except WatchError:
                return

    async def record_usage(self, task: Task, usage: Inference) -> Task:
        if not task.external or task.status != Status.RUNNING or task.usage or task.decision:
            raise TaskConflict(task.job_id)
        key = _key(task.job_id)
        with redis_errors():
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if not raw or _decode(raw, task.job_id) != task:
                        raise TaskConflict(task.job_id)
                    # Mantener el inicio del intento para incluir el tiempo del proveedor.
                    updated = Task.model_validate({**task.model_dump(), "usage": usage,
                                                   "version": task.version + 1})
                    pipe.multi()
                    pipe.set(key, updated.model_dump_json())
                    await pipe.execute()
                    return updated
            except WatchError:
                raise TaskConflict(task.job_id) from None

    async def claim_recovery(self, task: Task) -> Task:
        """Renovar por version el intento huerfano antes de consultar el grafo."""
        if task.status != Status.RUNNING:
            raise TaskConflict(task.job_id)
        key = _key(task.job_id)
        with redis_errors():
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if not raw or _decode(raw, task.job_id) != task:
                        raise TaskConflict(task.job_id)
                    claimed = task.model_copy(update={"version": task.version + 1, "updated_at": datetime.now(UTC)})
                    pipe.multi()
                    pipe.set(key, claimed.model_dump_json())
                    await pipe.execute()
                    return claimed
            except WatchError:
                raise TaskConflict(task.job_id) from None

    async def transition(
        self, job_id: UUID, target: Status, *, expected_version: int,
        result: str | None = None, error: FailureCode | None = None,
        review: Review | None = None, decision: Decision | None = None,
    ) -> Task:
        key = _key(job_id)
        with redis_errors():
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    if raw is None:
                        raise TaskNotFound(job_id)
                    current = _decode(raw, job_id)
                    if current.version != expected_version:
                        raise TaskConflict(job_id)
                    if target not in TRANSITIONS[current.status]:
                        raise InvalidTransition(f"{current.status} -> {target}")
                    if review and (target != Status.AWAITING_APPROVAL or current.review or current.decision):
                        raise TaskConflict(job_id)
                    if decision is not None:
                        expected = Status.PENDING if decision.approved else Status.REJECTED
                        if (current.status != Status.AWAITING_APPROVAL or not current.review
                                or current.decision or target != expected):
                            raise TaskConflict(job_id)
                    elif current.status == Status.AWAITING_APPROVAL and current.review:
                        raise TaskConflict(job_id)
                    now = max(datetime.now(UTC), current.updated_at)
                    field = {Status.RUNNING: "processing_ms", Status.PENDING: "queue_ms",
                             Status.AWAITING_APPROVAL: "human_ms"}[current.status]
                    elapsed = (now - current.updated_at).total_seconds() * 1000
                    updated = Task.model_validate({
                        **current.model_dump(),
                        "review": review or current.review,
                        "decision": decision or current.decision,
                        "status": target,
                        "version": current.version + 1,
                        "updated_at": now, field: getattr(current, field) + elapsed,
                        "result": result,
                        "error": error,
                    })
                    pipe.multi()
                    pipe.set(key, updated.model_dump_json())
                    if updated.retention_days and not TRANSITIONS[target]:
                        due = updated.updated_at.timestamp() + updated.retention_days * 86400
                        pipe.zadd(EXPIRY, {str(job_id): due})
                    if decision and not decision.approved:
                        pipe.sadd(REJECTED_CLOSURES, str(job_id))
                    await pipe.execute()
                    return updated
            except WatchError:
                # No repetir una decisión tomada sobre una versión obsoleta.
                raise TaskConflict(job_id) from None
