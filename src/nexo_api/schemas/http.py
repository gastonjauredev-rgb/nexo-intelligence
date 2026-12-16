from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from nexo_research.state import StorageData

from .tasks import FailureCode, Risk, Status, TaskInput


class StorageRequest(StorageData):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class TaskRequest(TaskInput):
    datos: StorageRequest


class AcceptedTask(BaseModel):
    job_id: UUID
    status: Literal[Status.PENDING]


class DecisionReceipt(BaseModel):
    job_id: UUID
    status: Literal[Status.PENDING, Status.REJECTED]


class PublicTask(BaseModel):
    job_id: UUID
    status: Status
    created_at: AwareDatetime
    updated_at: AwareDatetime
    result: str | None
    error: FailureCode | None
    approval: Risk | None = Field(default=None, exclude_if=lambda value: value is None)


class ErrorResponse(BaseModel):
    detail: str
