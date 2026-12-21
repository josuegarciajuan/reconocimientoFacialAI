# Benchmark antes/despues (reproducible)

## A/B de mecanismos (mismo banco, 3 repeticiones, proveedor simulado 5 ms, host compartido)

Comando: `python3 labs/josvision/verify_realtime_corrections.py --performance --out <dir>`
(`bench_old_vs_new`: ruta HTTP individual `/latest` con trabajo por fotograma vs MJPEG
persistente + ultimo fotograma + planificador + asociacion).

| Metrica | Antes (HTTP/fotograma) | Despues (runtime persistente) | Diferencia | Objetivo | Cumple | Evidencia |
|---|---|---|---|---|---|---|
| percepcion FPS (media 3 runs) | 30.02 / 29.98 / 29.92 | 25.82 / 26.19 / 25.80 | -4.0 FPS (el runtime hace mas trabajo: asociacion, historial, metrics) | >=20 | SI | `cor07-rendimiento.json` |
| reconciliacion contadores | n/a | ok | — | ok | SI | idem |
| latencia p95 (transport bench 10 s sintetico) | — | <=100 ms | — | <=100 | SI (ver `cor06-e2e`/`stability`) | idem |

NOTA: el proveedor es SIMULADO (5 ms). Esta comparacion mide MECANISMOS, no IA real.

## Capacidad del modelo REAL (MediaPipe Pose Landmarker, escena artificial sin persona)

Comando: `LD_LIBRARY_PATH=... /root/.venvs/josvision-runtime/bin/python labs/josvision/tools/rt_real_model_bench.py --cameras 1 --seconds 10 --out ...`

| Metrica | Valor (1 camara) | Objetivo GENERAL_REALTIME | Cumple |
|---|---|---|---|
| input_fps | 28.66 | >=20 | SI |
| perception_fps (publicados validos) | 25.92 | >=20 | SI |
| internal p50 | 41.9 ms | — | — |
| internal p95 | 72.6 ms | <=100 | SI |
| inference p50 | 30.3 ms | — | — |
| verdict_satisfied | false (`quality_below_min`, `source_timing_unknown`) | — | NO (honesto: no hay persona en la escena artificial y MJPEG no trae `t_origin`) |
| reconcile_ok | true | — | SI |

## Separacion temporal

* Rendimiento de transporte (bench sintetico): ver arriba y `verify_realtime.py --transport`.
* Rendimiento de inferencia real: `cor07-rendimiento.json`.
* Rendimiento completo del banco con persona: **BLOCKED** (sin video humano autorizado).
* Latencia fisica: **SIN MEDIR**.
