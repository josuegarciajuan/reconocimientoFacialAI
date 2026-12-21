# ADR-0020: Revisión de ADR-0013, ADR-0014 y ADR-0015 tras RT-00…RT-12

**Estado:** Aceptado · **Fecha:** 2026-12-21. No se sobrescriben las decisiones
históricas; se documenta qué partes se mantienen, cuáles se matizan y por qué.

## ADR-0013 — Pose en el navegador para el banco visual
- **Se mantiene:** el banco `/rf/lab` sigue ejecutando MediaPipe Pose en el navegador
  como banco visual/diagnóstico, con assets locales y sin CDN; PER-01..PER-03 se
  evaluaron así. El navegador se convierte en un **consumidor** del motor, no en la
  autoridad de rendimiento (ver ADR-0016/0017).
- **Se matiza:** la pose «de la tarjeta LAT-01» ya no se usa para aprobar rendimiento: la
  evidencia de LAT-01 exige una sesión de runtime del servidor (ADR-0018). El E2E del
  navegador se usa como verificación de sincronización con oráculo de píxeles.

## ADR-0014 — Cámaras del proyecto en el banco visual
- **Se mantiene:** el catálogo de cámaras (RF/Ojos) sigue llegando del panel con URL
  MJPEG relativa firmada; nunca RTSP ni credenciales; `cameraKey` separa instancias.
- **Se refuerza:** el modo último fotograma de `rf-live` ya no lanza `ffmpeg` en
  `camaraip`, distingue generación y saltos reales, y limpia waiters (ADR-0019); el
  laboratorio puede además abrir sesiones de runtime locales solo si está activado.

## ADR-0015 — Último fotograma en `rf-live` y gate bloqueante de latencia base
- **Se mantiene:** `GET /live/latest` con `after` (long-poll corto, 204), token HMAC,
  gate GL sólo con LAT-01 y bloqueo de G2. Se conserva la compatibilidad de la ruta.
- **Se corrige:**
  - `X-Frame-Replaced` (contaba todos los fotogramas producidos) se sustituye por
    `X-Frame-Skipped` por consumidor y `X-Frame-Generation`.
  - «Imagen y canvas de MediaPipe usan el mismo bitmap» no se cumplía (había un `<img>`
    asíncrono y un bitmap separado): ahora se dibuja el **mismo `ImageBitmap`** en canvas
    de imagen, canvas de trabajo y overlay.
  - `after` colgado tras reinicio: generación + `after > seq` ⇒ respuesta inmediata.
  - Se retira el código muerto (`copyFrameToWork`, rama cámara de `tick`).
  - La latencia mostrada no incluye el tramo cámara→servidor ni presentación real: la UI
    lo declara («SIN MEDIR» para la física) y las métricas se separan por etapas
    (RT-09); no se etiqueta «Tiempo real» con reloj parcial o inferencia simulada.
- **Se reconoce:** la prueba física posterior mostró que el retraso no mejoró de forma
  apreciable; el diagnóstico RT-00 identifica el `ffmpeg` innecesario y la cadencia real
  del emisor (≈1,5 FPS) como causas confirmada/probable, pendiente de medir con la
  cámara física.

## Consecuencia
Las decisiones vigentes son las de ADR-0016…0019 complementando a 0013–0015; la
trazabilidad histórica se conserva.
