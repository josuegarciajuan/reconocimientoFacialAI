# 43 — Duplicados: torso, evidencia combinada y pool de pendientes

Estado: implementado 2026-12-10
Ámbito: `motor/core/appearance.py`, `motor/core/stream_cascade.py`,
`motor/core/combined_evidence.py` (nuevo), `motor/core/identity_service.py`,
`motor/core/config.py`, `motor/consolidar_nacidos.py`,
`motor/stream_inference_worker.py`, `tools/eval_torso.py`, `tools/eval_merge.py`,
`tools/merge_cases.py`.

## Síntoma

Revisión del panel `rf` (producción `mail`): no había infiltradas, pero sí
duplicados de la misma persona con solo 1 observación cada ficha:

- Paco (1↔12), Xelo (14↔16), Kenia (29/35/37), Josue (33↔34), Medi (5/20/21)
  y "nuevo" (9/27/30, confirmado el mismo individuo).

## Medición (solo lectura, producción `mail`, 2026-12-10)

- Coseno de centroide de los duplicados reales: 0,14–0,27.
- Personas DISTINTAS del mismo lote llegan a 0,25 (38↔39) y 0,23 (27↔39).
  -> Bajar el umbral de cara fusionaría personas distintas: NO es la solución.
- Galerías de 1 encoding en 17 de 25 fichas: el centroide no aprende.
- La capa de torso estaba rota: `appearance_similarity` calculaba la rejilla como
  `1 - L1/2` sobre 48 dims; el término se iba a negativo y el clip lo dejaba en 0.
  Intra-persona mediana 0,0 (media 0,099); inter-persona 0,001. No discriminaba.
- La mayoría de las fichas sobrantes nacieron con cara de 30–66 px, pose extrema
  (pitch −55…−78 o +36…+59) y `late_new_tentative`.
- Josue 33 y 34 nacieron con 27 s de diferencia en cámaras distintas; ninguna
  tenía embedding de cara. El pool de candidatos era POR CÁMARA, así que nunca
  se comparaban.

## Cambios

### A. Torso (L1b)
- `appearance_similarity`: rejilla por **media** `|Δ|` (L1/48) en vez de L1/2.
  Descriptores guardados (144-d) sin cambios de formato.
- `stream_cascade._torso_provider` distingue `ropa_caducada` (TTL),
  `sin_similitud` y `torso_sin_senal`.
- Validación real tras el arreglo: intra mediana 0,728 vs inter 0,566
  (histograma 0,608 vs 0,371; rejilla 0,847 vs 0,753). Hay señal, pero se
  solapan (intra p10 0,595 / inter p90 0,698) -> señal DÉBIL, nunca decide sola.
- Los umbrales derivados (`stream_torso_confirm`, `stream_torso_min_conf`,
  `provisional_min_cos`) siguen sin recalibrar a ciegas: quedan documentados.

### B. Evidencia combinada en consolidación (spec de fusión automática)
- Cuarta fuente de grupos en `consolidar_nacidos.sweep_groups`:
  `merge_combined`.
- Un par se fusiona si NO coocurre (guarda dura) y suma >= `combined_min_signals`
  señales independientes: cara en banda débil, silueta, torso (histograma) o
  runner-up. **Ancla de cara obligatoria** (`combined_require_face`): silueta +
  torso solos fusionaban personas distintas reales (p4↔p45).
- Enlace completo (sin transitividad); destino `canonical_member`.
- Journal `op="merge_combined"` con las señales usadas; reversible
  (snapshot + `merge_undoable`).
- `tools/eval_merge.py`: evaluación offline de pureza/recall. Sobre el snapshot
  real: propone 1 fusión correcta (Medi) y **0 falsas** entre etiquetas
  distintas; el resto de pares no tenía segunda señal.

### C. Pool de pendientes cross-cámara (en caliente)
- `_candidates` pasa de `(local, cámara)` a **un pool por `local`**; se conserva
  `camera_id` por candidato.
- Al entrar una observación sin match: se compara con el pool del local. Otra
  cámara solo con evidencia combinada (`pending_pool_min_signals`).
- `_pool_fold_session`: una sesión abierta sin resolver en otra cámara se funde
  en la actual si hay evidencia -> un único nacimiento (caso Josue).
- Guarda NO topológica: dos cuerpos en el mismo fotograma de la misma cámara
  (misma `event_id`/`frame_idx` o Δt ≤ 0,05 s, bbox separados) nunca se unen.
- Persistencia v2 del pool; `load_candidates` migra v1 por cámara en memoria.

### D. Bucle de fusión `wDFwJz…`
`run_once` fusionaba sin llamar a `_merge_evidence`, así que el fantasma seguía
en el ledger y volvía cada ~70 s. Ahora todo pasa por `_merge_pair`, más un
guardián `_is_real_identity` y skip de `src` inexistente (sin log "FUSIONADA"
engañoso ni destino vacío).

### E. Fusión manual de casos conocidos
`tools/merge_cases.py` (dry-run por defecto, `--apply`) fusiona pares/grupos
explícitos por la vía oficial (`_merge_pair`, `op="merge_manual"`): snapshot,
BD (`IdentityDB.fusionar`, no borra), galería, evidencia y carpetas. La canónica
se elige sola (más encodings -> más evidencia -> más antigua).

## Flags nuevas

| Flag | Campo | Default |
|---|---|---|
| `RF_COMBINED_EVIDENCE` | `combined_evidence` | `True` |
| `RF_COMBINED_REQUIRE_FACE` | `combined_require_face` | `True` |
| `RF_COMBINED_FACE_BAND_MIN` | `combined_face_band_min` | `0.18` |
| `RF_COMBINED_SIL_MIN` | `combined_sil_min` | `0.90` |
| `RF_COMBINED_TORSO_MIN` | `combined_torso_min` | `0.72` |
| `RF_COMBINED_MIN_SIGNALS` | `combined_min_signals` | `2` |
| `RF_COMBINED_TORSO_FRESH_MIN` | `combined_torso_fresh_min` | `0.50` |
| `RF_PENDING_POOL_CROSS_CAMERA` | `pending_pool_cross_camera` | `True` |
| `RF_PENDING_POOL_MIN_SIGNALS` | `pending_pool_min_signals` | `2` |
| `RF_PENDING_POOL_SAME_FRAME_DT_S` | `pending_pool_same_frame_dt_s` | `0.05` |

Si `RF_COMBINED_EVIDENCE=OFF`, el pool cross-cámara queda OFF.

## Operación

- Limpieza puntual de duplicados ya existentes (punto E):
  `python tools/merge_cases.py --local 1 --group COD1 COD2 … --apply`
  (desde producción, cada grupo en una línea). Revisar antes el dry-run.
- Vigilar `pool_unified` (altas evitadas), `candidates_active` y los duplicados
  post-consolidación.
- Riesgo conocido: la silueta es la señal más frágil (el par distinto p25↔p45
  queda a 0,897, a 0,003 del umbral 0,90). Con más lotes, medir con
  `tools/eval_merge.py` y subir `RF_COMBINED_SIL_MIN` si hace falta margen.

## F. Enriquecimiento de galería al fusionar (2026-12-10, 2ª iteración)

Antes, fusionar dos fichas movía la galería y el ledger de evidencia, pero los
encodings que solo vivían en la evidencia **no** entraban en `face_enc_v2`: la
ficha superviviente no ganaba ni un rasgo facial (Josué 33/34 y Kenia 37
fusionaron con 0 encodings movidos) y el centroide no aprendía poses nuevas.

Ahora `_merge_pair` llama a `_enrich_gallery_from_evidence` **antes** de mover la
evidencia: cada embedding de la fuente se evalúa con las reglas de admisión del
stream y, si pasa, se añade a la galería del destino con su pose y procedencia.

- Admisión (paridad con `should_admit`, con lo que guarda la evidencia):
  lado mínimo (`identity_gallery_min_side`, o `identity_match_min_side` si el pase
  fue un match seguro), frontalidad (`|yaw|`/`|pitch|` dentro de los límites de
  match) y deduplicación (`identity_dup_cosine` contra lo guardado y lo aceptado).
- La nitidez no se reevalúa: la evidencia no guarda el Laplaciano. Diferencia
  consciente, documentada.
- Tope `identity_max_encodings`: la galería nunca supera ese tamaño por esta vía.
- El journal del backup anota `gallery_added`; el log dice
  `(+N a galería desde evidencia)`.

Herramienta: `tools/enrich_gallery.py` admite la evidencia de fichas ya fusionadas
antes de este cambio (`--cod`, `--group` o `--all`; dry-run salvo `--apply`).

## G. Incidente y corrección: silueta degenerada (2026-12-10)

Tras activar la evidencia combinada se detectaron dos fusiones automáticas
sospechosas (`43re52→cD0qtq`, cara 0,182; `FeSnbmX→f8klGgC`, cara 0,198), ambas
con `sil` ~0,91-0,97.

Medición: la silueta NO discrimina en producción. De 171 pares de personas
DISTINTAS, todos dan similitud >= 0,975 (mediana 0,997, máximo 1,0). Con
`combined_sil_min=0,90` la regla se reducía a "cara >= 0,18", que está en rango
de impostor (p90 0,16, máx 0,33) → riesgo de mezclar personas distintas.

Corrección:

- `RF_COMBINED_USE_SIL` (default **OFF**): la silueta deja de contar como señal
  en el barrido y en el pool hasta que exista un descriptor discriminativo
  validado (`tools/eval_merge.py`, pureza = 0). El descriptor de silueta actual
  se retira del cómputo, no el torso.
- `combined_face_band_min` 0,18 → **0,20** (por encima del impostor p90).
- `combined_torso_min` 0,72 → **0,80** (más conservador; el torso se solapa).
- Revertidas las dos fusiones falsas: se restauró la ficha origen desde el
  snapshot (galería; los encodings ajenos ya los había podado `OUTLIER_COSINE`),
  se devolvieron sus avistamientos en BD (`asignaciones_historial`) y sus filas
  de evidencia. `9` y `25` vuelven a `tentativa`.

Con los nuevos umbrales, `tools/eval_merge.py` sobre el snapshot real: **pureza
0** y recall 0 automático (solo hay señal de cara en los pares actuales). La
limpieza de duplicados existentes queda para `tools/merge_cases.py`; el
automatismo protege sobre todo a partir de ahora (pool cross-cámara en caliente).
