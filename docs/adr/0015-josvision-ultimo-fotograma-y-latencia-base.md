# ADR-0015: Último fotograma en `rf-live` y gate bloqueante de latencia base

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Complementa:** ADR-0013 y ADR-0014.

## Contexto
El banco visual de `/rf/lab` consumía el MJPEG continuo de `rf-live` mediante `<img>`. En la
prueba de G1 la imagen podía retrasarse 1–2 s: `rf-live` producía a 5 FPS por defecto y el
navegador podía acumular fotogramas del stream. Para brazos, gestos, baile y juegos con
movimientos rápidos no basta con que la imagen «avance»: debe reflejar siempre el último
fotograma disponible y no convertir la lentitud del consumidor en una cola.

Además, la «edad del dato» del HUD medía solo el intervalo de procesamiento, no el retraso
del transporte. Antes de habilitar G2 (PER-04/PER-05) hacía falta una tarjeta única que
fijara una base de latencia reutilizable por todas las pruebas posteriores.

## Decisión
1. `live/mjpeg-stream.js` añade `GET /live/latest?id=<id>&token=<hmac>` (bajo el mismo prefijo
   `/rf/live/latest` o `/ojos/live/latest`). El endpoint valida el mismo token HMAC y devuelve
   el último JPEG de la cámara con `Content-Type: image/jpeg`, `Cache-Control: no-store` y
   cabeceras `X-Frame-Seq`, `X-Frame-At`, `X-Frame-Age-Ms`, `X-Wait-Ms` y `X-Frame-Replaced`.
2. Cada cámara en modo último fotograma tiene un `ffmpeg` propio con `fps` configurable
   (`LIVE_LATEST_FPS`, por defecto 25), `-fflags nobuffer`, `-flags low_delay`, escala y
   calidad propias. El stream MJPEG del panel conserva su cadencia y coste actuales.
3. El servidor reemplaza el JPEG reciente en memoria en cada fotograma; nunca mantiene una
   cola. Si el cliente envía `after=<secuencia>`, la petición espera brevemente (long-poll
   corto, máximo 300 ms) a que llegue uno nuevo y responde `204` si no cambia.
4. El navegador mantiene como máximo una petición y una inferencia activas. Si MediaPipe va
   más lento que la cámara, descarta secuencias intermedias y muestra/procesa solo el último
   fotograma. El canvas de imagen y el de MediaPipe usan el mismo bitmap.
5. `labs/josvision/src/josvision_lab/labui/bench.js` aporta funciones puras `latestUrl`,
   `summarizeLatency` y `latencyVerdict`. La UI muestra edad conocida servidor→pantalla,
   inferencia, FPS, fotogramas saltados y avisos `LATENCIA ACUMULÁNDOSE` / `LATENCIA ALTA`.
6. Se añade el gate bloqueante **GL** con la tarjeta única **LAT-01** entre G1 y G2. G2 no se
   puede preparar hasta aprobar LAT-01. Objetivo operativo: p95 ≤ 100 ms en el tramo medido
   y sin crecimiento; el tramo cámara→servidor queda fuera y se valida con cámara externa en
   LAB02.4. LAT-01 exige cámara real (no acepta el esqueleto sintético).
7. El banco de G2 también se implementa en `bench.js`: `armMetrics` y `createArmTracker`
   replican los umbrales de `josvision.arms` (150 ms confirmar, 200 ms bajar, 250 ms de hueco)
   para que PER-04 muestre brazos/fases y PER-05 la cronología confirmado/cerrado/interrumpido
   usando el mismo conducto de último fotograma.

## Alternativas
* Subir solo los FPS del MJPEG actual: mejora el retardo pero no elimina el búfer del
  navegador ni permite detectar acumulación. Descartada.
* WebRTC: menor latencia, pero exige señalización/ICE/TURN y es desproporcionado para esta
  fase. Se mantiene como opción futura si la medición física exige más.
* Medir solo con la segunda cámara: necesario para la latencia física total, pero no
  proporciona el conducto sin colas que necesitan las tarjetas. Se conserva LAB02.4 como
  validación física.

## Consecuencias
* Las tarjetas con cámara usan el mismo conducto sin colas; las aprobaciones de G1 no cambian
  de significado, pero el catálogo añade GL/LAT-01 y pasa de 42 a 43 tarjetas.
* El modo último fotograma consume un `ffmpeg` adicional por cámara mientras se prueba
  (se apaga por inactividad). No afecta a la cadencia del panel «En Directo».
* La edad mostrada no incluye cámara→servidor ni el render final del navegador; la tarjeta lo
  declara. LAB02.4 sigue siendo la fuente de verdad de `LATENCIA_FISICA`.
* No cambian `packages/josvision`, los datos, Apache ni los servicios del motor.
