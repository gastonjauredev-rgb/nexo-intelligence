import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from langchain_classic.retrievers import EnsembleRetriever
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from langchain_core.runnables import RunnableConfig
from langchain_pinecone import PineconeVectorStore
from pinecone import PineconeAsyncio

from nexo_rag.chain import crear_cadena
from nexo_rag.config import DATA_DIRECTORY
from nexo_rag.retriever import validar_consulta
from nexo_rag.schemas import RAGResponse
from nexo_rag.vectorstore import crear_embeddings

from .config import PineconeConfig
from .ingestion import prepare_corpus
from .retriever import HYBRID_TAG, TOP_K, create_lexical_retriever, create_semantic_retriever
from .vectorstore import describe_ready_index


class RAGSystem:
    def __init__(self, semantic: BaseRetriever, lexical: BaseRetriever, *, model=None):
        self.ensemble = EnsembleRetriever(
            retrievers=[semantic, lexical],
            weights=[0.5, 0.5],
            id_key="id",
            tags=[HYBRID_TAG],
        )
        self._chain = crear_cadena(recuperar=self.retrieve, modelo=model)

    @classmethod
    @asynccontextmanager
    async def open(
        cls, config: PineconeConfig, directory: Path = DATA_DIRECTORY, *, supervised_retries: bool = False,
    ) -> AsyncIterator["RAGSystem"]:
        _, _, records = await asyncio.to_thread(prepare_corpus, directory)
        lexical = await asyncio.to_thread(create_lexical_retriever, records)
        client = PineconeAsyncio(api_key=config.api_key)
        if supervised_retries:
            from aiohttp_retry import ExponentialRetry

            client._openapi_config.retries = ExponentialRetry(attempts=1)
        async with client:
            description = await describe_ready_index(client, config.index_name)
            embeddings = await asyncio.to_thread(crear_embeddings, **({"max_retries": 0} if supervised_retries else {}))
            async with PineconeVectorStore(
                index=client.IndexAsyncio(host=description.host),
                embedding=embeddings,
                namespace=config.namespace,
            ) as store:
                yield cls(create_semantic_retriever(store, config), lexical)

    async def retrieve(self, query: str, *, config: RunnableConfig | None = None) -> list[Document]:
        documents = await self.ensemble.ainvoke(validar_consulta(query), config=config)
        return documents[:TOP_K]

    async def respond(self, query: str, *, config: RunnableConfig | None = None) -> RAGResponse:
        return await self._chain.ainvoke(validar_consulta(query), config=config)
