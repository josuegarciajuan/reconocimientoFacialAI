# Benchmarks reproducibles (RT-00/RT-11)

Todo lo de esta página se obtiene con `python3 labs/josvision/verify_realtime.py --full`
(o `--bench` / `--transport` / `--stability` / `--browser` / `--models`). Datos de la
ejecución en el worktree `work/20261221T202227Z-…` sobre el host de desarrollo
compartido (`liveyourdre2`, 10 CPU, **load average ≈13** en la ejecución; Python 3.10.12,
`ffmpeg 4.4.2`, `PyAV 17.1`, `Pillow 11.3`, `mediapipe 1.5.0` en venv propio,
Chromium 149). **Host compartido ⇒ cifras no extrapolables a un equipo exclusivo.**

Nivel de evidencia por bloque:
`SYNTHETIC_VIDEO` · `REAL_CODEC` · `REAL_MODEL` · `BROWSER_E2E` · `LOCAL_NETWORK_SIMULATION`.
Ningún bloque es `PHYSICAL_CAMERA` ni `PHYSICAL_LATENCY`.

## 1. Escenarios A–H (fuente MJPEG local 30 FPS, 320×240, proveedor simulado 5 ms)

| Escenario | Resultado | Evidencia |
|---|---|---|
| A · captura sin inferencia | 30,4 FPS únicos | SYNTHETIC_VIDEO |
| B · captura + decodificación (dimensiones) + historial | 30,7 fotogramas/s entregados; historial acotado (≤32, ≤8 MB) | SYNTHETIC_VIDEO |
| C–D · + inferencia + análisis temporal (motor completo) | input 30,0 · percepción 25,1 FPS · p95 interno 37,1 ms · reconciliación OK | SYNTHETIC_VIDEO |
| E–F · + distribución y consumidor visual | percepción 26,1 FPS · consumidor 26,5 FPS · p95 37,0 ms · reconcilia OK | LOCAL_NETWORK_SIMULATION |
| G · varios consumidores | 3 clientes; ver escalado multicámara | LOCAL_NETWORK_SIMULATION |
| H · consumidor lento | sano 26,0 FPS; el lento solo conserva el último fotograma | LOCAL_NETWORK_SIMULATION |

## 2. Mecanismo anterior vs runtime (misma fuente, mismo proveedor simulado 5 ms, mismo equipo)

| Métrica | Antes (GET HTTP por fotograma, serie) | Después (MJPEG persistente + latest + planificador + asociación) |
|---|---:|---:|
| Fotogramas de percepción/s | 30,67 | 25,60 |
| Latencia por fotograma p95 | 40,6 ms | 39,7 ms (interna p50 22,2 ms) |
| Trabajo por fotograma | cabecera JPEG + historial + 5 ms «inferencia» | igual + decodificación real + planificador + asociación + contadores |
| Reconciliación de contadores | — | `unexplained = 0` |
| Veredicto perfil GENERAL | no aplicable | `source_timing_unknown` (MJPEG sin timestamps) |

Lectura honesta: el «antes» mide **peticiones**, no percepción garantizada; el runtime es
ligeramente más lento en bruto por el trabajo añadido y la contención de hilos en un host
con load ≈13, pero aporta identidad, sincronización, contadores reconciliados y
latest-only. **No** es una comparación con la webcam física.

## 3. Fuentes reales JPEG a distintas tasas y resoluciones (1 fuente por ejecución)

| Declarados FPS | Resolución | Fuente medida | Percepción | Veredicto GENERAL | Diagnósticos |
|---:|---|---:|---:|---|---|
| 5 | 320×240 | 5,00 | 5,00 | no cumple | SOURCE_TIMING_UNKNOWN, PROFILE_NOT_SATISFIED |
| 15 | 320×240 | 14,97 | 14,98 | no cumple | igual |
| 30 | 320×240 | 29,90 | 26,29 | no cumple (solo por reloj de origen) | igual |
| 30 | 640×480 | 30,00 | 26,47 | no cumple (solo por reloj de origen) | igual |
| 1,5 | 320×240 | 1,51 | 1,50 | no cumple | igual (fuente insuficiente para tiempo real) |

- Fuente estática (mismos bytes): 20/20 fotogramas con `frames_same_payload`, estado
  `stopped`, **`stalled=false`** → escena inmóvil no es congelación.
- 30 FPS de entrada con percepción ≈26 FPS: cumple el mínimo (20) pero **no** se declara
  apto para tiempo real porque el MJPEG no aporta tiempo de origen
  (`SOURCE_TIMING_UNKNOWN`). Esta es la limitación clave a resolver con el bridge/emisor.

## 4. Inyección de retraso (T-RT00-03)

Ver tabla en [medicion-latencia.md](medicion-latencia.md#5-inyección-de-retraso-t-rt00-03-medido):
50→50,8 · 100→100,5 · 250→250,8 · 500→503,7 · 1000→1001,3 ms (tolerancia ±60 ms, PASS).

## 5. Multicámara (proveedor simulado 5 ms, 2 trabajadores, 30 FPS por cámara, 3 s)

| Cámaras | FPS logrado por cámara | `min_fps` (20) | p95 inferencia | Saturación |
|---:|---|---|---:|---|
| 1 | 29,0 | sí | 7,4 ms | no |
| 3 | 28,6 · 28,9 · 28,7 | sí en las 3 | 8,2 ms | no |
| 5 | 28,6 · 28,8 · 28,7 · 28,7 · 28,8 | sí en las 5 | 8,2 ms | no |

**Capacidad con proveedor SIMULADO.** Con modelo real (MediaPipe CPU ≈57 ms/inferencia
en este host) la capacidad es mucho menor y debe medirse aparte; no se extrapola.
Pruebas de equidad 5/25/60 FPS y de saturación/recuperación: `tests/test_scheduler.py`.

## 6. Transporte persistente (WebSocket local, 10 s)

| Métrica | Valor |
|---|---:|
| Fotogramas publicados por el motor | 260 |
| Fotogramas recibidos por el cliente de video | ≈129 (≈12,9 FPS con cliente Python bajo carga) |
| Cliente solo-observaciones | recibe observaciones, **0 bytes de imagen** en su mensaje |
| Conexiones tras cerrar | 0 |
| Reconciliación | `unexplained = 0` |

El cuello aquí es el cliente de prueba en Python bajo carga, no el emisor; el objetivo de
esta prueba es la política latest-only, el control de backpressure y la limpieza de
recursos. **10 minutos reales:** `--transport --long` (no ejecutado en esta sesión).

## 7. Estabilidad (60 s, fuente sintética 30 FPS, proveedor simulado 3 ms)

- Crecimiento de RSS: **+1,54 MB** (sin tendencia creciente; caché estable).
- Reconciliación: OK. Percepción ≈25,6 FPS. p95 interno dentro de presupuesto.
- `--stability --long` = 900 s (15 min) y prueba de 1 h documentada como comando, **NOT_RUN**
  en esta sesión (ver [pendientes.md](pendientes.md)).

## 8. Navegador (Chromium headless, banco LAT-01 con oráculo de píxeles)

- Escena controlada: JPEG con el número de fotograma en barras binarias.
- Resultado: fotograma congelado 7 → barras decodificadas = 7 · presentada = 7 ·
  analizada = 7 · informe = 7 · `sync.ok=true`.
- En este host: percepción en navegador **≈1 FPS** (WASM CPU bajo load 13) → el veredicto
  se queda en «Midiendo» y **no** muestra «Tiempo real»; `SIN MEDIR` en latencia física;
  exportación sin imágenes, URLs ni credenciales.
- Conclusión: el navegador no es la autoridad de rendimiento ni de aprobación.

## 9. Modelo real en servidor (MediaPipe Pose Landmarker, modelo autorizado)

| Prueba | Resultado |
|---|---|
| Carga del modelo | 909 ms |
| Primera inferencia | 70 ms |
| 10 inferencias sintéticas | p50 57,4 ms (host compartido) |
| `1.jpg` (imagen del repositorio) | `degraded/body_cut`, 17 articulaciones, 5 visibles, detectado |
| `output.jpg` | `no_subject` (no inventa pose) |
| Hash del modelo | `59929e1d…74a` (coincide con el fijado) |
| RTMPose/ONNX | **BLOCKED** (pesos no descargados, puerta 1) |

Precisión del modelo no evaluada (no hay toma de referencia etiquetada). Ver
[../modelos/mediapipe-pose.md](../modelos/mediapipe-pose.md) y
[../modelos/rtmpose.md](../modelos/rtmpose.md).

## 10. Comparación global de métricas

| Métrica | Antes (prueba física histórica) | Después (banco controlado) | Objetivo GENERAL | Cumple | Evidencia |
|---|---|---|---|---|---|
| FPS de entrada (fuente) | ≈1,5 (webcam física) | 30,0 (sintética) | 20 mín | — | SYNTHETIC_VIDEO |
| FPS únicos/decodificados | no medidos | 30,0 | 20 mín | — | SYNTHETIC_VIDEO |
| FPS inferidos (percepción) | no medido | 25,1–26,5 | 20 mín | sí en banco | SYNTHETIC_VIDEO |
| FPS visualizados con análisis | no medido | 26,5 (consumidor) | 20 mín | sí en banco | LOCAL_NETWORK_SIMULATION |
| Latencia interna p95 | no medido | 37–40 ms | ≤100 | sí en banco | SYNTHETIC_VIDEO |
| Latencia física p95 | **SIN MEDIR** | **SIN MEDIR** | ≤100 | — | — |
| Desfase identidad | no medible | 0 | 0 | sí | BROWSER_E2E |
| Expirados usados como vigentes | — | 0 | 0 | sí | UNIT_TEST |
| Descartes por consumidor | `sourceSeq-1` (erróneo) | `X-Frame-Skipped` (real) | medido | sí | UNIT_TEST |
| Memoria (60 s) | no medido | +1,54 MB, caché estable | sin fuga | sí (corto) | SYNTHETIC_VIDEO |
| Compatibilidad / regresiones | 49 + 161 + 55 | 49 + 178 + 95 + 72 | sin regresión | sí | UNIT_TEST |
