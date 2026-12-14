"""El orquestador multi-agente del Módulo 6 (supervisor + investigador + analista + síntesis), ahora con un
checkpointer (Redis en la API) y un nodo de aprobación humana para las tareas críticas.

    START → supervisor ──→ investigador ──┐
              ▲  │ └────→ analista ──────┤
              └──┼───────────────────────┘   (los especialistas siempre vuelven al supervisor)
                 └──(FINALIZAR)──→ sintesis ──(¿tarea crítica?)──→ aprobacion_humana → END
                                          └───────(no)──────────→ END
"""

import os
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, Field

from app.agents import crear_analista, crear_investigador
from app.hitl import Enviador, crear_nodo_aprobacion, ruta_post_sintesis
from app.state import Aporte, OrquestadorState

MAX_PASOS = 6           # decisiones del supervisor por pedido: después de esto finaliza sí o sí
RECURSION_LIMIT = 40    # red de seguridad de LangGraph (cada agente interno también cuenta pasos)

SUPERVISOR_PROMPT = """Sos el supervisor de un equipo de análisis. No investigás ni calculás: decidís quién trabaja \
y controlás la calidad antes de entregar.

Equipo:
- investigador: busca en la base documental interna (ventas, reseñas, devoluciones, marketing, competencia) y \
devuelve los datos con el id del documento. No calcula.
- analista: hace cálculos con una calculadora y análisis de sentimiento de reseñas, sobre los datos del \
investigador (los recibe automáticamente). No busca.

Rúbrica: sólo podés elegir FINALIZAR si se cumplen TODAS:
1. Cada parte del pedido tiene datos del investigador con el documento de origen.
2. Todo número derivado (variaciones, totales, porcentajes, facturación) lo calculó el analista con su herramienta.
3. Los valores de origen que usó el analista coinciden con los que trajo el investigador (sin contradicciones).
4. Si el pedido incluye opiniones o reseñas, el analista las procesó con analizar_sentimiento.

Si algo no se cumple, mandá al especialista que corresponda a completar o corregir, diciendo exactamente qué falta \
o qué está mal. Si un especialista ya dijo que un dato no existe en la base, no le pidas lo mismo otra vez: finalizá \
y la respuesta va a aclarar ese faltante.
La redacción final (resumen, conclusiones, recomendación) la escribe la síntesis después de FINALIZAR: no se la \
pidas a los especialistas.
La instrucción tiene que ser autocontenida: el especialista NO ve la conversación ni tus evaluaciones."""

SINTESIS_PROMPT = """Escribí la respuesta final para el usuario usando SÓLO los aportes de los especialistas.
- Respondé todo lo que pidió, en español, claro y breve (podés usar viñetas).
- Citá el documento de origen de los datos entre corchetes, por ejemplo [VENT-2025].
- Montos y cantidades con separador de miles (ej. 7.100 unidades, $319.500.000).
- No hagas cuentas nuevas: los números salen de los aportes tal cual.
- Si falta información o un especialista no la encontró, decilo; no completes con datos propios."""


class DecisionSupervisor(BaseModel):
    evaluacion: str = Field(description="Qué aportó cada especialista hasta ahora y qué punto de la rúbrica falta (breve).")
    siguiente: Literal["investigador", "analista", "FINALIZAR"] = Field(description="Quién trabaja ahora, o FINALIZAR.")
    instruccion: str = Field(
        default="",
        description="Tarea concreta y autocontenida para el especialista elegido. Vacía si es FINALIZAR.",
    )


def crear_modelo() -> BaseChatModel:
    return ChatOpenAI(model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"), temperature=0)


def pedido_del_usuario(state: OrquestadorState) -> str:
    # el pedido es el primer mensaje del usuario (los demás mensajes son de los agentes)
    return next(m.content for m in state["messages"] if isinstance(m, HumanMessage))


def resumen_de_aportes(aportes: list[Aporte]) -> str:
    if not aportes:
        return "(todavía no hay aportes)"
    return "\n\n".join(
        f"[{i}] {a['agente']}\n- instrucción: {a['instruccion']}\n- herramientas: {', '.join(a['herramientas']) or 'ninguna'}"
        f"\n- resultado:\n{a['resultado']}"
        for i, a in enumerate(aportes, 1)
    )


def construir_grafo(modelo: BaseChatModel, checkpointer: BaseCheckpointSaver | None, enviar: Enviador) -> CompiledStateGraph:
    decidir = modelo.with_structured_output(DecisionSupervisor)  # el Literal obliga a elegir un nodo válido
    especialistas = {"investigador": crear_investigador(modelo), "analista": crear_analista(modelo)}

    async def supervisor(state: OrquestadorState) -> dict[str, Any]:
        pasos = state.get("pasos", 0) + 1
        if pasos > MAX_PASOS:
            # condición de parada dura: si no terminó en MAX_PASOS, cierro con lo que haya
            aviso = f"Llegué al límite de {MAX_PASOS} pasos: cierro con la información que hay."
            return {"next_agent": "FINALIZAR", "instruccion": "", "pasos": pasos,
                    "messages": [AIMessage(aviso, name="supervisor")]}

        consulta = (
            f"Pedido del usuario:\n{pedido_del_usuario(state)}\n\n"
            f"Aportes hasta ahora (paso {pasos} de {MAX_PASOS}):\n{resumen_de_aportes(state.get('aportes', []))}"
        )
        decision = await decidir.ainvoke([SystemMessage(SUPERVISOR_PROMPT), HumanMessage(consulta)])
        texto = f"{decision.evaluacion}\n→ {decision.siguiente}" + (f": {decision.instruccion}" if decision.instruccion else "")
        return {
            "next_agent": decision.siguiente,
            "instruccion": decision.instruccion,
            "pasos": pasos,
            "messages": [AIMessage(texto, name="supervisor")],
        }

    def nodo_especialista(nombre: str):
        agente = especialistas[nombre]

        async def nodo(state: OrquestadorState) -> dict[str, Any]:
            # contexto mínimo: el especialista recibe la instrucción, no toda la conversación.
            # El analista además recibe lo que trajo el investigador (son los datos que tiene que procesar).
            texto = state["instruccion"]
            if nombre == "analista":
                datos = [a["resultado"] for a in state.get("aportes", []) if a["agente"] == "investigador"]
                texto += "\n\nDatos del investigador:\n" + ("\n---\n".join(datos) or "(no hay datos todavía)")

            salida = await agente.ainvoke({"messages": [HumanMessage(texto)]})
            resultado = salida["messages"][-1].content
            herramientas = [
                f"{tc['name']}({', '.join(f'{k}={v!r}' for k, v in tc['args'].items())})"
                for m in salida["messages"] if isinstance(m, AIMessage) for tc in m.tool_calls
            ]
            aporte: Aporte = {"agente": nombre, "instruccion": state["instruccion"], "resultado": resultado,
                              "herramientas": herramientas}
            return {"aportes": [aporte], "messages": [AIMessage(resultado, name=nombre)]}

        return nodo

    async def sintesis(state: OrquestadorState) -> dict[str, Any]:
        consulta = f"Pedido del usuario:\n{pedido_del_usuario(state)}\n\nAportes:\n{resumen_de_aportes(state.get('aportes', []))}"
        respuesta = await modelo.ainvoke([SystemMessage(SINTESIS_PROMPT), HumanMessage(consulta)])
        return {"messages": [AIMessage(respuesta.content, name="sintesis")], "task_completed": True}

    def ruta_supervisor(state: OrquestadorState) -> Literal["investigador", "analista", "sintesis"]:
        return "sintesis" if state["next_agent"] == "FINALIZAR" else state["next_agent"]

    grafo = StateGraph(OrquestadorState)
    grafo.add_node("supervisor", supervisor)
    grafo.add_node("investigador", nodo_especialista("investigador"))
    grafo.add_node("analista", nodo_especialista("analista"))
    grafo.add_node("sintesis", sintesis)
    grafo.add_node("aprobacion_humana", crear_nodo_aprobacion(enviar))

    grafo.add_edge(START, "supervisor")
    grafo.add_conditional_edges("supervisor", ruta_supervisor)  # los destinos salen del Literal del return
    grafo.add_edge("investigador", "supervisor")
    grafo.add_edge("analista", "supervisor")
    # después de la síntesis: si la tarea es crítica (hay que mandar el informe afuera) se frena a esperar aprobación
    grafo.add_conditional_edges("sintesis", ruta_post_sintesis, {"aprobacion_humana": "aprobacion_humana", END: END})
    grafo.add_edge("aprobacion_humana", END)

    # con checkpointer, cada paso queda guardado por thread_id (el job_id): así se puede pausar y reanudar
    return grafo.compile(checkpointer=checkpointer)


def estado_inicial(pedido: str, enviar_a: str | None = None) -> dict[str, Any]:
    return {"messages": [HumanMessage(pedido)], "aportes": [], "pasos": 0, "next_agent": "", "instruccion": "",
            "task_completed": False, "enviar_a": enviar_a, "envio": None}


def config_del_job(job_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": job_id}, "recursion_limit": RECURSION_LIMIT,
            "metadata": {"job_id": job_id}, "run_name": "orquestador"}
