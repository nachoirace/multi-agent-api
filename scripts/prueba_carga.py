"""Prueba de carga: manda N pedidos concurrentes a la API, sigue cada job hasta que termina y muestra cuánto tardó.

    python scripts/prueba_carga.py                 # 5 pedidos concurrentes contra http://localhost:8000
    python scripts/prueba_carga.py --url http://localhost:8000 -n 5

Las métricas oficiales (costo por ejecución y latencia p95) se leen en Phoenix (http://localhost:6006); acá se
muestran los tiempos vistos desde el cliente para compararlos.
"""

import argparse
import asyncio
import math
import time

import httpx

PEDIDOS = [
    "¿Cómo evolucionaron las ventas de los auriculares Aura X en 2025 respecto de 2024, en unidades y facturación?",
    "¿Qué opinan los clientes de los Aura X? Analizá el sentimiento de las reseñas de 2025.",
    "¿Cuántas devoluciones hubo en 2025, cuáles fueron los motivos y qué porcentaje de las ventas representan?",
    "¿Cuánto vendieron los Aura X en el Q4 de 2025 respecto del Q3 y qué tuvo que ver la campaña de fin de año?",
    "¿Qué hizo la competencia en 2025 y cómo se comparan las ventas totales de Aura X entre 2024 y 2025?",
]
FINALES = {"DONE", "FAILED", "WAITING_APPROVAL"}


async def ejecutar(cliente: httpx.AsyncClient, pedido: str) -> dict:
    inicio = time.perf_counter()
    r = await cliente.post("/tasks", json={"pedido": pedido})
    r.raise_for_status()
    job = r.json()
    respuesta_post = time.perf_counter() - inicio  # cuánto tardó la API en devolver el job_id
    while job["status"] not in FINALES:
        await asyncio.sleep(0.5)
        job = (await cliente.get(f"/tasks/{job['job_id']}")).json()
    return {**job, "segundos": time.perf_counter() - inicio, "post_ms": respuesta_post * 1000}


def percentil(valores: list[float], p: float) -> float:
    ordenados = sorted(valores)
    return ordenados[max(0, math.ceil(p / 100 * len(ordenados)) - 1)]  # nearest-rank


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("-n", type=int, default=5, help="cantidad de pedidos concurrentes (default 5)")
    args = parser.parse_args()

    pedidos = [PEDIDOS[i % len(PEDIDOS)] for i in range(args.n)]
    async with httpx.AsyncClient(base_url=args.url, timeout=30) as cliente:
        print(f"Mandando {args.n} pedidos concurrentes a {args.url} ...\n")
        inicio = time.perf_counter()
        resultados = await asyncio.gather(*(ejecutar(cliente, p) for p in pedidos))
        total = time.perf_counter() - inicio

    print(f"{'job_id':<38}{'estado':<18}{'POST (ms)':>10}{'total (s)':>11}  pedido")
    for r, p in zip(resultados, pedidos):
        print(f"{r['job_id']:<38}{r['status']:<18}{r['post_ms']:>10.0f}{r['segundos']:>11.1f}  {p[:45]}…")
    tiempos = [r["segundos"] for r in resultados]
    print(f"\nTiempo total de la tanda: {total:.1f} s (si fueran en serie: ~{sum(tiempos):.1f} s)")
    print(f"Latencia vista por el cliente: p50 {percentil(tiempos, 50):.1f} s · p95 {percentil(tiempos, 95):.1f} s")
    print(f"El POST respondió en {max(r['post_ms'] for r in resultados):.0f} ms como máximo (no espera al grafo)")
    for r in resultados:
        if r["status"] == "FAILED":
            print(f"FAILED {r['job_id']}: {r.get('error')}")


if __name__ == "__main__":
    asyncio.run(main())
