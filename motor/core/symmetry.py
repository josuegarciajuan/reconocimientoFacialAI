"""Simetría de perfil (F4.2.2, EXPERIMENTAL — off por defecto).

Un perfil pierde la mitad del rostro y ArcFace sufre. Este módulo reconstruye
una variante "simétrica" (refleja la mitad visible, alinea a 112×112) para
obtener un embedding AUXILIAR de bajo peso. Nunca es autoridad.

`RF_SYMMETRY`:
  - `off` (default): no se calcula;
  - `shadow`: se calcula/registra y no se usa;
  - `aux`: plantilla auxiliar de bajo peso SOLO si el informe offline demuestra
    que sube perfiles genuinos sin subir impostores.

No hay dependencia de landmarks: si no se dispone de ellos se usa el eje
vertical del recorte (mitad izquierda/derecha). Cualquier fallo degrada a None.
"""
from __future__ import annotations

import numpy as np

TARGET = 112


def mirror_half(img: np.ndarray, side: str = "left") -> np.ndarray | None:
    """Reconstruye el rostro reflejando la mitad VISIBLE.

    - ``side="left"``: la mitad izquierda de la imagen es la visible (se
      refleja en la derecha). Es el comportamiento histórico.
    - ``side="right"``: la visible es la derecha.

    V4.12: antes SIEMPRE se reflejaba la izquierda, así que en un perfil
    girado al otro lado se duplicaba la mitad oculta y se perdía la visible.
    """
    try:
        a = np.asarray(img)
        if a.ndim < 2 or a.shape[1] < 4:
            return None
        h, w = a.shape[:2]
        visible = str(side or "left").lower() == "right"
        if visible:
            half = a[:, (w + 1) // 2:]
            mirror = half[:, ::-1]
            out = np.concatenate([mirror, half], axis=1)
            out = out[:, -w:]
        else:
            half = a[:, : w // 2]
            mirror = half[:, ::-1]
            out = np.concatenate([half, mirror], axis=1)
            out = out[:, :w]
        if out.shape[1] < w:
            out = np.pad(out, ((0, 0), (0, w - out.shape[1]), (0, 0))
                         if a.ndim == 3 else ((0, 0), (0, w - out.shape[1])),
                         mode="edge")
        return out[:, :w]
    except Exception:  # noqa: BLE001
        return None


def mean_line_x(img: np.ndarray) -> float:
    """Columna central (línea media) del recorte, robusta a formas raras."""
    try:
        return float(np.asarray(img).shape[1]) / 2.0
    except Exception:  # noqa: BLE001
        return 0.0


def align_112(img: np.ndarray) -> np.ndarray | None:
    """Reescala a 112×112 (nearest) sin depender de cv2."""
    try:
        a = np.asarray(img)
        h, w = a.shape[:2]
        if h <= 0 or w <= 0:
            return None
        yi = (np.arange(TARGET) * h / TARGET).astype(int).clip(0, h - 1)
        xi = (np.arange(TARGET) * w / TARGET).astype(int).clip(0, w - 1)
        return a[yi][:, xi]
    except Exception:  # noqa: BLE001
        return None


def side_for_pose(pose_label: str | None) -> str:
    """Mitad visible según la etiqueta de pose (convención de yaw del motor).

    yaw > 0 -> ``pi`` / ``m45i`` (rostro girado hacia la derecha de la imagen:
    la mitad visible es la izquierda). yaw < 0 -> ``pd`` / ``m45d``.
    """
    p = str(pose_label or "").lower()
    if p in ("pi", "m45i"):
        return "left"
    if p in ("pd", "m45d"):
        return "right"
    return "left"


def symmetry_crop(img: np.ndarray, side: str = "left") -> np.ndarray | None:
    mirrored = mirror_half(img, side=side)
    return None if mirrored is None else align_112(mirrored)


def symmetry_embedding(embedder, img: np.ndarray, side: str = "left"):
    """Embedding de la variante simétrica (None si no se puede)."""
    try:
        crop = symmetry_crop(img, side=side)
        if crop is None or embedder is None:
            return None
        emb = embedder(crop)
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        return (v / n) if n > 1e-12 else None
    except Exception:  # noqa: BLE001
        return None


def enabled(cfg) -> bool:
    return str(getattr(cfg, "symmetry", "off") or "off").lower() in ("shadow", "aux")
