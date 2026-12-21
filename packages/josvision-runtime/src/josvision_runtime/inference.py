"""Proveedores de inferencia intercambiables (postura) para el motor autonomo.

Interfaz comun ``PoseProvider``. Cada proveedor declara su identidad completa
(nombre, version, modelo, hash, hardware, precision, articulaciones, capacidades,
limitaciones y disponibilidad). Los consumidores NUNCA dependen de indices
internos de un modelo: reciben articulaciones con los nombres de ``JOINTS``.

Reglas:
* Un proveedor no disponible falla de forma EXPLICITA (``ProviderUnavailableError``);
  nunca hay fallback silencioso a datos simulados.
* ``SimulatedPoseProvider`` se declara ``is_real=False`` en todos sus informes.
* El modelo MediaPipe Pose Landmarker (.task) ya esta autorizado en el repositorio
  (Apache-2.0, sha256 fijado) y se puede ejecutar en servidor con el extra
  ``josvision-runtime[pose-mediapipe]`` en un entorno propio.
* RTMPose/ONNX: sin pesos descargados (puerta 1 pendiente) => el proveedor
  existe pero declara ``available=False`` con el motivo exacto.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Mapping, Optional, Protocol, runtime_checkable

from .timing import US_PER_MS

JOINTS = (
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle",
)

# Indices de los 33 puntos de MediaPipe Pose para las 17 articulaciones de JOINTS.
MEDIAPIPE_INDEX = {
    "nose": 0, "left_eye": 2, "right_eye": 5, "left_ear": 7, "right_ear": 8,
    "left_shoulder": 11, "right_shoulder": 12, "left_elbow": 13, "right_elbow": 14,
    "left_wrist": 15, "right_wrist": 16, "left_hip": 23, "right_hip": 24,
    "left_knee": 25, "right_knee": 26, "left_ankle": 27, "right_ankle": 28,
}
# Orden COCO-17 que usan los modelos RTMPose (mismos nombres que JOINTS).
COCO_INDEX = {name: i for i, name in enumerate(JOINTS)}

POSE_LANDMARKER_LITE_SHA256 = (
    "59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a"
)

MIN_VISIBILITY = 0.5
MIN_BODY_HEIGHT = 0.30
BORDER_TOLERANCE = 0.02


class ProviderError(RuntimeError):
    code = "inference_failed"


class ProviderUnavailableError(ProviderError):
    code = "provider_unavailable"


class ProviderForbiddenError(ProviderError):
    code = "provider_forbidden"


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    version: str
    is_real: bool
    model: str
    model_version: str
    model_hash: str
    hardware: str
    precision: str
    input_size: Optional[tuple]
    joints: tuple
    capabilities: tuple
    limitations: tuple
    available: bool
    unavailable_reason: str = ""
    inference_time_note: str = "medido por el planificador (reloj monotono local)"

    def as_dict(self) -> dict:
        return {
            "name": self.name, "version": self.version, "is_real": self.is_real,
            "model": self.model, "model_version": self.model_version,
            "model_hash": self.model_hash, "hardware": self.hardware,
            "precision": self.precision, "input_size": list(self.input_size) if self.input_size else None,
            "joints": list(self.joints), "capabilities": list(self.capabilities),
            "limitations": list(self.limitations), "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "inference_time_note": self.inference_time_note,
        }


@dataclass(frozen=True)
class PoseOutput:
    """Resultado de una inferencia (sin identidad de fotograma: la anade el planificador)."""
    joints: dict                   # nombre -> {"x","y","visible","q"}
    status: str                    # ok | degraded | no_subject
    reason: str
    quality: float
    detected: bool
    provider: str
    is_real: bool
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class InferenceOutcome:
    """Resultado ya asociado a su fotograma por el planificador."""
    frame_id: str
    scope: str
    camera_id: str
    session_id: str
    generation: int
    seq: int
    t_origin_us: Optional[int]
    origin_clock: Optional[str]
    t_recv_us: int
    recv_clock: str
    pose: PoseOutput
    inference_started_us: int
    inference_completed_us: int
    provider_key: str

    @property
    def inference_us(self) -> int:
        return max(0, self.inference_completed_us - self.inference_started_us)

    @property
    def result_age_us(self) -> Optional[int]:
        if self.t_origin_us is None or self.origin_clock != self.recv_clock:
            return None
        return int(self.inference_completed_us) - int(self.t_origin_us)

    def as_dict(self) -> dict:
        return {
            "frame_id": self.frame_id, "scope": self.scope, "camera_id": self.camera_id,
            "session_id": self.session_id, "generation": self.generation, "seq": self.seq,
            "t_origin_us": self.t_origin_us, "origin_clock": self.origin_clock,
            "t_recv_us": self.t_recv_us, "recv_clock": self.recv_clock,
            "inference_started_us": self.inference_started_us,
            "inference_completed_us": self.inference_completed_us,
            "inference_us": self.inference_us, "provider_key": self.provider_key,
            "pose": {"status": self.pose.status, "reason": self.pose.reason,
                     "quality": self.pose.quality, "detected": self.pose.detected,
                     "provider": self.pose.provider, "is_real": self.pose.is_real,
                     "joints": self.pose.joints},
        }


@runtime_checkable
class PoseProvider(Protocol):
    def info(self) -> ProviderInfo: ...
    def warmup(self) -> dict: ...
    def infer(self, payload: bytes, width: int, height: int, fmt: str) -> PoseOutput: ...
    def close(self) -> None: ...


# --------------------------------------------------------------------------
# Reglas de escena (identicas a la ficha MediaPipe y a bench.js)
# --------------------------------------------------------------------------

def classify_scene(joints: Mapping[str, Mapping], *, persons: int,
                   min_visibility: float = MIN_VISIBILITY,
                   min_body_height: float = MIN_BODY_HEIGHT,
                   border_tolerance: float = BORDER_TOLERANCE) -> tuple[str, str, float]:
    """Devuelve (status, reason, mean_quality). Nunca inventa coordenadas."""
    if persons == 0 or not joints:
        return "no_subject", "no_subject", 0.0
    if persons > 1:
        return "degraded", "multiple_persons", 0.0
    visible = [j for j in joints.values()
               if j.get("visible") and j.get("x") is not None and j.get("y") is not None]
    if not visible:
        return "no_subject", "no_subject", 0.0
    mean_q = sum(float(j.get("q", 0.0)) for j in visible) / len(visible)
    reliable = [j for j in visible if float(j.get("q", 0.0)) >= min_visibility]
    if not reliable or mean_q < min_visibility:
        return "degraded", "low_quality", round(mean_q, 6)
    xs = [float(j["x"]) for j in reliable]
    ys = [float(j["y"]) for j in reliable]
    height = max(ys) - min(ys)
    touches = any(x <= border_tolerance or x >= 1 - border_tolerance or
                  y <= border_tolerance or y >= 1 - border_tolerance for x, y in zip(xs, ys))
    if height < min_body_height or touches:
        return "degraded", "body_cut", round(mean_q, 6)
    return "ok", "", round(mean_q, 6)


def _decode_to_rgb(payload: bytes, width: int, height: int, fmt: str):
    import numpy as np
    if fmt == "raw_rgb":
        arr = np.frombuffer(payload, dtype=np.uint8)
        if arr.size != width * height * 3:
            raise ProviderError(f"tamano raw_rgb incoherente: {arr.size} != {width*height*3}")
        return arr.reshape(height, width, 3).copy()
    if fmt == "raw_bgr":
        arr = np.frombuffer(payload, dtype=np.uint8)
        if arr.size != width * height * 3:
            raise ProviderError(f"tamano raw_bgr incoherente: {arr.size}")
        import cv2
        return cv2.cvtColor(arr.reshape(height, width, 3), cv2.COLOR_BGR2RGB)
    if fmt == "jpeg":
        import cv2
        arr = np.frombuffer(payload, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            raise ProviderError("JPEG no decodificable")
        return cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    raise ProviderError(f"formato de fotograma no soportado: {fmt}")


# --------------------------------------------------------------------------
# Proveedor simulado (nunca se presenta como real)
# --------------------------------------------------------------------------

class SimulatedPoseProvider:
    """Proveedor simulado determinista para pruebas funcionales y de latencia.

    ``is_real=False`` en todos los informes: sus resultados NO acreditan
    precision ni rendimiento real de IA.
    """

    def __init__(self, *, delay_ms: float = 0.0, delay_sequence_ms: Optional[tuple] = None,
                 fail_every: int = 0, no_subject_every: int = 0, quality: float = 0.9):
        self._delay_ms = float(delay_ms)
        self._delay_sequence = tuple(float(v) for v in delay_sequence_ms) if delay_sequence_ms else None
        self._fail_every = int(fail_every)
        self._no_subject_every = int(no_subject_every)
        self._quality = float(quality)
        self._calls = 0
        self._lock = threading.Lock()

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="simulated-pose", version="1.0", is_real=False,
            model="simulated", model_version="sim-1", model_hash="none",
            hardware="cpu", precision="n/a", input_size=None, joints=JOINTS,
            capabilities=("body.pose2d",),
            limitations=("proveedor simulado: no acredita IA real",),
            available=True,
        )

    def warmup(self) -> dict:
        return {"warmup_ms": 0.0, "note": "simulado"}

    def _pose_for(self, seq: int) -> dict:
        # Postura determinista: el brazo derecho sube y baja con el numero de fotograma.
        import math
        phase = (seq % 40) / 40.0
        raise_h = 0.10 + 0.25 * (1 + math.sin(phase * 2 * math.pi)) / 2
        base = {
            "nose": (0.50, 0.15), "left_eye": (0.49, 0.13), "right_eye": (0.51, 0.13),
            "left_ear": (0.47, 0.14), "right_ear": (0.53, 0.14),
            "left_shoulder": (0.42, 0.25), "right_shoulder": (0.58, 0.25),
            "left_elbow": (0.39, 0.38), "right_elbow": (0.61, 0.38),
            "left_wrist": (0.37, 0.50), "right_wrist": (0.63, 0.50 - raise_h),
            "left_hip": (0.44, 0.55), "right_hip": (0.56, 0.55),
            "left_knee": (0.44, 0.72), "right_knee": (0.56, 0.72),
            "left_ankle": (0.44, 0.90), "right_ankle": (0.56, 0.90),
        }
        joints = {}
        for name in JOINTS:
            x, y = base[name]
            joints[name] = {"x": round(x, 6), "y": round(y, 6), "visible": True,
                            "q": self._quality}
        return joints

    def infer(self, payload: bytes, width: int, height: int, fmt: str) -> PoseOutput:
        with self._lock:
            self._calls += 1
            call = self._calls
        delay = self._delay_ms
        if self._delay_sequence:
            delay = self._delay_sequence[(call - 1) % len(self._delay_sequence)]
        if delay > 0:
            time.sleep(delay / 1000.0)
        if self._fail_every and call % self._fail_every == 0:
            raise ProviderError("fallo simulado de inferencia")
        if self._no_subject_every and call % self._no_subject_every == 0:
            return PoseOutput(joints={}, status="no_subject", reason="no_subject", quality=0.0,
                              detected=False, provider="simulated-pose", is_real=False)
        joints = self._pose_for(call)
        status, reason, quality = classify_scene(joints, persons=1)
        return PoseOutput(joints=joints, status=status, reason=reason, quality=quality,
                          detected=True, provider="simulated-pose", is_real=False)

    def close(self) -> None:
        return None


# --------------------------------------------------------------------------
# Proveedor real: MediaPipe Pose Landmarker en servidor
# --------------------------------------------------------------------------

class MediaPipePoseProvider:
    """Pose Landmarker (lite) de MediaPipe en el SERVIDOR, sin navegador.

    Usa el modelo ya autorizado ``pose_landmarker_lite.task`` (Apache-2.0,
    sha256 fijado). Requiere el extra ``pose-mediapipe`` y un modelo local; en
    el entorno del repositorio se ejecuta en un venv exclusivo de JosVision.
    """

    def __init__(self, *, model_path: Optional[str] = None,
                 expected_sha256: str = POSE_LANDMARKER_LITE_SHA256,
                 num_poses: int = 2, min_visibility: float = MIN_VISIBILITY,
                 min_body_height: float = MIN_BODY_HEIGHT,
                 max_threads: int = 2):
        self.model_path = model_path
        self.expected_sha256 = expected_sha256
        self.num_poses = int(num_poses)
        self.min_visibility = float(min_visibility)
        self.min_body_height = float(min_body_height)
        self.max_threads = int(max_threads)
        self._lock = threading.Lock()
        self._landmarker = None
        self._mp = None
        self._version = ""
        self._model_hash = ""
        self._available = False
        self._reason = ""
        self._calls = 0
        self._load_ms: Optional[float] = None
        self._first_inference_ms: Optional[float] = None
        self._setup()

    # -- disponibilidad ------------------------------------------------------
    def _setup(self) -> None:
        if not self.model_path or not os.path.isfile(self.model_path):
            self._reason = "model_missing: falta el archivo .task de pose"
            return
        digest = hashlib.sha256()
        with open(self.model_path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        self._model_hash = digest.hexdigest()
        if self.expected_sha256 and self._model_hash != self.expected_sha256:
            self._reason = "model_hash_mismatch: el hash del modelo no coincide con el fijado"
            return
        try:
            import mediapipe as mp
            from mediapipe.tasks import python as mp_python
            from mediapipe.tasks.python import vision
        except Exception as exc:  # noqa: BLE001
            self._reason = f"dependency_missing: mediapipe ({type(exc).__name__})"
            return
        try:
            t0 = time.perf_counter()
            opts = vision.PoseLandmarkerOptions(
                base_options=mp_python.BaseOptions(model_asset_path=self.model_path),
                running_mode=vision.RunningMode.IMAGE,
                num_poses=self.num_poses,
                min_pose_detection_confidence=0.5,
                min_pose_presence_confidence=0.5,
                min_tracking_confidence=0.5,
            )
            self._landmarker = vision.PoseLandmarker.create_from_options(opts)
            self._load_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._mp = mp
            self._version = getattr(mp, "__version__", "unknown")
            self._available = True
        except Exception as exc:  # noqa: BLE001
            self._reason = f"model_load_failed: {type(exc).__name__}: {exc}"[:240]
            self._landmarker = None

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="mediapipe-pose-server", version=f"mediapipe-{self._version or 'n/a'}",
            is_real=True, model="pose_landmarker_lite",
            model_version="pose_landmarker_lite/float16/1",
            model_hash=self._model_hash or "unavailable", hardware="cpu (XNNPACK)",
            precision="float16 weights / float32 compute",
            input_size=None, joints=JOINTS, capabilities=("body.pose2d",),
            limitations=("hasta 2 poses; se exige una sola persona para escena valida",
                         "sin profundidad; coordenadas normalizadas en la imagen",
                         "ejecucion sincrona (CPU); no hay GPU asincrona"),
            available=self._available, unavailable_reason=self._reason,
        )

    def warmup(self) -> dict:
        if not self._available:
            raise ProviderUnavailableError(self._reason or "proveedor no disponible")
        import numpy as np
        blank = np.zeros((240, 320, 3), dtype=np.uint8)
        t0 = time.perf_counter()
        self._infer_rgb(blank)
        self._first_inference_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {"load_ms": self._load_ms, "first_inference_ms": self._first_inference_ms}

    def _infer_rgb(self, rgb):
        image = self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb)
        return self._landmarker.detect(image)

    def infer(self, payload: bytes, width: int, height: int, fmt: str) -> PoseOutput:
        if not self._available or self._landmarker is None:
            raise ProviderUnavailableError(self._reason or "proveedor no disponible")
        rgb = _decode_to_rgb(payload, width, height, fmt)
        with self._lock:
            self._calls += 1
            result = self._infer_rgb(rgb)
        poses = list(getattr(result, "pose_landmarks", None) or [])
        persons = len(poses)
        if persons == 0:
            return PoseOutput(joints={}, status="no_subject", reason="no_subject", quality=0.0,
                              detected=False, provider="mediapipe-pose-server", is_real=True,
                              raw={"persons": 0})
        lm = poses[0]
        joints = {}
        for name in JOINTS:
            idx = MEDIAPIPE_INDEX[name]
            if idx >= len(lm):
                joints[name] = {"x": None, "y": None, "visible": False, "q": 0.0}
                continue
            point = lm[idx]
            x = float(getattr(point, "x", 0.0))
            y = float(getattr(point, "y", 0.0))
            vis = float(getattr(point, "visibility", 0.0))
            q = round(min(1.0, max(0.0, vis)), 6)
            visible = q >= self.min_visibility and 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0
            if visible:
                joints[name] = {"x": round(x, 6), "y": round(y, 6), "visible": True, "q": q}
            else:
                joints[name] = {"x": None, "y": None, "visible": False, "q": q}
        status, reason, quality = classify_scene(
            joints, persons=persons, min_visibility=self.min_visibility,
            min_body_height=self.min_body_height)
        if status == "no_subject":
            joints = {}
        return PoseOutput(joints=joints, status=status, reason=reason, quality=quality,
                          detected=True, provider="mediapipe-pose-server", is_real=True,
                          raw={"persons": persons})

    def close(self) -> None:
        if self._landmarker is not None:
            try:
                self._landmarker.close()
            except Exception:  # noqa: BLE001
                pass
        self._landmarker = None


# --------------------------------------------------------------------------
# Proveedor ONNX RTMPose (pesos pendientes de la puerta 1)
# --------------------------------------------------------------------------

class OnnxPoseProvider:
    """Proveedor RTMPose ONNX (CPU). Sin pesos => no disponible, sin fallback."""

    def __init__(self, *, model_path: Optional[str] = None, config: Optional[dict] = None,
                 input_size: tuple = (192, 256), expected_sha256: Optional[str] = None):
        self.model_path = model_path
        self.config = dict(config or {})
        self.input_size = tuple(input_size)
        self.expected_sha256 = expected_sha256
        self._sess = None
        self._np = None
        self._cv2 = None
        self._input_name = None
        self._model_hash = ""
        self._available = False
        self._reason = ""
        self._calls = 0
        self._setup()

    def _setup(self) -> None:
        if not self.model_path or not os.path.isfile(self.model_path):
            self._reason = ("model_missing: pesos RTMPose no descargados "
                            "(puerta 1 pendiente de autorizacion de licencia)")
            return
        digest = hashlib.sha256()
        with open(self.model_path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        self._model_hash = digest.hexdigest()
        if self.expected_sha256 and self._model_hash != self.expected_sha256:
            self._reason = "model_hash_mismatch: sha256 distinto al fijado en evidencia"
            return
        try:
            import numpy as np
            import cv2
            import onnxruntime as ort
        except Exception as exc:  # noqa: BLE001
            self._reason = f"dependency_missing: onnxruntime/numpy/opencv ({type(exc).__name__})"
            return
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = max(1, min(2, int(self.config.get("intra_op_num_threads", 2))))
            self._sess = ort.InferenceSession(self.model_path, sess_options=opts,
                                              providers=["CPUExecutionProvider"])
            inputs = self._sess.get_inputs()
            if not inputs:
                raise RuntimeError("el modelo no declara entradas")
            self._input_name = inputs[0].name
            self._np, self._cv2 = np, cv2
            self._available = True
        except Exception as exc:  # noqa: BLE001
            self._reason = f"model_load_failed: {type(exc).__name__}: {exc}"[:240]
            self._sess = None

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="rtmpose-onnx", version="1.0", is_real=True, model="RTMPose-m (ONNX)",
            model_version="rtmpose-m/1", model_hash=self._model_hash or "unavailable",
            hardware="cpu", precision="float32", input_size=self.input_size, joints=JOINTS,
            capabilities=("body.pose2d",),
            limitations=("top-down: requiere recorte de persona para precision completa",
                         "ejecucion CPU sincrona"),
            available=self._available, unavailable_reason=self._reason,
        )

    def warmup(self) -> dict:
        if not self._available:
            raise ProviderUnavailableError(self._reason or "proveedor no disponible")
        t0 = time.perf_counter()
        self.infer(bytes(self.input_size[0] * self.input_size[1] * 3), self.input_size[0],
                   self.input_size[1], "raw_rgb")
        return {"first_inference_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

    def _preprocess(self, rgb):
        np, cv2 = self._np, self._cv2
        dw, dh = self.input_size
        resized = cv2.resize(rgb, (dw, dh), interpolation=cv2.INTER_LINEAR)
        arr = resized.astype(np.float32) / 255.0
        mean = np.array(self.config.get("mean", (0.485, 0.456, 0.406)), dtype=np.float32)
        std = np.array(self.config.get("std", (0.229, 0.224, 0.225)), dtype=np.float32)
        arr = (arr - mean) / std
        return np.ascontiguousarray(arr.transpose(2, 0, 1)[None, ...])

    def infer(self, payload: bytes, width: int, height: int, fmt: str) -> PoseOutput:
        if not self._available or self._sess is None:
            raise ProviderUnavailableError(self._reason or "proveedor no disponible")
        np = self._np
        self._calls += 1
        rgb = _decode_to_rgb(payload, width, height, fmt)
        tensor = self._preprocess(rgb)
        outputs = self._sess.run(None, {self._input_name: tensor})
        dw, dh = self.input_size
        n = len(JOINTS)
        pts = None
        if len(outputs) == 1:
            a = np.asarray(outputs[0], dtype=np.float32)
            while a.ndim > 2 and a.shape[0] == 1:
                a = a[0]
            if a.ndim == 2 and a.shape[0] >= n and a.shape[1] >= 2:
                pts = [(float(a[i, 0]), float(a[i, 1]),
                        float(a[i, 2]) if a.shape[1] > 2 else 0.5) for i in range(n)]
        elif len(outputs) >= 2:
            ax = np.asarray(outputs[0], dtype=np.float32)
            ay = np.asarray(outputs[1], dtype=np.float32)
            while ax.ndim > 2 and ax.shape[0] == 1:
                ax = ax[0]
            while ay.ndim > 2 and ay.shape[0] == 1:
                ay = ay[0]
            if ax.ndim == 2 and ay.ndim == 2 and ax.shape[0] >= n and ay.shape[0] >= n:
                pts = []
                for i in range(n):
                    ix = int(np.argmax(ax[i]))
                    iy = int(np.argmax(ay[i]))
                    x = min(float(dw), max(0.0, (ix + 0.5) / max(1, ax.shape[1]) * dw))
                    y = min(float(dh), max(0.0, (iy + 0.5) / max(1, ay.shape[1]) * dh))
                    ex = np.exp(ax[i] - float(ax[i].max()))
                    ey = np.exp(ay[i] - float(ay[i].max()))
                    q = float(ex.max() / ex.sum()) * float(ey.max() / ey.sum())
                    pts.append((x, y, float(min(1.0, max(0.0, q)))))
        if pts is None:
            raise ProviderError("salida ONNX no reconocida")
        joints = {}
        for name in JOINTS:
            idx = COCO_INDEX[name]
            x_in, y_in, score = pts[idx]
            q = float(min(1.0, max(0.0, score)))
            xn = x_in / dw
            yn = y_in / dh
            visible = q >= self.min_visibility() and 0.0 <= xn <= 1.0 and 0.0 <= yn <= 1.0
            joints[name] = ({"x": round(xn, 6), "y": round(yn, 6), "visible": True, "q": round(q, 6)}
                            if visible else {"x": None, "y": None, "visible": False, "q": round(q, 6)})
        status, reason, quality = classify_scene(joints, persons=1)
        if status == "no_subject":
            joints = {}
        return PoseOutput(joints=joints, status=status, reason=reason, quality=quality,
                          detected=bool(joints), provider="rtmpose-onnx", is_real=True)

    @staticmethod
    def min_visibility() -> float:
        return MIN_VISIBILITY

    def close(self) -> None:
        self._sess = None


# --------------------------------------------------------------------------
# Catalogo y fabrica
# --------------------------------------------------------------------------

def provider_catalog(model_path: Optional[str] = None,
                     mediapipe_model_path: Optional[str] = None) -> list[dict]:
    """Estado real de disponibilidad de cada proveedor, sin fallback implicito."""
    entries = []
    try:
        sim = SimulatedPoseProvider()
        entries.append(sim.info().as_dict())
    except Exception as exc:  # noqa: BLE001
        entries.append({"name": "simulated-pose", "available": False,
                        "unavailable_reason": str(exc)})
    mp = MediaPipePoseProvider(model_path=mediapipe_model_path)
    entries.append(mp.info().as_dict())
    mp.close()
    onnx = OnnxPoseProvider(model_path=model_path)
    entries.append(onnx.info().as_dict())
    onnx.close()
    return entries


def build_provider(kind: str, **kwargs):
    """Fabrica de proveedores. Un proveedor desconocido es un error explicito."""
    if kind == "simulated":
        return SimulatedPoseProvider(**kwargs)
    if kind == "mediapipe":
        return MediaPipePoseProvider(**kwargs)
    if kind == "onnx":
        return OnnxPoseProvider(**kwargs)
    raise ProviderError(f"proveedor desconocido: {kind!r}")
