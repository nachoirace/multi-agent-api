"""Fixtures compartidas: Redis falso (fakeredis) y un chat model falso que sigue un guion."""

import os
from typing import Any

import pytest
from fakeredis import FakeAsyncRedis
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import RunnableLambda

os.environ.setdefault("OPENAI_API_KEY", "test")  # nunca se llama a la API: todos los tests usan el modelo falso

from app.graph import DecisionSupervisor  # noqa: E402


class ModeloDeGuion(GenericFakeChatModel):
    """Para los agentes devuelve los mensajes del guion en orden; para el supervisor, las decisiones en orden."""

    decisiones: list[DecisionSupervisor] = []
    recibido_por_supervisor: list[list[BaseMessage]] = []
    recibido_por_agentes: list[Any] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ModeloDeGuion":
        return self

    def with_structured_output(self, schema: Any, **kwargs: Any) -> RunnableLambda:
        async def decidir(mensajes: list[BaseMessage]) -> DecisionSupervisor:
            self.recibido_por_supervisor.append(list(mensajes))
            return self.decisiones.pop(0)

        return RunnableLambda(decidir)

    async def ainvoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
        self.recibido_por_agentes.append(list(input) if isinstance(input, list) else input)
        return await super().ainvoke(input, *args, **kwargs)


def guion(decisiones: list[DecisionSupervisor], mensajes: list[AIMessage]) -> ModeloDeGuion:
    return ModeloDeGuion(messages=iter(mensajes), decisiones=decisiones, recibido_por_supervisor=[], recibido_por_agentes=[])


def decision(siguiente: str, instruccion: str = "") -> DecisionSupervisor:
    return DecisionSupervisor(evaluacion="evaluación de prueba", siguiente=siguiente, instruccion=instruccion)


def pide(nombre: str, args: dict[str, Any], id_: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": nombre, "args": args, "id": id_}])


def guion_completo() -> ModeloDeGuion:
    """supervisor → investigador (busca) → supervisor → analista (calcula) → supervisor → FINALIZAR → síntesis."""
    return guion(
        [
            decision("investigador", "Buscá las ventas en unidades de 2024 y 2025."),
            decision("analista", "Calculá la variación porcentual de unidades 2024 → 2025."),
            decision("FINALIZAR"),
        ],
        [
            pide("buscar_documentos", {"consulta": "ventas 2024 2025"}, "c1"),
            AIMessage("2024: 6200 unidades [VENT-2024]. 2025: 7100 unidades [VENT-2025]."),
            pide("calcular", {"expresion": "(7100 - 6200) / 6200 * 100"}, "c2"),
            AIMessage("Variación: +14,52% (6200 → 7100) [VENT-2024] [VENT-2025]."),
            AIMessage("Las ventas crecieron un 14,52%: de 6.200 a 7.100 unidades [VENT-2024] [VENT-2025]."),
        ],
    )


@pytest.fixture
async def redis():
    cliente = FakeAsyncRedis(decode_responses=True)
    yield cliente
    await cliente.flushall()
    await cliente.aclose()
