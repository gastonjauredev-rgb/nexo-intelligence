import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from nexo_agent.tools import build_tools
from nexo_api.schemas.http import TaskMetrics
from nexo_api.schemas.tasks import Inference, Status, Task
from nexo_api.services.runtime import Runtime
from nexo_cloud_rag.ingestion import prepare_corpus
from nexo_cloud_rag.rag_system import RAGSystem
from nexo_cloud_rag.retriever import create_lexical_retriever
from nexo_research.agents.analista import ProjectionResult
from tests.test_hybrid_retriever import SimulatedRetriever
from tests.test_task_persistence import SAFE


def test_hybrid_runtime_dispatch():
    _, _, records = prepare_corpus()
    lexical = create_lexical_retriever(records)
    semantic = SimulatedRetriever(documents=lexical.docs)
    runtime = Runtime(InMemorySaver(), RAGSystem(semantic, lexical))
    result = asyncio.run(runtime(Task(input=SAFE, status=Status.RUNNING)))
    assert semantic.calls > 0 and "45 GB" in result


def test_invalid_tool_output():
    key = "f" * 64
    _, read = build_tools(None, {key: {"origen": "demo.md", "text": "demo", "indice": -1}})
    with pytest.raises(ValidationError):
        asyncio.run(read.ainvoke({"fragmento_id": key}))
    with pytest.raises(ValidationError):
        ProjectionResult(agotamiento_dias=float("inf"), faltante_gb=0)


def test_metrics_and_rates():
    with pytest.raises(ValidationError):
        TaskMetrics.model_validate(dict(job_id="invalid", elapsed_ms=-1))
    usage = Inference(model="test", input_tokens=12, cached_tokens=2, output_tokens=1,
                      input_rate=1, cache_rate=0.5, output_rate=2, focus="plazo")
    assert Inference.model_validate_json(usage.model_dump_json()).usd == pytest.approx(13e-6)
