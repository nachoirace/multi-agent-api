"""Estado de los jobs en Redis: un hash por job (job:<id>) y una lista como cola (cola:tareas)."""

import json
import uuid
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import WatchError

COLA = "cola:tareas"
PREFIJO = "job:"
TTL_SEGUNDOS = 24 * 60 * 60  # el estado de cada job se borra solo a las 24 h
CAMPOS_JSON = ("aprobacion_pendiente", "aportes", "envio")


class Estado(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    DONE = "DONE"
    FAILED = "FAILED"


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


async def crear(redis: Redis, pedido: str, enviar_a: str | None) -> str:
    job_id = str(uuid.uuid4())
    clave = PREFIJO + job_id
    # todo en una transacción: el worker nunca puede sacar de la cola un job que todavía no tiene estado
    async with redis.pipeline(transaction=True) as pipe:
        pipe.hset(clave, mapping={"status": Estado.PENDING, "pedido": pedido, "enviar_a": enviar_a or "",
                                  "creado": _ahora(), "actualizado": _ahora()})
        pipe.expire(clave, TTL_SEGUNDOS)
        pipe.rpush(COLA, json.dumps({"job_id": job_id, "accion": "ejecutar"}))
        await pipe.execute()
    return job_id


async def actualizar(redis: Redis, job_id: str, status: Estado, **campos: Any) -> None:
    valores = {k: json.dumps(v, ensure_ascii=False) if k in CAMPOS_JSON else str(v) for k, v in campos.items()}
    await redis.hset(PREFIJO + job_id, mapping={"status": status, "actualizado": _ahora(), **valores})


async def obtener(redis: Redis, job_id: str) -> dict[str, Any] | None:
    datos = await redis.hgetall(PREFIJO + job_id)
    if not datos:
        return None
    for campo in CAMPOS_JSON:
        if campo in datos:
            datos[campo] = json.loads(datos[campo])
    return {"job_id": job_id, **datos}


async def encolar(redis: Redis, mensaje: dict[str, Any]) -> None:
    await redis.rpush(COLA, json.dumps(mensaje, ensure_ascii=False))


async def pasar_a_reanudar(redis: Redis, job_id: str) -> bool:
    """Pasa el job de WAITING_APPROVAL a PENDING sólo si de verdad estaba esperando. Es atómico (WATCH + MULTI):
    si llegan dos aprobaciones a la vez, una sola reanuda el grafo."""
    clave = PREFIJO + job_id
    async with redis.pipeline(transaction=True) as pipe:
        while True:
            try:
                await pipe.watch(clave)
                if await pipe.hget(clave, "status") != Estado.WAITING_APPROVAL:
                    await pipe.unwatch()
                    return False
                pipe.multi()
                pipe.hset(clave, mapping={"status": Estado.PENDING, "actualizado": _ahora()})
                pipe.hdel(clave, "aprobacion_pendiente")
                await pipe.execute()
                return True
            except WatchError:
                continue  # alguien tocó el job en el medio: vuelvo a chequear
