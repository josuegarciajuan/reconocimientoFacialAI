# Flujo LAT-01 y contrato JVR1

## Pasos (implementados)

1. UI: `stageFor(card)` -> `startCamera()` (`ui.py`).
2. `POST /api/realtime/sessions` con identidad de camara (sin URL).
3. Servidor: `RuntimeService.start_session` -> `CameraResolver.resolve` -> `open_source("mjpeg_http")`.
4. Proveedor: `provider_kind` `auto/real/mediapipe` exige `MediaPipePoseProvider` disponible;
   `simulated` solo si se pide explicitamente (banco/diagnostico). Error explicito si no.
5. Motor: `RealtimeEngine` (captura continua, `CaptureLoop`, `PerceptionScheduler`,
   `FrameResultAssociator`, publicacion JVR1).
6. Transporte: `TransportServer` (WebSocket, latest-only por consumidor, token HMAC por ventana).
7. Proxy: `LabApp.proxy_websocket` en `labs/josvision/src/josvision_lab/labui/server.py`.
8. Consumidor: `openRuntimeSocket` / `handleJvr1` / `presentJvr1` en `ui.py`.
9. Confirmacion de presentacion: `{type:"present",seq,frame_id,session_id}` -> servidor sella
   `_received_s` y calcula `visual_fps` (no es prueba fisica).
10. Evidencia: `/api/realtime/sessions/<id>` + exportacion de informe de ESA sesion.

## Formato JVR1

```
offset 0: "JVR1" (4 bytes)
offset 4: meta_len  (uint32 big endian)
offset 8: payload_len (uint32 big endian)
offset 12: meta JSON utf-8 (meta_len)
           {
             "v":1, "type":"frame", "channel": "...",
             "frame": {scope, camera_id, session_id, generation, seq, frame_id,
                       t_origin_us, t_recv_us, t_err_us, origin_clock, recv_clock,
                       width, height, fmt},
             "pose": {status, reason, quality, detected, joints:{name:{x,y,visible,q}}},
             "provider": {name, is_real, key},
             "t_pub_us": ..., "server_clock": ..., "valid": ..., "reason": ..., "quality": ...
           }
offset 12+meta_len: payload JPEG del MISMO fotograma
```

## Comportamiento ante errores

* Fallo de sesion / proveedor: `notice bad` visible; no se inicia fallback; no evidencia positiva.
* Transporte cerrado: `markRuntimeDisconnected` -> limpia overlay, `rt.stale=true`, error visible.
* Sin mensajes > 1.2 s: `markRuntimeStale` -> invalida estado vigente y limpia superposicion.
* Inferencia sin sujeto o degradada: `pose.status` del servidor; no se mantiene esqueleto anterior.
* Generacion/sesion de otro origen: el frame se descarta (`droppedClient`).
