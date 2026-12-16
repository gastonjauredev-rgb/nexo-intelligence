import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Literal

from langchain_core.documents import Document
from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from nexo_cloud_rag.ingestion import Metadata

Search = Callable[[str], Awaitable[list[Document]]]
Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
FragmentId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PREVIEW_LENGTH = 180
FRAGMENT_LENGTH = 6000
HEADINGS = re.compile(r"^#{1,6}[ \t]+([^\n]+)", re.MULTILINE)


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: FragmentId
    origen: str = Field(min_length=1)
    indice: int = Field(ge=0)


class Match(Reference):
    secciones: list[str] = Field(max_length=8)
    extracto: str = Field(max_length=PREVIEW_LENGTH)


class SearchResult(BaseModel):
    estado: Literal["ok", "sin_resultados"]
    resultados: list[Match] = Field(max_length=5)


class Fragment(Reference):
    estado: Literal["ok", "parcial"]
    texto: str = Field(max_length=FRAGMENT_LENGTH)


def build_tools(search: Search, corpus: Mapping[str, Metadata]) -> list[BaseTool]:
    @tool
    async def buscar_documentacion(consulta: Query) -> dict:
        """Busca documentación técnica por tema o síntoma usando Pinecone y BM25.

        Devuelve referencias, identificadores, títulos de secciones y extractos breves.
        La consulta debe describir el problema o concepto técnico que se quiere localizar.
        Para leer el procedimiento completo, consulta el fragmento por su identificador.
        """
        async with asyncio.timeout(30):
            documents = await search(consulta)
        results = []
        for document in documents[:5]:
            identifier = document.metadata.get("id")
            if identifier in corpus:
                record = corpus[identifier]
                content = str(record["text"])
                results.append({
                    "id": identifier,
                    "origen": record["origen"],
                    "indice": record["indice"],
                    "secciones": [title[:100] for title in HEADINGS.findall(content)[:8]],
                    "extracto": content[:PREVIEW_LENGTH],
                })
        return SearchResult(estado="ok" if results else "sin_resultados", resultados=results).model_dump()

    @tool
    async def consultar_fragmento(fragmento_id: FragmentId) -> dict:
        """Lee el contenido de un fragmento para verificar pasos, comandos o citas.

        Usa el ID hexadecimal de 64 caracteres devuelto por buscar_documentacion.
        Si el fragmento no existe, reformula la búsqueda para obtener otro identificador.
        """
        record = corpus.get(fragmento_id)
        if record is None:
            raise ToolException("Fragmento no encontrado. Busca una referencia vigente.")
        content = str(record["text"])
        return Fragment.model_validate({
            "estado": "parcial" if len(content) > FRAGMENT_LENGTH else "ok",
            "id": fragmento_id,
            "origen": record["origen"],
            "indice": record["indice"],
            "texto": content[:FRAGMENT_LENGTH],
        }).model_dump()

    return [buscar_documentacion, consultar_fragmento]


def describe_tool_error(error: Exception) -> str:
    if isinstance(error, ToolException):
        return str(error)
    return "No se pudo completar la herramienta. Revisa sus argumentos o reformula la consulta."
