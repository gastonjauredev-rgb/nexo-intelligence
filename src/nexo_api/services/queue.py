from typing import Protocol
from uuid import UUID


class QueueUnavailable(RuntimeError):
    pass


class Unconfirmed(QueueUnavailable):
    """La cola pudo aceptar la tarea. Consultar su estado antes de repetir el POST."""

    def __init__(self, job_id: UUID):
        self.job_id = job_id


class TaskQueue(Protocol):
    async def enqueue_resume(self, job_id: UUID, interrupt_id: str) -> bool:
        """Confirmar el encolado de una decisión persistida."""
        ...

    async def enqueue(self, job_id: UUID) -> bool:
        """True confirma aceptación, False indica rechazo definitivo.

        Si el envío pudo llegar a Redis, lanzar Unconfirmed con el mismo job_id.
        """
        ...
