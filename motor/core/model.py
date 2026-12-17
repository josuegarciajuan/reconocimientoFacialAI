"""Modelo de visión: singleton de InsightFace (buffalo_l) + dataclass Face.

Carga una sola instancia de FaceAnalysis (RetinaFace det_10g + ArcFace w600k_r50)
y expone `analyze(img)` -> list[Face].
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Optional

import numpy as np

_lock = threading.Lock()
_apps: dict[tuple[int, int], object] = {}
_ort_patched = False


@dataclass
class Face:
    bbox: tuple[int, int, int, int]          # x1, y1, x2, y2
    det_score: float
    embedding: np.ndarray                    # 512-d, L2-normalizado
    pose: tuple[float, float, float]         # (yaw, pitch, roll) en grados
    landmarks: Optional[np.ndarray] = None   # (106, 2) si está disponible
    kps: Optional[np.ndarray] = None         # (5, 2) landmarks de detección (para re-embedding SR)
    # Norma del embedding ArcFace antes de normalizar ("faceness"): baja con
    # nuca/oclusión/OSD. None si el modelo no expone el vector crudo.
    emb_norm: Optional[float] = None

    @property
    def yaw(self) -> float:
        return self.pose[0]

    @property
    def pitch(self) -> float:
        return self.pose[1]

    @property
    def roll(self) -> float:
        return self.pose[2]


def _ort_session_options():
    """SessionOptions con tope de hilos para CADA sesión ONNX.

    Sin esto, cada sesión de `buffalo_l` usa por defecto un pool intra-op del
    tamaño de cores físicos (10) y un proceso acaba con ~50 hilos; con varios
    procesos del motor a la vez la máquina entra en sobresuscripción (runqueue
    ~50 sobre 10 cores, ~79k cambios de contexto/s). El tope NO cambia el
    resultado numérico, solo la paralelización interna de las operaciones.
    """
    import onnxruntime as ort

    from .threads import ort_interop_threads, ort_threads

    so = ort.SessionOptions()
    so.intra_op_num_threads = ort_threads()
    so.inter_op_num_threads = ort_interop_threads()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    # 3 = solo errores: silencia los avisos de forma dinámica del detector a 1280.
    so.log_severity_level = 3
    return so


def ort_providers():
    """Providers de ORT según RF_ORT_PROVIDER (auto|cpu|openvino).

    OpenVINO EP sobre Xeon (AVX-512/VNNI) acelera RetinaFace/ArcFace ~2,3x con
    salidas numéricamente equivalentes (medido: coseno de embeddings 1.000000 y
    diff máx ~1e-5). `num_of_threads` acota sus hilos al mismo presupuesto que el
    resto (RF_ORT_THREADS); a 1280 el tope apenas cambia el rendimiento.
    "auto" (default): OpenVINO si el runtime lo ofrece, si no CPU. Para revertir
    sin tocar código: RF_ORT_PROVIDER=cpu.
    """
    from .threads import ort_threads

    try:
        import onnxruntime as ort
        available = ort.get_available_providers()
    except Exception:  # noqa: BLE001
        available = []
    cpu = ["CPUExecutionProvider"]
    mode = os.environ.get("RF_ORT_PROVIDER", "auto").strip().lower()
    if mode == "cpu":
        return cpu
    if "OpenVINOExecutionProvider" not in available:
        return cpu
    opts = {"device_type": "CPU_FP32", "num_of_threads": str(ort_threads())}
    # Caché de modelo COMPILADO de OpenVINO: sin ella, cada proceso recompila las
    # 5 sesiones de buffalo_l. Como procesa_video es un proceso nuevo POR VÍDEO,
    # pagaba ~20 s de compilación en cada uno (medido en prod). Con cache_dir,
    # los procesos siguientes reutilizan los blobs (~1-2 s). El directorio vive en
    # motor/models/ (gitignored). Configurable con RF_OV_CACHE_DIR.
    cache_dir = os.environ.get("RF_OV_CACHE_DIR") or os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "motor", "models", "ov_cache"))
    try:
        os.makedirs(cache_dir, exist_ok=True)
        opts["cache_dir"] = cache_dir
    except OSError:
        pass
    ov = [("OpenVINOExecutionProvider", opts), "CPUExecutionProvider"]
    return ov if mode in ("auto", "openvino", "ov", "") else cpu


def _patch_ort_sessions() -> None:
    """Inyecta `sess_options` en todas las sesiones que crea insightface.

    insightface 0.7.3 NO propaga `sess_options`: `model_zoo.get_model` solo
    reenvía `providers`/`provider_options` al `InferenceSession`, así que el
    tope de hilos hay que inyectarlo aquí. Idempotente y tolerante: si el
    parche no aplica (otra versión de insightface), se sigue funcionando igual
    que antes (solo se pierde la optimización).
    """
    global _ort_patched
    if _ort_patched:
        return
    _ort_patched = True
    try:
        from insightface.model_zoo import model_zoo as _mz

        _orig_get_model = _mz.ModelRouter.get_model

        def _get_model(self, **kwargs):
            kwargs.setdefault("sess_options", _ort_session_options())
            return _orig_get_model(self, **kwargs)

        _mz.ModelRouter.get_model = _get_model
    except Exception:  # noqa: BLE001
        pass


def _build_app(det_size: tuple[int, int]):
    from insightface.app import FaceAnalysis

    _patch_ort_sessions()
    app = FaceAnalysis(name="buffalo_l", providers=ort_providers())
    app.prepare(ctx_id=0, det_size=det_size)
    return app


def get_app(det_size: tuple[int, int] = (640, 640)):
    """FaceAnalysis cacheado POR det_size (una instancia por tamaño de detección).

    El coste de detección depende del det_size: los frames completos de cámara
    (1080p) se analizan con `Config.det_size` (1280) y los crops pequeños de
    cara con `Config.crop_det_size` (640), sin que un proceso cargue dos apps
    a no ser que realmente use ambos tamaños.
    """
    global _apps
    key = tuple(det_size)
    app = _apps.get(key)
    if app is not None:
        return app
    with _lock:
        if key not in _apps:
            _apps[key] = _build_app(det_size)
        return _apps[key]


def _to_face(f) -> Face:
    bbox = tuple(int(round(float(v))) for v in f.bbox)
    emb = np.asarray(f.normed_embedding, dtype=np.float32)
    pose = tuple(float(v) for v in f.pose)
    lm = None
    try:
        if getattr(f, "landmark_2d_106", None) is not None:
            lm = np.asarray(f.landmark_2d_106, dtype=np.float32)
    except Exception:
        lm = None
    kps = None
    try:
        if getattr(f, "kps", None) is not None:
            kps = np.asarray(f.kps, dtype=np.float32)
    except Exception:
        kps = None
    emb_norm = None
    try:
        raw = getattr(f, "embedding", None)
        if raw is not None:
            emb_norm = float(np.linalg.norm(np.asarray(raw, dtype=np.float32)))
    except Exception:
        emb_norm = None
    return Face(bbox=bbox, det_score=float(f.det_score), embedding=emb, pose=pose,
                landmarks=lm, kps=kps, emb_norm=emb_norm)


def analyze(img: np.ndarray, det_size: tuple[int, int] = (640, 640), min_score: float = 0.5) -> list[Face]:
    """Detecta caras y devuelve sus embeddings normalizados (una sola pasada)."""
    app = get_app(det_size)
    faces = app.get(img)
    return [_to_face(f) for f in faces if float(f.det_score) >= min_score]


def reembed_face(img: np.ndarray, kps: np.ndarray) -> np.ndarray | None:
    """Embedding ArcFace sobre `img` alineando con los 5 landmarks `kps`.

    Usado por SR-before-embedding (superres.enhance_embedding): el recorte ya
    super-resuelto se pasa al modelo de RECONOCIMIENTO directamente (sin volver
    a detectar, que es donde el SR de Real-ESRGAN confundía a RetinaFace) con
    los keypoints escalados del crop original. Devuelve el embedding L2-
    normalizado, o None si no hay modelo de reconocimiento disponible.
    """
    app = get_app()
    rec = app.models.get("recognition")
    if rec is None:
        return None
    try:
        from insightface.app.common import Face as IFace
        f = IFace()
        f.kps = np.asarray(kps, dtype=np.float32)
        emb = rec.get(img, f)
        emb = np.asarray(emb, dtype=np.float32).flatten()
        n = float(np.linalg.norm(emb))
        if n < 1e-9:
            return None
        return emb / n
    except Exception:  # noqa: BLE001
        return None
