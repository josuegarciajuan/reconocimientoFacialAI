# 44 — Mejora del clasificador: nacimiento, fusión diferida y evidencia

**Fecha:** 2026-12-10 · **Base:** `main` tras `2426a97` · **Modo:** implementación

## Objetivo

Reducir duplicados de identidad manteniendo **0 infiltrados**, sin GPU y sin
supervisión humana. La identidad la decide la cara; torso y silueta nunca crean
personas. Criterio **Pareto**: ningún cambio puede empeorar infiltrados ni
duplicados.

## F0 — Harness reproducible

- `tools/eval_replay/replay.py` reproduce S0/S1/S1b/S2 sobre
  `rows_sim.pkl` (+ copia inmutable con SHA256 en `/tmp/opencode/rf-eval/`).
- Políticas: `face_only`, `production_actual`, `silhouette_forced`,
  `silhouette_off`, `birth_gate`, `deferred_merge`, `projection`.
- Tests: `motor/tests/test_replay_harness.py`.
- Línea base documentada en `tools/eval_replay/README.md`.

## F1 — Correcciones de seguridad

| Cambio | Dónde | Flag |
|---|---|---|
| La silueta **nunca confirma** (ni en banda baja ni en nacimiento) | `fusion.py`, `router.py`, `stream_cascade.py` | `RF_SILUETA_MODE=log|veto_merge|off` |
| Veto de silueta solo en fusión, nunca en identidad | `merge_queue.py` | `RF_SILUETA_VETO` |
| Fusión combinada **diferida** con TTL y guardas | `merge_queue.py`, `consolidar_nacidos.py` | `RF_COMBINED_MODE=deferred|auto|off` |
| Contra-dicción de caras buenas impide fusionar | `merge_queue.incompatibility` | `RF_COMBINED_FACE_MIN` |
| Nacimiento tardío recibe torso/silueta reales | `stream_inference_worker._birth_cascade_late` | — |
| La fusión deshace también la evidencia copiada | `consolidar_nacidos._merge_pair` + `undo_merge_entry` | — |
| Auditor de pureza y cuarentena de ranking | `gallery_health.py`, `tools/audit_purity.py` | `RF_PURITY_AUDIT`, `RF_PURITY_QUARANTINE`, `RF_PURITY_P5` |

## F2 — Birth gate 2.0 y banco de plantillas

- `motor/core/birth_gate.py`: puerta única invocada por **todas** las vías
  (`normal`, `late`, `candidate`, `profile_only`).
- Checks: calidad, pose/tamaño/tiempo, torso (solo apoyo), contradicción y
  silueta (nunca veta). Sin evidencia → `pending`; al tope → `tentative`.
- Auditoría `birth_gate_audit_<local>.jsonl` + contadores `birth_checked_*`,
  `birth_by_path`.
- Banco de plantillas `motor/core/template_bank.py`: puntúa galería ∪ evidencia
  (`RF_TEMPLATE_BANK=evidence|off`), read-only, filtros de calidad y tope
  `RF_TEMPLATE_BANK_MAX`.
- Nacimiento multi-pose: selección greedy frontal + diversidad de pose
  (`_diverse_candidates`).
- Guarda de misma frame en la sesión (un `session_key` → una identidad).
- Torso/silueta persistidos en el ledger (`EvidenceStore.add(..., torso, sil)`).

## F3 — Decisión calibrada

- `motor/core/calibration_pose.py`: modelo logístico por pose/calidad.
  `RF_POSE_CALIB=active` por defecto, pero **sin modelo entrenado no cambia
  ninguna decisión**: solo registra cuando existe `RF_POSE_CALIB_MODEL`.
- Fusión diferida persistente (`motor/merge_candidates/<local>.json`): un par
  debe confirmarse en DOS barridos (o expirar el TTL) antes de fusionar.
- Veto de silueta aplicado en la fusión (`RF_SILUETA_MODE=veto_merge`); nunca
  en nacimientos ni asignaciones.

## F4 — Representación (off por defecto, requieren modelo/datos)

- `motor/core/metric_projection.py` + `tools/metric_learn/train.py`:
  proyección lineal auto-supervisada (`RF_PROJECTION=off|shadow|active`). Sin
  modelo entrenado, `active` degrada al embedding crudo.
- `motor/core/symmetry.py`: simetría de perfil conectada a la CONSULTA del
  stream. Solo actúa con pose de perfil (`pi`/`pd`): `shadow` registra y
  `aux` mezcla `0,75·crudo + 0,25·simétrico`. Nunca escribe galería ni crea
  identidad. Default `off`.
- `tools/symmetry_eval.py` + `tools/symmetry_pairs_auto.py`: el segundo
  construye pares etiquetados desde la galería real (personas con ≥2 fotos como
  positivos, personas distintas como negativos) y ejecuta la evaluación
  (AUC crudo vs simétrico). Cuando el volumen lo permita hay que correrlo y
  pasar a `aux` solo si mejora.
- `motor/core/vlm_offline.py` + `tools/vlm_merge_pending.py`: VLM solo para la
  cola de fusiones (`RF_VLM_OFFLINE_MERGE=0`); la herramienta está lista, pero
  sin Ollama accesible no se ha medido y permanece apagada.

## Panel: comportamiento en modo real

`admin/pages/diagnostico` muestra un bloque **“Puerta de nacimiento (modo
real)”** con el resumen de `birth_gate_audit_<local>.jsonl`: total de
comprobaciones, decisiones (`allow`/`pending`/`tentative`/`deny`), vías
(`normal`/`late`/`candidate`/`profile_only`), y las últimas 12 altas con
cámara, motivo y persona. Es solo lectura.

## Flags nuevas

Ver la tabla del plan; todas se leen en `Config.from_env` con defaults seguros:
`RF_SILUETA_MODE=log`, `RF_COMBINED_MODE=deferred`, `RF_BIRTH_GATE=on`,
`RF_TEMPLATE_BANK=evidence`, `RF_POSE_CALIB=active` (inerte sin modelo),
`RF_PROJECTION=off`, `RF_SYMMETRY=off`, `RF_VLM_OFFLINE_MERGE=0`.

## Pruebas

```bash
pytest motor/tests -q
pytest motor/tests/test_replay_harness.py motor/tests/test_birth_gate.py \
       motor/tests/test_merge_deferred.py motor/tests/test_silueta_rol.py -q
```

## Despliegue y reset

El código se despliega con `bash deploy/deploy_all.sh`. El **reset de datos**
(F6) es destructivo y requiere backup verificado y confirmación explícita del
usuario; no se ejecuta automáticamente.

## Resultados medidos (2026-12-10)

### Modelos entrenados desde el snapshot etiquetado

- `deploy/models/pose_calib.json`: calibración por pose/calidad (10 cámaras,
  leave-one-camera-out **AUC 0.989**, ECE 0.228). A `RF_POSE_CALIB=active` y
  umbral 0.5 solo degrada a pendiente un match de banda gris; no crea ni asigna.
  Sobre el snapshot conserva el 99.2 % de los pares genuinos y descarta el 17 %
  de los impostores en banda gris.
- `deploy/models/projection.json`: PCA 512→64. AUC crudo 0.9985 vs proyectado
  0.9985: **no mejora**. Según el criterio del plan ("lo que no mejore, se
  apaga"), `RF_PROJECTION=off` por defecto. El modelo y el entrenador quedan
  disponibles para cuando haya datos que justifiquen activarla.

### Replay (snapshot inmutable)

| Política | cara | cascada | miss | duplicados | infiltrados | altas diferidas |
|---|---|---|---|---|---|---|
| S0 solo cara | 365 | 0 | 21 | 5 | 0 | 0 |
| producción | 365 | 1 | 20 | 5 | 0 | 0 |
| silueta forzada | 365 | 1 | 20 | 5 | 0 | 0 |
| birth gate | 365 | 1 | 20 | 5 | 0 | 16 |
| deferred merge | 365 | 1 | 20 | 5 | 0 | 0 |
| proyección | 365 | 1 | 20 | 5 | 0 | 0 |

El replay por filas no modela la resolución de pendientes: la política
`birth_gate` solo cuenta cuántas altas se diferirían (16) y deja el resto de
métricas igual que producción. No es una medida final de duplicados; para eso
hace falta la ventana de producción.

### Pureza y fusión combinada

- `tools/eval_merge.py` sobre el snapshot: **0 pares de etiquetas distintas**
  propuestos; 1 par intra-etiqueta (face 0,874 + torso 0,892).
- `tools/audit_purity.py`: 2 fichas marcadas (p5 0,034 y 0,174). Son
  candidatas a contaminación; quedan en cuarentena de ranking, sin borrar.

### Torso

Medido sobre el snapshot (similitud de histograma): misma persona p50 0,837;
distintas p95 0,810. Con `RF_COMBINED_TORSO_MIN=0.80`: recall 0,606 y FPR
0,067. Se mantiene 0,80 (conservador, solo apoyo) hasta nueva medición.

### Simetría y VLM

- Simetría: requiere imágenes por persona; tras el reset no hay galería con la
  que medir. Queda `off` (módulo y experimento disponibles).
- VLM offline: herramienta `tools/vlm_merge_pending.py` lista, pero sin
  proveedor Ollama accesible no se ha medido. `RF_VLM_OFFLINE_MERGE=0`.
