"""El worker con el grafo real (modelo falso + InMemorySaver) y un Redis falso: estados del job, FAILED ante una
excepción, la pausa de aprobación humana y la reanudación, varios workers en paralelo y las trazas."""

import asyncio
import itertools
import json
import time

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import jobs
from app.graph import construir_grafo
from app.hitl import BANDEJA_DE_SALIDA, crear_enviador
from app.worker import Worker, iniciar_workers
from tests.conftest import ModeloDeGuion, decision, guion_completo

EXPORTADOR = InMemorySpanExporter()
_proveedor = TracerProvider()
_proveedor.add_span_processor(SimpleSpanProcessor(EXPORTADOR))
trace.set_tracer_provider(_proveedor)


def grafo_para(modelo, redis):
    return construir_grafo(modelo, InMemorySaver(), crear_enviador(redis))


async def correr_job(grafo, redis, pedido="¿Cuánto crecieron las ventas?", enviar_a=None):
    job_id = await jobs.crear(redis, pedido, enviar_a)
    mensaje = json.loads(await redis.lpop(jobs.COLA))
    estado = await Worker(grafo, redis).procesar(mensaje)
    return job_id, estado


async def test_job_normal_termina_en_done(redis):
    job_id, estado = await correr_job(grafo_para(guion_completo(), redis), redis)
    job = await jobs.obtener(redis, job_id)
    assert estado == job["status"] == "DONE"
    assert "14,52%" in job["resultado"]
    assert [a["agente"] for a in job["aportes"]] == ["investigador", "analista"]
    assert job["aportes"][0]["herramientas"] == ["buscar_documentos(consulta='ventas 2024 2025')"]


class ModeloQueFalla(ModeloDeGuion):
    def with_structured_output(self, schema, **kwargs):
        from langchain_core.runnables import RunnableLambda

        async def falla(_):
            raise RuntimeError("se cayó el proveedor del LLM")

        return RunnableLambda(falla)


async def test_si_el_agente_falla_el_job_queda_en_failed(redis):
    grafo = construir_grafo(ModeloQueFalla(messages=iter([])), InMemorySaver(), lambda d, i: None)
    job_id, estado = await correr_job(grafo, redis)
    job = await jobs.obtener(redis, job_id)
    assert estado == job["status"] == "FAILED"
    assert job["error"] == "RuntimeError: se cayó el proveedor del LLM"


async def test_un_error_en_medio_del_grafo_tambien_es_failed(redis):
    # el supervisor elige bien pero el modelo se queda sin respuestas a mitad de camino (StopIteration interna)
    modelo = ModeloDeGuion(messages=iter([]), decisiones=[decision("investigador", "Buscá ventas.")],
                           recibido_por_supervisor=[], recibido_por_agentes=[])
    job_id, estado = await correr_job(grafo_para(modelo, redis), redis)
    assert estado == "FAILED"
    assert (await jobs.obtener(redis, job_id))["error"]


async def test_tarea_critica_pausa_hasta_la_aprobacion_y_despues_envia(redis):
    grafo = grafo_para(guion_completo(), redis)
    job_id, estado = await correr_job(grafo, redis, enviar_a="gerencia@empresa.com")

    job = await jobs.obtener(redis, job_id)
    assert estado == job["status"] == "WAITING_APPROVAL"
    assert job["aprobacion_pendiente"]["accion"] == "enviar_informe"
    assert job["aprobacion_pendiente"]["destinatario"] == "gerencia@empresa.com"
    assert "14,52%" in job["aprobacion_pendiente"]["borrador"]
    assert await redis.llen(BANDEJA_DE_SALIDA) == 0  # todavía no se mandó nada

    # una persona aprueba (lo mismo que hace POST /tasks/{id}/approve)
    assert await jobs.pasar_a_reanudar(redis, job_id)
    estado = await Worker(grafo, redis).procesar({"job_id": job_id, "accion": "reanudar",
                                           "decision": {"aprobado": True, "comentario": "dale"}})
    job = await jobs.obtener(redis, job_id)
    assert estado == job["status"] == "DONE"
    assert job["envio"] == {"estado": "enviado", "destinatario": "gerencia@empresa.com", "comentario": "dale"}
    assert "14,52%" in job["resultado"]
    enviados = [json.loads(x) for x in await redis.lrange(BANDEJA_DE_SALIDA, 0, -1)]
    assert len(enviados) == 1 and enviados[0]["destinatario"] == "gerencia@empresa.com"


async def test_tarea_critica_rechazada_no_envia_nada(redis):
    grafo = grafo_para(guion_completo(), redis)
    job_id, _ = await correr_job(grafo, redis, enviar_a="gerencia@empresa.com")
    await jobs.pasar_a_reanudar(redis, job_id)
    await Worker(grafo, redis).procesar({"job_id": job_id, "accion": "reanudar",
                                  "decision": {"aprobado": False, "comentario": "faltan las devoluciones"}})
    job = await jobs.obtener(redis, job_id)
    assert job["status"] == "DONE"
    assert job["envio"]["estado"] == "rechazado" and job["envio"]["comentario"] == "faltan las devoluciones"
    assert await redis.llen(BANDEJA_DE_SALIDA) == 0


class ModeloLento(ModeloDeGuion):
    """Siempre finaliza y la síntesis tarda 0,3 s: sirve para ver si los jobs corren en paralelo."""

    def with_structured_output(self, schema, **kwargs):
        from langchain_core.runnables import RunnableLambda

        async def decidir(_):
            return decision("FINALIZAR")

        return RunnableLambda(decidir)

    async def ainvoke(self, input, *args, **kwargs):
        await asyncio.sleep(0.3)
        return await super().ainvoke(input, *args, **kwargs)


async def test_varios_workers_procesan_jobs_en_paralelo(redis):
    modelo = ModeloLento(messages=itertools.cycle([AIMessage("Listo.")]))
    grafo = grafo_para(modelo, redis)
    ids = [await jobs.crear(redis, f"Pedido número {i}", None) for i in range(5)]

    inicio = time.perf_counter()
    workers = iniciar_workers(grafo, redis, 5)
    while True:
        estados = [(await jobs.obtener(redis, i))["status"] for i in ids]
        if all(e == "DONE" for e in estados) or time.perf_counter() - inicio > 5:
            break
        await asyncio.sleep(0.05)
    duracion = time.perf_counter() - inicio
    for w in workers:
        w.cancel()
    await asyncio.gather(*workers, return_exceptions=True)

    assert estados == ["DONE"] * 5
    assert duracion < 1.2  # en serie serían 5 × 0,3 s = 1,5 s


async def test_cada_job_deja_una_traza_con_su_id(redis):
    EXPORTADOR.clear()
    job_id, _ = await correr_job(grafo_para(guion_completo(), redis), redis)
    spans = EXPORTADOR.get_finished_spans()
    raiz = next(s for s in spans if s.name == "procesar_job")
    assert raiz.attributes["job.id"] == job_id
    assert raiz.attributes["openinference.span.kind"] == "CHAIN"
    assert json.loads(raiz.attributes["input.value"]) == {"job_id": job_id, "accion": "ejecutar"}  # sin el cliente de Redis
    assert await redis.llen(BANDEJA_DE_SALIDA) == 0  # tarea no crítica: no se mandó nada


class RedisQueSeCorta:
    """Envuelve el Redis falso: las primeras dos lecturas de la cola fallan como si se cortara la conexión."""

    def __init__(self, redis):
        self._redis, self.fallas = redis, 2

    def __getattr__(self, nombre):
        return getattr(self._redis, nombre)

    async def blpop(self, *args, **kwargs):
        if self.fallas:
            self.fallas -= 1
            from redis.exceptions import TimeoutError as RedisTimeoutError

            raise RedisTimeoutError("Timeout reading from localhost:6379")
        return await self._redis.blpop(*args, **kwargs)


async def test_el_worker_sobrevive_a_un_corte_de_redis(redis):
    inestable = RedisQueSeCorta(redis)
    grafo = grafo_para(guion_completo(), redis)
    job_id = await jobs.crear(redis, "¿Cuánto crecieron las ventas?", None)
    [tarea] = iniciar_workers(grafo, inestable, 1)
    for _ in range(60):
        if (await jobs.obtener(redis, job_id))["status"] == "DONE":
            break
        await asyncio.sleep(0.1)
    assert not tarea.done()  # el worker sigue vivo
    tarea.cancel()
    await asyncio.gather(tarea, return_exceptions=True)
    assert inestable.fallas == 0
    assert (await jobs.obtener(redis, job_id))["status"] == "DONE"


def test_cerrar_observabilidad_vacia_el_buffer(monkeypatch):
    llamado = []
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: type("P", (), {"shutdown": lambda self: llamado.append(1)})())
    from app.observability import cerrar_observabilidad

    cerrar_observabilidad()
    assert llamado == [1]
