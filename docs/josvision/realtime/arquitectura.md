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

### Runtime de cámara compartido (`CameraRuntime`) y leases

Un único motor (fuente + captura + planificador + proveedor de inferencia + engine +
canal de transporte) se comparte por clave genérica, independiente del modelo de
cámara:

```
(scope, instance, camera_id, source_kind, provider, profile)
```

**Propiedad:** `rf-josvision-runtime` (`SessionManager` + `LeaseManager` +
`CameraRuntimePool`) es el único propietario de la conexión a la fuente, la captura, el
scheduler, el proveedor/modelo, el `RealtimeEngine` y el `TransportServer` JVR1. `LabUI`
(`rf-labui`) es **solo** cliente de la API loopback (leases) y proxy HTTP/WebSocket hacia
el servicio; no instancia `CameraRuntimePool`, `TransportServer`, fuentes ni MediaPipe.

**Adquisición atómica (`CameraRuntimePool.acquire_or_create`):** single-flight por clave.
Varias peticiones concurrentes para la misma clave crean exactamente una fuente, un
proveedor, un engine y un runtime; el lock no se mantiene durante la construcción lenta
y una creación fallida no deja entrada parcial ni runtime huérfano.

**Leases independientes:** `runtime_id` identifica el motor compartido y `lease_id` a cada
consumidor. Cada adquisición devuelve una lease distinta; cerrar o expirar una lease no
interrumpe las demás. El runtime se cierra limpiamente cuando desaparece su última lease
(con periodo de gracia configurable `grace_s`, por defecto 5 s, para reconexiones). La
clave no incluye el modelo físico de cámara ni el modelo físico de fuente: usa el
`source_kind` **real resuelto** (`synthetic`, `mjpeg_http`, `snapshot`, `file_video`,
`rtsp_ffmpeg`, `usb`). Un kind desconocido o no configurable se rechaza de forma explícita;
nunca se coerciona a `mjpeg_http` ni se aceptan URLs arbitrarias del navegador (solo el
resolver de cámaras del servidor construye la URL/parámetros del origen).

**Cierre atómico (`CameraRuntime.closing`):** la decisión de retirar un runtime sin leases
y la transición `running → closing` se toman bajo el mismo lock del `LeaseManager`, y el
runtime se saca del pool en esa misma sección crítica. `runtime.close()` se ejecuta fuera
del lock. Si una adquisición gana antes del cierre, el cierre aborta; si gana el cierre, la
adquisición reintenta y crea/usa un runtime nuevo. Un runtime en `closing` no se devuelve
por el pool ni recibe leases; si el registro de la lease falla (p. ej. `CAPACITY_EXCEEDED`)
un runtime recién creado se cierra y no queda huérfano.

**Ticket/WebSocket ligados a la lease exacta:** el ticket HMAC firma
`channel + lease_id + runtime_id + ventana temporal`; el handshake y la conexión
comprueban la vigencia de la lease en el momento de conectar y durante toda la conexión,
sin depender de que el reaper haya pasado. Al liberar o expirar una lease se cierran solo
las conexiones WebSocket de ese `lease_id` (código `4004`) e inmediatamente dejan de
recibir; los tickets de una lease liberada/expirada se rechazan (HTTP 403) aunque otra
lease siga activa en el mismo channel/runtime. Semántica única de lease activa:
existe y `expires_at_s > now` (aplicada a listado, consulta, heartbeat, ticket, proxy y
transporte).

**Servicio autónomo (`rf-josvision-runtime`, `127.0.0.1:8795`):**

```
POST   /v1/leases                      crear lease (adquisición atómica)
GET    /v1/leases/<lease_id>           lease + estado/métricas del runtime
POST   /v1/leases/<lease_id>/heartbeat renovar lease (cada 2 s) y ticket
POST   /v1/leases/<lease_id>/ticket    ticket HMAC renovable
DELETE /v1/leases/<lease_id>           liberar lease (idempotente)
GET    /v1/leases                      leases activas + puerto autorizado de transporte
GET    /v1/runtimes/<runtime_id>       estado/métricas del runtime
GET    /healthz /readyz /status
```

TTL de lease 6 s, heartbeat 2 s (configurables y testeables con reloj inyectable). La
respuesta de creación incluye `lease_id`, `runtime_id`, `runtime_key` pública segura,
canal JVR1, ticket renovable y estado del runtime/origen. Los endpoints históricos
`/sessions` se conservan como adaptadores explícitos a leases (cada POST es una lease
distinta; `DELETE` solo libera esa lease, sin la semántica destructiva anterior).

**LabUI como cliente/proxy:** `RuntimeService` habla la API de leases en loopback
(`JOSVISION_RUNTIME_URL`, por defecto `http://127.0.0.1:8795`). El navegador solo ve la
ruta relativa `/rf/lab/ws`, `channel`, `lease_id`, `runtime_id` y `ticket`; el proxy de la
UI exige la **lease exacta** (`lease_id` + `channel` vigentes según `/v1/leases`) y usa
exclusivamente el puerto de transporte autorizado reportado por el servicio (host
loopback fijo `127.0.0.1`, nunca proxy abierto; el puerto interno nunca se expone). El
cliente reconecta con backoff y ticket renovado; si la lease expiró, crea una nueva para
la misma cámara (reutilizando el runtime compartido si otra lease lo mantiene vivo); en
`pagehide`, `beforeunload` o cambio de cámara detiene su heartbeat y libera **solo su
lease**.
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
  camera_runtime.py CameraRuntime (motor compartido) + CameraRuntimePool (single-flight)
  leases.py      LeaseManager (leases independientes, TTL/heartbeat/grace)
  manager.py     SessionManager: servicio autónomo (API /v1/leases + /sessions adaptador)
  server.py      arranque CLI del servicio (--manager)
labs/josvision/src/josvision_lab/realtime.py   RuntimeRegistry, RuntimeService (cliente loopback de leases), validate_lat01_attempt
labs/josvision/src/josvision_lab/labui/server.py LabUI: proxy HTTP/WS hacia rf-josvision-runtime
labs/josvision/src/josvision_lab/versioning.py revisión cargada del laboratorio
```
