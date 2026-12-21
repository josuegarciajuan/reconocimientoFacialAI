# Multicamara

## Proveedor SIMULADO (planificador/equidad)

Comando: `verify_realtime_corrections.py --multicamera` (bench `bench_multicamera`).

| Camaras | achieved_fps por camara | min_fps met |
|---|---|---|
| 1 | 29.05 | true |
| 3 | 28.95 / 29.23 / 29.34 | true |
| 5 | 29.34 / 29.12 / 29.31 / 29.35 / 29.39 | true |

Provider: `simulated-pose` (5 ms). No acredita capacidad con IA real.

## Proveedor REAL (escena artificial 320x240, 30 FPS fuente, banco corto 6 s)

| Camaras | input_fps | perception_fps | internal p95 | reconcile |
|---|---|---|---|---|
| 1 | 28.66 | 25.92 | 72.6 ms | ok |
| 2 | 27.65 / 27.76 | 24.55 / 24.43 | 92.1 / 83.3 ms | ok |
| 3 | 25.43 / 25.15 / 25.39 | 21.25 / 20.46 / 21.26 | 86.1 / 87.9 / 87.4 ms | ok |

Capacidad real observada en este host compartido: **hasta 3 camaras** mantienen >=20 FPS de
percepcion valida con p95 < 100 ms sobre escenas artificiales. No se extrapola a personas reales
(la escena sin persona hace la inferencia mas barata que una persona; el coste real con personas
debe medirse con video autorizado).

Saturacion/recuperacion con 5/10 camaras reales no se ejecuto (NOT_RUN).
