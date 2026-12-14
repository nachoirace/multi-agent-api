"""El orquestador del Módulo 6 sigue funcionando igual adentro de la API (herramientas, delegación, rúbrica,
contexto mínimo, límite de pasos) y ahora tiene el nodo de aprobación humana."""

import operator
import typing

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState

from app.agents import analizar_sentimiento, buscar_documentos, calcular, crear_analista, crear_investigador
from app.graph import MAX_PASOS, construir_grafo, estado_inicial
from app.hitl import es_critica
from app.state import OrquestadorState
from tests.conftest import decision, guion, guion_completo

PEDIDO = "¿Cuánto crecieron las ventas en unidades de 2024 a 2025?"


async def no_enviar(destinatario: str, informe: str) -> None:
    raise AssertionError("sin aprobación no se tiene que mandar nada")


def texto_de(mensajes) -> str:
    return "\n".join(str(m.content) for m in mensajes)


async def correr(modelo, pedido=PEDIDO):
    return await construir_grafo(modelo, None, no_enviar).ainvoke(estado_inicial(pedido), {"recursion_limit": 40})


# --- Herramientas -----------------------------------------------------------------------------------------


async def test_buscar_documentos():
    assert (await buscar_documentos.ainvoke({"consulta": "ventas 2024"}))["resultados"][0]["id"] == "VENT-2024"
    assert (await buscar_documentos.ainvoke({"consulta": "opiniones de los clientes"}))["resultados"][0]["id"] == "RES-2025"
    assert "error" in await buscar_documentos.ainvoke({"consulta": "presupuesto de recursos humanos"})


@pytest.mark.parametrize("expresion", ["__import__('os').system('ls')", "2 ** 1000", "1 / 0"])
async def test_calcular_rechaza_lo_que_no_es_aritmetica(expresion):
    assert "error" in await calcular.ainvoke({"expresion": expresion})


async def test_calcular_y_sentimiento():
    assert (await calcular.ainvoke({"expresion": "(7100 - 6200) / 6200 * 100"}))["resultado"] == pytest.approx(14.5161)
    r = await analizar_sentimiento.ainvoke({"textos": ["Excelente, los recomiendo.", "Pésima. No los recomiendo."]})
    assert [d["sentimiento"] for d in r["detalle"]] == ["positivo", "negativo"]


def test_cada_agente_tiene_herramientas_acotadas():
    modelo = guion([], [])
    assert set(crear_investigador(modelo).nodes["tools"].bound.tools_by_name) == {"buscar_documentos"}
    assert set(crear_analista(modelo).nodes["tools"].bound.tools_by_name) == {"calcular", "analizar_sentimiento"}


# --- Estado y grafo -----------------------------------------------------------------------------------------


def test_estado():
    assert MessagesState in OrquestadorState.__orig_bases__
    assert operator.add in typing.get_type_hints(OrquestadorState, include_extras=True)["aportes"].__metadata__
    assert {"next_agent", "task_completed", "enviar_a", "envio"} <= set(OrquestadorState.__annotations__)


def test_estructura_del_grafo_con_hitl():
    grafo = construir_grafo(guion([], []), None, no_enviar).get_graph()
    assert set(grafo.nodes) == {"__start__", "supervisor", "investigador", "analista", "sintesis",
                                "aprobacion_humana", "__end__"}
    aristas = {(a.source, a.target, a.conditional) for a in grafo.edges}
    for destino in ("investigador", "analista", "sintesis"):
        assert ("supervisor", destino, True) in aristas
    assert ("sintesis", "aprobacion_humana", True) in aristas  # sólo si la tarea es crítica
    assert ("sintesis", "__end__", True) in aristas
    assert ("aprobacion_humana", "__end__", False) in aristas


def test_que_tarea_es_critica():
    assert es_critica({"enviar_a": "gerencia@empresa.com"}) is True
    assert es_critica({"enviar_a": None}) is False
    assert es_critica({}) is False


# --- Flujo del orquestador ------------------------------------------------------------------------------------


async def test_delegacion_completa_sin_tarea_critica():
    final = await correr(guion_completo())
    assert [a["agente"] for a in final["aportes"]] == ["investigador", "analista"]
    assert final["aportes"][1]["herramientas"] == ["calcular(expresion='(7100 - 6200) / 6200 * 100')"]
    assert final["messages"][-1].name == "sintesis"
    assert final["task_completed"] is True and final["envio"] is None


async def test_contexto_minimo_para_cada_especialista():
    modelo = guion_completo()
    await correr(modelo)
    entrada_investigador = texto_de(modelo.recibido_por_agentes[0])
    entrada_analista = texto_de(modelo.recibido_por_agentes[2])
    assert "Buscá las ventas" in entrada_investigador and PEDIDO not in entrada_investigador
    assert "2024: 6200 unidades [VENT-2024]" in entrada_analista and PEDIDO not in entrada_analista


async def test_el_supervisor_pide_refinar():
    modelo = guion(
        [decision("investigador", "Buscá ventas."), decision("analista", "Calculá."),
         decision("analista", "Usaste 6000 pero el investigador trajo 6200: recalculá."), decision("FINALIZAR")],
        [AIMessage("2024: 6200 [VENT-2024]. 2025: 7100 [VENT-2025]."), AIMessage("+18,33% (6000 → 7100)"),
         AIMessage("+14,52% (6200 → 7100)"), AIMessage("Crecieron 14,52%.")],
    )
    final = await correr(modelo)
    assert [a["agente"] for a in final["aportes"]] == ["investigador", "analista", "analista"]
    assert "recalculá" in texto_de(modelo.recibido_por_agentes[2])


async def test_limite_de_pasos():
    modelo = guion(
        [decision("investigador", "Buscá de nuevo.") for _ in range(MAX_PASOS)],
        [AIMessage(f"Nada nuevo ({i}).") for i in range(MAX_PASOS)] + [AIMessage("Respuesta parcial.")],
    )
    final = await correr(modelo)
    assert len(modelo.recibido_por_supervisor) == MAX_PASOS
    assert final["messages"][-1].content == "Respuesta parcial."
