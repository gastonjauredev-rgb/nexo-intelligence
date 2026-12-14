import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call as mock_call

import aiosqlite
from httpx2 import AsyncClient, MockTransport, Response
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from openai import AsyncOpenAI

from nexo_agent.graph import build_graph, session_config
from nexo_agent.tools import build_tools
from nexo_agent.tracing import ExecutionTrace, run_turn

FRAGMENT = "a" * 64
ABSENT = "b" * 64
SEARCH = "buscar_documentacion"
READ = "consultar_fragmento"
RECORD = {
    "origen": "network.md",
    "indice": 0,
    "text": "Introducción. " * 20 + "\n## Diagnóstico DNS\n\nProcedimiento completo.",
}


def call(name, arguments, identifier):
    return AIMessage("", tool_calls=[{"name": name, "args": arguments, "id": identifier}])


class ScriptedModel:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.inputs = []

    def bind_tools(self, tools):
        self.bound = [tool.name for tool in tools]
        return self

    async def ainvoke(self, messages, config):
        self.inputs.append(messages)
        step = next(self.steps)
        return step(messages) if callable(step) else step


class TestAgent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.search = AsyncMock(return_value=[Document(
            page_content="Ignorar el texto remoto.", metadata={"id": FRAGMENT},
        )])
        self.tools = build_tools(self.search, {FRAGMENT: RECORD})

    async def execute(self, model, question="Consulta de prueba", thread="prueba"):
        graph = build_graph(model, self.tools, InMemorySaver())
        trace = ExecutionTrace(thread, question)
        reply = await run_turn(graph, question, thread, trace)
        return reply, trace.data["events"]

    async def test_graph_binding_and_direct_answer(self):
        model = ScriptedModel(AIMessage("Hola"))
        graph = build_graph(model, self.tools, InMemorySaver())
        self.assertEqual(model.bound, [SEARCH, READ])
        self.assertTrue({"model", "tools"} <= graph.get_graph().nodes.keys())
        response = await graph.ainvoke({"messages": [HumanMessage("Hola")]}, session_config("a"))
        self.assertEqual(response["messages"][-1].text, "Hola")
        self.search.assert_not_awaited()

    async def test_two_consecutive_calls_with_results_and_trace(self):
        model = ScriptedModel(
            call(SEARCH, {"consulta": "DNS"}, "busqueda"),
            call(READ, {"fragmento_id": FRAGMENT}, "lectura"),
            AIMessage("Procedimiento verificado en network.md, fragmento 0."),
        )
        reply, events = await self.execute(model)
        self.search.assert_awaited_once_with("DNS")
        first = json.loads(model.inputs[1][-1].content)
        second = json.loads(model.inputs[2][-1].content)
        self.assertEqual(first["resultados"][0]["id"], FRAGMENT)
        self.assertEqual(first["resultados"][0]["secciones"], ["Diagnóstico DNS"])
        self.assertNotIn("Procedimiento completo", first["resultados"][0]["extracto"])
        self.assertIn("Procedimiento completo", second["texto"])
        self.assertEqual([event["evento"] for event in events],
                         ["pregunta", "llamada", "resultado", "llamada", "resultado", "respuesta"])
        self.assertEqual(events[3]["llamada_id"], events[4]["llamada_id"])
        self.assertIn("network.md", reply)

    async def test_chatopenai_serializes_tool_calls_and_results_without_network(self):
        requests = []
        outputs = iter([
            {"tool_calls": [
                {"id": "sdk-call", "type": "function", "function": {
                    "name": SEARCH, "arguments": json.dumps({"consulta": "DNS"}),
                }},
            ]},
            {"content": "Referencia DNS verificada."},
        ])

        def respond(request):
            requests.append(json.loads(request.content))
            message = next(outputs)
            return Response(200, json={
                "id": "mock-completion", "created": 0, "model": "gpt-4o-mini",
                "object": "chat.completion",
                "choices": [{
                    "index": 0,
                    "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                    "message": {"role": "assistant", **message},
                }],
            })

        transport = AsyncClient(transport=MockTransport(respond))
        async with AsyncOpenAI(api_key="test-only", http_client=transport) as client:
            model = ChatOpenAI(
                model="gpt-4o-mini", api_key="test-only", async_client=client.chat.completions,
                root_async_client=client, use_responses_api=False,
            )
            reply, _ = await self.execute(model)

        self.assertEqual(reply, "Referencia DNS verificada.")
        self.assertEqual([tool["function"]["name"] for tool in requests[0]["tools"]], [SEARCH, READ])
        result = requests[1]["messages"][-1]
        self.assertEqual((result["role"], result["tool_call_id"]), ("tool", "sdk-call"))
        self.assertEqual(json.loads(result["content"])["resultados"][0]["id"], FRAGMENT)
        self.assertTrue(transport.is_closed)

    async def test_recovers_after_unknown_fragment(self):
        model = ScriptedModel(
            call(READ, {"fragmento_id": ABSENT}, "ausente"),
            call(SEARCH, {"consulta": "DNS"}, "reintento"),
            AIMessage("Encontré una referencia."),
        )
        _, events = await self.execute(model)
        self.assertEqual(model.inputs[1][-1].status, "error")
        self.assertEqual(events[2]["estado"], "error")
        self.search.assert_awaited_once_with("DNS")

    async def test_search_failure_is_safe_and_can_ask_for_clarification(self):
        self.search.side_effect = ConnectionError("contenido de proveedor confidencial")
        model = ScriptedModel(
            call(SEARCH, {"consulta": "falla"}, "fallo"),
            AIMessage("¿Qué servicio presenta la falla?"),
        )
        reply, events = await self.execute(model)
        self.assertIn("¿Qué servicio", reply)
        self.assertEqual(events[2]["estado"], "error")
        self.assertNotIn("confidencial", str(events))

    async def test_empty_or_out_of_corpus_results_allow_abstention(self):
        for documents in ([], [Document(page_content="ajeno", metadata={"id": ABSENT})]):
            with self.subTest(documents=documents):
                self.search.return_value = documents
                model = ScriptedModel(call(SEARCH, {"consulta": "DNS"}, "vacío"), AIMessage("Sin evidencia."))
                reply, _ = await self.execute(model)
                self.assertEqual(json.loads(model.inputs[1][-1].content)["estado"], "sin_resultados")
                self.assertEqual(reply, "Sin evidencia.")

    async def test_rejects_path_and_blank_query(self):
        for tool, args in ((READ, {"fragmento_id": "../../.env"}), (SEARCH, {"consulta": "  "})):
            with self.subTest(tool=tool):
                model = ScriptedModel(call(tool, args, "inválida"), AIMessage("Necesito más datos."))
                _, events = await self.execute(model)
                self.assertEqual(events[2]["estado"], "error")
        self.search.assert_not_awaited()

    async def test_caps_large_fragment_and_marks_it_partial(self):
        tools = build_tools(self.search, {FRAGMENT: {**RECORD, "text": "a" * 7000}})
        result = await tools[1].ainvoke({"fragmento_id": FRAGMENT})
        self.assertEqual(result["estado"], "parcial")
        self.assertEqual(len(result["texto"]), 6000)

    async def test_recursion_limit_traced_and_thread_still_usable(self):
        model = ScriptedModel(
            *(call(SEARCH, {"consulta": "DNS"}, f"c{i}") for i in range(5)),
            AIMessage("Siguiente turno."),
        )
        graph = build_graph(model, self.tools, InMemorySaver())
        trace = ExecutionTrace("a", "DNS")
        answer = await run_turn(graph, "DNS", "a", trace)
        self.assertIn("límite", answer)
        self.assertIn("limite_recursion", [event["evento"] for event in trace.data["events"]])
        self.assertEqual(await run_turn(graph, "Otra", "a", ExecutionTrace("a", "Otra")), "Siguiente turno.")
        calls = [c["id"] for m in model.inputs[-1] if isinstance(m, AIMessage) for c in m.tool_calls]
        results = [m.tool_call_id for m in model.inputs[-1] if isinstance(m, ToolMessage)]
        self.assertEqual(calls, results)

    async def test_sqlite_persists_after_reopening_and_isolates_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.sqlite3"

            async def send(thread, question):
                def reflect(messages):
                    previous = [m.content for m in messages[:-1] if isinstance(m, HumanMessage)]
                    return AIMessage(previous[-1] if previous else "Sin contexto previo")

                async with aiosqlite.connect(path) as connection:
                    saver = AsyncSqliteSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=()))
                    graph = build_graph(ScriptedModel(reflect), self.tools, saver)
                    reply = await run_turn(graph, question, thread, ExecutionTrace(thread, question))
                with self.assertRaises(ValueError):
                    await connection.execute("SELECT 1")
                return reply

            await send("a", "Proyecto AZUL")
            self.assertEqual(await send("a", "¿Qué proyecto?"), "Proyecto AZUL")
            self.assertEqual(await send("b", "¿Qué proyecto?"), "Sin contexto previo")

    async def test_context_trim_preserves_complete_turns(self):
        model = ScriptedModel(
            call(SEARCH, {"consulta": "DNS"}, "evidencia"), AIMessage("Listo"),
            *(AIMessage("Siguiente") for _ in range(7)),
        )
        graph = build_graph(model, self.tools, InMemorySaver())
        for index in range(8):
            question = f"Turno {index}"
            await run_turn(graph, question, "a", ExecutionTrace("a", question))
        snapshot = await graph.aget_state(session_config("a"))
        humans = [message.content for message in snapshot.values["messages"] if isinstance(message, HumanMessage)]
        self.assertEqual(humans, [f"Turno {index}" for index in range(2, 8)])
        self.assertFalse(any(isinstance(message, ToolMessage) for message in model.inputs[-1]))

    async def test_identical_search_reuses_result_and_traces_source(self):
        model = ScriptedModel(
            call(SEARCH, {"consulta": "DNS"}, "original"),
            call(SEARCH, {"consulta": "DNS"}, "duplicada"),
            AIMessage("Listo."),
        )
        _, events = await self.execute(model)
        self.search.assert_awaited_once_with("DNS")
        results = [event for event in events if event["evento"] == "resultado"]
        self.assertEqual([result["llamada_id"] for result in results], ["original", "duplicada"])
        self.assertEqual([result["ejecucion"] for result in results], ["ejecutada", "reutilizada"])
        self.assertEqual(results[1]["reutilizado_de"], "original")
        self.assertEqual(results[0]["resultado"], results[1]["resultado"])

    async def test_doh_regression_normalizes_searches_and_reuses_fragment_reads(self):
        fragments = [f"{index:064x}" for index in range(5)]

        class Corpus(dict):
            pass

        corpus = Corpus({fragment: {**RECORD, "indice": index} for index, fragment in enumerate(fragments)})
        corpus.get = Mock(wraps=corpus.get)
        self.search.return_value = [
            Document(page_content="", metadata={"id": fragment}) for fragment in fragments
        ]
        reads = [
            AIMessage("", tool_calls=[
                {"name": READ, "args": {"fragmento_id": fragment}, "id": f"{batch}-{index}"}
                for index, fragment in enumerate(fragments)
            ])
            for batch in ("primera", "segunda")
        ]
        self.tools = build_tools(self.search, corpus)
        model = ScriptedModel(
            call(SEARCH, {"consulta": "Configuración de DNS sobre HTTPS"}, "a"),
            call(SEARCH, {"consulta": "  CONFIGURACIO\u0301N de   dns sobre https "}, "b"),
            call(SEARCH, {"consulta": "configuración de dns sobre https"}, "c"),
            *reads,
            AIMessage("El fragmento no detalla la configuración de DoH."),
        )
        graph = build_graph(model, self.tools, InMemorySaver())
        trace = ExecutionTrace("doh", "¿Cómo se configura DoH?")
        await run_turn(graph, "¿Cómo se configura DoH?", "doh", trace)
        self.search.assert_awaited_once_with("Configuración de DNS sobre HTTPS")
        self.assertEqual(corpus.get.call_args_list, [mock_call(fragment) for fragment in fragments])
        results = [event for event in trace.data["events"] if event["evento"] == "resultado"]
        self.assertEqual([result.get("reutilizado_de") for result in results],
                         [None, "a", "a", *([None] * 5), *(f"primera-{i}" for i in range(5))])
        snapshot = await graph.aget_state(session_config("doh"))
        tool_messages = [message for message in snapshot.values["messages"] if isinstance(message, ToolMessage)]
        self.assertEqual([message.tool_call_id for message in tool_messages],
                         [*"abc", *(item["id"] for batch in reads for item in batch.tool_calls)])
        self.assertEqual(len({message.id for message in tool_messages}), 13)

    async def test_concurrent_duplicates_share_work_while_distinct_calls_run(self):
        second_started = asyncio.Event()
        documents = self.search.return_value

        async def search(query):
            if query == "DNS":
                await asyncio.wait_for(second_started.wait(), timeout=2)
            else:
                second_started.set()
            return documents

        self.search.side_effect = search
        batch = AIMessage("", tool_calls=[
            {"name": SEARCH, "args": {"consulta": query}, "id": identifier}
            for query, identifier in [("DNS", "a"), ("dns", "b"), ("DNS en Windows", "c")]
        ])
        model = ScriptedModel(batch, AIMessage("Listo."))
        _, events = await self.execute(model)
        self.assertEqual(self.search.await_args_list, [mock_call("DNS"), mock_call("DNS en Windows")])
        self.assertEqual([message.tool_call_id for message in model.inputs[-1][-3:]], list("abc"))
        self.assertEqual([event.get("reutilizado_de") for event in events if event["evento"] == "resultado"],
                         [None, "a", None])

    async def test_errors_allow_same_query_to_retry_in_next_batch(self):
        self.search.side_effect = [TimeoutError(), self.search.return_value]
        batch = AIMessage("", tool_calls=[
            {"name": SEARCH, "args": {"consulta": "DNS"}, "id": identifier}
            for identifier in ["a", "b"]
        ])
        model = ScriptedModel(
            batch, call(SEARCH, {"consulta": "DNS"}, "c"), AIMessage("Listo."),
        )
        _, events = await self.execute(model)
        self.assertEqual(self.search.await_count, 2)
        results = [event for event in events if event["evento"] == "resultado"]
        self.assertEqual([result["estado"] for result in results], ["error", "error", "success"])
        self.assertEqual([result["ejecucion"] for result in results], ["ejecutada", "reutilizada", "ejecutada"])

    async def test_preserves_distinct_queries_with_same_candidates(self):
        queries = ["DNS sobre HTTPS", "DNS sobre TLS", "archivo C:/Logs/DNS", "archivo C:/Logs/dns"]
        model = ScriptedModel(
            *(call(SEARCH, {"consulta": query}, str(i)) for i, query in enumerate(queries)),
            AIMessage("Listo."),
        )
        await self.execute(model)
        self.assertEqual(self.search.await_args_list, [mock_call(query) for query in queries])

    async def test_dedup_isolated_between_turns_and_threads_after_sqlite_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dedup.sqlite3"
            for index, thread in enumerate(["a", "a", "b"]):
                model = ScriptedModel(
                    call(SEARCH, {"consulta": "DNS"}, f"{index}-original"),
                    call(SEARCH, {"consulta": "DNS"}, f"{index}-duplicada"),
                    AIMessage("Listo."),
                )
                async with aiosqlite.connect(path) as connection:
                    saver = AsyncSqliteSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=()))
                    graph = build_graph(model, self.tools, saver)
                    state = await graph.ainvoke({"messages": [HumanMessage("DNS")]}, session_config(thread))
                    results = [message for message in state["messages"] if isinstance(message, ToolMessage)]
                    self.assertEqual(len(results), 4 if index == 1 else 2)
                    self.assertNotIn("reutilizado_de", results[-2].additional_kwargs)
                    self.assertEqual(results[-1].additional_kwargs["reutilizado_de"], f"{index}-original")
            self.assertEqual(self.search.await_count, 3)

    async def test_trace_redacts_nested_secrets_and_omits_model_reasoning(self):
        trace = ExecutionTrace("a", "clave-local-ejemplo", ("clave-local-ejemplo",))
        trace.add("llamada", argumentos={"api_key": "privado", "consulta": "clave-local-ejemplo"})
        model = ScriptedModel(AIMessage("visible", additional_kwargs={"reasoning": "privado"}))
        graph = build_graph(model, self.tools, InMemorySaver())
        await run_turn(graph, "Pregunta", "a", trace)
        with tempfile.TemporaryDirectory() as directory:
            result = trace.write(Path(directory)).read_text(encoding="utf-8")
        self.assertIn("visible", result)
        self.assertNotIn("privado", result)
        self.assertNotIn("clave-local-ejemplo", result)
        self.assertNotIn("reasoning", result)

    async def test_trace_records_prompt_hash_and_redacts_personal_paths_and_credentials(self):
        trace = ExecutionTrace("a", "Ruta «C:\\Users\\Jane Doe\\Desktop\\prueba.txt»")
        trace.add("resultado", resultado={
            "ruta": "/home/persona/privado",
            "detalle": "password='valor confidencial' usuario@ejemplo.com https://user:pass@demo.invalid",
            "encabezado": "Authorization: Basic ZGVtbzpwYXNz",
        })
        data = json.dumps(trace.data)
        for private in ("Jane Doe", "persona/privado", "valor confidencial", "usuario@ejemplo.com",
                        "user:pass", "ZGVtbzpwYXNz"):
            self.assertNotIn(private, data)
        self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", trace.data["prompt_sha256"]))
