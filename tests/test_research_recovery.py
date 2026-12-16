import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import httpx2
from langchain_core.documents import Document
from langchain_core.tools import ToolException
from pinecone.exceptions import PineconeApiException
from openai import RateLimitError

from nexo_cloud_rag.config import ConfigurationError
from nexo_cloud_rag.ingestion import prepare_corpus
from nexo_research import demo, graph
from nexo_research.agents.analista import supports_window_check


PRIVATE = "detalle-confidencial-del-proveedor"


@pytest.fixture
def corpus_and_document():
    _, _, corpus = prepare_corpus()
    record = next(row for row in corpus.values() if "contrastá ese plazo" in row["text"])
    return corpus, Document(page_content=record["text"], metadata={"id": record["id"]})


async def select_window(topic, correction, passages):
    return next((index for index, source in enumerate(passages) if supports_window_check(source)), None)


def run_graph(search, corpus, *, budget=4, datos=None, selector=select_window):
    orchestrator = graph.build_graph(search, corpus, selector, max_delegations=budget)
    payload = {
        "tema": demo.DEMO_TOPIC,
        "datos": (
            demo.DEMO_DATA.model_copy(update={"intervencion_dias": 5}) if datos is None else datos
        ),
    }
    return asyncio.run(orchestrator.ainvoke(payload))


@pytest.mark.parametrize("failure,kind", [
    (TimeoutError(PRIVATE), "timeout"),
    (ConnectionError(PRIVATE), "conexion"),
    (PineconeApiException(status=503, reason=PRIVATE), "proveedor_temporal"),
    (ToolException(PRIVATE), "recuperacion_documental"),
])
def test_transient_search_failure_continues_and_recovers(corpus_and_document, failure, kind):
    corpus, document = corpus_and_document
    search = AsyncMock(side_effect=[failure, [document]])
    state = run_graph(search, corpus)
    assert search.await_count == 2
    assert search.await_args_list[0] == search.await_args_list[1]
    assert [item["agente"] for item in state["contribuciones"]] == [
        "investigador", "analista", "investigador", "analista",
    ]
    assert [(item["tipo"], item["intento"], item["recuperable"]) for item in state["fallos"]] == [
        (kind, 1, True),
    ]
    assert state["contribuciones"][-1]["evaluacion_plazo"]["evidencia_indice"] == 2
    assert "45 GB" in state["messages"][-1].content
    assert not state["pendientes"]
    assert PRIVATE not in repr(state)


@pytest.mark.parametrize("budget,limit,attempts", [(3, True, 2), (8, False, 2), (2, True, 1)])
def test_persistent_timeout_closes_partially_within_budget(corpus_and_document, budget, limit, attempts):
    corpus, _ = corpus_and_document
    search = AsyncMock(side_effect=TimeoutError(PRIVATE))
    state = run_graph(search, corpus, budget=budget)
    assert search.await_count == attempts
    assert [item["intento"] for item in state["fallos"]] == list(range(1, attempts + 1))
    assert state["limite_alcanzado"] is limit
    assert len(state["contribuciones"]) <= budget
    answer = state["messages"][-1].content
    assert "45 GB" in answer and "no pudo completarse" in answer and "tiempo de espera" in answer
    assert PRIVATE not in repr(state)


@pytest.mark.parametrize("failure,kind", [
    (PineconeApiException(status=401, reason=PRIVATE), "autenticacion"),
    (ConfigurationError(PRIVATE), "configuracion"),
    (PineconeApiException(http_resp=SimpleNamespace(
        status=429, reason="Too Many Requests", data="Monthly read quota exhausted", getheaders=dict,
    )), "saldo"),
    (RateLimitError(PRIVATE, response=httpx2.Response(
        429, request=httpx2.Request("POST", "https://example.invalid"),
    ), body={"code": "insufficient_quota"}), "saldo"),
])
def test_permanent_failure_does_not_retry(corpus_and_document, failure, kind):
    corpus, _ = corpus_and_document
    search = AsyncMock(side_effect=failure)
    state = run_graph(search, corpus, budget=8)
    search.assert_awaited_once()
    assert state["fallos"][0]["tipo"] == kind and not state["fallos"][0]["recuperable"]
    assert state["validaciones"][1]["estado"] == "aceptada"
    assert "45 GB" in state["messages"][-1].content and PRIVATE not in repr(state)


def test_real_mode_provider_open_is_supervised(monkeypatch):
    @asynccontextmanager
    async def failed_open(*args, **kwargs):
        raise PineconeApiException(status=401, reason=PRIVATE)
        yield

    open_provider = Mock(wraps=failed_open)
    monkeypatch.setattr(demo.RAGSystem, "open", open_provider)
    monkeypatch.setattr(demo, "model_selector", lambda: select_window)
    monkeypatch.setattr(demo, "load_config", Mock(return_value=object()))
    state = asyncio.run(demo.run_demo("real"))
    open_provider.assert_called_once()
    assert open_provider.call_args.kwargs == {"supervised_retries": True}
    assert state["fallos"][0]["tipo"] == "autenticacion"
    assert "30 GB" in state["messages"][-1].content


def test_malformed_analysis_is_retried_and_accepted_source_is_preserved(corpus_and_document, monkeypatch):
    corpus, document = corpus_and_document
    analyze = graph.analyze
    calculate = Mock(side_effect=[{"agotamiento_dias": PRIVATE}, analyze(
        demo.DEMO_DATA.model_copy(update={"intervencion_dias": 5}), None,
    )])
    monkeypatch.setattr(graph, "analyze", calculate)
    search = AsyncMock(return_value=[document])
    state = run_graph(search, corpus)
    search.assert_awaited_once()
    assert calculate.call_count == 2
    assert [item["estado"] for item in state["validaciones"]] == ["aceptada", "rechazada", "aceptada"]
    assert state["fallos"][0]["tipo"] == "salida_malformada"
    assert state["contribuciones"][-1]["evaluacion_plazo"]["evidencia_indice"] == 0
    assert PRIVATE not in repr(state)


def test_failed_mitigation_preserves_evidence_and_projection(corpus_and_document):
    corpus, document = corpus_and_document
    search = AsyncMock(side_effect=[[document], TimeoutError(PRIVATE), TimeoutError(PRIVATE)])
    state = run_graph(search, corpus, datos=demo.DEMO_DATA)
    assert search.await_count == 3 and state["limite_alcanzado"]
    assert state["validaciones"][0]["estado"] == state["validaciones"][1]["estado"] == "aceptada"
    assert state["conflicto"]["evidencia_indice"] == 0
    assert state["conflicto"]["estado"] == "sin_mitigacion_verificada"
    assert "Recomendación del corpus" in state["messages"][-1].content
    assert "30 GB" in state["messages"][-1].content


def test_empty_search_is_distinct_from_technical_failure(corpus_and_document):
    corpus, _ = corpus_and_document
    state = run_graph(AsyncMock(return_value=[]), corpus)
    assert {item["tipo"] for item in state["fallos"]} == {"sin_resultados"}
    assert "No hay evidencia documental pertinente" in state["messages"][-1].content
    assert "no pudo completarse" not in state["messages"][-1].content


def test_malformed_search_response_is_sanitized(corpus_and_document):
    corpus, document = corpus_and_document
    state = run_graph(AsyncMock(side_effect=[{"raw": PRIVATE}, [document]]), corpus)
    assert state["fallos"][0]["tipo"] == "salida_malformada"
    assert state["validaciones"][-1]["estado"] == "aceptada"
    assert PRIVATE not in repr(state)


@pytest.mark.parametrize("number", [-1, float("inf"), float("-inf"), float("nan"), PRIVATE])
def test_invalid_input_does_not_start_specialists(corpus_and_document, number):
    corpus, _ = corpus_and_document
    search = AsyncMock()
    data = {"libres_gb": number, "crecimiento_gb_dia": 15, "intervencion_dias": 5}
    state = run_graph(search, corpus, datos=data)
    search.assert_not_awaited()
    assert state["entrada_invalida"] and not state["contribuciones"]
    assert state["datos"] is None
    assert "No se inició" in state["messages"][-1].content and PRIVATE not in repr(state)


@pytest.mark.parametrize("free,rate,window,days,deficit,conflict", [
    (120, 0, 5, None, 0, False),
    (0, 0, 5, 0, 0, True),
    (0, 15, 5, 0, 75, True),
    (120, 15, 8, 8, 0, True),
])
def test_mathematical_boundaries(corpus_and_document, free, rate, window, days, deficit, conflict):
    corpus, _ = corpus_and_document
    state = run_graph(
        AsyncMock(return_value=[]), corpus, budget=2,
        datos={"libres_gb": free, "crecimiento_gb_dia": rate, "intervencion_dias": window},
    )
    assert state["contribuciones"][1]["resultado"] == {"agotamiento_dias": days, "faltante_gb": deficit}
    assert state["validaciones"][1]["estado"] == "aceptada"
    assert bool(state["conflicto"]) is conflict


def test_shared_graph_keeps_failures_isolated_between_runs(corpus_and_document):
    corpus, document = corpus_and_document

    async def search(query):
        if query.startswith("Sesión con fallo"):
            raise TimeoutError(PRIVATE)
        return [document]

    orchestrator = graph.build_graph(search, corpus, select_window, max_delegations=3)
    data = demo.DEMO_DATA.model_copy(update={"intervencion_dias": 5})

    async def run_both():
        return await asyncio.gather(
            orchestrator.ainvoke({"tema": "Sesión con fallo", "datos": data}),
            orchestrator.ainvoke({"tema": demo.DEMO_TOPIC, "datos": data}),
        )

    failed, successful = asyncio.run(run_both())
    assert len(failed["fallos"]) == 2 and not successful["fallos"]
    assert len(successful["contribuciones"]) == 2 and not successful["pendientes"]


def test_programming_errors_still_propagate(corpus_and_document):
    corpus, _ = corpus_and_document
    with pytest.raises(TypeError, match="programming failure"):
        run_graph(AsyncMock(side_effect=TypeError("programming failure")), corpus)
