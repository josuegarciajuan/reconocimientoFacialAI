# Implementación por fases (RT-00 a RT-12)

Cada fila indica qué se implementó, dónde y qué pruebas lo cubren. Los estados
«PASS_…» se refieren al **nivel de evidencia** alcanzado; ver
[matriz-pruebas.md](matriz-pruebas.md) e [INFORME-AUDITORIA.md](INFORME-AUDITORIA.md).

## RT-00 · Auditoría, diagnóstico y línea base — PASS_SYNTHETIC

- `diagnostics.py`: contadores canónicos + `reconcile()` + `summarize()` + `TimeSeries` +
  `diagnose()` con códigos estables y distinción confirmado/sospechado.
- `verify_realtime.py --bench`: escenarios A–H, fuentes reales JPEG a varias
  tasas/resoluciones, inyección de retrasos, comparación de mecanismos.
- Diagnóstico inicial: [diagnostico-inicial.md](diagnostico-inicial.md).
- Pruebas: `packages/josvision-runtime/tests/test_timing_diagnostics.py`; herramientas
  `labs/josvision/verify_realtime.py`, `labs/josvision/tools/rt_real_model_probe.py`.

## RT-01 · Adaptadores universales de entrada — PASS_PARCIAL (REAL_CODEC)

- `sources.py`: interfaz `VideoSource` (open/start/wait_newer/latest/info/status/
  diagnostics/stop/close), reconexión con backoff, generación por conexión, errores
  saneados (`sanitize_url`, `sanitize_error`: sin usuario/clave/query/token).
- Adaptadores funcionales: `synthetic` (patrón + JPEG real), `mjpeg_http` (persistente,
  `read1` para no bloquear por búfer), `snapshot` (clasificado `source_class=snapshot`,
  `low_rate_snapshot`), `file_video` (PyAV, PTS reales, `origin_mode=pts|local|unknown`),
  `rtsp_ffmpeg` (ffmpeg→MJPEG; RTSP con `-rtsp_transport tcp -fflags nobuffer ...`),
  `usb` (OpenCV; requiere dispositivo).
- Extensibilidad: `SOURCE_FACTORIES`, `PLANNED_PROTOCOLS`, `open_source`.
- Identidad completa `FrameIdentity` (ámbito, cámara, sesión, generación, secuencia,
  tiempos, reloj, error, recepción, resolución, formato).
- Pruebas: `tests/test_sources.py` (MJPEG local con JPEG reales, reconexión/generación,
  resolución variable, snapshot lento/204, H.264 real, ffmpeg args, USB ausente, sanitizado,
  adaptador nuevo sin tocar consumidores).
- **Bloqueado:** servidor RTSP real (no disponible en el entorno) y webcam USB física.

## RT-02 · Captura continua de baja latencia — PASS_PARCIAL

- `capture.py` (`CaptureLoop`), `buffers.py` (`LatestSlot`, `BoundedMailbox`), política
  latest-frame, contadores de sustitución, detección de estancamiento por ausencia de
  fotogramas (no por píxeles iguales), reconexión con generación, liberación al detener.
- `mjpeg_http` lee el JPEG sin reencode; `synthetic` no exige ffmpeg.
- Pruebas: `tests/test_buffers.py`, `tests/test_sources.py`, `tests/test_sync_engine.py`
  (fuente estancada, generación, captura independiente del consumidor).
- **Nota:** la prueba de 10 minutos está disponible con `--stability --long` (900 s);
  ejecutada la de 60 s (memoria RSS +1,54 MB, reconciliación OK).

## RT-03 · Memoria temporal y gestión de fotogramas — PASS_UNIT

- Tres mecanismos distintos: `LatestSlot` (estado actual), `FrameHistory`
  (tiempo/nº/bytes), `ObservationHistory` (observaciones ligeras, ordenadas por tiempo
  real de origen, 100 000 entradas acotado) y `EventChannel` (acotado, deduplicación,
  hueco explícito + `recover()`, recuperación).
- `timing.evaluate_coverage` con `CoverageContract` (frecuencia mínima, hueco máximo,
  edad máxima, muestras mínimas) y estados `OK/DEGRADED/EXPIRED/INSUFFICIENT_COVERAGE/
  SOURCE_LOST/INFERENCE_OVERLOAD`.
- Pruebas: `tests/test_buffers.py` (límites, fuera de orden no rejuvenece, borrado de
  intermedios → cobertura insuficiente, velocidades por tiempo real, desbordamiento de
  eventos, buzon acotado).

## RT-04 · Inferencia autónoma en servidor — PASS_REAL_MODEL_PARCIAL

- `inference.py`: `ProviderInfo` completo (nombre, versión, modelo, hash, hardware,
  precisión, entrada, articulaciones, capacidades, limitaciones, disponibilidad).
- `SimulatedPoseProvider` (`is_real=False`, latencia configurable, fallo inyectable).
- `MediaPipePoseProvider`: **proveedor real en servidor** con el modelo ya autorizado
  `pose_landmarker_lite.task` (Apache-2.0, sha256 `59929e…574a`), verificación de hash,
  extra `pose-mediapipe` en venv propio (`/root/.venvs/josvision-runtime`).
  Medido: carga ≈0,9 s, primera inferencia ≈70 ms, p50 ≈57 ms (CPU XNNPACK, host
  compartido). Detecta persona en `1.jpg` (17 puntos, escena `body_cut` honesta) y
  `no_subject` en `output.jpg`.
- `OnnxPoseProvider` (RTMPose): implementado pero **no disponible** (`model_missing:
  pesos RTMPose … puerta 1`); sin fallback silencioso.
- Pruebas: `tests/test_inference_profiles.py`, `tests/test_server_ready.py`,
  `tests/test_sync_engine.py`; sonda `tools/rt_real_model_probe.py`.

## RT-05 · Sincronización estricta imagen-percepción — PASS_BROWSER_E2E

- `sync.py` (`FrameResultAssociator`): validación identidad/generación/tiempo/calidad/
  capacidades/orden; caducidad por edad y plazo; sin reutilizar resultado anterior;
  purga al cambiar generación; memoria acotada de pendientes.
- UI del banco: un único `ImageBitmap` dibujado en canvas de imagen, canvas de trabajo y
  overlay; HUD indica sincronía y secuencia; `bench.lastReport` con
  `presentedSeq == analyzedSeq`.
- Pruebas: `tests/test_sync_engine.py` (10 000 fotogramas sin desfase, fuera de orden
  100,102,101,105,104,103, caducidad, generaciones, dos cámaras, calidad, capacidad,
  memoria), `tools/rt_browser_e2e.py` (oráculo de píxeles en Chromium).
- **Nota:** T-RT05-08 se acredita con patrón de barras leído del canvas; la imagen no es
  una cámara física.

## RT-06 · Transporte persistente de baja latencia — PASS_LOCAL

- `transport.py`: framing versionado `JVR1` (`magic|meta_len|payload_len|meta|payload`),
  WebSocket mínimo RFC6455 (handshake, binario/texto, ping/pong, close), token HMAC por
  ventana con renovación, cierre `4001 TOKEN_EXPIRED` y `4002 SLOW_CONSUMER`.
- Backpressure: un solo fotograma pendiente por suscriptor; eventos con aviso de hueco;
  canal `observations` sin imagen.
- Pruebas: `tests/test_transport.py` (12 pruebas: framing, auth, aislamiento de canales,
  solo observaciones, eventos, consumidor lento, tres consumidores, expiración de token,
  ciclos abrir/cerrar, diagnóstico que no altera tasa, health/status).
- `verify_realtime.py --transport` (10 s): cliente de video ≈13 FPS medidos con carga,
  conexiones liberadas, reconciliación OK. **10 minutos real:** disponible con `--long`.

## RT-07 · Planificador multicámara — PASS_SIMULATED

- `scheduler.py`: una pendiente por cámara, una inferencia en curso por cámara, despacho
  por urgencia, dedup por `(proveedor, frame_id)`, plazos, saturación declarada,
  estadísticas por cámara (FPS logrado, descartes, dedup, inflight).
- Banco multicámara (proveedor simulado): 1/3/5 cámaras a ≈28,7 FPS cada una con
  `min_fps` cumplido y sin saturación; 60 FPS no monopoliza (prueba de equidad 5/25/60).
- Pruebas: `tests/test_scheduler.py`, `tests/test_sync_engine.py`.

## RT-08 · Perfiles de percepción — PASS_UNIT

- `profiles.py`: 8 perfiles versionados; validación descriptiva (campos obligatorios,
  rangos, coherencia); carga desde JSON/ carpeta sin tocar el motor; evaluación con
  déficits cuantificados y razones explícitas; obligatorias vs. opcionales.
- Pruebas: `tests/test_inference_profiles.py` (T-RT08-01..10).

## RT-09 · Medición temporal y latencia real — PASS_UNIT (física SIN MEDIR)

- `timing.py`: dominios de reloj, `OffsetTrack` (offset/deriva/incertidumbre/reinicio),
  comparación solo en el mismo dominio.
- `diagnostics.py`: percentiles p50/p90/p95/p99/max/desviación/jitter/pendiente,
  ventanas corta/reciente/acumulada, muestras inválidas/negativas/no finitas ignoradas
  y contadas, `out_of_budget_fraction`.
- `calibration.py`: `FlashSchedule`, `detect_flashes`, `CalibrationAnalyzer` (empareja
  eventos, declara perdidos, tolerancia, `UNKNOWN` si relojes no comparables).
- Pruebas: `tests/test_timing_diagnostics.py`, `tests/test_buffers.py`,
  `tests/test_sync_engine.py` (retardo 1000 ms constante vs. creciente, pico puntual).
- **Latencia física: SIN MEDIR** (requiere destellos + cámara externa).

## RT-10 · Rediseño de LAT-01 — PASS_SERVIDOR_UI

- `store.py`: validación servidor de intentos y decisiones LAT-01; registro de intentos
  negativos permitido; `ACCEPTANCE_BLOCKED` con razones; métricas autoritativas del
  registro del servidor (nunca del cliente).
- `josvision_lab/realtime.py`: `RuntimeRegistry`, `RuntimeService` (activación
  controlada por `JOSVISION_LABUI_REALTIME=1`, URLs solo locales), `validate_lat01_attempt`.
- `server.py`: `/api/realtime/status`, `/api/realtime/sessions` (POST/GET/DELETE);
  `env.loaded` y `env.loaded_check`.
- `ui.py`: canvas atómico, HUD LAT-01 (fuente, procesamiento, latencia con «SIN MEDIR»,
  cumplimiento, diagnósticos), exportación de informe sin imágenes/URLs/credenciales,
  controles de detener/reiniciar, cambio de cámara resetea estado.
- `bench.js`: `diagnoseClient`, `latencyVerdict` con `analyzedFps/minAnalyzedFps`,
  `GENERAL_REALTIME_PROFILE`.
- Pruebas: `tests/test_realtime_lat01.py`, `tests/test_labui.py`,
  `tests/test_labui_pose.py`, `tools/check_bench_js.js` (72 comprobaciones),
  `tools/rt_browser_e2e.py`.
- **Criterios:** LAT-01 no aprobada; G2 bloqueado; G1 conservado.

## RT-11 · Regresión, rendimiento y estabilidad — PASS_PARCIAL

- `verify_realtime.py` (modos y evidencia), banco y estabilidad 60 s.
- Regresiones: núcleo `49 passed`, runtime `95 passed`, laboratorio `178 passed`,
  `check_bench_js` 72 OK, `node --check`, `check_plan` OK.
- Pruebas ≥ 15 min / 1 h: disponibles con `--stability --long`; **no ejecutadas** aquí
  (ver [pendientes.md](pendientes.md)).

## RT-12 · Despliegue, compatibilidad y verificación — PENDIENTE_WORKFLOW

- `versioning.py`: instantánea de revisión+huella capturada al arrancar; comparación con
  el disco (avance de HEAD sin tocar el componente no fuerza reinicio).
- `deploy/labui/rf-labui.service` con `PYTHONPATH` del runtime y
  `JOSVISION_LABUI_REALTIME=0` (activación controlada).
- `deploy/ojos/deploy_ojos.sh`: reinicia labui si cambia `packages/josvision-runtime` y
  **falla el despliegue** si `verify_loaded_revision.py` detecta proceso obsoleto.
- `deploy/systemd/rf-josvision-runtime.service` + `deploy/runtime/install.sh` (opcional,
  `--enable` explícito; nunca en `deploy_all.sh`).
- `server.py --readyz` distingue servicio activo / proveedor / modelo / fuente / perfil;
  la marca de revisión solo se escribe tras arranque correcto (test de arranque fallido).
- La publicación real la hace `workflow_finish`; evidenciar el estado desplegado tras el
  workflow (ver [INFORME-AUDITORIA.md](INFORME-AUDITORIA.md)).
