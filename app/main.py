"""API REST del orquestador multi-agente.

    POST /tasks                 → encola el pedido y devuelve un job_id al instante (202)
    GET  /tasks/{job_id}        → estado del job: PENDING / RUNNING / WAITING_APPROVAL / DONE / FAILED
    POST /tasks/{job_id}/approve → decisión humana para las tareas críticas (ver app/hitl.py)
    GET  /health                → chequea Redis
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app import hitl, jobs
from app.graph import construir_grafo, crear_modelo
from app.observability import cerrar_observabilidad, iniciar_observabilidad
from app.worker import iniciar_workers

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")


@asynccontextmanager
async def lifespan(app: FastAPI):
    iniciar_observabilidad()
    app.state.redis = Redis.from_url(REDIS_URL, decode_responses=True)
    # el checkpointer de LangGraph también vive en Redis: un job pausado sobrevive a un reinicio de la API
    async with AsyncRedisSaver.from_conn_string(REDIS_URL) as checkpointer:
        await checkpointer.asetup()
        grafo = construir_grafo(crear_modelo(), checkpointer, hitl.crear_enviador(app.state.redis))
        workers = []
        if os.getenv("WORKERS_EN_API", "true").lower() == "true":
            workers = iniciar_workers(grafo, app.state.redis, int(os.getenv("WORKER_CONCURRENCY", "5")))
        yield
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    await app.state.redis.aclose()
    cerrar_observabilidad()


# FastAPI trae su propia telemetría HTTP: la apago para que en Phoenix haya una traza por ejecución del grafo y no
# una por cada GET /tasks/{id} del polling (eso arruinaría el p95)
app = FastAPI(title="Orquestador multi-agente", version="1.0.0", lifespan=lifespan, telemetry={"tracing": False})
app.include_router(hitl.router)


class TareaRequest(BaseModel):
    pedido: str = Field(min_length=5, max_length=2000, description="Lo que tiene que resolver el equipo de agentes.")
    enviar_a: str | None = Field(
        default=None,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
        description="Si se completa, el informe se manda a este mail: es una acción crítica y pide aprobación humana.",
    )


@app.post("/tasks", status_code=202)
async def crear_tarea(tarea: TareaRequest, request: Request) -> dict[str, Any]:
    # no espera al grafo: guarda el estado, encola y devuelve el id (el worker hace el trabajo)
    job_id = await jobs.crear(request.app.state.redis, tarea.pedido, tarea.enviar_a)
    return {"job_id": job_id, "status": jobs.Estado.PENDING, "estado_url": f"/tasks/{job_id}"}


@app.get("/tasks/{job_id}")
async def estado_tarea(job_id: str, request: Request) -> dict[str, Any]:
    job = await jobs.obtener(request.app.state.redis, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No existe ese job_id (o ya expiró)")
    return job


@app.get("/health")
async def health(request: Request) -> dict[str, str]:
    await request.app.state.redis.ping()
    return {"status": "ok"}
