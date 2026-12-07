# 34 — Umbrales de la escala centroide y escalera previa al nacimiento

Estado: implementado 2026-12-07 (cascada en modo `shadow`)
Ámbito: `motor/core/config.py`, `motor/core/stream_cascade.py`,
`motor/stream_inference_worker.py`.

## Síntoma

Tras el reset del 2026-12-07 (specs 32-33) seguían naciendo duplicados de la
misma persona (Paco: fichas 2 y 3 nacidas con 11 s de diferencia en la cám. 19).

## Medición (benchmark sobre 229 fotos etiquetadas, producción `mail`)

Embeddings `buffalo_l` re-calculados por foto, norma >= 18,5.

| Par | Similitud coseno |
|---|---|
| Misma persona | media 0,38-0,40, p10 ≈ 0,25 |
| Personas distintas | media 0,00, p99 0,15 |
| AUC | 0,998 |

El modelo separa bien. El problema era el umbral: con `centroid_match=0,40` solo
el 40 % de los pares genuinos lo supera. Simulación del servicio (blend
0,5·centroide + 0,5·top-3, 600 consultas, 0 falsos en todas las filas):

| Galería | t=0,40 m=0,05 (antes) | t=0,32 m=0,08 (ahora) |
|---|---:|---:|
| 1 foto/persona | 60 % reconocidas (40 % nacen de nuevo) | 81 % |
| 3 fotos/persona | 84 % | 96 % |

Otras mediciones: ampliar el recorte ×2/×4 no mejora; promediar con el espejo
da +0,02 de media (no aplicado: duplica la inferencia con el servidor a carga
41/10 núcleos). La diferencia de inclinación influye poco (0,47 → 0,35 con más
de 35°) frente al efecto del umbral.

## Cambios

### A. Umbrales (escala centroide)
| Parámetro | Antes | Ahora |
|---|---:|---:|
| `centroid_match_threshold` | 0,40 | **0,32** |
| `centroid_secure_threshold` | 0,50 | **0,45** |
| `centroid_margin` | 0,05 | **0,08** |
| `identity_dup_group_cos` | 0,45 | **0,35** |
| `identity_candidate_cos` | 0,45 | **0,35** |
| `consolidate_min_cos` | 0,50 | **0,35** |

### B. Escalera previa al nacimiento (`StreamCascade.birth_check`)
Cuando el servicio va a crear una persona (`PROVISIONAL`, incluido el nacimiento
por candidatos) el worker evalúa los `stream_cascade_topk` (3) mejores
candidatos con score >= `centroid_new_low_floor` (0,20):

- Cada candidato pasa por `decide_situational` con umbrales de la escala
  centroide. Capas locales: torso y silueta (la silueta pasa a co-autoridad);
  atributos no deciden; VLM solo si `stream_vlm_inline`; **OpenAI nunca**.
- Banda baja: hacen falta `low_band_min_agreements` (2) acuerdos independientes
  y ningún veto fuerte.
- Se asigna solo si **exactamente un** candidato es `match`; con varios es
  ambiguo y se deja nacer.

Modos (`RF_STREAM_CASCADE_BIRTH`):
- `off`: sin efecto.
- `shadow` (default): calcula y registra `motor/stream_published/cascade_birth_<local>.jsonl`
  y contadores `birth_cascade.*` en `stream_status.json`; no cambia decisiones.
- `active`: revierte la provisional y asigna al candidato confirmado
  (`match_cascade_birth`).

## Limitaciones conocidas
- El nacimiento tardío por caducidad de sesión (`_drain_pending`) no pasa por la
  escalera (no hay frame en ese punto).
- El torso (color de ropa) no separó personas en el estudio del 4-dic (FPR
  38-76 %): por eso nunca decide solo y se mide primero en modo sombra.
- Las galerías de torso solo se llenan con `RF_STREAM_TORSO_ADMIT=1`.
- No se ha medido con más de ~9 personas: el margen 0,08 es la protección.

## Activación y seguimiento
1. Fase A (sombra, ~1 h): comparar `would_assign` con el resultado real de cada
   ficha y medir cuántas veces cada capa acierta/falla.
2. Fase B: `RF_STREAM_CASCADE_BIRTH=active` solo si no hay asignaciones erróneas.

Pruebas: `motor/tests/test_cascada_nacimiento.py` (12 casos).
