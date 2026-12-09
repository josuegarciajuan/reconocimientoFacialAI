# 39 — Cierre de la campaña de recall y medición de separabilidad

Estado: **cerrada** (2026-12-09). Sustituye en la práctica al plan de la spec 38
mientras se rediseña la prueba de aceptación.

## Qué se hizo

1. **Parada inmediata** del grabador independiente en producción (`mail`):
   `systemctl disable --now rf-campania-record.service`. Spool drenado por el
   puller (0 ficheros en producción) y temporizadores `rf-campania-pull.timer` y
   `rf-campania-oracle.timer` detenidos y deshabilitados en desarrollo.
2. **Análisis completo** del anillo: 7.966 segmentos, 0 pendientes de oráculo.
3. **Informe final** con la cobertura corregida (solo segmentos analizados).
4. **Borrado de vídeos examinados**: `motor/campania/ring` (≈15 GB) eliminado.
   Se conservan `informe.json`, `pases.json`, `db_snapshot.json` y
   `resumen_2026-12-09.md` (sin imágenes).

## Resultado medido (corregido)

| Métrica | Valor |
|---|---:|
| Pases exigibles | 1196 |
| PASS (estancia/avistamiento en ±2,5 s) | 267 |
| FAIL (sin registro) | 929 |
| Recall calculado | 22,3 % |
| NO_EVALUABLE / PENDIENTE | 0 / 0 |
| Cruces perdidos | 1 |
| Cruces marcados como espurios | 220 |

Por cámara destacan 15 (0 estancias), 16, 17 y 19. **No es una tasa de acierto
del clasificador**: ver limitaciones.

## Limitaciones de la medición

- El oráculo usa el **mismo** modelo de detección que el sistema; no es una
  fuente independiente.
- Solo analiza fotogramas con movimiento (muestreo ~3 fps): puede omitir caras
  lentas o quietas y también contar falsos positivos (OSD, carteles, pantallas).
- `PASS` significa "hay una estancia en la misma cámara y ventana", **no** que
  la identidad asignada sea correcta.
- `avistamientos` está vacía: la evidencia usada son `estancias`.
- Cobertura efectiva ≈ 07:50–10:38; fuera de esa franja no hay pases.

## Hallazgo decisivo: separabilidad insuficiente

Medición sobre los centroides de la galería de producción y las etiquetas del
usuario (35 fichas con centroide):

| Comparación | Coseno |
|---|---|
| Misma persona, fichas distintas | 0,06–0,31 (p50 ≈ 0,18) |
| Personas distintas | p95 0,175 · p99 0,291 · máx 0,322 |

Los rangos **se solapan**. Ningún umbral global separa duplicados de impostores
sin riesgo de fusión falsa: bajar el umbral resuelve duplicados a costa de
infiltraciones. Las parejas duplicadas quedan justo por encima del p99 impostor
(0,29–0,32), pero por debajo del 0,35 actual de consolidación.

## Cambios de código (este cambio)

- `tools/campania/segments.py::analyzed_coverage`: la cobertura solo cuenta
  segmentos con caché válida. Un segmento grabado y no analizado **no** es
  cobertura (antes se declaraba cubierto y ocultaba pases).
- `tools/campania/oracle.py::pases`: publica `segmentos` (grabados, analizados,
  pendientes, error) y calcula `coverage` con `analyzed_coverage`.
- `tools/campania/correlate.py`: el gate `recall_100` exige `no_evaluable == 0`
  además de `fail == 0` y `pendiente == 0`. Informe por cámara con `segmentos`.
- `motor/stream_inference_worker.py`:
  - el **nacimiento tardío** (`late_new_tentative`) pasa por
    `StreamCascade.birth_check` igual que el nacimiento normal, en el modo
    configurado (`shadow`/`active`), y se registra con `late=true`;
  - `det_score` de la publicación tardía ya no se escribe como 0,0;
  - la publicación tardía propaga el embedding de la representante.
- Tests: `test_campania_segments`, `test_campania_oracle`,
  `test_campania_correlate`, `test_stream_inference_worker` (nacimiento tardío
  por escalera + `det_score`).

## Consecuencias de diseño

1. **No bajar umbrales a ciegas.** El cuello no es el umbral, es la señal.
2. Prioridad a **más y mejor evidencia**: resolución/calidad de captura,
   acumulación de observaciones por pase, continuidad espaciotemporal y
   admisión controlada; no a un número mágico.
3. La separación medida sugiere evaluar un **modelo de reconocimiento mejor**
   (o preprocesado/alineado) sobre banco etiquetado antes de tocar el matcher.
4. La prueba de aceptación debe tener referencia **humana** independiente y
   medir por separado: detección, registro del pase, identidad correcta,
   duplicados, infiltraciones y falsas fusiones.

## Pendiente (no incluido aquí)

- Rediseño de la prueba de aceptación con revisión humana y rondas controladas.
- Consolidación basada en evidencia acumulada (no solo centroide).
- Estudio de captura por cámara (15 sin estancias; 14 con API no accesible).
- Revisión de los 220 cruces "espurios": el oráculo apenas reconstruye cruces.
