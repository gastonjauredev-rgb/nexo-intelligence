from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .config import RedisSettings


class RedisUnavailable(RuntimeError):
    pass


@contextmanager
def redis_errors() -> Iterator[None]:
    try:
        yield
    except RedisError:
        raise RedisUnavailable("Redis no pudo completar la operación.") from None


@asynccontextmanager
async def open_redis(settings: RedisSettings, *, ping_on_open: bool = True) -> AsyncIterator[Redis]:
    client = Redis(
        host=settings.host,
        port=settings.port,
        socket_connect_timeout=settings.timeout,
        socket_timeout=settings.timeout,
        decode_responses=True,
    )
    try:
        if ping_on_open:
            with redis_errors():
                await client.ping()
        yield client
    finally:
        with redis_errors():
            await client.aclose(close_connection_pool=True)
