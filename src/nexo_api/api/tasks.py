import os

from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Header, HTTPException, Request, Response, Security
from fastapi.security import HTTPBearer

from nexo_rag.config import DEFAULT_CHAT_MODEL

from ..schemas.http import AcceptedTask, TaskMetrics, DecisionReceipt, ErrorResponse, PublicTask, TaskRequest
from ..schemas.tasks import ApprovalRequest, Status
from ..services.task_service import TaskService
from ..telemetry import session_id, span

bearer = HTTPBearer(auto_error=False)

router = APIRouter(
    prefix="/tasks", tags=["Tareas"],
    responses={code: {"model": ErrorResponse} for code in (422, 500, 503)},
)


@router.post("", status_code=202, responses={401: {"model": ErrorResponse}}, summary="Aceptar una tarea con confirmación de cola")
async def submit_task(
    data: TaskRequest, request: Request,
    x_inference_token: Annotated[str | None, Header(description="Solo para el perfil externo")] = None,
) -> AcceptedTask:
    """Si el 503 incluye Location, consultar esa tarea antes de reenviar la solicitud."""
    service: TaskService = request.app.state.tasks
    if os.getenv("NEXO_EXTERNAL") == "1":
        expected = os.getenv("NEXO_INFERENCE_TOKEN", "")
        if (not expected.strip() or len(request.headers.getlist("x-inference-token")) != 1
                or not compare_digest((x_inference_token or "").encode(), expected.encode())):
            raise HTTPException(401, "Credencial de inferencia requerida.")
    reject_secret(request, data.tema)
    with span("POST /tasks") as current:
        task = await service.submit(data)
        current.set_attribute("session.id", session_id(task.job_id))
    return AcceptedTask(job_id=task.job_id, status=task.status)


@router.get("/{id}", responses={404: {"model": ErrorResponse}}, summary="Consultar una tarea")
async def get_task(id: UUID, request: Request) -> PublicTask:
    service: TaskService = request.app.state.tasks
    task = await service.get(id)
    public = PublicTask.model_validate(task, from_attributes=True)
    if task.status == Status.AWAITING_APPROVAL:
        return public.model_copy(update={"approval": task.review.risk})
    return public


@router.post("/metrics")
async def metrics(request: Request, ids: Annotated[list[UUID], Body(min_length=1, max_length=100)]) -> list[TaskMetrics]:
    """Consultar solo tareas conocidas por el cliente, sin enumerar el repositorio."""
    rows = []
    for key in dict.fromkeys(ids):
        task = await request.app.state.tasks.get(key)
        rows.append({
            "job_id": key, "status": task.status, "queue_ms": task.queue_ms,
            "processing_ms": task.processing_ms, "human_ms": task.human_ms,
            "elapsed_ms": (task.updated_at - task.created_at).total_seconds() * 1000,
            "input_tokens": task.usage.input_tokens if task.usage else None if task.external else 0,
            "output_tokens": task.usage.output_tokens if task.usage else None if task.external else 0,
            "cached_tokens": task.usage.cached_tokens if task.usage else None if task.external else 0,
            "estimated_usd": task.usage.usd if task.usage else None if task.external else 0,
            "mode": (task.usage.model if task.usage else DEFAULT_CHAT_MODEL) if task.external else "local",
        })
    return rows


def reject_secret(request, text):
    secret = request.app.state.approval.token
    inference = os.getenv("NEXO_INFERENCE_TOKEN", "")
    if (secret and secret.get_secret_value() in text) or (inference and inference in text):
        raise HTTPException(422, "Solicitud invalida.")


@router.post("/{id}/approve", summary="Decidir una revisión HITL", responses={
    202: {"model": DecisionReceipt}, 401: {"model": ErrorResponse},
    404: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
})
@router.post("/{id}/approval", responses={
    202: {"model": DecisionReceipt}, 401: {"model": ErrorResponse},
    404: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
})
async def decide_task(
    id: UUID, data: ApprovalRequest, request: Request, response: Response,
    credentials=Security(bearer),
) -> DecisionReceipt:
    secret = request.app.state.approval.token
    if not secret or not secret.get_secret_value().strip():
        raise HTTPException(503, "Autorizacion no disponible.")
    headers = request.headers.getlist("authorization")
    if (len(headers) != 1 or not credentials
            or not compare_digest(credentials.credentials.encode(), secret.get_secret_value().encode())):
        raise HTTPException(401, "Credencial invalida.", headers={"WWW-Authenticate": "Bearer"})
    reject_secret(request, data.reason or "")
    task = await request.app.state.tasks.decide(id, data)
    response.status_code = 202 if data.approved else 200
    return DecisionReceipt(job_id=task.job_id, status=task.status)
