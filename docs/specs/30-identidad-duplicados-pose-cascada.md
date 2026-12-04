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

## Segunda iteración (2026-12-04, tras la primera captura)

### Hallazgo principal: las infiltraciones eran de INGESTA, no de reconocimiento

Re-embediendo los 281 crops publicados (204 con una sola cara): **19 (9,3 %)**
eran de otra persona. Con otra cara publicada en el mismo fotograma la tasa
subía al 22,7 % (5,6 % sin compañía). Las galerías de embeddings estaban
limpias (0 encodings ajenos), así que el clasificador asignaba bien y el fallo
estaba en dónde se colgaba la foto.

Causa: `clasificadorV2.php` buscaba la estancia **solo por cámara y ventana de
10 s**, sin `persona_id`. Con dos personas en la misma cámara, la foto de una
se colgaba de la estancia de la otra (y el borrado de duplicados podía eliminar
la correcta). Arreglado con `AND persona_id = ?` y test de regresión
(`motor/tests/test_infiltracion_ingesta.py`).

### Duplicados: caras diminutas y poses homogéneas

- El 42 % de las personas nacieron con una cara de ≤ 26 px de ancho y otro
  27 % de 27-36 px (cámaras 17/18/21). La guarda de match empieza a los 40 px,
  así que esas caras no podían hacer match pero sí crear identidad con 2
  observaciones (casos kenia 20 vs 6 con 0,49; nuevo 22 vs 3 con 0,47).
- Las galerías son casi homogéneas en pose (josue 60/60 `m45d`). La similitud
  del mismo individuo cae a 0,34 (p10 0,04) entre frontal y `m45d`.

### Cambios de esta iteración

- `identity_birth_min_side=40`: una cara menor no crea identidad sola; exige
  `identity_birth_min_obs_small=4` observaciones y `identity_birth_min_track_s=3`
  segundos de pista.
- `identity_small_face_match`: una cara pequeña con match **seguro** se asigna
  a la persona (antes se difería y el pase se perdía). El embedding no entra en
  galería (lo impide el tamaño), pero la foto sí llega a su álbum.
- `identity_score_mode=blend` (0,5·centroide + 0,5·max), `identity_centroid_w=0,5`:
  simulación sobre 297 encodings etiquetados → 95,9 % de acierto y **0 falsos
  match** (centroide 94,5 %; max 95,2 % con más falsos).
- `identity_pose_aware=False`: el filtro pose-consciente empeoraba el acierto
  (90 % vs 96 %) con galerías de una sola pose.
- `identity_dup_group_cos=0,45` (impostor entre individuos distintos: p95 0,19,
  máx 0,33).
- Ledger con `foto_id/bbox/pose/score/reason`: permite auditar foto↔decisión
  de forma exacta.
- `motor/audit/auditar_fotos_vs_persona.py`: mide infiltración global y por
  pose/verdict tras cada captura.
- Corregido un typo propio (`indirect_reasons_note` → `_indirect_reasons_note`)
  que lanzaba `AttributeError` en cada cara oblicua no segura (52 errores).
- `RF_VLM_ENABLED=1` en producción (Ollama `qwen2.5vl:3b`).

### Limitación conocida

El descriptor de torso apenas discrimina entre eventos (TPR 2,7 % con umbral
0,6): solo sirve para continuidad entre fotogramas casi consecutivos. El
escalón de torso de la escalera de perfiles rara vez confirma; el VLM es el
que aporta ahí.

## Tercera iteración (2026-12-04, captura de 20 min)

### Síntomas reportados
- Personas duplicadas: `9ZAt4j…`/`7lplHi…` (2 fragmentos) y
  `wblr0s…`/`codCx4…`/`S1Vqz6…` (3 fragmentos).
- 3 fotos de una persona **con gorra** infiltradas en el álbum de otra.

### Medición
- `7lplHi` tenía 47 encodings y `9ZAt4j` **0** (perfil). `S1Vqz6` también 0
  (perfil): eran **fantasmas de perfil** de alguien ya existente.
- `codCx4` y `wblr0s` eran fragmentos del mismo individuo, pero su centroide
  daba 0,05: la galería de `wblr0s` estaba **contaminada**.
- Las 3 fotos con gorra se asignaron a `wblr0s` con scores 0,446–0,526 en un
  único fotograma y **se admitieron en su galería**. A partir de ahí cada nueva
  foto de esa persona "confirmaba" el error con más fuerza (bucle de
  retroalimentación).
- El 35 % de los matches publicados estaban en la banda gris (<0,58).

### Causas y cambios
1. **Banda gris sin confirmación.** Un solo fotograma a 0,45–0,55 publicaba un
   match y lo admitía. Ahora `identity_gray_confirm` exige que la MISMA pista
   confirme el mismo candidato en `identity_gray_min_obs=2` observaciones.
2. **Admisión demasiado laxa.** `session_verified` saltaba también el margen
   frente a otras personas, y cualquier match (incluido gris) reinyectaba el
   embedding. Ahora:
   - el margen frente a otras personas **siempre** se exige (salvo match seguro);
   - solo se admite si la cara es frontal, `face_side ≥ identity_admit_min_side=45`
     y `score ≥ identity_admit_min_score=0,60`; las altas conservan su suelo.
3. **Fantasmas de perfil.** `profile_only` exige ahora 3 observaciones y 2 s de
   pista, y **no se crea si la cara de perfil ya tiene un candidato plausible**
   (`best ≥ new_low_floor`).
4. Ledger con `second`, `det_score` y `face_side` para auditar el siguiente
   episodio sin reconstruirlo.

### Efecto esperado
- Una cara oculta (gorra, perfil) puede publicarse una vez, pero **no contamina
  la galería**: deja de arrastrar al resto de sus fotos.
- Menos matches de un solo fotograma (los grises esperan confirmación).
- Sin identidades fantasma de perfil.

## Cuarta iteración (2026-12-04): no se pierde ninguna cara

### Diagnóstico que la motiva
- **Recall de pases 29 %**: 68 eventos con cara detectada, solo 20 publicaron.
  Replay de 24 pases perdidos: 10 `gray_pending` (la confirmación exigía 2
  observaciones de una pista que caduca a los 3 s), 7 `accumulating`, 3
  `small_face`, 1 `profile_known`.
- **Galerías congeladas**: 8 personas con 1 encoding y 3 con 0; la admisión
  pedía frontal + ≥45 px + score ≥0,60 y con cámaras cenitales solo el 39 % de
  las caras cumplía.
- **Galería imán**: persona 7 atrajo 21 fotos ajenas (scores 0,52-0,79); el
  término `max` del blend hace match con cualquier galería contaminada.
- **Herramientas inertes**: VLM nunca instanciado, `find_person_photos(limit=)`
  (el parámetro es `max_n`), OpenAI solo con galería vacía, escalera no usada en
  `profile_known`, torso no discrimina (FPR 38-76 %).

### Cambios
1. **Resolución tardía** (`identity_service`): una sesión que caduca o se cierra
   ya no se descarta. Se encola en `pending` y el worker la publica con el mejor
   recorte guardado: primero match por el **centroide de la sesión**, si no
   `late_new` (provisional de la pista) con sus 3 mejores encodings. El worker
   drena `pending` tras cada cara.
2. **Cada cara utilizable se publica**: la banda gris se publica si el margen
   frente al 2º es ≥ `identity_publish_margin=0,10`; si no, se resuelve al
   caducar. Se guardan hasta 3 recortes por sesión (`attach_crop`).
3. **Memoria corta por cámara** (`identity_cam_memory`): una cara coherente
   (≥0,58) con un match reciente de la misma cámara (≤90 s) hereda la persona,
   sobreviviendo a la caducidad de la pista.
4. **Pose cenital**: `identity_max_pitch` 30 → 45 (39 % → 53 % de caras
   frontales y ≥45 px).
5. **Admisión**: `identity_admit_min_score` 0,60 → 0,55; el margen frente a
   otras personas se sigue exigiendo siempre. Alta con los 3 mejores embeddings
   de la sesión (no 1).
6. **Anti-imán**: el término `max` del blend pasa a **media top-k** (k=3) y las
   galerías con coherencia < `identity_gallery_min_coherence=0,30` se excluyen
   del ranking (`motor/core/gallery_health.py`, con outliers y plan de división).
7. **Caras pequeñas**: umbral propio `RF_SMALL_FACE_SECURE_THRESHOLD=0,65` y
   `RF_SMALL_FACE_MARGIN=0,10` (estudio sobre 398 fotos: falso match 0,8-1,6 %
   frente al 4-7 % con 0,52).
8. **Consolidación**: el parecido combina max, media top-k y centroide (los
   fragmentos en poses distintas no superaban 0,13-0,30 con el max).
9. **Herramientas arregladas**: VLM/OpenAI instanciados en `StreamCascade`,
   `find_person_photos(max_n=1)`, escalera de perfil con `irreversible=True`,
   torso como capa de decisión apagado.
10. **Reset**: con `RF_STREAM_MODE=authority` el reset ya no reenciende los
    productores legacy antes que `rf-stream` (fallaba con rc=1).
11. **Herramientas nuevas**: `audit/banco.py` (etiquetas), `audit/metricas_ronda.py`
    (recall de pases, galerías, duplicados, infiltración), `audit/replay_pases.py`
    (replay rápido sobre clips), `audit/auditar_galerias.py` (salud + purga).

### Verificación
- `pytest motor/tests`: 1074 passed, 1 skipped.
- Tras desplegar: `metricas_ronda` debe dar recall de pases ≥95 %, encodings
  por persona p50 ≥5 y 0 galerías sospechosas.

### Limitación conocida
La división de galerías contaminadas en dos identidades con movimiento exacto de
fotos queda pendiente: `sources` aún no incluye el `foto_id`. De momento la
galería sospechosa se excluye del ranking y se pueden purgar outliers.

### VLM en el stream: medido y descartado (2026-12-04)

Con la máquina en producción (loadavg 21-26, 10 cores, 12 cámaras), `qwen2.5vl:3b`
en CPU **no responde ni en 5 minutos** (la llamada del cliente agota los 90 s de
timeout). Usarlo en el camino síncrono bloquearía las decisiones del worker.

- `RF_STREAM_VLM_INLINE=0` (default): la escalera **no** llama al VLM; el VLM
  queda para tareas OFFLINE (consolidación y auditoría), donde la latencia no
  importa.
- `RF_VLM_ENABLED=0` en producción para no consumir CPU en balde.
- La confirmación de perfiles en el stream se apoya en la **resolución tardía**
  (centroide de sesión) y en la memoria de cámara, no en el VLM.

### Reset: dos arreglos más (2026-12-04)

- `reset_all.sh` reportaba `rc=1` con todo correcto porque la última sentencia
  de `reset_datos.sh` era un `[[ DRY_RUN -eq 1 ]] && log ...` que devuelve 1.
  Ahora termina con `exit 0`.
- Con `RF_STREAM_MODE=authority` se dejan apagados los productores legacy
  (capturador, detector, conciliador, vinculador, alarmador, pipeline,
  panel-control, clasificador-serve). **`rf-clasificador` NO se apaga**: es el
  ingestor a BD (`clasificadorV2.php`) que crea personas/estancias/fotos a
  partir de los crops que publica rf-stream. Apagarlo dejaba el panel vacío.
