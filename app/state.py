"""Estado compartido del orquestador (el del Módulo 6 + lo que necesita la aprobación humana)."""

import operator
from typing import Annotated, Any, TypedDict

from langgraph.graph import MessagesState


class Aporte(TypedDict):
    """Lo que entregó un especialista en una intervención: quién, qué se le pidió, qué devolvió y con qué herramientas."""

    agente: str
    instruccion: str
    resultado: str
    herramientas: list[str]


class OrquestadorState(MessagesState):
    aportes: Annotated[list[Aporte], operator.add]  # se acumulan, nunca se pisan
    next_agent: str        # lo que decidió el supervisor: "investigador", "analista" o "FINALIZAR"
    instruccion: str       # la tarea puntual para el especialista elegido
    pasos: int             # decisiones del supervisor (para cortar loops)
    task_completed: bool   # True cuando la síntesis ya escribió la respuesta
    enviar_a: str | None   # si viene un destinatario, hay que mandarle el informe → acción crítica
    envio: dict[str, Any] | None  # cómo terminó el envío (enviado / rechazado)
