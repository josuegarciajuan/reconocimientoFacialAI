# ADR-0016: Runtime de percepción autónomo (`josvision-runtime`) y transporte persistente

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Relacionado:** ADR-0005, ADR-0008, ADR-0010, ADR-0011, ADR-0015.

## Contexto
El motor de percepción vivía en `packages/josvision` (contratos y sesión) y la captura real
en `rf-live` + navegador. La prueba con cámara mostró retraso de 1–2 s y una cadencia
efectiva ≈1,5 FPS con 25 FPS configurados. Faltaba: captura continua desacoplada,
identidad de fotograma, planificador multicámara, memoria temporal acotada, transporte
persistente y medición honesta. El navegador no puede ser la autoridad de rendimiento.

## Decisión
1. Nuevo paquete opcional e independiente `packages/josvision-runtime` (solo biblioteca
   estándar en su núcleo; extras `codec`, `pose-onnx`, `pose-mediapipe`, `probe`).
2. Flujo: fuentes (`sources.py`) → captura continua (`capture.py`) → memoria acotada
   (`buffers.py`) → planificador (`scheduler.py`) → inferencia (`inference.py`) →
   asociación estricta por `FrameIdentity` (`sync.py`) → distribución independiente
   (`transport.py`).
3. Transporte principal: WebSocket binario loopback con framing versionado `JVR1`
   (metadatos + imagen en el MISMO mensaje), token HMAC por ventana, `mode=observations`
   sin imagen, backpressure latest-only por suscriptor y cierre explícito `4001`/`4002`.
   Se conserva `/live/latest` de `rf-live` por compatibilidad.
4. Memoria: `LatestSlot` + `FrameHistory` + `ObservationHistory` + `EventChannel` con
   cotas y contadores; ninguna cola ilimitada. `FrameCounters.reconcile` demuestra que
   cada fotograma tiene destino explicable.
5. `capture.py`/`scheduler.py` no bloquean por consumidores; dedup de inferencia por
   `(proveedor, frame_id)`; una inferencia en curso por cámara y equidad por urgencia.
6. La regla de asociación no depende del orden de llegada: una imagen con un resultado de
   otro fotograma se rechaza (`FRAME_MISMATCH`), nunca se reutiliza el esqueleto anterior.

## Consecuencias
- Los consumidores (laboratorio, aplicaciones Python/remotas) consumen observaciones y
  eventos; no dependen de MediaPipe/FFmpeg/ONNX.
- El laboratorio pasa a ser consumidor del motor (banco en navegador se conserva para
  diagnóstico/compatibilidad, no como autoridad).
- Superficie nueva a mantener: framing, servidor WS mínimo, scheduler; cubierta por 95
  pruebas del paquete.
- Compatibilidad: aditivo; el núcleo `josvision` no cambia.
