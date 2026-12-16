"""Control de emisión de recomendaciones críticas. Sin acciones sobre infraestructura."""
from contextvars import ContextVar

from langgraph.types import Interrupt, interrupt

from nexo_research.state import ResearchState

from .schemas.tasks import Review, Risk, Task, assess_risk


# Solo Runtime habilita la revision en el contexto de una tarea ya adquirida.
authorized_resume = ContextVar("authorized_resume", default=None)


class ReviewConflict(RuntimeError):
    pass


def critical_risk(state: ResearchState) -> Risk | None:
    conflict = state.get("conflicto")
    risk = assess_risk(state["datos"])
    if not risk and not conflict:
        return None
    if not risk or not conflict:
        raise ReviewConflict()
    index = conflict["proyeccion_indice"]
    if type(index) is not int or not 0 <= index < len(state["contribuciones"]):
        raise ReviewConflict()
    if not any(
        v["contribucion_indice"] == index and v["agente"] == "analista" and v["estado"] == "aceptada"
        for v in state["validaciones"]
    ):
        raise ReviewConflict()
    contribution = state["contribuciones"][index]
    projection = contribution["resultado"]
    if contribution["agente"] != "analista" or not projection:
        raise ReviewConflict()
    days = projection["agotamiento_dias"]
    if days != risk.agotamiento_dias or projection["faltante_gb"] != risk.faltante_gb:
        raise ReviewConflict()
    return risk


def review_node(state: ResearchState) -> dict:
    risk = critical_risk(state)
    if risk is None:
        return {}
    authorization = interrupt(risk.model_dump(mode="json"))
    if (authorization != authorized_resume.get() or not isinstance(authorization, dict)
            or authorization.get("approved") is not True
            or authorization.get("job_id") != state.get("job_id")
            or not authorization.get("checkpoint_id") or not authorization.get("interrupt_id")):
        raise ReviewConflict()
    return {"authorization": authorization}


def guard_synthesis(state: ResearchState):
    if critical_risk(state) is not None:
        expected = authorized_resume.get()
        if not expected or state.get("authorization") != expected:
            raise ReviewConflict()


async def read_review(saver, task: Task) -> Review | None:
    """Verificar la pausa durable antes de publicarla o aceptar una decisión."""
    item = await saver.aget_tuple({"configurable": {"thread_id": str(task.thread_id)}})
    if not item:
        return None
    pauses = [
        pause for _, name, values in item.pending_writes or [] if name == "__interrupt__"
        for pause in values
    ]
    if not pauses:
        return None
    state = item.checkpoint["channel_values"]
    risk = critical_risk(state)
    if (
        not risk or len(pauses) != 1 or not isinstance(pauses[0], Interrupt)
        or pauses[0].value != risk.model_dump(mode="json")
        or state.get("job_id") != str(task.job_id)
        or state["tema"] != task.input.tema or state["datos"].model_dump() != task.input.datos.model_dump()
        or state.get("authorization") or len(state.get("messages", [])) != 1
        or "branch:to:revision" not in state
    ):
        raise ReviewConflict()
    return Review(checkpoint_id=item.checkpoint["id"], interrupt_id=pauses[0].id, risk=risk)
