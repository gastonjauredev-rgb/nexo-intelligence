"""Prueba local de la infraestructura completa con credenciales efímeras y cargas sintéticas."""
import argparse
import asyncio
import json
from hashlib import sha256
import math
import os
from pathlib import Path
import secrets
import statistics
import subprocess
import time
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "nexocheck" + uuid4().hex[:12]
TOKEN = secrets.token_urlsafe(36)
INFERENCE_TOKEN = secrets.token_urlsafe(36)
EXTERNAL = False


def session_id(key):
    return sha256(key.encode("ascii")).hexdigest()


def compose(*args):
    env = dict(os.environ, NEXO_APPROVAL_TOKEN=TOKEN, NEXO_PHOENIX_KEY="", NEXO_PHOENIX_AUTH="false",
               NEXO_API_PORT="0", NEXO_REDIS_PORT="0", NEXO_PHOENIX_PORT="0", NEXO_WORKER_CONCURRENCY="5")
    files = []
    if EXTERNAL:
        env["NEXO_INFERENCE_TOKEN"] = INFERENCE_TOKEN
        files = ["-f", "docker-compose.yml", "-f", "compose.external.yml"]
    return subprocess.run(["docker", "compose", "-p", PROJECT, *files, *args], cwd=ROOT, env=env,
                          stdout=subprocess.PIPE, text=True, encoding="utf8", errors="replace", check=True, timeout=600).stdout.strip()


def url(service, port):
    address = compose("port", service, str(port))
    assert address.startswith("127.0.0.1:")
    return "http://" + address


async def async_url(service, port):
    return await asyncio.to_thread(url, service, port)


async def wait(client, key, states):
    async with asyncio.timeout(60):
        while True:
            row = (await client.get("/tasks/" + key)).raise_for_status().json()
            if row["status"] in states:
                return row
            assert row["status"] not in {"DONE", "FAILED", "REJECTED"}, row["status"]
            await asyncio.sleep(.1)


async def run(api, phoenix, *, sample_only=False):
    async with httpx.AsyncClient(base_url=api, timeout=30, trust_env=False) as client:
        assert (await client.get("/docs")).is_success and (await client.get("/ready")).is_success

        assert (await client.get("/health")).json() == {"status": "ok"}
        schema = (await client.get("/openapi.json")).raise_for_status().json()
        assert {"/tasks", "/tasks/{id}", "/tasks/{id}/approve", "/tasks/{id}/approval",
                "/tasks/metrics", "/ready", "/health"} <= schema["paths"].keys()

        async def create(i):
            data = dict(libres_gb=100+i, crecimiento_gb_dia=10, intervencion_dias=15 if i >= 3 else 3)
            topics = ["Espacio libre", "Capacidad del volumen", "Crecimiento del disco",
                      "Plazo de intervención", "Ventana de agotamiento"]
            headers = {"X-Inference-Token": INFERENCE_TOKEN} if EXTERNAL else {}
            response = await client.post("/tasks", headers=headers,
                                         json=dict(tema=topics[i]+f" caso privado {i}", datos=data))
            assert response.status_code == 202 and response.json()["status"] == "PENDING"
            return response.json()["job_id"]

        calls = asyncio.gather(*(create(i) for i in range(5)))
        ids = await calls
        probes = []

        async def health_probe():
            while True:
                start = time.perf_counter()
                assert (await client.get("/health")).is_success
                probes.append((time.perf_counter() - start) * 1000)
                await asyncio.sleep(.05)

        probe = asyncio.create_task(health_probe())
        assert len(set(ids)) == 5
        rows = await asyncio.gather(*(wait(client, k, {"DONE", "AWAITING_APPROVAL"}) for k in ids))
        probe.cancel()
        outcome, = await asyncio.gather(probe, return_exceptions=True)
        if not isinstance(outcome, asyncio.CancelledError):
            raise AssertionError("Falló el sondeo concurrente") from outcome
        assert probes
        for i, row in enumerate(rows):
            if i < 3:
                assert f"{70+i} GB" in row["result"]
            else:
                assert not row["result"] and row["approval"]["faltante_gb"] == 50-i
        # Una solicitud adicional demuestra capacidad durante las pausas.
        if not EXTERNAL:
            await wait(client, await create(1), {"DONE"})
        for key, approve in zip(ids[3:], [True, False]):
            path = "/tasks/" + key + ("/approve" if approve else "/approval")
            assert (await client.post(path, json={"approved": True})).status_code == 401
            r = await client.post(path, json={"approved": approve}, headers={"Authorization": "Bearer " + TOKEN})
            assert r.status_code == (202 if approve else 200)
            assert TOKEN not in r.text
            await wait(client, key, {"DONE" if approve else "REJECTED"})
        metrics = (await client.post("/tasks/metrics", json=ids)).raise_for_status().json()
        async with httpx.AsyncClient(base_url=phoenix, trust_env=False) as px:
            for _ in range(20):
                await asyncio.sleep(1)
                response = await px.get("/v1/projects/nexo-pe7/spans", params={"limit": 1000})
                if not response.is_success:
                    continue
                assert TOKEN not in response.text and "caso privado" not in response.text
                spans = response.json()["data"]
                assert all(key not in response.text for key in ids)
                grouped = [[s for s in spans if s["attributes"].get("session.id") == session_id(k)] for k in ids]
                if all(grouped) and any(s["name"] == "ARQ.resume" for s in grouped[3]):
                    break
            else:
                raise AssertionError("Faltan spans correlacionados")
        windows = [[(s["start_time"], s["end_time"]) for s in group if s["name"] == "ARQ.initial"]
                   for group in grouped]
        assert all(len(w) == 1 for w in windows)
        simultaneous = max(sum(a <= moment < b for [(a, b)] in windows) for [(moment, _)] in windows)
        traces = []
        for i, group in enumerate(grouped):
            trace_ids = {s["context"]["trace_id"] for s in group}
            assert len(trace_ids) == 1
            names = sorted({s["name"] for s in group})
            assert {"POST /tasks", "ARQ.initial", "supervisor", "analista", "investigador", "Validation",
                    "orquestador", "BM25", "herramienta"} <= set(names), names
            assert ("sintesis" in names) == (i != 4)
            if i >= 3:
                assert "HITL.interrupt" in names
                assert ("HITL.approve" if i == 3 else "HITL.reject") in names
            assert "modelo" not in names
            llms = [s for s in group if s["span_kind"] == "LLM"]
            assert len(llms) == int(EXTERNAL)
            if EXTERNAL:
                attrs = llms[0]["attributes"]
                assert attrs["llm.token_count.prompt"] == metrics[i]["input_tokens"] > 0
                assert attrs["llm.token_count.completion"] == metrics[i]["output_tokens"] > 0
                assert math.isclose(attrs["nexo.estimated_usd"], metrics[i]["estimated_usd"])
            traces.append(dict(trace_id=trace_ids.pop(), count=len(group), nodes=names))
        assert len({t["trace_id"] for t in traces}) == 5
        for row in metrics:
            row.pop("job_id")
            for k, v in row.items():
                if isinstance(v, float) and k.endswith("_ms"):
                    row[k] = round(v, 3)
        report = dict(n=len(metrics), simultaneous=simultaneous, samples=metrics, traces=traces, date=time.strftime("%Y-%m-%d"))
        for field in ("elapsed_ms", "processing_ms", "queue_ms", "human_ms"):
            values = sorted(r[field] for r in metrics)
            report[field] = dict(mean=round(statistics.mean(values), 3), p95=values[math.ceil(.95*len(values))-1])
        for status in ("DONE", "REJECTED", "FAILED"):
            report[status] = sum(r["status"] == status for r in metrics)/len(metrics)
        for field in ("input_tokens", "output_tokens", "estimated_usd"):
            report[field] = sum(r[field] for r in metrics)
        report["health"] = {"samples": len(probes), "max_ms": round(max(probes), 3)}
        if EXTERNAL or sample_only:
            return report, ids
        await asyncio.to_thread(compose, "stop", "phoenix")
        await wait(client, await create(2), {"DONE"})
        await asyncio.to_thread(compose, "up", "--wait", "-d", "phoenix")
        phoenix = await async_url("phoenix", 6006)
        after = await create(0)
        await wait(client, after, {"DONE"})
        async with httpx.AsyncClient(base_url=phoenix, trust_env=False) as px:
            for attempt in range(40):
                if attempt and attempt % 5 == 0:
                    after = await create(0)
                    await wait(client, after, {"DONE"})
                await asyncio.sleep(1)
                if session_id(after) in (await px.get("/v1/projects/nexo-pe7/spans", params={"limit": 1000})).text:
                    break
            else:
                raise AssertionError("Sin recepción tras reinicio")
        report["phoenix_outage"] = "DONE during outage, new span after restart"
        return report, ids


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--external", action="store_true", help="Cinco solicitudes facturables a OpenAI")
    EXTERNAL = parser.parse_args().external
    try:
        compose("up", "--build", "-d", "--wait")
        api = url("api", 8000)
        report, ids = asyncio.run(run(api, url("phoenix", 6006)))
        logs = compose("logs", "api", "worker")
        assert TOKEN not in logs and INFERENCE_TOKEN not in logs
        if EXTERNAL:
            (ROOT / "PE7-external.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        subprocess.run(["node", "frontend/phoenix.mjs"], cwd=ROOT, check=True,
                       env=dict(os.environ, PE7_PHOENIX_URL=url("phoenix", 6006), PE7_REPORT=json.dumps(report)))
        if EXTERNAL:
            subprocess.run(["node", "frontend/benchmark.mjs"], cwd=ROOT, check=True,
                           env=dict(os.environ, PE7_IDS=",".join(ids), PE7_URL=api))
            print("Cinco solicitudes externas verificadas.")
            raise SystemExit(0)
        subprocess.run(["npm.cmd" if os.name == "nt" else "npm", "test"], cwd=ROOT / "frontend",
                       env=dict(os.environ, PE7_IDS=",".join(ids), PE7_URL=api, PE7_TEST_KEY=TOKEN), check=True)
        (ROOT / "PE7-evidence.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        print("HTTP, ARQ, Redis, Phoenix y navegador verificados.")
    finally:
        compose("down")
