# Matriz de pruebas y evidencia (RT-00 a RT-12)

Estados: `PASS` · `FAIL` · `BLOCKED` · `NOT_RUN` · `NOT_APPLICABLE`.
Niveles: `UNIT_TEST` · `SYNTHETIC_CLOCK` · `SYNTHETIC_VIDEO` · `REAL_CODEC` · `REAL_MODEL` ·
`BROWSER_E2E` · `LOCAL_NETWORK_SIMULATION` · `DEPLOYED_SERVICE` · `PHYSICAL_CAMERA` ·
`PHYSICAL_LATENCY`.

Un `PASS` en nivel sintético **no** equivale a `PASS` con cámara/modelo/latencia física.

## RT-00 — Línea base

| Prueba | Archivo / comando | Resultado | Nivel | Estado | Limitación |
|---|---|---|---|---|---|
| T-RT00-01 300 imágenes identificables | `tests/test_sources.py::test_synthetic_counts_all_frames_and_finishes_cleanly` | 300/300 contadas | SYNTHETIC_VIDEO | PASS | fuente sintética |
| T-RT00-02 5 FPS «convertidos» a 25 | `verify_realtime.py --bench` (`source_rates`) | 15→14,97; 5→5,0; no se cuentan duplicados | SYNTHETIC_VIDEO | PASS | — |
| T-RT00-03 retrasos conocidos 50–1000 ms | `--bench` (`delay_injection`) | 1000→1001,3; todos ±60 ms | SYNTHETIC_CLOCK | PASS | sin tramo físico |
| T-RT00-04 fuente ≈1,5 FPS insuficiente | `--bench` (rate 1,5) + `tests/test_inference_profiles.py` | medido 1,51; GENERAL no cumple | SYNTHETIC_VIDEO | PASS | — |
| T-RT00-05 estática legítima ≠ desconexión | `tests/test_sources.py::test_static_scene_is_not_confused_with_frozen_stream` | same_payload 12/12, stalled=false | UNIT_TEST | PASS | — |
| T-RT00-06 congelación vs escena inmóvil | ídem + `bench_rates.static` | stalled solo por ausencia de fotogramas | UNIT_TEST | PASS | — |
| T-RT00-07 espera long-poll vs transporte | `tests/test_live_latest_endpoint.py`; UI usa `X-Wait-Ms` | separados | LOCAL_NETWORK_SIMULATION | PASS | — |
| T-RT00-08 pipeline anterior vs nuevo | `--bench` (`compare_old_vs_new`) | ver benchmarks §2 | SYNTHETIC_VIDEO | PASS | host compartido |
| T-RT00-09 inferencia incluye ejecución real | `scheduler` mide alrededor de `provider.infer`; `MediaPipePoseProvider` síncrono | medido | REAL_MODEL | PASS (síncrono CPU) | GPU asíncrona no aplica |
| T-RT00-10 contadores se reconcilian | `tests/test_timing_diagnostics.py`; `_run_engine` reconciliación | `unexplained=0` | UNIT_TEST | PASS | — |

## RT-01 — Adaptadores

| Prueba | Archivo | Resultado | Nivel | Estado | Limitación |
|---|---|---|---|---|---|
| T-RT01-01 mismo id RF/Ojos aislado | `test_timing_diagnostics.py::test_identity_isolation_between_instances_with_same_camera_id`; `test_labui_pose` (`cameraKey`) | PASS | UNIT_TEST | PASS | — |
| T-RT01-02 MJPEG HTTP local con JPEG reales | `test_sources.py::test_mjpeg_http_real_jpegs_and_reconnect_generation` | PASS | REAL_CODEC (JPEG) | PASS | — |
| T-RT01-03 RTSP H.264 local | `test_sources.py::test_rtsp_ffmpeg_decodes_real_h264_through_same_path` | decodifica H.264 real por ffmpeg | REAL_CODEC | PASS (camino ffmpeg) · **BLOCKED** (servidor RTSP) | no hay servidor RTSP |
| T-RT01-03 H.265 | — | — | — | NOT_RUN | sin material H.265 validado por el entorno |
| T-RT01-04 resoluciones y aspecto | `test_file_video_real_h264_pts_and_resolutions`; rates 320×240/640×480 | 320×240 y 640×360 decodificados | REAL_CODEC | PASS | — |
| T-RT01-05 fallo en apertura | `test_mjpeg_connection_failure_and_sanitized_errors` | error saneado | UNIT_TEST | PASS | — |
| T-RT01-06 cámara deja de producir | `test_static_scene_is_not_confused_with_frozen_stream`; `test_engine_stalled_source…` | stalled + SOURCE_STALLED | UNIT_TEST | PASS | — |
| T-RT01-07 desconexión durante captura | `test_mjpeg_http_real_jpegs_and_reconnect_generation` | reconecta | REAL_CODEC | PASS | — |
| T-RT01-08 reconexión reinicia secuencia | ídem + `test_reconnect_sequence_restart_never_mixes_generations` | generación+1, seq 1 | UNIT_TEST | PASS | — |
| T-RT01-09 cambio de resolución | `test_resolution_change_during_run_is_reflected` | 64×48→128×96 | REAL_CODEC | PASS | — |
| T-RT01-10 parada repetida sin hilos | `test_stopping_leaves_no_source_threads` | 0 hilos `jv-src-*` | UNIT_TEST | PASS | — |
| T-RT01-11 errores sin credenciales | `test_errors_never_leak_credentials` + tests de reconexión | sin token/clave/query | UNIT_TEST | PASS | — |
| T-RT01-12 sin timestamp declara incertidumbre | `test_source_without_timestamps_declares_uncertainty` | origin/t_err None | UNIT_TEST | PASS | — |
| T-RT01-13 snapshot lento clasificado | `test_snapshot_source_is_classified_low_rate_and_handles_204` | `source_class=snapshot`, `low_rate_snapshot` | REAL_CODEC | PASS | — |
| T-RT01-14 adaptador nuevo sin tocar consumidores | `test_engine_accepts_new_adapter_without_changing_consumers` | PASS | UNIT_TEST | PASS | — |
| Webcam USB/UVC física | `test_usb_source_unavailable_is_explicit` | ausencia declarada | — | **BLOCKED** (hardware) | sin dispositivo |

## RT-02 — Captura continua

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT02-01 captura con inferencia 100 ms | `tests/test_sync_engine.py::test_engine_slow_inference…`; `test_scheduler.py` | captura sigue a 30 FPS | SYNTHETIC_VIDEO | PASS |
| T-RT02-02 consumidor que duerme 500 ms no encola | `tests/test_buffers.py::test_bounded_mailbox_latest_policy_does_not_grow` | qsize=3, replaced=97 | UNIT_TEST | PASS |
| T-RT02-03 pausa 2 s reanuda estado reciente | `tests/test_transport.py::test_slow_consumer_gets_latest_state_not_backlog` | recibe último, no 40 atrasados | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT02-04 memoria 10 min | `verify_realtime.py --stability --long` (900 s) | 60 s: +1,54 MB | SYNTHETIC_VIDEO | NOT_RUN (10 min) |
| T-RT02-05 pérdida de red 1/3/10 s | reconexión con backoff (tests reconexión) | reconecta | UNIT_TEST | PASS (simulado) |
| T-RT02-06 reconexión no mezcla generaciones | `test_engine_reconnect_does_not_mix_generations` | sin out_of_order_results | UNIT_TEST | PASS |
| T-RT02-07 3 consumidores comparten captura | `tests/test_transport.py::test_three_consumers…`; `--bench` H | captura única | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT02-08 cerrar un consumidor no detiene a otros | ídem | PASS | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT02-09 liberar al cerrar último consumidor | `test_repeated_open_close_leaves_no_leaked_sockets`; idle timeout | conexiones=0 | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT02-10 MJPEG directo sin reencode | `tests/test_sources.py` (payload = JPEG del servidor) | sin ffmpeg ni recode | REAL_CODEC | PASS |
| T-RT02-11 retraso acumulado con buffer 1 s | `--bench` delay 1000 ms | 1001,3 ms | SYNTHETIC_CLOCK | PASS |
| T-RT02-12 límites de cola bajo saturación | `tests/test_scheduler.py::test_saturation_declared_and_recovery_without_backlog` | pending ≤ cámaras | UNIT_TEST | PASS |

## RT-03 — Memoria temporal

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT03-01 100 000 observaciones acotadas | `test_buffers.py::test_observation_history_100k_observations_stay_bounded` | ≤1000 / ≤2 MB | UNIT_TEST | PASS |
| T-RT03-02 gestos 50–500 ms | `tests/test_arm_parity.py` (100 ms breve no confirma); `test_buffers.py` (cobertura) | PASS | UNIT_TEST | PASS |
| T-RT03-03 eliminar intermedios → cobertura insuficiente | `test_removing_intermediate_frames_declares_insufficient_coverage` | gap_exceeds_max | UNIT_TEST | PASS |
| T-RT03-04 velocidades con tiempos reales | `test_velocities_must_use_real_origin_times_not_frame_counts` | 30 vs 12 FPS misma velocidad | UNIT_TEST | PASS |
| T-RT03-05 fuera de orden no rejuvenece | `test_observation_history_out_of_order_does_not_rejuvenate` | PASS | UNIT_TEST | PASS |
| T-RT03-06 episodio confirmado no desaparece | `test_event_channel_overflow_is_explicit_and_deduplicated` | hueco explícito | UNIT_TEST | PASS |
| T-RT03-07 desbordar canal de eventos | ídem | dropped=3, recovery_required | UNIT_TEST | PASS |
| T-RT03-08 perder muñeca ≠ brazo bajado | `tests/test_arm_parity.py`; `check_bench_js.js` | signal_lost, no released | UNIT_TEST | PASS |
| T-RT03-09 historial de otra generación no se mezcla | `test_reconnect_sequence_restart_never_mixes_generations` | purge generation | UNIT_TEST | PASS |
| T-RT03-10 replay determinista | `packages/josvision/tests` (replay canónico) | PASS | UNIT_TEST | PASS |

## RT-04 — Inferencia autónoma

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT04-01 sin navegador | `test_engine_runs_autonomously_without_browser_or_consumers` | PASS | UNIT_TEST | PASS |
| T-RT04-02 cerrar UI y sigue percibiendo | ídem (motor sin consumidores) | PASS | UNIT_TEST | PASS |
| T-RT04-03 modelo real vs simulado separados | `tools/rt_real_model_probe.py`; `inference.info` | `is_real` explícito | REAL_MODEL | PASS |
| T-RT04-04 mapeo articulaciones/lados | `classify_scene`/`MEDIAPIPE_INDEX`; `test_lab01_pose_provider`; paridad JS | PASS | UNIT_TEST | PASS |
| T-RT04-05 ausencia de persona | `rt_real_model_probe --image output.jpg` → no_subject | PASS | REAL_MODEL | PASS |
| T-RT04-06 articulaciones no visibles | `test_scene_classification_rules` | visible=false, x=y=null | UNIT_TEST | PASS |
| T-RT04-07 inferencia fallida no inventa pose | `test_engine_inference_failure_does_not_invent_pose…`; `test_provider_failure…` | FAILED sin pose | UNIT_TEST | PASS |
| T-RT04-08 proveedor 10–500 ms | `test_provider_latency_sequence_is_measurable`; `test_engine_slow_inference…` | estable; declara incumplimiento | UNIT_TEST | PASS |
| T-RT04-09 una inferencia por fotograma | `test_scheduler.py::test_dedup_one_inference_per_frame…` | dedup=1 | UNIT_TEST | PASS |
| T-RT04-10 modelos incompatibles no se mezclan | `test_incompatible_providers_do_not_mix_results` | PASS | UNIT_TEST | PASS |
| T-RT04-11 métricas separadas | `--models`; `--bench` (`scenarios`) | carga/1ª/estable/p50/p95/max/RAM | REAL_MODEL | PASS (sin GPU) |
| T-RT04-12 modelo inexistente/corrupto | `test_onnx_provider_fails_explicitly_without_weights`; `test_failed_startup…` | error explícito | UNIT_TEST | PASS |
| T-RT04-13 replay sin proveedor | `packages/josvision/tests` (RunReplaySource) | PASS | UNIT_TEST | PASS |
| T-RT04-14 núcleo sin deps de inferencia | `test_core_imports_without_inference_dependencies` | PASS | UNIT_TEST | PASS |
| T-RT04-15 preparación sin deformar | `test_input_preparation_does_not_distort_geometry_across_resolutions`; rates 320/640 | PASS | UNIT_TEST | PASS |
| Modelo RTMPose real | — | — | — | **BLOCKED** (puerta 1) |

## RT-05 — Sincronización

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT05-01 10 000 fotogramas sin desfase | `test_ten_thousand_frames_with_zero_mismatches` | 10 000/10 000, mismatch 0 | UNIT_TEST | PASS |
| T-RT05-02 fuera de orden | `test_out_of_order_results_do_not_regress_state` | publica 100,102,105 | UNIT_TEST | PASS |
| T-RT05-03 resultado ausente no reutiliza anterior | `test_missing_result_never_reuses_previous_pose_as_current` | no_result/expired | UNIT_TEST | PASS |
| T-RT05-04 inferencia 1 s caduca | `test_delayed_inference_expires_and_is_not_published` | expired | UNIT_TEST | PASS |
| T-RT05-05 reconexión no mezcla | `test_reconnect_sequence_restart_never_mixes_generations` | stale_generation | UNIT_TEST | PASS |
| T-RT05-06 dos cámaras misma secuencia | `test_two_cameras_with_same_sequence_never_cross_associate` | mismatch=1 | UNIT_TEST | PASS |
| T-RT05-07 30 FPS vídeo / 3 FPS inferencia | `test_engine_slow_inference_reports_analyzed_fps_not_video_fps` | 3,3 FPS, perfil no cumple | SYNTHETIC_VIDEO | PASS |
| T-RT05-08 navegador imagen+esqueleto | `tools/rt_browser_e2e.py` (oráculo barras) | seq 7 = 7 = 7; sync ok | BROWSER_E2E | PASS |
| T-RT05-09 calidad insuficiente no válida | `test_low_quality_recent_result_is_not_valid` | low_quality | UNIT_TEST | PASS |
| T-RT05-10 memoria acotada sin resultados | `test_association_memory_bounded_when_results_never_arrive` | pending ≤16 | UNIT_TEST | PASS |

## RT-06 — Transporte

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT06-01 sesión persistente 10 min | `verify_realtime.py --transport --long` | 10 s ejecutado | LOCAL_NETWORK_SIMULATION | NOT_RUN (600 s) |
| T-RT06-02 anterior vs nuevo | `--bench` compare | ver benchmarks §2 | SYNTHETIC_VIDEO | PASS |
| T-RT06-03 latencias 10–250 ms | no hay emulador de red; offsets de reloj cubiertos en unit | — | — | NOT_RUN |
| T-RT06-04 ancho de banda y cola | `test_slow_consumer…` | pending 1, sin cola | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-05 consumidor deja de leer 5 s (escala 0,5 s) | `test_slow_consumer_gets_latest_state_not_backlog` | último estado | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-06 tres consumidores, uno lento | `test_three_consumers_one_slow_do_not_affect_healthy` | sanos ≥20 msgs | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-07 ciclos abrir/cerrar | `test_repeated_open_close_leaves_no_leaked_sockets` | conexiones=0 | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-08 rutas proxy RF/Ojos | `test_auth_rejection_and_channel_isolation`; `test_labui_pose` (prefijos) | aisladas | UNIT_TEST | PASS |
| T-RT06-09 rechazo sin autorización | `test_auth_rejection…` (403) | PASS | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-10 expiración de autorización | `test_token_expiry_during_session…` (4001) | PASS | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-11 solo observaciones sin imagen | `test_observations_only_consumer_receives_no_video` | PASS | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT06-12 diagnóstico no cambia la tasa | `test_diagnostics_consumer_does_not_change_publish_rate` | 20/20 | LOCAL_NETWORK_SIMULATION | PASS |

## RT-07 — Multicámara

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT07-01/02/03 1/2/3 cámaras y consumidores | `test_scheduler.py`; `--bench` multicamera | PASS | SYNTHETIC_VIDEO | PASS |
| T-RT07-04/05 5 y 10 cámaras | `--bench` (5 cámaras) | 5×≈28,7 FPS | SYNTHETIC_VIDEO | PASS (5) · NOT_RUN (10) |
| T-RT07-06 5/25/60 FPS | `test_fairness_cameras_at_5_25_and_60_fps` | equidad | UNIT_TEST | PASS |
| T-RT07-07 cámara que se desconecta | `test_failing_camera_does_not_stop_others` | no detiene al resto | UNIT_TEST | PASS |
| T-RT07-08 proveedor que falla en una cámara | ídem | `failed>=1`, resto OK | UNIT_TEST | PASS |
| T-RT07-09 no repetir inferencia | `test_dedup_one_inference_per_frame…` | PASS | UNIT_TEST | PASS |
| T-RT07-10 saturación >100 % | `test_saturation_declared_and_recovery_without_backlog` | saturation=True; declara | UNIT_TEST | PASS |
| T-RT07-11 retirar carga sin backlog histórico | ídem | ≤3 tras retirar | UNIT_TEST | PASS |
| T-RT07-12 separación RF/Ojos | `test_identity_isolation…`; `test_two_cameras_same_sequence` | PASS | UNIT_TEST | PASS |
| T-RT07-13 tabla de capacidad | `--bench` multicamera | con proveedor simulado | SYNTHETIC_VIDEO | PASS (simulado) · BLOCKED (modelo real) |

## RT-08 — Perfiles

Ver [perfiles.md](perfiles.md#casos-de-prueba-rt-08): T-RT08-01…10 `PASS` (`UNIT_TEST`),
salvo que un perfil no se certifica con reloj desconocido (por diseño).

## RT-09 — Latencia

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT09-01 percentiles conocidos | `test_summarize_percentiles_and_invalid_samples` | p50/p95/p99 | UNIT_TEST | PASS |
| T-RT09-02 vacías/inválidas/negativas/no finitas | ídem | ignoradas y contadas | UNIT_TEST | PASS |
| T-RT09-03 desfase 5 s | `test_offset_track_constant_offset_and_drift_and_restart` | ±10 ms | SYNTHETIC_CLOCK | PASS |
| T-RT09-04 deriva | ídem | drift_ppm >500 detectado | SYNTHETIC_CLOCK | PASS |
| T-RT09-05 reinicio de reloj fuente | ídem | restarts=1 | SYNTHETIC_CLOCK | PASS |
| T-RT09-06 incertidumbre > presupuesto | `diagnose(CLOCK_UNCERTAINTY)`; `OffsetTrack` | declara | UNIT_TEST | PASS |
| T-RT09-07 fuente sin timestamps | `test_source_without_timestamps…` | sin latencia física | UNIT_TEST | PASS |
| T-RT09-08 retardo constante 1000 ms | `test_constant_high_latency…` | p95 alto, trend 0 | SYNTHETIC_CLOCK | PASS |
| T-RT09-09 retardo creciente 20→500 ms | ídem | trend>5 | SYNTHETIC_CLOCK | PASS |
| T-RT09-10 pico vs acumulación | ídem | distinguidos | SYNTHETIC_CLOCK | PASS |
| T-RT09-11 latencia antes del servidor | `--bench` delay_injection | detectada | SYNTHETIC_CLOCK | PASS |
| T-RT09-12 recepción HTTP incluye cuerpo | `MjpegHttpSource` lee cuerpo completo; `read1` | PASS | REAL_CODEC | PASS |
| T-RT09-13 presentación no es instante pre-inferencia | UI: `presentedTimes` tras dibujar; `bench.lastReport` | PASS | BROWSER_E2E | PASS |
| T-RT09-14 100 eventos físicos sintéticos | `test_calibration_recovers_100_known_events` | p50 105–135 ms | SYNTHETIC_CLOCK | PASS |
| T-RT09-15 eventos perdidos declarados | `test_calibration_declares_lost_events…` | lost_ids, loss_rate | SYNTHETIC_CLOCK | PASS |
| Calibración física real | — | — | — | **BLOCKED** (requiere persona + cámara externa) |

## RT-10 — LAT-01

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT10-01 43 tarjetas | `test_catalog_inventory_and_gate_order`, `test_realtime_lat01` | 43 | UNIT_TEST | PASS |
| T-RT10-02 GL entre G1 y G2 | ídem | `[G0,G1,GL,G2…]` | UNIT_TEST | PASS |
| T-RT10-03 GL solo LAT-01 | ídem | 1 tarjeta | UNIT_TEST | PASS |
| T-RT10-04 PER-04/05 bloqueadas | `test_gl_blocks_g2…` | CARD_BLOCKED | UNIT_TEST | PASS |
| T-RT10-05 G1 en historial | ídem | approved G1 presentes | UNIT_TEST | PASS |
| T-RT10-06 rechazo de LAT-01 sintético | `test_server_rejects_synthetic_evidence_for_lat01` | EVIDENCE_SYNTHETIC / session_synthetic | UNIT_TEST | PASS |
| T-RT10-07 rechazo sin métricas | `test_server_rejects_lat01_without_sufficient_metrics` | evidence_insufficient | UNIT_TEST | PASS |
| T-RT10-08 otra tarjeta/sesión/revisión | `test_server_rejects_evidence_from_other_session_revision_or_camera` | códigos | UNIT_TEST | PASS |
| T-RT10-09 UI cámara lenta 1,5 FPS | `--bench` rate 1,5; `diagnoseClient` | SOURCE_FPS_TOO_LOW | SYNTHETIC_VIDEO | PASS |
| T-RT10-10 30 FPS vs 5 FPS inferencia | `latencyVerdict`/`diagnoseClient` (node checks) | PERFIL INCUMPLIDO | UNIT_TEST | PASS |
| T-RT10-11 congelación no reutiliza esqueleto | `test_engine_stalled_source_is_reported…` | expired | UNIT_TEST | PASS |
| T-RT10-12 detener/reiniciar repetido | `stopBench`/tests; E2E | PASS | BROWSER_E2E | PASS |
| T-RT10-13 cambiar cámara no mezcla | `stopBench` resetea estado/secuencia; `pumpLatest` gen | PASS | UNIT_TEST | PASS |
| T-RT10-14 cerrar tarjeta libera consumidor | `stopBench` aborta y cierra sesión runtime | PASS | BROWSER_E2E | PASS |
| T-RT10-15 E2E navegador | `tools/rt_browser_e2e.py` | PASS | BROWSER_E2E | PASS |
| T-RT10-16 exportación sin imágenes/credenciales | E2E + `exportLat01Report` | PASS | BROWSER_E2E | PASS |
| T-RT10-17 resultado negativo registrable | `test_negative_attempt_is_recorded…` | PASS | UNIT_TEST | PASS |
| T-RT10-18 no mostrar «apto» con reloj parcial o simulado | E2E + `test_simulated_provider_and_unknown_timing…` | «Midiendo»/no realtime | BROWSER_E2E | PASS |
| T-RT10-19 tarjeta posterior bloqueada conserve historial | `test_gl_blocks_g2…` | PASS | UNIT_TEST | PASS |

## RT-11 — Regresión / estabilidad

| Prueba | Comando | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT11-01..03 15 min (sintético / sin navegador / 3 consumidores) | `--stability --long` | 60 s ejecutados | SYNTHETIC_VIDEO | NOT_RUN (15 min) |
| T-RT11-04 1 hora | `--stability --seconds 3600`, `--transport --long` | — | — | NOT_RUN |
| T-RT11-05 100 ciclos abrir/cerrar | `test_transport.py` (20 ciclos) | PASS | LOCAL_NETWORK_SIMULATION | PASS (20) |
| T-RT11-06 20 reconexiones de fuente | tests reconexión; backoff | PASS | UNIT_TEST | PASS |
| T-RT11-07 saturación y recuperación | `test_saturation_declared_and_recovery_without_backlog` | PASS | UNIT_TEST | PASS |
| T-RT11-08 memoria tras calentamiento | `--stability` | +1,54 MB / 60 s | SYNTHETIC_VIDEO | PASS |
| T-RT11-09 procesos/hilos/sockets | `test_stopping_leaves_no_source_threads`, `test_repeated_open_close…` | 0 huérfanos | UNIT_TEST | PASS |
| T-RT11-10 sin degradación entre tramos | `--stability` samples | estable | SYNTHETIC_VIDEO | PASS (60 s) |
| T-RT11-11 p95 sin excluir lentos/expirados | `summarize` cuenta ignorados; informes separados | PASS | UNIT_TEST | PASS |
| T-RT11-12 antes/después en banco idéntico | `--bench` compare | ver §2 | SYNTHETIC_VIDEO | PASS |
| Regresiones núcleo/lab/estáticas | `--quick` / `--full` | 49 + 178 + 95 + 72 + check_plan | UNIT_TEST | PASS |

## RT-12 — Despliegue

| Prueba | Archivo | Resultado | Nivel | Estado |
|---|---|---|---|---|
| T-RT12-01 checkout nuevo, proceso viejo | `test_loaded_revision_detects_stale_process…` | stale=True | UNIT_TEST | PASS |
| T-RT12-02 diff vacío con huella cambiada | ídem | fingerprint_mismatch | UNIT_TEST | PASS |
| T-RT12-03 despliegue repetido sin cambios | ídem | stale=False | UNIT_TEST | PASS |
| T-RT12-04 arranque fallido no marca revisión | `test_failed_startup_does_not_mark_revision_as_deployed` | marker ausente | UNIT_TEST | PASS |
| T-RT12-05 health sin cámara | `test_server_runs_healthily…`; `/healthz` | 200 | UNIT_TEST | PASS |
| T-RT12-06 readiness distingue estados | `test_readyz_distinguishes_active_from_ready` | 503/200 + motivos | UNIT_TEST | PASS |
| T-RT12-07 catálogo nuevo carga | `test_labui_page…` | 43 tarjetas | UNIT_TEST | PASS |
| T-RT12-08 3 aprobaciones G1 en historial | `test_gl_blocks_g2…` | PASS | UNIT_TEST | PASS |
| T-RT12-09 LAT-01 bloqueante actual | `test_realtime_lat01` | PASS | UNIT_TEST | PASS |
| T-RT12-10 PER-04/05 bloqueadas | ídem | PASS | UNIT_TEST | PASS |
| T-RT12-11 transporte nuevo con fuente sintética | `--transport` | PASS | LOCAL_NETWORK_SIMULATION | PASS |
| T-RT12-12 caché de assets JS | `Cache-Control: no-store` en HTML/API; bench/assets con `max-age` fijo → se sirve con el mismo commit; sin service worker | — | UNIT_TEST | PASS (sin cacheado de código) |
| T-RT12-13 panel «En Directo» intacto | `/live` sigue proxy camaraip y ffmpeg RTSP | PASS | UNIT_TEST | PASS |
| T-RT12-14 reversión del modo laboratorio | `JOSVISION_LABUI_REALTIME=0`; `deploy/runtime/install.sh` sin `--enable` | documentado | — | PASS (procedimiento) |
| Verificación en servicio desplegado | `deploy_ojos.sh` + `verify_loaded_revision.py` | pendiente del workflow | DEPLOYED_SERVICE | **NOT_RUN / PENDIENTE_WORKFLOW** |
