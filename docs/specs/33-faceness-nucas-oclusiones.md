# 33 — Puerta de "faceness": nucas, coronillas, oclusiones y OSD

Estado: implementado 2026-12-07
Ámbito: `motor/core/model.py`, `motor/core/identity_service.py`,
`motor/stream_inference_worker.py`, `motor/core/config.py`.

## Síntoma reportado

Tras el reset del 2026-12-07 (spec 32), en ~1 h de captura en `mail`:

| Persona real | Fichas creadas |
|---|---|
| Paco | 1 (buena, 79 fotos) + 6, 7, 8, 12 |
| Jakeline | 4 + 11 |
| Mezcla ("chapuza") | 3 — 30+ fotos de Paco, Jakeline, Juanra y otros |

## Revisión de las fotos (179 publicadas)

Patrón común de los duplicados y de la mezcla: **la cara no está**.

| Ficha | Qué muestran las fotos |
|---|---|
| 3 (mezcla) | nucas y coronillas (cam 21/16), cabeza de espaldas, Jakeline de perfil tapada por el poste (cam 17) |
| 6 | Paco desde atrás (oreja + patilla de las gafas, cam 21) |
| 7, 8 | Paco con el OSD de fecha (`2026-12-07`) cruzando la cara (cam 19) |
| 11 | Jakeline de perfil con el poste vertical delante (cam 17) |
| 12 | Paco cabeza muy agachada (coronilla) |
| 13 (ya consolidada) | nuca de un hombre calvo (cam 16) |

Extra: la ficha 2 es una cara en una **pantalla/TV** (cam 21) — no es una persona del local.

## Causa

El detector (RetinaFace) dispara sobre nucas y caras tapadas con `det_score`
0,55-0,60, por encima de `identity_min_det_score=0,55`. El embedding ArcFace
de esas regiones no contiene identidad, y **los embeddings vacíos se parecen
entre sí** (galería 3 ↔ 11: máx 0,47, centroide 0,40): superan
`identity_candidate_cos=0,45` y la consolidación (`merge_group`) y acaban en
una persona-imán que absorbe a cualquiera visto de espaldas.

La pose de InsightFace no sirve como filtro: en nucas da valores arbitrarios
(pitch −60…−80 con yaw pequeño), pero perfiles legítimos dan cifras parecidas.

## Medición (re-análisis de cada foto publicada, buffalo_l)

Norma del embedding **sin normalizar** (indicador clásico de calidad ArcFace):

| Grupo | Norma |
|---|---|
| Caras válidas (Paco frontal/oblicuo, Juanra, abogado, Jakeline 4, ficha 9…) | **19,1 – 28** |
| Paco de espaldas (cam 21) | 15,2 – 16,4 |
| Ficha 3 (mezcla) | 9,5 – 18,3 (mediana ≈ 14) |
| Ficha 6 (espaldas) | 13,8 – 18,1 |
| Fichas 7/8 (OSD) | 17,0 / 16,8 |
| Ficha 11 (poste) | 12,7 – 19,8 (13 de 17 < 18,5) |

## Cambio

- `Face.emb_norm`: `model._to_face` guarda la norma del embedding crudo.
- `Observation.emb_norm`: el worker del stream la propaga.
- `quality_reject` descarta con motivo `low_faceness` si
  `emb_norm < identity_min_emb_norm`. Al estar en la puerta de calidad cubre
  **todos** los caminos: match, sesiones, candidatos, nacimiento y admisión a
  galería.
- `emb_norm=None` (llamadores antiguos) o umbral 0 ⇒ sin efecto.
- Calibrable por cámara (`CALIB_CAMARA_TIPOS`/`RANGOS`, rango 0-30).

| Variable | Default | Efecto |
|---|---|---|
| `RF_IDENTITY_MIN_EMB_NORM` | 18,5 | Norma mínima del embedding; 0 desactiva |

## Fuera de alcance (pendiente)

- Zonas de exclusión por cámara: OSD de fecha (cam 19), poste (cam 17),
  pantalla/TV (cam 21). La norma ya filtra la mayoría; las zonas evitarían
  también los casos límite (poste con norma 19,7-19,8).
- Ficha 12 (cabeza agachada, norma ≈ 20): duplicado legítimo por pose extrema;
  lo resuelve la consolidación o la unión manual.
- Limpieza de las fichas ya creadas (3, 6, 7, 8, 11, 12, 2): operación de
  datos en producción, se hace aparte y con confirmación.

## Seguimiento

`stream_status.json` → `discard_reasons.low_faceness`. Si una cámara pierde
caras válidas, bajar el umbral solo para ella con la calibración por cámara.
