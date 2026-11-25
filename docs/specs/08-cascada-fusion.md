# Spec 08 — Cascada de fusión para eliminar personas duplicadas (F0-F7)

> Estado: **P01 ciclo 5 (2026-11-23)**. F00-F07 implementados y verificados
> offline; AR-009 (entorno aislado) regularizado. Quedan las comprobaciones live
> (Ollama/OpenAI/MySQL/cámaras), TAR/FAR sin dataset y AR-018 bloqueado por falta
> de operación declarada. Cada capa/fase tiene feature-flag en `Config`; la ruta
> de decisión nueva queda OFF por defecto. La producción que ya las usa debe
> mantener sus valores explícitos en `.env`. El supervisor de P01 decide el
> cierre de fase a partir de esta evidencia.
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
| F04 VLM local | **PASS** (offline) | `motor/core/vlm_local.py`, `motor/tests/test_vlm.py` | Cola acotada por `vlm_max_pending` con slots `FileLock`, mutex global, cache, timeout, memory guard y breaker. Live Ollama pendiente. |
| F05 OpenAI | **PASS** (offline) | `motor/core/llm_openai.py`, `motor/tests/test_llm_openai.py` | Reserva atómica del presupuesto con `FileLock` + escritura durable, cache, reintentos y opt-in externo. Live OpenAI pendiente. |
| F06 snapshot/journal/rollback | **PASS** (offline) | `motor/core/backup.py`, `motor/backfill_merge.py`, `motor/limpiar_catchall.py` | Manifest único `before_counts`, rollback por `local_id` real, restauración atómica e idempotente. Restauración MySQL real pendiente (sin BD en dev). |
| F07 PersonDetector/cuerpo | **PASS** (offline) | `motor/cruces.py::PersonDetector`, `motor/procesa_video.py`, `motor/clasificador.py::process_body_once` | MOG2 + crops `_nocara`, guarda multi-persona `cuerpo_sin_cara`, torso/VLM y docstring actualizado. Cámaras reales pendientes. |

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

### F04 — VLM local (Ollama)
- `VLMClient.compare()` mantiene **un único worker efectivo** mediante
  `FileLock(.vlm.lock)` y una **cola acotada** de `vlm_max_pending` slots
  (`FileLock(.vlm.pending.N)`). Si no hay slot libre, la capa devuelve
  `available=False` con `reason="vlm_cola_llena"` sin esperar.
- El slot se libera siempre en `finally`; el lock del SO se libera incluso si el
  proceso muere, así que no hay fugas ni crecimiento de memoria.
- Memory guard: `< vlm_ram_skip_gb` omite (`vlm_ram_skip`); `< vlm_ram_defer_gb`
  difiere (`vlm_ram_defer`). El breaker evita pagar timeouts repetidos.
- Timeout de red `vlm_timeout_s` (90 s por defecto), imágenes a 384 px, cache
  por hash y `num_ctx` forzado a >= 4096 también en el cliente.
- Un fallo/omisión/diferimiento NUNCA es evidencia negativa: `LayerScore` sale
  `available=False` con motivo y la decisión facial confirmada no se altera.
- Tests: cola llena, memoria diferida/omitida, timeout/error de proveedor,
  liberación de slot, mutex ocupado, recuperación tras fallo, cache, payload
  `num_ctx` y redimensionado 384.

### F05 — OpenAI
- La reserva de presupuesto es atómica entre procesos:
  `_reserve_budget()` toma `FileLock(budget.json.lock)`, lee el contador del día,
  comprueba el límite y escribe `used+1` con `tmp + fsync + replace`.
- El reinicio diario se resuelve por fecha; un JSON corrupto se degrada a 0 sin
  romper la capa.
- La reserva se hace UNA vez por comparación lógica, después de validar las
  imágenes y antes de la red: los reintentos no duplican consumo y nunca se
  supera `llm_daily_budget`.
- Cache por par antes de reservar; `RF_OPENAI_ENABLED` y
  `RF_EXTERNAL_PROVIDER_ALLOWED` deben estar ON (default OFF).
- Tests: concurrencia con hilos y **procesos separados** (fork), presupuesto
  agotado, fallo con reintentos, reinicio diario, JSON corrupto y cache.

### F06 — Snapshot, journal y rollback
- Contrato único de manifest: los scripts escriben `before_counts` con
  `personas`, `estancias` y `store_persons`; al leer se acepta el alias legado
  `antes` solo por compatibilidad.
- `validate_rollback_manifest()` aborta ANTES de tocar datos si faltan conteos
  o si el `local_id` del manifest no coincide con el argumento contractual.
- `restore_store_snapshot()` valida el pickle y escribe el store de forma
  atómica; repetir el rollback es idempotente. `load_store_snapshot()` permite
  validar el snapshot antes de restaurar la BD.
- `snapshot_db()` publica el dump con `tmp + fsync + replace`: una interrupción
  no deja un SQL truncado como si fuera válido.
- `backfill_merge` y `limpiar_catchall` reciben el `local_id` real del CLI y
  reconstruyen el path del store con ese valor (nunca `"1"` fijo).
- Tests: snapshot/lectura, rollback repetido, dos locales aislados, manifest
  nuevo/legado/inconsistente, snapshot corrupto, restauración interrumpida,
  verificación de conteos y `_rollback` real de ambos scripts con fixture
  temporal (incluido abortar por `local_id` ajeno).

### F07 — PersonDetector y cuerpos sin cara
- `PersonDetector` (MOG2) genera bboxes de personas; `guardar_cuerpo_sin_cara()`
  escribe `*_nocara.jpg` con dedup por IoU.
- `cuerpo_sin_cara()` concentra la guarda multi-persona: si el cuerpo solapa
  cualquier cara detectada, no se genera `_nocara` y el cuerpo no se atribuye a
  una identidad.
- `process_body_once()` usa torso + VLM/OpenAI con `decide_situational(
  has_face=False)`: `fuse()` exige `S >= gray_high` y confianza agregada >= 0.35.
  Sin evidencia suficiente va a revisión (o provisional solo si
  `provisional_backs=True`). Nunca crea persona por un cuerpo no identificable.
- `body_match_conf` queda documentado como LEGADO/no-op; no participa en la
  decisión actual.
- Tests: detección MOG2, nombres `_nocara`, dedup, dos personas en el mismo
  frame y exclusión de cuerpos que solapan una cara. Cámaras reales pendientes.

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
- Entorno: `motor/venv` reconstruido **aislado** con
  `python3 -m venv --clear motor/venv` (Python 3.10.12,
  `include-system-site-packages = false`) e instalación de
  `motor/requirements.txt` dentro del propio venv. No se modificó el Python del
  sistema ni se instalaron paquetes globales.
- Versiones principales: insightface 0.7.3, onnxruntime-openvino 1.16.0,
  opencv-python-headless 4.9.0.80, numpy 1.26.4, scipy 1.11.4,
  scikit-image 0.21.0, filelock 3.13.1, requests 2.31.0, pytest 7.4.4.
- `pip check`: **No broken requirements found**.
- Importaciones verificadas: `insightface`, `FaceAnalysis`, `cv2`, `numpy`,
  `scipy`, `skimage`, `onnxruntime`; providers disponibles:
  `OpenVINOExecutionProvider` y `CPUExecutionProvider`.
- `motor/venv/bin/python -m pytest motor/tests -q`: **833 passed, 1 skipped**.
- Foco F04: `test_vlm.py` + casos nuevos de cola/mutex/memoria/timeout/cache.
- Foco F05: `test_llm_openai.py` + concurrencia hilos/procesos, reinicio diario,
  fallo con reintentos y corrupción.
- Foco F06: `test_backup_f7.py` + rollback multi-local, manifest, snapshot
  corrupto, interrupción e idempotencia.
- Foco F07: PersonDetector, `_nocara`, dedup y guarda multi-persona.
- Flags OFF comprobadas en `Config()`: `cascade_enabled`, `torso_enabled`,
  `vlm_enabled`, `openai_enabled`, `external_provider_allowed`,
  `provisional_backs` y `calib_apply` = `False`.
- No se ejecutó `motor/eval/eval --pose-aware` (no hay dataset etiquetado en el
  worktree). No se inventan métricas TAR/FAR.

## Riesgos pendientes
- F00/F04: smoke live contra Ollama pendiente en el entorno que lo tenga activo.
- F01: el control de calidad del torso es geométrico; no hay métrica de
  desenfoque/visibilidad específica.
- F02: activar en producción el enriquecimiento de `uncertain` requiere vigilar
  la tasa de revisión y la coherencia de galerías.
- F03: el motor situacional y el contrato de fusión coexisten por decisión
  documentada; no volver a una media ponderada ciega sin revisar spec 12.
- F05: la prueba live de OpenAI y la facturación real quedan pendientes; el
  presupuesto está validado con mocks y procesos fork.
- F06: `mysql`/`mysqldump` reales no se ejecutaron (no hay BD en dev); el
  rollback de BD debe ensayarse en un entorno controlado con backup reciente.
  La restauración de BD + fichero no es una transacción única: si se interrumpe
  entre ambas, hay que repetir el rollback (idempotente).
- F06: el rollback restaura el estado COMPLETO pre-operación del local
  seleccionado; los cambios posteriores de ese mismo local se pierden por
  diseño (no así los de otros locales, que quedan aislados).
- F07: cámaras RTSP reales, cuerpos parcialmente ocluidos y multitud no se han
  validado; la re-identificación histórica general no forma parte del alcance.
- Venv: aislado y con las versiones pinneadas de `motor/requirements.txt`;
  `torch` sigue siendo opcional (SR/GFPGAN degradan sin él).

## Diferencias documentación↔código detectadas
- `docs/specs/08` afirmaba “implementado (F0-F7)” sin matriz; ahora refleja el
  estado real.
- `docs/specs/12` citaba priors `0.70/0.10/0.10`; corregido a `0.60/0.15/0.25`.
- `motor/clasificador.py` decía que `uncertain` “NO enriquece”; ahora documenta
  el enriquecimiento seguro condicionado.
- `process_body_once` cita `body_match_conf`, pero el código usa `fuse()` y
  `gray_high`; `body_match_conf` está marcado LEGADO/no-op en `Config` y en el
  docstring de F7.

## Dependencias para F04-F07
- F04: Ollama con `qwen2.5vl:3b`, `num_ctx>=4096`, RAM suficiente y smoke live.
- F05: clave real en `.env`, opt-in de privacidad y verificación de facturación.
- F06: MySQL/mysqldump accesibles y ensayo reversible con backup real.
- F07: cámaras reales, bandeja de revisión de cuerpos y decisión sobre
  `provisional_backs`.

## Verificación pendiente de operación
La integración en `main`, el push y el despliegue (AR-018) son un gate externo
del runner; este ciclo no ha hecho merge, push ni deploy. Las comprobaciones
live (Ollama, OpenAI, MySQL, cámaras) tampoco se han ejecutado desde el worktree.

## Cierre técnico P01 (ciclo 2)
- F00-F03 siguen pasando (suite completa y tests de invariantes anti-mezcla).
- F04-F07 tienen implementación offline verificada y flags OFF por defecto.
- No se declara P01 cerrada: el supervisor decide con esta evidencia y con los
  gates live externos.

## Auditoría final P01 (ciclos 3-4, 2026-11-23)

### Dictamen
**PARTIAL** — implementación, pruebas offline y aislamiento Python acreditados;
evaluación TAR/FAR, proveedores live, MySQL real y AR-018 no están acreditados.
No se declara producción ni cierre de despliegue.

### Clasificación independiente
| Área | Estado | Evidencia / motivo |
|---|---|---|
| Implementación F00-F07 | **PASS** | Código auditado; flags OFF por defecto; contratos F00-F07 presentes. |
| Tests unitarios/integración offline | **PASS** | Suite completa verde; guardas anti-mezcla y rollback con fixtures. |
| Entorno Python aislado | **PASS** | `motor/venv` Python 3.10.12, `include-system-site-packages = false`; requirements instalados, `pip check` limpio e imports críticos OK. |
| Evaluación TAR/FAR | **NOT_VERIFIED** | `motor/eval/data` no existe (0 imágenes); no se ejecuta una evaluación sin dataset. |
| Live Ollama/OpenAI/cámaras | **NOT_VERIFIED** | No se invocaron servicios externos ni RTSP. |
| Restauración real MySQL | **NOT_VERIFIED** | Sin MySQL/mysqldump ni datos reales; solo fixtures temporales. |
| AR-018 integración/despliegue | **BLOCKED_NO_VALID_TASK_CONTRACT** | No hay esquema normativo ni `.josuecode/tasks.json`; no existe operación declarada. |

### Evidencia de aislamiento Python
- `motor/venv/pyvenv.cfg`: `home = /usr/bin`, `version = 3.10.12`,
  `include-system-site-packages = false`.
- `sys.prefix` y `site.getsitepackages()` resuelven exclusivamente dentro de
  `motor/venv`; no se cargan paquetes de `/usr` ni de `/usr/local`.
- Instalado con `PIP_NO_CACHE_DIR=1` y `TMPDIR` dentro del worktree. Versiones
  pinneadas verificadas: insightface 0.7.3, onnxruntime-openvino 1.16.0,
  opencv-python-headless 4.9.0.80, numpy 1.26.4, scipy 1.11.4,
  scikit-image 0.21.0, filelock 3.13.1, requests 2.31.0, pytest 7.4.4.
- `pip check`: sin dependencias rotas. `FaceAnalysis` importa y
  `onnxruntime` expone CPU y OpenVINO CPU.
- `torch` no se instaló (opcional según requirements); SR/GFPGAN degradan sin él.
- **AR-009 = PASS** (entorno aislado con requirements del proyecto; sin paquetes
  globales). La ausencia de `torch` es una degradación prevista del contrato.

### Evidencia TAR/FAR
- `find motor/eval/data -type f` → 0 ficheros; no hay dataset etiquetado.
- No se ejecutó `motor.eval.eval`; no se inventan TAR/FAR ni umbrales.
- No existen definiciones AR-004/AR-037 en el worktree para comparar umbrales.

### Gate AR-018
- Commits pendientes de integración en `main` (esta rama):
  `8cb3cc8` (F00-F03), `dfa13be` (F04-F07), `64027c4` (auditoría/caché) y el
  commit de este ciclo si existe.
- Publicación exige, según `docs/specs/14` y `AGENTS.md`: merge en `main`, push a
  `origin/main`, `deploy_prod.sh` (pull --ff-only, gate de sintaxis, units/Apache/
  dependencias si cambian, reinicio de servicios afectados y verificación
  `active`).
- Multi-instancia: `deploy/ojos/deploy_all.sh` (laboral + ojos) o
  `deploy_prod.sh` + `deploy/ojos/deploy_ojos.sh`.
- Comprobaciones posteriores: servicios `active`, timers rearmados, panel
  laboral (`https://josue.ink/rf/`) y panel `ojos`
  (`https://josue.ink/ojos/`), logs sin errores de sintaxis/servicio.
- `.josuecode/tasks.json` **no existe**; no hay operaciones declaradas que el
  supervisor pueda invocar mediante `PROJECT_TASK`.
- **AR-018 = BLOCKED_NO_VALID_TASK_CONTRACT**: no hay esquema normativo del
  mecanismo `PROJECT_TASK` en el worktree, ni `.josuecode/tasks.json`. El
  procedimiento de despliegue está documentado (`deploy_prod.sh` /
  `deploy/ojos/deploy_all.sh`), pero falta una operación declarada válida. No se
  ejecutó nada externo.
- Inventario declarado: **ninguno**. Parámetros documentados del procedimiento:
  `--all`, `--no-restart`, `--dry-run`, `--host`, `--path`; credenciales solo
  desde `.env`.
- Riesgos del gate: interrupción temporal de servicios, reinicio selectivo,
  migraciones SQL nuevas, dependencias Python y separación estricta
  `mail`/`ojos`. No hay rollback automático de despliegue declarado; la vuelta
  atrás exigiría revertir en `main`, redeploy y, para datos, un procedimiento
  específico con backup verificado.

### Preparación AR-018 (no ejecutable)
- Contrato de tareas: **no encontrado**. No hay documentación ni validador de
  `.josuecode/tasks.json`, `operation_id`, `PROJECT_TASK` ni `verify_scripts`
  dentro del worktree; `.josuecode/` está gitignored y no existe.
- Propuesta técnica, **no ejecutable**: (1) verificar que `main` es ancestro de
  la rama y que los cuatro commits están presentes; (2) integrar con merge sin
  sobrescribir cambios ajenos y abortar ante conflicto; (3) ejecutar gate de
  sintaxis; (4) push a `origin/main`; (5) ejecutar `deploy/ojos/deploy_all.sh`
  (laboral + ojos) desde el checkout principal; (6) verificar commits
  desplegados, servicios `active`, timers y paneles; (7) abortar y documentar
  ante cualquier fallo. No se ha creado una tarea ficticia.
- Backup gate implementado en `deploy/backup_gate.py` y conectado a ambos
  scripts **solo cuando hay SQL pendiente**:
  - `deploy_prod.sh`: si `ADDED_SQL` no está vacío, antes del primer `mysql`.
  - `deploy_ojos.sh`: si hay ficheros de `sql/` no registrados en
    `applied_sql.txt`, antes del primer `mysql`.
  - El gate crea un dump completo con `mysqldump --single-transaction --quick
    --no-tablespaces --add-drop-table`, exige exit code 0, tamaño > 0 y marca
    `Dump completed`, calcula SHA-256, escribe `manifest.json` y
    `db_snapshot.sql.sha256`, y valida todo antes de publicar el directorio en
    `motor/backups/<UTC>_deploy_backup_<instancia>_<pid>`.
  - Mapeo estricto: `laboral` → `reconocimientofacial`; `ojos` →
    `reconocimientofacial_ojos`. Instancia/BD distintas abortan antes de
    ejecutar `mysqldump`.
  - La contraseña viaja por `MYSQL_PWD`, nunca por argv ni logs.
  - Ante dump vacío/incompleto, error de mysqldump, checksum inválido,
    manifiesto corrupto, interrupción o permisos insuficientes, el script
    termina con código 7 y **no ejecuta SQL**.
  - Un directorio temporal incompleto no se publica; no se borran backups
    anteriores.
  - Recuperación documentada: usar el dump y su SHA-256 del manifiesto. No hay
    restauración automática ni rollback destructivo.
  - Tests: `motor/tests/test_deploy_backup_gate.py` (16 casos) y contratos
    estáticos en `motor/tests/test_deploy_contract.py`.
- Correcciones de seguridad offline aplicadas en este ciclo:
  `deploy_prod.sh` usa `sshpass -e` (contraseña por entorno, no argv), valida
  `RF_INSTANCE=laboral`; `deploy_ojos.sh` valida `RF_INSTANCE/RF_SUPERSERVER_PROJECT=ojos`
  y no reinicia servicios si el commit no cambió. Tests estáticos en
  `motor/tests/test_deploy_contract.py`.

### Correcciones documentales de esta auditoría
- `AGENTS.md` y `docs/specs/14-flujo-despliegue-dev-prod.md` apuntaban a
  `deploy/deploy_all.sh`, que no existe; el script real es
  `deploy/ojos/deploy_all.sh`.
