from collections import Counter
from asyncio import timeout
from math import isclose, isfinite
from typing import Literal

from langchain_core.messages import AIMessage
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from nexo_agent.tools import Search
from nexo_cloud_rag.ingestion import Metadata
from nexo_cloud_rag.retriever import normalize_terms

from .agents.analista import analyze, assess_window
from .agents.investigador import (
    SelectSource, build_researcher, requests_exact_reserve, supports_exact_reserve, supports_mitigation,
)
from .errors import FAILURE_MESSAGES, OPERATIONAL_ERRORS, TECHNICAL_RETRIES, classify
from .state import (
    Conflict, Contribution, Failure, FailureKind, Projection, ResearchState, Source, Specialist,
    StorageData, ValidationResult,
)

SOURCE_CORRECTION = (
    "Buscá un fragmento sobre cómo verificar el espacio del volumen afectado, "
    "identificar qué directorios crecieron o liberar espacio de forma aprobada."
)
ANALYSIS_CORRECTION = (
    "Recalculá desde los GB libres, la tasa en GB/día y el día de intervención. "
    "Comprobá el agotamiento y el faltante en GB."
)
RESERVE_CORRECTION = (
    "Buscá una cita textual que establezca el mínimo de espacio libre en GB solicitado. "
    "Si ninguna fuente fija esa cifra, devolvé un resultado vacío."
)
MITIGATION_CORRECTION = (
    "El volumen se agota antes o al llegar a la ventana indicada. Buscá un fragmento que documente "
    "acciones aprobadas para liberar espacio y cuándo escalar para ampliar capacidad. "
    "No atribuyas a la fuente una capacidad recuperada ni una duración."
)
CONTEXT_CORRECTION = "Usá la fuente aceptada para evaluar qué respalda sobre el plazo y conservá la proyección verificada."


def provenance_rejection(source: Source, corpus: dict[str, Metadata]) -> str | None:
    record = corpus.get(source["id"])
    if not record:
        return "El identificador del fragmento no está en el corpus."
    if record["categoria"] != "almacenamiento":
        return "El fragmento no pertenece a la categoría de almacenamiento."
    if (source["origen"], source["indice"]) != (record["origen"], record["indice"]):
        return "El origen o el índice no coincide con el registro del corpus."
    if source["cita"] not in str(record["text"]):
        return "La cita no aparece literalmente en el fragmento."
    return None


def source_rejection(source: Source, corpus: dict[str, Metadata]) -> str | None:
    if reason := provenance_rejection(source, corpus):
        return reason
    terms = set(normalize_terms(source["cita"]))
    if not (
        terms & {"verifica", "identifica", "libera", "estima"}
        and terms & {"espacio", "crecimiento", "agotar"}
        and terms & {"volumen", "montaje", "margen"}
    ):
        return "La cita no aporta una acción pertinente sobre capacidad de almacenamiento."
    return None


def relevant_source(source: Source, corpus: dict[str, Metadata]) -> bool:
    return source_rejection(source, corpus) is None


def consistent_projection(result: Projection, data: StorageData) -> bool:
    free, rate, window = data.libres_gb, data.crecimiento_gb_dia, data.intervencion_dias
    days, deficit = result["agotamiento_dias"], result["faltante_gb"]
    if free == 0:
        valid_days = days == 0
    elif rate == 0:
        valid_days = days is None
    else:
        valid_days = days is not None and isfinite(days) and isclose(days * rate, free)
    demand = rate * window
    return (
        valid_days and isfinite(deficit) and isfinite(demand)
        and isclose(deficit, max(0.0, demand - free))
    )


def rejection_reason(
    contribution: Contribution, corpus: dict[str, Metadata], data: StorageData,
) -> str | None:
    result = contribution["resultado"]
    if result is None:
        return "El especialista no devolvió un resultado."
    if contribution["agente"] == "investigador":
        if not (
            isinstance(result.get("id"), str) and isinstance(result.get("origen"), str)
            and isinstance(result.get("indice"), int) and isinstance(result.get("cita"), str)
        ):
            return "La fuente no contiene identificador, origen, índice y cita válidos."
        reason = source_rejection(result, corpus)
        if reason is None and contribution.get("objetivo") == "mitigacion" and not supports_mitigation(result):
            return "La fuente no documenta acciones aprobadas ni ampliación de capacidad."
        return reason
    if not (
        "agotamiento_dias" in result
        and (result["agotamiento_dias"] is None or isinstance(result["agotamiento_dias"], (int, float)))
        and isinstance(result.get("faltante_gb"), (int, float))
    ):
        return "La proyección no contiene los campos de agotamiento y faltante válidos."
    if not consistent_projection(result, data):
        return "La proyección no coincide con los valores de entrada o no es finita."
    return None


def numeric_output(value: object) -> bool:
    if type(value) not in (float, int):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def build_graph(
    search: Search, corpus: dict[str, Metadata], select: SelectSource,
    *, max_delegations: int = 4, checkpointer=None, review_node=None, synthesis_guard=None,
):
    if max_delegations < 0:
        raise ValueError("El límite de delegaciones debe ser no negativo.")
    investigate = build_researcher(search, corpus, select)

    def validate_input(state: ResearchState) -> dict:
        topic, data = state.get("tema"), state.get("datos")
        if not isinstance(topic, str) or not topic.strip():
            return {"entrada_invalida": True, "datos": None}
        try:
            data = StorageData.model_validate(data.model_dump() if isinstance(data, StorageData) else data)
        except ValidationError:
            return {"entrada_invalida": True, "datos": None}
        return {"entrada_invalida": False, "datos": data}

    def failure_at(
        state: ResearchState, index: int, agent: Specialist, kind: FailureKind, retryable: bool,
        reason: str | None = None,
    ) -> Failure:
        return {
            "agente": agent, "tipo": kind, "recuperable": retryable,
            "contribucion_indice": index,
            "intento": 1 + sum(item["agente"] == agent for item in state["contribuciones"][:index]),
            "motivo": reason or FAILURE_MESSAGES[kind],
        }

    def failed_attempt(state: ResearchState, kind: FailureKind, retryable: bool, reason: str | None = None) -> dict:
        task = state["delegacion"]
        failure = failure_at(state, len(state["contribuciones"]), task["agente"], kind, retryable, reason)
        return {"contribuciones": [{**task, "resultado": None}], "fallos": [failure]}

    def failures_for(state: ResearchState, agent: Specialist, *, mitigation: bool = False) -> list[Failure]:
        return [
            item for item in state["fallos"]
            if item["agente"] == agent
            and (state["contribuciones"][item["contribucion_indice"]].get("objetivo") == "mitigacion") == mitigation
        ]

    def accepted(state: ResearchState, agent: Specialist, *, mitigation: bool = False):
        for evaluation in reversed(state["validaciones"]):
            index = evaluation["contribucion_indice"]
            item = state["contribuciones"][index]
            if (evaluation["estado"] == "aceptada" and item["agente"] == agent
                    and (item.get("objetivo") == "mitigacion") == mitigation):
                return index, item
        return None

    def evidence_for(state: ResearchState) -> tuple[int, Source] | None:
        source = accepted(state, "investigador")
        return (source[0], source[1]["resultado"]) if source else None

    def validate(state: ResearchState) -> dict:
        index = len(state["contribuciones"]) - 1
        contribution = state["contribuciones"][index]
        failure = state["fallos"][-1] if state["fallos"] else None
        if failure and failure["contribucion_indice"] != index:
            failure = None
        reason = failure["motivo"] if failure else rejection_reason(contribution, corpus, state["datos"])
        if (
            reason is None and contribution["agente"] == "investigador"
            and requests_exact_reserve(state["tema"]) and not supports_exact_reserve(contribution["resultado"])
        ):
            reason = "La cita no establece el mínimo explícito en GB solicitado."
        if reason is None and contribution["agente"] == "analista":
            evidence = evidence_for(state)
            expected = assess_window(state["datos"], contribution["resultado"], evidence) if evidence else None
            assessment = contribution.get("evaluacion_plazo")
            if assessment != expected or (evidence and assessment["evidencia_indice"] != evidence[0]):
                reason = "La evaluación del plazo no corresponde a la evidencia aceptada o a la proyección."
        evaluation: ValidationResult = {
            "contribucion_indice": index,
            "agente": contribution["agente"],
            "estado": "aceptada" if reason is None else "rechazada",
            "motivo": reason,
        }
        update = {"validaciones": [evaluation]}
        if reason and failure is None:
            update["fallos"] = [failure_at(state, index, contribution["agente"], "validacion", True, reason)]
        return update

    def supervisor(state: ResearchState) -> dict:
        if state["entrada_invalida"]:
            return {"delegacion": None, "pendientes": [], "limite_alcanzado": False, "conflicto": None}
        evidence = evidence_for(state)
        analysis = accepted(state, "analista")
        projection = analysis[1]["resultado"] if analysis else None
        assessment = analysis[1].get("evaluacion_plazo") if analysis else None
        history = state["contribuciones"]
        attempts = Counter(item["agente"] for item in history if item.get("objetivo") != "mitigacion")
        mitigation_attempted = any(item.get("objetivo") == "mitigacion" for item in history)
        mitigation_failures = failures_for(state, "investigador", mitigation=True)
        retry_mitigation = (
            len(mitigation_failures) == 1 and mitigation_failures[0]["recuperable"]
            and mitigation_failures[0]["tipo"] in TECHNICAL_RETRIES
        )
        mitigation = accepted(state, "investigador", mitigation=True)
        conflict: Conflict | None = None
        if analysis and projection["agotamiento_dias"] is not None:
            if projection["agotamiento_dias"] <= state["datos"].intervencion_dias:
                conflict = {
                    "tipo": "agotamiento_antes_o_durante_intervencion",
                    "estado": "mitigacion_documentada" if mitigation else "sin_mitigacion_verificada",
                    "proyeccion_indice": analysis[0],
                    "evidencia_indice": assessment["evidencia_indice"] if assessment else None,
                    "mitigacion_indice": mitigation[0] if mitigation else None,
                }

        missing: dict[Specialist, str] = {}
        if evidence is None:
            missing["investigador"] = RESERVE_CORRECTION if requests_exact_reserve(state["tema"]) else SOURCE_CORRECTION
        if projection is None:
            missing["analista"] = ANALYSIS_CORRECTION
        elif evidence and (not assessment or assessment["evidencia_indice"] != evidence[0]):
            missing["analista"] = CONTEXT_CORRECTION
        elif (
            conflict and assessment and assessment["criterio"] == "contrastar_ventana"
            and (not mitigation_attempted or retry_mitigation)
        ):
            if len(history) >= max_delegations:
                return {
                    "pendientes": [MITIGATION_CORRECTION], "limite_alcanzado": True,
                    "conflicto": conflict, "delegacion": None,
                }
            conflict["estado"] = "pendiente"
            return {
                "delegacion": {"agente": "investigador", "correccion": MITIGATION_CORRECTION,
                               "objetivo": "mitigacion"},
                "pendientes": [MITIGATION_CORRECTION], "limite_alcanzado": False,
                "conflicto": conflict,
            }

        if conflict and mitigation_attempted and not mitigation and not missing:
            limit_reached = len(history) >= max_delegations
            return {
                "pendientes": [MITIGATION_CORRECTION] if limit_reached else [],
                "limite_alcanzado": limit_reached,
                "conflicto": conflict,
                "delegacion": None,
            }
        limit_reached = bool(missing) and len(history) >= max_delegations
        candidates = []
        for agent in missing:
            failures = failures_for(state, agent)
            if len(failures) < 2 and (not failures or failures[-1]["recuperable"]):
                candidates.append(agent)
        if not candidates or limit_reached:
            return {
                "pendientes": list(missing.values()), "limite_alcanzado": limit_reached,
                "conflicto": conflict, "delegacion": None,
            }

        agent = min(candidates, key=lambda name: attempts[name])
        correction = missing[agent] if attempts[agent] else None
        failures = failures_for(state, agent)
        if failures and failures[-1]["tipo"] in TECHNICAL_RETRIES:
            correction = history[failures[-1]["contribucion_indice"]]["correccion"]
        return {
            "delegacion": {"agente": agent, "correccion": correction},
            "pendientes": list(missing.values()),
            "limite_alcanzado": False,
            "conflicto": conflict,
        }

    def route(state: ResearchState) -> Literal["investigador", "analista", "sintesis"]:
        delegation = state["delegacion"]
        return delegation["agente"] if delegation else "sintesis"

    async def researcher(state: ResearchState) -> dict:
        task = state["delegacion"]
        try:
            async with timeout(65):
                result = await investigate(state["tema"], task["correccion"])
        except OPERATIONAL_ERRORS as error:
            return failed_attempt(state, *classify(error))
        if result is None:
            return failed_attempt(state, "sin_resultados", True)
        if not (
            isinstance(result, dict) and isinstance(result.get("id"), str)
            and isinstance(result.get("origen"), str) and type(result.get("indice")) is int
            and isinstance(result.get("cita"), str)
        ):
            return failed_attempt(state, "salida_malformada", True)
        if reason := provenance_rejection(result, corpus):
            return failed_attempt(state, "validacion", True, reason)
        result = {key: result[key] for key in ("id", "origen", "indice", "cita")}
        return {"contribuciones": [{**task, "resultado": result}]}

    def analyst(state: ResearchState) -> dict:
        task = state["delegacion"]
        previous = accepted(state, "analista")
        try:
            result = previous[1]["resultado"] if previous else analyze(state["datos"], task["correccion"])
        except OPERATIONAL_ERRORS as error:
            return failed_attempt(state, *classify(error))
        if result is None:
            return failed_attempt(state, "sin_resultados", True)
        if not (
            isinstance(result, dict) and "agotamiento_dias" in result
            and (result["agotamiento_dias"] is None or numeric_output(result["agotamiento_dias"]))
            and numeric_output(result.get("faltante_gb"))
        ):
            return failed_attempt(state, "salida_malformada", True)
        result = {key: result[key] for key in ("agotamiento_dias", "faltante_gb")}
        evidence = evidence_for(state)
        contribution: Contribution = {**task, "resultado": result}
        if result is not None and evidence is not None:
            contribution["evaluacion_plazo"] = assess_window(state["datos"], result, evidence)
        return {"contribuciones": [contribution]}

    def synthesize(state: ResearchState) -> dict:
        if synthesis_guard is not None:
            synthesis_guard(state)
        if state["entrada_invalida"]:
            return {"messages": [AIMessage(
                "No se inició el análisis. Indicá un tema y valores finitos y no negativos "
                "para el espacio libre, el crecimiento diario y el plazo de intervención."
            )]}
        evidence = evidence_for(state)
        source = evidence[1] if evidence else None
        analysis = accepted(state, "analista")
        projection = analysis[1]["resultado"] if analysis else None
        assessment = analysis[1].get("evaluacion_plazo") if analysis else None
        paragraphs = []
        if source:
            paragraphs.append(
                f"**Recomendación del corpus** ({source['origen']}, fragmento {source['indice']})\n\n"
                f"> {source['cita']}"
            )
        if projection:
            days = projection["agotamiento_dias"]
            exhaustion = ("Sin agotamiento con la tasa indicada." if days is None
                          else f"Agotamiento en {days:g} días.")
            data = state["datos"]
            window = data.intervencion_dias
            remaining = max(0.0, data.libres_gb - data.crecimiento_gb_dia * window)
            paragraphs.append(
                f"**Proyección con los datos del usuario y crecimiento constante**\n\n{exhaustion} "
                f"Quedan {remaining:g} GB libres al intervenir. "
                f"Faltante al día {window:g} de {projection['faltante_gb']:g} GB."
            )
            if assessment and assessment["criterio"] == "contrastar_ventana":
                comparison = (
                    f"El Analista contrastó la ventana con el criterio de {source['origen']}, "
                    f"fragmento {source['indice']} ({source['id']})."
                )
                if assessment["relacion"] == "antes_del_agotamiento":
                    comparison += " La intervención prevista llega antes del agotamiento proyectado."
                paragraphs.append(comparison)
        if source is None:
            failures = failures_for(state, "investigador")
            if failures and failures[-1]["tipo"] not in {"sin_resultados", "validacion"}:
                paragraphs.append("La investigación no pudo completarse. No hay una recomendación documental verificada.")
            else:
                paragraphs.append("No hay evidencia documental pertinente validada para fundamentar una recomendación.")
                if requests_exact_reserve(state["tema"]):
                    paragraphs.append("El corpus consultado no respalda una reserva mínima exacta en GB.")
        conflict = state["conflicto"]
        if conflict:
            paragraphs.append(
                "**Conflicto de plazo**\n\nCon los datos del usuario, el espacio se agota "
                "antes de la intervención prevista o al llegar a ella."
            )
            if conflict["mitigacion_indice"] is not None:
                mitigation = state["contribuciones"][conflict["mitigacion_indice"]]["resultado"]
                paragraphs.append(
                    f"**Mitigación documentada** ({mitigation['origen']}, fragmento {mitigation['indice']})\n\n"
                    f"> {mitigation['cita']}\n\n"
                    "La fuente no cuantifica cuánto se recuperaría ni cuándo. El conflicto de plazo sigue abierto."
                )
            else:
                paragraphs.append("No se verificó una mitigación que permita sostener esa ventana.")
        unresolved = []
        analysis_pending = projection is None or CONTEXT_CORRECTION in state["pendientes"]
        for agent, needed in (("investigador", source is None), ("analista", analysis_pending)):
            failures = failures_for(state, agent) if needed else []
            if failures:
                unresolved.append(f"- {agent.capitalize()}. {failures[-1]['motivo']}")
        mitigation_failures = failures_for(state, "investigador", mitigation=True)
        if conflict and conflict["mitigacion_indice"] is None and mitigation_failures:
            unresolved.append(f"- Búsqueda de mitigación. {mitigation_failures[-1]['motivo']}")
        if unresolved:
            paragraphs.append("**Limitaciones de la ejecución**\n\n" + "\n".join(unresolved))
        if state["limite_alcanzado"]:
            pending = "\n".join(f"- {item}" for item in state["pendientes"])
            paragraphs.append(
                f"Se alcanzó el límite de {max_delegations} delegaciones. "
                f"Quedó pendiente verificar lo siguiente.\n\n{pending}"
            )
        elif state["pendientes"]:
            paragraphs.append("**Pendiente de verificar**\n\n" + "\n".join(f"- {item}" for item in state["pendientes"]))
        return {"messages": [AIMessage(content="\n\n".join(paragraphs))]}

    graph = StateGraph(ResearchState)
    graph.add_node("entrada", validate_input)
    graph.add_node("supervisor", supervisor)
    graph.add_node("investigador", researcher)
    graph.add_node("analista", analyst)
    graph.add_node("Validation", validate)
    graph.add_node("sintesis", synthesize)
    graph.add_edge(START, "entrada")
    graph.add_edge("entrada", "supervisor")
    if review_node is None:
        graph.add_conditional_edges("supervisor", route)
    else:
        graph.add_node("revision", review_node)
        graph.add_conditional_edges("supervisor", route, {
            "investigador": "investigador", "analista": "analista", "sintesis": "revision",
        })
        graph.add_edge("revision", "sintesis")
    graph.add_edge("investigador", "Validation")
    graph.add_edge("analista", "Validation")
    graph.add_edge("Validation", "supervisor")
    graph.add_edge("sintesis", END)
    return graph.compile(checkpointer=checkpointer).with_config(recursion_limit=3 * max_delegations + 4 + int(review_node is not None))
