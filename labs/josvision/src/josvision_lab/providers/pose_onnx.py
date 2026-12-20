"""Proveedor de postura RTMPose (ONNX, CPU) — opcional, fuera del núcleo.

Reglas de esta pieza (LAB01.1/LAB01.2):
* No se importa ``onnxruntime`` al cargar el módulo: solo dentro del backend real.
* ``JOSVISION_FORBID_PROVIDER=1`` prohíbe instanciar/ejecutar el proveedor.
* Modelo ausente => error explícito al abrir (``ModelUnavailableError``), nunca fallo silencioso.
* Una llamada a ``infer`` = una inferencia (contador ``calls``).
* Mapeo COCO-17 -> ``JOINTS`` con lados ANATÓMICOS (persona de frente: su hombro
  izquierdo cae a la derecha de la imagen; un espejo es solo presentación).
* Escena inadecuada => ``status="degraded"`` con motivo (``multiple_persons``,
  ``body_cut``, ``low_quality``) o ``no_subject``; nunca coordenadas inventadas.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional, Protocol

from josvision import JOINTS, Joint

from .geometry import FrameGeometry, frame_geometry

# Orden COCO-17 que usan los modelos RTMPose (mmpose). Los nombres coinciden con JOINTS
# y los lados son anatómicos (los mismos que el contrato josvision.obs/1).
COCO17 = (
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle",
)
# Índice que debe tener cada nombre en la salida del modelo (contrato explícito).
COCO_INDEX = {name: i for i, name in enumerate(COCO17)}

# Conectividad para la copia de revisión (pares de nombres de JOINTS).
SKELETON_EDGES = (
    ("nose", "left_eye"), ("nose", "right_eye"),
    ("left_eye", "left_ear"), ("right_eye", "right_ear"),
    ("left_shoulder", "right_shoulder"),
    ("left_shoulder", "left_elbow"), ("left_elbow", "left_wrist"),
    ("right_shoulder", "right_elbow"), ("right_elbow", "right_wrist"),
    ("left_shoulder", "left_hip"), ("right_shoulder", "right_hip"),
    ("left_hip", "right_hip"),
    ("left_hip", "left_knee"), ("left_knee", "left_ankle"),
    ("right_hip", "right_knee"), ("right_knee", "right_ankle"),
)


class ProviderForbiddenError(RuntimeError):
    """Se intentó usar el proveedor con JOSVISION_FORBID_PROVIDER activo."""


class ModelUnavailableError(RuntimeError):
    """No hay pesos/runtime del proveedor; debe fallar al abrir, no en silencio."""


@dataclass(frozen=True)
class Frame:
    """Fotograma opaco para el proveedor (p. ej. ndarray BGR) con su tamaño (w, h)."""
    image: object
    size: tuple


@dataclass(frozen=True)
class RawKeypoints:
    """Salida normalizada del backend en coordenadas de la ENTRADA del modelo."""
    points: tuple                    # ((x, y, score), ...) en píxeles de la entrada
    person_boxes: tuple = ()         # cajas opcionales (x0,y0,x1,y1) si hay detector


@dataclass(frozen=True)
class PoseEstimate:
    """Resultado de una inferencia (sin depender de ``onnxruntime``)."""
    joints: dict                     # nombre -> Joint (normalizado en el original)
    quality: float                   # calidad media de los puntos visibles
    status: str                      # ok | degraded | no_subject
    reason: str                      # "" | multiple_persons | body_cut | low_quality | no_subject
    calls: int = 0
    geometry: Optional[dict] = field(default=None)


class PoseBackend(Protocol):
    def infer(self, frame: Frame, geom: FrameGeometry, config: dict) -> RawKeypoints: ...


class OnnxRuntimeBackend:
    """Backend real (importa numpy/cv2/onnxruntime de forma perezosa)."""

    def __init__(self, model_path: str, config: dict):
        # Importaciones perezosas: nunca al importar este módulo.
        try:
            import numpy as np  # noqa: F401
            import cv2  # noqa: F401
            import onnxruntime as ort
        except Exception as exc:  # noqa: BLE001
            raise ModelUnavailableError(
                "faltan dependencias del extra josvision-lab[pose] (onnxruntime/numpy/opencv): "
                + repr(exc)
            ) from exc
        if not os.path.isfile(model_path):
            raise ModelUnavailableError(f"no existe el archivo de pesos: {model_path}")
        try:
            # Límite de hilos del laboratorio: nunca más de 2 hilos intra-op (no competir con el motor).
            opts = ort.SessionOptions()
            try:
                threads = int(config.get("intra_op_num_threads", 2))
            except Exception:  # noqa: BLE001
                threads = 2
            opts.intra_op_num_threads = max(1, min(2, threads))
            self._sess = ort.InferenceSession(model_path, sess_options=opts,
                                              providers=["CPUExecutionProvider"])
        except Exception as exc:  # noqa: BLE001
            raise ModelUnavailableError(f"no se pudo cargar el modelo ONNX: {exc}") from exc
        self._np = np
        self._cv2 = cv2
        self._config = dict(config)
        inputs = self._sess.get_inputs()
        if not inputs:
            raise ModelUnavailableError("el modelo ONNX no declara entradas")
        self._input_name = inputs[0].name
        self._input_shape = tuple(inputs[0].shape)
        self.output_names = [o.name for o in self._sess.get_outputs()]

    def preprocess(self, frame: Frame, geom: FrameGeometry):
        np, cv2 = self._np, self._cv2
        img = frame.image
        x0, y0, x1, y1 = (int(round(v)) for v in geom.crop)
        crop = img[y0:y1, x0:x1]
        rw, rh = geom.resized_size
        resized = cv2.resize(crop, (rw, rh), interpolation=cv2.INTER_LINEAR)
        dw, dh = geom.dst_size
        canvas = np.full((dh, dw, 3), 114, dtype=np.uint8)
        px, py = geom.pad
        canvas[py:py + rh, px:px + rw] = resized
        if str(self._config.get("channel_order", "rgb")).lower() == "rgb":
            canvas = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
        arr = canvas.astype(np.float32) / 255.0
        mean = np.array(self._config.get("mean", (0.485, 0.456, 0.406)), dtype=np.float32)
        std = np.array(self._config.get("std", (0.229, 0.224, 0.225)), dtype=np.float32)
        arr = (arr - mean) / std
        return np.ascontiguousarray(arr.transpose(2, 0, 1)[None, ...])

    def infer(self, frame: Frame, geom: FrameGeometry, config: dict) -> RawKeypoints:
        np = self._np
        tensor = self.preprocess(frame, geom)
        outputs = self._sess.run(None, {self._input_name: tensor})
        return self._decode(outputs, geom, config)

    def _decode(self, outputs, geom: FrameGeometry, config: dict) -> RawKeypoints:
        """Decodifica salidas RTMPose: SimCC (simcc_x, simcc_y) o keypoints (K,3)."""
        np = self._np
        dw, dh = geom.dst_size
        split_ratio = float(config.get("simcc_split_ratio", 2.0))
        n = len(COCO17)
        # Caso 1: salida única con coordenadas+score (1,K,3) o (K,3).
        if len(outputs) == 1:
            a = np.asarray(outputs[0], dtype=np.float32)
            while a.ndim > 2 and a.shape[0] == 1:
                a = a[0]
            if a.ndim == 2 and a.shape[0] >= n and a.shape[1] >= 2:
                pts = tuple((float(a[i, 0]), float(a[i, 1]), float(a[i, 2]) if a.shape[1] > 2 else 0.5) for i in range(n))
                return RawKeypoints(points=pts)
        # Caso 2: SimCC: dos salidas (1,K,Lx) y (1,K,Ly) con logits por bin.
        if len(outputs) >= 2:
            a = np.asarray(outputs[0], dtype=np.float32)
            b = np.asarray(outputs[1], dtype=np.float32)
            while a.ndim > 2 and a.shape[0] == 1:
                a = a[0]
            while b.ndim > 2 and b.shape[0] == 1:
                b = b[0]
            if a.ndim == 2 and b.ndim == 2 and a.shape[0] >= n and b.shape[0] >= n:
                pts = []
                for i in range(n):
                    ix = int(np.argmax(a[i]))
                    iy = int(np.argmax(b[i]))
                    # Coordenada en píxeles de la entrada (SimCC con split_ratio).
                    x = min(float(dw), max(0.0, (ix + 0.5) / max(1, a.shape[1]) * dw))
                    y = min(float(dh), max(0.0, (iy + 0.5) / max(1, b.shape[1]) * dh))
                    q = _softmax_max(a[i]) * _softmax_max(b[i])
                    pts.append((x, y, float(min(1.0, max(0.0, q)))))
                return RawKeypoints(points=tuple(pts))
        raise ModelUnavailableError(
            "salida ONNX no reconocida (se esperaba (1,17,3) o SimCC x/y); "
            f"formas={[getattr(o, 'shape', None) for o in outputs]}"
        )


def _softmax_max(logits) -> float:
    import math
    m = float(max(logits))
    s = sum(math.exp(float(v) - m) for v in logits)
    return 1.0 / s if s > 0 else 0.0


def assess_scene(joints: dict, frame_size, *, min_body_height: float = 0.30,
                 min_mean_q: float = 0.5, border_tol: float = 0.02,
                 person_boxes: tuple = ()) -> tuple:
    """Aplica el criterio de rechazo de LAB01.1. Devuelve ``(status, reason, quality)``."""
    if person_boxes and len(person_boxes) > 1:
        return "degraded", "multiple_persons", 0.0
    visible = [j for j in joints.values() if j.visible and j.x is not None and j.y is not None]
    if not visible:
        return "no_subject", "no_subject", 0.0
    quality = sum(j.q for j in visible) / len(visible)
    if quality < min_mean_q:
        return "degraded", "low_quality", round(quality, 6)
    xs = [j.x for j in visible]
    ys = [j.y for j in visible]
    height = max(ys) - min(ys)
    if height < min_body_height:
        return "degraded", "body_cut", round(quality, 6)
    # Persona cortada: algún punto visible toca el borde del encuadre.
    if (min(xs) <= border_tol or max(xs) >= 1.0 - border_tol or
            min(ys) <= border_tol or max(ys) >= 1.0 - border_tol):
        return "degraded", "body_cut", round(quality, 6)
    return "ok", "", round(quality, 6)


class PoseProvider:
    """Proveedor de postura. ``backend`` inyectable para pruebas sin onnxruntime."""

    PROVIDER_NAME = "rtmpose-onnx"

    def __init__(self, model_path: Optional[str] = None, *, config: Optional[dict] = None,
                 backend: Optional[PoseBackend] = None, input_size=None,
                 min_visible_q: Optional[float] = None, min_body_height: Optional[float] = None,
                 min_mean_q: Optional[float] = None):
        if os.environ.get("JOSVISION_FORBID_PROVIDER"):
            raise ProviderForbiddenError("proveedor de pose prohibido por JOSVISION_FORBID_PROVIDER")
        cfg = dict(config or {})
        self.config = cfg
        self.input_size = tuple(input_size or cfg.get("input_size") or (192, 256))
        self.min_visible_q = float(min_visible_q if min_visible_q is not None else cfg.get("min_visible_q", 0.05))
        self.min_body_height = float(min_body_height if min_body_height is not None else cfg.get("min_body_height", 0.30))
        self.min_mean_q = float(min_mean_q if min_mean_q is not None else cfg.get("min_mean_q", 0.5))
        self.channel_order = str(cfg.get("channel_order", "rgb")).lower()
        self.calls = 0
        if backend is not None:
            self._backend = backend
        else:
            if not model_path:
                raise ModelUnavailableError("falta model_path para el proveedor ONNX")
            self._backend = OnnxRuntimeBackend(model_path, cfg)

    def infer(self, frame: Frame) -> PoseEstimate:
        if os.environ.get("JOSVISION_FORBID_PROVIDER"):
            raise ProviderForbiddenError("proveedor de pose prohibido por JOSVISION_FORBID_PROVIDER")
        self.calls += 1
        src_size = tuple(frame.size)
        geom = frame_geometry(src_size, self.input_size)
        raw = self._backend.infer(frame, geom, self.config)
        pts = tuple(raw.points or ())
        # Mapeo explícito: cada nombre de COCO17 toma SU índice (lados anatómicos).
        joints: dict = {}
        for name in JOINTS:
            idx = COCO_INDEX[name]
            if idx >= len(pts):
                joints[name] = Joint(None, None, False, 0.0)
                continue
            x_in, y_in, score = pts[idx]
            q = float(min(1.0, max(0.0, score)))
            xn, yn = geom.from_input(float(x_in), float(y_in))
            visible = q >= self.min_visible_q and geom.in_source(xn, yn)
            if visible:
                joints[name] = Joint(round(xn, 6), round(yn, 6), True, round(q, 6))
            else:
                joints[name] = Joint(None, None, False, round(q, 6))
        if not pts or all(not j.visible for j in joints.values()):
            return PoseEstimate(joints={}, quality=0.0, status="no_subject",
                                reason="no_subject", calls=self.calls, geometry=geom.as_dict())
        status, reason, quality = assess_scene(
            joints, src_size, min_body_height=self.min_body_height,
            min_mean_q=self.min_mean_q, person_boxes=tuple(getattr(raw, "person_boxes", ()) or ()),
        )
        if status == "no_subject":
            return PoseEstimate(joints={}, quality=0.0, status="no_subject", reason=reason,
                                calls=self.calls, geometry=geom.as_dict())
        return PoseEstimate(joints=joints, quality=quality, status=status, reason=reason,
                            calls=self.calls, geometry=geom.as_dict())

    def info(self) -> dict:
        return {
            "provider": self.PROVIDER_NAME, "input_size": list(self.input_size),
            "channel_order": self.channel_order, "min_visible_q": self.min_visible_q,
            "scene": {"min_body_height": self.min_body_height, "min_mean_q": self.min_mean_q},
            "calls": self.calls,
        }
