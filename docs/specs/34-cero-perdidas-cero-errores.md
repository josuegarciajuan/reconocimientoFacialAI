# 34 — Cero pases perdidos, cero infiltraciones, cero duplicados

Estado: **en curso** (F0 y F1 implementadas 2026-12-07; F2-F6 planificadas)
Ámbito: `motor/stream_camera_worker.py`, `motor/core/stream_capture.py`,
`motor/audit/embudo_pases.py`, `motor/audit/medir_captura.py`,
`motor/audit/oraculo_pases.py`, `tools/camaras_dahua.py`, `motor/core/identity_service.py`,
`clasificadorV2.php`, esquema de BD.

## Objetivo

1. **Ninguna cara que pase por delante de una cámara se pierde.**
2. Clasificación **sin infiltraciones ni duplicados**.
3. **Todo automático**, sin intervención humana. No existen pases "sin identificar".
4. Sin cambio de hardware (sin GPU). Se admite cambiar la **configuración** de las cámaras.
5. Reconfirmación con IA **local** (`qwen3.5:9b` en Ollama de `mail`), nunca servicios externos.
6. Se admite cualquier cambio de esquema necesario.

## Principios de diseño

1. **El avistamiento (pase) es la unidad que nunca se pierde**; la identidad es una
   asignación reversible encima.
2. **Asimetría de errores**: un duplicado se corrige solo (fusión); una infiltración
   contamina la galería y se retroalimenta. Por eso solo se asigna a una persona existente
   con evidencia clara; si hay duda se crea persona **tentativa "posible duplicado de X"**
   y la consolidación automática decide después.
3. **Más y mejor evidencia antes que umbrales más finos**: mejores píxeles (captura),
   más caras por pase (cobertura) y decisión por pase (centroide).
4. **Nada se borra** hasta que la identidad está estable; todo cambio deja historial.
5. Toda fase va tras flags `RF_*` reversibles y se mide en el trío
   **recall de pases / duplicados / infiltración**.

## Diagnóstico medido (2026-12-07, solo lectura)

### Captura
| Hecho | Valor |
|---|---|
| Cámaras | 11 Dahua OEM: XS-IPT744SWHA-2U (2 MP) en 15-18, 20, 21, 24; XS-IPDM885AW-4 (4 MP) en 22, 23; la 19 admite 4 MP; la 14 no responde a la API |
| Configuración actual | main stream 1920×1080, **HEVC CBR 1536 kbps, 25 fps** (~60 kbit/fotograma) |
| Lector stream | **~3,8 fps efectivos** por cámara (800 frames / 210 s) frente a 25 emitidos |
| Transporte | El worker de stream **no fuerza TCP** |
| Errores en 6 h (`journalctl -u rf-stream`) | 638 `RTP bad cseq` + 611 `Could not find ref with POC` + 263 `cu_qp` |
| OSD | Cámara 19: el OSD de fecha cruza las caras (ver spec 33) |

### CPU
| Máquina | CPU | Estado |
|---|---|---|
| `mail` (prod) | 10 núcleos EPYC, 58 GB | load 24, PSI 86 %; `rf-stream` ≈5 núcleos; inferencia ≈0,5 frames/s, cola 119 con 117 s de retraso |
| `liveyourdre2` | 10 núcleos Xeon 6230R, 18 GB | load ~4, **swap 10/11 GB usado** |

### Pipeline (código)
- El selector emite como máximo 1 candidato cada 2 s por cámara (`min_gap_ms=2000`); la
  calidad del candidato es siempre 0 porque `quality_fn` no se inyecta.
- El detector ve el frame reducido a 640 px (una cara de 30 px queda en ~10 px); solo 1 de
  cada 4 negativos escala a 1280.
- El búfer guarda JPEG q80 y la inferencia usa esa recompresión.
- Los descartes por calidad no dejan rastro (`DISCARD` sin recorte ni ledger).
- `late_birth=confirmed`: un pase visto una vez sin match queda como candidato en RAM
  (TTL 900 s) y no se publica si no reaparece; un reinicio lo borra (no hay `close()` al parar).
- Backpressure ≥150 descarta también `POSSIBLE_NEW_PERSON`.
- `clasificadorV2.php` **borra todas las fotos de una estancia menos la primera**.
- Producción en ~6 min: 163 caras → 88 descartadas (`small_face` 57, `low_faceness` 26),
  56 diferidas, **22 publicadas**; 16 suprimidas y 0 confirmadas.

### IA local
- Servicio `ia` (`/root/ia`) usa **Ollama en `mail`** (loopback 11434; túnel 127.0.0.1:11500
  desde `liveyourdre2`). Modelos con visión: `qwen3.5:9b` (alias `local-vision`,
  `local:foto`), `qwen3.5:35b`, `qwen2.5vl:3b`.
- `rf` ya apunta a `http://localhost:11434` con `motor/core/vlm_local.py`.

## Fases

### F0 — Línea base y oráculo automático (implementado)
- `motor/audit/embudo_pases.py`: embudo por cámara (eventos, eventos con cara, candidatos,
  caras, decisiones y motivos, publicados, `recall_publicado`).
- `motor/audit/medir_captura.py`: fps efectivo por cámara, reconexiones, errores de decoder
  del journal, distribución de `face_side`/`det_score`/pose de lo publicado.
- `motor/audit/oraculo_pases.py`: pasada densa offline sobre los clips (detección a 1280) y
  agrupación en pases; cruce con el ledger para medir **recall real de pases** sin etiquetar.

### F1 — Captura: píxeles buenos y CPU liberada (implementado)
- `tools/camaras_dahua.py`: `backup` / `apply` / `restore` / `show` sobre la API CGI Dahua
  (Encode + VideoWidget + getDeviceType), con verificación releyendo la config. Nunca
  imprime credenciales.
- `motor/core/stream_capture.py`: capturador con **RTSP por TCP** y **último fotograma**
  (descarta intermedios, no acumula retraso), reconexión infinita con backoff, métricas.
- `motor/stream_camera_worker.py`: usa el capturador nuevo; `frame_ts` = captura real.
- `motor/stream_runner.py`: métricas `capture_dropped`/`capture_lag_s` en `status()` y flag
  `--capture-tcp`.

Ajustes de cámara objetivo (aplicar con `camaras_dahua.py`, con backup y piloto en la 22):

| Cámaras | Resolución | FPS | Bitrate | GOP |
|---|---|---|---|---|
| 2 MP (15-18, 20, 21, 24) | 1920×1080 | 10 | 4096 kbps | 20 |
| 4 MP (19, 22, 23) | 2688×1520 | 10 | 6144 kbps | 20 |
| 19 | además, mover el OSD | | | |

Motivo: 25→10 fps decodifica un 60 % menos (libera CPU) y con 2,7× más bitrate cada
fotograma sale ~6× más nítido. Las caras de 4 MP son 1,4× más grandes de lado.

#### Resultado medido en producción (2026-12-07, tras desplegar F1)

Cámaras aplicadas con `tools/camaras_dahua.py` (backup en
`motor/backups/camaras/`, la 14 no expone API CGI):

| Cámaras | Antes | Después |
|---|---|---|
| 15-18, 20, 21, 24 (2 MP) | 1080p, 25 fps, 1536 kbps, GOP 50 | 1080p, **10 fps, 4096 kbps, GOP 20** |
| 19, 22, 23 (4 MP) | 1080p, 25 fps, 1536 kbps | **2688x1520, 10 fps, 6144 kbps, GOP 20** |

Notas del firmware (aprendidas al aplicarlo):
- La **resolución es compartida** por main, substreams y `SnapFormat`: cambiarla
  en el main la propaga a todas y revertir la copia devuelve el main a 1080p.
  La herramienta la acepta e informa; solo revierte FPS/BitRate/GOP colaterales.
- Algunos modelos devuelven HTTP 400 en `setConfig` de corrientes extra: no
  impide aplicar el main (la herramienta lo tolera).
- El panel sigue generando snapshots correctamente (33-51 KB por cámara).

Efecto en el pipeline (`rf-stream`, ~2,5 min tras reiniciar):

| Métrica | Antes | Después |
|---|---|---|
| Errores decodificador (6 h) | 638 RTP + 611 `ref POC` | ~14 RTP + 9 `ref POC` en 12 min (casi todos al reconectar) |
| PSI CPU `mail` (avg10) | 86 % | ~70 % |
| Frames procesados por cámara | ~3,8/s (UDP, con frames corruptos) | 1,3-4,6/s (TCP, último fotograma, sin corrupción) |
| Caras detectadas / frames procesados | 163 / 190 | 62 / 70 (con caras de más calidad) |
| **Match sobre caras detectadas** | **21 / 163 (13 %)** | **32 / 62 (52 %)** |
| Cola de inferencia (más antigua) | 117 s | 78 s |
| `small_face` en descartes | 57 de 88 | 11 de 26 |

La tasa de reconocimiento se multiplicó por 4 con menos CPU: las caras llegan
nítidas y del tamaño correcto. **Nuevo cuello**: la capacidad de inferencia
(~0,5-0,9 frames/s con 11 cámaras) frente a ~5,5 candidatos/s que producen los
eventos; el broker llega a 150 y empieza a descartar mejoras. Es lo que atacan
F2 (detección en ROI nativo) y F3 (menos candidatos por evento, decisión por
pase). Además, en `mail` hay procesos ajenos al proyecto
(`/app/pipeline_dist/image_worker.py`, SuperServer) que consumieron hasta 4
núcleos durante la medición.

### F2 — Zona de caras autocalibrada + detección a resolución nativa (implementado)
`motor/core/face_zones.py` (modelo puro) + `motor/core/face_zones_store.py`
(persistencia atómica en `motor/calib/face_zones/<local>/<cam>.json`, tolerante a
corrupción):

- Rejilla normalizada 32×18 que acumula centro, lado (normalizado por el ANCHO del
  frame para que `lado·w = px`) y hora de cada cara detectada (también las de
  descartes).
- `zones()`: celdas que suman el 98 % de la masa → componentes conexas → margen
  15 % → hasta `RF_FACEZONE_MAX_ZONES` (3).
- Mapa de tamaño por banda vertical → `median_side_px` → ampliación
  `clamp(64/lado, 1, RF_FACEZONE_UPSCALE_MAX)` topada a 1280 px de lado mayor.
- `ready` con ≥ `RF_FACEZONE_MIN_FACES` caras en ≥ `RF_FACEZONE_MIN_HOURS`
  franjas horarias: se autocalibra sin intervención.

`MotionDetector.last_bbox_norm` expone la unión de contornos (normalizada) y viaja
en `FrameCandidate.roi`. `InferenceWorker._detect(img, cam, roi)`:

1. Si la cámara está `ready` y no toca exploración: elige la zona con mayor
   intersección con el movimiento (se exige ≥ 0,5; si no, frame completo), recorta
   en NATIVO, amplía según el mapa de tamaño y detecta con la misma escalera
   640/1280 sobre el recorte.
2. Mapea `bbox`/`kps` a coordenadas nativas (`offset + valor/factor`); el
   `embedding` se conserva (se calculó sobre el recorte ampliado, que tiene más
   píxeles por cara).
3. Exploración `RF_FACEZONE_EXPLORE_EVERY` (1 de cada 10 candidatos) y, si el
   movimiento cae mayoritariamente fuera de las zonas, se analiza el frame
   completo: el mapa se amplía solo y no se queda ciego.

Flags: `RF_FACEZONE_ENABLED` (1), `_MIN_FACES` (50), `_MIN_HOURS` (3),
`_EXPLORE_EVERY` (10), `_UPSCALE_MAX` (2.5), `_MAX_ZONES` (3), `_TARGET_SIDE` (64).
`status()["facezones"]` y `stats()["detect_roi"]` exponen el estado por cámara;
`motor/face_zones.py show|reset` lo inspecciona/borra.

Limitaciones: el modelo vive en memoria del worker y son varios hilos de inferencia
con un único escritor por cámara (lock en proceso); un recálculo externo no se ve
hasta reiniciar. Con movimiento fuera de zona se paga el frame completo (exploración).

#### Coste real de la inferencia (medido en `mail`, 2026-12-07)

Micro-benchmark con el modelo real sobre un frame de 1080p:

| Pasada | Tiempo |
|---|---|
| Detección a `det_size` 640 | **~460 ms** |
| Detección a `det_size` 1280 (escalado) | **~1573 ms** |

Con `RF_STREAM_MIN_GAP_MS=2000` y 11 cámaras, los eventos generan ~1,5-2
candidatos/s, pero el proceso solo resuelve 0,4-0,9/s: la cola supera los 120 s
y el watchdog (`stream_health.py`) reinicia `rf-stream` cada 2-4 min. Palancas
aplicadas y medidas:

| Ajuste | Efecto medido |
|---|---|
| Cámaras 25 → 10 fps (F1) | decodificación −60 % |
| Clips: escribir el JPEG del búfer sin re-codificar | elimina 12 JPEG de 1080p/4MP por clip |
| Búfer: JPEG a 2 fps y a plena calidad solo en candidatos (`RF_STREAM_BUFFER_FPS`) | menos codificación que la inferencia |
| Cámaras 10 → **6 fps** | decodificación −40 % adicional |
| `RF_STREAM_MIN_GAP_MS` 2000 → **8000** (operativo, en `.env`) | cola estable en ~30-50 s en vez de 120 s+ |

Estado tras los ajustes (272 s): candidatos 0,66/s, procesados 0,55/s, cola 29
(máximo 48 s), PSI CPU 48 % (avg10), salud `ok`, `detect_roi` aún 0 porque las
zonas no alcanzan el gate (25 caras / 2 franjas horarias).

**Conclusión honesta**: el cuello es la CPU de `mail` para 11 cámaras + panel +
BD. Las siguientes palancas, por orden de impacto y sin hardware nuevo:

1. **Escalado a 1280 sobre el recorte de la cara**, no sobre el frame completo
   (hoy cuesta 1,1 s extra en ~25 % de las candidatas).
2. **`det_size` de la pasada baja a 448-512** y medición del efecto en recall.
3. **Perfilar `rf-stream`** (py-spy) para confirmar el reparto entre
   decodificación, movimiento, cruces y codificación JPEG.
4. F3: decisión por pase (menos candidatos, más evidencia por pase).

#### F2b — Escalado sobre el recorte de la cara + perfilado (implementado)

Las palancas 1-3 anteriores, resueltas en el worker de inferencia:

**A1. Segunda pasada sobre el recorte, no sobre el frame.** Cuando una cara de
la pasada baja necesita escalado (`side < escalate_face_side` o
`det_score < escalate_score`, ~25 % de las candidatas), ya no se analiza el
frame completo a 1280:

1. bbox expandido `RF_ESCALATE_MARGIN` (1,2) por lado → caja de **3,4x** el
   tamaño de la cara, recortada al frame;
2. recorte redimensionado para que la cara mida ≈ `RF_ESCALATE_TARGET_SIDE`
   (112 px), con el lado mayor del recorte topado a `RF_ESCALATE_MAX_CROP`
   (640 px);
3. segunda pasada con **`analyze_low` (det_size 640)**, no 1280;
4. mapeo de vuelta con el mismo `_map_face` (se deshace escala y offset;
   `embedding` intacto), así que el resultado es válido tanto en frame completo
   como dentro de `_detect_in_roi` de F2 (se compone sin romper el mapeo);
5. **fusión** con la pasada baja deduplicando por IoU ≥ 0,5 y conservando la de
   mayor `det_score` (la del recorte ampliado). Antes el resultado de la pasada
   1280 *sustituía* a la baja y podía perder otras caras del frame; ahora no se
   pierde ninguna.

Coste esperado por escalado: 2 x 460 ms ≈ 920 ms frente a 460 + 1573 ms del
frame completo a 1280 → **~640 ms menos** (≈40 % del coste de la candidata en
ese caso) y sin el pico de 1,5 s que disparaba la cola. Calidad del embedding:
el detector ve la cara a ~190 px (640 / 3,4) en vez de ~18 px, y ArcFace la
alinea sobre más píxeles reales (menos interpolación y menos ruido de
compresión). Si el recorte no es viable (bbox degenerado), se cae a
`analyze_high(img)` como antes (red de seguridad); sin caras, la escalada cada
N negativas sigue usando el frame completo.

Flags: `RF_ESCALATE_MARGIN` (1.2), `RF_ESCALATE_TARGET_SIDE` (112),
`RF_ESCALATE_MAX_CROP` (640). Contadores nuevos en `stats()`:
`crop_escalations` (escalados resueltos por recorte) y `high_calls` (solo
caídas reales al frame completo).

**A2. `det_size` de la pasada baja configurable.** `RF_STREAM_DET_LOW`
(`Config.stream_det_low`, default **640**) permite bajarlo por `.env`; el
runner lo usa salvo que se pase `--det-low` explícito. El default no cambia.

**A3. Perfilado barato por etapa.** Con `RF_PROFILE=1` el worker acumula
tiempos (`perf_counter`) de `decode`, `detect_low`, `detect_escalado`, `embed`,
`decide`, `admit`, `encode` y `publish`, y los expone en
`stats()["profile_ms"]` (media acumulada y nº de muestras). Sin el flag no se
mide nada (el propio `perf_counter` se evita), de modo que no hay coste en
producción.

### F3-lite — Control de carga sin tocar systemd (implementado)

El watchdog de salud detiene el runner si la cola de inferencia supera 120 s
(`motor/core/stream_health.py`). Con 11 cámaras y ~0,5-0,9 inferencias/s la cola
crecía hasta reiniciar el servicio cada 2-4 min. Ahora, sin cambiar la unit:

| `.env` | Default | Efecto |
|---|---|---|
| `RF_STREAM_MIN_GAP_MS` | 2000 | ritmo máximo de candidatos por cámara |
| `RF_STREAM_MAX_FPS` | 8 | tope de frames procesados por segundo |
| `RF_STREAM_SHED_ABOVE` | 150 | cola a partir de la cual se descartan mejoras |
| `RF_STREAM_CLIP_FRAMES` | 12 | fotogramas por clip para el oráculo |
| `RF_STREAM_BUFFER_FPS` | 2 | JPEG de fotogramas no candidatos (búfer/clip) |

Además, el capturador fija `OPENCV_FFMPEG_CAPTURE_OPTIONS` una sola vez por proceso
(antes cada objeto la guardaba/restauraba y competía con los otros 10) y libera la
`VideoCapture` **desde su propio hilo**, no desde `stop()`: liberar desde otro hilo
mientras el lector estaba en `read()` abortaba el proceso (`terminate called without
an active exception`, visto en producción 2026-12-07).

### F2b — Escalado sobre el recorte de la cara (implementado)

Medido: `det_size` 640 = 460 ms, 1280 = 1573 ms. El escalado se disparaba en ~25 %
de las candidatas y re-analizaba el FRAME COMPLETO a 1280. Ahora, por cada cara que
necesita escalado:

1. recorte local con borde `RF_ESCALATE_MARGIN` (1.2 → caja de 3.4× el lado de la cara);
2. reescalado para que la cara quede a ~`RF_ESCALATE_TARGET_SIDE` px (112), con tope
   `RF_ESCALATE_MAX_CROP` (640 px de lado mayor);
3. pasada `analyze_low` (640) sobre el recorte y mapeo a coordenadas nativas;
4. fusión con las caras de la pasada baja deduplicando por IoU ≥ 0,5 (mayor `det_score`).

Coste: ~920 ms frente a 460 + 1573 → **~640 ms menos** por escalado, y la cara
llega al detector con más resolución real. Si el recorte es degenerado (borde,
caja < 8 px) se cae a `analyze_high` como red de seguridad. Contador nuevo
`crop_escalations`.

Además: `RF_STREAM_DET_LOW` (default 640, sin cambiar el comportamiento) y perfilado
por etapa con `RF_PROFILE=1` → `stats()["profile_ms"]` (`decode`, `detect_low`,
`detect_escalado`, `embed`, `decide`, `admit`, `encode`, `publish`).

### F3 — Decisión por pase y persona tentativa (implementado)

- **La pista que muere cierra su sesión** (`identity.close`) en el acto: antes solo se
  resolvía al caducar el TTL de 120 s o al llegar otra cara.
- **Latido `identity.tick()`** cada `identity_tick_s` (15 s) desde el bucle de
  inferencia: en una cámara tranquila una sesión ya no puede quedarse sin publicar.
- **Parada ordenada**: al terminar el proceso se hace `flush()` de todas las sesiones
  abiertas y se drenan las publicaciones pendientes.
- **Candidatos persistentes**: `motor/pending/candidates/<local>.json` (embedding +
  metadatos, sin recortes) se guarda cada 60 s y al parar, y se restaura al arrancar.
  Un despliegue ya no borra los pases vistos pero no confirmados.
- **`RF_IDENTITY_LATE_BIRTH_POLICY=tentative`**: un pase sin match claro **ya no se
  pierde**: nace una persona **tentativa** (`late_new_tentative`) con sus 3 mejores
  encodings. La asignación a una persona existente sigue exigiendo evidencia clara;
  los parecidos se resuelven después con la consolidación automática (F5) y su
  historial. Es el equilibrio pedido: nada se queda "sin identificar" y no se asigna
  a ciegas (una infiltración contamina la galería; un duplicado se fusiona).

Tests: `motor/tests/test_pase_tentativo.py` (tentativa sin otra cara, `flush`,
persistencia de candidatos) y `test_escalate_crop.py` / `test_profile.py` de F2b.
- `quality_fn` inyectado (`FrameQualityScorer`) y `min_gap_ms` configurable (700 ms).
- Ráfaga de 4 frames al ver una cara; pre-roll de 1 s al abrir evento.
- Backpressure solo descarta `QUALITY_IMPROVEMENT`; `POSSIBLE_NEW_PERSON` va al spool.
- Al morir una pista se llama `identity.close()`; `_expire` en temporizador propio; volcado
  de sesiones y candidatos al parar el servicio.

### F0-bis / F3-bis — Medición por ventana, ráfaga inicial y pase protegido (2026-12-14)

Tres correcciones acotadas a partir de la medición en `mail` (3.715 caras
descartadas y 5.506 candidatos reemplazados desde el 12-12):

- **Auditorías con ventana coherente**: `motor/audit/ventana.py` parsea
  `--since`/`--until` (epoch, `-6h`, `hoy`, ISO) y `embudo_pases`,
  `oraculo_pases` y `medir_captura` aceptan además `--generation` y `--camera`.
  Antes se mezclaba el ledger de varias generaciones/días y el recall podía
  superar 1. Los registros legados sin `ts` se conservan (no se pueden filtrar).
- **Ráfaga inicial por evento**: `SelectorConfig.burst_ms` (por defecto
  `RF_STREAM_BURST_MS=0,500,1200,2500` en el runner) permite inferir los
  primeros 4 candidatos de un evento dentro de `min_gap_ms` (8000 ms en prod).
  Solo levanta el tope de ritmo; siguen aplicándose cubo y calidad. Apagar con
  `RF_STREAM_BURST_MS=off`.
- **El único candidato de un pase no se reemplaza**: en `CandidateBroker`, un
  candidato que es el único pendiente de su evento no puede ser reemplazado por
  uno de OTRO evento (contador `dropped_protected`). El mismo evento sí puede
  reemplazar su propio frame antiguo por uno más reciente.

- **Evidencia de pases sin identidad resuelta** (`sin_rostro`): cuando la
  decisión es DISCARD o DEFER, el worker publica el recorte + frame como
  avistamiento `sin_rostro` (person null) en
  `motor/caras/<local>/<cam>/sin_rostro/`, con sidecar y clave de pista
  (`generation:session_key`). Si la identidad se resuelve después, la misma
  clave actualiza el MISMO avistamiento a `asignado` en vez de duplicarlo.
  La clave del sink es `sin_rostro:<session_key>` (una publicación por pista).
  Desactivable con `RF_STREAM_PUBLISH_SIN_ROSTRO=0`.

- **Alertas contextuales por cámara** (`motor/audit/alertas_contextuales.py`):
  detecta `camara_sin_frames`, `errores_reconexion`, `sin_publicaciones`
  (solo si la cámara suele publicar según su baseline EMA), `descartes_masivos`,
  `cara_pequena` y `cabecera_backpressure`. No usa el volumen absoluto, así que
  Archivo (20) con actividad baja normal no alerta. Escribe
  `motor/logs/alertas_contextuales.json` y admite `--since`, `--json` y
  `--actualizar-base`.
- **Filtro de presencias sin rostro en Presencias** (panel): checkbox
  “Incluir presencias sin rostro” (desmarcado por defecto) que añade los
  avistamientos `estado=sin_rostro` al listado con su evidencia, cámara, hora
  y motivo; respeta los filtros de fecha/cámara y no crea personas.

- **Presencia sin ninguna cara detectada** (`stream_publish_presencia_sin_cara`):
  cuando un candidato no produce ninguna cara, el worker publica una sola vez
  por evento (`sin_rostro:evt:<event_id>`) una evidencia `sin_rostro` con el
  recorte de la caja corporal (`body_tracks`) o del ROI de movimiento. Solo si
  hay evidencia de persona: pista corporal, o ROI con área ≥
  `RF_STREAM_PRESENCIA_MIN_ROI` (0.02) y movimiento disparado
  (`RF_STREAM_PRESENCIA_MIN_MOTION`, 0.04). Nunca crea persona. Apagar con
  `RF_STREAM_PUBLISH_PRESENCIA_SIN_CARA=0`. Si el mismo evento ya tiene una
  presencia, el recorte de la cara descartada no duplica el pase.

- **Reproceso multiframe/ROI de evidencias `sin_rostro`**
  (`motor/audit/reprocesar_sin_rostro.py`): recorre los sidecars `sin_rostro`
  (en cola y archivados), localiza el frame original
  (`admin/fotos_originales/<fotos.id>.jpg` o staging de evidencia), recorta la
  región de cuerpo/ROI, la amplía a `--min-side` (640) y re-detecta a
  `--det-size` (1280). Si aparece una cara, la guarda en
  `motor/caras/sinclasificar/` con el contrato normal del clasificador. Es
  idempotente por `clave` (estado en `motor/logs/reproceso_sin_rostro.json`) y
  acotado con `--limite`; `--dry-run` mide sin guardar.

### Piloto RTSP por cámara (Paco 15)

`tools/camaras_dahua.py` admite `--codec H.264|H.265` en `apply` (además de
fps/bitrate/gop/res/OSD). Procedimiento seguro, una cámara cada vez:

```bash
# 1) inventario y copia de la configuración actual (red de seguridad)
python3 tools/camaras_dahua.py show --cam 15
python3 tools/camaras_dahua.py backup --cam 15
# 2) aplicar SOLO el cambio deseado conservando fps/bitrate/gop actuales
python3 tools/camaras_dahua.py apply --cam 15 --fps 6 --bitrate 4096 --gop 20 --codec H.264
# 3) verificar y observar rf-stream; rollback si empeora
python3 tools/camaras_dahua.py restore --cam 15 --from <YYYYmmddTHHMMSS>
```

Preferir H.264 reduce los errores de HEVC (`Could not find ref`, NAL, POC).
El cambio de configuración de la cámara es manual y requiere red/permisos de
administración de la cámara; el código del resto del plan no depende de él.

Pendiente de esta línea: prueba presencial.

### F4 — Esquema de avistamientos y "todo pase acaba en persona" (planificado)
Tablas `avistamientos`, `avistamiento_caras`, `asignaciones_historial`,
`restricciones_identidad`; columnas `personas.estado`/`fusionada_en`/`posible_duplicado_de`,
`fotos.avistamiento_id`/`es_portada`. El stream escribe un sidecar por avistamiento que
ingiere `clasificadorV2.php`; **se elimina el borrado de fotos**. Se sustituye la supresión
de `late_birth=confirmed` por `PROVISIONAL` tentativa (nunca "sin identificar").

### F5 — Consolidación automática: restricciones, calibración, topología y qwen (planificado)
Restricciones automáticas (coocurrencia = `nunca_unir`; misma pista = `siempre_unir`),
calibración logística por cámara con etiquetas gratis, tiempos de tránsito entre cámaras,
apariencia del mismo día como desempate, y qwen como juez **offline** de la banda gris
(solo con `p ≥ p_baja`, confianza ≥ 0,8 y sin restricción). Antes de activar: medir
precisión y latencia de `qwen3.5:9b` frente a `qwen2.5vl:3b` en `mail`.

### F6 — Reconfirmación facial adicional (planificado, solo si hace falta)
Segundo embedding (AdaFace) evaluado en banco para la banda gris y super-resolución
multi-fotograma de las mejores caras alineadas de un pase.

## Métricas y gates

| Métrica | Fuente | Objetivo |
|---|---|---|
| Errores RTP/HEVC por hora | `medir_captura` | ≈0 |
| PSI CPU `mail` | `/proc/pressure/cpu` | <60 % |
| Recall de pases | `oraculo_pases` | ≥98 % (F3), ≥99 % (F5) |
| Pases registrados | avistamientos vs oráculo | 100 % |
| Infiltración | `auditar_fotos_vs_persona` | 0 |
| Personas por individuo (48 h) | `metricas_ronda` | ≤1,05 |
| Falsos merges | historial + restricciones | 0 |

Ninguna fase se da por buena si empeora cualquiera de las tres métricas de identidad.

## Reversibilidad
- Captura: `tools/camaras_dahua.py restore --cam N --from <ts>`.
- Lector: `--capture-tcp 0` y `--max-fps` restaura el comportamiento anterior.
- Identidad y esquema: flags `RF_*` y migración aditiva (nada se borra).

## Operación
```bash
# línea base y seguimiento
python3 -m motor.audit.embudo_pases --ruta . --local-id 1
python3 -m motor.audit.medir_captura --ruta . --local-id 1 --since "-6h"
python3 -m motor.audit.oraculo_pases --ruta . --local-id 1 --analyze auto
# cámaras
python3 tools/camaras_dahua.py backup --all
python3 tools/camaras_dahua.py apply --cam 22 --fps 10 --bitrate 6144 --res 2688x1520 --gop 20
```
