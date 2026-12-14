"""Agente analista: procesa los datos que trajo el investigador (cálculos y sentimiento). No busca nada."""

import ast
import operator
import re
import unicodedata
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import tool
from pydantic import BaseModel, Field

ANALISTA_PROMPT = """Sos el analista del equipo. Procesás los datos que te pasan (vienen del investigador, con el id \
del documento entre corchetes).
- Todo número que derives (totales, diferencias, variaciones porcentuales, facturación) lo calculás con la herramienta \
calcular, nunca de cabeza. Escribí los números sin separador de miles (1200, no 1.200).
- Para opiniones o reseñas de clientes usá analizar_sentimiento pasándole cada reseña como un texto separado.
- Usá sólo los datos que recibiste: no inventes ni busques otros. Si falta algún dato para lo que te piden, decilo.
- Respondé con los resultados (copiados tal cual los devolvió la herramienta), la cuenta que hiciste y el id del \
documento de donde salió cada dato de origen."""

# --- calcular: evalúa sólo aritmética, sin eval() -----------------------------------------------

_OPERACIONES = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _evaluar(nodo: ast.AST) -> float:
    if isinstance(nodo, ast.Expression):
        return _evaluar(nodo.body)
    if isinstance(nodo, ast.Constant) and type(nodo.value) in (int, float):
        return nodo.value
    if isinstance(nodo, ast.BinOp) and type(nodo.op) in _OPERACIONES:
        derecha = _evaluar(nodo.right)
        if isinstance(nodo.op, ast.Pow) and abs(derecha) > 10:
            raise ValueError("exponente demasiado grande")
        return _OPERACIONES[type(nodo.op)](_evaluar(nodo.left), derecha)
    if isinstance(nodo, ast.UnaryOp) and type(nodo.op) in _OPERACIONES:
        return _OPERACIONES[type(nodo.op)](_evaluar(nodo.operand))
    raise ValueError("sólo se permiten números, + - * / ** y paréntesis")


class CalcularInput(BaseModel):
    expresion: str = Field(
        min_length=1,
        description="Expresión aritmética con números sin separador de miles, ej. '(7100 - 6200) / 6200 * 100'.",
    )


@tool(args_schema=CalcularInput)
async def calcular(expresion: str) -> dict[str, Any]:
    """Calcula una expresión aritmética (suma, resta, multiplicación, división, potencia y paréntesis) y devuelve el resultado exacto. Usala para TODO número que derives: totales, diferencias, variaciones porcentuales ((nuevo - viejo) / viejo * 100), facturación (unidades * precio), promedios. Si la expresión no es válida devuelve un error."""
    try:
        resultado = _evaluar(ast.parse(expresion, mode="eval"))
    except ZeroDivisionError:
        return {"error": "División por cero."}
    except (SyntaxError, ValueError) as e:
        return {"error": f"Expresión inválida: {e}"}
    return {"expresion": expresion, "resultado": round(resultado, 4)}


# --- analizar_sentimiento: léxico simple de palabras positivas y negativas ------------------------

POSITIVAS = {
    "bueno", "buena", "buenos", "buenas", "bien", "excelente", "excelentes", "genial", "geniales", "recomiendo",
    "recomendable", "comodo", "comoda", "comodos", "comodas", "perfecto", "perfecta", "perfectos", "perfectas",
    "rapido", "rapida", "rapidos", "resistente", "resistentes", "liviano", "livianos", "liviana", "livianas",
    "encanta", "encantan", "encanto", "mejor", "increible", "increibles",
}
NEGATIVAS = {
    "malo", "mala", "malos", "malas", "pesimo", "pesima", "pesimos", "horrible", "corta", "cortan", "falla",
    "fallas", "fallo", "defectuoso", "defectuosa", "decepcionante", "decepcion", "fragil", "fragiles",
    "incomodo", "incomoda", "incomodos", "lento", "lenta", "caro", "cara", "caros", "roto", "rota", "rotos",
    "problema", "problemas", "peor",
}
NEGADORES = {"no", "nunca", "ni"}


def _sentimiento(texto: str) -> dict[str, Any]:
    tokens = re.findall(r"\w+", unicodedata.normalize("NFKD", texto.lower()).encode("ascii", "ignore").decode())
    positivas = negativas = 0
    for i, token in enumerate(tokens):
        polaridad = 1 if token in POSITIVAS else -1 if token in NEGATIVAS else 0
        # "no recomiendo" / "no los recomiendo": si hay un negador una o dos palabras antes, se invierte
        if polaridad and NEGADORES & set(tokens[max(0, i - 2) : i]):
            polaridad = -polaridad
        positivas += polaridad == 1
        negativas += polaridad == -1
    puntaje = 0.0 if positivas + negativas == 0 else (positivas - negativas) / (positivas + negativas)
    etiqueta = "positivo" if puntaje > 0.2 else "negativo" if puntaje < -0.2 else "neutro"
    return {"texto": texto, "sentimiento": etiqueta, "puntaje": round(puntaje, 2)}


class SentimientoInput(BaseModel):
    textos: list[str] = Field(min_length=1, description="Las reseñas u opiniones, una por elemento de la lista.")


@tool(args_schema=SentimientoInput)
async def analizar_sentimiento(textos: list[str]) -> dict[str, Any]:
    """Analiza el sentimiento de una lista de reseñas u opiniones de clientes. Devuelve, para cada texto, si es positivo, negativo o neutro con un puntaje entre -1 y 1, y un resumen con la cantidad y el porcentaje de cada tipo y el puntaje promedio. Pasale cada reseña como un elemento separado de la lista."""
    detalle = [_sentimiento(t) for t in textos]
    conteo = {s: sum(d["sentimiento"] == s for d in detalle) for s in ("positivo", "negativo", "neutro")}
    return {
        "resumen": {
            "total": len(detalle),
            "cantidad": conteo,
            "porcentaje": {s: round(100 * n / len(detalle), 1) for s, n in conteo.items()},
            "puntaje_promedio": round(sum(d["puntaje"] for d in detalle) / len(detalle), 2),
        },
        "detalle": detalle,
    }


def crear_analista(modelo: BaseChatModel):
    return create_agent(modelo, [calcular, analizar_sentimiento], system_prompt=ANALISTA_PROMPT, name="analista")
