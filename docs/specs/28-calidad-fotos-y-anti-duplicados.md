# 28 — Calidad de fotos y anti-duplicados en el pipeline de stream

Estado: implementado 2026-12-03
Ámbito: `motor/stream_runner.py` (modo `authority`), `motor/core/identity_service.py`,
`motor/stream_inference_worker.py`, galería `face_enc_v2`.

## Síntoma

1. Muchas fotos del panel aparecen pixeladas y borrosas.
2. Identidades duplicadas (a veces triplicadas) de la misma persona y caras
   distintas mezcladas en un mismo registro.

## Medición en producción (2026-12-03, solo lectura)

| Métrica | Valor |
|---|---:|
| Fotos publicadas | 3620 |
| Lado mayor de la foto (p50 / p90 / max) | 56 / 80 / 192 px |
| Fotos con lado mayor < 96 px | 97 % |
| Personas en galería | 606 |
| Encodings en galería | 7596 |
| Pares de personas con coseno de centroide ≥ 0.55 | 262 |
| Pares ≥ 0.70 | 42 |
| Encodings por persona (p50 / p90 / max) | 1 / 11 / 500 |
| Servicio `rf-photo` (SR + GFPGAN) | **inactivo** |

## Causas raíz

### Fotos
- `stream_inference_worker` publica el recorte tight del bbox **sin padding, sin
  busto y sin super-resolución**; el pipeline de mejora (`photo_worker`, cola HQ)
  solo lo alimenta el clasificador clásico, que no está en marcha.
- El suelo de tamaño (`identity_min_face_side = 30` px) está por debajo del
  umbral en el que el embedding deja de ser fiable.
- `quality_rank()` elige la foto por nitidez y `det_score`, no por área: una cara
  de 30 px con bordes marcados gana a una de 90 px.

### Identidades
- `identity_service.decide()` decide sin `low_quality`, sin nitidez y sin pose;
  el motor clásico trataba como `low_quality` (nunca match) las caras < 96 px.
- `identity_session_cos = 0.42` < impostor medido (0.43) y la sesión se indexa
  por cámara, no por pista: todas las personas de una cámara comparten sesión.
- `store.add()` incondicional tras cada decisión: sin guarda de admisión, sin
  margen y sin deduplicado, hasta el tope de 500 encodings idénticos. El centroide
  de la persona queda dominado por la reinyección.
- Modo de scoring `max` con caras de 30-56 px: genuinos ~0.32-0.38 por debajo de
  `match_threshold = 0.48` → nunca hay match → identidad nueva (duplicado).

## Cambios

1. **Scoring por centroide en el stream** (`RF_IDENTITY_SCORE_MODE=centroid`,
   reversible a `max`). Umbrales `centroid_*` (match 0.40, secure 0.50).
2. **Guarda de baja información**: caras < `RF_IDENTITY_MATCH_MIN_SIDE` (40 px)
   no hacen match; solo acumulan sesión.
3. **Sesiones por pista** (IoU) y coherencia contra el centroide de la sesión con
   `RF_IDENTITY_SESSION_COS = 0.55`.
4. **Admisión a galería**: lado mínimo, nitidez, deduplicado cercano
   (`RF_IDENTITY_DUP_COSINE = 0.97`), margen contra el resto de personas y tope
   de `RF_IDENTITY_MAX_ENCODINGS = 60` por persona.
5. **Foto de display de busto** a resolución nativa (cabeza + hombros, encuadre
   `busto_face_fill`) en lugar del recorte tight.
6. **Herramienta de limpieza** `motor/unir_duplicados.py` (dry-run por defecto,
   guarda de coocurrencia, unión con `merge_undoable` y poda de encodings).

## Ejecución en producción (2026-12-03)

Desplegado `main` y reiniciado `rf-stream` (authority). La foto publicada pasa a
ser de busto: las primeras capturas nuevas miden 80×134 px donde antes había
41×54. `rf-photo` se activó (`enable --now`).

Limpieza de la galería con `unir_duplicados.py` (pipeline de stream parado
durante cada pasada, backups en `motor/backups/<ts>_unir_duplicados/`):

| | Antes | Después |
|---|---:|---:|
| Identidades en galería | 606 | 544 |
| Encodings | 7606 | 2906 |
| Pares con coseno de centroide ≥ 0.55 | 262 | ~100 |
| Pares ≥ 0.70 | 42 | 5 |
| Estancias huérfanas en BD | — | 0 |

Pasadas: 25 uniones (cos ≥ 0.55, margen 0.03), 15, 6, 4 hasta converger y 3 más
con cos ≥ 0.70 sin margen. Los pares que siguen por encima de 0.55 están
bloqueados por la guarda de margen (grupos ambiguos); reejecutar el dry-run
cuando haya más evidencia de coocurrencia (`decisions.jsonl`).

Nota: las fotos ya publicadas no se regeneran; solo las nuevas capturan el
encuadre de busto y la versión HQ de `rf-photo`.

## Pendiente / recomendado

- Activar `rf-photo` (SR + GFPGAN) cuando la máquina tenga holgura de CPU: es lo
  único que aumenta la resolución real de la foto. La foto de busto mejora el
  encuadre, no la nitidez.
- Revisar la resolución de captura de las cámaras (stream principal vs substream).
- Ejecutar `unir_duplicados.py` en dry-run antes de aplicar la limpieza.

## Reversibilidad

- Todos los cambios de comportamiento van por `RF_*` en `.env`.
- Las uniones usan `FaceStore.merge_undoable` (snapshot + journal en
  `motor/backups/`).
