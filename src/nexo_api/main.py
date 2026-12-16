import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from enum import Enum
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .api.tasks import router
from .telemetry import tracer
from .core.config import ApprovalSettings, RedisSettings
from .hitl import ReviewConflict
from .core.redis import RedisUnavailable, open_redis, redis_errors
from .schemas.http import ErrorResponse, Health
from .services.arq_queue import ArqQueue, open_arq
from .services.queue import QueueUnavailable, TaskQueue, Unconfirmed
from .services.repository import TaskConflict, TaskNotFound, TaskRepository
from .services.task_service import TaskService


def error_handler(code: int, detail: str):
    async def respond(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=code, content=ErrorResponse(detail=detail).model_dump())

    return respond


class DefaultQueue(Enum):
    ARQ = "arq"


async def unconfirmed(request: Request, exc: Unconfirmed) -> JSONResponse:
    return JSONResponse(
        status_code=503, headers={"Location": f"/tasks/{exc.job_id}"},
        content=ErrorResponse(detail="Encolado sin confirmar. Consultá la tarea antes de reenviar.").model_dump(),
    )


def create_app(
    *, settings: RedisSettings | None = None, queue: TaskQueue | DefaultQueue | None = DefaultQueue.ARQ,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(tracer)
        config = settings or RedisSettings()
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(open_redis(config, ping_on_open=False))
            adapter = queue
            if queue is DefaultQueue.ARQ:
                adapter = ArqQueue(await stack.enter_async_context(open_arq(config)))
            app.state.redis = client
            app.state.approval = ApprovalSettings()
            app.state.tasks = TaskService(TaskRepository(client), adapter, config)
            try:
                yield
            finally:
                del app.state.tasks
                del app.state.redis

    app = FastAPI(
        title="Nexo Intelligence", version="0.1.0", lifespan=lifespan,
        exception_handlers={
            ReviewConflict: error_handler(409, "Revision no disponible."),
            TaskConflict: error_handler(409, "La tarea cambio de estado."),
            TaskNotFound: error_handler(404, "Tarea inexistente."),
            RequestValidationError: error_handler(422, "Solicitud inválida."),
            RedisUnavailable: error_handler(503, "Persistencia no disponible."),
            Unconfirmed: unconfirmed,
            QueueUnavailable: error_handler(503, "Cola no disponible."),
            Exception: error_handler(500, "Error interno."),
        },
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "test", "testserver"])

    @app.middleware("http")
    async def protect(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path == "/ready":
            response.headers["X-Inference-Mode"] = "external" if os.getenv("NEXO_EXTERNAL") == "1" else "local"
        if request.url.path.startswith("/tasks"):
            response.headers["Cache-Control"] = "no-store"
        if request.url.path.startswith("/ui"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"
            )
        return response

    app.include_router(router)
    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if (dist / "index.html").is_file():
        app.mount("/ui", StaticFiles(directory=dist, html=True), name="ui")

    @app.get("/health", tags=["Servicio"])
    async def health() -> Health:
        return Health(status="ok")

    @app.get("/ready", tags=["Servicio"], responses={503: {"model": ErrorResponse}})
    async def ready(request: Request) -> Health:
        """Comprueba persistencia y aceptación de trabajos, incluso con el consumidor detenido."""
        with redis_errors():
            if not await request.app.state.redis.ping():
                raise RedisUnavailable()
        adapter = request.app.state.tasks.queue
        if adapter is None:
            raise QueueUnavailable()
        if isinstance(adapter, ArqQueue):
            await adapter.ready()
        return Health(status="ready")

    return app


app = create_app()
