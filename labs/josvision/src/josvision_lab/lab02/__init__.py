"""LAB02 · Cámara de laboratorio y respuesta local (componentes de laboratorio).

Todo vive en ``josvision_lab``: ``packages/josvision`` no cambia (solo biblioteca estándar).
Los componentes con hardware (cámara USB/RTSP real, segundo teléfono) tienen pruebas
SINTÉTICAS con dobles de prueba; la verificación física está pendiente.
"""
from __future__ import annotations

from .distribution import (
    DROP_OLDEST,
    NO_SILENT_LOSS,
    ConsumerMailbox,
    ShareKey,
    SharedInferenceDistributor,
)
from .filters import DirectFilter, EmaFilter, EmaFilter as MovingAverageFilter, OneEuroFilter
from .latency import analyze_latency
from .live_camera import (
    CameraEvent,
    LatestFrameCapture,
    LiveCameraSource,
    OpenCVCamera,
    ScriptedCamera,
    estimate_capture_delay,
)

__all__ = [
    "CameraEvent", "LatestFrameCapture", "LiveCameraSource", "OpenCVCamera", "ScriptedCamera",
    "estimate_capture_delay", "DROP_OLDEST", "NO_SILENT_LOSS", "ConsumerMailbox", "ShareKey",
    "SharedInferenceDistributor", "DirectFilter", "EmaFilter", "MovingAverageFilter",
    "OneEuroFilter", "analyze_latency",
]
