# API de producción del orquestador multi-agente

API REST (FastAPI) que expone el orquestador multi-agente del Módulo 6 (supervisor + investigador + analista +
síntesis) con lo necesario para correrlo en producción:

- **Endpoints asíncronos:** `POST /tasks` encola el pedido y devuelve un `job_id` al instante. El trabajo lo hacen
  workers en segundo plano.
- **Redis:** guarda el estado de cada job, la cola y los **checkpoints de LangGraph** (`AsyncRedisSaver`).
- **Observabilidad con Arize Phoenix:** cada ejecución es una traza con un span por nodo, por llamada al LLM (tokens
  y costo) y por herramienta.
- **Human-in-the-loop:** si la tarea es crítica (mandar el informe a un destinatario externo), el grafo se frena
  antes de hacerlo y espera `POST /tasks/{id}/approve`.

## Arquitectura

```mermaid
flowchart LR
    C[Cliente] -- "POST /tasks<br/>GET /tasks/{id}<br/>POST /tasks/{id}/approve" --> API[FastAPI]
    API -- "job:{id} (hash)<br/>cola:tareas (lista)" --> R[(Redis 8)]
    R -- BLPOP --> W[Workers asyncio x5]
    W --> G[Grafo LangGraph<br/>supervisor · investigador · analista<br/>síntesis · aprobación humana]
    G -- checkpoints --> R
    G -- LLM --> O[OpenAI]
    W -- trazas OTLP --> P[Arize Phoenix]
```

Estados de un job:

```mermaid
stateDiagram-v2
    [*] --> PENDING: POST /tasks
    PENDING --> RUNNING: un worker lo toma
    RUNNING --> DONE
    RUNNING --> FAILED: excepción en el grafo
    RUNNING --> WAITING_APPROVAL: tarea crítica (interrupt)
    WAITING_APPROVAL --> PENDING: POST /tasks/{id}/approve
```

## Estructura

```
├── app/
│   ├── main.py            # FastAPI: POST /tasks, GET /tasks/{id}, /health; levanta los workers
│   ├── graph.py           # orquestador del M6 + checkpointer + nodo de aprobación
│   ├── worker.py          # consume la cola, corre/reanuda el grafo y actualiza el estado (PENDING/RUNNING/…)
│   ├── jobs.py            # estado de los jobs en Redis
│   ├── observability.py   # Phoenix (OpenInference) + decoradores de trazas
│   ├── hitl.py            # qué es crítico, nodo con interrupt() y POST /tasks/{id}/approve
│   ├── state.py           # estado del grafo (MessagesState + aportes + envío)
│   ├── agents/            # investigador y analista (del M6)
│   └── data/documentos.json
├── scripts/prueba_carga.py   # las 5 peticiones concurrentes
├── screenshots/              # capturas de Phoenix (trazas, costo, p95, HITL, FAILED)
├── tests/
├── docker-compose.yml        # Redis 8 + Phoenix + la API
├── Dockerfile
├── evaluacion.md             # checklist de la consigna y salida de los tests
├── .env.example
└── requirements.txt
```

## Cómo levantarlo

Requiere **Python 3.12+**, **Docker** (para Redis 8 y Phoenix) y una API key de OpenAI.

**1. Redis y Phoenix**

```bash
docker compose up -d redis phoenix
```

- Redis queda en `localhost:6379`. Tiene que ser **Redis 8** (o Redis Stack): el `RedisSaver` de LangGraph usa los
  módulos JSON y Search, que Redis 8 ya trae.
- Phoenix queda en <http://localhost:6006>: ahí se ven las trazas.
- Sin Docker, Phoenix también se puede levantar con `phoenix serve` (viene en `requirements.txt`).

**2. Entorno de Python**

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt     # incluye pytest
cp .env.example .env                # y completá OPENAI_API_KEY
```

**3. La API**

```bash
uvicorn app.main:app --port 8000
```

Arranca con 5 workers adentro (`WORKER_CONCURRENCY`). Para correr los workers en otro proceso:
`WORKERS_EN_API=false uvicorn app.main:app` en una terminal y `python -m app.worker` en otra. Como la cola, el estado
y los checkpoints están en Redis, cualquier worker puede tomar o reanudar cualquier job.

**Todo con Docker:** `docker compose up -d --build` levanta Redis, Phoenix y la API (lee `OPENAI_API_KEY` del `.env`).

| Variable | Default | Descripción |
|---|---|---|
| `OPENAI_API_KEY` | – | API key de OpenAI (obligatoria) |
| `OPENAI_MODEL` | `gpt-4.1-mini` | Modelo de los agentes |
| `REDIS_URL` | `redis://localhost:6379` | Redis 8 / Redis Stack |
| `WORKERS_EN_API` | `true` | Si la API levanta los workers |
| `WORKER_CONCURRENCY` | `5` | Jobs en paralelo |
| `PHOENIX_ENABLED` | `true` | Mandar trazas a Phoenix |
| `PHOENIX_COLLECTOR_ENDPOINT` | `http://localhost:6006` | Dónde está Phoenix |
| `PHOENIX_PROJECT_NAME` | `multi-agent-api` | Proyecto de Phoenix |

## Cómo se usa

```bash
curl -X POST localhost:8000/tasks -H 'content-type: application/json' \
  -d '{"pedido": "¿Cómo evolucionaron las ventas de los Aura X en 2025 respecto de 2024?"}'
# {"job_id": "4ff91cee-…", "status": "PENDING", "estado_url": "/tasks/4ff91cee-…"}     ← en ~20 ms

curl localhost:8000/tasks/4ff91cee-…
# {"status": "RUNNING", …}  →  {"status": "DONE", "resultado": "…", "aportes": [{"agente": "investigador", …}]}
```

La documentación interactiva de los endpoints está en <http://localhost:8000/docs>.

### Human-in-the-loop

Si el pedido trae `enviar_a`, el informe se manda a ese mail. Eso es un **efecto secundario que no se puede deshacer**,
así que la tarea es crítica (regla en `hitl.es_critica`). El grafo corre normal y, después de la síntesis, el nodo
`aprobacion_humana` llama a `interrupt()`: el grafo se frena, el estado queda guardado en Redis y el job pasa a
`WAITING_APPROVAL` con el borrador para revisar.

Salida real:

```bash
curl -X POST localhost:8000/tasks -H 'content-type: application/json' -d '{
  "pedido": "Armá un resumen de las ventas 2025 vs 2024 de los Aura X y de lo que opinan los clientes.",
  "enviar_a": "gerencia@empresa.com"}'

curl localhost:8000/tasks/3a941834-…
```
```json
{
  "status": "WAITING_APPROVAL",
  "aprobacion_pendiente": {
    "accion": "enviar_informe",
    "destinatario": "gerencia@empresa.com",
    "motivo": "Enviar el informe a un destinatario externo no se puede deshacer: requiere aprobación.",
    "borrador": "Resumen de ventas Aura X 2025 vs 2024 y opinión de clientes:\n\nVentas:\n- Unidades vendidas totales:\n  - 2024: 6.200 unida…"
  }
}
```

En ese punto **reinicié la API**: el job siguió en `WAITING_APPROVAL`, porque la pausa vive en Redis y no en memoria.
Después aprobé:

```bash
curl -X POST localhost:8000/tasks/3a941834-…/approve -H 'content-type: application/json' \
  -d '{"aprobado": true, "comentario": "Revisado, mandalo."}'
# {"status": "PENDING", "decision": {"aprobado": true, "comentario": "Revisado, mandalo."}}

curl localhost:8000/tasks/3a941834-…
# {"status": "DONE", "envio": {"estado": "enviado", "destinatario": "gerencia@empresa.com", "comentario": "Revisado, mandalo."}, …}
```

- El worker reanuda el grafo con `Command(resume=decision)`: `interrupt()` devuelve la decisión y recién ahí se
  manda el informe. En este prototipo el envío queda en la lista `informes_enviados` de Redis en vez de salir por SMTP.
- Con `{"aprobado": false}` no se manda nada y el job termina con `envio.estado = "rechazado"`.
- Sólo se puede aprobar un job en `WAITING_APPROVAL`: el cambio de estado es atómico (`WATCH`/`MULTI`), así que una
  segunda aprobación devuelve **409** y el grafo no se reanuda dos veces.

### Errores en segundo plano

Si el grafo tira una excepción, el worker la captura y el job pasa a **`FAILED`** con el error. El cliente no se queda
haciendo polling para siempre. Corrida real con un modelo que no existe:

```json
{"status": "FAILED", "error": "OpenAIModelNotFoundError: Error code: 404 - The model `modelo-que-no-existe` does not exist or you do not have access to it."}
```

Además, si se corta la conexión con Redis el worker no se muere: espera un segundo y vuelve a intentar.

## Prueba de carga: 5 peticiones concurrentes

Con Redis, Phoenix y la API levantados:

```bash
python scripts/prueba_carga.py
```

Salida real (`gpt-4.1-mini`):

```
job_id                                estado             POST (ms)  total (s)  pedido
4ff91cee-33fa-4cb1-9e8c-1aa0340ba7a1  DONE                      37       21.8  ¿Cómo evolucionaron las ventas de los auricul…
b70b804b-76b6-439e-9f5a-bdfd1d192a47  DONE                      14       20.8  ¿Qué opinan los clientes de los Aura X? Anali…
527c837d-3c77-432d-aa08-45d321721678  DONE                      14       13.2  ¿Cuántas devoluciones hubo en 2025, cuáles fu…
4b42df86-f11e-47a7-825d-c9c70b48806d  DONE                      16       19.3  ¿Cuánto vendieron los Aura X en el Q4 de 2025…
06aeaa97-936b-402c-8692-a4027d10dce6  DONE                      14       21.8  ¿Qué hizo la competencia en 2025 y cómo se co…

Tiempo total de la tanda: 21.8 s (si fueran en serie: ~96.8 s)
Latencia vista por el cliente: p50 20.8 s · p95 21.8 s
El POST respondió en 37 ms como máximo (no espera al grafo)
```

- El `POST` responde en milisegundos aunque el grafo tarde 20 s.
- Los 5 jobs corren en paralelo: la tanda tarda lo mismo que el job más lento.

## Observabilidad (Arize Phoenix)

- `app/observability.py` registra el exportador OTLP hacia Phoenix e instrumenta LangChain/LangGraph con
  OpenInference. Cada nodo del grafo, cada llamada a `ChatOpenAI` (con modelo y tokens, de donde Phoenix calcula el
  costo) y cada herramienta queda como un span.
- Funciones propias decoradas: `@tracer.chain` en `Worker.procesar` (el span raíz de cada job, con `job.id`) y
  `@tracer.tool` en `enviar_informe`.
- `session_id = job_id`: la corrida que se pausa y la que se reanuda quedan agrupadas en la misma sesión de Phoenix.
- Al apagar la API se vacía el buffer de spans. Sin eso, un reinicio justo después de un job dejaba la traza sin su
  span raíz: me pasó en la prueba de HITL y por eso está.
- Apagué la telemetría HTTP propia de FastAPI. Si no, cada `GET /tasks/{id}` del polling era una traza más y el p95
  mezclaba consultas de milisegundos con ejecuciones del grafo.

### Métricas de las 5 peticiones concurrentes

| Métrica (Phoenix) | Valor |
|---|---|
| **Latencia p95** | **21,48 s** (p50 20,48 s · p99 21,51 s) |
| **Costo por ejecución** | **US$ 0,0044 en promedio** (entre US$ 0,0035 y US$ 0,0053) |
| Costo total de la tanda | US$ 0,0222 · 39.241 tokens · 40 llamadas a `gpt-4.1-mini` |

| Traza (job) | Latencia | Tokens | Costo |
|---|---|---|---|
| 527c837d (devoluciones) | 13,0 s | 6.471 | US$ 0,0035 |
| 4b42df86 (Q4 vs Q3) | 19,2 s | 7.834 | US$ 0,0044 |
| b70b804b (reseñas) | 20,5 s | 7.985 | US$ 0,0046 |
| 06aeaa97 (competencia) | 21,3 s | 8.893 | US$ 0,0053 |
| 4ff91cee (ventas 2024 vs 2025) | 21,5 s | 8.058 | US$ 0,0043 |

### Lectura del dashboard

- **Dónde se concentra la latencia:** todo el tiempo está en las llamadas al LLM. Las 25 llamadas a herramientas
  (`buscar_documentos`, `calcular`, `analizar_sentimiento`) suman 0,09 s en total.
- **Por nodo, en un job promedio de 19 s:**
  - **analista:** 7,4 s (39%). Hace varias rondas modelo → `calcular` → modelo, una cuenta por vez.
  - **supervisor:** 6,8 s (36%). Son 3 decisiones de 2,3 s cada una.
  - **investigador:** 2,9 s.
  - **síntesis:** 2,0 s.
- **Qué nodo consume más tokens:** el **supervisor**, con 14.748 tokens (38%). En cada decisión recibe la rúbrica
  más todos los aportes acumulados, así que su contexto crece paso a paso. Lo siguen el analista (9.769, 25%), el
  investigador (9.605, 24%) y la síntesis (5.119, 13%).
- **Qué optimizaría con esto:**
  - pasarle al supervisor un resumen de los aportes en vez del texto completo;
  - que el analista pida varias cuentas en una misma vuelta (tool calls en paralelo).

  Las dos cosas bajan tokens y latencia sin tocar la calidad.

### Capturas

| | |
|---|---|
| Las 5 trazas de la prueba concurrente, con latencia, tokens y costo | ![](screenshots/01_trazas_5_concurrentes.png) |
| Una traza por dentro: span raíz `procesar_job` → nodos → `ChatOpenAI` y herramientas | ![](screenshots/02_traza_detalle.png) |
| **Costo por ejecución** (desglose input/output de una traza) | ![](screenshots/03_costo_por_ejecucion.png) |
| **Latencia p95** de la tanda (tooltip: p95 21,48 s) | ![](screenshots/04_latencia_p95.png) |
| Costo total por modelo | ![](screenshots/05_costo_total.png) |
| HITL: la misma sesión con la corrida pausada (`WAITING_APPROVAL`) y la reanudada | ![](screenshots/06_hitl_sesion_pausa_y_reanudacion.png) |
| HITL: la reanudación aprobada ejecuta `aprobacion_humana` → `enviar_informe` | ![](screenshots/07_hitl_aprobacion_enviar_informe.png) |
| Un job que falla: el error sube por los spans y el job queda `FAILED` | ![](screenshots/08_job_failed.png) |

## Cómo no se bloquea el event loop

- Todo es async nativo: Redis con `redis.asyncio`, el grafo con `ainvoke`, el LLM con `ChatOpenAI` async.
- Los endpoints sólo tocan Redis, nunca el grafo.
- Los workers esperan con `BLPOP` asíncrono, con timeout de 2 s (menor que el `socket_timeout` de 5 s de redis-py).
- Las trazas se exportan en lotes, en segundo plano.

## Tests

```bash
pytest                 # 31 tests, sin red ni API key (Redis falso + modelo falso)
                       # el de integración corre si hay un Redis 8 en REDIS_URL; si no, se saltea
pytest -m integracion  # sólo el de integración (docker compose up -d redis)
```

Cubren:

- el orquestador del M6 (herramientas, delegación, contexto mínimo, refinamiento, límite de pasos);
- los endpoints: 202 inmediato, validación, 404 y 409;
- el estado en Redis;
- el worker: `DONE`, `FAILED`, pausa y reanudación con aprobación o rechazo, 5 workers en paralelo y que sobrevive a
  un corte de Redis;
- las trazas: span raíz con `job.id` y sin el cliente de Redis adentro, y el vaciado del buffer;
- con Redis real: un job pausado que se reanuda desde Redis con otro checkpointer, como si fuera otro proceso.
