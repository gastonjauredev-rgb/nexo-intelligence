"""Exportación por lotes. Nunca exportar prompts, headers, excepciones ni documentos."""
import os
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256

from langchain_core.callbacks import BaseCallbackHandler
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

propagator = TraceContextTextMapPropagator()


@lru_cache
def tracer():
    endpoint = os.getenv("NEXO_PHOENIX_GRPC")
    if not endpoint:
        return trace.NoOpTracer()
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": "nexo-pe7", "openinference.project.name": "nexo-pe7"})
    provider = TracerProvider(resource=resource)
    key = os.getenv("NEXO_PHOENIX_KEY")
    headers = (("authorization", "Bearer " + key),) if key else ()
    exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers, insecure=True, timeout=2)
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=300))
    return provider.get_tracer("nexo")


def session_id(job_id):
    """No exportar el UUID que permite consultar el resultado."""
    return sha256(str(job_id).encode("ascii")).hexdigest()


def parent():
    carrier = {}
    propagator.inject(carrier)
    return carrier.get("traceparent")


@contextmanager
def span(name, task=None, kind="CHAIN"):
    context = propagator.extract({"traceparent": task.traceparent}) if task and task.traceparent else None
    with tracer().start_as_current_span(name, context=context, record_exception=False,
                                        set_status_on_exception=False) as current:
        current.set_attribute("openinference.span.kind", kind)
        if task:
            current.set_attribute("session.id", session_id(task.job_id))
        try:
            yield current
        except BaseException:
            current.set_status(trace.StatusCode.ERROR)
            raise
        else:
            if getattr(getattr(current, "status", None), "status_code", None) != trace.StatusCode.ERROR:
                current.set_status(trace.StatusCode.OK)


class GraphSpans(BaseCallbackHandler):
    """Una instancia por invocación. Mantener una lista permitida de nombres y atributos."""
    run_inline = True
    nodes = {"entrada", "supervisor", "investigador", "analista", "Validation", "revision", "sintesis"}

    def __init__(self, job_id):
        self.job_id = session_id(job_id)
        self.active = {}
        self.root = trace.get_current_span()

    def start(self, run_id, parent_run_id, name, kind):
        parent_span = self.active.get(parent_run_id, self.root)
        self.active[run_id] = tracer().start_span(
            name, context=trace.set_span_in_context(parent_span),
            attributes={"openinference.span.kind": kind, "session.id": self.job_id},
        )

    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, name=None, **kwargs):
        if name in self.nodes:
            self.start(run_id, parent_run_id, name, "AGENT" if name in {"investigador", "analista"} else "CHAIN")

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, **kwargs):
        self.start(run_id, parent_run_id, "herramienta", "TOOL")

    def on_retriever_start(self, serialized, query, *, run_id, parent_run_id=None, **kwargs):
        tags = kwargs.get("tags") or []
        name = "Pinecone" if "pinecone-semantico" in tags else "BM25"
        if "ensemble-hibrido" in tags and "bm25-lexico" not in tags and name != "Pinecone":
            name = "Ensemble"
        self.start(run_id, parent_run_id, name, "RETRIEVER")

    def on_llm_start(self, serialized, prompts, *, run_id, parent_run_id=None, **kwargs):
        self.start(run_id, parent_run_id, "modelo", "LLM")

    def on_llm_end(self, response, *, run_id, **kwargs):
        usage = (response.llm_output or {}).get("token_usage", {})
        if run_id in self.active:
            for key in ("prompt", "completion"):
                count = usage.get(key + "_tokens")
                if isinstance(count, int):
                    self.active[run_id].set_attribute("llm.token_count." + key, count)
        self.finish(response, run_id=run_id)

    def finish(self, value, *, run_id, **kwargs):
        current = self.active.pop(run_id, None)
        if current is not None:
            if isinstance(value, BaseException) and type(value).__name__ != "GraphInterrupt":
                current.set_status(trace.StatusCode.ERROR)
            else:
                current.set_status(trace.StatusCode.OK)
            current.end()

    on_chain_end = on_tool_end = on_retriever_end = finish
    on_chain_error = on_tool_error = on_retriever_error = on_llm_error = finish
