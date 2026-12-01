# Spec 26 — Análisis directo del stream: viabilidad y muestreo inteligente

Estado: **herramientas y núcleo implementados**; medición pendiente en `/rf` y en `mail`.
Plan asociado: `/root/.opencode/plan/2026-12-01-analisis-stream-tiempo-real.md`.
Fecha: 2026-12-01.

## 1. Problema

El flujo actual (movimiento → minivídeo → cola → `procesa_video.py`) acumula más de 24 h de
cola: `RetinaFace@1280` es el 89 % del coste (0,56 s/frame aislado, 2,4-5 s bajo carga) y el
déficit en hora punta es ~4× (medido en `16-optimizacion-rendimiento.md`). Las specs 22-25
resuelven la arquitectura (cola duradera, unidades durante la grabación, resultados tempranos),
pero **no reducen cuántos frames hay que inferir**.

Hipótesis de esta spec: procesando el stream directamente y eligiendo de forma inteligente
qué frames pasan por `RetinaFace@1280`, se mantiene el recall de identidades por paso con
≥ 4× menos inferencias. Si no se cumple, el stream se descarta y se aplican las mejoras
alternativas del plan (M1-M11), empezando por el `face_every` óptimo por cámara (M11).

## 2. Piezas implementadas

| Módulo | Qué hace |
|---|---|
| `motor/core/frame_quality.py` | Puntuación barata por frame (0,1-1 ms): nitidez en ROI, desenfoque de movimiento, luz. Sin inferencia. |
| `motor/core/face_tracker.py` | Tracking IoU + flujo óptico con estado de calidad por track: cuándo merece la pena re-detectar y cuándo el track ya está resuelto. |
| `motor/core/stream_sampling.py` | Estrategias A-E (ver §3) con contadores de coste (`effective_every`, llamadas/frame). |
| `motor/scripts/stream_bench/bench.py` | Replay offline del banco, referencia automática (`face_every=1`) y comparación de estrategias. |
| `motor/scripts/stream_bench/build_bench.py` | Grabación del banco por RTSP con `ffmpeg -c copy` (no toca la cola). |
| `motor/scripts/stream_budget.py` | Presupuesto de cómputo desde el embudo + benchmark de inferencia aislado. |
| `ws.php listado_camaras_bench` | Listado de cámaras activas con URL para el banco (solo operador). |

El banco y los resultados se guardan en `motor/sandbox_stream/` (gitignored): **git = código,
no datos**.

## 3. Estrategias

| ID | Nombre | Idea | Coste esperado |
|---|---|---|---|
| A | `A_face_every` | Línea base actual (`face_every=N`) | N inferencias por N frames |
| B | `B_two_stage` | Puerta barata (`det@640`) y cara solo si hay candidato | ~0 si no hay caras |
| C | `C_tracked` | Detectar cada N y propagar cajas con tracker | 1/N |
| D | `D_quality` | C + no inferir en tracks ya resueltos | < 1/N |
| E | `E_window_best` | Ventana de calidad + K mejores + respuesta rápida | 1-2 por segundo de persona |

La estrategia **E** es la que implementa la idea de F2b: con 20 fps, analizar 1 frame por
segundo puede caer en un frame barrido. E puntúa **todos** los frames con coste despreciable,
acumula una ventana (~1 s) y pasa el detector caro solo al mejor candidato, con cierre urgente
si aparece alguien y el frame actual ya es bueno. Si el track ya tiene una cara de calidad
suficiente, deja de gastar inferencia hasta que caduque el cooldown o la persona se acerque.

El `face_every` óptimo no se fija a mano: se elige del barrido de F2b (1, 2, 3, 5, 8, fps/2, fps)
con las métricas de §5. Ese valor es **por cámara/perfil**, porque el fps efectivo varía
(`camaraip` lo fija con `profile_fps`).

## 4. Cómo se ejecuta

```bash
# 0) Presupuesto (solo lectura del embudo; bench opcional de la máquina)
motor/venv/bin/python motor/scripts/stream_budget.py --local 1 --since-hours 168
motor/venv/bin/python motor/scripts/stream_budget.py --local 1 --bench --json

# 1) Banco: 10 min por cámara (necesita cámaras reales; no hay clips previos)
motor/venv/bin/python -m motor.scripts.stream_bench.build_bench --minutes 10

# 2) Referencia automática (face_every=1) sobre el banco
motor/venv/bin/python -m motor.scripts.stream_bench.bench \
    --manifest motor/sandbox_stream/banco/manifest.json --reference

# 3) Comparación de estrategias (guarda JSON para el informe)
motor/venv/bin/python -m motor.scripts.stream_bench.bench \
    --manifest motor/sandbox_stream/banco/manifest.json \
    --strategies A@2 A@1 B C@10 D E --out /tmp/stream_bench.json
```

El replay **no** toca la cola, la BD ni `motor/videos/`: lee clips del banco y escribe solo
el JSON de resultados.

## 5. Métricas y criterio de aceptación

- `recall_paso`: fracción de pasos (presencias en el clip) con al menos una cara emparejable
  (IoU ≥ 0,5) respecto a la referencia automática.
- `calidad_relativa`: mediana de `calidad(cara elegida) / calidad(mejor cara posible del paso)`
  (nitidez del crop normalizada). Objetivo F2b: mediana ≥ 0,95, p10 ≥ 0,85.
- `face_every_equivalente`: frames por inferencia; mide el ahorro.
- Cruces: se validan con `motor/eval_cruces.py` y `test_cruces.py` sobre el mismo banco.

**Gate para pasar a lector en directo (F3):** alguna estrategia con `recall_paso` ≥ 98 % de la
línea base, `calidad_relativa` mediana ≥ 0,95 y ≥ 4× menos inferencias. Si ninguna lo cumple,
se descarta el stream y se aplican M1/M2/M6/M11.

## 6. Fases del plan y estado

### 6.1 F0 — resultados medidos (2026-12-01)

Entorno: proyecto parado desde octubre. `motor/logs/embudo_*.jsonl` **vacío** y sin clips
en `motor/videos/`: no hay histórico para presupuestar, por eso el banco se graba de nuevo (F1).

Coste de inferencia aislada (`analyze` sobre 1080p, 2 hilos ORT, `min_score=0.3`, imagen
sintética con textura; **indicativo**, mide la máquina en reposo):

| Host | CPU | `det@1280` | `det@640` | Lectura |
|---|---|---:|---:|---|
| `mail` (prod `/rf`) | AMD EPYC 10 vCPU | 1974 ms (0,51 fps/worker) | 1257 ms (0,80 fps/worker) | coincide con spec 16 (2,4 s bajo carga) |
| `liveyourdre2` (dev `/ojos`) | Xeon Gold 6230R 10 vCPU | ~2400 ms | ~1210 ms | CPU EP; OpenVINO no mejora en esta prueba |

**Conclusión F0:** la pasada barata a 640 solo es ~1,6× más rápida que a 1280 en el EPYC. La
estrategia **B** (puerta a 640) por sí sola no es la palanca; el ahorro tiene que venir de
**inferir menos frames** (C/D/E). Con ~0,5 fps/worker a 1280 y 5 cores de inferencia, la
capacidad ronda 2,5 inferencias/s: para 11 cámaras a 10 fps con `face_every=2` (55/s) el
déficit es ~20×; con 1 inferencia por segundo y cámara (11/s) sigue faltando ~4×, y con
~0,5/s por cámara (5,5/s) entra con margen. Ese es el orden de magnitud que debe demostrar F2.

Flota SuperServer (tailssh, `state.json` + `lscpu`):

| Nodo | CPU | Núcleos | Notas |
|---|---|---:|---|
| `liveyourdre2` | Xeon Gold 6230R | 10 | dev `/ojos`, AVX-512+VNNI (OpenVINO sí acelera aquí) |
| `mail` | AMD EPYC | 10 | prod `/rf`, CPU EP |
| `dedi3133109` | Xeon E3-1230 v6 | 8 | sin AVX-512 |
| `oficina` | i5-4570 | 4 | sin AVX-512 |
| `josue` | i3-6006U | 4 | portátil, poca capacidad |
| `vps649560` | Haswell vCPU | 2 | residual |

`M7` (pool distribuida) suma ~18 cores modestos: útil como desahogo, no como solución.
`M8` (OpenVINO/INT8) solo tiene recorrido real en `liveyourdre2` (AVX-512); en `mail` está
descartado por medición (spec 16).

### 6.2 F1 — banco real (2026-12-01)

- Las cámaras de `/rf` **solo son alcanzables desde `mail`** (LAN de oficina 172.16.51.x); el
  banco se graba allí con `ffmpeg -c copy` y se copia a dev. Todas las cámaras transmiten a
  **25 fps** (la BD declara 10-12): el muestreo temporal debe pensarse en segundos, no en
  frames asumidos.
- 12 cámaras activas; 7 entregan vídeo copiable. Varias son **HEVC + audio PCM alaw** y
  fallan al copiar si no se usa `-fflags +genpts -an -tag:v hvc1` (corregido en
  `build_bench.grabar`).
- Solo 3 cámaras tienen personas en la grabación (proyecto parado, oficina casi vacía):
  cam 19 (recepción, persona sentada, cara de 45×57 px en 1080p) y cam 17 (pasillo con
  presencias intermitentes). El resto: escenas vacías.

### 6.3 F2/F2b — medición real (cam 17, 30 s, 3 pasos, 25 fps)

Referencia automática = detección en **todos** los frames (`face_every=1`), 751 frames.
Calidad relativa = nitidez del crop elegido / mejor crop posible del mismo paso.

| Estrategia | Recall de paso | Calidad relativa | Inferencias (× menos) |
|---|---:|---:|---:|
| `A@1` (referencia) | 1,00 | 1,00 | 1,0× |
| `A@2` (actual) | 1,00 | 1,00 | 2,0× |
| `A@5` | 1,00 | **0,91** | 5,0× |
| `A@8` | 1,00 | 0,81 | 8,0× |
| `A@25` (1/s) | 1,00 | 0,76 | 24× |
| `C@10` (tracker) | 1,00 | 0,76 | 9,9× |
| `D` (tracker + supresión) | 1,00 | 0,90 | 1,7× |
| `E@0,5` (ventana 0,5 s) | 1,00 | 0,75 | 12,9× |
| `E@1,0` (ventana 1 s) | 1,00 | 0,70 | 25,9× |

Calibración de la puntuación barata (`calibrate_quality.py`, mismo clip): correlación de
Spearman con la calidad del crop y ratio conseguido eligiendo el mejor frame de una ventana:

| Métrica sin inferencia | Spearman | ventana 5 fr | 12 fr | 25 fr |
|---|---:|---:|---:|---:|
| `maxblock` (p95 por bloques) | 0,20 | 0,90 | 0,87 | **0,79** |
| `tenengrad` | 0,07 | 0,90 | 0,87 | 0,77 |
| Laplaciano del frame completo | 0,08 | 0,90 | 0,83 | 0,75 |
| `steady` (1 - movimiento) | **-0,14** | 0,89 | 0,81 | 0,70 |

### 6.4 Conclusión medida

1. **La hipótesis de F2b no se confirma**: elegir "1 frame por segundo" con puntuación barata
   pierde ~25-30 % de la calidad de crop que se consigue mirando todos los frames. Con
   ventanas de 1 s la calidad relativa se queda en 0,70-0,79, no en 0,95.
2. **`face_every` alto sin selección tampoco es equivalente**: `A@25` = 0,76.
3. **Las dos palancas que sí funcionan hoy**:
   - **muestreo cada ~0,2 s (`A@5`)**: mismo recall, calidad 0,91 y **5× menos inferencias**;
   - **supresión por track resuelto (`D`)**: calidad 0,90 con 1,7× menos.
4. La métrica barata que mejor predice es la nitidez por bloques (`maxblock`); la componente
   de "estabilidad" (steady) correlaciona **negativo** y se ha puesto a peso 0 por defecto en
   `FrameQualityScorer`.
5. El gate de la spec (≥98 % recall + calidad ≥0,95 + ≥4×) **NO pasa** con ninguna estrategia
   probada sobre este escenario: 4× de ahorro y 0,95 de calidad son incompatibles con la
   puntuación barata actual.
6. Consecuencia práctica: **no se reescribe el motor para procesar el stream**. La mejora que
   sí reduce la cola de forma medible es bajar `RF_FACE_EVERY` de 2 a ~5 (0,2 s de muestreo)
   con el modo clip actual, validada con `motor/eval` (identidad, TAR/FAR) y `eval_cruces.py`.
   Solo si esa validación sale limpia se plantea el lector en directo (F3).

### 6.5 Pendiente para cerrar F3/F4

- Validación de identidad de `face_every=5` con `motor/eval` sobre datos reales (hoy no hay
  galería en dev ni personas etiquetadas).
- Repetir el banco con personas reales en varias cámaras (hoy solo 2 cámaras con gente).
- Si `A@5` degrada identidad, probar `D` (tracker) como alternativa con 1,7× de ahorro.

| Fase | Contenido | Estado |
|---|---|---|
| F0 | Presupuesto de cómputo y hardware | **hecho** (§6.1) |
| F1 | Banco de referencia | **hecho** (§6.2) |
| F2 | Simulación offline A-E | **implementado + medido** (§6.3) |
| F2b | Barrido de `face_every` y selección por calidad | **medido: no cumple** (§6.3-6.4) |
| F3 | Lector en directo en sombra (`/rf`) | **no procede** hasta validar `A@5` |
| F4 | Decisión y rollout por cámara | pendiente de la validación de identidad |
| F5 | Mejoras M1-M11 | M11 (`face_every` óptimo) es la vía principal |
| P | Postfase de validación | ver §7 |

## 7. Postfase P — validación

1. `pytest motor/tests` completo en verde + `php -l`/`py_compile` de lo tocado.
2. `motor/eval/eval.py` sin regresión de TAR/FAR (el replay no debe cambiar umbrales).
3. Informe A vs ganadora sobre el banco: recall, calidad relativa, inferencias, latencia.
4. Carga: simular 11 cámaras a ritmo real ≥ 12 h en sandbox; cola estable, sin fugas de
   FD/RAM/procesos, p95 estable; corte RTSP y reinicio sin duplicados.
5. Operación: flags apagados por defecto, rollback a modo clip inmediato, sin secretos en el
   diff, `perf_snapshot` sin degradar la web.
6. Marcar el plan `EJECUTADO` con resultados, o `PARCIAL` con pendientes.

## 8. Riesgos

- El tracking puede fallar en grupos/oclusiones; C/D/E no sustituyen a una detección real cuando
  la caja se desvía (por eso el tracker caduca y fuerza re-detección).
- El banco depende de grabar escenas representativas (el proyecto está parado y no hay clips).
- En `mail` (EPYC) la contención es el factor dominante: las pruebas en sombra deben correr con
  CPU acotada para no degradar el sistema vivo.
- La calidad relativa se mide con nitidez del crop; la validación final de identidad sigue siendo
  `motor/eval`.
