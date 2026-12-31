#!/usr/bin/env python3
"""RF V4.9 — Captura HQ HISTÓRICA real sobre búfer comprimido del main.

Arquitectura (política única para TODAS las cámaras del inventario dinámico,
sin listas por cámara, sin pilotos, sin A/B):

    RTSP principal --FFmpegPacketTap (-c copy, sin decode)--> CompressedRingBuffer
                                                                    │
    detección en substream ──▶ PassRequest INMUTABLE ──────────────┘
                                     │
                              MainHistoryService
                              ├─ dedupe por request_id/session_key
                              ├─ ventana [first_ts - pre, last_ts + post]
                              ├─ snapshot_decodificable (keyframe anterior)
                              ├─ decode bajo demanda (semáforo global)
                              ├─ detección/asociación con geometría calibrada
                              ├─ elección del MEJOR original real
                              └─ entrega 1 candidato hq_confirm al worker

Principios (no negociables):

- El stream principal se mantiene como flujo comprimido en un búfer temporal;
  NO se decodifica de forma permanente ni se abre una sesión RTSP nueva por
  pase: la petición recupera paquetes que YA estaban en el búfer.
- No se inventa identidad: si falta keyframe, ventana, geometría o asociación
  única, se rechaza con motivo exacto y no se confirma.
- El JPEG entregado es el original principal nativo (o un recorte nativo
  derivado de él). Nunca upscaling ni reconstrucción generativa.
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import math
import os
import queue
import threading
import time
import uuid

MB = 1024 * 1024

# Ventana mínima dura (V4.9): la retención debe soportar cola de inferencia y
# la demora aceptada (20-30 s). Nunca se recorta a los 7 s heredados de retro.
MIN_WINDOW_S = 30.0
DEFAULT_WINDOW_S = 45.0
DEFAULT_MAX_WINDOW_S = 60.0
DEFAULT_PRE_S = 1.0
DEFAULT_POST_S = 2.5
DEFAULT_MAX_DECODE = 2
DEFAULT_MAX_FRAMES = 120
DEFAULT_CLOCK_TOL_S = 0.9
DEFAULT_PER_CAMERA_BUDGET_MB = 64


# ---------------------------------------------------------------------------
# Normalización del tamaño de detector y resultado TIPADO del analizador.
#
# V4.9 tenía un defecto funcional crítico: el worker guardaba
# `det_size_high=(1280, 1280)` (tupla) y el analizador histórico hacía
# `int((1280, 1280))` -> TypeError, atrapado por `except Exception: return []`,
# de modo que el detector NUNCA se ejecutaba y toda imagen parecía "sin caras".
# ---------------------------------------------------------------------------

class InvalidDetectorSize(ValueError):
    """Tamaño de detector inválido (no coercible sin ambigüedad)."""


def normalize_detector_size(value) -> tuple[int, int]:
    """Normaliza det_size/det_size_low/det_size_high a (w, h) validado.

    Acepta int (cuadrado) o tuple/list de 2 enteros positivos. Rechaza bool,
    cadenas, None, negativos/cero y secuencias de longitud != 2. Nunca ejecuta
    `int(tuple)`.
    """
    if value is None or isinstance(value, bool):
        raise InvalidDetectorSize(f"det_size inválido: {value!r}")

    def _as_int(x):
        if isinstance(x, bool) or x is None:
            raise InvalidDetectorSize(f"det_size inválido: {value!r}")
        if isinstance(x, int):
            return x
        if hasattr(x, "__index__"):  # numpy entero
            return int(x)
        raise InvalidDetectorSize(f"det_size no entero: {value!r}")

    if isinstance(value, int):
        w = h = value
    elif isinstance(value, (tuple, list)) and len(value) == 2:
        w = _as_int(value[0])
        h = _as_int(value[1])
    else:
        raise InvalidDetectorSize(f"det_size inválido: {value!r}")
    w = int(w)
    h = int(h)
    if w <= 0 or h <= 0:
        raise InvalidDetectorSize(f"det_size no positivo: {value!r}")
    return (w, h)


def detector_size_scalar(value) -> int:
    """Tamaño cuadrado escalar; rechaza (w, h) no cuadrado explícitamente."""
    w, h = normalize_detector_size(value)
    if w != h:
        raise InvalidDetectorSize(f"detector no cuadrado no soportado: {w}x{h}")
    return w


# Estados tipados del analizador histórico.
DETECTOR_OK_FACES = "detector_ok_faces"
DETECTOR_OK_EMPTY = "detector_ok_empty"
DETECTOR_INVALID_CONFIG = "detector_invalid_config"
DETECTOR_UNAVAILABLE = "detector_unavailable"
DETECTOR_TIMEOUT = "detector_timeout"
DETECTOR_IPC_ERROR = "detector_ipc_error"
DETECTOR_INVALID_FRAME = "detector_invalid_frame"
DETECTOR_MODEL_ERROR = "detector_model_error"
DETECTOR_INTERNAL_ERROR = "detector_internal_error"
_DETECTOR_ERROR_STATES = frozenset({
    DETECTOR_INVALID_CONFIG, DETECTOR_UNAVAILABLE, DETECTOR_TIMEOUT,
    DETECTOR_IPC_ERROR, DETECTOR_INVALID_FRAME, DETECTOR_MODEL_ERROR,
    DETECTOR_INTERNAL_ERROR,
})


def is_detector_error(status) -> bool:
    return str(status) in _DETECTOR_ERROR_STATES


def detector_outcome(faces=None, status=None, error=None, det_size=None,
                     elapsed_s=None) -> dict:
    """Resultado TIPADO del analizador; nunca confunde error con vacío."""
    faces_list = list(faces or [])
    if status is None:
        status = DETECTOR_OK_FACES if faces_list else DETECTOR_OK_EMPTY
    return {
        "status": str(status),
        "faces": faces_list,
        "error": (str(error) if error is not None else None),
        "det_size": (list(det_size) if isinstance(det_size, (tuple, list))
                     else det_size),
        "elapsed_s": (round(float(elapsed_s), 4)
                      if elapsed_s is not None else None),
    }


# ---------------------------------------------------------------------------
# Configuración global (os.environ > .env > default)
# ---------------------------------------------------------------------------

def _env(nombre: str):
    raw = os.environ.get(nombre)
    if raw is not None:
        return raw
    try:
        from motor.core.env import load_env
        return load_env(None).get(nombre)
    except Exception:  # noqa: BLE001
        return None


def _env_bool(nombre: str, defecto: bool) -> bool:
    raw = _env(nombre)
    if raw is None or str(raw).strip() == "":
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _env_float(nombre: str, defecto: float) -> float:
    raw = _env(nombre)
    try:
        return float(raw) if raw is not None and str(raw).strip() != "" else float(defecto)
    except (TypeError, ValueError):
        return float(defecto)


def _env_int(nombre: str, defecto: int) -> int:
    raw = _env(nombre)
    try:
        return int(float(raw)) if raw is not None and str(raw).strip() != "" else int(defecto)
    except (TypeError, ValueError):
        return int(defecto)


def history_enabled() -> bool:
    return _env_bool("RF_HQ_HISTORY", False)


@dataclasses.dataclass
class HistoryConfig:
    enabled: bool = False
    window_s: float = DEFAULT_WINDOW_S
    max_window_s: float = DEFAULT_MAX_WINDOW_S
    pre_s: float = DEFAULT_PRE_S
    post_s: float = DEFAULT_POST_S
    max_decode: int = DEFAULT_MAX_DECODE
    budget_mb: int = 0
    max_frames: int = DEFAULT_MAX_FRAMES
    clock_tol_s: float = DEFAULT_CLOCK_TOL_S
    tap_reconnect_s: float = 2.0
    require_geometry: bool = True
    shadow: bool = False
    min_retention_s: float = MIN_WINDOW_S
    max_queue: int = 64
    decode_timeout_s: float = 20.0
    post_wait_max_s: float = 4.0
    # V4.10 (AC06): extrapolación máxima (s) de la trayectoria al tiempo del
    # frame histórico. Más allá se rechaza (bounded extrapolation).
    association_max_extrap_s: float = 2.0
    # V4.10 (AC05): TTL de la caché NEGATIVA de geometría (reintenta calibrar).
    geometry_negative_ttl_s: float = 60.0
    # V4.10 (AC08): estado durable de peticiones (FSM/ACK). Vacío = en memoria.
    ledger_path: str = ""
    # V4.10 (AC03): espera máxima del tail del main (RTSP con retardo de
    # buffering) antes de expirar la ventana; reintentos no bloqueantes.
    tail_wait_max_s: float = 30.0
    # V4.12: tope de peticiones vivas (en cola o resolviéndose). Al superarlo
    # se descarta la más vieja para que la cola no crezca sin límite (102
    # pendientes de 108 admitidas en oficina el 30-dic).
    max_pending: int = 48
    # V4.12: edad máxima de la ventana al resolver. Si ya pasó, no se decodifica
    # (el consumo la descartaría por `stale`).
    max_age_s: float = 300.0
    # V4.12: filas terminales que el ledger durable retiene. El ledger se
    # serializa entero cada vez que cambia (hasta 1/s); con 2048 filas eran
    # 2,2 MB de JSON por guardado. 128 conserva de sobra el dedupe/ack tardío.
    ledger_max_terminal: int = 128

    @classmethod
    def from_env(cls, *, cameras: int = 0) -> "HistoryConfig":
        window = max(MIN_WINDOW_S, _env_float("RF_HQ_HISTORY_WINDOW_S",
                                              DEFAULT_WINDOW_S))
        max_window = max(window, _env_float("RF_HQ_HISTORY_MAX_WINDOW_S",
                                            DEFAULT_MAX_WINDOW_S))
        pre = max(0.0, _env_float("RF_HQ_HISTORY_PRE_S", DEFAULT_PRE_S))
        post = max(0.0, _env_float("RF_HQ_HISTORY_POST_S", DEFAULT_POST_S))
        budget_mb = max(0, _env_int("RF_HQ_HISTORY_BUDGET_MB", 0))
        return cls(
            enabled=history_enabled(),
            window_s=window,
            max_window_s=max_window,
            pre_s=pre,
            post_s=post,
            max_decode=max(1, _env_int("RF_HQ_HISTORY_MAX_DECODE",
                                       DEFAULT_MAX_DECODE)),
            budget_mb=budget_mb,
            max_frames=max(1, _env_int("RF_HQ_HISTORY_MAX_FRAMES",
                                       DEFAULT_MAX_FRAMES)),
            clock_tol_s=max(0.05, _env_float("RF_HQ_HISTORY_CLOCK_TOL_S",
                                             DEFAULT_CLOCK_TOL_S)),
            tap_reconnect_s=max(0.2, _env_float(
                "RF_HQ_HISTORY_TAP_RECONNECT_S", 2.0)),
            require_geometry=_env_bool("RF_HQ_HISTORY_REQUIRE_GEOMETRY", True),
            shadow=_env_bool("RF_HQ_HISTORY_SHADOW", False),
            max_queue=max(4, _env_int("RF_HQ_HISTORY_MAX_QUEUE", 64)),
            decode_timeout_s=max(1.0, _env_float(
                "RF_HQ_HISTORY_DECODE_TIMEOUT_S", 20.0)),
            post_wait_max_s=max(0.0, _env_float(
                "RF_HQ_HISTORY_POST_WAIT_MAX_S", 4.0)),
            ledger_path=str(_env("RF_HQ_HISTORY_LEDGER_PATH") or "").strip(),
            tail_wait_max_s=max(0.0, _env_float(
                "RF_HQ_HISTORY_TAIL_WAIT_MAX_S", 30.0)),
            max_pending=max(4, _env_int("RF_HQ_HISTORY_MAX_PENDING", 48)),
            max_age_s=max(0.0, _env_float("RF_HQ_HISTORY_MAX_AGE_S", 300.0)),
            ledger_max_terminal=max(16, _env_int(
                "RF_HQ_LEDGER_MAX_TERMINAL", 128)),
        )

    def budget_por_camara(self, cameras: int) -> int:
        """Presupuesto del búfer comprimido por cámara (bytes)."""
        n = max(1, int(cameras or 1))
        if self.budget_mb > 0:
            return max(4 * MB, int(self.budget_mb * MB) // n)
        return DEFAULT_PER_CAMERA_BUDGET_MB * MB


# ---------------------------------------------------------------------------
# Estructuras inmutables
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class TrackSample:
    ts: float
    bbox_norm: tuple[float, float, float, float]
    det_score: float = 0.0
    frame_idx: int = 0

    def to_dict(self) -> dict:
        return {"ts": float(self.ts),
                "bbox_norm": [float(v) for v in self.bbox_norm],
                "det_score": float(self.det_score),
                "frame_idx": int(self.frame_idx)}


@dataclasses.dataclass(frozen=True)
class PassRequest:
    """Petición INMUTABLE de ventana histórica por pase (nunca se muta)."""
    request_id: str
    local_id: int
    camera_id: str
    event_id: str
    session_key: str
    track_id: str
    first_ts: float
    last_ts: float
    frame_idx: int
    frame_sha256: str
    frame_bytes: int
    ref_size: tuple[int, int] | None
    roi_norm: tuple[float, float, float, float] | None
    samples: tuple[TrackSample, ...]
    source: str = "analysis"
    window_start: float | None = None
    window_end: float | None = None
    request_wall: float | None = None
    geometry_key: str = ""

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "local_id": int(self.local_id),
            "camera_id": self.camera_id,
            "event_id": self.event_id,
            "session_key": self.session_key,
            "track_id": self.track_id,
            "first_ts": float(self.first_ts),
            "last_ts": float(self.last_ts),
            "frame_idx": int(self.frame_idx),
            "frame_sha256": self.frame_sha256,
            "frame_bytes": int(self.frame_bytes),
            "ref_size": ([int(v) for v in self.ref_size]
                         if self.ref_size is not None else None),
            "roi_norm": ([float(v) for v in self.roi_norm]
                         if self.roi_norm is not None else None),
            "samples": [s.to_dict() for s in self.samples],
            "source": self.source,
            "window_start": (float(self.window_start)
                             if self.window_start is not None else None),
            "window_end": (float(self.window_end)
                           if self.window_end is not None else None),
            "request_wall": (float(self.request_wall)
                             if self.request_wall is not None else None),
            "geometry_key": self.geometry_key,
        }


@dataclasses.dataclass(frozen=True)
class HistoryFrame:
    camera_id: str
    local_id: int
    capture_ts: float
    capture_mono: float
    pts: float | None
    clock_uncertainty_s: float | None
    jpeg: bytes
    width: int
    height: int
    packet_seq: int | None
    keyframe_seq: int | None
    codec: str
    source_size: tuple[int, int]
    association: dict
    faces: tuple[dict, ...] = ()
    request_id: str = ""
    event_id: str = ""
    session_key: str = ""
    track_id: str = ""
    window_start: float | None = None
    window_end: float | None = None
    crop_roi: tuple[float, float, float, float] | None = None
    crop_px: tuple[int, int, int, int] | None = None
    sha256: str = ""
    treatment: str = "original"
    score: float = 0.0
    face_bbox: tuple[float, float, float, float] | None = None
    frame_source_kind: str = "native_decoded_frame"
    source_jpeg_sha256: str = ""
    # V4.11: cobertura de la ventana del bucle comprimido ("completa"/"parcial")
    # y motivo exacto si fue parcial (hueco/head/keyframe). Nunca se oculta.
    window_coverage: str = "completa"
    window_reason: str = ""
    # Lote aditivo de originales diversos de la misma pista (best incluido).
    # Cada entrada es un dict serializable con jpeg/capture_ts/original_id; el
    # primer elemento coincide con el candidato único histórico.
    recovery_members: tuple = ()

    def to_dict(self) -> dict:
        return {
            "source_kind": "hq_history",
            "frame_source_kind": self.frame_source_kind,
            "source_jpeg_sha256": self.source_jpeg_sha256,
            "camera_id": self.camera_id,
            "local_id": int(self.local_id),
            "capture_ts": float(self.capture_ts),
            "capture_mono": float(self.capture_mono),
            "pts": (float(self.pts) if self.pts is not None else None),
            "clock_uncertainty_s": (float(self.clock_uncertainty_s)
                                    if self.clock_uncertainty_s is not None
                                    else None),
            "width": int(self.width),
            "height": int(self.height),
            "packet_seq": (int(self.packet_seq)
                           if self.packet_seq is not None else None),
            "keyframe_seq": (int(self.keyframe_seq)
                             if self.keyframe_seq is not None else None),
            "codec": self.codec,
            "source_size": [int(v) for v in self.source_size],
            "association": dict(self.association),
            "faces": [dict(f) for f in self.faces],
            "request_id": self.request_id,
            "event_id": self.event_id,
            "session_key": self.session_key,
            "track_id": self.track_id,
            "window_start": (float(self.window_start)
                             if self.window_start is not None else None),
            "window_end": (float(self.window_end)
                           if self.window_end is not None else None),
            "crop_roi": ([float(v) for v in self.crop_roi]
                         if self.crop_roi is not None else None),
            "crop_px": ([int(v) for v in self.crop_px]
                        if self.crop_px is not None else None),
            "sha256": self.sha256,
            "bytes": len(self.jpeg or b""),
            "treatment": self.treatment,
            "score": round(float(self.score), 4),
            "face_bbox": ([float(v) for v in self.face_bbox]
                          if self.face_bbox is not None else None),
            "window_coverage": str(self.window_coverage or "completa"),
            "window_reason": str(self.window_reason or ""),
        }


# ---------------------------------------------------------------------------
# Geometría sub→main (calibración global, sin listas por cámara)
# ---------------------------------------------------------------------------

def _aspect(size) -> float:
    w, h = float(size[0]), float(size[1])
    return (w / h) if h > 0 else 0.0


def _geom_key(sub_size, main_size, method: str) -> str:
    return (f"{int(sub_size[0])}x{int(sub_size[1])}->"
            f"{int(main_size[0])}x{int(main_size[1])}:{method}")


def declares_same_framing(source_profile) -> bool:
    """¿La fuente DECLARA que substream y main comparten encuadre?

    AC05: el mismo aspect ratio NO demuestra el mismo encuadre (dos streams
    16:9 pueden tener distinto FOV/crop). Solo se acepta escala pura cuando la
    fuente/capacidades lo declaran explícitamente con su motivo.
    """
    if isinstance(source_profile, dict):
        return (bool(source_profile.get("same_framing"))
                and bool(str(source_profile.get("basis") or "").strip()))
    if isinstance(source_profile, str):
        return source_profile.strip() in (
            "same_framing", "same_channel_same_fov")
    if isinstance(source_profile, (list, tuple, set)):
        return "same_framing" in {str(v) for v in source_profile}
    return False


def calibrar_geometria(sub_size, main_size, *, sub_jpeg: bytes | None = None,
                       main_jpeg: bytes | None = None,
                       source_profile=None,
                       min_inliers: int = 12) -> dict | None:
    """Calibración automática y global sub→main (sin listas de cámaras).

    - Escala pura: SOLO si la fuente declara que comparte encuadre
      (``declares_same_framing``). Mismo aspect por sí solo NO basta.
    - En cualquier otro caso, con un par de imágenes contemporáneas: homografía
      validada por inliers espacialmente distribuidos, error de reproyección
      bajo y homografía no degenerada (determinante y área coherentes).
    - Si no hay calibración fiable: ``None`` (el llamador NO inventa ROI).
    """
    try:
        sw, sh = float(sub_size[0]), float(sub_size[1])
        dw, dh = float(main_size[0]), float(main_size[1])
    except (TypeError, ValueError, IndexError):
        return None
    if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0:
        return None
    if int(sw) == int(dw) and int(sh) == int(dh):
        # Misma resolución exacta: la transformación identidad es demostrable
        # sin asumir encuadre (caso MJPEG nativo / mismo stream sub=main).
        return {
            "sx": 1.0, "sy": 1.0, "ox": 0.0, "oy": 0.0,
            "method": "scale", "validated": True, "error_px": 0.0,
            "inliers": 0, "key": _geom_key(sub_size, main_size, "scale"),
            "profile_basis": "misma_resolucion",
        }
    # Con par de imágenes contemporáneas se intenta primero homografía real
    # (encuadre/crop distintos o iguales). Si no se valida, solo entonces se
    # admite escala pura con capacidad declarada y mismo aspect.
    if sub_jpeg and main_jpeg:
        g = _calibrar_homografia(sub_size, main_size, sub_jpeg, main_jpeg,
                                 min_inliers=min_inliers)
        if g is not None:
            return g
    if declares_same_framing(source_profile):
        # Misma fuente/canal (mismo campo de visión). Si el aspect coincide es
        # escala uniforme; si no (p. ej. Dahua substream 704x576 anamórfico vs
        # main 1920x1080) es escala anisótropa: sx y sy por eje. Antes se
        # rechazaban estas cámaras por aspect y su HQ quedaba siempre
        # "geometria_desconocida" (22/22 en oficina, 28-dic).
        same_aspect = (abs(_aspect(sub_size) - _aspect(main_size))
                       <= 0.01 * _aspect(main_size))
        return {
            "sx": dw / sw, "sy": dh / sh, "ox": 0.0, "oy": 0.0,
            "method": "scale" if same_aspect else "scale_anisotropo",
            "validated": True, "error_px": 0.0,
            "inliers": 0,
            "key": _geom_key(sub_size, main_size,
                             "scale" if same_aspect else "scale_anisotropo"),
            "profile_basis": (source_profile.get("basis")
                              if isinstance(source_profile, dict)
                              else str(source_profile or "same_framing")),
        }
    return None


def _calibrar_homografia(sub_size, main_size, sub_jpeg, main_jpeg, *,
                         min_inliers: int = 12) -> dict | None:
    """Homografía validada (inliers distribuidos, error bajo, no degenerada)."""
    try:
        sw, sh = float(sub_size[0]), float(sub_size[1])
        dw, dh = float(main_size[0]), float(main_size[1])
    except (TypeError, ValueError, IndexError):
        return None
    try:
        import cv2
        import numpy as np
    except Exception:  # noqa: BLE001
        return None
    try:
        a = cv2.imdecode(np.frombuffer(sub_jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
        b = cv2.imdecode(np.frombuffer(main_jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
        if a is None or b is None:
            return None
        orb = cv2.ORB_create(nfeatures=1500)
        ka, da = orb.detectAndCompute(a, None)
        kb, db = orb.detectAndCompute(b, None)
        if da is None or db is None or len(ka) < 4 or len(kb) < 4:
            return None
        bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        matches = bf.match(da, db)
        if len(matches) < 4:
            return None
        src = np.float32([ka[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
        dst = np.float32([kb[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
        H, mask = cv2.findHomography(src, dst, cv2.RANSAC, 4.0)
        if H is None or mask is None:
            return None
        inliers = int(mask.sum())
        if inliers < int(min_inliers):
            return None
        inlier_mask = mask.ravel().astype(bool)
        pts = src[inlier_mask].reshape(-1, 2)
        dst_in = dst[inlier_mask].reshape(-1, 2)
        Hf = np.asarray(H, dtype=np.float64)
        if not bool(np.all(np.isfinite(Hf))):
            return None
        det = float(np.linalg.det(Hf[:2, :2]))
        if not math.isfinite(det) or abs(det) < 1e-6:
            return None
        a_bbox = np.ptp(pts, axis=0)
        b_bbox = np.ptp(dst_in, axis=0)
        if (a_bbox[0] < 0.15 * a.shape[1] or a_bbox[1] < 0.15 * a.shape[0]
                or b_bbox[0] < 0.15 * b.shape[1]
                or b_bbox[1] < 0.15 * b.shape[0]):
            return None
        proj = cv2.perspectiveTransform(
            pts.reshape(-1, 1, 2).astype(np.float64), Hf)
        if proj is None:
            return None
        err = float(np.mean(np.linalg.norm(
            proj.reshape(-1, 2) - dst_in, axis=1)))
        if not math.isfinite(err) or err > 8.0:
            return None
        corners = np.asarray([[[0.0, 0.0]], [[sw, 0.0]], [[sw, sh]],
                              [[0.0, sh]]], dtype=np.float64)
        pc = cv2.perspectiveTransform(corners, Hf)
        if pc is None or not bool(np.all(np.isfinite(pc))):
            return None
        pc = pc.reshape(-1, 2)
        if (pc[:, 0].min() < -0.1 * dw or pc[:, 0].max() > 1.1 * dw
                or pc[:, 1].min() < -0.1 * dh
                or pc[:, 1].max() > 1.1 * dh):
            return None
        return {
            "homography": Hf.tolist(), "method": "homography",
            "validated": True, "inliers": inliers, "error_px": round(err, 3),
            "key": _geom_key(sub_size, main_size, "homography"),
            "profile_basis": "homography_validada",
        }
    except Exception:  # noqa: BLE001
        return None


def map_roi_a_main(roi_norm, geometry, sub_size, main_size) -> tuple | None:
    """Mapea una ROI normalizada del substream a ROI normalizada del main."""
    if roi_norm is None or geometry is None:
        return None
    try:
        sw, sh = float(sub_size[0]), float(sub_size[1])
        dw, dh = float(main_size[0]), float(main_size[1])
        x1, y1, x2, y2 = (float(v) for v in roi_norm)
        if "homography" in geometry:
            import numpy as np
            H = np.asarray(geometry["homography"], dtype=np.float64)
            corners = np.asarray(
                [[[x1 * sw, y1 * sh], [x2 * sw, y1 * sh],
                  [x2 * sw, y2 * sh], [x1 * sw, y2 * sh]]],
                dtype=np.float64)
            proj = cv2_perspective(corners, H).reshape(-1, 2)
            if proj is None:
                return None
            mx1, my1 = float(proj[:, 0].min()), float(proj[:, 1].min())
            mx2, my2 = float(proj[:, 0].max()), float(proj[:, 1].max())
        else:
            sx = float(geometry.get("sx", 1.0))
            sy = float(geometry.get("sy", 1.0))
            ox = float(geometry.get("ox", 0.0))
            oy = float(geometry.get("oy", 0.0))
            mx1 = x1 * sw * sx + ox
            my1 = y1 * sh * sy + oy
            mx2 = x2 * sw * sx + ox
            my2 = y2 * sh * sy + oy
        nx1 = max(0.0, min(1.0, min(mx1, mx2) / dw))
        ny1 = max(0.0, min(1.0, min(my1, my2) / dh))
        nx2 = max(0.0, min(1.0, max(mx1, mx2) / dw))
        ny2 = max(0.0, min(1.0, max(my1, my2) / dh))
        if nx2 - nx1 < 1e-4 or ny2 - ny1 < 1e-4:
            return None
        return (nx1, ny1, nx2, ny2)
    except Exception:  # noqa: BLE001
        return None


def cv2_perspective(points, H):
    """perspectiveTransform sin exigir cv2 en tiempo de importación."""
    try:
        import cv2
        return cv2.perspectiveTransform(points, H)
    except Exception:  # noqa: BLE001
        return None


class GeometryStore:
    """Caché de calibración estable por cámara; se invalida si cambia el perfil.

    V4.10 (AC05): la caché NEGATIVA (calibración fallida) ya NO es permanente:
    tiene TTL (``negative_ttl_s``) y se reintenta la calibración al expirar.
    Además se invalida por perfil/resolución (key_base) y por reconexión
    (``invalidate`` llamado desde ``notify_reconnect``).
    """

    def __init__(self, *, calibration_fn=None, clock=None,
                 negative_ttl_s: float = 60.0):
        self._lock = threading.RLock()
        self._cache: dict[str, dict] = {}
        self.calibration_fn = calibration_fn
        self.clock = clock or time.time
        self.negative_ttl_s = max(0.0, float(negative_ttl_s))
        self.calibrados = 0
        self.invalidaciones = 0
        self.negative_retries = 0

    def get(self, camera_id: str, sub_size, main_size, *,
            sub_jpeg: bytes | None = None, main_jpeg: bytes | None = None,
            profile_sig: str = "", source_profile=None) -> dict | None:
        cid = str(camera_id)
        proof_sig = ("1" if declares_same_framing(source_profile) else "0")
        key_base = (f"{int(sub_size[0])}x{int(sub_size[1])}->"
                    f"{int(main_size[0])}x{int(main_size[1])}:"
                    f"{profile_sig}:{proof_sig}")
        with self._lock:
            cur = self._cache.get(cid)
            if cur is not None:
                if cur.get("key_base") == key_base:
                    geom0 = cur.get("geometry")
                    if geom0 is not None:
                        return geom0
                    # Caché negativa con TTL: reintentar tras expirar.
                    age = float(self.clock()) - float(cur.get("ts") or 0.0)
                    if age < self.negative_ttl_s:
                        return None
                    self._cache.pop(cid, None)
                    self.invalidaciones += 1
                    self.negative_retries += 1
                else:
                    # Cambió resolución/crop/perfil → invalidar.
                    self._cache.pop(cid, None)
                    self.invalidaciones += 1
        fn = self.calibration_fn or calibrar_geometria
        try:
            geom = fn(sub_size, main_size, sub_jpeg=sub_jpeg,
                      main_jpeg=main_jpeg, source_profile=source_profile)
        except TypeError:
            # Compatibilidad con calibradores inyectados de firma antigua.
            try:
                geom = fn(sub_size, main_size, sub_jpeg=sub_jpeg,
                          main_jpeg=main_jpeg)
            except Exception:  # noqa: BLE001
                geom = None
        except Exception:  # noqa: BLE001
            geom = None
        with self._lock:
            self._cache[cid] = {"key_base": key_base, "geometry": geom,
                                "ts": self.clock()}
            if geom is not None:
                self.calibrados += 1
        return geom

    def set(self, camera_id: str, sub_size, main_size, geometry: dict | None,
            *, profile_sig: str = "") -> None:
        key_base = (f"{int(sub_size[0])}x{int(sub_size[1])}->"
                    f"{int(main_size[0])}x{int(main_size[1])}:{profile_sig}")
        with self._lock:
            self._cache[str(camera_id)] = {
                "key_base": key_base, "geometry": geometry,
                "ts": self.clock()}
            if geometry is not None:
                self.calibrados += 1

    def invalidate(self, camera_id: str) -> None:
        with self._lock:
            if self._cache.pop(str(camera_id), None) is not None:
                self.invalidaciones += 1

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def stats(self) -> dict:
        with self._lock:
            return {
                "camaras_en_cache": len(self._cache),
                "calibrados": self.calibrados,
                "invalidaciones": self.invalidaciones,
                "negative_retries": self.negative_retries,
                "negative_ttl_s": self.negative_ttl_s,
                "keys": {cid: (v.get("geometry") or {}).get("key")
                         for cid, v in self._cache.items()},
            }


# ---------------------------------------------------------------------------
# Asociación pase ↔ cara (segura: unique | ambiguous | unknown | none)
# ---------------------------------------------------------------------------

def _iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    ua = max(0.0, (ax2 - ax1)) * max(0.0, (ay2 - ay1))
    ub = max(0.0, (bx2 - bx1)) * max(0.0, (by2 - by1))
    denom = ua + ub - inter
    return (inter / denom) if denom > 0 else 0.0


def interpolar_roi(samples, t: float, *,
                   max_extrap_s: float = 2.0) -> tuple | None:
    """V4.10 (AC06): ROI normalizada en el instante ``t`` interpolando la
    trayectoria (``TrackSample``).

    - Interpolación lineal entre muestras que rodean ``t``.
    - Extrapolación ACOTADA: antes de la primera / después de la última muestra
      solo hasta ``max_extrap_s``; si no, devuelve ``None`` (sin cobertura
      temporal -> no se asocia: nunca se inventa la posición de otra persona).
    """
    ss = sorted((s for s in (samples or []) if s is not None),
                key=lambda s: float(s.ts))
    if not ss:
        return None
    t = float(t)
    if len(ss) == 1:
        if abs(t - float(ss[0].ts)) > max_extrap_s:
            return None
        return tuple(float(v) for v in ss[0].bbox_norm)
    if t <= float(ss[0].ts):
        if (float(ss[0].ts) - t) > max_extrap_s:
            return None
        return tuple(float(v) for v in ss[0].bbox_norm)
    if t >= float(ss[-1].ts):
        if (t - float(ss[-1].ts)) > max_extrap_s:
            return None
        return tuple(float(v) for v in ss[-1].bbox_norm)
    for a, b in zip(ss, ss[1:]):
        ta, tb = float(a.ts), float(b.ts)
        if ta <= t <= tb:
            if tb - ta <= 1e-9:
                return tuple(float(v) for v in b.bbox_norm)
            w = (t - ta) / (tb - ta)
            return tuple(
                float(a.bbox_norm[i]) * (1.0 - w) + float(b.bbox_norm[i]) * w
                for i in range(4))
    return tuple(float(v) for v in ss[-1].bbox_norm)


def asociar_cara(pass_req: PassRequest, faces: list, main_size,
                 geometry: dict | None, *, require_geometry: bool = True,
                 iou_min: float = 0.05, t: float | None = None,
                 max_extrap_s: float = 2.0) -> dict:
    """Asocia las caras del frame principal al pase de forma inequívoca.

    - 0 caras → state="none" (face_not_found), no confirma.
    - 1 asociación inequívoca → state="unique".
    - >1 possibility → state="ambiguous", no confirma.
    - geometría ausente con require_geometry → state="unknown", no confirma.
    Nunca se asigna una cara por estar "cerca" de otra pista.
    """
    faces = [f for f in (faces or []) if f is not None]
    if not faces:
        return {"state": "none", "face_index": None, "method": "",
                "error_px": None, "candidates": 0,
                "reason": "face_not_found", "mapped_roi": None}
    # V4.10 (AC06): si hay tiempo del frame y trayectoria, interpolar la ROI
    # al instante histórico con extrapolación acotada (nunca la última muestra
    # fija como si valiera para cualquier instante). Sin cobertura temporal ->
    # unknown (no se asocia a otra persona).
    track_used = False
    roi = None
    if t is not None and pass_req.samples:
        roi = interpolar_roi(pass_req.samples, t,
                             max_extrap_s=max_extrap_s)
        if roi is None:
            return {"state": "unknown", "face_index": None, "method": "",
                    "error_px": None, "candidates": len(faces),
                    "reason": "track_sin_cobertura_temporal",
                    "mapped_roi": None}
        track_used = True
    if roi is None:
        roi = pass_req.roi_norm
    if roi is None and pass_req.samples:
        roi = pass_req.samples[-1].bbox_norm
    if roi is None:
        return {"state": "unknown", "face_index": None, "method": "",
                "error_px": None, "candidates": 0,
                "reason": "roi_desconocida", "mapped_roi": None}
    sub_size = pass_req.ref_size
    if sub_size is None or len(sub_size) < 2:
        sub_size = main_size  # misma fuente si no hay tamaño de análisis
    if geometry is None:
        if require_geometry:
            return {"state": "unknown", "face_index": None, "method": "",
                    "error_px": None, "candidates": len(faces),
                    "reason": "geometria_desconocida", "mapped_roi": None}
        # Sin geometría y permitido: full-frame, solo si hay UNA cara.
        if len(faces) == 1:
            return {"state": "unique", "face_index": 0, "method": "full_frame",
                    "error_px": None, "candidates": 1, "reason": "ok",
                    "mapped_roi": None}
        return {"state": "ambiguous", "face_index": None, "method": "full_frame",
                "error_px": None, "candidates": len(faces),
                "reason": "multiples_caras_sin_geometria", "mapped_roi": None}
    mapped = map_roi_a_main(roi, geometry, sub_size, main_size)
    if mapped is None:
        return {"state": "unknown", "face_index": None,
                "method": geometry.get("method", ""), "error_px": None,
                "candidates": len(faces), "reason": "mapeo_roi_invalido",
                "mapped_roi": None}
    mw, mh = float(main_size[0]), float(main_size[1])
    mpx = (mapped[0] * mw, mapped[1] * mh, mapped[2] * mw, mapped[3] * mh)
    # margen 25 % del tamaño mapeado para tolerar movimiento del pase.
    ex = 0.25 * max(1.0, mpx[2] - mpx[0])
    ey = 0.25 * max(1.0, mpx[3] - mpx[1])
    exp = (mpx[0] - ex, mpx[1] - ey, mpx[2] + ex, mpx[3] + ey)
    hits = []
    for i, f in enumerate(faces):
        bbox = f.get("bbox") if isinstance(f, dict) else getattr(f, "bbox", None)
        if bbox is None or len(bbox) < 4:
            continue
        fb = tuple(float(v) for v in bbox[:4])
        cx = (fb[0] + fb[2]) / 2.0
        cy = (fb[1] + fb[3]) / 2.0
        iou = _iou(fb, mpx)
        inside = (exp[0] <= cx <= exp[2] and exp[1] <= cy <= exp[3])
        if iou >= iou_min or inside:
            hits.append(i)
    method = geometry.get("method", "")
    if len(hits) == 1:
        return {"state": "unique", "face_index": hits[0], "method": method,
                "error_px": geometry.get("error_px"), "candidates": len(hits),
                "reason": "ok", "mapped_roi": list(mapped),
                "track_interpolated": bool(track_used)}
    if len(hits) == 0:
        return {"state": "none", "face_index": None, "method": method,
                "error_px": geometry.get("error_px"), "candidates": 0,
                "reason": "face_not_found", "mapped_roi": list(mapped),
                "track_interpolated": bool(track_used)}
    return {"state": "ambiguous", "face_index": None, "method": method,
            "error_px": geometry.get("error_px"), "candidates": len(hits),
            "reason": "multiples_caras_en_roi", "mapped_roi": list(mapped),
            "track_interpolated": bool(track_used)}


def _track_center_x(req: PassRequest, t: float) -> float | None:
    roi = interpolar_roi(req.samples, t, max_extrap_s=0.0) if req.samples else \
        req.roi_norm
    return ((float(roi[0]) + float(roi[2])) / 2.0) if roi is not None else None


def _tracks_cross(a: PassRequest, b: PassRequest) -> bool:
    """Detecta inversión de orden horizontal dentro del intervalo compartido."""
    if not a.samples or not b.samples:
        return False
    lo = max(float(a.samples[0].ts), float(b.samples[0].ts))
    hi = min(float(a.samples[-1].ts), float(b.samples[-1].ts))
    if hi <= lo:
        return False
    a0, b0 = _track_center_x(a, lo), _track_center_x(b, lo)
    a1, b1 = _track_center_x(a, hi), _track_center_x(b, hi)
    if None in (a0, b0, a1, b1):
        return False
    d0, d1 = float(a0) - float(b0), float(a1) - float(b1)
    return d0 * d1 < 0.0


def asociar_caras_global(pass_reqs, faces: list, main_size,
                         geometry: dict | None, *,
                         require_geometry: bool = True,
                         iou_min: float = 0.05, t: float | None = None,
                         max_extrap_s: float = 2.0) -> dict[str, dict]:
    """Asociación conservadora uno-a-uno para todas las pistas del frame.

    Primero calcula los candidatos espaciales de cada pista y después valida
    globalmente que ninguna cara se reutilice. Un cruce de trayectorias o una
    cara reclamada por varias pistas produce abstención para todas las
    implicadas: no se resuelve con el orden de llamadas ni con un greedy.
    """
    reqs = list(pass_reqs or [])
    out = {
        r.request_id: asociar_cara(
            r, faces, main_size, geometry, require_geometry=require_geometry,
            iou_min=iou_min, t=t, max_extrap_s=max_extrap_s)
        for r in reqs
    }
    crossed = set()
    for i, a in enumerate(reqs):
        for b in reqs[i + 1:]:
            if _tracks_cross(a, b):
                crossed.update((a.request_id, b.request_id))
    for rid in crossed:
        prev = out[rid]
        out[rid] = {**prev, "state": "ambiguous", "face_index": None,
                    "reason": "cruce_trayectorias"}

    owners: dict[int, list[str]] = {}
    for rid, assoc in out.items():
        idx = assoc.get("face_index")
        if assoc.get("state") == "unique" and idx is not None:
            owners.setdefault(int(idx), []).append(rid)
    for rids in owners.values():
        if len(rids) < 2:
            continue
        for rid in rids:
            prev = out[rid]
            out[rid] = {**prev, "state": "ambiguous", "face_index": None,
                        "reason": "asignacion_global_ambigua"}
    return out


# ---------------------------------------------------------------------------
# Puntuación del mejor original real
# ---------------------------------------------------------------------------

def puntuar_frame(img, face_bbox, *, det_score: float = 0.0,
                  capture_ts: float | None = None,
                  window_start: float | None = None,
                  window_end: float | None = None,
                  yaw: float | None = None,
                  pitch: float | None = None) -> dict:
    """Puntúa un frame usando PÍXELES REALES del principal (sin derivados).

    Factores: tamaño de cara nativo (px), nitidez real (varianza Laplaciana),
    exposición, det_score y cercanía temporal al pase. Nunca upscaling.
    """
    if img is None:
        return {"score": 0.0, "face_px": 0.0, "sharpness": 0.0,
                "exposure": 0.0, "temporal_s": None}
    try:
        h, w = img.shape[:2]
        x1 = max(0, int(round(float(face_bbox[0]))))
        y1 = max(0, int(round(float(face_bbox[1]))))
        x2 = min(int(w), int(round(float(face_bbox[2]))))
        y2 = min(int(h), int(round(float(face_bbox[3]))))
        if x2 <= x1 or y2 <= y1:
            return {"score": 0.0, "face_px": 0.0, "sharpness": 0.0,
                    "exposure": 0.0, "temporal_s": None}
        crop = img[y1:y2, x1:x2]
        face_px = float(max(x2 - x1, y2 - y1))
        sharp = 0.0
        try:
            import cv2
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
            sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        except Exception:  # noqa: BLE001
            pass
        exposure = 0.0
        try:
            exposure = float(crop.mean()) / 255.0
        except Exception:  # noqa: BLE001
            pass
        exp_factor = max(0.2, 1.0 - abs(exposure - 0.5) * 1.4)
        temporal_s = None
        tempo = 1.0
        if capture_ts is not None and window_start is not None \
                and window_end is not None:
            if capture_ts < window_start:
                temporal_s = window_start - capture_ts
            elif capture_ts > window_end:
                temporal_s = capture_ts - window_end
            else:
                temporal_s = 0.0
            tempo = 1.0 / (1.0 + float(temporal_s))
        # Escala logarítmica del tamaño (cara más grande → más píxeles reales).
        size_factor = math.log1p(max(0.0, face_px)) / math.log1p(256.0)
        sharp_factor = math.log1p(max(0.0, sharp)) / math.log1p(500.0)
        det = max(0.0, min(1.0, float(det_score or 0.0)))
        # V4.11: pose frontal preferida (perfil reduce calidad del embedding).
        pose_factor = 1.0
        try:
            ang = max(abs(float(yaw or 0.0)), abs(float(pitch or 0.0)))
            pose_factor = max(0.35, 1.0 - ang / 110.0)
        except (TypeError, ValueError):
            pass
        score = (0.5 + size_factor) * (0.5 + sharp_factor) * exp_factor * \
            (0.5 + det) * tempo * pose_factor
        return {"score": round(score, 4), "face_px": face_px,
                "sharpness": round(sharp, 3),
                "exposure": round(exposure, 3),
                "pose_factor": round(pose_factor, 3),
                "temporal_s": (round(temporal_s, 3)
                               if temporal_s is not None else None)}
    except Exception:  # noqa: BLE001
        return {"score": 0.0, "face_px": 0.0, "sharpness": 0.0,
                "exposure": 0.0, "temporal_s": None}


def _recortar_nativo(img, bbox, *, margen=0.35, jpeg_quality=92) -> dict | None:
    """Recorta alrededor de la cara a resolución NATIVA (sin upscaling)."""
    try:
        import cv2
    except Exception:  # noqa: BLE001
        return None
    try:
        h, w = img.shape[:2]
        x1, y1, x2, y2 = (float(v) for v in bbox[:4])
        bw = max(1.0, x2 - x1)
        bh = max(1.0, y2 - y1)
        px1 = max(0, int(round(x1 - bw * margen)))
        py1 = max(0, int(round(y1 - bh * margen)))
        px2 = min(int(w), int(round(x2 + bw * margen)))
        py2 = min(int(h), int(round(y2 + bh * margen)))
        if px2 - px1 < 8 or py2 - py1 < 8:
            return None
        crop = img[py1:py2, px1:px2]
        ok, buf = cv2.imencode(".jpg", crop,
                               [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_quality)])
        if not ok:
            return None
        return {
            "jpeg": buf.tobytes(),
            "width": int(px2 - px1), "height": int(py2 - py1),
            "crop_px": (px1, py1, px2, py2),
            "crop_roi": (px1 / float(w), py1 / float(h),
                         px2 / float(w), py2 / float(h)),
        }
    except Exception:  # noqa: BLE001
        return None


def _jpeg_size(jpeg: bytes) -> tuple[int, int] | None:
    try:
        from motor.core.evidence_readback import jpeg_dimensions_bytes
        d = jpeg_dimensions_bytes(jpeg)
        return (int(d[0]), int(d[1])) if d else None
    except Exception:  # noqa: BLE001
        return None


def _seq_floats(v):
    """Convierte una secuencia (incl. numpy.ndarray) a lista de float, sin bool."""
    if v is None:
        return None
    try:
        return [float(x) for x in v]
    except Exception:  # noqa: BLE001
        return None


def _face_dict(f) -> dict:
    """Normaliza una cara SIN evaluación booleana de arrays numpy.

    V4.9 usaba `bbox = getattr(f, "bbox", ...) or (...)`; cuando `bbox` es un
    numpy.ndarray, `bool(array)` lanza ValueError ("truth value ... ambiguous").
    """
    if isinstance(f, dict):
        bbox = _seq_floats(f.get("bbox")) or [0.0, 0.0, 0.0, 0.0]
        ds = f.get("det_score", 0.0)
        return {"bbox": bbox[:4],
                "det_score": float(ds) if ds is not None else 0.0,
                "yaw": f.get("yaw"), "pitch": f.get("pitch")}
    bbox = _seq_floats(getattr(f, "bbox", None)) or [0.0, 0.0, 0.0, 0.0]
    pose = getattr(f, "pose", None)
    yaw = pitch = None
    if pose is not None:
        try:
            yaw, pitch = float(pose[0]), float(pose[1])
        except (TypeError, ValueError, IndexError):
            yaw = pitch = None
    ds = getattr(f, "det_score", 0.0)
    return {"bbox": bbox[:4],
            "det_score": float(ds) if ds is not None else 0.0,
            "yaw": yaw, "pitch": pitch}


# ---------------------------------------------------------------------------
# Servicio de captura HQ histórica
# ---------------------------------------------------------------------------

class MainHistoryService:
    """Servicio único de captura HQ histórica para todo el inventario."""

    def __init__(
        self,
        *,
        on_candidate=None,
        decoder=None,
        analyzer=None,
        clock=time.time,
        mono=time.monotonic,
        cfg: HistoryConfig | None = None,
        geometry: GeometryStore | None = None,
        presupuesto=None,
        owner_id: str | None = None,
        logger=None,
        start_worker: bool = True,
        tap_factory=None,
        ring_factory=None,
        sub_jpeg_provider=None,
        ledger=None,
        ledger_path: str | None = None,
    ) -> None:
        self.cfg = cfg or HistoryConfig.from_env()
        # AC08/AC09: FSM durable de peticiones y ACK real del consumidor.
        self.ledger = ledger
        if self.ledger is None:
            path = ledger_path if ledger_path is not None else getattr(
                self.cfg, "ledger_path", "")
            if path:
                from motor.core.hq_request_ledger import HQRequestLedger
                self.ledger = HQRequestLedger(
                    str(path), clock=clock, max_retries=2, async_save=True,
                    max_terminal=int(getattr(
                        self.cfg, "ledger_max_terminal", 128) or 128))
        self._delivered_acked: set[str] = set()
        # V4.11: trazabilidad por pase (embudo y motivo de cada pérdida).
        self._pass_trace: collections.OrderedDict = collections.OrderedDict()
        self._tail_first_seen: dict[str, float] = {}
        self._tail_attempts: dict[str, int] = {}
        self._tail_requeue: dict[str, tuple] = {}
        if self.ledger is not None:
            # AC08/AC09: las peticiones no terminales de una generación previa
            # no tienen PassRequest en memoria -> se cierran como EXPIRED.
            try:
                self.ledger.expire_stale(reason="reinicio_servicio")
            except Exception:  # noqa: BLE001
                pass
        self.on_candidate = on_candidate
        self._decoder = decoder
        self._analyzer = analyzer
        # V4.12: analizador para RECORTES de región (`_analizar_region_nativa`).
        # Un recorte ya está encuadrado sobre la zona del pase: con el detector
        # de frame completo (1280) se ampliaba y costaba ~4x por cada ventana.
        # Si no se inyecta, se usa el mismo (comportamiento previo).
        self._analyzer_crop = None
        self.clock = clock
        self.mono = mono
        self.geometry = geometry or GeometryStore(
            clock=clock,
            negative_ttl_s=float(getattr(
                cfg, "geometry_negative_ttl_s", 60.0)))
        self.presupuesto = presupuesto
        self.owner_id = owner_id or f"hq-history:{os.getpid()}"
        self.logger = logger
        self._tap_factory = tap_factory
        self._ring_factory = ring_factory
        # Fuente de un JPEG reciente del substream para calibrar geometría
        # sub→main (par de imágenes cercanas en el tiempo).
        self.sub_jpeg_provider = sub_jpeg_provider
        self._lock = threading.RLock()
        self.buffers: dict[str, object] = {}
        self.taps: dict[str, object] = {}
        self.jpeg_sources: dict[str, object] = {}
        self._specs: dict[str, dict] = {}
        self._requests: dict[str, PassRequest] = {}
        self._session_to_req: dict[str, str] = {}
        self._enqueued: set[str] = set()
        self._inflight: set[str] = set()
        # AC08: peticiones ya resueltas/terminales. No entran en la asociación
        # global de frames posteriores ni impiden una extensión que las
        # reactive (una extensión vuelve a encolar la revisión nueva).
        self._terminal_requests: set[str] = set()
        self._extension_pending: dict[str, object] = {}
        self._queue: queue.Queue = queue.Queue(maxsize=int(self.cfg.max_queue))
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._decode_sem = threading.BoundedSemaphore(int(self.cfg.max_decode))
        self._started = False
        self.counters: dict = collections.defaultdict(int)
        self.window_missing: dict = collections.defaultdict(int)
        self.motives: dict = collections.defaultdict(int)
        self.por_camara: dict = {}
        self._candidate_recent: dict = {}
        self.max_decode_wait_s = 30.0
        if start_worker:
            self._start_worker()

    # -- helpers ---------------------------------------------------------
    def _cam(self, camera_id: str) -> dict:
        cid = str(camera_id)
        with self._lock:
            st = self.por_camara.get(cid)
            if st is None:
                st = {"paquetes": 0, "keyframes": 0, "bytes": 0,
                      "ultimo_paquet_ts": None, "ultimo_paquet_wall": None,
                      "reconexiones": 0, "sin_tap": False,
                      "buffer_oldest": None, "buffer_last": None,
                      "buffer_span_s": 0.0, "buffer_bytes": 0,
                      "solicitudes": 0, "ventanas_ok": 0, "ventanas_fail": 0,
                      "frames_decodificados": 0, "caras_detectadas": 0,
                      "asociadas": 0, "ambiguas": 0, "desconocidas": 0,
                      "candidatos": 0}
                self.por_camara[cid] = st
            return st

    def _note_missing(self, motivo: str, camera_id: str | None = None) -> None:
        self.window_missing[motivo] = self.window_missing.get(motivo, 0) + 1
        if camera_id is not None:
            self._cam(camera_id)["ventanas_fail"] += 1

    def _note_motive(self, motivo: str) -> None:
        self.motives[motivo] = self.motives.get(motivo, 0) + 1

    # -- V4.11: trazabilidad por pase ------------------------------------
    def _trace_init(self, request_id: str, **kw) -> None:
        rid = str(request_id)
        with self._lock:
            entry = self._pass_trace.get(rid)
            if entry is None:
                entry = {
                    "request_id": rid, "camera_id": "", "event_id": "",
                    "track_id": "", "first_ts": None, "last_ts": None,
                    "received_at": float(self.clock()),
                    "coverage": "pendiente", "coverage_reason": "",
                    "outcome": "admitida", "motivo": "",
                    "frames_decoded": 0, "frames_face": 0,
                    "faces_associated": 0, "candidate_delivered": False,
                    "ack": None, "score": None, "face_px": None,
                    "sharpness": None,
                    "stages": ["admitida"],
                }
                self._pass_trace[rid] = entry
            entry.update(kw)
            self._pass_trace.move_to_end(rid)
            while len(self._pass_trace) > 128:
                self._pass_trace.popitem(last=False)

    def _trace_update(self, request_id: str, stage: str | None = None,
                      **kw) -> None:
        rid = str(request_id)
        with self._lock:
            entry = self._pass_trace.get(rid)
            if entry is None:
                return
            entry.update(kw)
            if stage and stage not in entry["stages"]:
                entry["stages"].append(stage)
            self._pass_trace.move_to_end(rid)

    def _trace_reject(self, request_id: str, motivo: str, **kw) -> None:
        self._trace_init(request_id, outcome="rechazada", motivo=str(motivo),
                         **kw)

    def pass_trace(self, camera_id: str | None = None,
                   since: float | None = None) -> list:
        """Lista de pases trazados (filtro opcional por cámara y tiempo)."""
        with self._lock:
            rows = [dict(e) for e in self._pass_trace.values()]
        out = []
        for r in rows:
            if camera_id is not None and str(r.get("camera_id")) != str(
                    camera_id):
                continue
            if since is not None and float(r.get("received_at") or 0) < float(
                    since):
                continue
            out.append(r)
        return out

    def _start_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(
            target=self._resolver_loop, name="hq-history-resolver",
            daemon=True)
        self._worker.start()

    # -- ciclo de vida ---------------------------------------------------
    def start(self, specs) -> dict:
        """Crea taps + buffers para TODO el inventario dinámico (sin listas)."""
        from motor.core.compressed_ring_buffer import CompressedRingBuffer
        from motor.core.hq_capture import main_url

        lista = list(specs or [])
        n = len(lista)
        budget = self.cfg.budget_por_camara(n)
        self.update_specs(lista, budget_bytes=budget)
        self._started = True
        if self._worker is None and self._started:
            self._start_worker()
        return {"camaras": len(self._specs), "taps": len(self.taps),
                "buffers": len(self.buffers), "window_s": self.cfg.window_s,
                "budget_por_camara_mb": round(budget / MB, 2)}

    def update_specs(self, specs, *, budget_bytes: int | None = None,
                     _solo_alta: bool = False) -> None:
        from motor.core.compressed_ring_buffer import CodecParams, CompressedRingBuffer
        from motor.core.hq_capture import main_url

        if budget_bytes is None:
            budget_bytes = self.cfg.budget_por_camara(len(specs or []))
        nuevos: dict[str, tuple] = {}
        for spec in specs or []:
            if isinstance(spec, dict):
                cid = str(spec.get("camera_id") or "")
                local_id = int(spec.get("local_id") or 1)
                url = str(spec.get("url") or "")
                source_profile = spec.get("source_profile")
                if source_profile is None and spec.get("same_framing"):
                    source_profile = {
                        "same_framing": True,
                        "basis": str(spec.get("same_framing_basis")
                                     or "capacidad_declarada"),
                    }
            else:
                cid = str(getattr(spec, "camera_id", "") or "")
                local_id = int(getattr(spec, "local_id", 1) or 1)
                url = str(getattr(spec, "url", "") or "")
                source_profile = getattr(spec, "source_profile", None)
            if not cid or not url:
                continue
            nuevos[cid] = (local_id, url, source_profile)
        with self._lock:
            if not _solo_alta:
                removidos = [c for c in list(self._specs) if c not in nuevos]
                for cid in removidos:
                    self._bajar_camara(cid)
            for cid, (local_id, url, source_profile) in nuevos.items():
                if cid in self.buffers:
                    continue
                self._alta_camara(cid, local_id, url, budget_bytes,
                                  CompressedRingBuffer, CodecParams, main_url,
                                  source_profile=source_profile)

    def _alta_camara(self, cid, local_id, url, budget_bytes,
                     CompressedRingBuffer, CodecParams, main_url,
                     *, source_profile=None) -> None:
        from motor.core.history_source import (NativeJpegHistorySource,
                                               source_kind_for_url)
        kind = source_kind_for_url(url)
        if source_profile is None and kind == "native_jpeg":
            # Una sola conexión MJPEG alimenta análisis e histórico: el mismo
            # stream (mismo encuadre) es una capacidad declarada de la fuente.
            source_profile = {"same_framing": True,
                              "basis": "fuente_native_jpeg_unica"}
        self._specs[cid] = {"local_id": int(local_id), "url": url,
                            "source_kind": kind,
                            "source_profile": source_profile}
        st = self._cam(cid)
        st["source_kind"] = kind
        if kind == "native_jpeg":
            # V4.10 (D02): HTTP MJPEG. Búfer de JPEG nativos alimentado por la
            # MISMA conexión existente (CameraWorker.process_frame ->
            # ingest_jpeg). No se abre tap comprimido ni conexión nueva; se
            # conserva la resolución nativa disponible.
            src = NativeJpegHistorySource(
                camera_id=cid, local_id=int(local_id),
                window_s=self.cfg.window_s, budget_bytes=budget_bytes,
                clock=self.clock, mono=self.mono)
            self.buffers[cid] = src
            self.jpeg_sources[cid] = src
            st["sin_tap"] = False
            self._note_motive("fuente:native_jpeg")
            return
        main = main_url(url)
        if source_profile is None and kind == "compressed_rtsp":
            # Capacidad declarada: substream y main del MISMO canal/perfil de
            # la misma fuente RTSP (Dahua subtype / Hikvision Channels 101-102).
            # Si además hay par de imágenes, la homografía se intenta primero.
            try:
                from motor.core.hq_capture import url_profile
                ps = url_profile(url)
                pm = url_profile(main)
                if (ps.get("channel") and ps.get("channel") == pm.get("channel")
                        and ps.get("route") == pm.get("route")
                        and ps.get("subtype") != pm.get("subtype")):
                    source_profile = {
                        "same_framing": True,
                        "basis": f"rtsp_mismo_canal_{ps.get('route')}",
                    }
            except Exception:  # noqa: BLE001
                pass
        ring = self._ring_factory(
            window_s=self.cfg.window_s, max_window_s=self.cfg.max_window_s,
            pre_s=self.cfg.pre_s, post_s=self.cfg.post_s,
            budget_bytes=budget_bytes, auto_gop=True,
            # V4.9: el presupuesto GLOBAL de HQ se reparte entre cámaras
            # (budget_bytes = RF_HQ_HISTORY_BUDGET_MB / n). No se inyecta el
            # presupuesto F2 compartido de 512 MB para no recortar la ventana
            # HQ por debajo del mínimo en inventarios grandes.
            presupuesto=None, owner_id=f"{self.owner_id}:{cid}",
            reloj=self.clock) if self._ring_factory else CompressedRingBuffer(
            window_s=self.cfg.window_s, max_window_s=self.cfg.max_window_s,
            pre_s=self.cfg.pre_s, post_s=self.cfg.post_s,
            budget_bytes=budget_bytes, auto_gop=True,
            presupuesto=None, owner_id=f"{self.owner_id}:{cid}",
            reloj=self.clock)
        self.buffers[cid] = ring
        self._specs[cid] = {"local_id": int(local_id), "url": url,
                            "main_url": main, "source_kind": kind,
                            "source_profile": source_profile}
        if not str(main).lower().startswith("rtsp://"):
            # Fuente no RTSP (p. ej. MJPEG HTTP): no hay tap comprimido H.264
            # aplicable. Se registra el motivo exacto (sin tap) y se conserva
            # el búfer; no se inventa captura.
            self._cam(cid)["sin_tap"] = True
            self._note_missing("sin_tap", cid)
            return
        self._abrir_tap(cid)

    def _abrir_tap(self, cid: str) -> None:
        """Crea y arranca el tap comprimido de la cámara si no existe (V4.12)."""
        cid = str(cid)
        if cid in self.taps:
            return
        spec = self._specs.get(cid) or {}
        main = str(spec.get("main_url") or "")
        if not main.lower().startswith("rtsp://"):
            return
        tap_factory = self._tap_factory

        def _on_packet(pkt, codec, params, _cid=cid):
            self.on_packet(_cid, pkt, codec, params)

        if tap_factory is not None:
            tap = tap_factory(main, _on_packet,
                              name=f"hq-history-{cid}")
        else:
            from motor.core.hq_frame_provider import FFmpegPacketTap
            tap = FFmpegPacketTap(
                main, _on_packet, name=f"hq-history-{cid}",
                reconnect_s=self.cfg.tap_reconnect_s)
        self.taps[cid] = tap
        try:
            tap.start()
        except Exception as exc:  # noqa: BLE001
            self._note_motive(f"tap_error:{type(exc).__name__}")

    def set_tap_activo(self, camera_id: str, activo: bool) -> bool:
        """Arranca o para el tap HQ de una cámara según su captura esté viva.

        V4.12: una cámara que no entrega fotogramas (RTSP caído) no puede
        aportar ventana histórica; su tap solo abre otra conexión y gasta CPU.
        En `mail` las cámaras 35-49 llevan días sin conectar (0 frames, ~20
        reconexiones cada 9 min) y sus taps consumían ~1 núcleo. El búfer y el
        spec se conservan: al volver la captura se reabre el tap y la ventana
        se rellena sola.

        Devuelve True si cambió el estado. Nunca lanza.
        """
        cid = str(camera_id)
        try:
            with self._lock:
                if cid not in self._specs:
                    return False
                st = self._cam(cid)
                if activo:
                    if cid in self.taps:
                        return False
                    st["tap_suspendido"] = False
                    self._abrir_tap(cid)
                    return cid in self.taps
                tap = self.taps.pop(cid, None)
                if tap is None:
                    return False
                st["tap_suspendido"] = True
                self._note_motive("tap_suspendido_captura_caida")
            try:
                tap.stop()
            except Exception:  # noqa: BLE001 — el tap ya está fuera del mapa
                pass
            return True
        except Exception:  # noqa: BLE001 — nunca rompe el estado del runner
            return False

    def _bajar_camara(self, cid: str) -> None:
        self.jpeg_sources.pop(cid, None)
        tap = self.taps.pop(cid, None)
        if tap is not None:
            try:
                tap.stop()
            except Exception:  # noqa: BLE001
                pass
        ring = self.buffers.pop(cid, None)
        if ring is not None:
            try:
                ring.clear()
            except Exception:  # noqa: BLE001
                pass
        self._specs.pop(cid, None)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for cid in list(self.taps):
                self._bajar_camara(cid)
        w = self._worker
        if w is not None and w.is_alive() and w is not threading.current_thread():
            w.join(timeout=3.0)
        self._worker = None
        self._started = False
        try:
            if self.ledger is not None and hasattr(self.ledger, "flush"):
                self.ledger.flush()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        self.stop()

    # -- ingreso de paquetes (hilo del tap; NUNCA decodifica) ------------
    def on_packet(self, camera_id: str, pkt, codec: str = "",
                  codec_params=None, arrival_ts: float | None = None) -> dict:
        from motor.core.compressed_ring_buffer import (CodecParams,
                                                       CompressedPacket)
        cid = str(camera_id)
        ring = self.buffers.get(cid)
        with self._lock:
            st = self._cam(cid)
        if ring is None:
            self._note_motive("paquete_sin_buffer")
            return {"ok": False, "motivo": "sin_buffer"}
        rts = float(arrival_ts if arrival_ts is not None else self.clock())
        try:
            if isinstance(pkt, dict):
                pkt = CompressedPacket(
                    seq=int(pkt.get("seq", 0) or 0),
                    ts=float(pkt.get("ts", rts) or rts),
                    data=pkt.get("data", b"") or b"",
                    keyframe=bool(pkt.get("keyframe", False)),
                    codec=str(pkt.get("codec") or codec or "h264").lower())
            codec_val = str(getattr(pkt, "codec", codec) or codec or "h264").lower()
            # Codec params: normalizar a CodecParams (extradata SPS/PPS/VPS).
            cp = codec_params
            if cp is not None and not isinstance(cp, CodecParams):
                cp = CodecParams(
                    codec=codec_val,
                    width=int(getattr(cp, "width", 0) or 0),
                    height=int(getattr(cp, "height", 0) or 0),
                    extradata=bytes(getattr(cp, "extradata", b"") or b""))
            # V4.9: adoptar el códec REAL del stream (H.264/H.265) mientras el
            # búfer esté vacío. Evita rechazar TODOS los paquetes con
            # `codec_distinto` en cámaras HEVC (detectado en producción).
            adopt = getattr(ring, "adoptar_codec", None)
            if callable(adopt) and len(ring) == 0:
                try:
                    adopt(codec_val, cp)
                except Exception:  # noqa: BLE001
                    pass
            if cp is not None:
                try:
                    ring.configurar_codec(cp)
                except Exception:  # noqa: BLE001
                    pass
            # arrival_ts no sustituye el ts del paquete (reloj de captura);
            # se conserva como traza estadística.
            res = ring.append(pkt)
            if res.get("ok"):
                st["paquetes"] += 1
                st["bytes"] = int(ring.bytes)
                st["ultimo_paquet_ts"] = float(getattr(pkt, "ts", rts))
                st["ultimo_paquet_wall"] = rts
                if getattr(pkt, "keyframe", False):
                    st["keyframes"] += 1
                idx = ring.indice()
                st["buffer_oldest"] = idx.get("first_ts")
                st["buffer_last"] = idx.get("last_ts")
                st["buffer_span_s"] = idx.get("span_s")
                st["buffer_bytes"] = idx.get("bytes", ring.bytes)
            return res
        except Exception as exc:  # noqa: BLE001 — aislado por cámara
            self._note_motive(f"append_error:{type(exc).__name__}")
            return {"ok": False, "motivo": f"error:{type(exc).__name__}"}

    # -- ingreso de JPEG nativos (fuente MJPEG; NUNCA abre conexión) -----
    def ingest_jpeg(self, camera_id: str, jpeg: bytes, capture_ts: float,
                    **kw) -> dict:
        """Alimenta el búfer JPEG de una fuente MJPEG con un frame ya capturado.

        Lo llama la ruta de captura existente (misma conexión del bridge); si
        la cámara no es una fuente JPEG, se ignora sin error.
        """
        cid = str(camera_id)
        src = self.jpeg_sources.get(cid)
        if src is None:
            return {"ok": False, "motivo": "no_es_fuente_jpeg"}
        try:
            res = src.append_jpeg(jpeg, capture_ts, **kw)
        except Exception as exc:  # noqa: BLE001 — aislado por cámara
            self._note_motive(f"jpeg_append_error:{type(exc).__name__}")
            return {"ok": False, "motivo": f"error:{type(exc).__name__}"}
        if res.get("ok"):
            with self._lock:
                st = self._cam(cid)
                st["paquetes"] += 1
                idx = src.indice()
                st["buffer_oldest"] = idx.get("first_ts")
                st["buffer_last"] = idx.get("last_ts")
                st["buffer_span_s"] = idx.get("span_s")
                st["buffer_bytes"] = idx.get("bytes", 0)
                st["ultimo_paquet_ts"] = float(capture_ts)
                st["ultimo_paquet_wall"] = float(self.clock())
        return res

    # -- reconexión de la fuente ----------------------------------------
    def notify_reconnect(self, camera_id: str) -> None:
        """Avisa de que la conexión de la cámara se reconectó.

        V4.10 (AC02/C): incrementa la época de la fuente JPEG/MJPEG para que
        los snapshots no mezclen paquetes de dos épocas. Se conecta al ciclo
        productivo desde ``CameraWorker`` (contador real de reconexiones).
        """
        cid = str(camera_id)
        # V4.10 (AC05): la reconexión puede cambiar el encuadre/resolución
        # efectiva -> invalidar la geometría calibrada de esa cámara.
        try:
            self.geometry.invalidate(cid)
        except Exception:  # noqa: BLE001
            pass
        src = self.jpeg_sources.get(cid)
        if src is None:
            return
        try:
            src.reconectar()
        except Exception as exc:  # noqa: BLE001 — aislado por cámara
            self._note_motive(f"reconnect_error:{type(exc).__name__}")

    # -- admisión de peticiones -----------------------------------------
    def submit(self, pass_req: PassRequest, *, analyzer=None) -> dict:
        """Admite (dedupe/extiende) una ventana histórica; no bloquea."""
        cid = str(pass_req.camera_id)
        if cid not in self.buffers:
            # V4.10 (D02.3): sin fuente/servicio para esta cámara -> rechazo de
            # admisión explícito (no se espera identidad a ciegas).
            self._note_missing("rejected_source_unavailable", cid)
            self._trace_reject(pass_req.request_id,
                               "rejected_source_unavailable", camera_id=cid,
                               event_id=str(pass_req.event_id),
                               track_id=str(pass_req.track_id),
                               first_ts=float(pass_req.first_ts),
                               last_ts=float(pass_req.last_ts))
            return {"admitted": False, "status": "rejected_source_unavailable",
                    "request_id": pass_req.request_id}
        ring = self.buffers[cid]
        now = float(self.clock())
        first_ts = float(pass_req.first_ts)
        last_ts = float(pass_req.last_ts)
        try:
            idx = ring.indice()
            oldest = idx.get("first_ts")
            latest = idx.get("last_ts")
            n_pkts = int(idx.get("packets") or 0)
        except Exception:  # noqa: BLE001
            oldest = latest = None
            n_pkts = 0
        # Admisión por estado REAL de la fuente (no sólo `camera_id in buffers`):
        # una solicitud imposible se rechaza/resuelve, no expira en silencio.
        stale_s = max(2.0 * float(self.cfg.window_s), self.cfg.window_s + 10.0)
        if n_pkts == 0:
            # Fuente aún calentando: sólo tiene sentido si la ventana roza el
            # presente; si ya está muy atrás, no hay histórico que esperar.
            if (now - last_ts) > float(self.cfg.window_s):
                self._note_missing("rejected_without_history", cid)
                self._trace_reject(pass_req.request_id,
                                   "rejected_without_history", camera_id=cid,
                                   event_id=str(pass_req.event_id),
                                   track_id=str(pass_req.track_id),
                                   first_ts=float(pass_req.first_ts),
                                   last_ts=float(pass_req.last_ts))
                return {"admitted": False,
                        "status": "rejected_without_history",
                        "request_id": pass_req.request_id}
            self._note_missing("waiting_source_warmup", cid)
            self._note_motive("admit:warmup")
        else:
            w_end = last_ts + float(self.cfg.post_s)
            if oldest is not None and w_end < float(oldest) - 1.0:
                self._note_missing("rejected_window_expired", cid)
                self._trace_reject(pass_req.request_id,
                                   "rejected_window_expired", camera_id=cid,
                                   event_id=str(pass_req.event_id),
                                   track_id=str(pass_req.track_id),
                                   first_ts=float(pass_req.first_ts),
                                   last_ts=float(pass_req.last_ts))
                return {"admitted": False,
                        "status": "rejected_window_expired",
                        "request_id": pass_req.request_id}
            # V4.10: la frescura de la FUENTE se mide por LLEGADA real de
            # paquetes (ultimo_paquet_wall), no por el PTS. Un main RTSP puede
            # llevar retraso de PTS y aun estar recibiendo paquetes ahora: no
            # debe rechazarse como stale_source (era el caso de oficina).
            with self._lock:
                st_cam = dict(self._cam(cid))
            arrival_last = st_cam.get("ultimo_paquet_wall")
            if arrival_last is not None:
                stale = (now - float(arrival_last)) > stale_s
            elif latest is not None:
                stale = (now - float(latest)) > stale_s
            else:
                stale = False
            if stale:
                self._note_missing("rejected_stale_source", cid)
                self._trace_reject(pass_req.request_id,
                                   "rejected_stale_source", camera_id=cid,
                                   event_id=str(pass_req.event_id),
                                   track_id=str(pass_req.track_id),
                                   first_ts=float(pass_req.first_ts),
                                   last_ts=float(pass_req.last_ts))
                return {"admitted": False,
                        "status": "rejected_stale_source",
                        "request_id": pass_req.request_id}
        w_start = first_ts - float(self.cfg.pre_s)
        if oldest is not None:
            w_start = max(float(oldest), w_start)
        # Margen posterior SIEMPRE incluido: si aún no ha llegado, el worker
        # espera (acotado por post_wait_max_s) antes de tomar el snapshot.
        w_end = last_ts + float(self.cfg.post_s)
        req = dataclasses.replace(
            pass_req, window_start=float(w_start), window_end=float(w_end),
            request_wall=(pass_req.request_wall
                          if pass_req.request_wall is not None else now))
        with self._lock:
            st = self._cam(cid)
            st["solicitudes"] += 1
            existing_id = self._session_to_req.get(str(pass_req.session_key))
            prev = self._requests.get(pass_req.request_id)
            if prev is not None:
                # Misma petición reenviada: extiende la ventana si creció.
                if float(req.window_end or 0) > float(prev.window_end or 0):
                    merged = dataclasses.replace(
                        prev, last_ts=max(prev.last_ts, req.last_ts),
                        window_start=min(float(prev.window_start or w_start),
                                         w_start),
                        window_end=float(req.window_end),
                        samples=tuple(list(prev.samples or ())
                                      + list(req.samples or ()))[-64:],
                        roi_norm=(req.roi_norm
                                  if req.roi_norm is not None
                                  else prev.roi_norm),
                        frame_idx=(req.frame_idx or prev.frame_idx))
                    self._requests[prev.request_id] = merged
                    self.counters["hq_windows_extended"] += 1
                    if self.ledger is not None:
                        self.ledger.admit(
                            prev.request_id, window_start=merged.window_start,
                            window_end=merged.window_end, camera_id=cid,
                            session_key=str(merged.session_key))
                    self._requeue_extension(prev.request_id, analyzer)
                    self._reservar_ventana(
                        cid, prev.request_id, merged.window_start or w_start,
                        merged.window_end or w_end)
                    return {"admitted": True, "status": "extended",
                            "request_id": prev.request_id,
                            "window_start": merged.window_start,
                            "window_end": merged.window_end}
                self.counters["hq_windows_deduplicated"] += 1
                return {"admitted": True, "status": "deduplicated",
                        "request_id": prev.request_id,
                        "window_start": prev.window_start,
                        "window_end": prev.window_end}
            if existing_id is not None and existing_id != pass_req.request_id:
                prev2 = self._requests.get(existing_id)
                if prev2 is not None:
                    # Pase continuado (misma sesión, nueva petición): se
                    # extiende la ventana del trabajo existente sin duplicar.
                    merged = dataclasses.replace(
                        prev2, last_ts=max(prev2.last_ts, last_ts),
                        window_start=min(float(prev2.window_start or w_start),
                                         w_start),
                        window_end=max(float(prev2.window_end or w_end),
                                       w_end),
                        samples=tuple(list(prev2.samples or ())
                                      + list(req.samples or ()))[-64:],
                        roi_norm=(req.roi_norm
                                  if req.roi_norm is not None
                                  else prev2.roi_norm))
                    self._requests[existing_id] = merged
                    self.counters["hq_windows_extended"] += 1
                    if self.ledger is not None:
                        self.ledger.admit(
                            existing_id, window_start=merged.window_start,
                            window_end=merged.window_end, camera_id=cid,
                            session_key=str(merged.session_key))
                    self._requeue_extension(existing_id, analyzer)
                    self._reservar_ventana(
                        cid, existing_id, merged.window_start or w_start,
                        merged.window_end or w_end)
                    return {"admitted": True, "status": "extended",
                            "request_id": existing_id,
                            "window_start": merged.window_start,
                            "window_end": merged.window_end}
            # Nueva petición.
            self._prune_requests_locked(now)
            # V4.12: una sola petición viva por cámara. Las ventanas de pistas
            # distintas se solapan casi siempre; admitir varias a la vez
            # llenaba la cola (180 descartes por cupo en 19 min) y producía
            # `asociacion_ambigua` (18). Se rechaza la nueva mientras haya una
            # viva de esa cámara; se prioriza la que ya está en curso.
            for _rid_v, _r_v in list(self._requests.items()):
                if _rid_v == pass_req.request_id:
                    continue
                if _rid_v in self._terminal_requests:
                    continue
                if str(_r_v.camera_id) == cid:
                    self.counters["hq_rejected_cam_busy"] += 1
                    self._note_missing("rejected_cam_busy", cid)
                    self._note_motive("rejected_cam_busy")
                    self._trace_reject(
                        pass_req.request_id, "rejected_cam_busy",
                        camera_id=cid, event_id=str(pass_req.event_id),
                        track_id=str(pass_req.track_id),
                        first_ts=float(pass_req.first_ts),
                        last_ts=float(pass_req.last_ts))
                    return {"admitted": False, "status": "rejected_cam_busy",
                            "request_id": pass_req.request_id}
            # V4.12: rechazo temprano si la ventana ya no es recuperable del
            # búfer (sin keyframe anterior o inicio ya expulsado). Antes se
            # encolaba y gastaba turno de decodificación para acabar igual en
            # `sin_ventana` (40 sin_keyframe + huecos en oficina el 30-dic).
            try:
                _snap_chk = ring.snapshot_decodificable_detalle(
                    float(req.window_start if req.window_start is not None
                          else w_start),
                    float(req.window_end if req.window_end is not None
                          else w_end),
                    margen_s=max(1.0, float(self.cfg.pre_s)))
            except Exception:  # noqa: BLE001
                _snap_chk = None
            if isinstance(_snap_chk, dict) and not _snap_chk.get("ok"):
                _mot = str(_snap_chk.get("motivo") or "")
                if _mot in ("sin_keyframe_previo", "head_evicted"):
                    # V4.12: solo se rechaza si TAMPOCO hay ventana parcial
                    # (keyframe posterior dentro del pase / hueco conocido): el
                    # resolutor tiene esa vía de respaldo (V4.11) y rechazar
                    # aquí la anulaba.
                    _hay_parcial = False
                    if hasattr(ring, "snapshot_parcial_detalle"):
                        try:
                            _alt = ring.snapshot_parcial_detalle(
                                float(req.window_start
                                      if req.window_start is not None
                                      else w_start),
                                float(req.window_end
                                      if req.window_end is not None
                                      else w_end),
                                margen_s=max(1.0, float(self.cfg.pre_s)))
                            _hay_parcial = bool(
                                isinstance(_alt, dict) and _alt.get("ok"))
                        except Exception:  # noqa: BLE001
                            _hay_parcial = False
                    if not _hay_parcial:
                        self.counters["hq_rejected_sin_ventana"] += 1
                        self._note_missing(f"rejected_{_mot}", cid)
                        self._note_motive(f"rejected_early:{_mot}")
                        self._trace_reject(
                            pass_req.request_id, f"rejected_{_mot}",
                            camera_id=cid, event_id=str(pass_req.event_id),
                            track_id=str(pass_req.track_id),
                            first_ts=float(pass_req.first_ts),
                            last_ts=float(pass_req.last_ts))
                        return {"admitted": False,
                                "status": f"rejected_{_mot}",
                                "request_id": pass_req.request_id}
            # V4.12: cupo de peticiones vivas. Si está lleno, se descarta la
            # más vieja (la que menos puede servir) y entra la nueva; si todas
            # se están resolviendo ahora mismo, se rechaza la nueva.
            max_pend = max(4, int(getattr(self.cfg, "max_pending", 48) or 48))
            if len(self._enqueued) >= max_pend:
                victim = None
                for _rid, _r in list(self._requests.items()):
                    if _rid not in self._enqueued:
                        continue
                    if _rid in self._inflight:
                        continue
                    _we = float(_r.window_end or _r.last_ts or 0.0)
                    if victim is None or _we < victim[0]:
                        victim = (_we, _rid, _r)
                if victim is None:
                    self.counters["hq_rejected_backlog"] += 1
                    self._note_missing("rejected_backlog", cid)
                    self._trace_reject(
                        pass_req.request_id, "rejected_backlog",
                        camera_id=cid, event_id=str(pass_req.event_id),
                        track_id=str(pass_req.track_id),
                        first_ts=float(pass_req.first_ts),
                        last_ts=float(pass_req.last_ts))
                    return {"admitted": False, "status": "rejected_backlog",
                            "request_id": pass_req.request_id}
                _we, _vid, _vr = victim
                self._enqueued.discard(_vid)
                self._terminal_requests.add(_vid)
                self.counters["hq_backlog_evicted"] += 1
                self._note_motive("backlog_evicted")
                self._ledger_transition(_vid, "EXPIRED", reason="backlog")
                if self._session_to_req.get(str(_vr.session_key)) == _vid:
                    self._session_to_req.pop(str(_vr.session_key), None)
                self._liberar_ventana(str(_vr.camera_id), _vid)
            if self.ledger is not None:
                led = self.ledger.admit(
                    pass_req.request_id, window_start=req.window_start,
                    window_end=req.window_end, camera_id=cid,
                    session_key=str(pass_req.session_key))
                if (led.get("status") == "deduplicated"
                        and self.ledger.is_terminal(pass_req.request_id)):
                    # AC09: tras reinicio/reenvío de un pase ya ACKED no se
                    # vuelve a procesar ni a publicar.
                    self.counters["hq_windows_deduplicated"] += 1
                    return {"admitted": True, "status": "deduplicated",
                            "request_id": pass_req.request_id,
                            "window_start": req.window_start,
                            "window_end": req.window_end, "terminal": True}
            self._requests[pass_req.request_id] = req
            self._session_to_req[str(pass_req.session_key)] = \
                pass_req.request_id
            self.counters["hq_pass_requests"] += 1
            self._enqueued.add(pass_req.request_id)
            job = (pass_req.request_id, analyzer or self._analyzer)
        try:
            self._queue.put_nowait(job)
            self.counters["hq_windows_queued"] += 1
            self._reservar_ventana(cid, pass_req.request_id,
                                   req.window_start, req.window_end)
            self._trace_init(
                pass_req.request_id, camera_id=cid,
                event_id=str(pass_req.event_id),
                track_id=str(pass_req.track_id),
                first_ts=float(pass_req.first_ts),
                last_ts=float(pass_req.last_ts))
            self._trace_update(pass_req.request_id, stage="encolada")
            return {"admitted": True, "status": "queued",
                    "request_id": pass_req.request_id,
                    "window_start": req.window_start,
                    "window_end": req.window_end}
        except queue.Full:
            with self._lock:
                self._enqueued.discard(pass_req.request_id)
                # AC08: una solicitud que no entró en la cola NO queda como
                # admitida/pendiente huérfana (sesión y request limpias).
                self._requests.pop(pass_req.request_id, None)
                if self._session_to_req.get(str(pass_req.session_key)) \
                        == pass_req.request_id:
                    self._session_to_req.pop(str(pass_req.session_key), None)
            self._ledger_transition(pass_req.request_id, "ERROR",
                                    reason="cola_llena")
            self._note_missing("cola_llena", cid)
            self._trace_reject(pass_req.request_id, "rejected_cola_llena",
                               camera_id=cid,
                               event_id=str(pass_req.event_id),
                               track_id=str(pass_req.track_id),
                               first_ts=float(pass_req.first_ts),
                               last_ts=float(pass_req.last_ts))
            return {"admitted": False, "status": "rejected_cola_llena",
                    "request_id": pass_req.request_id}

    def _reservar_ventana(self, camera_id: str, request_id: str,
                          w_start: float, w_end: float) -> None:
        ring = self.buffers.get(str(camera_id))
        fn = getattr(ring, "reservar_ventana", None)
        if callable(fn):
            try:
                # V4.12: vida acotada de la reserva. Si el resolutor nunca
                # llega a liberarla (terminal olvidado, excepción), caduca y
                # deja de bloquear la evicción del búfer.
                ttl = max(180.0, float(getattr(self.cfg, "tail_wait_max_s",
                                               30.0) or 30.0)
                          + 3.0 * float(getattr(self.cfg, "decode_timeout_s",
                                                20.0) or 20.0) + 120.0)
                try:
                    fn(str(request_id), float(w_start), float(w_end),
                       margen_s=max(1.0, float(self.cfg.pre_s)), ttl_s=ttl)
                except TypeError:
                    fn(str(request_id), float(w_start), float(w_end),
                       margen_s=max(1.0, float(self.cfg.pre_s)))
            except Exception:  # noqa: BLE001
                pass

    def _liberar_ventana(self, camera_id: str, request_id: str) -> None:
        ring = self.buffers.get(str(camera_id))
        fn = getattr(ring, "liberar_ventana", None)
        if callable(fn):
            try:
                fn(str(request_id))
            except Exception:  # noqa: BLE001
                pass

    def _ledger_transition(self, request_id: str, state: str,
                           *, reason: str = "") -> None:
        if self.ledger is None:
            return
        try:
            self.ledger.transition(str(request_id), state, reason=reason)
        except Exception:  # noqa: BLE001 — la FSM nunca rompe la captura
            pass

    def ack_request(self, request_id: str, *, ok: bool = True,
                    reason: str = "") -> dict:
        """ACK/NACK real del consumidor sobre una petición histórica (AC08).

        ACK solo es válido tras DELIVERING; NACK vuelve a encolar la petición
        con reintento acotado. Sin ledger, no inventa un estado.
        """
        rid = str(request_id)
        if self.ledger is None:
            return {"status": "sin_ledger", "request_id": rid}
        if ok:
            try:
                res = self.ledger.ack(rid, detail=reason)
            except Exception as exc:  # noqa: BLE001
                return {"status": "error", "request_id": rid,
                        "error": f"{type(exc).__name__}: {exc}"}
            if res.get("status") == "acked":
                self._delivered_acked.add(rid)
                self.counters["hq_delivery_acked"] += 1
                self._trace_update(rid, stage="ack",
                                   outcome="entregado_confirmado",
                                   ack="acked", motivo=str(reason or "ok"))
                # La petición confirmada ya no necesita su ventana retenida.
                with self._lock:
                    req_ack = self._requests.get(rid)
                if req_ack is not None:
                    self._liberar_ventana(str(req_ack.camera_id), rid)
            elif res.get("status") == "duplicate":
                self.counters["hq_delivery_duplicate"] += 1
                self._trace_update(rid, ack="duplicate")
            return res
        try:
            res = self.ledger.nack(rid, reason=reason or "nack_consumidor")
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "request_id": rid,
                    "error": f"{type(exc).__name__}: {exc}"}
        self.counters["hq_delivery_nacks"] += 1
        self._trace_update(rid, stage="nack", ack=str(res.get("status")),
                           motivo=str(reason or "nack_consumidor"))
        if res.get("status") == "retry_queued":
            with self._lock:
                still = self._requests.get(rid)
            if still is not None:
                self._requeue_extension(rid, None)
        return res

    def _prune_requests_locked(self, now: float) -> None:
        """Elimina peticiones terminales antiguas (evita crecimiento infinito).

        Debe llamarse con ``self._lock`` tomado. Las peticiones recientes se
        conservan para la asociación 1:1 de frames y para extensiones.
        """
        retention = max(300.0, 2.0 * float(self.cfg.window_s))
        for rid in list(self._terminal_requests):
            r = self._requests.get(rid)
            if r is None:
                self._terminal_requests.discard(rid)
                continue
            w_end = float(r.window_end if r.window_end is not None
                          else r.last_ts)
            if (now - w_end) > retention:
                self._requests.pop(rid, None)
                self._terminal_requests.discard(rid)
                if self._session_to_req.get(str(r.session_key)) == rid:
                    self._session_to_req.pop(str(r.session_key), None)

    def _requeue_extension(self, request_id: str, analyzer) -> None:
        """AC08: una extensión de ventana se procesa (no se queda sin cola)."""
        rid = str(request_id)
        with self._lock:
            self._terminal_requests.discard(rid)
            self._extension_pending[rid] = analyzer or self._analyzer
            if rid in self._enqueued:
                # El resolutor está trabajando esta petición: al terminar
                # verá el pendiente y volverá a encolarla (revisión nueva).
                self.counters["hq_extension_pending"] += 1
                return
            job_analyzer = self._extension_pending.pop(rid)
            self._enqueued.add(rid)
        try:
            self._queue.put_nowait((rid, job_analyzer))
            self.counters["hq_windows_requeued"] += 1
        except queue.Full:
            with self._lock:
                self._enqueued.discard(rid)
            self._note_missing("cola_llena_extension")

    # -- resolución (worker de fondo) -----------------------------------
    def _wait_until(self, deadline: float) -> None:
        while not self._stop.is_set():
            now = float(self.clock())
            rest = float(deadline) - now
            if rest <= 0:
                return
            self._stop.wait(min(rest, 0.25))

    def _job_camera(self, rid: str) -> str:
        with self._lock:
            req = self._requests.get(str(rid))
        return str(getattr(req, "camera_id", "") or "")

    @staticmethod
    def _pick_fair(pending, rotation) -> tuple:
        """Elige el siguiente trabajo por cámara en round-robin (AC12).

        Evita que una cámara ruidosa con muchas peticiones en cola bloquee el
        servicio de las demás; dentro de cada cámara se conserva el orden FIFO.
        """
        # Rotación: las cámaras nuevas se añaden al final; se atiende la
        # primera cámara de la cola de prioridad que tenga trabajo pendiente.
        todas = sorted({c for (_an, c) in pending.values()})
        for cam in todas:
            if cam not in rotation:
                rotation.append(cam)
        present = [c for c in list(rotation) if c in todas]
        if not present:
            rid = next(iter(pending))
            return rid, pending.pop(rid)
        cam = present[0]
        rid = None
        for cand_rid, (_an, c) in pending.items():
            if c == cam:
                rid = cand_rid
                break
        if rid is None:  # pragma: no cover — defensive
            rid = next(iter(pending))
            cam = pending[rid][1]
        job = pending.pop(rid)
        try:
            rotation.remove(cam)
        except ValueError:
            pass
        rotation.append(cam)
        return rid, job

    def _resolver_loop(self) -> None:
        # V4.12: VARIOS resolutores en paralelo (hasta `max_decode`). Antes un
        # único bucle hacía snapshot/decode/entrega de uno en uno: la cola
        # crecía (78 pendientes de 80 peticiones en oficina el 30-dic) y el
        # semáforo de decodes nunca llegaba a usarse en paralelo.
        from concurrent.futures import ThreadPoolExecutor

        pending: dict = {}
        rotation: collections.deque = collections.deque()
        # Trabajos Waiting_tail reprogramados: (mono_due, rid, analyzer).
        delayed: list[tuple] = []
        delayed_lock = threading.Lock()
        maxw = max(1, int(getattr(self.cfg, "max_decode", 2) or 2))
        inflight = {"n": 0}
        inflight_lock = threading.Lock()
        # V4.12: una sola resolución por cámara a la vez. Con el resolutor en
        # paralelo, dos ventanas solapadas de la MISMA cámara se decodificaban
        # a la vez y la asociación global 1:1 las declaraba ambiguas (8 de 16
        # en 4,5 min en oficina). Cámaras distintas siguen en paralelo.
        cam_locks: dict = {}
        cam_locks_lock = threading.Lock()

        def _cam_lock(cam):
            key = str(cam or "")
            with cam_locks_lock:
                lk = cam_locks.get(key)
                if lk is None:
                    lk = cam_locks[key] = threading.Lock()
                return lk

        ex = ThreadPoolExecutor(max_workers=maxw, thread_name_prefix="hq-res")

        def _job(req_id, analyzer, _cid):
            rid_j = str(req_id)
            with inflight_lock:
                self._inflight.add(rid_j)
            try:
                with _cam_lock(_cid):
                    self._resolver_uno(str(req_id), analyzer)
            except Exception as exc:  # noqa: BLE001 — nunca muere el worker
                self._note_motive(f"resolver_error:{type(exc).__name__}")
            finally:
                with inflight_lock:
                    self._inflight.discard(rid_j)
                rid = str(req_id)
                requeue_job = None
                late = self._tail_requeue.pop(rid, None)
                terminal_now = False
                with self._lock:
                    self._enqueued.discard(rid)
                    if rid in self._extension_pending:
                        requeue_job = (rid,
                                       self._extension_pending.pop(rid))
                        late = None
                    elif late is None:
                        self._terminal_requests.add(rid)
                        self._tail_first_seen.pop(rid, None)
                        self._tail_attempts.pop(rid, None)
                        terminal_now = True
                if terminal_now:
                    # La ventana ya no está en uso: liberar la reserva.
                    self._liberar_ventana(_cid, rid)
                if late is not None:
                    with self._lock:
                        self._enqueued.add(rid)
                    with delayed_lock:
                        delayed.append((float(late[0]), rid, late[1]))
                        delayed.sort(key=lambda item: float(item[0]))
                if requeue_job is not None:
                    with self._lock:
                        self._enqueued.add(rid)
                    try:
                        self._queue.put_nowait(requeue_job)
                        self.counters["hq_windows_requeued"] += 1
                    except queue.Full:
                        with self._lock:
                            self._enqueued.discard(rid)
                            self._terminal_requests.add(rid)
                        self._note_missing("cola_llena_extension")
                with inflight_lock:
                    inflight["n"] = max(0, int(inflight["n"]) - 1)

        try:
            while not self._stop.is_set():
                # Trabajos cuyo retardo ya venció.
                with delayed_lock:
                    while delayed and float(delayed[0][0]) <= self.mono():
                        _due, d_rid, d_an = delayed.pop(0)
                        pending[d_rid] = (d_an, self._job_camera(d_rid))
                # Acumular trabajos disponibles sin bloquear.
                while True:
                    try:
                        rid, analyzer = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    rid = str(rid)
                    pending[rid] = (analyzer, self._job_camera(rid))
                if not pending:
                    with delayed_lock:
                        due = float(delayed[0][0]) if delayed else None
                    if due is not None:
                        wait = max(0.01, due - self.mono())
                        self._stop.wait(min(wait, 0.25))
                        continue
                    try:
                        rid, analyzer = self._queue.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    rid = str(rid)
                    pending[rid] = (analyzer, self._job_camera(rid))
                with inflight_lock:
                    lleno = int(inflight["n"]) >= maxw
                if lleno:
                    self._stop.wait(0.05)
                    continue
                req_id, (analyzer, _cid) = self._pick_fair(pending, rotation)
                self.counters["hq_fair_dispatches"] += 1
                with inflight_lock:
                    inflight["n"] += 1
                try:
                    ex.submit(_job, str(req_id), analyzer, _cid)
                except Exception:  # noqa: BLE001
                    with inflight_lock:
                        inflight["n"] = max(0, int(inflight["n"]) - 1)
                    pending[str(req_id)] = (analyzer, _cid)
                    self._stop.wait(0.2)
        finally:
            try:
                ex.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass

    def _decoder_default(self):
        if self._decoder is not None:
            return self._decoder
        from motor.core.hq_frame_provider import decodificar_ventana_ffmpeg

        def _dec(snap, t0, t1, timeout_s=20.0):
            return decodificar_ventana_ffmpeg(snap, t0, t1,
                                              timeout_s=timeout_s)
        return _dec

    def _resolver_uno(self, request_id: str, analyzer) -> None:
        rid = str(request_id)
        with self._lock:
            if rid in self._terminal_requests:
                # Descartada por el cupo de la cola: no se decodifica.
                return
            req = self._requests.get(rid)
        if req is None:
            return
        if self.ledger is not None:
            st = self.ledger.get(rid)
            if st is not None and st.state == "ACKED":
                # AC09: ya entregado y confirmado; nunca se reprocesa.
                return
        cid = str(req.camera_id)
        ring = self.buffers.get(cid)
        if ring is None:
            self._ledger_transition(rid, "ERROR", reason="sin_tap")
            self._note_missing("sin_tap", cid)
            return
        w_start = float(req.window_start if req.window_start is not None
                        else req.first_ts)
        w_end = float(req.window_end if req.window_end is not None
                      else req.last_ts + self.cfg.post_s)
        # V4.12: ventana ya caducada -> no se decodifica. Antes se gastaba el
        # turno y el consumo la rechazaba por `stale` (NACK del 30-dic).
        _max_age = float(getattr(self.cfg, "max_age_s", 300.0) or 0.0)
        if _max_age > 0.0:
            try:
                _end_age = float(req.window_end
                                 if req.window_end is not None else w_end)
                _old = float(self.clock()) - _end_age
            except (TypeError, ValueError):
                _old = 0.0
            if _old > _max_age:
                self.counters["hq_windows_too_old"] += 1
                self._ledger_transition(rid, "EXPIRED",
                                        reason="window_too_old")
                self._trace_update(rid, stage="sin_ventana",
                                   outcome="sin_ventana",
                                   motivo="window_too_old")
                self._note_missing("window_too_old", cid)
                self._note_motive("window_too_old")
                return
        # V4.11: la espera del margen posterior es NO BLOQUEANTE. Antes se
        # bloqueaba hasta post_wait_max_s por cada pase (con 50 pases en cola
        # el resolutor se atascaba). Ahora se intenta el snapshot y, si el
        # tail aún no alcanza w_end, se reprograma vía waiting_tail.
        # V4.10 (AC03): el `waiting_tail` (la cola aún no alcanza t1) NO se
        # descarta ni bloquea al resolutor: se reprograma con espera acotada
        # por tail_wait_max_s (RTSP con retardo de buffering del main).
        snap = ring.snapshot_decodificable_detalle(
            w_start, w_end, margen_s=max(1.0, float(self.cfg.pre_s)))
        if not snap.get("ok") and str(snap.get("motivo")) == "waiting_tail":
            self._ledger_transition(rid, "WAITING_TAIL",
                                    reason="waiting_tail")
            budget = float(getattr(self.cfg, "tail_wait_max_s", 30.0) or 0.0)
            # Presupuesto ADAPTADO al desfase real PTS<->llegada del main
            # (RTSP con buffering/retraso de reloj): esperar lo necesario para
            # que el tail alcance la ventana, con tope de seguridad.
            try:
                idx_now = ring.indice()
                last_pts = idx_now.get("last_ts")
                if last_pts is not None:
                    lag = max(0.0, float(self.clock()) - float(last_pts))
                    if lag > 1.0:
                        budget = max(budget, min(240.0, lag + 15.0))
            except Exception:  # noqa: BLE001
                pass
            if budget > 0.0 and not self._stop.is_set():
                first = self._tail_first_seen.setdefault(rid, self.mono())
                elapsed = self.mono() - float(first)
                attempts = int(self._tail_attempts.get(rid, 0))
                if elapsed < budget and attempts < 1200:
                    self._tail_attempts[rid] = attempts + 1
                    self.counters["hq_waiting_tail_retries"] = int(
                        self.counters.get("hq_waiting_tail_retries", 0)) + 1
                    self._tail_requeue[rid] = (self.mono() + 0.5, analyzer)
                    return
            self._tail_first_seen.pop(rid, None)
            self._tail_attempts.pop(rid, None)
        # V4.11: tolerancia a ventana PARCIAL (hueco/keyframe posterior) solo
        # cuando el tail ya está presente; se registra cobertura y motivo.
        if (not snap.get("ok")
                and str(snap.get("motivo")) != "waiting_tail"
                and hasattr(ring, "snapshot_parcial_detalle")):
            try:
                alt = ring.snapshot_parcial_detalle(
                    w_start, w_end,
                    margen_s=max(1.0, float(self.cfg.pre_s)))
            except Exception:  # noqa: BLE001
                alt = None
            if alt and alt.get("ok"):
                snap = alt
                self.counters["hq_partial_windows"] += 1
                self._note_motive("ventana_parcial:"
                                  + str(alt.get("motivo_original") or
                                        "sin_detalle"))
        if not snap.get("ok"):
            motivo = str(snap.get("motivo") or "snapshot_fail")
            self._ledger_transition(
                rid, "EXPIRED" if motivo in ("waiting_tail", "head_evicted",
                                             "head_truncado") else "ERROR",
                reason=motivo)
            self._trace_update(rid, stage="sin_ventana",
                               outcome="sin_ventana", motivo=motivo)
            self._note_missing(motivo, cid)
            self._note_motive(f"snapshot:{motivo}")
            return
        with self._lock:
            self._cam(cid)["ventanas_ok"] += 1
        self.counters["hq_snapshots_ok"] += 1
        coverage = str(snap.get("cobertura") or "")
        coverage_reason = str(snap.get("motivo_original") or "")
        if not coverage:
            coverage = "parcial" if snap.get("truncado") else "completa"
            if coverage == "parcial" and not coverage_reason:
                coverage_reason = "head_truncado"
        self._trace_update(rid, stage="snapshot_ok", coverage=coverage,
                           coverage_reason=coverage_reason)
        self._ledger_transition(rid, "SNAPSHOT_RESERVED",
                                reason="snapshot_ok")
        # Decode acotado por semáforo global (máx simultáneos).
        if not self._decode_sem.acquire(timeout=self.max_decode_wait_s):
            self._ledger_transition(rid, "EXPIRED",
                                    reason="decode_saturado")
            self._note_missing("decode_saturado", cid)
            return
        self._ledger_transition(rid, "DECODING", reason="decode_inicio")
        try:
            try:
                if snap.get("jpeg_frames") is not None:
                    # V4.10 (D02): fuente MJPEG -> decodificar JPEG nativos.
                    jdec = getattr(self, "_jpeg_decoder", None)
                    if jdec is None:
                        from motor.core.hq_frame_provider import (
                            decodificar_ventana_jpeg)
                        jdec = decodificar_ventana_jpeg
                    frames = jdec(snap, w_start, w_end,
                                  timeout_s=float(self.cfg.decode_timeout_s))
                else:
                    dec = self._decoder_default()
                    frames = dec(snap, w_start, w_end,
                                 timeout_s=float(self.cfg.decode_timeout_s))
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                motivo = ("decode_timeout" if "timeout" in msg.lower()
                          else "decode_error")
                self.counters["hq_decode_timeouts" if motivo == "decode_timeout"
                              else "hq_decode_errors"] += 1
                self._ledger_transition(rid, "ERROR", reason=motivo)
                self._trace_update(rid, stage="decode_error",
                                   outcome="error_decodificacion",
                                   motivo=motivo)
                self._note_missing(motivo, cid)
                self._note_motive(f"{motivo}:{msg[:60]}")
                return
        finally:
            self._decode_sem.release()
        frames = [f for f in (frames or []) if isinstance(f, dict)]
        if not frames:
            self._ledger_transition(rid, "REJECTED_NO_FACE",
                                    reason="decode_sin_frames")
            self._trace_update(rid, stage="sin_frames",
                               outcome="sin_frames",
                               motivo="decode_sin_frames")
            self._note_missing("decode_sin_frames", cid)
            return
        # Límite de frames por ventana (muestreo equiespaciado, conservando
        # los más cercanos al pase).
        frames = sorted(frames, key=lambda f: float(f.get("ts", 0.0)))
        if len(frames) > int(self.cfg.max_frames):
            step = len(frames) / float(self.cfg.max_frames)
            frames = [frames[int(i * step)]
                      for i in range(int(self.cfg.max_frames))]
        tol = float(self.cfg.clock_tol_s)
        frames = [f for f in frames
                  if (w_start - tol) <= float(f.get("ts", 0.0)) <= (w_end + tol)]
        if not frames:
            self._ledger_transition(rid, "REJECTED_NO_FACE",
                                    reason="frames_fuera_de_ventana")
            self._trace_update(rid, stage="sin_frames",
                               outcome="sin_frames",
                               motivo="frames_fuera_de_ventana")
            self._note_missing("frames_fuera_de_ventana", cid)
            return
        self.counters["hq_frames_decoded"] += len(frames)
        with self._lock:
            self._cam(cid)["frames_decodificados"] += len(frames)
        self._trace_update(rid, stage="decodificada",
                           frames_decoded=int(len(frames)))
        self._ledger_transition(rid, "ANALYZED", reason="ventana_decodificada")
        self._last_reject_reason = ""
        mejor = self._elegir_mejor(req, frames, analyzer, cid)
        if mejor is None:
            motivo = str(getattr(self, "_last_reject_reason", "") or "")
            estado = {"ambiguo": "REJECTED_AMBIGUOUS",
                      "unknown": "REJECTED_UNKNOWN"}.get(
                          motivo.split(":", 1)[0], "REJECTED_NO_FACE")
            self._ledger_transition(rid, estado, reason=motivo or "sin_cara")
            self._trace_update(rid, stage="sin_candidato",
                               outcome="sin_candidato",
                               motivo=motivo or "sin_cara")
            return
        if coverage != "completa":
            try:
                mejor = dataclasses.replace(
                    mejor, window_coverage=coverage,
                    window_reason=coverage_reason)
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self._cam(cid)["candidatos"] += 1
            self.counters["hq_candidates_delivered"] += 1
        self._trace_update(
            rid, stage="candidato", outcome="entregado",
            candidate_delivered=True, coverage=coverage,
            coverage_reason=coverage_reason,
            score=float(getattr(mejor, "score", 0.0) or 0.0),
            sharpness=((mejor.association or {}).get("score") or {}).get(
                "sharpness") if isinstance(mejor.association, dict) else None,
            face_px=((mejor.association or {}).get("score") or {}).get(
                "face_px") if isinstance(mejor.association, dict) else None)
        # Solo tras el envío real al consumidor se entra en DELIVERING; el
        # estado ACKED exige el ACK confirmado (AC08).
        self._ledger_transition(rid, "DELIVERING", reason="candidato_enviado")
        if callable(self.on_candidate):
            try:
                self.on_candidate(req, mejor)
            except Exception as exc:  # noqa: BLE001
                self._note_motive(f"callback_error:{type(exc).__name__}")
                self._trace_update(rid, outcome="error_callback",
                                   motivo=f"callback_error:{type(exc).__name__}")
                if self.ledger is not None:
                    self.ack_request(rid, ok=False, reason="callback_error")

    def _run_analyzer(self, analyzer, img) -> tuple[str, list]:
        """Ejecuta el analizador histórico y CLASIFICA el resultado.

        Nunca convierte un fallo de integración en "sin caras". Devuelve
        (status, faces). Acepta el analizador tipado (dict con "status") y el
        legado (lista de caras).
        """
        self.counters["hq_detector_calls"] += 1
        if not callable(analyzer):
            self.counters["hq_detector_errors"] += 1
            self.counters["hq_detector_unavailable"] += 1
            self._note_motive(f"detector:{DETECTOR_UNAVAILABLE}")
            return DETECTOR_UNAVAILABLE, []
        try:
            res = analyzer(img)
        except InvalidDetectorSize:
            self.counters["hq_detector_errors"] += 1
            self.counters["hq_detector_invalid_config"] += 1
            self._note_motive(f"detector:{DETECTOR_INVALID_CONFIG}")
            return DETECTOR_INVALID_CONFIG, []
        except TimeoutError:
            self.counters["hq_detector_errors"] += 1
            self.counters["hq_detector_timeout"] += 1
            self._note_motive(f"detector:{DETECTOR_TIMEOUT}")
            return DETECTOR_TIMEOUT, []
        except Exception:  # noqa: BLE001
            self.counters["hq_detector_errors"] += 1
            self.counters["hq_detector_internal_error"] += 1
            self._note_motive(f"detector:{DETECTOR_INTERNAL_ERROR}")
            return DETECTOR_INTERNAL_ERROR, []
        if isinstance(res, dict) and "status" in res:
            status = str(res.get("status"))
            faces = list(res.get("faces") or [])
            if is_detector_error(status):
                self.counters["hq_detector_errors"] += 1
                self.counters[f"hq_{status}"] += 1
                self._note_motive(f"detector:{status}")
                return status, []
            self.counters["hq_detector_ok"] += 1
            if faces:
                self.counters["hq_detector_ok_faces"] += 1
            else:
                self.counters["hq_detector_ok_empty"] += 1
            return status, faces
        faces = list(res or [])
        self.counters["hq_detector_ok"] += 1
        if faces:
            self.counters["hq_detector_ok_faces"] += 1
            return DETECTOR_OK_FACES, faces
        self.counters["hq_detector_ok_empty"] += 1
        return DETECTOR_OK_EMPTY, []

    def _requests_for_frame(self, req: PassRequest, ts: float) -> list:
        """Peticiones de la MISMA cámara activas en el instante ``ts``.

        Incluye siempre la petición actual. Excluye terminales para que una
        pista vieja no bloquee asociaciones nuevas (AC06/AC08).
        """
        tol = float(self.cfg.clock_tol_s)
        out = [req]
        with self._lock:
            others = list(self._requests.values())
            terminales = set(self._terminal_requests)
        for other in others:
            if other.request_id == req.request_id:
                continue
            if str(other.camera_id) != str(req.camera_id):
                continue
            if other.request_id in terminales:
                # V4.12: una petición YA resuelta no bloquea el emparejamiento
                # de otra. Se retenían y, como las ventanas se solapan mucho
                # entre pistas, producían `asociacion_ambigua` en masa (85 de
                # 139 peticiones cerradas en oficina el 30-dic). Solo compiten
                # las que siguen vivas.
                continue
            lo = min(float(other.first_ts), float(other.last_ts),
                     float(other.window_start or other.first_ts)) - tol
            hi = max(float(other.first_ts), float(other.last_ts),
                     float(other.window_end or other.last_ts)) + tol
            if lo <= float(ts) <= hi:
                out.append(other)
        return out

    def _analizar_region_nativa(self, analyzer, img, req, geometry, ts,
                                main_size, sub_size) -> list:
        """V4.11: detecta sobre el RECORTE NATIVO de la zona del paso.

        Usa el main a resolución nativa (nunca upscaling): mapea la ROI del
        substream al main, recorta con margen y ejecuta el detector sobre el
        recorte. Las cajas se devuelven en coordenadas del frame principal.
        """
        if geometry is None:
            return []
        try:
            roi = None
            max_ext = float(getattr(self.cfg, "association_max_extrap_s", 2.0))
            if req.samples:
                roi = interpolar_roi(req.samples, ts, max_extrap_s=max_ext)
            if roi is None:
                roi = req.roi_norm
            if roi is None:
                return []
            mapped = map_roi_a_main(roi, geometry, sub_size, main_size)
            if mapped is None:
                return []
            mw, mh = float(main_size[0]), float(main_size[1])
            h, w = img.shape[:2]
            x1 = max(0.0, float(mapped[0]) * w)
            y1 = max(0.0, float(mapped[1]) * h)
            x2 = min(float(w), float(mapped[2]) * w)
            y2 = min(float(h), float(mapped[3]) * h)
            bx = max(8.0, (x2 - x1) * 0.30)
            by = max(8.0, (y2 - y1) * 0.30)
            px1 = max(0, int(round(x1 - bx)))
            py1 = max(0, int(round(y1 - by)))
            px2 = min(int(w), int(round(x2 + bx)))
            py2 = min(int(h), int(round(y2 + by)))
            if (px2 - px1) < 24 or (py2 - py1) < 24:
                return []
            # Si el recorte ocupa casi todo el frame no aporta nada nuevo.
            if ((px2 - px1) * (py2 - py1)) > 0.85 * w * h:
                return []
            crop = img[py1:py2, px1:px2]
            self.counters["hq_region_crop_calls"] += 1
            # V4.12: el recorte lleva su propio tamaño de detector (menor que
            # el del frame completo; ver `_analyzer_crop`).
            _st, crops = self._run_analyzer(
                getattr(self, "_analyzer_crop", None) or analyzer, crop)
            out = []
            for f in crops:
                fd = _face_dict(f)
                bb = fd.get("bbox") or [0, 0, 0, 0]
                out.append({**fd, "bbox": [
                    float(bb[0]) + px1, float(bb[1]) + py1,
                    float(bb[2]) + px1, float(bb[3]) + py1]})
            if out:
                self.counters["hq_region_crop_faces"] += len(out)
            return out
        except Exception:  # noqa: BLE001 — nunca rompe el análisis
            return []

    def _elegir_mejor(self, req: PassRequest, frames: list, analyzer,
                      cid: str) -> HistoryFrame | None:
        cid_key = str(req.camera_id)
        best = None
        best_score = -1.0
        best_info = None
        reject_reason = ""
        candidates: list[dict] = []
        for f in frames:
            ts = float(f.get("ts", 0.0))
            img = f.get("frame")
            if img is None:
                continue
            try:
                shape = getattr(img, "shape", None)
                if shape is not None and len(shape) >= 2:
                    main_size = (int(shape[1]), int(shape[0]))
                else:
                    main_size = req.ref_size or (0, 0)
                sub_size = req.ref_size or main_size
                # Geometría primero (para el recorte nativo por región).
                geometry = None
                if req.ref_size is not None and main_size != (0, 0):
                    with self._lock:
                        spec = dict(self._specs.get(cid_key, {}) or {})
                    profile_sig = (getattr(req, "geometry_key", "")
                                   or str(spec.get("source_kind") or ""))
                    gkw = {"profile_sig": profile_sig,
                           "source_profile": spec.get("source_profile")}
                    if self.sub_jpeg_provider is not None:
                        sub_jpg = None
                        try:
                            sub_jpg = self.sub_jpeg_provider(cid_key, ts)
                        except Exception:  # noqa: BLE001
                            sub_jpg = None
                        mjpg = None
                        if sub_jpg:
                            try:
                                import cv2
                                ok, buf = cv2.imencode(
                                    ".jpg", img,
                                    [cv2.IMWRITE_JPEG_QUALITY, 80])
                                mjpg = buf.tobytes() if ok else None
                            except Exception:  # noqa: BLE001
                                mjpg = None
                        gkw["sub_jpeg"] = sub_jpg
                        gkw["main_jpeg"] = mjpg
                    geometry = self.geometry.get(
                        cid_key, sub_size, main_size, **gkw)
                status, faces = self._run_analyzer(analyzer, img)
                # V4.11: segunda búsqueda en el recorte NATIVO de la zona del
                # paso (caras pequeñas/lejanas que el frame completo no ve).
                region_faces = self._analizar_region_nativa(
                    analyzer, img, req, geometry, ts, main_size, sub_size)
                if region_faces:
                    if not faces:
                        faces = region_faces
                    else:
                        merged = list(faces)
                        for rf in region_faces:
                            rb = _face_dict(rf).get("bbox")
                            if not rb:
                                continue
                            dup = False
                            for ex in merged:
                                eb = _face_dict(ex).get("bbox")
                                if eb and _iou(rb, eb) >= 0.3:
                                    dup = True
                                    break
                            if not dup:
                                merged.append(rf)
                        faces = merged
                if faces:
                    self.counters["hq_frames_face_detected"] += 1
                    with self._lock:
                        self._cam(cid_key)["caras_detectadas"] += 1
                # AC06: asociación 1:1 GLOBAL del frame. Si otra pista activa
                # de la misma cámara compite por la misma cara o cruza su
                # trayectoria, ambas quedan ambiguas (nunca gana el orden).
                reqs_frame = self._requests_for_frame(req, ts)
                if len(reqs_frame) > 1:
                    global_assoc = asociar_caras_global(
                        reqs_frame, faces, main_size, geometry,
                        require_geometry=bool(self.cfg.require_geometry),
                        t=ts,
                        max_extrap_s=float(getattr(
                            self.cfg, "association_max_extrap_s", 2.0)))
                    assoc = global_assoc.get(req.request_id) or {
                        "state": "unknown", "face_index": None,
                        "reason": "sin_asociacion_global"}
                else:
                    assoc = asociar_cara(
                        req, faces, main_size, geometry,
                        require_geometry=bool(self.cfg.require_geometry),
                        t=ts,
                        max_extrap_s=float(getattr(
                            self.cfg, "association_max_extrap_s", 2.0)))
                state = assoc.get("state")
                if state == "none":
                    continue
                if state == "ambiguous":
                    self.counters["hq_association_ambiguous"] += 1
                    with self._lock:
                        self._cam(cid_key)["ambiguas"] += 1
                    if not reject_reason:
                        reject_reason = "ambiguo:asociacion_ambigua"
                    self._note_motive("asociacion_ambigua")
                    continue
                if state == "unknown":
                    self.counters["hq_association_unknown"] += 1
                    with self._lock:
                        self._cam(cid_key)["desconocidas"] += 1
                    if not reject_reason:
                        reject_reason = (f"unknown:"
                                         f"{assoc.get('reason')}")
                    self._note_motive(f"asociacion_unknown:"
                                      f"{assoc.get('reason')}")
                    continue
                face_idx = assoc.get("face_index")
                face = faces[face_idx]
                fdict = _face_dict(face)
                bbox = fdict.get("bbox")
                score_info = puntuar_frame(
                    img, bbox, det_score=fdict.get("det_score", 0.0),
                    capture_ts=ts, window_start=req.window_start,
                    window_end=req.window_end,
                    yaw=fdict.get("yaw"), pitch=fdict.get("pitch"))
                self.counters["hq_frames_associated"] += 1
                with self._lock:
                    self._cam(cid_key)["asociadas"] += 1
                crop = _recortar_nativo(img, bbox)
                if crop is None:
                    continue
                entry = {"crop": crop, "ts": ts, "face": fdict,
                         "assoc": assoc, "score_info": score_info,
                         "frame": f, "size": main_size,
                         "face_idx": face_idx}
                candidates.append(entry)
                if score_info["score"] > best_score:
                    best_score = score_info["score"]
                    best = entry
                    best_info = assoc
            except Exception as exc:  # noqa: BLE001
                self._note_motive(f"frame_error:{type(exc).__name__}")
                continue
        if best is None:
            self._last_reject_reason = reject_reason or "sin_cara"
            self._note_motive("sin_candidato")
            return None
        crop = best["crop"]
        jpeg = crop["jpeg"]
        sha = hashlib.sha256(jpeg).hexdigest()
        frame = best["frame"]
        # V4.10 (D08): NUNCA inventar packet_seq/keyframe_seq/codec = 0/"h264".
        # Solo se propaga lo que el decoder devolvió de forma trazable; si
        # falta, queda None (el worker lo rechaza como unknown).
        kf_raw = frame.get("keyframe_seq")
        try:
            keyframe_seq = (int(kf_raw) if kf_raw is not None else None)
        except (TypeError, ValueError):
            keyframe_seq = None
        pkt_raw = frame.get("packet_seq")
        try:
            packet_seq = (int(pkt_raw) if pkt_raw is not None else None)
        except (TypeError, ValueError):
            packet_seq = None
        codec_val = str(frame.get("codec") or "").lower()
        unc_raw = frame.get("incertidumbre_s")
        try:
            clock_unc = (float(unc_raw) if unc_raw is not None else None)
        except (TypeError, ValueError):
            clock_unc = None
        # Trazabilidad de paquete/keyframe: se propaga si el decoder lo trajo.
        assoc = dict(best["assoc"])
        assoc["score"] = best["score_info"]
        assoc["face_bbox"] = best["face"]["bbox"]
        assoc["faces_candidates"] = int(assoc.get("candidates", 1) or 1)
        fdict = best["face"]
        faces_tuple = ({"bbox": fdict.get("bbox"),
                        "det_score": fdict.get("det_score"),
                        "yaw": fdict.get("yaw"),
                        "pitch": fdict.get("pitch"),
                        "associated": True},)
        # Lote diverso de originales de la misma pista/paso. No se elige por
        # parecido a una identidad (sesgaría la recuperación): score de
        # calidad/pose del frame + separación temporal y hash distinto.
        try:
            limit = max(1, min(8, int(getattr(self.cfg, "recovery_max_members",
                                                  4) or 4)))
        except (TypeError, ValueError):
            limit = 4
        # MEJOR primero (score descendente); el desempate temporal es estable.
        ordered = sorted(candidates, key=lambda c: (
            -(float(c["score_info"].get("score", 0.0))),
            float(c["ts"]), str((c.get("frame") or {}).get("packet_seq", ""))))
        members: list[dict] = []
        seen_hash: set[str] = set()
        seen_ts: list[float] = []
        for cand in ordered:
            cr = cand.get("crop") or {}
            jpg = cr.get("jpeg") if isinstance(cr, dict) else None
            if not jpg:
                continue
            digest = hashlib.sha256(jpg).hexdigest()
            if digest in seen_hash:
                continue
            ts_c = float(cand.get("ts", 0.0))
            if seen_ts and any(abs(ts_c - t) < 0.15 for t in seen_ts):
                continue
            seen_hash.add(digest)
            seen_ts.append(ts_c)
            fr = cand.get("frame") or {}
            members.append({
                "jpeg": jpg,
                "capture_ts": ts_c,
                "sha256": digest,
                "score": float(cand["score_info"].get("score", 0.0)),
                "crop_roi": list(cr.get("crop_roi") or ()),
                "crop_px": list(cr.get("crop_px") or ()),
                "face_bbox": list(cand["face"].get("bbox") or ()),
                "source_size": [int(v) for v in cand.get("size", ())][:2],
                "packet_seq": fr.get("packet_seq"),
                "keyframe_seq": fr.get("keyframe_seq"),
                "pts": fr.get("pts_presentacion"),
                "clock_uncertainty_s": fr.get("incertidumbre_s"),
                "association": dict(cand.get("assoc") or {}),
                "faces": ({"bbox": cand.get("face", {}).get("bbox"),
                           "det_score": cand.get("face", {}).get("det_score"),
                           "yaw": cand.get("face", {}).get("yaw"),
                           "pitch": cand.get("face", {}).get("pitch"),
                           "associated": True},),
                "original_id": str(
                    fr.get("packet_seq") if fr.get("packet_seq") is not None
                    else digest),
            })
            if len(members) >= limit:
                break
        # K=1 conserva el contrato histórico (candidato único, ACK padre).
        recovery_members = tuple(members) if len(members) > 1 else ()
        return HistoryFrame(
            camera_id=str(req.camera_id),
            local_id=int(req.local_id),
            capture_ts=float(best["ts"]),
            capture_mono=float(self.mono()),
            pts=frame.get("pts_presentacion"),
            clock_uncertainty_s=clock_unc,
            jpeg=jpeg,
            width=int(crop["width"]),
            height=int(crop["height"]),
            packet_seq=packet_seq,
            keyframe_seq=keyframe_seq,
            codec=codec_val,
            source_size=(int(best["size"][0]), int(best["size"][1])),
            association=assoc,
            faces=faces_tuple,
            request_id=str(req.request_id),
            event_id=str(req.event_id),
            session_key=str(req.session_key),
            track_id=str(req.track_id),
            window_start=(float(req.window_start)
                          if req.window_start is not None else None),
            window_end=(float(req.window_end)
                        if req.window_end is not None else None),
            crop_roi=tuple(float(v) for v in crop["crop_roi"]),
            crop_px=tuple(int(v) for v in crop["crop_px"]),
            sha256=sha,
            treatment="original",
            score=float(best_score),
            face_bbox=tuple(float(v) for v in best["face"]["bbox"]),
            frame_source_kind=str(frame.get("source_kind")
                                  or "native_decoded_frame"),
            source_jpeg_sha256=(hashlib.sha256(frame["jpeg_original"]).hexdigest()
                                if frame.get("jpeg_original") else ""),
            recovery_members=recovery_members,
        )

    def _salud_por_camara(self) -> dict:
        """Estado funcional honesto por cámara (no "operativo" por existir)."""
        out: dict = {}
        now = float(self.clock())
        stale_s = max(2.0 * float(self.cfg.window_s),
                      float(self.cfg.window_s) + 10.0)
        with self._lock:
            cams = list(self._specs)
            pcs = {k: dict(v) for k, v in self.por_camara.items()}
        for cid in cams:
            buf = self.buffers.get(cid)
            st = pcs.get(cid) or {}
            if buf is None:
                out[cid] = "SOURCE_UNAVAILABLE"
                continue
            try:
                idx = buf.indice()
            except Exception:  # noqa: BLE001
                idx = {}
            n = int(idx.get("packets") or 0)
            last = idx.get("last_ts")
            if n == 0:
                out[cid] = "WARMING"
                continue
            # Frescura por LLEGADA real (no por PTS): un main con retraso de
            # PTS pero recibiendo paquetes ahora NO está degradado.
            arrival = st.get("ultimo_paquet_wall")
            if arrival is not None:
                age = now - float(arrival)
            else:
                age = (now - float(last)) if last is not None else None
            if age is not None and age > stale_s:
                out[cid] = "DEGRADED"
                continue
            if (st.get("caras_detectadas", 0) or 0) > 0 \
                    or (st.get("frames_decodificados", 0) or 0) > 0:
                out[cid] = "HEALTHY"
            else:
                out[cid] = "HISTORY_AVAILABLE"
        return out

    # -- estado ----------------------------------------------------------
    def stats(self) -> dict:
        with self._lock:
            c = dict(self.counters)
            return {
                "enabled": bool(self.cfg.enabled),
                "window_s": self.cfg.window_s,
                "max_window_s": self.cfg.max_window_s,
                "pre_s": self.cfg.pre_s,
                "post_s": self.cfg.post_s,
                "max_decode": self.cfg.max_decode,
                "max_frames": self.cfg.max_frames,
                "clock_tol_s": self.cfg.clock_tol_s,
                "require_geometry": bool(self.cfg.require_geometry),
                "buffer_retention_s": self.cfg.window_s,
                "camaras": len(self._specs),
                "taps": len(self.taps),
                "buffers": len(self.buffers),
                "queue_depth": self._queue.qsize(),
                "pending_work": len(self._enqueued),
                "pending_deferred": len(self._tail_requeue),
                "counters": c,
                "window_missing": dict(self.window_missing),
                "motives": dict(self.motives),
                "geometry": self.geometry.stats(),
                "ledger": (self.ledger.stats() if self.ledger is not None
                           else {"enabled": False}),
                "ledger_accounting": (self.ledger.accounting()
                                      if self.ledger is not None else None),
                "pass_trace": self.pass_trace()[-64:],
                "pass_outcomes": dict(collections.Counter(
                    e.get("outcome", "") for e in
                    self._pass_trace.values())),
                "pass_coverages": dict(collections.Counter(
                    e.get("coverage", "") for e in
                    self._pass_trace.values())),
                "jpeg_sources": {
                    cid: src.stats()
                    for cid, src in self.jpeg_sources.items()
                },
                "salud_por_camara": self._salud_por_camara(),
                "por_camara": {k: dict(v) for k, v in self.por_camara.items()},
            }
