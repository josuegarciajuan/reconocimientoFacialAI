# Arquitectura realmente desplegada

## Procesos

| Proceso / servicio | Rol | Escucha |
|---|---|---|
| `rf-live` (`live/mjpeg-stream.js`) | publica MJPEG continuo por camara (`/live?id=`) y snapshot (`/live/latest`) | 127.0.0.1:8084 |
| `rf-labui` (`josvision_lab labui`) | catalogo/gates, API de sesiones, proxy WebSocket `/rf/lab/ws`, consumidor visual en el navegador | 127.0.0.1:8790 |
| `rf-josvision-runtime` (`josvision_runtime.server --manager`) | gestor de sesiones autonomo (API loopback, sesiones sin navegador) | 127.0.0.1:8795 |
| Apache (`josue.ink`) | publica `/rf/lab` y `/ojos/...`; proxy del mismo origen (HTTPS/WSS) | 443 |

`rf-labui` y `rf-josvision-runtime` usan el venv propio `/root/.venvs/josvision-runtime`
(MediaPipe incluido) y paquetes instalados en `site-packages` del venv (fuera del checkout).

## Recorrido al pulsar LAT-01 -> Seleccionar camara -> Iniciar prueba

1. Navegador: `GET /rf/lab` (HTML de `labs/josvision/src/josvision_lab/labui/ui.py`).
2. Navegador: catalogo de camaras por identidad (`/rf/admin/api_camaras_lab.php`,
   `/ojos/admin/api_camaras_lab.php`). Solo `id`, `nombre`, `instancia`.
3. `POST /rf/lab/api/realtime/sessions {camera:{source,instance,id,name}, profile, provider:"auto"}`.
4. `RuntimeService.start_session` (`labs/josvision/src/josvision_lab/realtime.py`):
   * `CameraResolver` (`packages/josvision-runtime/src/josvision_runtime/cameras.py`) resuelve la
     instancia a su `live_base` interno y firma `live:<id>:<ventana>` (HMAC). La URL jamas llega al navegador.
   * `MjpegHttpSource` abre UNA conexion HTTP persistente al stream MJPEG de esa instancia.
   * `MediaPipePoseProvider` (modelo `pose_landmarker_lite.task`, hash verificado) es obligatorio:
     si no esta disponible -> HTTP 503 `PROVIDER_UNAVAILABLE` (sin fallback).
   * `RealtimeEngine`: captura -> planificador -> inferencia -> asociacion -> publicacion.
   * `TransportServer` interno (loopback, puerto efimero) recibe los mensajes del motor.
5. Respuesta con `{session_id, transport:{ws_path:"/rf/lab/ws", channel, ticket, mode:"video"}}`.
6. Navegador abre `wss://<host>/rf/lab/ws?channel=...&mode=video&ticket=...`; `rf-labui` hace de
   proxy WebSocket hacia el `TransportServer` interno.
7. El motor publica JVR1: `"JVR1"|len(meta)|len(payload)|meta_json|jpeg` con `frame` (identidad:
   scope, camera_id, session_id, generation, seq, frame_id, tiempos) + `pose` (status/reason/
   joints/quality) + `provider` (name, is_real, model, hash). El payload es el JPEG del MISMO fotograma.
8. Navegador decodifica el JPEG, pinta imagen + esqueleto en un unico paso, y envia
   `{type:"present", seq, frame_id, session_id}` por el mismo WebSocket (backpressure: maximo 1
   fotograma pendiente).
9. `rf-labui` expone `/api/realtime/sessions/<id>` con metricas autoritativas: FPS de entrada y
   de percepcion, latencia interna p50/p95/p99, `visual_fps` calculado de las confirmaciones de
   presentacion selladas por el servidor, contadores reconciliables, camara, revision, perfil.
10. Al detener (o caducar) la sesion, la UI limpia la superposicion y muestra el motivo.

## Aislamiento RF / Ojos

`JOSVISION_CAMERA_SOURCES` declara por instancia su `live_base`, `instances` e IDs autorizados.
Sin configuracion para una instancia, la resolucion falla (`instance_not_configured`). La misma
ID numerica en RF y Ojos resuelve a origenes distintos y nunca comparte sesion ni URL.
