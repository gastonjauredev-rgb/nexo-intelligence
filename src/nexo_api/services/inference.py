"""Clasificación acotada para expandir la consulta local. Sin acceso a decisiones."""
import asyncio
import os
import re
from contextvars import ContextVar

import httpx

from nexo_llm.schemas import ChatMessage, ModelConfig, ModelResponse
from nexo_rag.config import DEFAULT_CHAT_MODEL

from ..schemas.tasks import Inference
from ..telemetry import session_id, span

focus = ContextVar("retrieval_focus", default=None)
EXPANSIONS = {
    "capacidad": "espacio libre volumen crecimiento",
    "plazo": "agotamiento margen ventana de intervención",
    "mitigacion": "liberar espacio ampliar capacidad",
}
TERMS = frozenset("volumen libre espacio gigabytes capacidad crecimiento intervención ventana plazo "
                  "agotamiento liberar ampliar mitigar almacenamiento disco saturación".split())


async def infer(task):
    # El proveedor recibe únicamente términos permitidos, sin tema libre, UUID, cifras ni documentos.
    terms = sorted(TERMS.intersection(re.findall(r"\w+", task.input.tema.lower())))
    config = ModelConfig(model=DEFAULT_CHAT_MODEL, temperature=0, max_tokens=12)
    payload = {
        "model": config.model, "temperature": config.temperature,
        "max_completion_tokens": config.max_tokens, "store": False,
        "messages": [
            ChatMessage(role="system", content="Clasifica la intención de búsqueda en almacenamiento. "
             "Responde solo capacidad, plazo o mitigacion, sin signos. Si es ambigua, capacidad.").model_dump(),
            ChatMessage(role="user", content=" ".join(terms) or "almacenamiento").model_dump(),
        ],
    }
    with span("OpenAI · clasificación", kind="LLM") as current:
        current.set_attribute("session.id", session_id(task.job_id))
        current.set_attribute("llm.model_name", payload["model"])
        current.set_attribute("llm.provider", "openai")
        # Construir el contexto TLS fuera del event loop.
        client = await asyncio.to_thread(httpx.AsyncClient, timeout=20, trust_env=False)
        async with client:
            response = await client.post(
                "https://api.openai.com/v1/chat/completions", json=payload,
                headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
            )
            response.raise_for_status()
            body = response.json()
        usage = body["usage"]
        message = ModelResponse(provider="openai", model=body["model"],
                                content=body["choices"][0]["message"]["content"])
        answer = message.content.strip().lower()
        result = Inference(
            input_rate=os.getenv("NEXO_INPUT_RATE", "0.15"),
            cache_rate=os.getenv("NEXO_CACHE_RATE", "0.075"),
            output_rate=os.getenv("NEXO_OUTPUT_RATE", "0.60"),
            model=payload["model"], input_tokens=usage["prompt_tokens"],
            cached_tokens=(usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            output_tokens=usage["completion_tokens"],
            focus=answer if answer in EXPANSIONS else "invalido",
        )
        current.set_attribute("llm.token_count.prompt", result.input_tokens)
        current.set_attribute("llm.token_count.completion", result.output_tokens)
        current.set_attribute("llm.token_count.total", result.input_tokens + result.output_tokens)
        current.set_attribute("llm.token_count.prompt_details.cache_read", result.cached_tokens)
        current.set_attribute("llm.cost.total", result.usd)
        current.set_attribute("nexo.estimated_usd", result.usd)
        return result
