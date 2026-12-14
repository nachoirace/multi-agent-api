"""Human-in-the-loop: qué tareas son críticas, el nodo que pausa el grafo y el endpoint para aprobar o rechazar.

Regla de negocio: mandar el informe a un destinatario externo es una acción con efectos secundarios (no se puede
deshacer), así que el grafo se frena antes de hacerlo y espera a que una persona apruebe.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from langchain_core.messages import AIMessage
from langgraph.types import interrupt
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app import jobs
from app.observability import tracer
from app.state import OrquestadorState

BANDEJA_DE_SALIDA = "informes_enviados"  # lista de Redis donde quedan los "mails" enviados (envío simulado)

Enviador = Callable[[str, str], Awaitable[None]]


class DecisionHumana(BaseModel):
    aprobado: bool
    comentario: str = Field(default="", max_length=500)


def es_critica(state: OrquestadorState) -> bool:
    """La tarea es crítica si termina con un efecto hacia afuera: mandarle el informe a alguien."""
    return bool(state.get("enviar_a"))


def ruta_post_sintesis(state: OrquestadorState) -> str:
    return "aprobacion_humana" if es_critica(state) else "__end__"


def crear_enviador(redis: Redis) -> Enviador:
    @tracer.tool(name="enviar_informe")
    async def enviar_informe(destinatario: str, informe: str) -> None:
        """El efecto secundario: en este prototipo el "mail" queda en una lista de Redis en vez de salir por SMTP."""
        registro = {"destinatario": destinatario, "informe": informe,
                    "enviado_en": datetime.now(timezone.utc).isoformat()}
        await redis.rpush(BANDEJA_DE_SALIDA, json.dumps(registro, ensure_ascii=False))

    return enviar_informe


def crear_nodo_aprobacion(enviar: Enviador):
    async def aprobacion_humana(state: OrquestadorState) -> dict[str, Any]:
        borrador = state["messages"][-1].content
        # interrupt() frena el grafo acá y guarda el estado en el checkpointer. Cuando llega la decisión, el nodo se
        # vuelve a ejecutar desde el principio y interrupt() devuelve lo que mandó la persona. Por eso el envío va
        # DESPUÉS del interrupt: si estuviera antes, se mandaría dos veces.
        respuesta = interrupt(
            {
                "accion": "enviar_informe",
                "destinatario": state["enviar_a"],
                "motivo": "Enviar el informe a un destinatario externo no se puede deshacer: requiere aprobación.",
                "borrador": borrador,
            }
        )
        decision = DecisionHumana.model_validate(respuesta)
        if decision.aprobado:
            await enviar(state["enviar_a"], borrador)
            envio = {"estado": "enviado", "destinatario": state["enviar_a"], "comentario": decision.comentario}
            texto = f"Informe enviado a {state['enviar_a']} (aprobado por una persona)."
        else:
            envio = {"estado": "rechazado", "destinatario": state["enviar_a"], "comentario": decision.comentario}
            texto = f"Envío a {state['enviar_a']} rechazado por una persona: no se mandó nada."
        return {"envio": envio, "messages": [AIMessage(texto, name="aprobacion_humana")]}

    return aprobacion_humana


# --- Endpoint de aprobación ---------------------------------------------------------------------------------

router = APIRouter(tags=["human-in-the-loop"])


@router.post("/tasks/{job_id}/approve", status_code=202)
async def aprobar_tarea(job_id: str, decision: DecisionHumana, request: Request) -> dict[str, Any]:
    redis: Redis = request.app.state.redis
    # sólo se puede decidir sobre un job que está esperando: así una doble aprobación no reanuda dos veces
    if not await jobs.pasar_a_reanudar(redis, job_id):
        job = await jobs.obtener(redis, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="No existe ese job_id (o ya expiró)")
        raise HTTPException(status_code=409, detail=f"El job está en {job['status']}, no esperando aprobación")
    await jobs.encolar(redis, {"job_id": job_id, "accion": "reanudar", "decision": decision.model_dump()})
    return {"job_id": job_id, "status": jobs.Estado.PENDING, "decision": decision.model_dump()}
