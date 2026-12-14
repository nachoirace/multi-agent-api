"""Agente investigador: busca información en la base documental interna. No calcula ni opina."""

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import tool
from pydantic import BaseModel, Field

DOCUMENTOS: list[dict[str, Any]] = json.loads(
    (Path(__file__).resolve().parent.parent / "data" / "documentos.json").read_text(encoding="utf-8")
)

STOPWORDS = {
    "a", "al", "como", "con", "cual", "cuales", "cuanto", "de", "del", "el", "en", "es", "la", "las", "lo",
    "los", "mas", "o", "para", "por", "que", "se", "sobre", "su", "sus", "un", "una", "y",
}

INVESTIGADOR_PROMPT = """Sos el investigador del equipo. Tu único trabajo es buscar información en la base documental \
interna con la herramienta buscar_documentos y devolver los datos encontrados.
- Podés buscar varias veces con distintas palabras si la primera búsqueda no trae lo que necesitás.
- Devolvé los datos tal cual están en los documentos (números, fechas, textos de reseñas), indicando siempre el id \
del documento entre corchetes, por ejemplo [VENT-2025].
- No calcules, no interpretes y no des recomendaciones: eso lo hace otro agente.
- Si algo no está en la base, decilo explícitamente en vez de inventarlo."""


def _normalizar(texto: str) -> list[str]:
    sin_tildes = unicodedata.normalize("NFKD", texto.lower()).encode("ascii", "ignore").decode()
    return [t for t in re.findall(r"\w+", sin_tildes) if t not in STOPWORDS]


class BuscarDocumentosInput(BaseModel):
    consulta: str = Field(min_length=3, description="Qué buscar, con palabras clave (ej. 'ventas 2025', 'reseñas clientes').")
    max_resultados: int = Field(default=3, ge=1, le=5, description="Cuántos documentos devolver como máximo.")


@tool(args_schema=BuscarDocumentosInput)
async def buscar_documentos(consulta: str, max_resultados: int = 3) -> dict[str, Any]:
    """Busca en la base documental interna de la empresa (informes de ventas por año, reseñas de clientes, devoluciones, marketing y competencia del producto Auriculares Aura X) y devuelve los documentos más relevantes con su id, título, fuente, fecha y contenido completo. Usala con palabras clave concretas; si no aparece lo que buscás, probá con otras palabras. Si no hay coincidencias devuelve un error."""
    palabras = set(_normalizar(consulta))
    puntajes = []
    for doc in DOCUMENTOS:
        # búsqueda simulada: cuento palabras en común; título y etiquetas pesan el doble que el contenido
        destacados = set(_normalizar(doc["titulo"] + " " + " ".join(doc["etiquetas"])))
        contenido = set(_normalizar(doc["contenido"]))
        puntaje = 2 * len(palabras & destacados) + len(palabras & contenido)
        if puntaje > 0:
            puntajes.append((puntaje, doc))

    if not puntajes:
        return {"error": f"No hay documentos sobre '{consulta}'. Probá con otras palabras clave."}

    puntajes.sort(key=lambda par: par[0], reverse=True)
    return {
        "resultados": [
            {k: doc[k] for k in ("id", "titulo", "fuente", "fecha", "contenido")} | {"puntaje": puntaje}
            for puntaje, doc in puntajes[:max_resultados]
        ]
    }


def crear_investigador(modelo: BaseChatModel):
    # create_agent es el reemplazo de create_react_agent en LangGraph 1.x (arma el mismo ciclo ReAct)
    return create_agent(modelo, [buscar_documentos], system_prompt=INVESTIGADOR_PROMPT, name="investigador")
