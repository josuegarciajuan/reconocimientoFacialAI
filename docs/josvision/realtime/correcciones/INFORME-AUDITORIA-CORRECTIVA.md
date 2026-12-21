# Informe de la iteracion correctiva COR-01..COR-08

## 1. Resumen ejecutivo

Se corrigio la ruta vertical completa de LAT-01: la interfaz consume el runtime autonomo del
servidor por WebSocket binario JVR1, con proveedor REAL MediaPipe, captura MJPEG continua,
asociacion estricta imagen-postura (mismo mensaje JVR1) y sin inferencia ni descarga de
fotogramas en el navegador. El verificador dejo de fabricar PASS y la validacion de LAT-01
rechaza latencia fisica fuera de umbral (1500 ms -> NO ELEGIBLE).

Comprobado con ejecucion real (no solo lectura de codigo):

* `labs/josvision/tools/rt_browser_cor.py --level REAL_MODEL_E2E` (Playwright, Chromium headless):
  WebSocket persistente real (`/rf/lab/ws?...mode=video`), 10-16 fotogramas JVR1 presentados,
  proveedor `mediapipe-pose-server` REAL, **0 peticiones a `/live/latest`**, **0 carga de assets
  MediaPipe**, **0 peticiones HTTP por fotograma**, la sesion del servidor coincide con la UI,
  y al detener la sesion la interfaz pierde la percepcion (sin IA alternativa).
* `pytest`: runtime 95, nucleo 49, laboratorio 217+q (suite completa) — incluidas pruebas
  negativas propias del verificador y del validador (COR-01).
* Modelo real en servidor (1 camara, escena artificial 320x240): 25.9 FPS de percepcion valida,
  p50 41.9 ms, p95 72.6 ms, reconciliacion OK.
* Multicamara real (escena artificial): 2 camaras ~24.5 FPS cada una p95 83-92 ms; 3 camaras
  ~20.5-21.3 FPS p95 86-88 ms.
* Estabilidad 60 s (sintetica): crecimiento RSS 0.77 MB, p95 36.9 ms, 26.4 FPS; **no acredita 1 h**.

Sigue BLOQUEADO / SIN MEDIR (no se presenta como PASS):

* Latencia fisica completa de la webcam del usuario: **SIN MEDIR**.
* Seguimiento corporal con video humano real: **BLOCKED** (no hay video humano autorizado en
  el repositorio).
* Pruebas prolongadas de 600/900/900/3600 s reales: **NOT_RUN** (comandos disponibles; se
  ejecutara la de 1 h aparte).
* Oraculo geometrico independiente de desplazamiento de esqueleto (T-COR06-03..05): **NOT_RUN**.
* LAT-01 **NO aprobada**; G1 conservado; GL se renueva tecnicamente tras el despliegue;
  **G2 bloqueado**; PER-04/PER-05 bloqueadas.

## 2. Matriz AUD-01..AUD-17

Ver [hallazgos-resueltos.md](hallazgos-resueltos.md) (tabla completa con prueba, commit y estado).

Resumen: RESUELTO 11 · PARCIAL 4 · BLOQUEADO 2 (AUD-07/08 dependen de video humano autorizado) ·
NO RESUELTO 0.

## 3. Arquitectura realmente desplegada

Ver [arquitectura-efectiva.md](arquitectura-efectiva.md) y [flujo-lat01.md](flujo-lat01.md).

## 4. Prueba decisiva de integracion

| Pregunta | Respuesta | Evidencia |
|---|---|---|
| LAT-01 funciona sin MediaPipe en el navegador? | SI | `cor06-e2e.json` (`mediapipe_never_loaded=true`) |
| LAT-01 funciona sin /live/latest desde el navegador? | SI | `cor06-e2e.json` (`live_latest_never_requested=true`) |
| Recibe fotogramas analizados por el servidor? | SI | `ui_presented_frames>=10`, `frames_presented` del servidor |
| Usa WebSocket JVR1? | SI | URL `ws://.../rf/lab/ws?...mode=video`, mensajes binarios `JVR1` |
| Deja de recibir percepcion si se detiene el runtime? | SI | `stops_when_runtime_stopped=true` |
| Imagen y postura de la misma sesion/fotograma? | SI | un unico mensaje JVR1 `frame` + `pose` + payload JPEG |

## 5. Despliegue (verificado en vivo)

Tras `workflow_finish`: `rf-live`, `rf-labui` y `rf-josvision-runtime` **active**;
`GET 127.0.0.1:8795/readyz` -> `ready=true`, `provider_real_available=true`, `model_loaded=true`,
`model_hash_ok=true`; `GET 127.0.0.1:8790/rf/lab/api/status` -> loaded `b12060482b6d`
(`stale=false`), `realtime.enabled=true`, `realtime.ready=true`. Marcador del runtime
`/var/lib/josvision-runtime/loaded-revision.json` con revision `b12060482b6d` == disco.
GL renovado a `b12060482b6d` (historial conservado, G1 accepted, G2 pending, LAT-01
`lista_para_probar` y NO aprobada). Evidencia: `cor02-runtime.json`, `cor08-despliegue.json`
(result `PASS`).

## 5b. Despliegue (detalle)

Ver [despliegue.md](despliegue.md). La publicacion la realiza `workflow_finish`
(`deploy_all.sh` -> `deploy_prod.sh` + `deploy_ojos.sh`, que instala
`rf-josvision-runtime` y `rf-labui`). El marcador de revision solo se escribe tras readiness.

## 6. Bloque de traspaso

Ver el bloque final en la respuesta de la sesion y `correcciones-summary.json`.
