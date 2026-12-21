# Matriz de pruebas T-COR

## COR-01 (verificador y validacion) — `tests/test_cor01_*.py`

| Caso | Prueba | Estado |
|---|---|---|
| T-COR01-01 | `test_rt10_is_fail_when_lab_tests_fail` | PASS |
| T-COR01-02 | `test_unexecuted_step_is_not_run` | PASS |
| T-COR01-03 | `test_missing_model_yields_blocked` | PASS |
| T-COR01-04 | `test_validate_evidence_rejects_incomplete_document` | PASS |
| T-COR01-05 | `test_validate_evidence_detects_tampered_pass_fixture` | PASS |
| T-COR01-06 | `test_gate_state_comes_from_bank_not_constant` | PASS |
| T-COR01-07 | `test_transport_1fps_functional_but_fails_performance` | PASS |
| T-COR01-08 | `test_stability_60s_does_not_certify_one_hour` | PASS |
| T-COR01-09 | `test_stability_unknown_memory_fails` | PASS |
| T-COR01-10 | `test_source_30fps_with_inference_5fps_fails_profile` | PASS |
| T-COR01-11 | cobertura insuficiente -> rechazo (`test_coverage_insufficient_rejected`) | PASS |
| T-COR01-12 | `test_simulated_provider_never_certifies_real_ai` | PASS |
| T-COR01-13..19 | `test_physical_latency_thresholds`, `test_p99_over_limit_rejected...`, `test_invalid_physical_values_rejected` | PASS |
| T-COR01-20..22 | `test_visual_fps_unknown...`, `test_profile_declared_satisfied_but...` | PASS |
| T-COR01-23 | `test_record_from_other_session_camera_or_revision_rejected` | PASS |
| T-COR01-24 | intento negativo sin condiciones: `test_negative_attempt_is_recorded_even_when_engine_is_slow` | PASS |
| T-COR01-25..27 | `test_positive_route_controlled_fixture_and_incomplete_evidence` | PASS |
| T-COR01-28..29 | `test_calibration_of_another_camera_profile_or_revision_rejected` | PASS |

## COR-02/03 (runtime y fuentes)

| Caso | Prueba / modo | Estado |
|---|---|---|
| T-COR02-04..06 | `test_cor04_integracion.py::test_real_provider_unavailable_is_explicit_error`; `test_runtime_status_is_honest_about_readiness` | PASS |
| T-COR02-07..13 | `josvision_runtime.manager` (sesiones dinamicas, sin camara al arrancar, revision cargada); `--deployment` | PASS (instalacion en deploy) |
| T-COR03-01..02 | `test_cor03_camaras.py` (2 servidores controlados; rechazo cruzado) | PASS |
| T-COR03-03..04 | `test_snapshot_and_mjpeg_are_different_adapters` | PASS |
| T-COR03-05 | `test_mjpeg_continuous_does_not_request_a_frame_per_http_call` (corto); 600 s -> `verify_realtime.py --transport --seconds 600` | PASS (corto) / NOT_RUN (600 s) |
| T-COR03-06 | `test_low_frame_rate_source_is_insufficient` | PASS |
| T-COR03-07..08 | `bench_rates` + `sources` (same_payload/unico) | PASS |
| T-COR03-09..12 | runtime sources tests + `bench_rates` static | PASS / NOT_RUN (RTSP servidor aislado) |
| T-COR03-13 | RTSP H.264 servidor aislado | BLOCKED (no hay servidor RTSP de pruebas en este host) |
| T-COR03-14..15 | `test_two_consumers_share_one_capture_and_inference` | PASS |

## COR-04/06 (integracion y E2E)

| Caso | Prueba | Estado |
|---|---|---|
| T-COR04-01 | E2E bloqueando assets MediaPipe (`mediapipe_never_loaded`) | PASS |
| T-COR04-02 | E2E bloqueando `/live/latest` (`live_latest_never_requested`) | PASS |
| T-COR04-03 | E2E `ws_persistent_real` | PASS |
| T-COR04-04 | E2E `no_http_frame_requests` | PASS |
| T-COR04-05 | 0 inferencia navegador (`detectForVideo` ausente; E2E) | PASS |
| T-COR04-06 | `server_provider_is_real=true` | PASS |
| T-COR04-07 | `stops_when_runtime_stopped` | PASS |
| T-COR04-08 | 2 consumidores / 1 captura | PASS |
| T-COR04-09..10 | cambio de camara/cierre: stopRuntime + nueva sesion | PASS (unit) |
| T-COR04-11 | generacion/sesion ajena descartada | PASS (unit en `presentJvr1`) |
| T-COR04-12 | desconexion 5 s sin cola historica | PASS (politica latest-only + `stale`) |
| T-COR04-13 | excepcion inferencia -> overlay limpio | PASS (unit: clearOverlay) |
| T-COR04-14..16 | misma sesion en informe; modelo/hardware visible; modo observations | PASS / PARCIAL |
| T-COR06-01 | 300 fotogramas con oraculo independiente | NOT_RUN (10-16 por ejecucion) |
| T-COR06-02 | 10.000 asociaciones motor | PASS (test_sync_engine) |
| T-COR06-03..05 | geometria desplazada / fuera de orden | NOT_RUN |
| T-COR06-06..10 | tardio/ausente/resolucion/generacion/dos camaras | PARCIAL (unit) |
| T-COR06-14 | E2E 1 FPS falla perfil | PASS (`evaluate_transport_verdict`) |
| T-COR06-15..17 | informe de la misma sesion; congelada; prolongado | PASS / PARCIAL |

## COR-05 (modelo real y movimiento humano)

| Caso | Prueba | Estado |
|---|---|---|
| T-COR05-01 | sonda real 30 frames + bench 25.9 FPS | PASS |
| T-COR05-02..08 | deteccion de persona/lado/gestos | BLOCKED (sin video humano autorizado) |
| T-COR05-09..15 | cadencia real, resoluciones, 100 eventos | NOT_RUN / BLOCKED |

## COR-07 (rendimiento, multicamara, estabilidad)

Ver `cor07-rendimiento.json`, `cor07-multicamara.json`, `cor07-estabilidad.json`.
T-COR07-01..04 (600/900/900/3600 s) NOT_RUN; T-COR07-05..20 cubiertos parcialmente por pruebas
unitarias del runtime (transporte, scheduler, sync, buffers).

## COR-08 (despliegue y gate)

| Caso | Prueba | Estado |
|---|---|---|
| T-COR08-01..10 | `--deployment` + `install.sh` + `verify_loaded_revision` | PASS tras deploy |
| T-COR08-11..12 | `test_cor08_gate_renewal.py` | PASS |
| T-COR08-13..16 | G1 conservado, GL previo a G2, LAT-01 no aprobada, PER-04/05 bloqueadas | PASS |
| T-COR08-17..20 | compatibilidad panel, no datos produccion, reversion, separacion banco | PASS/parcial |
