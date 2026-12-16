import asyncio
import hashlib
import json
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

from langchain_core.embeddings import Embeddings
from pinecone import PineconeAsyncio

from nexo_rag.config import DATA_DIRECTORY
from nexo_rag.ingestion import fragmentar_documentos, leer_documentos
from nexo_rag.vectorstore import crear_embeddings

from .config import DIMENSION, EMBEDDING_MODEL, PineconeConfig
from .vectorstore import describe_ready_index

CORPUS = "nexo-technical-knowledge"
BATCH_SIZE = 64
VERIFY_TIMEOUT = 45
POLL_INTERVAL = 2
CATEGORIES = {
    "network": "redes",
    "security": "seguridad",
    "servers": "servidores",
    "storage": "almacenamiento",
}

Metadata = dict[str, str | int]


class IngestionError(ValueError):
    pass


@dataclass(frozen=True)
class IngestionResult:
    documents: int
    empty_documents: int
    generated: int
    metadata_updated: int
    unchanged: int
    removed: int
    stored: int
    namespace_total: int


def prepare_corpus(directory=DATA_DIRECTORY) -> tuple[int, int, dict[str, Metadata]]:
    documents, empty = leer_documentos(directory)
    records = {}
    for fragment in fragmentar_documentos(documents):
        metadata = fragment.metadata
        origin = metadata["origen"]
        stem = Path(origin).stem.lower()
        record = {
            **metadata,
            "documento_id": hashlib.sha256(origin.encode("utf-8")).hexdigest(),
            "pagina": 0,
            "categoria": CATEGORIES.get(stem, stem),
            "text": fragment.page_content,
            "corpus": CORPUS,
            "embedding_model": EMBEDDING_MODEL,
        }
        if len(json.dumps(record, ensure_ascii=False).encode("utf-8")) > 40 * 1024:
            raise IngestionError("Un fragmento supera el límite de metadatos de Pinecone.")
        if fragment.id is None or fragment.id in records:
            raise IngestionError("El corpus contiene un ID de fragmento ausente o repetido.")
        records[fragment.id] = record
    return len(documents), empty, records


async def _fetch(index, namespace, ids):
    vectors = {}
    for batch in batched(sorted(ids), BATCH_SIZE):
        response = await index.fetch(ids=list(batch), namespace=namespace)
        vectors.update(response.vectors)
    return vectors


async def _list_ids(index, namespace):
    return {identifier async for page in index.list(namespace=namespace) for identifier in page}


def _has_metadata(vector, expected):
    return all((vector.metadata or {}).get(key) == value for key, value in expected.items())


def _owns(vector):
    return _has_metadata(vector, {"corpus": CORPUS})


def _matches(vector, metadata):
    return (
        vector is not None
        and vector.id == metadata["id"]
        and len(vector.values) == DIMENSION
        and _has_metadata(vector, metadata)
    )


async def _wait_for_records(index, namespace, records, removed, *, check_listing=False):
    try:
        async with asyncio.timeout(VERIFY_TIMEOUT):
            while True:
                vectors = await _fetch(index, namespace, records.keys() | removed)
                verified = not (vectors.keys() & removed) and all(
                    _matches(vectors.get(identifier), metadata)
                    for identifier, metadata in records.items()
                )
                if verified:
                    if not check_listing:
                        return None
                    visible = await _list_ids(index, namespace)
                    if records.keys() <= visible and not (visible & removed):
                        return len(visible)
                await asyncio.sleep(POLL_INTERVAL)
    except TimeoutError:
        raise IngestionError(
            "Pinecone no confirmó los registros dentro del plazo. Volvé a ejecutar la ingesta."
        ) from None


async def _sync(index, namespace, records, embeddings):
    listed = await _list_ids(index, namespace)
    existing = await _fetch(index, namespace, listed | records.keys())
    managed = {identifier for identifier, vector in existing.items() if _owns(vector)}
    if records.keys() & (existing.keys() - managed):
        raise IngestionError("Un ID del corpus coincide con un registro ajeno. Ingesta cancelada.")

    generate = []
    updates = {}
    unchanged = 0
    for identifier, metadata in records.items():
        vector = existing.get(identifier)
        if vector is None or not _has_metadata(vector, {"embedding_model": EMBEDDING_MODEL}):
            generate.append(identifier)
        elif _matches(vector, metadata):
            unchanged += 1
        elif len(vector.values) != DIMENSION or not _has_metadata(vector, {"text": metadata["text"]}):
            generate.append(identifier)
        else:
            updates[identifier] = vector.values

    pending = dict(updates)
    if generate:
        model = embeddings if embeddings is not None else await asyncio.to_thread(crear_embeddings)
        for batch in batched(generate, BATCH_SIZE):
            values = await model.aembed_documents([records[identifier]["text"] for identifier in batch])
            if len(values) != len(batch) or any(len(vector) != DIMENSION for vector in values):
                raise IngestionError(f"OpenAI devolvió embeddings incompatibles con la dimensión {DIMENSION}.")
            pending.update(zip(batch, values))

    for batch in batched(pending, BATCH_SIZE):
        response = await index.upsert(
            vectors=[
                {"id": identifier, "values": pending[identifier], "metadata": records[identifier]}
                for identifier in batch
            ],
            namespace=namespace,
        )
        if response.upserted_count != len(batch):
            raise IngestionError("Pinecone no confirmó la escritura del lote completo.")

    obsolete = managed - records.keys()
    if obsolete:
        await _wait_for_records(index, namespace, records, set())
        for batch in batched(sorted(obsolete), BATCH_SIZE):
            await index.delete(ids=list(batch), namespace=namespace)

    total = await _wait_for_records(index, namespace, records, obsolete, check_listing=True)
    return len(generate), len(updates), unchanged, len(obsolete), total


async def ingest_documents(
    config: PineconeConfig, directory=DATA_DIRECTORY, *, embeddings: Embeddings | None = None
) -> IngestionResult:
    documents, empty, records = await asyncio.to_thread(prepare_corpus, directory)
    async with PineconeAsyncio(api_key=config.api_key) as client:
        description = await describe_ready_index(client, config.index_name)
        async with client.IndexAsyncio(host=description.host) as index:
            generated, updated, unchanged, removed, total = await _sync(
                index, config.namespace, records, embeddings
            )
    return IngestionResult(documents, empty, generated, updated, unchanged, removed, len(records), total)
