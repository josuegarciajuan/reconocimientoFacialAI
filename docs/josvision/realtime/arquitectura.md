# Arquitectura del JosVision Realtime Engine

## Principios de diseño (mapeo A–Z del encargo)

| Principio | Cómo se cumple |
|---|---|
| A/B independencia | `packages/josvision-runtime` es un paquete separado de `reconocimientoFacial` y del núcleo `josvision`; instalable con `pip install packages/josvision-runtime`. |
| C dependencias opcionales | El núcleo importa **solo** biblioteca estándar; codecs (`av`/`numpy`/`pillow`/`cv2`), inferencia (`mediapipe`/`onnxruntime`) y `psutil` son extras. Test `test_core_imports_without_inference_dependencies`. |
| D sin navegador | `RealtimeEngine` procesa en hilos Python; el navegador es un consumidor (y el banco visual del laboratorio). `test_engine_runs_autonomously_without_browser_or_consumers`. |
| E/F/ múltiples consumidores | Un motor publica percepciones; `TransportServer` reparte video+metadatos y `mode=observations` sin imagen. Canales por `scope:camara` (RF/Ojos aislados). |
| G consumidor lento | Cada suscriptor guarda un único fotograma pendiente (latest-only); sobrecarga → sustitución contada; bloqueo de socket > `stall_timeout_s` → cierre `4002` (renegociar sesión). |
| H/I desacople | Captura en su hilo (`CaptureLoop`) y del proveedor no bloquea; inferencia en hilos trabajadores; el consumidor nunca frena la captura. |
| J/K/L memoria e identidad | Todas las colas tienen tope; `FrameIdentity` viaja con cada resultado; el asociador rechaza cualquier resultado que no corresponda (`FRAME_RESULT_MISMATCH`). |
| M/N pérdidas | `FrameCounters` con reconciliación exacta; `frames_replaced/dropped/expired` visibles; nunca se «mejora» el p95 excluyendo muestras. |
| O no confundir pérdida con conclusión | `INSUFFICIENT_COVERAGE/EXPIRED/SOURCE_LOST`; una mano perdida no es «brazo bajado» (`signal_lost`, paridad con `arms.py`). |
| P niveles de evidencia | `UNIT_TEST < SYNTHETIC_CLOCK < SYNTHETIC_VIDEO < REAL_CODEC < REAL_MODEL < BROWSER_E2E < LOCAL_NETWORK_SIMULATION < DEPLOYED_SERVICE < PHYSICAL_CAMERA < PHYSICAL_LATENCY`. |
| Q sin acoplar consumidores | Proveedores devuelven `JOINTS` por nombre; nada expone índices ONNX/MediaPipe a consumidores. |
| R/S perfiles y sin GPU obligatoria | 8 perfiles versionados; CPU por defecto; GPU es opcional (no requerida). |
| T captura compartida | Una captura por fuente reutilizable entre consumidores compatibles; dedup de inferencia por `(proveedor, frame_id)`. |
| U/V aislamiento RF/Ojos | `scope` forma parte de la clave de identidad; tests con el mismo id de cámara en RF y Ojos. |
| W privacidad | No se persisten fotogramas; informes sin imágenes; el laboratorio solo guarda referencias de cámara (sin URL/token). |
| X solo observaciones | Canal `observations` y publicaciones `publish_observation` sin payload de imagen. |
| Y regla canónica única | Brazos: `arms.py` es canónico; JS replicado con prueba de paridad. |
| Z límites declarados | `is_saturated`, `PROFILE_NOT_SATISFIED`, `RESOURCE_LIMIT`, estados de readiness. |

## Diagrama

```
FUENTES                     (sources.py)
  synthetic | mjpeg_http | snapshot | file_video(H.264 PTS) | rtsp_ffmpeg | usb
        │  RawFrame (payload, w, h, fmt, t_origin?, t_err?, seq)
        ▼
CAPTURA CONTINUA            (capture.py: CaptureLoop, hilo propio)
  fuente: hilo lector + LatestSlot + reconexión con backoff + generación
  captura: asigna FrameIdentity (scope,camara,sesion,generacion,seq, relojes)
        │  StoredFrame
        ▼
MEMORIA ACOTADA             (buffers.py)
  LatestSlot  ·  FrameHistory (tiempo/nº/bytes)  ·  ObservationHistory  ·  EventChannel
        │
        ▼
PLANIFICADOR                (scheduler.py: PerceptionScheduler, N trabajadores)
  dedup (proveedor, frame_id) · última pendiente por cámara · urgencia/equidad
  plazos por perfil · saturación declarada · 1 inferencia en curso por cámara
        │  (payload)
        ▼
INFERENCIA                  (inference.py)
  SimulatedPoseProvider (is_real=False) · MediaPipePoseProvider (real, .task autorizado)
  OnnxPoseProvider (RTMPose; BLOQUEADO puerta 1)
        │  InferenceOutcome (identidad + pose + tiempos)
        ▼
ASOCIACIÓN ESTRICTA         (sync.py: FrameResultAssociator)
  identidad → generación → edad/plazo → calidad → capacidades → orden
  nada caducado se publica como vigente; nunca se reutiliza el esqueleto anterior
        │  PublishedPerception
        ▼
DISTRIBUCIÓN INDEPENDIENTE   (transport.py: TransportServer, WebSocket binario)
  /ws video (imagen+pose en el MISMO mensaje) · /ws observations · eventos con gap
  /healthz /readyz /status · token HMAC por ventana
```

## Procesos, hilos y memoria

| Componente | Hilo | Estado acotado |
|---|---|---|
| Fuente (`ThreadedSource`) | `jv-src-<scope>-<cam>` | LatestSlot(1), `_recv_times` (ventana FPS), buffer JPEG ≤ `MAX_FRAME_BYTES` |
| Captura (`CaptureLoop`) | `jv-capture` | contadores, última secuencia |
| Planificador | `jv-infer-0..N` | 1 pendiente por cámara, dedup ring (512 ids/proveedor) |
| Asociador | sin hilo | pendientes ≤ `max_pending` (64), últimos publicados por fuente |
| Transporte | `jv-ws-accept`, `jv-ws-conn`, `jv-ws-writer` | 1 fotograma pendiente por suscriptor, eventos ≤ 256 con hueco explícito |
| Servicio opcional | proceso systemd `rf-josvision-runtime` | descrito en `deploy/systemd/` |

## Sincronización imagen-percepción

1. Cada fotograma tiene `FrameIdentity` con `scope`, `camera_id`, `session_id`,
   `generation`, `seq`, tiempos y relojes (`frame_id = scope:camara:sesion:gN:seq`).
2. El planificador solo llama a `associator.expect()` al **despachar** la inferencia (no al
   encolar), con plazo de caducidad del perfil (`max_age_ms`). El objetivo `max_p95_ms`
   es una **meta del veredicto**, no un deadline de descarte: un resultado que supera la
   meta p95 sigue siendo válido mientras el fotograma no haya caducado.

### Runtime de cámara compartido (`CameraRuntime`)

Un único motor (fuente + captura + planificador + proveedor de inferencia) se comparte
por clave genérica, independiente del modelo de cámara:

```
(scope, instance, camera_id, source_kind, provider, profile)
```

Pedir de nuevo la misma cámara con el mismo perfil y proveedor reutiliza el runtime
existente (misma sesión/canal); distintas claves (p. ej. otro perfil) tienen runtimes
distintos. La clave no incluye el modelo físico de cámara. `CameraRuntimePool` recolecta
runtimes sin consumidores WS tras un margen (`consumers_ttl_s`/`startup_ttl_s`) para que
un navegador cerrado sin `DELETE` no deje sesiones abiertas. El cliente reconecta el
WebSocket JVR1 con ticket renovado (`/api/realtime/sessions/<id>/ticket`) y cierra la
sesión con `DELETE` keepalive o `sendBeacon` en `pagehide`.
3. `associator.submit()` valida en este orden: identidad completa → generación vigente →
   edad/plazo → estado/calidad → capacidades obligatorias → orden (no retrocede).
4. Un resultado que no corresponde **no consume la espera**; se cuenta `mismatch`.
5. En el navegador, el banco dibuja en el canvas de imagen, el de trabajo y el overlay el
   **mismo `ImageBitmap`**; la secuencia mostrada, analizada y reportada coincide.

## Perfiles de ejecución

`DIAGNOSTIC` (fuentes lentas, no certifica) · `GENERAL_REALTIME` · `FAST_GESTURES` ·
`DANCE` · `PERSON_TRACKING` · `OBJECT_INTERACTION` · `SPORT` · `MOBILE_PERCEPTION`
(no certifica seguridad). Ver [perfiles.md](perfiles.md).

## Módulos

```
packages/josvision-runtime/src/josvision_runtime/
  timing.py      FrameIdentity, ClockDomain, OffsetTrack, CoverageContract
  diagnostics.py FrameCounters + reconcile, summarize, TimeSeries, diagnose
  buffers.py     LatestSlot, FrameHistory, ObservationHistory, EventChannel, BoundedMailbox
  sources.py     VideoSource + synthetic/mjpeg_http/snapshot/file_video/rtsp_ffmpeg/usb
  capture.py     CaptureLoop
  inference.py   ProviderInfo, SimulatedPoseProvider, MediaPipePoseProvider, OnnxPoseProvider
  sync.py        FrameResultAssociator, PublishedPerception
  scheduler.py   PerceptionScheduler (multicámara)
  profiles.py    perfiles + validación + evaluación
  transport.py   framing JVR1, WebSocket mínimo, TransportServer, tokens
  calibration.py FlashSchedule, detect_flashes, CalibrationAnalyzer
  revision.py    huellas y marcador de revisión cargada
  engine.py      RealtimeEngine + EngineConfig + informe exportable
  camera_runtime.py CameraRuntime (motor compartido por cámara) + CameraRuntimePool
  server.py      servicio autónomo opcional (readyz/healthz/WS)
libs/josvision/src/josvision_lab/realtime.py   RuntimeRegistry, RuntimeService, validate_lat01_attempt
libs/josvision/src/josvision_lab/versioning.py revisión cargada del laboratorio
```
