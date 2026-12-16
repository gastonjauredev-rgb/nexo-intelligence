from uuid import UUID

from ..core.config import RedisSettings
from ..core.redis import redis_errors
from ..telemetry import span
from ..graph import InvalidCheckpoint, open_saver
from ..hitl import ReviewConflict, read_review
from ..schemas.tasks import ApprovalRequest, Decision, FailureCode, Status, Task, TaskInput
from .queue import QueueUnavailable, TaskQueue, Unconfirmed
from .repository import TaskNotFound, TaskRepository


class TaskService:
    def __init__(self, repository: TaskRepository, queue: TaskQueue | None, settings: RedisSettings):
        self.repository = repository
        self.queue = queue
        self.settings = settings

    async def decide(self, job_id: UUID, request: ApprovalRequest) -> Task:
        task = await self.get(job_id)
        with span("HITL.approve" if request.approved else "HITL.reject", task):
            return await self._decide(task, request)

    async def _decide(self, task: Task, request: ApprovalRequest) -> Task:
        job_id = task.job_id
        if task.status != Status.AWAITING_APPROVAL or not task.review or task.decision:
            raise ReviewConflict()
        try:
            with redis_errors():
                async with open_saver(self.settings) as saver:
                    if await read_review(saver, task) != task.review:
                        raise ReviewConflict()
        except (InvalidCheckpoint, KeyError, IndexError, TypeError, ValueError):
            raise ReviewConflict() from None
        decided = await self.repository.transition(
            job_id, Status.PENDING if request.approved else Status.REJECTED,
            expected_version=task.version, decision=Decision(
                **request.model_dump(), job_id=job_id, thread_id=task.thread_id,
                checkpoint_id=task.review.checkpoint_id, interrupt_id=task.review.interrupt_id,
            ),
        )
        if request.approved:
            try:
                if self.queue is None or await self.queue.enqueue_resume(job_id, task.review.interrupt_id) is not True:
                    raise Unconfirmed(job_id)
            except Exception:
                # La decisión ya está comprometida. El reconciliador conserva su identidad.
                raise Unconfirmed(job_id) from None
        return decided

    async def submit(self, data: TaskInput) -> Task:
        if self.queue is None:
            raise QueueUnavailable()
        task = await self.repository.create(data)
        try:
            accepted = await self.queue.enqueue(task.job_id)
        except Unconfirmed:
            # La intención persiste en PENDING y el reconciliador puede reenviarla.
            raise
        except (TimeoutError, ConnectionError):
            raise Unconfirmed(task.job_id) from None
        except Exception:
            # No persistir mensajes ni detalles privados del adaptador.
            accepted = False
        if accepted is not True:
            await self.repository.transition(
                task.job_id, Status.FAILED, expected_version=task.version, error=FailureCode.INTERNAL,
            )
            raise QueueUnavailable()
        return task

    async def get(self, job_id: UUID) -> Task:
        task = await self.repository.get(job_id)
        if task is None:
            raise TaskNotFound(job_id)
        return task
