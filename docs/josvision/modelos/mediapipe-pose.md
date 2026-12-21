# Ficha del proveedor de pose en el navegador — MediaPipe Pose (Pose Landmarker, lite)

**Estado:** descargado y fijado (sha256 verificado) para el **banco visual de `/rf/lab`**.
**No** sustituye a RTMPose ([rtmpose.md](rtmpose.md), puerta 1 PENDIENTE) ni valida precisión
de modelo: un esqueleto en la tarjeta prueba la interfaz y la postura observable.
Ver [ADR-0013](../../adr/0013-josvision-pose-en-el-navegador-para-el-banco-visual.md).

## 1. Identidad y procedencia

| Campo | Valor |
|---|---|
| Librería | `@mediapipe/tasks-vision` **1.5.0** (JavaScript/ES module + WASM SIMD) |
| Licencia | Apache-2.0 (LICENSE copiada en `labs/josvision/src/josvision_lab/labui-assets/`) |
| Modelo | `pose_landmarker_lite` (pose landmarker, float16, task v1) |
| Formato | `.task` (MediaPipe Task bundle, ~5,8 MB) |
| Ejecución | **en el navegador** (GPU si existe, si no CPU/WASM); ningún fotograma sale del navegador |
| Carpeta | `labs/josvision/src/josvision_lab/labui-assets/` (servida por `labui` en `/rf/lab/assets/pose/`) |
| Descarga | UNA vez, fijada y versionada; no hay CDN ni descargas en tiempo de ejecución |

| Archivo | Bytes | SHA-256 |
|---|---:|---|
| `vision_bundle.mjs` | 168 229 | `841243fae6e875aabc14ee1578edb8ca3eb718aaa2914685dedb9ad198a5e43e` |
| `vision_wasm_internal.js` | 345 233 | `67b4ad679449712b3711f2979a580f893980e05e6ccec74c89149094387ed8b4` |
| `vision_wasm_internal.wasm` | 13 793 926 | `19a52123f13011bc106556d5c40f5deda922e01220ebb9acca9b2c7292bd0122` |
| `pose_landmarker_lite.task` | 5 777 746 | `59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a` |
| `LICENSE` | 12 331 | `8707eef0533987efc5b155d64761eeb6e20793f50b9bd1a68dad1cf4719d0ed8` |

Origen: `https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-1.5.0.tgz` y
`https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task`.
`manifest.json` de la carpeta repite estos datos y `tests/test_labui_pose.py` los comprueba.

## 2. Puntos y lados

33 puntos MediaPipe. Los 17 del cuerpo se usan con los mismos nombres que `josvision.JOINTS`
(COCO-17): `nose, left_eye, right_eye, left_ear, right_ear, left_shoulder, right_shoulder,
left_elbow, right_elbow, left_wrist, right_wrist, left_hip, right_hip, left_knee, right_knee,
left_ankle, right_ankle` (índices 0, 2, 5, 7, 8, 11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28).

Los lados son **anatómicos** (el `left_*` de MediaPipe es el lado izquierdo de la persona). La
imagen del banco se ve en espejo: el brazo izquierdo de la persona aparece a la derecha de la
pantalla y su rótulo sigue siendo `IZQ`. Lo comprueban `check_bench_js.js` y la tarjeta PER-03.

## 3. Reglas de escena (idénticas en concepto a la ficha RTMPose)

Implementadas en `labs/josvision/src/josvision_lab/labui/bench.js` (`classifyScene`), con
`visibility` de MediaPipe como confianza:

| Estado | Motivo (`reason`) | Regla |
|---|---|---|
| `no_subject` | `no_subject` | No se detecta ninguna pose. |
| `degraded` | `multiple_persons` | Más de una pose (el modelo pide hasta 2). |
| `degraded` | `low_quality` | Persona detectada sin puntos fiables (q < 0,5) o calidad media < 0,5. |
| `degraded` | `body_cut` | Alto visible < 30 % del alto de la imagen **o** un punto visible a ≤ 2 % del borde. |
| `ok` | — | Una persona, puntos fiables y cuerpo dentro del encuadre. |

Punto fiable: `visibility >= 0.5`. Los no fiables se dibujan como anillo gris hueco y **no** se
inventan.

## 4. Límites y evidencia
* Es evidencia de **interfaz y postura observable**; no mide precisión del modelo ni latencia.
* `packages/josvision` no se modifica; el banco vive en `labs/josvision` (ADR-0013).
* Pruebas: `labs/josvision/tools/check_bench_js.js` (27 comprobaciones en node, sin navegador)
  y `labs/josvision/tests/test_labui_pose.py` (assets, sha256, servidor).
* Resumen versionado: `docs/josvision/evidencia/labui-pose.json`.
