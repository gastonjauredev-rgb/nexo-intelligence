import asyncio

from pinecone import PineconeAsyncio, ServerlessSpec
from pinecone.exceptions import NotFoundException, PineconeApiException
from pinecone.db_control.models.index_model import IndexModel

from .config import CLOUD, DIMENSION, METRIC, REGION, PineconeConfig

READY_TIMEOUT = 120
POLL_INTERVAL = 2


class IncompatibleIndexError(ValueError):
    retryable = False


def _validate_index(index: IndexModel) -> None:
    description = index.to_dict()
    serverless = description["spec"].get("serverless") or {}
    expected = {
        "dimension": (description.get("dimension"), DIMENSION),
        "metric": (description.get("metric"), METRIC),
        "vector_type": (description.get("vector_type"), "dense"),
        "cloud": (serverless.get("cloud"), CLOUD),
        "region": (serverless.get("region"), REGION),
    }
    mismatches = [key for key, (actual, target) in expected.items() if actual != target]
    if mismatches:
        raise IncompatibleIndexError(
            "El índice existente tiene una configuración incompatible en "
            + ", ".join(mismatches)
            + ". Se requiere un índice denso Serverless en AWS us-east-1, "
            "con 1536 dimensiones y métrica cosine."
        )


async def _ensure_index(client: PineconeAsyncio, name: str) -> tuple[IndexModel, bool]:
    created = False
    try:
        index = await client.describe_index(name)
    except NotFoundException:
        try:
            index = await client.create_index(
                name=name,
                dimension=DIMENSION,
                metric=METRIC,
                vector_type="dense",
                spec=ServerlessSpec(cloud=CLOUD, region=REGION),
                timeout=-1,
            )
            created = True
        except PineconeApiException as error:
            if error.status != 409:
                raise
            index = await client.describe_index(name)

    while True:
        _validate_index(index)
        if index.status.ready:
            return index, created
        await asyncio.sleep(POLL_INTERVAL)
        index = await client.describe_index(name)


async def initialize_index(
    config: PineconeConfig, *, timeout: float = READY_TIMEOUT
) -> tuple[IndexModel, bool]:
    async with asyncio.timeout(timeout):
        async with PineconeAsyncio(api_key=config.api_key) as client:
            return await _ensure_index(client, config.index_name)


async def describe_ready_index(client: PineconeAsyncio, name: str) -> IndexModel:
    async with asyncio.timeout(READY_TIMEOUT):
        index = await client.describe_index(name)
        _validate_index(index)
        if not index.status.ready:
            error = IncompatibleIndexError("El índice de Pinecone todavía no está listo.")
            error.retryable = True
            raise error
        return index
