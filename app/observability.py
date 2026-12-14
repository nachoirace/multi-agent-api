"""Observabilidad con Arize Phoenix (OpenInference / OpenTelemetry).

- `iniciar_observabilidad()` registra el exportador de trazas hacia Phoenix e instrumenta LangChain/LangGraph: cada
  nodo del grafo, cada llamada al LLM (con tokens y modelo, de ahí Phoenix calcula el costo) y cada herramienta
  queda como un span.
- `tracer` sirve para decorar funciones propias (@tracer.chain, @tracer.tool). Mientras no se llame a
  `iniciar_observabilidad()` (por ejemplo en los tests) no exporta nada.
"""

import logging
import os

from openinference.instrumentation import OITracer, TraceConfig
from opentelemetry import trace

log = logging.getLogger(__name__)

tracer = OITracer(trace.get_tracer("multi-agent-api"), config=TraceConfig())


def iniciar_observabilidad() -> bool:
    if os.getenv("PHOENIX_ENABLED", "true").lower() != "true":
        log.info("Observabilidad desactivada (PHOENIX_ENABLED != true)")
        return False

    from openinference.instrumentation.langchain import LangChainInstrumentor
    from phoenix.otel import register

    proveedor = register(
        project_name=os.getenv("PHOENIX_PROJECT_NAME", "multi-agent-api"),
        endpoint=os.getenv("PHOENIX_COLLECTOR_ENDPOINT", "http://localhost:6006") + "/v1/traces",
        batch=True,  # exporta en segundo plano, no frena las requests
    )
    # instrumento sólo LangChain/LangGraph (no auto_instrument=True): si no, cada GET /tasks/{id} del polling sería
    # una traza más y el p95 mezclaría consultas de milisegundos con las ejecuciones del grafo
    LangChainInstrumentor().instrument(tracer_provider=proveedor)
    return True


def cerrar_observabilidad() -> None:
    """Al apagar la API o el worker: manda los spans que quedaron en el buffer. Los exporta en lotes, y el span raíz de
    un job es el último en cerrarse; sin esto, un reinicio justo después de un job deja la traza sin su raíz."""
    proveedor = trace.get_tracer_provider()
    if hasattr(proveedor, "shutdown"):
        proveedor.shutdown()
