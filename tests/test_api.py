"""Endpoints de la API con un Redis falso. No se levanta el lifespan: lo que se prueba es que los endpoints sólo
tocan Redis (encolan / leen) y devuelven al instante, sin correr el grafo."""

import json
import time

import httpx
import pytest

from app import jobs
from app.main import app


@pytest.fixture
async def cliente(redis):
    app.state.redis = redis
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_post_tasks_encola_y_devuelve_job_id_al_instante(cliente, redis):
    inicio = time.perf_counter()
    r = await cliente.post("/tasks", json={"pedido": "¿Cuánto crecieron las ventas?"})
    assert time.perf_counter() - inicio < 0.5  # no espera al grafo
    assert r.status_code == 202
    cuerpo = r.json()
    assert cuerpo["status"] == "PENDING" and cuerpo["estado_url"] == f"/tasks/{cuerpo['job_id']}"
    assert json.loads(await redis.lindex(jobs.COLA, 0)) == {"job_id": cuerpo["job_id"], "accion": "ejecutar"}
    assert await redis.ttl(jobs.PREFIJO + cuerpo["job_id"]) > 0  # el estado expira solo


@pytest.mark.parametrize("cuerpo", [{"pedido": "hola"}, {"pedido": "Un pedido válido", "enviar_a": "no-es-un-mail"}, {}])
async def test_post_tasks_valida_la_entrada(cliente, cuerpo):
    assert (await cliente.post("/tasks", json=cuerpo)).status_code == 422


async def test_get_task(cliente):
    job_id = (await cliente.post("/tasks", json={"pedido": "Reseñas de clientes", "enviar_a": "a@b.com"})).json()["job_id"]
    r = await cliente.get(f"/tasks/{job_id}")
    assert r.status_code == 200
    assert r.json()["status"] == "PENDING" and r.json()["enviar_a"] == "a@b.com"
    assert (await cliente.get("/tasks/no-existe")).status_code == 404


async def test_approve_solo_si_esta_esperando(cliente, redis):
    job_id = (await cliente.post("/tasks", json={"pedido": "Mandá el informe", "enviar_a": "a@b.com"})).json()["job_id"]
    assert (await cliente.post(f"/tasks/{job_id}/approve", json={"aprobado": True})).status_code == 409  # PENDING
    assert (await cliente.post("/tasks/no-existe/approve", json={"aprobado": True})).status_code == 404

    await jobs.actualizar(redis, job_id, jobs.Estado.WAITING_APPROVAL, aprobacion_pendiente={"borrador": "x"})
    r = await cliente.post(f"/tasks/{job_id}/approve", json={"aprobado": True, "comentario": "ok"})
    assert r.status_code == 202
    assert (await cliente.get(f"/tasks/{job_id}")).json()["status"] == "PENDING"
    assert json.loads(await redis.lindex(jobs.COLA, -1)) == {
        "job_id": job_id, "accion": "reanudar", "decision": {"aprobado": True, "comentario": "ok"}
    }
    # una segunda aprobación ya no reanuda nada
    assert (await cliente.post(f"/tasks/{job_id}/approve", json={"aprobado": False})).status_code == 409


async def test_approve_valida_el_cuerpo(cliente):
    assert (await cliente.post("/tasks/x/approve", json={"comentario": "falta aprobado"})).status_code == 422


async def test_health(cliente):
    assert (await cliente.get("/health")).json() == {"status": "ok"}
