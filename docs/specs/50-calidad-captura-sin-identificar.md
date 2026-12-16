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

## Fases pendientes

3. **Fase 3 — calidad aprendida (B6):** `p_fiable` en paralelo a las puertas
   (requiere banco etiquetado; `medir_banco.py`).
4. **Fase 4 — rescate asíncrono (B5, B7):** worker con doble embedding y
   reglas conservadoras (solo match/refuerzo, sin crear persona, sin galería).
   Gate previo: medir en el banco si SR mejora la discriminación.
5. **Fase 5 — apariencia y reproceso (D10, D11).**
6. **Fase 6 bis — insignias de origen y contadores por fase.**

## Flags de apagado

Cada fase se puede desactivar por `.env` (`RF_PREFILTER`, `RF_BEST_OF_TRACK`,
`RF_BODY_REDETECT`, `RF_HQ_CAPTURE`, `RF_RESCUE`, `RF_APARIENCIA`).
