import asyncio

import pytest

from nexo_research import graph
from nexo_research.demo import DEMO_DATA, run_demo


@pytest.mark.parametrize("mode,expected_agents,limit", [
    ("local", ["investigador", "analista"], False),
    ("refinar", ["investigador", "analista", "investigador", "analista"], False),
    ("limite", ["investigador", "analista", "investigador"], True),
])
def test_storage_flow(mode, expected_agents, limit):
    state = asyncio.run(run_demo(mode))
    history = state["contribuciones"]
    answer = state["messages"][-1].content
    assert [item["agente"] for item in history] == expected_agents
    assert history[1]["resultado"] == {"agotamiento_dias": 8, "faltante_gb": 30}
    assert "8 días" in answer and "día 10 de 30 GB" in answer
    assert state["limite_alcanzado"] is limit
    if mode != "local":
        assert history[0]["resultado"] is None
        assert history[2]["correccion"] == graph.SOURCE_CORRECTION
    if limit:
        assert "límite de 3 delegaciones" in answer
        assert state["pendientes"] == [graph.SOURCE_CORRECTION]
        assert "storage.md" not in answer
    else:
        assert "storage.md" in answer
        assert not state["pendientes"]


def test_supervisor_corrects_inconsistent_projection(monkeypatch):
    analyze = graph.analyze

    def inconsistent_first(data, correction):
        if correction is None:
            return {"agotamiento_dias": 9, "faltante_gb": 20}
        return analyze(data, correction)

    monkeypatch.setattr(graph, "analyze", inconsistent_first)
    state = asyncio.run(run_demo())
    assert state["contribuciones"][-1]["correccion"] == graph.ANALYSIS_CORRECTION
    assert not state["pendientes"]
    assert "día 10 de 30 GB" in state["messages"][-1].content


def test_source_validation_checks_provenance_and_topic():
    quote = "Verificá el espacio disponible del volumen."
    source = {"id": "a", "origen": "storage.md", "indice": 0, "cita": quote}
    record = {"origen": "storage.md", "indice": 0, "categoria": "almacenamiento", "text": quote}
    assert graph.relevant_source(source, {"a": record})
    assert not graph.relevant_source({**source, "cita": quote + " Otra indicación."}, {"a": record})
    assert not graph.relevant_source(source, {"a": {**record, "categoria": "redes"}})
    unrelated = "Verificá la latencia del dispositivo."
    assert not graph.relevant_source({**source, "cita": unrelated}, {"a": {**record, "text": unrelated}})


def test_projection_includes_zero_growth_and_exhausted_volume():
    no_growth = DEMO_DATA.model_copy(update={"crecimiento_gb_dia": 0.0})
    exhausted = no_growth.model_copy(update={"libres_gb": 0.0})
    for data, days in [(no_growth, None), (exhausted, 0.0)]:
        result = graph.analyze(data, None)
        assert result == {"agotamiento_dias": days, "faltante_gb": 0.0}
        assert graph.consistent_projection(result, data)
