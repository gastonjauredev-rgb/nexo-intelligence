import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nexo_cloud_rag.ingestion import prepare_corpus
from nexo_cloud_rag.retriever import create_lexical_retriever
from nexo_research import demo, graph
from nexo_research.agents.analista import supports_window_check


def test_favorable_window_uses_accepted_documentary_criterion():
    state = asyncio.run(demo.run_demo("favorable"))
    evidence, analysis = state["contribuciones"]
    assert evidence["resultado"]["origen"] == "storage.md"
    assert state["validaciones"][0]["estado"] == "aceptada"
    assert analysis["evaluacion_plazo"] == {
        "evidencia_indice": 0, "criterio": "contrastar_ventana", "relacion": "antes_del_agotamiento",
    }
    answer = state["messages"][-1].content
    assert evidence["resultado"]["id"] in answer
    assert "Quedan 45 GB libres" in answer
    assert "antes del agotamiento proyectado" in answer
    assert state["conflicto"] is None


def test_demo_observer_records_graph_nodes_and_preserves_synthesis():
    nodes = []
    state = asyncio.run(demo.run_demo("favorable", on_node=lambda node, update: nodes.append(node)))
    assert nodes == [
        "entrada", "supervisor", "investigador", "Validation", "supervisor", "analista",
        "Validation", "supervisor", "sintesis",
    ]
    assert "45 GB" in state["messages"][-1].content


def test_exact_reserve_query_rejects_an_authentic_but_unrelated_citation(monkeypatch):
    build_researcher = graph.build_researcher

    def generic_investigator(*args):
        research = build_researcher(*args)

        async def generic(topic, correction):
            return await research(demo.DEMO_TOPIC, correction)

        return generic

    monkeypatch.setattr(graph, "build_researcher", generic_investigator)
    state = asyncio.run(demo.run_demo(
        "local", topic="¿Qué reserva mínima exacta en GB exige el corpus?",
        data=demo.DEMO_DATA.model_copy(update={"intervencion_dias": 5}),
    ))
    assert state["validaciones"][0]["motivo"] == "La cita no establece el mínimo explícito en GB solicitado."
    assert "El corpus consultado no respalda una reserva mínima exacta en GB" in state["messages"][-1].content
    assert "Recomendación del corpus" not in state["messages"][-1].content


@pytest.mark.parametrize("topic", [
    "¿Qué reserva mínima exacta en GB exige el corpus?",
    "¿Cuántos gigabytes de espacio libre mínimo establece el corpus para intervenir un volumen?",
    "Indicá el umbral mínimo de capacidad libre, expresado en GB, que documenta Nexo.",
])
def test_reserve_refinement_preserves_the_documentary_question(topic, monkeypatch):
    retrieve = demo.create_lexical_retriever
    queries = []

    def observe(corpus):
        retriever = retrieve(corpus)

        async def search(query):
            queries.append(query)
            return await retriever.ainvoke(query)

        return SimpleNamespace(ainvoke=search)

    monkeypatch.setattr(demo, "create_lexical_retriever", observe)
    state = asyncio.run(demo.run_demo("local", topic=topic, data=demo.DEMO_DATA))
    assert queries == [topic, f"{topic} {graph.RESERVE_CORRECTION}"]
    assert [item["tipo"] for item in state["fallos"]] == ["sin_resultados", "sin_resultados"]
    assert state["validaciones"][1]["estado"] == "aceptada"
    assert "no respalda una reserva mínima exacta en GB" in state["messages"][-1].content
    assert "Recomendación del corpus" not in state["messages"][-1].content


def test_conflict_requests_documented_mitigation_without_recalculating(monkeypatch):
    calculate = Mock(wraps=graph.analyze)
    monkeypatch.setattr(graph, "analyze", calculate)
    state = asyncio.run(demo.run_demo("conflicto"))
    calculate.assert_called_once_with(demo.DEMO_DATA, None)
    assert state["conflicto"] == {
        "tipo": "agotamiento_antes_o_durante_intervencion", "estado": "mitigacion_documentada",
        "proyeccion_indice": 1, "evidencia_indice": 0, "mitigacion_indice": 2,
    }
    mitigation = state["contribuciones"][2]
    assert mitigation["correccion"] == graph.MITIGATION_CORRECTION
    assert state["validaciones"][2]["estado"] == "aceptada"
    answer = state["messages"][-1].content
    assert mitigation["resultado"]["cita"] in answer
    assert "Agotamiento en 8 días" in answer and "Faltante al día 10 de 30 GB" in answer
    assert "El conflicto de plazo sigue abierto" in answer


def test_rejected_document_is_never_passed_to_analyst_and_math_is_reused(monkeypatch):
    build_researcher = graph.build_researcher
    assess = Mock(wraps=graph.assess_window)
    calculate = Mock(wraps=graph.analyze)
    monkeypatch.setattr(graph, "assess_window", assess)
    monkeypatch.setattr(graph, "analyze", calculate)

    def with_invalid_first_source(*args):
        investigate = build_researcher(*args)

        async def wrapped(topic, correction):
            if correction is None:
                return {"id": "a" * 64, "origen": "storage.md", "indice": 0, "cita": "Sin respaldo."}
            return await investigate(topic, correction)

        return wrapped

    monkeypatch.setattr(graph, "build_researcher", with_invalid_first_source)
    state = asyncio.run(demo.run_demo("refinar"))
    assert state["validaciones"][0]["estado"] == "rechazada"
    assert "evaluacion_plazo" not in state["contribuciones"][1]
    assert state["contribuciones"][2]["correccion"] == graph.SOURCE_CORRECTION
    assert state["contribuciones"][3]["evaluacion_plazo"]["evidencia_indice"] == 2
    assert all(call.args[2][0] == 2 for call in assess.call_args_list)
    calculate.assert_called_once()
    assert "Sin respaldo." not in state["messages"][-1].content


def test_without_evidence_closes_with_verifiable_calculation_only():
    state = asyncio.run(demo.run_demo("limite"))
    assert state["limite_alcanzado"]
    assert len(state["contribuciones"]) == 3
    assert "evaluacion_plazo" not in state["contribuciones"][1]
    assert state["conflicto"]["evidencia_indice"] is None
    answer = state["messages"][-1].content
    assert "No hay evidencia documental pertinente validada" in answer
    assert "Faltante al día 10 de 30 GB" in answer
    assert "Recomendación del corpus" not in answer


def test_failed_conflict_refinement_is_not_repeated_and_runs_are_independent():
    _, _, corpus = prepare_corpus()
    retriever = create_lexical_retriever(corpus)

    async def select(topic, correction, passages):
        if correction:
            return None
        return next((index for index, source in enumerate(passages) if supports_window_check(source)), None)

    orchestrator = graph.build_graph(retriever.ainvoke, corpus, select, max_delegations=6)

    async def run():
        return await asyncio.gather(
            orchestrator.ainvoke({"tema": demo.DEMO_TOPIC, "datos": demo.DEMO_DATA}),
            orchestrator.ainvoke({
                "tema": demo.DEMO_TOPIC, "datos": demo.DEMO_DATA.model_copy(update={"intervencion_dias": 5}),
            }),
        )

    conflict, favorable = asyncio.run(run())
    assert len(conflict["contribuciones"]) == 3
    assert conflict["validaciones"][-1]["estado"] == "rechazada"
    assert conflict["conflicto"]["estado"] == "sin_mitigacion_verificada"
    assert "No se verificó una mitigación" in conflict["messages"][-1].content
    assert len(favorable["contribuciones"]) == 2
    assert favorable["conflicto"] is None
    assert "Quedan 45 GB libres" in favorable["messages"][-1].content
