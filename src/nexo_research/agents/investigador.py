from collections.abc import Awaitable, Callable, Mapping

import re

from langchain_core.documents import Document

from nexo_agent.tools import Search, build_tools
from nexo_cloud_rag.ingestion import Metadata
from nexo_cloud_rag.retriever import normalize_terms

from ..errors import MalformedOutput
from ..state import Source

SelectSource = Callable[[str, str | None, list[Source]], Awaitable[int | None]]


def supports_mitigation(source: Source) -> bool:
    words = " ".join(normalize_terms(source["cita"]))
    return "libera espacio con acciones aprobadas" in words and "ampliar la capacidad" in words


def requests_exact_reserve(topic: str) -> bool:
    terms = set(normalize_terms(topic))
    return (
        bool(terms & {"gb", "gigabyte", "gigabytes"})
        and bool(terms & {"reserva", "margen", "espacio", "capacidad", "umbral"})
        and bool(terms & {"minima", "minimo"})
        and bool(terms & {
            "cuanto", "cuanta", "cuantos", "cuantas", "cual", "cifra", "valor", "umbral",
            "exacta", "exacto", "explicito", "explicita", "exige", "establece", "documenta",
        })
    )


def supports_exact_reserve(source: Source) -> bool:
    for sentence in re.split(r"(?<!\d)[.!?;]|[.!?;](?!\d)", source["cita"]):
        words = " ".join(normalize_terms(sentence))
        if re.search(
            r"\b(?:reserva minima|margen minimo|espacio libre minimo|capacidad libre minima|umbral minimo) "
            r"(?:(?:es )?de )?(?:al menos )?\d+(?: \d+)?\s*(?:gb|gigabytes?)\b",
            words,
        ):
            return True
    return False


def build_researcher(search: Search, corpus: Mapping[str, Metadata], select: SelectSource):
    async def validated_search(query: str) -> list[Document]:
        documents = await search(query)
        if documents is None:
            return []
        if not isinstance(documents, list) or any(not isinstance(item, Document) for item in documents):
            raise MalformedOutput()
        return documents

    buscar, consultar = build_tools(validated_search, corpus)

    async def investigate(topic: str, correction: str | None) -> Source | None:
        query = topic.strip()[:600]
        if correction:
            guidance = correction.strip()[:600]
            query = f"{query[:max(0, 599 - len(guidance))].rstrip()} {guidance}".strip()
        matches = await buscar.ainvoke({"consulta": query})
        passages: list[Source] = []
        for match in matches["resultados"]:
            fragment = await consultar.ainvoke({"fragmento_id": match["id"]})
            for paragraph in fragment["texto"].split("\n\n"):
                paragraph = paragraph.strip()
                if paragraph and not paragraph.startswith("#"):
                    passages.append({
                        "id": fragment["id"], "origen": fragment["origen"],
                        "indice": fragment["indice"], "cita": paragraph,
                    })
        if requests_exact_reserve(topic):
            passages = [source for source in passages if supports_exact_reserve(source)]
        if not passages:
            return None
        selected = await select(topic, correction, passages)
        if selected is None:
            return None
        if type(selected) is not int or not 0 <= selected < len(passages):
            raise MalformedOutput()
        return passages[selected]

    return investigate
