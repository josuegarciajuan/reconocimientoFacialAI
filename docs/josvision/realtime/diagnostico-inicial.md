# RT-00 · Diagnóstico inicial y línea base

Objetivo: identificar **dónde** se origina el retraso de 1–2 s observado en PER-01..PER-03
y dejar instrumentación suficiente para distinguir cada etapa. Sin inventar la causa
cuando no hay evidencia.

## 1. Flujo real investigado (webcam integrada publicada en Ojos)

```
Webcam del portátil
  └─ emisor del portátil → bridge camaraip (HTTP)
        rutas: /camaraip/stream (MJPEG multipart) y /camaraip/latest.jpg
  └─ rf-live (live/mjpeg-stream.js, Node, 127.0.0.1:8084)
        /live?id=..        → MJPEG: proxy directo del bridge (sin ffmpeg) ✔
        /live/latest?id=.. → modo «último fotograma»
  └─ Apache (/rf/…, /ojos/…) → navegador
  └─ UI /rf/lab (bench.js): fetch /live/latest?after=seq → createImageBitmap
        → MediaPipe Pose (WASM, en el navegador) → overlay → pantalla
```

## 2. Hallazgos en el código de partida (confirmados por lectura y pruebas)

| # | Defecto | Evidencia |
|---|---|---|
| 1 | **`/live/latest` lanzaba `ffmpeg` aunque la fuente fuera `camaraip`** (que ya entrega JPEG) | `handleLatest` llamaba `getStream(key,url,{latest:true})` sin comprobar `esCamaraip(url)`; `/live` sí lo comprobaba. Con `LIVE_LATEST_FPS=25` y `-vf fps=25,scale=640:-2` sobre un MJPEG HTTP: reencode + escalado + análisis de entrada. |
| 2 | `X-Frame-Replaced = sourceSeq - 1` contaba **todos** los fotogramas producidos como descartados | No representa pérdidas de un consumidor; el descarte real por consumidor es `seq - after - 1`. |
| 3 | `after=<seq>` sin generación: si el proceso/captura reinicia (seq vuelve a 1), el cliente con `after` alto espera en bucle `204` | No existía `X-Frame-Generation` ni comprobación `after > seq actual`. |
| 4 | Waiters huérfanos al cancelar el cliente | `st.waiters.delete(wake)` solo ocurría al enviar o al vencer el temporizador; un abort del navegador dejaba el waiter hasta el siguiente fotograma. |
| 5 | `img.src` asíncrono + inferencia sobre bitmap: imagen y overlay podían no ser el mismo fotograma | `pumpLatest` hacía `img.src = objectURL` y luego infería sobre el bitmap; el `<img>` podía pintar otro fotograma. |
| 6 | Código muerto: rama de cámara de `tick()` con `copyFrameToWork()` y `naturalWidth>=2` | Tras el modo `/live/latest` esa rama no se ejecutaba; `test_labui_pose` la seguía exigiendo. |
| 7 | Tracker de brazos JS divergía de `arms.py`: `lastValid = null` en cada muestra no utilizable | Impedía detectar interrupciones > 250 ms; pérdida de muñeca podía comportarse distinto que en Python; sin `arms.raised_both`. |
| 8 | LAT-01 podía registrarse/aprobarse con datos del cliente | `record_attempt`/`decide` no validaban fuente real, métricas, sesión ni revisión. |
| 9 | Despliegue: `systemctl active` no prueba la revisión cargada | v4.6 añadió marcador de deploy, pero el proceso podía seguir sirviendo código anterior sin que nada lo detectara en la UI. |
| 10 | Medición etiquetada como latencia cuando era edad parcial | La «edad conocida» era `X-Frame-Age-Ms + tránsito est.-espera`, sin incluir captura→servidor ni presentación real. |

## 3. Causas del retraso de 1–2 s (clasificación honesta)

**Confirmadas en software:**
- Defecto 1: `ffmpeg` innecesario sobre `camaraip` en modo último fotograma (coste de
  decodificación/reencode y frames descartados por `fps=25` filter sobre fuente lenta).
- Defecto 5: imagen y esqueleto no garantizaban el mismo fotograma → sensación de
  «esqueleto atrasado».

**Probables (no demostrables sin la webcam física):**
- El **emisor/bridge** de la webcam del portátil entrega a ~1,5 imágenes útiles/s. En la
  prueba histórica: 293 peticiones → 143 HTTP 200, 149 HTTP 204 (long-poll 300 ms), 1
  HTTP 503, cadencia ≈1,5 FPS e intervalos ≈670 ms. Consecuencia: con `ffmpeg` a 25 FPS de
  salida, 23 de cada 25 «fotogramas» son repeticiones de la misma imagen; el filtro
  `fps=25` **no crea** información.
- Posible buffering del emisor o del bridge (no hay timestamps de origen para medirlo).
- En el navegador, MediaPipe WASM compite por CPU con el resto; en este servidor
  compartido (load average ≈13 en 10 núcleos) el banco midió **≈1 FPS** de percepción en
  Chromium headless: el navegador no es una autoridad de rendimiento.

**Descartadas como causa única:**
- «Subir los FPS configurados» (`LIVE_LATEST_FPS=25`): no crea imágenes nuevas.
- «Añadir `nobuffer`/`low_delay`»: no cambia la cadencia de la fuente.
- «El long-poll de 300 ms»: el 204 es consecuencia de no haber imagen nueva, no la causa;
  el tiempo de espera se separa del tiempo real de transporte (`X-Wait-Ms`).

## 4. Explicación del comportamiento ≈1,5 FPS

1. La fuente produce ~1,5 imágenes nuevas/s.
2. El cliente las pide con `after=seq`; si en 300 ms no llega una nueva, recibe `204` y
   vuelve a preguntar (≈149 respuestas 204 de 293 peticiones).
3. Con `ffmpeg -vf fps=25` en medio, el servidor entrega 25 imágenes/s de las que ~23 son
   duplicados del mismo contenido; el consumidor cree ver «25 FPS» pero solo hay 1,5
   fotogramas distintos/s.
4. Consecuencia arquitectónica: la solución no es subir FPS sino **medir** los FPS únicos
   por etapa y **declarar** el incumplimiento del perfil (`SOURCE_FPS_TOO_LOW`).

## 5. Instrumentación añadida (contadores canónicos)

`frames_source_declared, frames_source_received, frames_decoded, frames_decode_failed,
frames_unique, frames_duplicated, frames_out_of_order, frames_invalid, frames_selected,
frames_inference_started, frames_inference_completed, frames_inference_failed,
frames_published, frames_rendered, frames_replaced, frames_dropped,
frames_result_dropped, frames_expired, frames_out_of_order_results, frames_mismatch,
frames_failed`

Reconciliación (`FrameCounters.reconcile`): cada fotograma tiene destino explicable:

```
source_received  = unique + duplicated + out_of_order + invalid
unique           = selected + replaced + unselected_pending
selected         = inference_started + dropped + selected_pending
inference_started= inference_completed + inference_failed + inference_inflight
inference_completed = published + expired + result_dropped + completed_pending
decoded          = unique + decode_failed
```

`unexplained == 0` en todas las pruebas de integración (T-RT00-10).

## 6. Banco de referencia (medido; ver [benchmarks.md](benchmarks.md))

- Fuentes sintéticas reales (JPEG por HTTP a 5/15/30 FPS, 320×240 y 640×480; H.264 con
  PTS con PyAV/ffmpeg) — no objetos Python simulados.
- Retrasos inyectados 50/100/250/500/1000 ms detectados con error ≤ 3,7 ms.
- Escenarios A–H (captura; captura+decodificación; +inferencia; +temporal; +distribución;
  +consumidor; +varios; +consumidor lento).
- Fuente estática (mismos bytes) → `frames_same_payload`, **no** `stalled`.
- Fuente a 1,5 FPS → perfil GENERAL incumplido, `SOURCE_FPS_TOO_LOW`.

## 7. Qué queda pendiente de la webcam física

- FPS reales de la webcam y su emisor/bridge (`measured_fps`, intervalos).
- Si el bridge añade buffering (requiere timestamps de origen; hoy `SOURCE_TIMING_UNKNOWN`).
- Latencia física completa con destellos/patrón y cámara externa
  ([medicion-latencia.md](medicion-latencia.md)).
- Nada de lo anterior se ha sustituido por una suposición.
