# 30 — Identidad del stream: duplicados, pose y cascada

Estado: implementado 2026-12-04
Ámbito: `motor/core/identity_service.py`, `motor/core/matching.py`,
`motor/core/quality.py`, `motor/core/stream_cascade.py`,
`motor/stream_inference_worker.py`, `motor/consolidar_nacidos.py`,
`motor/stream_runner.py`, `motor/core/config.py`.

## Síntoma

El clasificador del stream no unía a la misma persona: creaba visitantes
distintos con fotos casi idénticas (mismo ángulo y pose) y colaba caras de
otra persona en álbumes existentes.

## Medición (producción `mail`, solo lectura, 2026-12-04)

- Coseno de **centroide** entre personas del MISMO individuo: mediana 0,35,
  p90 0,51. Entre individuos DISTINTOS: mediana 0,05, p90 0,16, máximo 0,33.
- De 202 nacimientos, **115 (57 %)** tenían un candidato con coseno ≥ 0,40
  (match). Casi todos fallaron por **margen**: el 2º candidato era otra copia
  del mismo individuo (58: 0,46 vs 0,46; 187: 0,49 vs 0,49).
- 23 de 46 nacimientos etiquetados tenían como mejor candidato al mismo
  individuo.
- 24 de 45 personas etiquetadas tenían 1-2 encodings: con un solo vector el
  centroide no aprende.
- Las 5 fotos coladas revisadas eran **perfiles/oblicuas**; varias eran el
  ÚNICO encoding de su persona. `face_enc_v2` tenía 1106 poses `None` y 304
  vacías: el stream no propagaba la pose.
- `.env` tenía cascada/torso/VLM activos, pero el stream solo usaba la cara
  (0 de 210 personas con descriptor de torso; `llm_cache` vacío).

## Causas raíz

1. `uncertain` (sin margen) creaba una copia más en vez de reconocer que el 2º
   candidato era el mismo individuo.
2. La consolidación exigía margen ≥ 0,05 sobre el 2º; con 3+ copias nunca se
   cumplía y no reparaba nada.
3. Tres hilos comparten `InferenceWorker` y `AutonomousIdentityService` sin
   candado: dos frames de la misma persona creaban dos provisionales.
4. `_create_provisional` fijaba `session.person` antes de publicar; si el sink
   fallaba, la sesión reforzaba un código inexistente.
5. `should_admit` exigía coseno ≥ `admission_cosine` y margen externo a los
   refuerzos: la galería se congelaba en 1 encoding y el centroide no mejoraba.
6. El stream no propagaba la pose y no existía la escalera torso/VLM/OpenAI
   para perfiles.

## Cambios

### A. Lógica
- `identity_service.decide` + `matching.same_individual/dup_groups/
  canonical_member`: si top1 y top2 superan el umbral sin margen y sus
  centroides ≥ `identity_dup_group_cos`, se asigna al canónico (`dup_group`) y
  se encola la fusión. Flag `RF_IDENTITY_DUP_GROUP`.
- `consolidar_nacidos.choose_merge_candidate`: el margen solo se exige entre
  individuos distintos; con copias se fusiona al canónico. Nuevo
  `sweep_groups` (enlace completo + guarda de coocurrencia) y barrido periódico
  en `stream_runner._consolidate_loop`. Flags `RF_CONSOLIDATION_GROUPS`,
  `RF_CONSOLIDATION_SWEEP_S`.
- `stream_inference_worker`: `RLock` alrededor de pista→decisión→publicación→
  admisión; `revert_provisional` si el sink no aplica el alta.
- `should_admit(session_verified=True)` para refuerzos/matches verificados:
  salta `low_cos` y `no_margin`, sigue aplicando `small`/`blur`/`dup`/`capped`.

### B. Pose
- `quality.pose_label_from(yaw, pitch)`; el worker toma `face.pose`, rellena
  `Observation.pose/yaw/pitch` y el store guarda la etiqueta (antes `[None]`).
- `pose_class`: frontal (`|yaw| ≤ birth_max_yaw`, `|pitch| ≤ max_pitch`),
  oblicua, perfil. Una identidad de CARA necesita ≥1 observación frontal.
- Scoring pose-consciente en el servicio (`identity_pose_aware`).

### C. Cascada del stream
- `motor/core/stream_cascade.py`: proveedores de torso (apariencia de ropa,
  TTL), silueta, VLM local y OpenAI, con crops en memoria, delega en
  `fusion.decide_situational`.
- `StreamCascade.query_torso` en el worker; `add_appearance` en cada match
  frontal fiable → la galería de ropa aprende.
- Perfil: `DEFER/R_PROFILE_CASCADE` → escalera. Si confirma, se publica en esa
  persona y la pista queda fijada (`confirm_profile_session`); si no, la sesión
  puede nacer como `perfil_only` (sin encoding de cara) con
  `identity_profile_min_obs` observaciones coherentes.
- OpenAI solo como último escalón: irreversible + todas las capas locales,
  presupuesto `RF_OPENAI_EXTREME_DAILY`, `RF_OPENAI_EXTREME_ONLY`.

## Verificación

- `pytest motor/tests`: 1057 passed (incluye `test_identity_dup_group.py` y
  `test_stream_cascade.py`).
- `python -m motor.audit.replay_nacimientos --ruta . --local-id 1` (solo
  lectura) reaplica la política sobre los nacimientos históricos.
- Tras el reset: `provisional` < 15 %, personas con una sola foto < 20 %,
  pares de centroide ≥ 0,45 entre personas distintas ≈ 0, encodings/persona > 1.

## Reset asociado

`bash deploy/reset_all.sh --instance mail --yes --start` (solo `mail`), con
backup previo. Ver `docs/specs/24-reset-total.md`.
