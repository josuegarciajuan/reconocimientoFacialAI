# Spec 08 — Cascada de fusión para eliminar personas duplicadas (F0-F7)

> Estado: **P01 auditado (2026-11-22)**. F0-F3 verificados y completados en este
> ciclo; F4-F7 auditados pero **no** implementados en este ciclo. Cada capa/fase
> tiene feature-flag en `Config`; la ruta de decisión nueva queda OFF por defecto.
> La producción que ya las usa debe mantener sus valores explícitos en `.env`.
>
> Nota documental: la supuesta contradicción “F0/F1 COMPLETED vs F00/F01 PENDING”
> no existe en este árbol. La única declaración previa era “implementado (F0-F7)”
> sin matriz de evidencia. Este documento la sustituye por la matriz verificada.

## Problema
Una persona vista en un ángulo distinto al de su galería (p.ej. primera vez de
PERFIL y luego FRONTAL) no se asocia por cara sola → PERSONA DUPLICADA.
Causas raíz: galería sin cobertura de pose, veredicto "uncertain" que asigna pero
NO enriquece la galería, un único umbral global para todo par de poses, y nula
explotación de torso/ropa/contexto.

## Arquitectura (decisión cerrada)
Cascada de capas con fusión ponderada y, desde el reenfoque A+B, un motor de
decisión situacional que usa **autoridad/veto** para la identidad. La fórmula de
fusión se conserva como contrato de reporte/desempate y para la rama sin cara
(F7), no como decisión ciega de identidad.

| Capa | Señal | (s, c) |
|---|---|---|
| L1a cara | ArcFace (existente) | s=coseno, c=nitidez+margen+nivel |
| L1b torso/ropa | histograma HSV+grilla | s=similitud, c=visibilidad×TTL |
| L1c zonas/ángulos | pose-consciente + silueta | s=score pose-aware, c=compatibilidad×silueta |
| L2 VLM local | Ollama qwen2.5vl:3b | s=probability_same, c=\|p−0.5\|·2 |
| L3 OpenAI | gpt-4o-mini | ídem (solo tras L2, en gris) |

### Contrato de fusión (F3)
```text
Prior cara  = 0.60
Prior torso = 0.15
Prior VLM   = 0.25

w_i = c_i * p_i

S = sum(w_i * s_i) / sum(w_i)
```
La señal no disponible (`available=False`, `c=0` o sin peso-prior) no participa
en numerador ni denominador: su peso se redistribuye solo. Si no queda ninguna
señal válida, `fuse()` devuelve `(0.0, 0.0)` explícitamente: no hay división por
cero ni identidad por defecto.

## Desviaciones documentadas frente al plan original
1. **Modelo VLM**: el registro de Ollama ya no ofrece `qwen2-vl:4b`; se usa
   `qwen2.5vl:3b` (Q4_K_M, ~2.9 GB, edge AI) con el MISMO prompt validado (§7).
2. **num_ctx 4096**: el encoder de visión genera ≥1024 tokens/imagen
   (`--image-min-tokens 1024`); 2 imágenes superan 2048 → num_ctx 4096 mínimo.
   `Config.from_env` fuerza 4096 como suelo (no se puede bajar por `.env`).
3. **Latencia real**: host compartido y saturado. Mitigación: redimensionado a
   384px, timeout 90s, mutex global, memory guard (<2 GiB diferir, <1 GiB omitir)
   → la capa DEGRADA en vez de bloquear.
4. **L1c sin re-embedding por defecto**: matching pose-consciente + silueta
   geométrica; el re-embedding de zonas queda disponible vía `zone_crops` para
   las capas VLM (contexto).
5. **Decisión situacional**: la media ponderada no decide identidad. La cara es
   autoridad y las capas superiores confirman/vetan (decisión previa documentada
   en `docs/specs/12-refinar-autoaprendizaje.md`). `fuse()` implementa el
   contrato y se usa en F7/reporte/calibración.

## Matriz de cumplimiento F00-F07 (auditoría P01)

| Fase | Estado | Evidencia principal | Lagunas / notas |
|---|---|---|---|
| F00 Ollama/config | **PASS** | `motor/core/config.py`, `motor/core/env.py`, `motor/scripts/smoke_llm.py`, `.env.example` | Smoke live no ejecutado (no hay Ollama en este entorno). Tests offline. |
| F01 torso/apariencia | **PASS** | `motor/procesa_video.py::torso_bbox`, `motor/core/appearance.py`, `motor/core/store.py`, `motor/clasificador.py::torso_score` | Control de calidad geométrico + descriptor cero = sin señal. Sin métrica de desenfoque/visibilidad dedicada. |
| F02 zones/uncertain | **PASS** | `motor/core/zones.py`, `motor/core/matching.py`, `motor/clasificador.py::puede_enriquecer_uncertain` | `zones_enabled` sigue ON por defecto (decisión de spec 12); OFF de cascada no cambia la ruta. |
| F03 fusión/calibración/feedback | **PASS** | `motor/core/fusion.py`, `calibration.py`, `feedback.py`, integración en `clasificador.py` | La decisión usa autoridad/veto; `fuse()` es contrato de reporte/desempate y F7. |
| F04 VLM local | **PARTIAL** | `motor/core/vlm_local.py`, `motor/tests/test_vlm.py` | Worker único/mutex/cache/timeout/memory guard/breaker existen y están testeados con HTTP mockeado. `vlm_max_pending` está definido pero no se usa (no hay cola acotada explícita). Sin prueba live. |
| F05 OpenAI | **PARTIAL** | `motor/core/llm_openai.py`, `motor/tests/test_llm_openai.py` | Presupuesto/cache/reintentos/opt-in externo existen. El contador de presupuesto no es atómico entre procesos (read-modify-write sin lock). Sin prueba live. |
| F06 snapshot/journal/rollback | **PARTIAL** | `motor/core/backup.py`, `motor/backfill_merge.py`, `motor/limpiar_catchall.py` | Snapshot+journal existen. Bugs concretos: ambos `--rollback` fijan `local_id="1"`; `verify_restore` busca `manifest["antes"]` pero los scripts escriben `before_counts`. No ejecutable en dev sin MySQL/mysqldump. |
| F07 PersonDetector/cuerpo | **PARTIAL** | `motor/cruces.py::PersonDetector`, `motor/procesa_video.py::guardar_cuerpo_sin_cara`, `motor/clasificador.py::process_body_once` | MOG2 + crops `_nocara` + torso/VLM existen. Docstring de `process_body_once` cita `body_match_conf`, pero la decisión real usa `fuse()` + `gray_high` + confianza. `provisional_backs` OFF. Sin re-identificación masiva de cuerpos históricos. |

## Detalle de la auditoría

### F00 — Ollama y configuración
- Variables: `RF_LLM_API_KEY`, `RF_LLM_MODEL`, `RF_LLM_DAILY_BUDGET`,
  `RF_VLM_BASE_URL`, `RF_VLM_MODEL`, `RF_VLM_NUM_CTX`, `RF_VLM_NUM_GPU`,
  `RF_VLM_TIMEOUT_S`, `RF_VLM_KEEP_ALIVE_S`, `RF_VLM_MAX_PENDING`,
  `RF_VLM_RAM_DEFER_GB`, `RF_VLM_RAM_SKIP_GB`, breaker y healthcheck.
- Modelo por defecto `qwen2.5vl:3b`; contexto mínimo 4096 aplicado.
- `motor/scripts/smoke_llm.py` existe y valida JSON; no se ejecutó contra Ollama.
- **Cambio P01**: `.env.example` deja `RF_CASCADE_ENABLED=0`,
  `RF_TORSO_ENABLED=0`, `RF_VLM_ENABLED=0`, `RF_OPENAI_ENABLED=0` y
  `RF_EXTERNAL_PROVIDER_ALLOWED=0`; se añaden flags `RF_ZONES_ENABLED`,
  `RF_FEEDBACK_ENABLED` y `RF_CALIBRATION_ENABLED`.
- Tests: defaults, override de `.env`, suelo 4096, ausencia de secretos y
  validación offline del smoke.

### F01 — Torso y apariencia
- `torso_bbox()` recorta bajo la barbilla con ancho/alto proporcionales a la
  cara; devuelve `None` si no hay torso viable (cara pegada al borde, caja
  degenerada).
- `appearance.py`: descriptor HSV 96-d + grilla 4×4 (48-d), similitud 0..1,
  frescura TTL y `layer_score()`.
- Persistencia `store.apariencia` (`appearance`: `desc/ts/src`) retrocompatible
  con personas V3/V4 que no la tenían.
- **Cambio P01**: un descriptor todo-cero (crop inválido) se trata como SIN
  señal (`available=False`), no como score 0; `torso_score()` lo reporta como
  `crop_cuerpo_invalido`. La ausencia de torso no impide el reconocimiento
  facial (la capa se omite de la fusión).

### F02 — Matching pose-consciente
- `zones.py`: clases de pose, `pose_compatible()`, `pose_confidence()`,
  silueta de 12 distancias (106 landmarks) con fallback de 6 distancias (5 kps),
  `silhouette_quality()` y `zone_crops()`.
- El clasificador puntúa por persona con `face_scores_per_person()` (max /
  centroid / blend) y matching pose-consciente cuando `zones_enabled`.
- **Cambio P01**: se restaura el enriquecimiento de galería en `uncertain`, pero
  solo bajo guardas puras y testeadas (`puede_enriquecer_uncertain`):
  cascada+zones ON, veredicto `uncertain` con top-1, `best_score >= match_threshold`,
  margen `best-second >= early_exit_min_margin`, capa cara disponible con
  confianza > 0, sub-clúster no `low_quality`. Después, `_store_add` aplica
  `admission_cosine` + `admission_margin` + pose-comparable por cada encoding.
- Invariantes respetadas:
  - `uncertain` NO se convierte en identidad confirmada: la foto sigue a
    revisión-only y no se crea persona nueva en el flujo por defecto.
  - no se enriquece con evidencia ambigua (2º candidato cerca) ni de baja
    calidad;
  - no se relajan `admission_cosine`, `cluster_confirm`, autoridad/veto;
  - dos personas en la escena no se mezclan (margen + admisión por cara).
- `RF_ZONES_ENABLED` ahora es configurable por `.env`; su default se mantiene
  ON para no cambiar el comportamiento documentado en spec 12.

### F03 — Fusión y cascada
- `fusion.py::fuse()` implementa exactamente el contrato; `_weights()` toma los
  priors de `Config`.
- **Cambio P01**: pesos-prior corregidos de `0.70/0.10/0.10` a
  `0.60/0.15/0.25` (contrato). `calibration.py` ya usaba `0.60/0.15/0.25` en
  tests; ahora coincide con `Config`.
- `decide_situational()` conserva: early-exit frontal, suelo de cara segura,
  veto de ≥2 capas baratas, margen robusto top-k, banda baja con ≥2 acuerdos
  independientes, `uncertain`/`review` ante ambigüedad y `new` solo si la cara
  queda por debajo del gate de identidad.
- `calibration.py` y `feedback.py` siguen activos por defecto (instrumentación,
  no decisión) y ahora se pueden desactivar por `.env`.
- La cascada (`cascade_enabled`) sigue OFF por defecto; sin ella el clasificador
  usa `match_group` como antes.

## Feature-flags y valor por defecto

| Flag | Default `Config` | Efecto |
|---|---|---|
| `cascade_enabled` (`RF_CASCADE_ENABLED`) | `False` | Activa el motor situacional en el clasificador. |
| `torso_enabled` (`RF_TORSO_ENABLED`) | `False` | Capa L1b torso/ropa. |
| `zones_enabled` (`RF_ZONES_ENABLED`) | `True` | Matching pose-consciente (F2, decidido en spec 12). |
| `silueta_enabled` (`RF_SILUETA_ENABLED`) | `True` | Calcula silueta (no decide si `silueta_confirm_enabled=False`). |
| `silueta_confirm_enabled` (`RF_SILUETA_CONFIRM`) | `False` | La silueta confirma/veta (deshabilitada por evidencia). |
| `vlm_enabled` (`RF_VLM_ENABLED`) | `False` | Capa L2 Ollama. |
| `openai_enabled` (`RF_OPENAI_ENABLED`) | `False` | Capa L3 OpenAI. |
| `external_provider_allowed` (`RF_EXTERNAL_PROVIDER_ALLOWED`) | `False` | Opt-in de privacidad para OpenAI. |
| `feedback_enabled` (`RF_FEEDBACK_ENABLED`) | `True` | Registra decisiones/labels (no decide). |
| `calibration_enabled` (`RF_CALIBRATION_ENABLED`) | `True` | Calibra por volumen de etiquetas (no decide). |
| `calib_apply` (`RF_CALIB_APPLY`) | `False` | Aplica pesos calibrados al arranque. |
| `provisional_backs` (`RF_PROVISIONAL_BACKS`) | `False` | Crea personas provisionales desde cuerpos sin cara (F7). |

## Verificación ejecutada en P01
- `python3 -m py_compile ...` sobre los ficheros modificados: OK.
- `python3 -m pytest motor/tests/test_cascada_f00_f03.py -q`: **20 passed**.
- Suite de áreas afectadas (fusion/appearance/zones/store/frenar/clasificación/
  captura/autoaprendizaje/vlm/openai/calibration/feedback): **157 passed**.
- Suite completa `motor/tests -q`: **780 passed, 1 skipped** (intérprete del
  sistema con las dependencias ya instaladas).
- **Bloqueo contractual**: `motor/venv/bin/python` no existe en este worktree.
  La ejecución con la ruta exigida por el proyecto queda **BLOCKED**; no se ha
  creado/modificado el Python del sistema ni se han instalado paquetes.
- No se ejecutó `motor/eval/eval --pose-aware` (no hay dataset etiquetado en el
  worktree). No se inventan métricas TAR/FAR.

## Riesgos pendientes
- F00: smoke live contra Ollama pendiente en el entorno que lo tenga activo.
- F01: el control de calidad del torso es geométrico; no hay métrica de
  desenfoque/visibilidad específica.
- F02: activar en producción el enriquecimiento de `uncertain` requiere vigilar
  la tasa de revisión y la coherencia de galerías (los tests cubren guardas,
  no distribución real).
- F03: el motor situacional y el contrato de fusión coexisten por decisión
  documentada; no se debe volver a una media ponderada ciega sin revisar spec 12.
- F04/F05: sin prueba live de proveedores; presupuesto OpenAI no atómico.
- F06: rollback con `local_id` hardcodeado y clave de manifest incorrecta.
- F07: docstring de `body_match_conf` obsoleto; re-identificación histórica de
  cuerpos no implementada.

## Diferencias documentación↔código detectadas
- `docs/specs/08` afirmaba “implementado (F0-F7)” sin matriz; ahora refleja el
  estado real.
- `docs/specs/12` citaba priors `0.70/0.10/0.10`; corregido a `0.60/0.15/0.25`.
- `motor/clasificador.py` decía que `uncertain` “NO enriquece”; ahora documenta
  el enriquecimiento seguro condicionado.
- `process_body_once` cita `body_match_conf`, pero el código usa `fuse()` y
  `gray_high`; `body_match_conf` está marcado obsoleto en `Config`.

## Dependencias para F04-F07
- F04: Ollama instalado con `qwen2.5vl:3b`, `num_ctx>=4096`, RAM suficiente y
  smoke live. Decidir si `vlm_max_pending` debe implementar cola real.
- F05: clave real en `.env`, opt-in de privacidad y validación de presupuesto
  concurrente.
- F06: MySQL/mysqldump accesibles, corregir `--rollback` y ejecutar un ensayo
  reversible en producción (nunca en dev).
- F07: bandeja de revisión de cuerpos, decisión sobre `provisional_backs` y
  validación de re-identificación con datos reales.

## Verificación pendiente de operación
La integración en `main` y el despliegue (AR-018) son un gate externo del
runner; este ciclo no ha hecho merge, push ni deploy.
