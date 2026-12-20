"""Proveedores de postura (opcionales, fuera del núcleo ``josvision``).

El núcleo ``packages/josvision`` sigue siendo solo biblioteca estándar y **no cambia**.
Estos módulos viven en el laboratorio y dependen de extras opcionales (``josvision-lab[pose]``);
nunca se importan al cargar ``josvision`` ni durante una reproducción sin proveedor.

Contrato interno:
* ``geometry.py``  geometría de recorte/escala/relleno invertible (sin dependencias).
* ``pose_onnx.py`` proveedor RTMPose ONNX CPU con mapeo a ``JOINTS`` y filtro de escena.
* ``video_pose.py`` adaptador vídeo -> ``Observation(origin="recorded")`` con PTS/FPS declarado.
"""
from __future__ import annotations

from .geometry import FrameGeometry, frame_geometry
from .pose_onnx import (
    COCO17,
    ModelUnavailableError,
    PoseEstimate,
    PoseProvider,
    ProviderForbiddenError,
)

__all__ = [
    "FrameGeometry", "frame_geometry", "COCO17", "ModelUnavailableError",
    "PoseEstimate", "PoseProvider", "ProviderForbiddenError",
]
