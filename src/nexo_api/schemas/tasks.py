import re
from math import isfinite
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, field_validator, model_validator

from nexo_research.state import StorageData


class Status(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    DONE = "DONE"
    FAILED = "FAILED"
    REJECTED = "REJECTED"


TRANSITIONS = {
    Status.PENDING: frozenset({Status.RUNNING, Status.FAILED}),
    Status.RUNNING: frozenset({Status.AWAITING_APPROVAL, Status.DONE, Status.FAILED}),
    Status.AWAITING_APPROVAL: frozenset({Status.PENDING, Status.REJECTED}),
    Status.DONE: frozenset(),
    Status.FAILED: frozenset(),
    Status.REJECTED: frozenset(),
}


class FailureCode(StrEnum):
    TIMEOUT = "timeout"
    PROVIDER = "provider"
    INTERNAL = "internal"


_CREDENTIAL = re.compile(
    r"""(?ix)(?:\b(?:sk-|pcsk_|lsv2_|ghp_|github_pat_)[\w-]+"""
    r"""|\b(?:bearer|basic)\s+\S+|://[^/\s]+@|-----BEGIN[^-]*PRIVATE\ KEY"""
    r"""|(?:api[_-]?key|password|passwd|contraseña|token|secret|authorization|credential)[\w-]*["']?\s*[:=])"""
)


def public_text(value: str) -> str:
    if not value.strip() or _CREDENTIAL.search(value) or "Traceback (most recent call last)" in value:
        raise ValueError("Texto vacío o no apto para persistencia.")
    return value


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always")


class TaskInput(Record):
    tema: str = Field(max_length=600)
    datos: StorageData

    _validate_topic = field_validator("tema")(public_text)


class Risk(Record):
    reason: str = "El espacio se agota antes de la intervención o al llegar a ella."
    agotamiento_dias: FiniteFloat = Field(ge=0)
    intervencion_dias: FiniteFloat = Field(ge=0)
    faltante_gb: FiniteFloat = Field(ge=0)


def assess_risk(data: StorageData) -> Risk | None:
    free, rate, window = data.libres_gb, data.crecimiento_gb_dia, data.intervencion_dias
    days = 0.0 if free == 0 else free / rate if rate else None
    demand = rate * window
    if not isfinite(demand) or (days is not None and not isfinite(days)):
        raise ValueError("Proyeccion fuera de rango.")
    if days is None or days > window:
        return None
    return Risk(agotamiento_dias=days, intervencion_dias=window, faltante_gb=max(0, demand - free))


class Review(Record):
    checkpoint_id: str
    interrupt_id: str
    risk: Risk


class ApprovalRequest(Record):
    approved: StrictBool
    reason: str | None = Field(default=None, max_length=300)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value):
        return public_text(" ".join(value.split())) if value is not None else None


class Decision(ApprovalRequest):
    job_id: UUID
    thread_id: UUID
    checkpoint_id: str
    interrupt_id: str
    decided_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class Inference(Record):
    model: str = Field(min_length=1, max_length=120)
    input_tokens: int = Field(ge=0, strict=True)
    cached_tokens: int = Field(ge=0, strict=True)
    output_tokens: int = Field(ge=0, strict=True)
    focus: Literal["capacidad", "plazo", "mitigacion", "invalido"]

    # Conservar la tarifa de la ejecución aunque cambie la configuración posterior.
    input_rate: FiniteFloat = Field(default=0.15, ge=0)
    cache_rate: FiniteFloat = Field(default=0.075, ge=0)
    output_rate: FiniteFloat = Field(default=0.60, ge=0)

    @model_validator(mode="after")
    def validate_usage(self):
        if self.cached_tokens > self.input_tokens:
            raise ValueError("Uso inconsistente")
        return self

    @property
    def usd(self):
        return ((self.input_tokens - self.cached_tokens) * self.input_rate
                + self.cached_tokens * self.cache_rate + self.output_tokens * self.output_rate) / 1e6


class Task(Record):
    external: bool = False
    usage: Inference | None = None
    job_id: UUID = Field(default_factory=uuid4)
    thread_id: UUID = Field(default_factory=uuid4)
    status: Status = Status.PENDING
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    traceparent: str | None = None
    queue_ms: float = Field(default=0, ge=0)
    processing_ms: float = Field(default=0, ge=0)
    human_ms: float = Field(default=0, ge=0)
    version: int = Field(default=0, ge=0)
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: AwareDatetime = Field(default_factory=lambda fields: fields["created_at"])
    input: TaskInput
    result: str | None = Field(default=None, max_length=32000)
    error: FailureCode | None = None
    review: Review | None = None
    decision: Decision | None = None

    @model_validator(mode="after")
    def check_state(self) -> Self:
        if self.usage and not self.external:
            raise ValueError("Consumo incompatible")
        if self.external and self.status in (Status.DONE, Status.AWAITING_APPROVAL, Status.REJECTED):
            if not self.usage or self.usage.focus == "invalido":
                raise ValueError("Falta inferencia verificada")
        if self.updated_at < self.created_at:
            raise ValueError("Fecha de actualización inválida.")
        if (self.status == Status.DONE) != (self.result is not None):
            raise ValueError("Solo DONE requiere un resultado.")
        if (self.status == Status.FAILED) != (self.error is not None):
            raise ValueError("Solo FAILED requiere un código de error.")
        if self.result is not None:
            public_text(self.result)
        waiting = self.status == Status.AWAITING_APPROVAL
        if waiting != bool(self.review and not self.decision):
            raise ValueError("Revision pendiente inconsistente.")
        if self.review and (not self.review.checkpoint_id or not self.review.interrupt_id
                            or self.review.risk != assess_risk(self.input.datos)):
            raise ValueError("Revision incompatible.")
        if self.decision:
            d = self.decision
            if (not self.review or d.job_id != self.job_id or d.thread_id != self.thread_id
                    or d.checkpoint_id != self.review.checkpoint_id or d.interrupt_id != self.review.interrupt_id
                    or d.approved == (self.status == Status.REJECTED)):
                raise ValueError("Decision incompatible.")
        elif self.status == Status.REJECTED or (self.status == Status.DONE and assess_risk(self.input.datos)):
            raise ValueError("Falta decision.")
        return self
