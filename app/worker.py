"""Worker: saca jobs de la cola de Redis, corre el grafo y va actualizando el estado del job.

Por defecto la API levanta WORKER_CONCURRENCY workers como tareas asyncio en su mismo event loop. También se puede
correr aparte (otro proceso, otra máquina) con `python -m app.worker`: como la cola, el estado y los checkpoints
están en Redis, da igual qué proceso agarre cada job o lo reanude después de una aprobación.
"""

import asyncio
import json
import logging
import os
from typing import Any

from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from openinference.instrumentation import using_attributes
from opentelemetry import trace
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app import jobs
from app.graph import config_del_job, estado_inicial
from app.observability import tracer

log = logging.getLogger(__name__)


def resumen_aportes(aportes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"agente": a["agente"], "herramientas": a["herramientas"]} for a in aportes]


class Worker:
    def __init__(self, grafo: CompiledStateGraph, redis: Redis) -> None:
        self.grafo = grafo
        self.redis = redis

    # el decorador abre un span por job; como es un método, la traza guarda sólo el mensaje (no el cliente de Redis)
    @tracer.chain(name="procesar_job")
    async def procesar(self, mensaje: dict[str, Any]) -> jobs.Estado:
        job_id = mensaje["job_id"]
        trace.get_current_span().set_attribute("job.id", job_id)
        await jobs.actualizar(self.redis, job_id, jobs.Estado.RUNNING)
        try:
            if mensaje["accion"] == "reanudar":
                entrada: Any = Command(resume=mensaje["decision"])  # la decisión humana vuelve al interrupt()
            else:
                job = await jobs.obtener(self.redis, job_id)
                entrada = estado_inicial(job["pedido"], job["enviar_a"] or None)

            # session.id = job_id: en Phoenix quedan juntas la corrida que se pausó y la que se reanudó
            with using_attributes(session_id=job_id, metadata={"job_id": job_id, "accion": mensaje["accion"]}):
                final = await self.grafo.ainvoke(entrada, config=config_del_job(job_id))

            if final.get("__interrupt__"):
                pendiente = final["__interrupt__"][0].value
                await jobs.actualizar(self.redis, job_id, jobs.Estado.WAITING_APPROVAL, aprobacion_pendiente=pendiente)
                return jobs.Estado.WAITING_APPROVAL

            await jobs.actualizar(
                self.redis, job_id, jobs.Estado.DONE,
                resultado=next(m.content for m in reversed(final["messages"]) if m.name == "sintesis"),
                aportes=resumen_aportes(final.get("aportes", [])),
                envio=final.get("envio"),
            )
            return jobs.Estado.DONE
        except Exception as e:
            # si el agente falla en segundo plano el job queda en FAILED: el cliente nunca se queda esperando para siempre
            log.exception("Falló el job %s", job_id)
            await jobs.actualizar(self.redis, job_id, jobs.Estado.FAILED, error=f"{type(e).__name__}: {e}")
            return jobs.Estado.FAILED

    async def bucle(self, nombre: str) -> None:
        log.info("Worker %s escuchando %s", nombre, jobs.COLA)
        while True:
            try:
                # BLPOP espera a que llegue un job sin bloquear el event loop. 2 s: tiene que ser menor que el
                # socket_timeout de redis-py (5 s por defecto), si no la espera se corta con TimeoutError
                item = await self.redis.blpop([jobs.COLA], timeout=2)
            except (RedisConnectionError, RedisTimeoutError) as e:
                # si Redis se reinicia o se corta la conexión, el worker no se muere: espera y vuelve a intentar
                log.warning("Worker %s sin conexión a Redis (%s), reintento en 1 s", nombre, e)
                await asyncio.sleep(1)
                continue
            if item is None:
                continue
            try:
                mensaje = json.loads(item[1])
            except json.JSONDecodeError:
                log.error("Mensaje inválido en la cola: %r", item[1])
                continue
            await self.procesar(mensaje)


def _avisar_si_murio(tarea: asyncio.Task) -> None:
    if not tarea.cancelled() and tarea.exception() is not None:
        log.error("Se cayó el worker %s", tarea.get_name(), exc_info=tarea.exception())


def iniciar_workers(grafo: CompiledStateGraph, redis: Redis, cantidad: int) -> list[asyncio.Task]:
    worker = Worker(grafo, redis)
    tareas = [asyncio.create_task(worker.bucle(f"w{i}"), name=f"worker-w{i}") for i in range(1, cantidad + 1)]
    for tarea in tareas:
        tarea.add_done_callback(_avisar_si_murio)  # que un worker muerto no pase desapercibido
    return tareas


async def main() -> None:
    from dotenv import load_dotenv
    from langgraph.checkpoint.redis.aio import AsyncRedisSaver

    from app.graph import construir_grafo, crear_modelo
    from app.hitl import crear_enviador
    from app.observability import cerrar_observabilidad, iniciar_observabilidad

    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    iniciar_observabilidad()
    url = os.getenv("REDIS_URL", "redis://localhost:6379")
    redis = Redis.from_url(url, decode_responses=True)
    async with AsyncRedisSaver.from_conn_string(url) as checkpointer:
        await checkpointer.asetup()
        grafo = construir_grafo(crear_modelo(), checkpointer, crear_enviador(redis))
        try:
            await asyncio.gather(*iniciar_workers(grafo, redis, int(os.getenv("WORKER_CONCURRENCY", "5"))))
        finally:
            cerrar_observabilidad()


if __name__ == "__main__":
    asyncio.run(main())
