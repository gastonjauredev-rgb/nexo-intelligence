from math import isfinite

from langchain_core.tools import tool
from pydantic import BaseModel, Field, FiniteFloat

from nexo_cloud_rag.retriever import normalize_terms

from ..state import Projection, Source, StorageData, WindowAssessment


class ProjectionResult(BaseModel):
    agotamiento_dias: FiniteFloat | None = Field(ge=0)
    faltante_gb: FiniteFloat = Field(ge=0)


@tool(args_schema=StorageData)
def proyectar_espacio(
    libres_gb: float, crecimiento_gb_dia: float, intervencion_dias: float,
) -> Projection | None:
    """Proyecta agotamiento y faltante en GB con una tasa diaria constante."""
    dias = None
    if libres_gb == 0:
        dias = 0.0
    elif crecimiento_gb_dia:
        dias = libres_gb / crecimiento_gb_dia
    faltante = max(0.0, crecimiento_gb_dia * intervencion_dias - libres_gb)
    if not isfinite(faltante) or (dias is not None and not isfinite(dias)):
        return None
    return ProjectionResult(agotamiento_dias=dias, faltante_gb=faltante).model_dump()


def analyze(data: StorageData, correction: str | None) -> Projection | None:
    return proyectar_espacio.invoke(data.model_dump())


def supports_window_check(source: Source) -> bool:
    words = " ".join(normalize_terms(source["cita"]))
    return "agotar el margen" in words and "ventana de intervencion" in words and "contrasta" in words


def assess_window(
    data: StorageData, projection: Projection, evidence: tuple[int, Source],
) -> WindowAssessment:
    index, source = evidence
    days = projection["agotamiento_dias"]
    if days is None:
        relation = "sin_agotamiento"
    elif data.intervencion_dias < days:
        relation = "antes_del_agotamiento"
    elif data.intervencion_dias > days:
        relation = "despues_del_agotamiento"
    else:
        relation = "al_agotarse"
    return {
        "evidencia_indice": index,
        "criterio": "contrastar_ventana" if supports_window_check(source) else "orientacion_general",
        "relacion": relation,
    }
