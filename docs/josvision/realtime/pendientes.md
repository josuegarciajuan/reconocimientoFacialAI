# Pendientes, bloqueos y limitaciones (RT)

Nada de lo listado aquí se ha declarado resuelto sin evidencia.

## Bloqueos duros

| Bloqueo | Qué falta | Cómo se resolvería |
|---|---|---|
| **Latencia física (`PHYSICAL_LATENCY`)** | Prueba en persona con patrón de destellos + cámara externa de alta velocidad | Procedimiento en [medicion-latencia.md](medicion-latencia.md); herramientas en `calibration.py`; resultado se registra en `rt09-latency.json` |
| **Webcam física (`PHYSICAL_CAMERA`)** | Medir FPS reales, intervalos y retraso de la webcam publicada en Ojos | Ejecutar LAT-01 con la cámara seleccionada (sección 13 del informe de auditoría) |
| **Timestamps de origen en MJPEG/camaraip** | El bridge/emisor no aporta `t_origin`; el perfil GENERAL no certifica tiempo real (`SOURCE_TIMING_UNKNOWN`) | Añadir cabecera de timestamp de captura en el emisor/bridge y leerla en `MjpegHttpSource` (cambio pequeño, fuera de este repo si el bridge es externo) |
| **RTMPose/ONNX (puerta 1)** | Pesos no descargados (licencia pendiente de aprobación) | Autorizar licencia, fijar sha256 en `docs/josvision/modelos/rtmpose.md`, descargar y activar `OnnxPoseProvider` |
| **Servidor RTSP real** | No hay servidor RTSP en el entorno de pruebas | Instalar un servidor RTSP local autorizado o probar con cámara RTSP real en red controlada; el camino `RtspFfmpegSource` ya está probado con H.264 real local |
| **Webcam USB/UVC** | No hay dispositivo en este host | Probar `UsbCameraSource` en un equipo con webcam |
| **H.265** | Sin material validado en el entorno | Probar `FileVideoSource`/`rtsp_ffmpeg` con H.265 real |

## Pruebas no ejecutadas (disponibles con `--long`)

| Prueba | Comando | Motivo |
|---|---|---|
| T-RT02-04 memoria 10 min | `verify_realtime.py --stability --seconds 600` | duración; se ejecutó 60 s (+1,54 MB) |
| T-RT06-01 sesión persistente 10 min | `verify_realtime.py --transport --long` | duración; se ejecutó 10 s |
| T-RT11-01..03 15 min | `verify_realtime.py --stability --long` | duración |
| T-RT11-04 1 hora | `verify_realtime.py --stability --seconds 3600` | duración |
| T-RT07-05 10 cámaras | `tests/test_scheduler.py`/bench extendido | coste; se midió hasta 5 cámaras |
| T-RT06-03 latencias de red 10..250 ms | emulador de red aislado | requiere banco de red controlado (`tc netem` en namespace propio), no en el host compartido |
| T-RT04-13 replay sin proveedor | cubierto por el replay canónico del núcleo | no se añadió replay específico del runtime |
| Capacidad con modelo real multicámara | medir `MediaPipePoseProvider` por cámara | el modelo real medido es ≈57 ms/inferencia CPU en este host; la capacidad simultánea con modelo real no se ha medido |

## Limitaciones de la verificación

- Host de desarrollo **compartido** (load average ≈13): las cifras de FPS del navegador
  (≈1 FPS WASM) y del banco no representan un equipo exclusivo.
- El proveedor simulado **no acredita IA real**; las cifras multicámara/temporales con él
  son de software, no de modelo.
- El banco con MJPEG no puede certificar tiempo real porque la fuente no tiene timestamps.
- La precisión del modelo MediaPipe no se ha evaluado (falta toma etiquetada).
- El E2E de navegador usa `page.route` para servir la escena (oráculo de píxeles); no usa
  la cámara física ni el bridge real.

## Estados que NO se han cambiado

- **LAT-01**: no aprobada; su validación exige, entre otros, latencia física medida.
- **G2**: bloqueado; PER-04 y PER-05 no se han tocado.
- **G1**: las tres aprobaciones manuales existentes se conservan.
- `estado.json`: RT-00..RT-12 en `implementado_sin_verificar` (no `verificado`).

## Siguiente paso recomendado

1. Añadir timestamp de captura en el emisor/bridge de la webcam (o usar una fuente con
   timestamps) para que `source_timing_known=true`.
2. Prueba física de LAT-01 con la guía (sección 13 de
   [INFORME-AUDITORIA.md](INFORME-AUDITORIA.md)).
3. Calibración con destellos + cámara externa para la latencia física.
4. Ejecutar `--long` (10 min / 15 min / 1 h) en un equipo tranquilo.
5. Autorizar y fijar pesos RTMPose para validar el proveedor ONNX real.
