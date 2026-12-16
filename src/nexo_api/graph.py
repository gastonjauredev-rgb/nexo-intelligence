"""Persistencia del grafo PE7. El registro público de tareas tiene otro ciclo de vida."""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from langgraph.checkpoint.base import CheckpointTuple
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from pydantic import ValidationError
from redis.asyncio import Redis

from nexo_research.graph import build_graph
from nexo_research.state import StorageData

from .core.config import RedisSettings
from .hitl import guard_synthesis, review_node


class InvalidCheckpoint(ValueError):
    pass


def thread_config(thread_id: UUID) -> dict:
    return {"configurable": {"thread_id": str(thread_id)}}


def _channel(name, value, *, reading):
    # El primer checkpoint contiene la entrada completa en __start__.
    if name == "__start__" and isinstance(value, dict) and "datos" in value:
        return {**value, "datos": _channel("datos", value["datos"], reading=reading)}
    if name != "datos" or value is None:
        return value
    if isinstance(value, StorageData):
        value = value.model_dump(mode="python")
    if not isinstance(value, dict) or value.keys() != StorageData.model_fields.keys():
        raise InvalidCheckpoint("Estructura de datos de almacenamiento inválida.")
    try:
        data = StorageData.model_validate(value, strict=True)
    except ValidationError:
        raise InvalidCheckpoint("Valores de almacenamiento inválidos.") from None
    return data if reading else data.model_dump(mode="json")


def _checkpoint(checkpoint, *, reading):
    channels = {k: _channel(k, v, reading=reading) for k, v in checkpoint["channel_values"].items()}
    return {**checkpoint, "channel_values": channels}


def _restore(item: CheckpointTuple) -> CheckpointTuple:
    writes = item.pending_writes
    if writes is not None:
        writes = [(task, name, _channel(name, value, reading=True)) for task, name, value in writes]
    return item._replace(checkpoint=_checkpoint(item.checkpoint, reading=True), pending_writes=writes)


class ResearchSaver(AsyncRedisSaver):
    """Adaptar solo el canal de dominio, preservando mensajes y metadatos de LangGraph."""

    async def aput(self, config, checkpoint, metadata, new_versions, stream_mode="values"):
        return await super().aput(
            config, _checkpoint(checkpoint, reading=False), metadata, new_versions, stream_mode,
        )

    async def aput_writes(self, config, writes, task_id, task_path=""):
        encoded = [(name, _channel(name, value, reading=False)) for name, value in writes]
        await super().aput_writes(config, encoded, task_id, task_path)

    async def aget_tuple(self, config):
        item = await super().aget_tuple(config)
        return _restore(item) if item is not None else None

    async def alist(self, config, **kwargs):
        async for item in super().alist(config, **kwargs):
            yield _restore(item)


@asynccontextmanager
async def open_saver(settings: RedisSettings) -> AsyncIterator[ResearchSaver]:
    # Pool binario dedicado. El contexto exterior lo cierra incluso si falla asetup.
    async with Redis(
        host=settings.host, port=settings.port, socket_timeout=settings.timeout,
        socket_connect_timeout=settings.timeout, decode_responses=False,
    ) as client:
        await client.ping()
        # __aenter__ llama a asetup() con overwrite=False para ambos índices.
        async with ResearchSaver(redis_client=client) as saver:
            yield saver


def build_persistent_graph(search, corpus, select, saver: ResearchSaver):
    return build_graph(
        search, corpus, select, max_delegations=3, checkpointer=saver,
        review_node=review_node, synthesis_guard=guard_synthesis,
    )
