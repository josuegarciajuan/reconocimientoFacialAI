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

### 6.6 Demanda real medida en directo (2026-12-01, 99 min)

`live_probe.py` (sin guardar vídeo) sobre 11 cámaras, 17:21-19:00:

| Dato | Valor |
|---|---|
| Clips que el motor habría creado | **1.424** (14,4/min, ~863/h) |
| Vídeo total | 15.747 s (~4,4 h de vídeo en 1,65 h de reloj) |
| Duración media de clip | 11,1 s |
| Cámaras más activas | 24 (211), 16 (202), 21 (177), 18 (166), 15 (163) |
| Casi mudas | 14 (4), 20 (67), 22 (77) |

Con `face_every=2` a 12 fps eso son **~15,8 inferencias/s**, frente a **2,5/s** de capacidad
de `mail`: **6,3×** de déficit en una tarde normal.

### 6.7 Corrección: el motor trabaja a 12 fps, no a 25

Los barridos de §6.3 se hicieron sobre clips a 25 fps (el fps de la cámara). El motor graba a
~12 fps (`fps` de la tabla `camaras`), así que `face_every=N` son N frames **del motor**:

- `face_every=2` real = 0,17 s entre inferencias (lo que ya usamos);
- el `A@5` del banco (0,2 s) equivale a `~2,4` en producción;
- el `face_every=5` real (0,42 s) equivale a `A@10` del banco, calidad ~0,81.

`bench.py --fps-target 12` (nuevo) decima cualquier clip al fps del motor para que las
políticas medidas sean las reales.

### 6.8 Banco de pasos reales y prueba de identidad sin enrolar

No hay personas enroladas en dev, así que la verdad se construye del propio banco:

1. `pass_hunter.py`: clips cortos disparados por movimiento con los parámetros reales de la
   BD (sin grabación continua, con topes de clips/bytes/disco y cooldown). En 16 min capturó
   **54 clips** (9 por cámara, 204 MB) en 6 cámaras; caras de 25-52 px.
2. `analyze_passes.py`: una pasada por clip a 12 fps con el detector real; agrupa frames en
   pasos, calcula el centroide de embeddings por paso y agrupa los pasos en identidades con
   `RF_CLUSTER_COSINE=0,50`.
3. Cada política de muestreo se simula sobre esas detecciones (coste 0) y se compara con la
   referencia: fidelidad del crop elegido, acierto de identidad, pasos perdidos y ahorro.
4. `report_passes.py` cruza el ahorro con la demanda real y la capacidad para decidir si la
   política cabe en hora punta.

### 6.9 Resultado de la prueba de identidad (2026-12-02)

Banco: 54 clips de 20 s disparados por movimiento en 6 cámaras. Caras útiles (>=40 px):
cam 24 (sala de juntas, 49-52 px) y cam 17 (oficina, 37-45 px) son las únicas con pasos
suficientes. Analizados **14 clips = 30 pasos** con el detector real; referencia = detección
en todos los frames a 12 fps (el fps del motor) y agrupación por coseno 0,50.

| Política | Fidelidad | p10 | Acierto identidad | Pasos perdidos | Ahorro | Inf/s necesarias | Cabe |
|---|---:|---:|---:|---:|---:|---:|:--:|
| `24` (2 s) | 0,897 | 0,885 | 0,745 | 25,5 % | 22,7× | 1,39 | **sí** |
| `12` (1 s) | 0,918 | 0,907 | 0,803 | 19,7 % | 11,9× | 2,65 | no |
| `8` | 0,933 | 0,924 | 0,883 | 11,7 % | 7,8× | 4,05 | no |
| `E@1.0` | 0,922 | 0,911 | 0,850 | 15,0 % | 6,7× | 4,71 | no |
| `5` | 0,934 | 0,929 | 0,920 | 8,0 % | 5,0× | 6,36 | no |
| `3` | 0,940 | 0,932 | 0,896 | 10,4 % | 3,0× | 10,61 | no |
| `2` (actual) | 0,952 | 0,932 | 0,941 | 6,0 % | 2,0× | 15,84 | no |
| `D` (tracker) | 0,937 | 0,927 | 0,942 | 5,8 % | 1,3× | 24,66 | no |

Lectura:

1. **La calidad del crop no es el problema**: la fidelidad se mantiene en 0,90-0,95 incluso
   mirando 1 de cada 24 frames. El problema es la **cobertura**: al bajar la cadencia se
   pierden pasos cortos (25 % a 2 s) y el acierto de identidad cae a 0,75.
2. **Ninguna política cumple las dos cosas a la vez.** La única que cabe en la capacidad de
   `mail` (2,5 inf/s) es `24` (una inferencia cada 2 s) y pierde 1 de cada 4 pasos.
3. `face_every=2` (lo actual) exige 15,8 inf/s = **6,3×** la capacidad.
4. El tracker (`D`) no aporta aquí: los pasos son cortos y la supresión apenas ahorra.

### 6.10 De dónde puede salir el factor que falta

Datos propios del banco para las palancas restantes:

| Palanca | Medida | Efecto |
|---|---|---|
| **Filtro previo de clips sin persona** (implementado, `RF_FACE_GATE`) | de 54 clips, **28 tenían cara** (52 %); **48 % sin nadie**. Coste medido: 0,76 s por clip | **1,9×** menos inferencias; los cruces de línea se siguen calculando (no se salta el clip) |

Combinación realista: filtro previo (1,7×) × `face_every=5` (2,5×) × tracker (1,3×) ≈ **5,5×**,
con acierto de identidad ~0,92 y 8 % de pasos perdidos. Aún por debajo del 6,3× y del criterio
de identidad; lo que falta es capacidad o menos clips.

### 6.11 Decisión adoptada (2026-12-02)

1. **Gate de caras ON** (`RF_FACE_GATE=1`, 3 muestras a 640): 1,9× de ahorro con pérdida
   nula de cruces. Reversible por `.env`.
2. **`RF_FACE_EVERY=5`** (0,42 s entre inferencias a 12 fps): 2,5× menos inferencias, con
   acierto de identidad 0,92 y 8 % de pasos perdidos medidos en banco.
3. Combinado: 15,8 inf/s → **~3,3 inf/s** frente a 2,5 de capacidad: en hora punta puede
   formarse una cola pequeña. Si se observa que crece, subir a `RF_FACE_EVERY=8` (2,1 inf/s,
   identidad 0,88) sin tocar código.
4. El tracker y las ventanas por calidad **no** se activan: no aportan con pasos cortos.
5. El stream en directo (F3) queda descartado: no mejora el balance calidad/coste medido.

Variables de entorno involucradas (no se versionan; se fijan en `.env` de cada instancia):

```
RF_FACE_EVERY=5
RF_FACE_GATE=1
RF_FACE_GATE_DET_SIZE=640
RF_FACE_GATE_SAMPLES=3
```

### 6.12 Activación en producción (2026-12-02, `/rf`)

Configuración aplicada en `mail` (`.env`, con backup `.env.bak-gate-*`):

```
RF_FACE_EVERY=5
RF_FACE_GATE=1
RF_FACE_GATE_DET_SIZE=640
RF_FACE_GATE_SAMPLES=3
RF_VIDEO_CRF=20          # antes 18: menos CPU de codificación
```

Servicios: `rf-capturador`, `rf-detector`, `rf-clasificador` y `rf-live` activos. El motor
está en modo `local` (sin SuperServer) y `rf-pipeline` sigue apagado. `/ojos` sigue parado.

Primeros 15 minutos:

| Métrica | Valor |
|---|---|
| Clips procesados | 26 (13 con `gate=sin_cara`, 13 con cara) |
| Caras detectadas | 302 |
| Fotos en BD | 20 · Cruces en BD | 10 |
| Cola del detector (`aux/*.txt`) | 13, **estable** (no crece) |
| Panel | 6 ms de respuesta (302) |
| `loadavg` | ~30 (alto pero estable; 15 % idle) |
| Espera en cola | p50 33 s, p95 266 s |
| Extremo a extremo | p50 300 s, p95 562 s |

El reparto del gate coincide con el banco (50 % sin cara). La cola no crece, que era el
criterio; el e2e alto es el arranque con los clips acumulados en el primer cuarto de hora.

**Reversión**: `RF_FACE_GATE=0` y `RF_FACE_EVERY=2` en `.env`, luego
`systemctl restart rf-capturador rf-detector`. Si hay que parar el motor:
`sudo deploy/rf_power.sh off`.

**Ajuste fino previsto**: si la cola empieza a crecer, subir `RF_FACE_EVERY` a 8
(2,1 inf/s, identidad 0,88 en banco) sin tocar código.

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

## 6.13 Nuevo plan aprobado (2026-12-02): stream híbrido y evidencia útil

La decisión de §6.11 (gate + `face_every`) redujo inferencias pero **no** la producción de
vídeos: con 138 clips en 30 min y 143 pendientes, la cola MP4 seguía creciendo. El plan
definitivo pasa a procesar durante la captura y a usar el vídeo solo como evidencia:

Plan: `/root/.opencode/plan/2026-12-02-stream-hibrido-evidencia.md`.

Arquitectura:

```text
RTSP → movimiento/cruces + búfer RAM → candidatos → broker central
     → sesión de presencia → publicación única → clip corto solo si útil
```

Decisiones: clips solo de eventos con cara/cruce/alarma (retención 7 días), p95 < 30 s,
evidencia compacta antes de perder un evento, y una sola tarjeta de revisión por identidad
dudosa (no por crop).

Estado de implementación (commits en `work/20261202113953-stream-hibrido`):

| Pieza | Estado |
|---|---|
| `pipeline_contracts`: `FrameCandidate`, `EvidencePacket`, prioridades | hecho |
| `stream_buffer`: ventana RAM por tiempo/bytes con reservas | hecho |
| `candidate_selector`: cobertura por cubos, alternativas y cadencia tras cara | hecho |
| `evidence_spool`: paquetes atómicos con checksums y estados | hecho |
| `inference_broker`: prioridad, dedupe y backpressure | hecho |
| `stream_camera_worker` + `stream_service`: eventos y pérdida cero | hecho |
| Servicio en sombra, sesiones/sink, revisión deduplicada y clips | pendiente |
| Purga acotada del backlog actual | pendiente (destructiva, confirmar) |

Los tests del núcleo están en `motor/tests/test_stream_*.py` e `test_evidence_spool.py` /
`test_inference_broker.py`.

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
