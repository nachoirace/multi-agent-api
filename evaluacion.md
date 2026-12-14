# Evaluación de la entrega

Antes de subir el repo lo probé desde cero: copié el proyecto, armé un entorno nuevo con Python 3.12, instalé
**sólo** lo de `requirements.txt` y corrí los tests contra un Redis 8 real (con los módulos JSON y Search). La prueba
de carga, el flujo de aprobación y el caso FAILED los corrí con la API real, `gpt-4.1-mini` y Phoenix.

## Checklist de la consigna

| Punto (peso en la rúbrica) | Estado | Dónde / evidencia |
|---|---|---|
| Endpoint asíncrono que encola y devuelve un `job_id` sin bloquear el event loop (30%) | ✅ | `POST /tasks` → 202 en 14–37 ms; todo async (`redis.asyncio`, `ainvoke`, `BLPOP`); test `test_post_tasks_encola_y_devuelve_job_id_al_instante` |
| Patrón worker | ✅ | `app/worker.py`: 5 workers asyncio en la API, o en un proceso aparte con `python -m app.worker`; test `test_varios_workers_procesan_jobs_en_paralelo` |
| Estado del job persistido en Redis, con paso a FAILED ante una excepción (25%) | ✅ | `app/jobs.py` (PENDING/RUNNING/WAITING_APPROVAL/DONE/FAILED); corrida real con modelo inexistente → FAILED; tests `test_si_el_agente_falla_el_job_queda_en_failed`, `test_un_error_en_medio_del_grafo_tambien_es_failed` |
| Checkpoints de LangGraph en Redis (RedisSaver) | ✅ | `AsyncRedisSaver` en `app/main.py`; job pausado que sobrevive a un reinicio de la API; test `test_un_job_pausado_se_reanuda_desde_redis_con_otro_proceso` |
| Trazas visibles en el dashboard, con captura en `/screenshots` (25%) | ✅ | Phoenix + OpenInference (`app/observability.py`); `screenshots/01`, `02`, `06`, `07`, `08` |
| Funciones decoradas para las trazas | ✅ | `@tracer.chain` en `Worker.procesar`, `@tracer.tool` en `enviar_informe`; test `test_cada_job_deja_una_traza_con_su_id` |
| Capturas del costo por ejecución y la latencia p95 de las 5 peticiones concurrentes (25%) | ✅ | `screenshots/03_costo_por_ejecucion.png` (US$ 0,0044), `04_latencia_p95.png` (p95 21,48 s), `05_costo_total.png` |
| Lectura del dashboard (dónde se concentra la latencia, qué nodo consume más tokens) | ✅ | README → "Lectura del dashboard" |
| Nodo Human-in-the-loop que pausa la ejecución hasta recibir aprobación externa (15%) | ✅ | `app/hitl.py`: `interrupt()` + `POST /tasks/{id}/approve`; corrida real con reinicio en el medio; tests de aprobación, rechazo y 409 |
| README con los pasos para Redis y la API, cómo lanzar las 5 peticiones concurrentes, y `requirements.txt` (5%) | ✅ | `README.md`, `scripts/prueba_carga.py`, `requirements.txt` (incluye pytest) |
| Docker Compose (opcional) | ✅ | `docker-compose.yml`: Redis 8 + Phoenix + API (`Dockerfile`) |
| `.env.example` sin secretos reales | ✅ | `REDIS_URL`, `OPENAI_API_KEY=sk-...`, variables de Phoenix |
| Python 3.12+ | ✅ | |

## Tests (entorno limpio + Redis 8 real)

Versiones instaladas desde `requirements.txt`: fastapi 0.168.0, redis 8.2.0, langgraph 1.3.3,
langgraph-checkpoint-redis 0.7.0, langchain 1.6.0, langchain-openai 1.8.9, arize-phoenix 23.0.0,
arize-phoenix-otel 0.17.3, openinference-instrumentation-langchain 0.1.93, pytest 9.2.0, pytest-asyncio 1.5.0,
fakeredis 2.41.0.

```
$ pytest -v
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0
rootdir: multi-agent-api
configfile: pytest.ini
testpaths: tests
asyncio: mode=Mode.AUTO, debug=False, asyncio_default_fixture_loop_scope=function, asyncio_default_test_loop_scope=function
collecting ... collected 31 items
tests/test_api.py::test_post_tasks_encola_y_devuelve_job_id_al_instante PASSED [  3%]
tests/test_api.py::test_post_tasks_valida_la_entrada[cuerpo0] PASSED     [  6%]
tests/test_api.py::test_post_tasks_valida_la_entrada[cuerpo1] PASSED     [  9%]
tests/test_api.py::test_post_tasks_valida_la_entrada[cuerpo2] PASSED     [ 12%]
tests/test_api.py::test_get_task PASSED                                  [ 16%]
tests/test_api.py::test_approve_solo_si_esta_esperando PASSED            [ 19%]
tests/test_api.py::test_approve_valida_el_cuerpo PASSED                  [ 22%]
tests/test_api.py::test_health PASSED                                    [ 25%]
tests/test_grafo.py::test_buscar_documentos PASSED                       [ 29%]
tests/test_grafo.py::test_calcular_rechaza_lo_que_no_es_aritmetica[__import__('os').system('ls')] PASSED [ 32%]
tests/test_grafo.py::test_calcular_rechaza_lo_que_no_es_aritmetica[2 ** 1000] PASSED [ 35%]
tests/test_grafo.py::test_calcular_rechaza_lo_que_no_es_aritmetica[1 / 0] PASSED [ 38%]
tests/test_grafo.py::test_calcular_y_sentimiento PASSED                  [ 41%]
tests/test_grafo.py::test_cada_agente_tiene_herramientas_acotadas PASSED [ 45%]
tests/test_grafo.py::test_estado PASSED                                  [ 48%]
tests/test_grafo.py::test_estructura_del_grafo_con_hitl PASSED           [ 51%]
tests/test_grafo.py::test_que_tarea_es_critica PASSED                    [ 54%]
tests/test_grafo.py::test_delegacion_completa_sin_tarea_critica PASSED   [ 58%]
tests/test_grafo.py::test_contexto_minimo_para_cada_especialista PASSED  [ 61%]
tests/test_grafo.py::test_el_supervisor_pide_refinar PASSED              [ 64%]
tests/test_grafo.py::test_limite_de_pasos PASSED                         [ 67%]
tests/test_integracion_redis.py::test_un_job_pausado_se_reanuda_desde_redis_con_otro_proceso PASSED [ 70%]
tests/test_worker.py::test_job_normal_termina_en_done PASSED             [ 74%]
tests/test_worker.py::test_si_el_agente_falla_el_job_queda_en_failed PASSED [ 77%]
tests/test_worker.py::test_un_error_en_medio_del_grafo_tambien_es_failed PASSED [ 80%]
tests/test_worker.py::test_tarea_critica_pausa_hasta_la_aprobacion_y_despues_envia PASSED [ 83%]
tests/test_worker.py::test_tarea_critica_rechazada_no_envia_nada PASSED  [ 87%]
tests/test_worker.py::test_varios_workers_procesan_jobs_en_paralelo PASSED [ 90%]
tests/test_worker.py::test_cada_job_deja_una_traza_con_su_id PASSED      [ 93%]
tests/test_worker.py::test_el_worker_sobrevive_a_un_corte_de_redis PASSED [ 96%]
tests/test_worker.py::test_cerrar_observabilidad_vacia_el_buffer PASSED  [100%]
============================== 31 passed in 3.42s ==============================
```

## Prueba con la API real

| Qué | Resultado |
|---|---|
| 5 peticiones concurrentes | 5 DONE; tanda de 21,8 s (en serie serían ~96,8 s); el `POST` respondió en ≤ 37 ms |
| Phoenix: latencia de las 5 | p50 20,48 s · **p95 21,48 s** · p99 21,51 s |
| Phoenix: costo | **US$ 0,0044 por ejecución** en promedio (0,0035–0,0053); US$ 0,0222 la tanda (39.241 tokens) |
| Tarea crítica (`enviar_a`) | WAITING_APPROVAL con el borrador → reinicio de la API (sigue en WAITING_APPROVAL) → aprobación → DONE, informe enviado |
| Doble aprobación | 409, el grafo se reanuda una sola vez |
| Rechazo | DONE con `envio.estado = "rechazado"`, no se envía nada |
| Excepción en el grafo (modelo inexistente) | FAILED con `OpenAIModelNotFoundError: Error code: 404 …` |
