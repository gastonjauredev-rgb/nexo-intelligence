"""Orquestador de capacidad con recuperación local o híbrida."""
import asyncio
import os
from contextlib import asynccontextmanager

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END
from langgraph.types import Command
from langsmith import tracing_context

from nexo_cloud_rag.ingestion import prepare_corpus
from nexo_cloud_rag.retriever import create_lexical_retriever
from nexo_research.agents.analista import supports_window_check
from nexo_research.agents.investigador import requests_exact_reserve, supports_mitigation
from nexo_research.graph import MITIGATION_CORRECTION

from .inference import EXPANSIONS, focus
from ..core.config import RedisSettings
from ..telemetry import GraphSpans, session_id, span
from ..graph import ResearchSaver, build_persistent_graph, open_saver, thread_config
from ..hitl import ReviewConflict, authorized_resume, read_review
from ..schemas.tasks import Review, Status, Task, assess_risk


async def select_passage(topic, correction, passages):
    if requests_exact_reserve(topic):
        return 0 if passages else None
    criterion = supports_mitigation if correction == MITIGATION_CORRECTION else supports_window_check
    return next((i for i, source in enumerate(passages) if criterion(source)), None)


def build_local_graph(saver: ResearchSaver, hybrid=None):
    _, _, corpus = prepare_corpus()
    retriever = None if hybrid is not None else create_lexical_retriever(corpus)

    async def search(query):
        expansion = EXPANSIONS.get(focus.get())
        text = f"{query} {expansion}" if expansion else query
        if hybrid is not None:
            return await hybrid.retrieve(text)
        return await retriever.ainvoke(text)

    return build_persistent_graph(search, corpus, select_passage, saver)


class Runtime:
    def __init__(self, saver: ResearchSaver, hybrid=None):
        self.saver = saver
        self.graph = build_local_graph(saver, hybrid)

    async def close_rejected(self, task: Task):
        if task.status != Status.REJECTED or not task.decision or task.decision.approved:
            raise ReviewConflict()
        config = thread_config(task.thread_id)
        snapshot = await self.graph.aget_state(config)
        if not snapshot.next and snapshot.values:
            return
        if not task.review or await read_review(self.saver, task) != task.review:
            raise ReviewConflict()
        # Limpiar las tareas pendientes conservando el historial sin ejecutar nodos.
        await self.graph.aupdate_state(config, None, as_node=END)

    @staticmethod
    def authorization(task):
        return {"approved": True, "job_id": str(task.job_id), "thread_id": str(task.thread_id),
                "checkpoint_id": task.review.checkpoint_id, "interrupt_id": task.review.interrupt_id}

    def verify(self, task, state):
        if (state.get("job_id") != str(task.job_id) or state.get("tema") != task.input.tema
                or state.get("datos") != task.input.datos):
            raise ReviewConflict()
        if assess_risk(task.input.datos) and (
            not task.decision or not task.decision.approved
            or state.get("authorization") != self.authorization(task)
        ):
            raise ReviewConflict()

    async def invoke(self, task, inputs, config):
        binding = self.authorization(task) if task.decision and task.decision.approved else None
        token = authorized_resume.set(binding)
        search_token = focus.set(task.usage.focus if task.usage else None)
        try:
            with tracing_context(enabled=False), span("orquestador", kind="AGENT") as graph_span:
                graph_span.set_attribute("session.id", session_id(task.job_id))
                config = {**config, "callbacks": [GraphSpans(str(task.job_id))]}
                return await self.graph.ainvoke(inputs, config=config, durability="sync")
        finally:
            focus.reset(search_token)
            authorized_resume.reset(token)

    async def recover(self, task: Task):
        """Recuperar solo pausas, sintesis autorizada o resultado durable."""
        task = Task.model_validate(task)
        if task.status != Status.RUNNING:
            raise ReviewConflict()
        config = thread_config(task.thread_id)
        review = await read_review(self.saver, task)
        if review:
            if not task.decision:
                return review
            return await self(task)
        snapshot = await self.graph.aget_state(config)
        if not snapshot.values:
            return None
        self.verify(task, snapshot.values)
        if snapshot.next == ("sintesis",) and task.decision:
            state = await self.invoke(task, None, config)
            self.verify(task, state)
        elif not snapshot.next and not snapshot.interrupts:
            state = snapshot.values
        else:
            return None
        if not isinstance(state["messages"][-1], AIMessage):
            raise ReviewConflict()
        return state["messages"][-1].content

    async def __call__(self, task: Task) -> str | Review:
        if task.status != Status.RUNNING:
            raise ValueError("Solo se ejecutan tareas en curso.")
        task = Task.model_validate(task)
        config = thread_config(task.thread_id)
        if task.decision:
            if not task.decision.approved or not task.review or await read_review(self.saver, task) != task.review:
                raise ReviewConflict()
            inputs = Command(resume={task.review.interrupt_id: self.authorization(task)})
        else:
            if task.review or await self.saver.aget_tuple(config) is not None:
                raise ValueError("El hilo ya tiene progreso. No se reinicia automáticamente.")
            data = task.input
            inputs = {
                "job_id": str(task.job_id), "messages": [HumanMessage(data.tema)], "tema": data.tema, "datos": data.datos,
            }
        state = await self.invoke(task, inputs, config)
        if state.get("__interrupt__"):
            review = await read_review(self.saver, task)
            if not review or task.decision:
                raise ReviewConflict()
            return review
        self.verify(task, state)
        if not isinstance(state["messages"][-1], AIMessage):
            raise ReviewConflict()
        return state["messages"][-1].content


@asynccontextmanager
async def open_runtime(redis: RedisSettings):
    async with open_saver(redis) as saver:
        if os.getenv("NEXO_HYBRID") == "1":
            from nexo_cloud_rag.config import load_config
            from nexo_cloud_rag.rag_system import RAGSystem

            config = await asyncio.to_thread(load_config)
            async with RAGSystem.open(config, supervised_retries=True) as hybrid:
                yield await asyncio.to_thread(Runtime, saver, hybrid)
        else:
            yield await asyncio.to_thread(Runtime, saver)
