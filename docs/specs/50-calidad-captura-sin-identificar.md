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

## Fases siguientes

1. **Fase 1 — preprocesado (C8, C9, A3):** calidad JPEG de candidatos,
   prefiltro (`motor/core/prefilter.py`), interpolación en el recorte ROI,
   mejor fotograma por pista, redetección sobre el cuerpo.
2. **Fase 2 — captura HQ RTSP main (A1):** `motor/core/hq_capture.py` con
   pool caliente, semáforo, cooldown y circuit breaker; candidatos `source=hq`
   que actualizan el mismo avistamiento.
3. **Fase 3 — calidad aprendida (B6):** `p_fiable` en paralelo a las puertas.
4. **Fase 4 — rescate asíncrono (B5, B7):** worker con doble embedding y
   reglas conservadoras (solo match/refuerzo, sin crear persona, sin galería).
5. **Fase 5 — apariencia y reproceso (D10, D11).**
6. **Fase 6 bis — insignias de origen y contadores por fase.**

## Flags de apagado

Cada fase se puede desactivar por `.env` (`RF_PREFILTER`, `RF_BEST_OF_TRACK`,
`RF_BODY_REDETECT`, `RF_HQ_CAPTURE`, `RF_RESCUE`, `RF_APARIENCIA`).
