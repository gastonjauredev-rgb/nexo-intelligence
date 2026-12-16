import asyncio
import multiprocessing
import os
import socket
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import tiktoken
from tiktoken.registry import get_encoding
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from redis.exceptions import RedisError

from nexo_api.core.config import RedisSettings
from nexo_api.core.redis import open_redis
from nexo_api.graph import InvalidCheckpoint, ResearchSaver, _channel, open_saver, thread_config
from nexo_api.schemas.tasks import Decision, Review, Status, Task, TaskInput
from nexo_api.services.runtime import build_local_graph, open_runtime
from nexo_research.demo import DEMO_TOPIC, RESERVE_TOPIC
from nexo_research.state import ResearchState, StorageData
from tests.test_task_persistence import DATA, compose, settings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def worker_tokenizer(monkeypatch):
    # Reproducir el proceso independiente aunque otra suite haya instalado test-bytes.
    monkeypatch.setattr(tiktoken, "get_encoding", get_encoding)


@pytest.mark.parametrize("invalid", [
    {"lc": 2, "type": "constructor", "id": ["unknown"], "kwargs": {}},
    {**DATA.datos.model_dump(), "libres_gb": float("nan")},
    {**DATA.datos.model_dump(), "secret": "private"},
    {"crecimiento_gb_dia": -1},
])
def test_invalid_checkpoint(invalid):
    for reading in (True, False):
        with pytest.raises(InvalidCheckpoint) as exc:
            _channel("datos", invalid, reading=reading)
        assert "private" not in str(exc.value)


async def test_unavailable():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = RedisSettings(_env_file=None, host="127.0.0.1", port=sock.getsockname()[1], timeout=1)
        with pytest.raises(RedisError):
            async with open_saver(config):
                pytest.fail("No hay Redis en este puerto")


async def test_setup_failure_closes_client():
    client = AsyncMock()
    with patch("nexo_api.graph.Redis", return_value=client), patch.object(
        ResearchSaver, "asetup", side_effect=RedisError(),
    ):
        with pytest.raises(RedisError):
            async with open_saver(RedisSettings(_env_file=None)):
                pytest.fail("El inicio debía fallar")
        client.__aexit__.assert_awaited_once()


async def test_bad_write_and_normal_close(compose):
    config = settings(compose)
    cfg = thread_config(uuid4())
    async with open_redis(config) as client:
        baseline = len(await client.client_list())
        async with open_saver(config) as saver:
            assert len(await client.client_list()) > baseline
            with pytest.raises(InvalidCheckpoint):
                await saver.aput_writes(cfg, [("datos", {"libres_gb": -1})], str(uuid4()))
            assert await saver.aget_tuple(cfg) is None
        assert len(await client.client_list()) == baseline


async def test_history_recreation_and_isolation(compose):
    config = settings(compose)
    tasks = [
        Task(status=Status.RUNNING, input=TaskInput(
            tema=f"{DEMO_TOPIC} Volumen {i}", datos=StorageData(
                libres_gb=120+i, crecimiento_gb_dia=15, intervencion_dias=10,
            ),
        )) for i in range(5)
    ]
    missing = Task(status=Status.RUNNING, input=TaskInput(tema=RESERVE_TOPIC, datos=DATA.datos))
    async with open_runtime(config) as execute:
        outputs = await asyncio.gather(*(execute(t) for t in tasks))
        assert isinstance(await execute(missing), Review)
        for i, task in enumerate(tasks):
            review = outputs[i]
            assert isinstance(review, Review)
            paused = await execute.graph.aget_state(thread_config(task.thread_id))
            assert paused.next == ("revision",) and paused.interrupts
            assert len(paused.values["messages"]) == 1
            decision = Decision(approved=True, job_id=task.job_id, thread_id=task.thread_id,
                                checkpoint_id=review.checkpoint_id, interrupt_id=review.interrupt_id)
            outputs[i] = await execute(task.model_copy(update={"review": review, "decision": decision}))
        with pytest.raises(ValueError, match="progreso"):
            await execute(tasks[0])
        for status in (Status.DONE, Status.FAILED, Status.REJECTED):
            with pytest.raises(ValueError, match="en curso"):
                await execute(tasks[0].model_copy(update={"status": status}))

    async with open_saver(config) as saver:
        originals = []
        for task in tasks:
            item = await saver.aget_tuple(thread_config(task.thread_id))
            values = item.checkpoint["channel_values"]
            assert values["contribuciones"][0]["resultado"], (values["tema"], values.get("fallos"))
            originals.append(values)

    async with open_redis(config) as client:
        assert {"checkpoint", "checkpoint_write"} <= set(await client.execute_command("FT._LIST"))
        assert not await client.exists(f"nexo:pe7:task:{tasks[0].job_id}")
        keys = [k async for k in client.scan_iter(match=f"checkpoint:{tasks[0].thread_id}:*")]
        assert len(keys) > 3
        raw = [await client.execute_command("JSON.GET", key) for key in keys]
        assert any("libres_gb" in value for value in raw)
        assert not any("StorageData" in value for value in raw)

    before = compose("ps", "-q", "redis")
    compose("up", "-d", "--wait", "--force-recreate", "redis")
    assert before and compose("ps", "-q", "redis") != before
    async with open_saver(settings(compose)) as saver:
        await saver.asetup()
        graph = await asyncio.to_thread(build_local_graph, saver)
        assert graph.checkpointer is saver
        for i, task in enumerate(tasks):
            cfg = thread_config(task.thread_id)
            snapshot = await graph.aget_state(cfg)
            state = snapshot.values
            assert state["contribuciones"] == originals[i]["contribuciones"]
            assert not snapshot.next and not snapshot.interrupts
            assert state["tema"] == task.input.tema
            assert isinstance(state["datos"], StorageData) and state["datos"] == task.input.datos
            question, answer = state["messages"]
            assert isinstance(question, HumanMessage) and question.content == task.input.tema
            assert isinstance(answer, AIMessage) and answer.content == outputs[i]
            evidence, analysis, mitigation = state["contribuciones"]
            assert evidence["resultado"]["origen"] == "storage.md" and evidence["resultado"]["cita"]
            assert analysis["resultado"]["faltante_gb"] == 30-i
            assert analysis["evaluacion_plazo"]["evidencia_indice"] == 0
            assert mitigation["objetivo"] == "mitigacion"
            assert state["conflicto"]["mitigacion_indice"] == 2
            assert [v["contribucion_indice"] for v in state["validaciones"]] == [0, 1, 2]
            assert all(v["estado"] == "aceptada" for v in state["validaciones"])
            history = [s async for s in graph.aget_state_history(cfg)]
            assert all(s.config["configurable"]["thread_id"] == str(task.thread_id) for s in history)
            assert all(s.values.get("tema", task.input.tema) == task.input.tema for s in history)
            decisions = [s.values["delegacion"]["agente"] for s in reversed(history)
                         if s.next in (("analista",), ("investigador",))]
            assert decisions == ["investigador", "analista", "investigador"]
            print("history", task.thread_id, len(history), analysis["resultado"]["faltante_gb"])
        partial = (await graph.aget_state(thread_config(missing.thread_id))).values
        assert partial["limite_alcanzado"] and partial["pendientes"]
        assert [f["intento"] for f in partial["fallos"]] == [1, 2]
        assert partial["contribuciones"][-1]["correccion"]
        assert not (await graph.aget_state(thread_config(uuid4()))).values


async def test_resume_between_real_nodes(compose):
    config = settings(compose)
    cfg = thread_config(uuid4())
    async with open_saver(config) as saver:
        graph = await asyncio.to_thread(build_local_graph, saver)
        await graph.ainvoke(
            {"tema": DATA.tema, "datos": DATA.datos, "messages": [HumanMessage(DATA.tema)]},
            config=cfg, interrupt_after=["analista"], durability="sync",
        )
        progress = await graph.aget_state(cfg)
        assert progress.next == ("Validation",)
        assert len(progress.values["contribuciones"]) == 2
    async with open_saver(config) as saver:
        graph = await asyncio.to_thread(build_local_graph, saver)
        result = await graph.ainvoke(None, config=cfg, durability="sync")
        assert result["contribuciones"][:2] == progress.values["contribuciones"]
        assert len(result["contribuciones"]) == 3
        assert sum([s.next == ("analista",) async for s in graph.aget_state_history(cfg)]) == 1
        assert (await graph.aget_state(cfg)).next == ("revision",)
        assert result["__interrupt__"]


def experimental_graph(saver, client, key):
    async def first(state):
        await client.incr(key)
        return {"messages": [HumanMessage("prueba")]}

    def pause(state):
        decision = interrupt({"days": state["datos"].intervencion_dias})
        return {"messages": [AIMessage(str(decision))]}

    graph = StateGraph(ResearchState)
    graph.add_node("first", first)
    graph.add_node("pause", pause)
    graph.add_edge(START, "first")
    graph.add_edge("first", "pause")
    graph.add_edge("pause", END)
    return graph.compile(checkpointer=saver)


def resume_child(config, cfg, key, checkpoint_id, interrupt_id):
    async def resume():
        async with open_saver(config) as saver, open_redis(config) as client:
            graph = experimental_graph(saver, client, key)
            progress = await graph.aget_state(cfg)
            assert progress.config["configurable"]["checkpoint_id"] == checkpoint_id
            assert progress.interrupts[0].id == interrupt_id
            assert isinstance(progress.values["datos"], StorageData)
            result = await graph.ainvoke(Command(resume=True), cfg, durability="sync")
            assert result["messages"][-1].content == "True"
            print("resumed", os.getpid(), interrupt_id)
    asyncio.run(resume())


async def test_experimental_interrupt_new_process(compose):
    config = settings(compose)
    thread = uuid4()
    cfg = thread_config(thread)
    key = f"probe:{thread}"
    async with open_saver(config) as saver, open_redis(config) as client:
        graph = experimental_graph(saver, client, key)
        await graph.ainvoke({"datos": DATA.datos}, cfg, durability="sync")
        state = await graph.aget_state(cfg)
        assert state.next == ("pause",)
        checkpoint_id = state.config["configurable"]["checkpoint_id"]
        interrupt_id = state.interrupts[0].id
        print("paused", os.getpid(), thread, checkpoint_id, interrupt_id)
    proc = multiprocessing.get_context("spawn").Process(
        target=resume_child, args=(config, cfg, key, checkpoint_id, interrupt_id),
    )
    proc.start()
    try:
        await asyncio.to_thread(proc.join, 60)
        assert proc.exitcode == 0 and proc.pid != os.getpid()
    finally:
        if proc.is_alive():
            proc.kill()
            await asyncio.to_thread(proc.join, 5)
    async with open_saver(config) as saver, open_redis(config) as client:
        graph = experimental_graph(saver, client, key)
        final = await graph.aget_state(cfg)
        assert not final.next and not final.interrupts
        assert await client.get(key) == "1"
        assert final.values["messages"][-1].content == "True"
