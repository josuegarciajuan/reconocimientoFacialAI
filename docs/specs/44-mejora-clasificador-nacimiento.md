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

- `motor/core/calibration_pose.py`: modelo logístico por pose/calidad,
  `shadow` por defecto, registro en `pose_calib_shadow_<local>.jsonl`.
- Fusión diferida consolidada en el barrido periódico.
- Veto de silueta comparativo (`log` vs `veto_merge`).

## F4 — Representación (todo off/shadow por defecto)

- `motor/core/metric_projection.py` + `tools/metric_learn/train.py`:
  proyección lineal auto-supervisada (`RF_PROJECTION=off|shadow|active`).
- `motor/core/symmetry.py`: simetría de perfil (`RF_SYMMETRY=off`).
- `motor/core/vlm_offline.py`: VLM solo para la cola de fusiones
  (`RF_VLM_OFFLINE_MERGE=0`).

## Flags nuevas

Ver la tabla del plan; todas se leen en `Config.from_env` con defaults seguros:
`RF_SILUETA_MODE=log`, `RF_COMBINED_MODE=deferred`, `RF_BIRTH_GATE=on`,
`RF_TEMPLATE_BANK=evidence`, `RF_POSE_CALIB=shadow`, `RF_PROJECTION=off`,
`RF_SYMMETRY=off`, `RF_VLM_OFFLINE_MERGE=0`.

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
