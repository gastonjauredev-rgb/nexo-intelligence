import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from arq.connections import ArqRedis
from arq.constants import job_key_prefix
from redis.exceptions import RedisError

from ..core.config import RedisSettings
from .queue import QueueUnavailable, Unconfirmed

QUEUE = "nexo:pe7:queue"


def serialize(job: dict) -> bytes:
    return json.dumps(job).encode()


@asynccontextmanager
async def open_arq(settings: RedisSettings) -> AsyncIterator[ArqRedis]:
    # ARQ necesita bytes. No compartir el pool de texto del repositorio.
    pool = ArqRedis(
        host=settings.host, port=settings.port, socket_timeout=settings.timeout,
        socket_connect_timeout=settings.timeout, default_queue_name=QUEUE,
        job_serializer=serialize, job_deserializer=json.loads,
    )
    try:
        yield pool
    finally:
        await pool.aclose(close_connection_pool=True)


class ArqQueue:
    def __init__(self, pool: ArqRedis):
        self.pool = pool

    async def ready(self) -> None:
        try:
            # Comprueba tipo de cola y permisos de escritura sin insertar trabajos.
            async with self.pool.pipeline() as pipe:
                pipe.zcard(QUEUE)
                pipe.set(f"{QUEUE}:probe", "1", ex=10)
                await pipe.execute()
        except (RedisError, TimeoutError, ConnectionError):
            raise QueueUnavailable() from None

    async def enqueue(self, job_id: UUID) -> bool:
        return await self._submit(job_id, None)

    async def enqueue_resume(self, job_id: UUID, interrupt_id: str) -> bool:
        return await self._submit(job_id, interrupt_id)

    async def _submit(self, job_id: UUID, interrupt_id: str | None) -> bool:
        key = f"{job_id}:resume:{interrupt_id}" if interrupt_id else str(job_id)
        try:
            job = await self.pool.enqueue_job(
                "process_task", str(job_id), interrupt_id, _job_id=key, _queue_name=QUEUE,
            )
            if job is not None:
                return True
        except Exception:
            # El servidor pudo ejecutar EXEC antes del corte de conexión.
            pass
        try:
            async with self.pool.pipeline() as pipe:
                pipe.exists(job_key_prefix + key)
                pipe.zscore(QUEUE, key)
                exists, score = await pipe.execute()
            if exists and score is not None:
                return True
        except (RedisError, TimeoutError, ConnectionError):
            pass
        raise Unconfirmed(job_id)
