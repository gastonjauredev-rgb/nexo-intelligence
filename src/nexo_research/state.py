import operator
from typing import Annotated, Literal, NotRequired, TypedDict

from langgraph.graph import MessagesState
from pydantic import BaseModel, Field, FiniteFloat

Specialist = Literal["investigador", "analista"]
FailureKind = Literal[
    "timeout", "conexion", "proveedor_temporal", "recuperacion_documental", "autenticacion",
    "configuracion", "saldo", "proveedor_permanente", "sin_resultados", "salida_malformada", "validacion",
]


class StorageData(BaseModel):
    libres_gb: FiniteFloat = Field(ge=0)
    crecimiento_gb_dia: FiniteFloat = Field(ge=0)
    intervencion_dias: FiniteFloat = Field(ge=0)


class Source(TypedDict):
    id: str
    origen: str
    indice: int
    cita: str


class Projection(TypedDict):
    agotamiento_dias: float | None
    faltante_gb: float


class Delegation(TypedDict):
    agente: Specialist
    correccion: str | None
    objetivo: NotRequired[Literal["mitigacion"]]


class WindowAssessment(TypedDict):
    evidencia_indice: int
    criterio: Literal["contrastar_ventana", "orientacion_general"]
    relacion: Literal["antes_del_agotamiento", "al_agotarse", "despues_del_agotamiento", "sin_agotamiento"]


class Contribution(Delegation):
    resultado: Source | Projection | None
    evaluacion_plazo: NotRequired[WindowAssessment]


class Conflict(TypedDict):
    tipo: Literal["agotamiento_antes_o_durante_intervencion"]
    estado: Literal["pendiente", "sin_mitigacion_verificada", "mitigacion_documentada"]
    proyeccion_indice: int
    evidencia_indice: int | None
    mitigacion_indice: int | None


class ValidationResult(TypedDict):
    contribucion_indice: int
    agente: Specialist
    estado: Literal["aceptada", "rechazada"]
    motivo: str | None


class Failure(TypedDict):
    agente: Specialist
    tipo: FailureKind
    intento: int
    contribucion_indice: int
    recuperable: bool
    motivo: str


class ResearchState(MessagesState):
    job_id: NotRequired[str]
    authorization: NotRequired[dict]
    tema: str
    datos: StorageData
    delegacion: Delegation | None
    contribuciones: Annotated[list[Contribution], operator.add]
    validaciones: Annotated[list[ValidationResult], operator.add]
    fallos: Annotated[list[Failure], operator.add]
    pendientes: list[str]
    limite_alcanzado: bool
    conflicto: Conflict | None
    entrada_invalida: bool
