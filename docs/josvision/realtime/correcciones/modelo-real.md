# Modelo real

| Campo | Valor |
|---|---|
| Proveedor | `mediapipe-pose-server` (servidor, sin navegador) |
| Modelo | `pose_landmarker_lite` (float16 weights / float32 compute) |
| Ruta | `labs/josvision/src/josvision_lab/labui-assets/pose_landmarker_lite.task` |
| SHA256 | `59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a` (verificado `hash_ok=true`) |
| Licencia | Apache-2.0 (modelo autorizado del repositorio) |
| Entorno | venv propio `/root/.venvs/josvision-runtime` (mediapipe 1.5.0 + numpy/cv2/PIL) |
| Paquetes | instalados en `site-packages` del venv (fuera del checkout) |

## Sonda (`--real-model`)

| Escena | ok | status | inference p50 |
|---|---|---|---|
| synthetic (30 frames, patron) | true | `no_subject` x30 | ~33 ms |
| image_1 (`1.jpg`) | true | `degraded:body_cut` | ~123 ms |
| image_output (`output.jpg`) | true | `no_subject` | ~37 ms |

Resultado `PASS_PARCIAL`: el modelo real ejecuta en servidor; **no hay persona real** en las
escenas disponibles.

## Seguimiento humano

`human_tracking_status = BLOCKED_NO_AUTHORIZED_HUMAN_VIDEO`.
No se ha introducido ningun video de personas sin licencia/autorizacion. El banco de referencia
humana queda implementado como requisito y se activara cuando exista material autorizado
(procedencia, licencia, hash y anotaciones en `docs/`).

## Latencia fisica

`SIN MEDIR`. No se fabrica; el formulario de calibracion externa (`make_physical_calibration`)
exige camara/perfil/revision exactos, muestras >=20 y umbrales del perfil.
