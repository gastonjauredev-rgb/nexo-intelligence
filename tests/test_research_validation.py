import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pinecone import PineconeAsyncio

from nexo_cloud_rag.config import PineconeConfig
from nexo_cloud_rag.ingestion import CORPUS
from nexo_research import demo, graph


@pytest.mark.parametrize("mode,statuses", [
    ("local", ["aceptada", "aceptada"]),
    ("refinar", ["rechazada", "aceptada", "aceptada", "aceptada"]),
    ("limite", ["rechazada", "aceptada", "rechazada"]),
])
def test_local_backend_and_validation_history(mode, statuses, monkeypatch):
    lexical = Mock(wraps=demo.create_lexical_retriever)
    hybrid = Mock(side_effect=AssertionError("El modo local no abre Pinecone"))
    monkeypatch.setattr(demo, "create_lexical_retriever", lexical)
    monkeypatch.setattr(demo.RAGSystem, "open", hybrid)
    state = asyncio.run(demo.run_demo(mode))
    lexical.assert_called_once()
    hybrid.assert_not_called()
    validations = state["validaciones"]
    assert [item["estado"] for item in validations] == statuses
    assert [(item["contribucion_indice"], item["agente"]) for item in validations] == list(
        enumerate(item["agente"] for item in state["contribuciones"])
    )
    assert all(bool(item["motivo"]) == (item["estado"] == "rechazada") for item in validations)


def test_rejected_citation_is_not_synthesized(monkeypatch):
    async def invalid_source(topic, correction):
        return {"id": "a" * 64, "origen": "storage.md", "indice": 0, "cita": "Cita sin respaldo."}

    monkeypatch.setattr(graph, "build_researcher", lambda *args: invalid_source)
    state = asyncio.run(demo.run_demo())
    assert state["limite_alcanzado"]
    for index in (0, 2):
        assert state["validaciones"][index]["estado"] == "rechazada"
        assert state["validaciones"][index]["motivo"] == "El identificador del fragmento no está en el corpus."
    assert "Cita sin respaldo" not in state["messages"][-1].content
    assert "30 GB" in state["messages"][-1].content


def test_validation_rejects_projection_and_accepts_refinement(monkeypatch):
    analyze = graph.analyze

    def analyze_with_invalid_first_result(data, correction):
        if correction is None:
            return {"agotamiento_dias": 9, "faltante_gb": 20}
        return analyze(data, correction)

    monkeypatch.setattr(graph, "analyze", analyze_with_invalid_first_result)
    state = asyncio.run(demo.run_demo())
    assert state["validaciones"][1] == {
        "contribucion_indice": 1, "agente": "analista", "estado": "rechazada",
        "motivo": "La proyección no coincide con los valores de entrada o no es finita.",
    }
    assert state["contribuciones"][2]["correccion"] == graph.ANALYSIS_CORRECTION
    assert state["validaciones"][2]["estado"] == "aceptada"
    assert "30 GB" in state["messages"][-1].content
    assert "20 GB" not in state["messages"][-1].content


def test_real_mode_runs_pinecone_hybrid_retrieval_and_preserves_source(monkeypatch):
    asyncio.run(verify_real_mode(monkeypatch))


async def verify_real_mode(monkeypatch):
    config = PineconeConfig("test-key", "test-index", "technical-knowledge")
    fragment_id = "a" * 64
    quote = "Verificá el espacio disponible del volumen y el punto de montaje."
    record = {
        "id": fragment_id, "origen": "storage.md", "indice": 0,
        "categoria": "almacenamiento", "corpus": CORPUS, "text": quote,
    }
    corpus = (1, 1, {fragment_id: record})
    client = PineconeAsyncio(api_key=config.api_key)
    index = client.IndexAsyncio(host="https://example.invalid")
    embeddings = SimpleNamespace(aembed_query=AsyncMock(return_value=[0.1] * 1536))
    selector = AsyncMock(return_value=0)
    monkeypatch.setattr(demo, "prepare_corpus", lambda: corpus)
    monkeypatch.setattr(demo, "load_config", lambda: config)
    monkeypatch.setattr(demo, "model_selector", lambda: selector)
    monkeypatch.setattr(demo, "create_lexical_retriever", Mock(side_effect=AssertionError("Backend local")))

    with (
        patch("nexo_cloud_rag.rag_system.PineconeAsyncio", side_effect=lambda *, api_key: client),
        patch.object(client, "IndexAsyncio", return_value=index),
        patch.object(index, "query", new_callable=AsyncMock, return_value={
            "matches": [{"id": fragment_id, "score": 1.0, "metadata": dict(record)}],
        }) as query,
        patch.object(index._api_client, "close", wraps=index._api_client.close) as close,
        patch("nexo_cloud_rag.rag_system.describe_ready_index", return_value=SimpleNamespace(host="test")),
        patch("nexo_cloud_rag.rag_system.crear_embeddings", return_value=embeddings) as create_embeddings,
        patch("nexo_cloud_rag.rag_system.prepare_corpus", return_value=corpus),
    ):
        state = await demo.run_demo("real")
        query.assert_awaited_once()
        assert query.await_args.kwargs["namespace"] == config.namespace
        assert query.await_args.kwargs["filter"] == {"corpus": {"$eq": CORPUS}}
        close.assert_awaited_once()
        assert client._openapi_config.retries.attempts == 1
        create_embeddings.assert_called_once_with(max_retries=0)
    embeddings.aembed_query.assert_awaited_once_with(demo.DEMO_TOPIC)
    selector.assert_awaited_once()
    assert state["contribuciones"][0]["resultado"] == {
        "id": fragment_id, "origen": "storage.md", "indice": 0, "cita": quote,
    }
    assert [item["estado"] for item in state["validaciones"]] == ["aceptada", "aceptada"]
    assert quote in state["messages"][-1].content
