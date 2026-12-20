# ADR-0012: Ejecución en vivo (`live-run`) con backend inyectable, HUD local y registro reproducible

**Estado:** Aceptado · **Fecha:** 2026-12-20 · **Revisar:** si LAB06.4 exige transporte entre
procesos o si el HUD debe salir de `127.0.0.1`.

## Contexto
M1/M2 piden una demostración que se pueda probar con cámara real (o sin pesos si la puerta 1
sigue pendiente) usando la misma tubería de JosVision: `OpenCVCamera` → `LiveCameraSource`
→ `Session` (`arm.episodes`) con HUD local y registro `RunWriter`. Restricciones: no tocar
`packages/josvision` (solo biblioteca estándar), no importar `motor`, no abrir puertos fuera
de `127.0.0.1`, dependencias reales (`cv2`, `onnxruntime`) opcionales y perezosas.

## Decisión
1. Todo vive en `labs/josvision/src/josvision_lab/live/` (`run.py`, `hud.py`, `flash.py`) y
   usa solo la API pública del paquete. El proveedor de pose se inyecta como función
   `payload,size -> PoseEstimate`; sin pesos se usa `--synthetic` (cámara y postura
   sintéticas por el mismo camino).
2. El HUD tiene tres modos configurables: `html` (servidor local en `127.0.0.1`, HTML
   autocontenido + `/state`), `window` (ventana OpenCV dibujada por `render_overlay`) y
   `none`. El HTML estático del modo sintético incrusta las instantáneas sin imágenes.
3. `RunWriter` guarda la ejecución con `clock="mono:live"` y `consumer_names` en el
   manifiesto; `replay_run` reconstruye los consumidores declarados y usa el dominio de reloj
   del manifiesto, de modo que la reproducción sin proveedor es equivalente (comparador).
4. Límites de recursos: ONNX con `intra_op_num_threads <= 2`; la ejecución real se lanza con
   `nice -n 19` (documentado en la guía; el CLI no lo impone). Una sola inferencia por
   fotograma emitido (`calls_per_emitted_frame == 1`), contadores visibles.
5. LAB02.1–02.4 se conectan al directo sin cambiar el núcleo: destello (`lab02-flash` y
   `--flash-pairs-json`), buzones acotados (`--mailbox`), pala filtrada (`--pong`, lógica en
   `lab02/pong.py`) y análisis de latencia (`lab02-latency`, trazas o pares).
6. `deploy/deploy_prod.sh`, `deploy/ojos/deploy_all.sh` y `deploy/ojos/deploy_ojos.sh`
   aceptan `--dry-run` sin efectos y `deploy_ojos` reinicia solo servicios afectados por el
   diff (excepción puntual autorizada por el operador; ver `verify_lab00.py`).

## Alternativas
* Añadir hilos/servidores al núcleo: viola «solo biblioteca estándar» y el verificador
  estático. Descartada.
* Escuchar en `0.0.0.0`: prohibido por las reglas de protección. Descartada.
* Guardar imágenes/vídeo del HUD en Git: prohibido (solo resúmenes JSON). Descartada.

## Consecuencias
La prueba física (cámara real, pesos aprobados, HUD en navegador o ventana, latencia con
segunda cámara) queda como `implementado_sin_verificar`; las pruebas sintéticas cubren
contrato, contadores, suspensión, HUD, buzones, filtros, destello, latencia, carriles, suelo,
sincronía, rondas, coreografía y validación.
