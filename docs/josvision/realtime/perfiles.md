# Perfiles de percepción (RT-08)

Definidos y evaluados en `packages/josvision-runtime/src/josvision_runtime/profiles.py`
(JSON equivalentes en `src/josvision_runtime/profiles/*.json`). Cada perfil lleva `id` y
`version`; los informes citan la versión exacta. Un perfil inválido se rechaza con
`ProfileError(codigo, mensaje)`; se pueden cargar desde JSON sin tocar el motor
(`load_profile_file`, `load_profile_dir`). Los umbrales no se rebajan nunca para «aprobar».

| Perfil | Versión | Entrada objetivo/mín | Percepción objetivo/mín | p95 / p99 | Edad máx / hueco máx | Certifica tiempo real |
|---|---|---|---|---|---|---|
| `GENERAL_REALTIME` | general-realtime/1 | 30 / 20 FPS | 30 / 20 FPS | 100 / 150 ms | 300 / 250 ms | sí |
| `FAST_GESTURES` | fast-gestures/1 | 60 / 30 | 60 / 30 | 80 / 120 ms | 150 / 120 ms | sí |
| `DANCE` | dance/1 | 60 / 30 | 30 / 20 | 80 / 120 ms | 150 / 120 ms | sí |
| `PERSON_TRACKING` | person-tracking/1 | 30 / 20 | 25 / 15 | 150 / 250 ms | 400 / 400 ms | sí |
| `OBJECT_INTERACTION` | object-interaction/1 | 30 / 25 | 30 / 25 | 100 / 150 ms | 300 / 200 ms | sí |
| `SPORT` | sport/1 | 60 / 30 | 60 / 30 | 80 / 120 ms | 150 / 120 ms | sí |
| `MOBILE_PERCEPTION` | mobile-perception/1 | 30 / 10 | 15 / 5 | 250 / 400 ms | 800 / 800 ms | **no** (no certifica seguridad) |
| `DIAGNOSTIC` | diagnostic/1 | 5 / 1 | 5 / 1 | sin límite | 5000 / 5000 ms | **no** |

Comunes: `min_quality` 0,5 (0,4 en PERSON_TRACKING; 0,3 en MOBILE; 0 en DIAGNOSTIC),
`required_capabilities=["body.pose2d"]`, `optional=["arms"]` donde aplica,
`drop_policy="latest_frame"`, `history{min_rate_hz, max_gap_ms, min_samples, max_age_ms}`,
`priority` (10…85), `degradation_policy` ordenada.

## Evaluación — `evaluate_profile(profile, metrics)`

Métricas de entrada: `input_fps, perception_fps, visual_fps, p95_ms, p99_ms, max_ms,
max_age_ms, max_gap_ms, quality, capabilities_present, identity_mismatches, expired_used,
coverage_state, source_timing_known`.

`ProfileVerdict`: `satisfied`, `reasons`, `deficits` (diferencia medida−objetivo),
`degraded`, `profile_id`, `profile_version`, `certifies_realtime`.

Reglas:
- Una métrica ausente (`None`) ⇒ `not_measured:<métrica>` y `satisfied=false`: lo que no
  se ha medido **no** se certifica.
- Déficit por debajo/encima del umbral ⇒ razón concreta (`input_fps_below_min`,
  `perception_fps_below_min`, `p95_ms_over_budget`, `max_gap_ms_exceeds`, …) y déficit
  numérico.
- Capacidad obligatoria ausente ⇒ `required_capability_missing:<cap>` ⇒ no satisfecho;
  opcional ausente ⇒ `degraded`, no falla.
- `identity_mismatches>0` ⇒ `frame_result_mismatch`; `expired_used>0` ⇒
  `expired_result_used`; cobertura ≠ OK ⇒ `coverage_not_ok:<estado>`.
- Perfil que certifica tiempo real y `source_timing_known=false` ⇒
  `source_timing_unknown` (el caso de MJPEG sin timestamps: mide FPS, pero no puede
  certificar latencia).
- Perfiles sin `certifies_realtime` (MOBILE, DIAGNOSTIC) añaden
  `profile_does_not_certify_realtime` en `degraded`.

## Casos de prueba (RT-08)

| Prueba | Resultado |
|---|---|
| T-RT08-01 5 FPS válido en DIAGNOSTIC y rechazado en DANCE | PASS (unit) |
| T-RT08-02 30 FPS con inferencia a 10 FPS incumple GENERAL | PASS (unit) |
| T-RT08-03 rápido con confianza insuficiente no es válido | PASS (unit) |
| T-RT08-04 cambio de perfil no mezcla resultados | PASS (config por cámara; resultados por `frame_id`) |
| T-RT08-05 configuración inválida → error descriptivo | PASS (`ProfileError` códigos) |
| T-RT08-06 perfiles desde JSON sin tocar el motor | PASS |
| T-RT08-07 perfiles compatibles reutilizan procesamiento | PASS (dedup `(proveedor, frame_id)`) |
| T-RT08-08 capacidad obligatoria ausente bloquea aptitud | PASS |
| T-RT08-09 capacidad opcional ausente degrada sin destruir | PASS |
| T-RT08-10 informes con versión exacta del perfil | PASS |

Perfil usado por LAT-01: `GENERAL_REALTIME` (general-realtime/1), replicado en
`bench.js` como `GENERAL_REALTIME_PROFILE` para que la UI aplique los mismos umbrales.

**Regla de cobertura de timing (LAT-01):** una calibración física válida (externa o
`screen_loopback_flash`) cubre `source_timing_unknown` (`timing_known=false`). En
`validate_lat01_attempt`, si el perfil declara no satisfecho **solo** por
`source_timing_unknown` / `not_measured:source_timing_known` y la calibración física es
válida, el intento puede ser elegible; cualquier razón no-timing del veredicto sigue
bloqueando (`profile_not_satisfied`).
