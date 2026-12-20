# Ficha del modelo de pose — RTMPose-m (ONNX, CPU)

**Estado:** ficha preparada; **pesos NO descargados** (puerta de parada 1: aprobación de licencia
por Josué). Los campos marcados «pendiente de verificación» se completan al descargar y
comprobar el sha256; no se presume ningún valor.

## 1. Identidad y procedencia

| Campo | Valor |
|---|---|
| Familia / variante prevista | RTMPose-m (top-down, 17 puntos COCO) · MMPose / mmpose model zoo |
| Formato de ejecución | ONNX, CPU (`onnxruntime` con `CPUExecutionProvider`) |
| Repositorio de origen | `open-mmlab/mmpose` (configs `rtmpose/body_2d_keypoint`) |
| Licencia del código | Apache-2.0 (verificar en el repositorio) |
| Licencia de los pesos | **PENDIENTE DE APROBACIÓN (puerta 1)** — verificar la licencia declarada por el modelo concreto antes de descargar |
| URL exacta del archivo | pendiente de verificación |
| SHA-256 de los pesos | **pendiente de verificación** (se anota aquí y en `evidencia/lab01-1.json` tras la descarga) |
| Tamaño del archivo | pendiente de verificación |
| Versión de `onnxruntime` | la instalada en el venv propio `josvision-lab[pose]` (CPU); anotar versión exacta en el informe de humo |
| Python / venv | venv PROPIO de JosVision; **prohibido** `motor/venv` y el Python del sistema |

**Única descarga permitida del proyecto:** estos pesos, y solo tras la aprobación explícita
de la licencia (puerta 1). No se descarga ningún otro artefacto.

## 2. Entrada y preprocesado (valores a contrastar con la config del modelo)

| Campo | Valor previsto en `profiles/lab01.json` |
|---|---|
| Tamaño de entrada | `(192, 256)` (ancho × alto) |
| Orden de canales | RGB (`channel_order="rgb"`) |
| Normalización | `mean=(0.485, 0.456, 0.406)`, `std=(0.229, 0.224, 0.225)`, escala `/255` (ImageNet) |
| Geometría | recorte opcional → escala uniforme → relleno centrado (`FrameGeometry`, invertible) |
| Valor de relleno | 114 (gris), igual en los 3 canales |
| Decodificación | SimCC (`simcc_x`, `simcc_y`, `split_ratio=2.0`) o salida `(K,3)`; ver `providers/pose_onnx.py` |

`channel_order`, media/desviación y decodificación **deben confirmarse** contra la config
oficial del modelo descargado; si difieren, se corrige `profiles/lab01.json` (versión nueva)
y se repite la prueba de humo.

## 3. Mapeo a `JOINTS` (lados anatómicos)

RTMPose COCO-17 usa el mismo orden de nombres que `josvision.JOINTS`:

`nose, left_eye, right_eye, left_ear, right_ear, left_shoulder, right_shoulder,
left_elbow, right_elbow, left_wrist, right_wrist, left_hip, right_hip, left_knee,
right_knee, left_ankle, right_ankle`.

Los lados son **anatómicos** (persona de frente: su hombro izquierdo cae a la derecha de la
imagen). El proveedor mapea cada nombre a su índice COCO explícito (`COCO_INDEX`) y no
invierte la imagen. Prueba: `tests/test_lab01_pose_provider.py` (punto sintético a la
derecha de la imagen => `left_shoulder`).

## 4. Criterio de rechazo de escena

`status="degraded"` con motivo (nunca coordenadas inventadas):

| Motivo | Regla |
|---|---|
| `multiple_persons` | más de una caja de persona (si el backend las aporta) |
| `body_cut` | altura del cuerpo visible < 30 % del alto de la imagen **o** algún punto visible toca el borde (tolerancia 2 %) |
| `low_quality` | calidad media de los puntos visibles < 0,5 |
| `no_subject` | sin puntos visibles (estado `no_subject`, `joints` vacío) |

## 5. Procedencia, aislamiento y coste

- El proveedor vive en `labs/josvision/src/josvision_lab/providers/` (**fuera** de
  `packages/josvision`, que no cambia y sigue siendo solo biblioteca estándar). Ver ADR-0010.
- Dependencia opcional `josvision-lab[pose]` (no la instala el laboratorio base).
- `JOSVISION_FORBID_PROVIDER=1` impide instanciar el proveedor; `onnxruntime` no se importa
  al cargar el módulo.
- Modelo ausente ⇒ `ModelUnavailableError` explícito al abrir.
- Una llamada a `infer` cuenta una inferencia (`calls`).

## 6. Evidencia pendiente (se completa tras la puerta 1)

1. sha256 y licencia verificados.
2. Humo sobre 10 fotogramas de la toma A: cobertura de 17 puntos con q ≥ 0,5 (umbral de
   aceptación fijado por Josué **antes** de ver A, puerta 3), tiempo de inferencia CPU por
   fotograma p50/p95, escala de cuerpo y `status`/motivo por fotograma.
3. Revisión visual de un fotograma con esqueleto: la muñeca derecha anatómica debe quedar
   en el lado izquierdo de la imagen si la persona está de frente.
