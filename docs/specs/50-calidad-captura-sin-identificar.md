# 50 — Calidad de captura para recuperar caras descartadas

Estado: en curso 2026-12-16.
Ámbito: `motor/`, `libs/avistamientos.php`, `admin/datatables.php`,
`admin/pages/accesos/`, `admin/pages/visitantes/`, `admin/files/app.js`.

## Síntoma

Muchas presencias quedan como `sin_rostro` aunque la cara sea reconocible a
simple vista. En el panel la etiqueta «sin rostro» engaña: el avistamiento sí
tenía cara detectada y se descartó o difirió por los filtros de calidad.

## Línea base (Fase 0, producción 2026-12-16)

`avistamientos`: 2.932 asignado, 105 tentativo, 15.286 sin_rostro.
`motor/audit/diagnostico_sin_rostro.py` sobre los sidecars archivados:

| Local | Motivo | n | lado mediano |
|---|---|---|---|
| 1 | discard / sin_cara (pase sin cara detectada) | 5.669 | — |
| 1 | discard / small_face | 2.841 | 24 px |
| 1 | discard / low_faceness | 994 | 57 px |
| 1 | discard / low_det_score | 594 | 59 px |
| 1 | defer / candidate_pending | 726 | 33 px |
| 1 | defer / accumulating | 414 | 31 px |
| 3 | discard / sin_cara | 3.320 | — |
| 3 | discard / small_face | 318 | 12 px |
| 3 | defer / accumulating | 119 | 31 px |

Los 6 casos reportados (fotos 19093, 19092, 19049, 19050, 19039, 18746) son
caras de 18–36 px (`metodo=defer`), es decir, `small_face` / acumulación: el
lado es menor que `identity_match_min_side` (40 px). En oficina (local 1) las
cámaras ya capturan 1920×1080 (`subtype=0`); el problema ahí no es la
resolución del stream sino el tamaño de la cara (distancia a la cámara) y la
calidad de la información (compresión, nitidez, pose).

Piloto RTSP cam 40 (local 3, NVR `:556`), `probar_rtsp --profile main`:
- substream 704×576 H.265: abre ~5 s, decodifica ~15,9 fps, 0,21 núcleo.
- main 1920×1080 H.265 (cam 40), 2688×1520 (cam 35): abre ~4,9 s (P50),
  primer fotograma 0,1–1,7 s, decodifica ~13,6 fps, 0,37 núcleo.
- Con 4,9 s de apertura, abrir el main «por evento» no llega a un pase corto.
  Por eso la captura HQ usa un pool **caliente**: la sesión main se mantiene
  abierta unos segundos tras el último evento de la cámara (reutilización) y
  se cierra si sobra presupuesto.

Principio rector: no se bajan los umbrales. Se mejora la señal que miden.
Las mejoras nacen activas en producción (sin modo sombra), con flag de apagado
y guardas automáticas.

## Fase 6 (UI) — hecho

- **Presencias** (`accesos`): selector de tres estados `Identificadas`
  (defecto) / `Todas` / `Solo sin identificar`. Antes el checkbox «Incluir
  presencias sin rostro» mezclaba las identificadas con las demás y no
  permitía ver solo las no identificadas. «Solo sin identificar» pagina en
  SQL; «Todas» mantiene la mezcla ordenada por hora.
- **Personas** (`visitantes`): se elimina el selector `sin_rostro` (no tiene
  sentido: una persona existe porque se le identificó un rostro), su JS y la
  rama del endpoint que además rompía el paginado (cargaba 2000 filas y
  recortaba en PHP). El listado vuelve a paginar en SQL.
- **Motivo legible**: `avist_motivo_legible()` lee el sidecar archivado
  (`motor/avist_sidecar/<local>/<id>.json`) y traduce `reason` a una frase
  corta; la etiqueta pasa de «Sin rostro identificable» a «Sin identificar».
- `admin/files/app.js`: el valor de `#sin_rostro` se lee como `value` si es
  `<select>` (antes solo `checked`).

## Fase 1 — preprocesado (C8, C9, A3) — hecho

- **Calidad JPEG de candidatos**: `CameraWorker(candidate_jpeg_quality=...)`
  codifica los candidatos a `RF_STREAM_CAND_JPEG_Q` (default 94) en lugar de
  reutilizar el JPEG 80 del búfer. Elimina la doble compresión antes de medir
  nitidez/embedding.
- **Prefiltro** (`motor/core/prefilter.py`): `upscale_crop` = denoise
  bilateral ligero + `INTER_LANCZOS4` (antes `INTER_LINEAR`) en `_detect_in_roi`
  y `_escalate_face_crop`. No se usa para medir las puertas (que siguen sobre
  el recorte nativo): solo mejora la imagen que entra al detector/embedding.
  Flags `RF_PREFILTER`, `RF_PREFILTER_DENOISE`, `RF_PREFILTER_MAX_SIDE`.
- **Mejor fotograma (A3)**: `FrameQualityScorer` se inyecta como `quality_fn`
  del `CameraWorker` (`RF_STREAM_QUALITY_SELECTOR`). Antes era `0.0` fijo, así
  que las «mejoras de calidad» del selector nunca se disparaban. Con la
  puntuación real, el selector emite el mejor fotograma del cubo (nitidez
  «blocks» + luz) además del primero.
- **Redetección sobre el cuerpo (C9)**: si dos pasadas no ven cara,
  `InferenceWorker._redetect_body` amplía la caja del cuerpo/ROI
  (`RF_BODY_REDETECT_UPSCALE=2.5`, tope `body_redetect_max_side=1280`) y
  reintenta con `analyze_low`; las caras se mapean a coordenadas nativas.

## Fase 2 — captura HQ RTSP main (A1) — hecho

- `motor/core/hq_capture.py`: `HQCaptureManager` con **pool caliente** (la
  sesión main se mantiene `hq_keepalive_s` tras el último evento y se
  reutiliza), semáforo `hq_max_concurrent`, cooldown por cámara y circuit
  breaker externo (`paused` = cola de inferencia saturada).
- Disparo proactivo en `StreamRunner._on_candidate` al primer candidato del
  evento (`NEW_EVENT`), con el ROI de movimiento. Solo para cámaras cuyo
  stream actual NO es main (local 3); local 1 ya captura 1920×1080.
- Cada fotograma leído del main se recorta al ROI **conservando resolución
  nativa** y se encola como candidato `source="hq"` en el mismo búfer (índice
  sintético 1.000.000+) con prioridad `QUALITY_IMPROVEMENT`. El worker de
  inferencia no aplica el control de orden del substream a los candidatos HQ.
- Estado en `stream_status.json` → `hq` (`manager.snapshot()` + candidatos).

## Cierre del plan (2026-12-16, segunda iteración)

- **Fase 0**: `motor/audit/banco_sin_rostro.py` exporta la plantilla CSV del
  banco etiquetable (`avistamiento_id,...,lado,nitidez,faceness,pose,motivo,
  source,etiqueta,persona`) a partir de `avist_sidecar`. Pendiente de que una
  persona rellene `etiqueta`/`persona`.
- **Fase 1.4**: `prefilter.average_crops` = promedio temporal (mediana) de los
  recortes alineados de la pista; se usa en el rescate como material extra
  antes del SR.
- **Fase 2**: disparo **reactivo** (`InferenceWorker.on_sin_identidad` →
  `StreamRunner._hq_request`) además del proactivo; circuit breaker también
  por latencia extremo a extremo (p95 ≥ 30 s); métricas `hq.manager.open_ms_p95`
  y `inference.hq_faces`.
- **Fase 3**: `p_fiable` se guarda en el sidecar; guarda automática
  (`calidad_fiable_max_ratio`, ventana 200): si la proporción de aceptadas
  supera 0.25, la vía se pausa y cuenta `calidad_fiable_guard`.
- **Fase 4**: TTL del material (`rescue_max_age_s`), límite por carga
  (`rescue_max_load`), breaker por racha de rechazos
  (`rescue_breaker_fails`, pausa 10 min, contador `rescue.breaker_trips`).
- **Fase 5**: la pista por apariencia exige **continuidad** (la persona se vio
  hace poco en la misma cámara, `recent_passes`); si no, no se propone.
- **Fase 6**: contadores de calidad de captura visibles en el panel
  (Presencias), leídos de `stream_status*.json` del local.

## Fase 3 — calidad combinada aprendida (B6) — hecho

- `motor/core/calidad_fiable.py`: `p_fiable` = logística sobre lado, nitidez
  normalizada, `det_score` y faceness. Se activa solo para el motivo
  `small_face` (una cara peor valorada por UNA puerta puede aceptarse si la
  evidencia combinada es buena). **No** relaja `low_sharpness`,
  `low_det_score`, `low_faceness` ni el piso absoluto de 16 px.
- `identity_service._decide`: si `debe_aceptar(obs, reason, cfg)` la cara sigue
  el camino normal (sesión/candidato) en lugar de `DISCARD`. Contador
  `calidad_fiable_accepts` expuesto en `stream_status.json`.
- Coeficientes por defecto conservadores en código; entrenables con
  `motor/audit/entrenar_calidad.py` (`--csv banco.csv`) a
  `motor/models/calidad_facial.json` (gitignored). Flags `RF_CALIDAD_FIABLE`,
  `RF_CALIDAD_FIABLE_MIN` (0.85), `RF_CALIDAD_FIABLE_MODEL`.

## Fase 4 — rescate asíncrono con doble embedding (B5, B7) — hecho

- `InferenceWorker._remember_rescue_material`: por pista guarda hasta 4
  `(crop original, kps locales)` de la cara.
- `_rescue_maybe` (desde `_publish_sin_rostro`, tras publicar la evidencia
  `sin_rostro`): si el motivo fue `small_face` / `low_sharpness` /
  `low_det_score` / `low_faceness` y hay `>= rescue_min_frames`, encola un
  trabajo en un `ThreadPoolExecutor(max_workers=1)`.
- `_rescue_task`: por cada recorte, `superres.enhance` (SR no generativo) +
  `reembed_face` con los kps escalados; **doble embedding**: solo se usa si
  `cos(restaurado, original) >= RF_RESCUE_MIN_COS` (0.45). Media de los
  aceptados y `identity._score` contra la galería.
- Reglas conservadoras: solo MATCH a identidad existente con
  `score >= RF_RESCUE_MIN_SCORE` (0.60) y margen >= 0.05; **nunca crea
  persona** y **no admite en galería** (el ctx no lleva `embedding`).
  Publica con `rep_key=rescue:<session_key>` y el mismo `session_key`, de modo
  que la ingesta PHP actualiza el mismo avistamiento por `clave`.
- Contadores `rescue.queued/done/matched/rejected` en `stream_status.json`.
  Flag `RF_RESCUE`.

## Fase 5 — apariencia y reproceso (D10, D11) — hecho

- `motor/core/apariencia_match.py`: `best_match(desc, store, persons, ...)`
  compara el descriptor de torso con la galería de apariencia reciente
  (`max_age_s`), exige `>= RF_APARIENCIA_MIN_COS` (0.80) y margen 0.05 sobre
  el segundo (un empate no es pista).
- En `_publish_sin_rostro` se guarda en el sidecar `apariencia_persona` y
  `apariencia_cos`; el panel muestra «Tal vez <cod> (por apariencia)».
  **Solo informativa**: no decide identidad, no admite en galería, no crea
  personas. Flag `RF_APARIENCIA`, contador `apariencia_hits`.
- Reproceso periódico: `deploy/systemd/rf-sin-rostro.service` + `.timer`
  (`05:30`, `Nice=15`, locales 1 y 3, `--limite 200`), añadidos a
  `deploy/install_services.sh` (`TIMERS`/`ONESHOT_UNITS`).

## Fase 6 bis — insignias y contadores — hecho

- Sidecar de avistamiento: nuevos campos `source` (`""`/`hq`/`rescue`),
  `apariencia_persona`, `apariencia_cos`.
- Panel (`admin/datatables.php`): en las presencias sin identificar se añade
  la insignia de origen (`Captura HQ`, `Recuperada por SR`) y la pista de
  apariencia.
- Contadores en `stream_status.json` → `inference`: `body_redetected`,
  `calidad_fiable_accepts`, `apariencia_hits`, `rescue{queued,done,matched,rejected}`;
  y `hq{manager,candidates}`.

## Flags de apagado

Cada fase se puede desactivar por `.env` (`RF_PREFILTER`, `RF_BEST_OF_TRACK`,
`RF_BODY_REDETECT`, `RF_HQ_CAPTURE`, `RF_RESCUE`, `RF_APARIENCIA`).
