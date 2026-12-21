# ADR-0017: Proveedor de pose real en servidor (MediaPipe autorizado) y RTMPose bloqueado

**Estado:** Aceptado · **Fecha:** 2026-12-21 · **Complementa:** ADR-0010, ADR-0013.

## Contexto
RT-04 exige un proveedor real de postura que funcione sin navegador. La ficha RTMPose
(`docs/josvision/modelos/rtmpose.md`) tiene los pesos pendientes de la puerta 1 (licencia).
En cambio, el repositorio ya contiene `pose_landmarker_lite.task` (Apache-2.0, sha256
fijado) usado por el banco visual. La política permite usar modelos ya autorizados y
prohíbe descargar pesos sin autorización.

## Decisión
1. `josvision_runtime.inference.MediaPipePoseProvider` ejecuta el modelo autorizado
   **en el servidor** con el extra `pose-mediapipe` (`mediapipe==1.5.0` + `numpy`) en un
   venv propio de JosVision (`/root/.venvs/josvision-runtime`), nunca en `motor/venv`.
   Verifica sha256 del `.task`; declara `is_real=True`, hash, versión, hardware y
   limitaciones. Mapea los 33 puntos a `JOINTS` con lados anatómicos y aplica las reglas
   de escena de la ficha MediaPipe (no inventa coordenadas).
2. `SimulatedPoseProvider` se mantiene para pruebas y banco, siempre `is_real=False`;
   nunca es fallback silencioso de un proveedor real.
3. `OnnxPoseProvider` (RTMPose) queda implementado pero **no disponible** con motivo
   explícito (`model_missing: puerta 1`), sin fallback; se activará al autorizar/fijar
   pesos.
4. Validación del proveedor real: sonda `tools/rt_real_model_probe.py` (carga, primera
   inferencia, p50/p95, estados, detección/no-detección honesta) y E2E de navegador con
   el banco WASM ya existente.

## Consecuencias
- Existe una ruta de percepción autónoma real verificada (`REAL_MODEL`) sin navegador;
  no se declara precisión ni rendimiento de modelo (sin toma etiquetada).
- `labs/josvision` no importa `mediapipe`: el proveedor vive en `josvision-runtime` y su
  import es perezoso; `packages/josvision` sigue sin dependencias.
- Dependencia operativa: instalar el extra en un venv propio (en este entorno requirió
  extraer `libegl1`/`libgles2` del `.deb` al venv por falta de librería de sistema; sin
  cambios globales del host).
- Riesgo abierto: la puerta 1 (RTMPose) sigue pendiente y se documenta como bloqueo.
