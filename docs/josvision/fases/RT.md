# RT · JosVision Realtime Engine (RT-00 a RT-12)

**Estado:** implementado y verificado con fuentes sintéticas/codecs reales, proveedor real
en servidor (modelo autorizado), transporte local y navegador automatizado. La latencia
física y la webcam real **no** se han medido. Fichas de detalle y evidencia en
[../realtime/](../realtime/INFORME-AUDITORIA.md) y
[../evidencia/realtime/](../evidencia/realtime/realtime-summary.json).

## Reversión y reanudación (fase)

Todo es aditivo (paquete `packages/josvision-runtime`, módulos nuevos del laboratorio,
tests, docs y evidencias). Revertir = `git revert` del commit integrado (ver
[../realtime/reversion.md](../realtime/reversion.md)); el núcleo `josvision` no cambia.
Reanudar: `python3 labs/josvision/verify_realtime.py --full --out /tmp/opencode/<dir-nuevo>`
y reiniciar la prueba física de LAT-01 cuando exista autorización.

<a id="rt00"></a>
### RT-00 · Auditoría, diagnóstico y línea base

**Finalidad.** Localizar el origen real del retraso de 1–2 s sin suposiciones y dejar instrumentación por etapa y un banco reproducible con fuentes codificadas.
**Requisitos JV.** JV-07, JV-10.
**Dependencias.** Ninguna (se apoya en LAB02 y ADR-0015 ya integrados). Paralelo: lecturas de `live/mjpeg-stream.js`, `bench.js` y el bridge camaraip.
**Entradas y datos.** Código del panel/laboratorio, commit `4fb46ac`, registros históricos de Ojos (293 peticiones, 143/149/1), vídeos sintéticos H.264 y MJPEG locales.
**Alcance.** Contadores canónicos, reconciliación, `summarize`, banco de escenarios A–H, inyección de retrasos, comparación de mecanismos. Exclusiones: tocar cámaras reales.
**Integración.** `josvision_runtime.diagnostics` consumido por el motor y el laboratorio; evidenciado en `docs/josvision/realtime/diagnostico-inicial.md`.
**Implementación.** Se añaden `FrameCounters`, `TimeSeries`, `diagnose`, el verificador `verify_realtime.py` y la sonda de modelo real; se documentan diez defectos confirmados (ffmpeg en camaraip, replaced erróneo, generación ausente, waiters huérfanos, imagen/overlay asíncronos, código muerto, brazos divergentes, validación LAT-01, revisión cargada, edad parcial).
**Comportamiento.** Cada fotograma recibe destino contable; una pérdida o un retraso se declara por etapa; una fuente estática no se marca congelada; un 1,5 FPS real se detecta como insuficiente.
**Pruebas.** `tests/test_timing_diagnostics.py`, `verify_realtime.py --bench`, `tools/rt_real_model_probe.py`, y la lista T-RT00-01…10 de la matriz.
**Métricas.** `unexplained=0`; retrasos 50–1000 ms con error ≤3,7 ms; 300/300 fotogramas contados; 1,5 FPS declarado insuficiente.
**Entregables.** Informe diagnostico-inicial, evidencia `rt00-baseline.json`, trazas en `/tmp/opencode`.
**Cierre.** Cuellos demostrados (ffmpeg innecesario, imagen/esqueleto no atómicos) y probables (emisor ≈1,5 FPS) separados de hipótesis descartadas; queda pendiente medir con la webcam física.

<a id="rt01"></a>
### RT-01 · Adaptadores universales de entrada

**Finalidad.** Desacoplar el motor del protocolo de cámara mediante una interfaz común que normalice apertura, lectura asíncrona, estado, reconexión y cierre.
**Requisitos JV.** JV-01, JV-04, JV-09.
**Dependencias.** RT-00. Paralelo: pruebas de codecs reales locales (PyAV/ffmpeg).
**Entradas y datos.** URLs locales MJPEG/snapshot, H.264 generado con ffmpeg, cadenas RTSP de prueba, configuración de dispositivo USB.
**Alcance.** `VideoSource`, `RawFrame`, `FrameIdentity`, adaptadores synthetic/mjpeg_http/snapshot/file_video/rtsp_ffmpeg/usb, saneado de errores y registro de fábricas; protocolos futuros (WebRTC, móvil, embarcado) queda la interfaz declarados.
**Integración.** El motor trata todas las fuentes igual; el laboratorio abre fuentes locales permitidas vía `open_source`; no modifica el bridge externo ni otras tecnologías.
**Implementación.** `sources.py` con hilo lector, generación por reconexión, backoff, lectura MJPEG con `read1`, escáner JPEG SOI/EOI, parser de dimensiones sin decodificar, args ffmpeg puros y errores saneados.
**Comportamiento.** Una identidad nueva por conexión incrementa generación y reinicia secuencia; sin timestamp de origen se declara desconocido; una fuente lenta tipo snapshot se clasifica como tal.
**Pruebas.** `tests/test_sources.py` (17) incluidas T-RT01-01…14, más `bench_rates` con 5/15/30/1,5 FPS y H.264 real.
**Métricas.** JPEG y H.264 decodificados localmente; reconexión con generación 2; 0 hilos huérfanos; credenciales ausentes en errores.
**Entregables.** `rt01-sources.json` y docs de implementación.
**Cierre.** Las fuentes alimentan contratos comunes; RTSP server real, USB y H.265 se declaran bloqueados por entorno.

<a id="rt02"></a>
### RT-02 · Captura continua de baja latencia

**Finalidad.** Separar el ritmo de la cámara del de la inferencia y del visualizador para que un consumidor lento no cree colas.
**Requisitos JV.** JV-03, JV-06, JV-10.
**Dependencias.** RT-01.
**Entradas y datos.** Fuentes MJPEG/sintéticas locales, `LatestSlot`, `BoundedMailbox`, configuración de tolerancias de estancamiento.
**Alcance.** Bucle de captura, política latest-frame, detección de estancamiento por ausencia, reconexión controlada, liberación de recursos, compartición de lectura.
**Integración.** `CaptureLoop` entrega a `RealtimeEngine`; los suscriptores del transporte solo ven el último estado; el laboratorio no cambia su consumo.
**Implementación.** `capture.py` y `buffers.py`; `MjpegHttpSource` entrega el JPEG tal cual sin ffmpeg; `SyntheticSource` simula fallos/retenciones sin hardware.
**Comportamiento.** Con inferencia lenta la captura sigue a su tasa; al reanudar un consumidor recibe el estado reciente; los intermediarios se cuentan como sustituidos.
**Pruebas.** `test_buffers.py`, `test_sources.py`, `test_sync_engine.py`; escenarios B/H del banco; estabilidad 60 s.
**Métricas.** Captura 30,4 FPS con percepción 25,1; consumidor lento no altera al sano (26,0 FPS); RSS +1,54 MB en 60 s.
**Entregables.** `rt02-capture.json`, `stability.json` en trazas.
**Cierre.** Sin crecimiento ilimitado; la ventana de 10 minutos queda como comando `--long`.

<a id="rt03"></a>
### RT-03 · Memoria temporal y gestión de fotogramas

**Finalidad.** Conservar evidencia temporal suficiente para gestos y trayectorias sin sacrificar la frescura del estado actual ni los eventos confirmados.
**Requisitos JV.** JV-05, JV-09.
**Dependencias.** RT-02.
**Entradas y datos.** Observaciones sintéticas con marcas de origen, contratos de cobertura por capacidad, límites de tiempo/número/bytes.
**Alcance.** Último estado, historial circular de fotogramas y de observaciones, canal de eventos con hueco explícito, estados de cobertura. Exclusiones: reglas propias de juego.
**Integración.** El motor publica observaciones; los consumidores consultan `ObservationHistory`; `arms.py` sigue siendo la regla canónica para brazos.
**Implementación.** `ObservationHistory` ordenada por tiempo de origen, `EventChannel` con deduplicación y `recover`, `CoverageContract` en `timing.py`.
**Comportamiento.** Insertar muestras fuera de orden no rejuvenece el estado; perder muñeca no equivale a brazo bajado; al eliminar intermedios se declara cobertura insuficiente.
**Pruebas.** `tests/test_buffers.py` (límites 100 000, cobertura, eventos, velocidades) y `test_arm_parity.py`.
**Métricas.** 100 000 observaciones acotadas a 1 000/2 MB; hueco de 3 eventos notificado; velocidades iguales con 30 y 12 FPS reales.
**Entregables.** `rt03-temporal.json`.
**Cierre.** Coexiste frescura y evidencia temporal con cotas verificadas por pruebas unitarias.

<a id="rt04"></a>
### RT-04 · Inferencia autónoma en servidor

**Finalidad.** Procesar postura sin navegador con proveedores intercambiables y metadatos completos que impidan confundir lo simulado con lo real.
**Requisitos JV.** JV-04, JV-08, JV-10.
**Dependencias.** RT-02. Paralelo: ADR-0017.
**Entradas y datos.** Modelo `.task` autorizado del repositorio, venv propio con `mediapipe`, configuración de proveedor, imágenes sintéticas y dos imágenes locales del repo.
**Alcance.** Interfaz `PoseProvider`, `ProviderInfo`, reglas de escena, proveedor simulado, proveedor MediaPipe real en servidor, ONNX/RTMPose declarado no disponible.
**Integración.** El planificador invoca proveedores; los consumidores reciben articulaciones por nombre; el paquete núcleo no importa dependencias pesadas.
**Implementación.** `inference.py` con import perezoso, verificación sha256, inferencia síncrona protegida y clasificación de escena; `server.py` expone readiness con estado de proveedor/modelo.
**Comportamiento.** Un fallo de inferencia no genera pose; un modelo ausente o corrupto lanza error explícito; el simulado nunca se presenta como real.
**Pruebas.** `test_inference_profiles.py`, `test_sync_engine.py`, `test_onnx_provider…`, `rt_real_model_probe.py`.
**Métricas.** Carga 909 ms, primera inferencia 70 ms, p50 57,4 ms; `1.jpg` detecta persona (body_cut), `output.jpg` no_subject; 14/14 pruebas de importación sin extras.
**Entregables.** `rt04-inference.json` y sonda reproducible.
**Cierre.** Ruta real en servidor acreditada; precisión del modelo y RTMPose quedan pendientes.

<a id="rt05"></a>
### RT-05 · Sincronización estricta imagen-percepción

**Finalidad.** Garantizar que la postura mostrada pertenece exactamente al fotograma visible y que nunca se reutiliza un esqueleto antiguo.
**Requisitos JV.** JV-05, JV-07, JV-08.
**Dependencias.** RT-04.
**Entradas y datos.** Identidades de fotograma, resultados de inferencia con tiempos, presupuesto de edad del perfil, escena de barras en E2E.
**Alcance.** Registro de pendientes, validaciones de identidad/generación/tiempo/calidad/capacidades/orden, caducidad, vista publicada y canvas atómico en el laboratorio.
**Integración.** `sync.py` entre inferencia y publicación; la UI LAT-01 pinta imagen y overlay desde el mismo bitmap; el transporte envía metadatos y JPEG juntos.
**Implementación.** `FrameResultAssociator` con contadores y purga por generación; `pumpLatest` reescrito sin `<img>` intermedio; HUD con indicador de sincronía.
**Comportamiento.** Un resultado de otro fotograma se rechaza; si falta o caduca se declara incompleto/caducado; uno fuera de orden no retrocede; dos cámaras con misma secuencia no se cruzan.
**Pruebas.** `test_sync_engine.py` (14) y `tools/rt_browser_e2e.py` con oráculo de píxeles.
**Métricas.** 10 000/10 000 asociaciones correctas y 0 desfases; E2E seq 7=7=7=7; `mismatches=0`.
**Entregables.** `rt05-synchronization.json`, informe del oráculo.
**Cierre.** Cero asociaciones incorrectas y cero resultados expirados usados como vigentes; sin cámara física.

<a id="rt06"></a>
### RT-06 · Transporte persistente de baja latencia

**Finalidad.** Sustituir la dependencia de peticiones HTTP individuales por un canal persistente con backpressure real y sin reproducir video viejo.
**Requisitos JV.** JV-03, JV-06, JV-10.
**Dependencias.** RT-03, RT-05.
**Entradas y datos.** Seres WebSocket loopback, tokens HMAC por ventana, mensajes con JPEG + pose, observaciones sin imagen, eventos con hueco.
**Alcance.** Framing versionado, servidor WebSocket mínimo, suscriptores con un pendiente, cierre por lentitud/token, endpoints de salud, canales por ámbito.
**Integración.** `TransportServer` lo arranca el motor/servicio; el laboratorio puede abrir sesiones locales; no se exponen RTSP ni credenciales al navegador.
**Implementación.** `transport.py` (handshake, máscaras, ping/pong, close, backpressure, token), `_ws_reader` y pruebas con sockets reales.
**Comportamiento.** Un consumidor que no lee no crece en memoria y se cierra con 4002; al volver recibe el último estado; expirar token cierra con 4001; solo-observaciones no recibe imagen.
**Pruebas.** `tests/test_transport.py` (12), `verify_realtime.py --transport`, E2E camaraip.
**Métricas.** 10 s: 260 publicados, 0 conexiones tras cerrar, reconciliación OK; cabeceras `X-Frame-Skipped/Generation` verificadas.
**Entregables.** `rt06-transport.json`.
**Cierre.** Ruta persistente operativa; red real y 10 minutos quedan como pendientes declarados.

<a id="rt07"></a>
### RT-07 · Planificador multicámara

**Finalidad.** Repartir recursos de inferencia entre varias cámaras con equidad, deduplicación y declaración de saturación.
**Requisitos JV.** JV-03, JV-06, JV-10.
**Dependencias.** RT-05, RT-06.
**Entradas y datos.** Políticas por cámara (perfil), proveedores, frames sintéticos de 5/25/60 FPS, cargas de 1/3/5 cámaras.
**Alcance.** Cola acotada por cámara, un despacho en curso por cámara, urgencia por intervalo, plazos, dedup por proveedor+frame, saturación, estadísticas por cámara.
**Integración.** `PerceptionScheduler` alimenta al asociador; un proveedor no disponible produce error de inferencia sin tumbar otras sesiones.
**Implementación.** `scheduler.py` con condiciones, prioridad por min_fps, eventos de descarte y recuento de sustituciones; banco multicámara con proveedor simulado.
**Comportamiento.** Una cámara de 60 FPS no ahoga a una de 5; al retirar carga no se procesa histórico; configuraciones incompatibles no comparten resultados.
**Pruebas.** `tests/test_scheduler.py` (7) y `bench_multicamera`.
**Métricas.** 5 cámaras × ≈28,7 FPS (min 20) con p95 8,2 ms; saturación declarada y recuperación en la prueba de sobrecarga.
**Entregables.** `rt07-multicamera.json`.
**Cierre.** Gestión multicámara sin starvation ni mezcla; capacidad con modelo real queda pendiente.

<a id="rt08"></a>
### RT-08 · Perfiles de percepción

**Finalidad.** Expresar los requisitos de cada aplicación (FPS, latencia, cobertura, capacidades) en perfiles versionados y evaluar su cumplimiento sin rebajar umbrales.
**Requisitos JV.** JV-05, JV-08, JV-10.
**Dependencias.** RT-07.
**Entradas y datos.** Ocho perfiles con los objetivos de ingeniería del encargo y las métricas medidas por el motor y el banco.
**Alcance.** Campos de perfil, validación con errores descriptivos, carga desde JSON/carpeta, evaluación con déficits y degradación por opcionales ausentes.
**Integración.** El motor y el banco del navegador usan los mismos umbrales (`GENERAL_REALTIME_PROFILE`); LAT-01 usa GENERAL_REALTIME.
**Implementación.** `profiles.py` (dataclass de veredicto, `ProfileError`, defaults y ficheros JSON), pruebas de aceptación/rechazo.
**Comportamiento.** Una métrica no medida impide certificar; un reloj de origen desconocido impide certificar tiempo real; un perfil de diagnóstico no acredita tiempo real.
**Pruebas.** `tests/test_inference_profiles.py` (13) con T-RT08-01…10.
**Métricas.** 8 perfiles válidos; configuraciones inválidas rechazadas; 5 FPS válido en DIAGNOSTIC y rechazado en DANCE; versión en cada informe.
**Entregables.** `rt08-profiles.json` y documento de perfiles.
**Cierre.** El motor declara honestamente si satisface el perfil solicitado.

<a id="rt09"></a>
### RT-09 · Medición temporal y latencia real

**Finalidad.** Dar definiciones inequívocas de cada tramo temporal, con relojes explícitos, incertidumbre, ventanas y herramientas de calibración física.
**Requisitos JV.** JV-05, JV-07.
**Dependencias.** RT-00.
**Entradas y datos.** Marcas por etapa del motor, pares de relojes con desfase/deriva/ reinicio y series sintéticas de destellos.
**Alcance.** Dominios de reloj, OffsetTrack, estadística robusta, ventanas y tendencias, analizador de calibración con eventos perdidos declarados.
**Integración.** El motor registra por etapa; la UI separa tramos medidos y «SIN MEDIR»; la evidencia aporta percentiles por ventana.
**Implementación.** `timing.py`, `diagnostics.py`, `calibration.py`; diagnóstico de acumulación/constante/pico; procedimiento de destellos documentado.
**Comportamiento.** Restar relojes distintos lanza error; valores no finitos o negativos se ignoran y cuentan; un evento perdido se declara; relojes incomparables dan UNKNOWN.
**Pruebas.** `test_timing_diagnostics.py`, pruebas de calibración en `test_buffers.py`, inyección de retrasos.
**Métricas.** Percentiles conocidos exactos; desfase 5 s y deriva detectados; 100 eventos recuperados; 2 perdidos declarados; latencia física SIN MEDIR.
**Entregables.** `rt09-latency.json` y documento de medición.
**Cierre.** Cada métrica tiene definición, origen y prueba; la calibración física queda para la sesión en persona.

<a id="rt10"></a>
### RT-10 · Rediseño de LAT-01

**Finalidad.** Convertir LAT-01 en un banco de validación integral del motor con aprobación controlada en servidor y una interfaz que no confunda fluidez con percepción.
**Requisitos JV.** JV-06, JV-07, JV-08, JV-10.
**Dependencias.** RT-05, RT-08, RT-09.
**Entradas y datos.** Registro de sesiones del servidor, catálogo de 43 tarjetas, gate GL y una escena de barras para el oráculo del navegador.
**Alcance.** Validación de intentos/decisiones, sesiones de runtime locales, endpoints, HUD LAT-01, diagnósticos en cliente, exportación sin imágenes, controles y paridad de brazos JS.
**Integración.** `store.py` consulta `RuntimeRegistry`/`validate_lat01_attempt`; `server.py` expone APIs de realtime; la UI consume `/api/realtime/*` y `/live/latest`; no toca G1 ni desbloquea G2.
**Implementación.** `realtime.py`, cambios en `store.py`, `server.py`, `ui.py`, `bench.js` y pruebas; corrección del `<img>` por canvas doble y del tracker de brazos.
**Comportamiento.** Rechaza fuente sintética, métricas insuficientes, otra sesión/cámara/revisión, proveedor simulado, reloj desconocido, diagnósticos bloqueantes y latencia física sin medir; permite intento negativo; la exportación no filtra secretos.
**Pruebas.** `tests/test_realtime_lat01.py` (15), `test_labui*.py`, 72 comprobaciones node, E2E Chromium.
**Métricas.** Catálogo 43/GL 1/PER-04 y 05 bloqueadas; LAT-01 sin aprobar; E2E sincronía 7=7 y sin «Tiempo real» con ≈1 FPS.
**Entregables.** `rt10-labui.json` y matriz.
**Cierre.** La tarjeta refleja percepción real, no el reproductor; la decisión física queda pendiente.

<a id="rt11"></a>
### RT-11 · Regresión, rendimiento y estabilidad

**Finalidad.** Automatizar la comprobación de que la nueva arquitectura no rompe lo anterior y que su rendimiento se mide de forma reproducible.
**Requisitos JV.** JV-01, JV-02, JV-07.
**Dependencias.** RT-00 a RT-10.
**Entradas y datos.** Suites existentes del núcleo y del laboratorio, banco reproducible, fuente sintética continua y juego de barras para E2E.
**Alcance.** Unitarias, integración, E2E, rendimiento y estabilidad; comparación de mecanismos; reconciliación; informes separados por resultados completados/expirados/descartados.
**Integración.** `verify_realtime.py` ejecuta y agrega resultados; las pruebas antiguas del mecanismo sustituido se actualizaron para comprobar el comportamiento nuevo.
**Implementación.** Verificador con modos quick/full/bench/transport/stability/browser/models y emisión de evidencia; banco de escenarios; estabilidad con muestreo de RSS.
**Comportamiento.** Un fallo devuelve código distinto de cero; una dependencia ausente no convierte una fase en PASS; los modos no ejecutados quedan NOT_RUN.
**Pruebas.** `verify_realtime.py --full` completo; núcleo 49, runtime 95, lab 178, node 72, check_plan OK.
**Métricas.** Bench PASS; estabilidad 60 s +1,54 MB; transporte 10 s PASS; E2E PASS; modelo PASS.
**Entregables.** `rt11-regression.json` y benchmarks.
**Cierre.** Suite reproducible pasando; 15 min y 1 h disponibles con `--long` y no ejecutadas.

<a id="rt12"></a>
### RT-12 · Despliegue, compatibilidad y verificación

**Finalidad.** Implantar el runtime de forma aislada y garantizar que la revisión anunciada por el proceso es la que realmente ejecuta.
**Requisitos JV.** JV-08, JV-10.
**Dependencias.** RT-11.
**Entradas y datos.** `deploy/ojos/deploy_ojos.sh`, `deploy/labui/*`, `deploy/systemd/rf-josvision-runtime.service` y el estado de `rf-labui` en el host de desarrollo.
**Alcance.** Activación controlada, health/readiness, marca de revisión al arrancar, comparación con disco, reinstalación de labui con runtime, unidad opcional con límites, compatibilidad con `/live` y con el estado del laboratorio.
**Integración.** `versioning.py` en el laboratorio; `verify_loaded_revision.py` invocado por el despliegue de Ojos; `install.sh` del runtime solo con `--enable`.
**Implementación.** Captura de instantánea al arrancar, endpoints de salud/readiness, unidad `rf-josvision-runtime` con cuotas, marca de revisión escrita solo tras arranque correcto.
**Comportamiento.** Si el proceso sirve código anterior, el despliegue falla con mensaje y pista; un avance de HEAD sin cambios del componente no reinicia; un arranque fallido no marca revisión.
**Pruebas.** `tests/test_realtime_lat01.py` (versionado y herramienta), `tests/test_server_ready.py`, E2E camaraip, pruebas de estado de `/api/status`.
**Métricas.** Códigos del verificador 0/1/2/3; readiness 503/200 con motivos; marcador ausente en arranque fallido.
**Entregables.** `rt12-deployment.json` y documento de despliegue.
**Cierre.** Publicación y verificación en servicio mediante `workflow_finish`; estado desplegado se comprueba tras el workflow.
