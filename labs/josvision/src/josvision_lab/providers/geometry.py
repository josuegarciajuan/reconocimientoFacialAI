"""Geometría invertible de recorte -> escala (letterbox) -> relleno.

Modelo tomado de ``motor/core/stream_buffer.py::compose_geometry`` (sin importarlo): una
transformación describe cómo una coordenada del fotograma ORIGINAL llega a la imagen de
ENTRADA del modelo, y se puede deshacer para devolver puntos normalizados en el fotograma
original ``[0,1]²`` (origen arriba-izquierda).

Solo biblioteca estándar. Sin numpy ni OpenCV.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FrameGeometry:
    """Recorte + escala uniforme + relleno, invertible sin pérdida.

    Orden del pipeline:
    1. recorte ``crop=(x0, y0, x1, y1)`` en píxeles del original;
    2. escala uniforme ``scale`` para caber en ``dst_size``;
    3. relleno ``pad=(left, top)`` hasta ``dst_size`` (centrado).
    """

    src_size: tuple          # (ancho, alto) del fotograma original
    crop: tuple              # (x0, y0, x1, y1) en píxeles del original
    dst_size: tuple          # (ancho, alto) de la entrada del modelo
    scale: float
    resized_size: tuple      # tamaño tras escala (antes del relleno)
    pad: tuple               # (left, top) en píxeles de entrada

    @property
    def src_w(self) -> int:
        return int(self.src_size[0])

    @property
    def src_h(self) -> int:
        return int(self.src_size[1])

    def to_input(self, x: float, y: float) -> tuple:
        """Píxel del ORIGINAL -> píxel de la imagen de entrada del modelo."""
        cx0, cy0 = self.crop[0], self.crop[1]
        return ((x - cx0) * self.scale + self.pad[0], (y - cy0) * self.scale + self.pad[1])

    def from_input(self, x_in: float, y_in: float) -> tuple:
        """Píxel de la imagen de entrada -> coordenada NORMALIZADA del original [0,1]."""
        x = (x_in - self.pad[0]) / self.scale + self.crop[0]
        y = (y_in - self.pad[1]) / self.scale + self.crop[1]
        return (x / self.src_w, y / self.src_h)

    def from_input_px(self, x_in: float, y_in: float) -> tuple:
        """Píxel de la entrada -> píxel del original (sin normalizar)."""
        return ((x_in - self.pad[0]) / self.scale + self.crop[0],
                (y_in - self.pad[1]) / self.scale + self.crop[1])

    def in_source(self, x_norm: float, y_norm: float, eps: float = 1e-9) -> bool:
        """¿La coordenada normalizada cae dentro del fotograma original?"""
        return -eps <= x_norm <= 1.0 + eps and -eps <= y_norm <= 1.0 + eps

    def as_dict(self) -> dict:
        return {
            "src_size": list(self.src_size), "crop": list(self.crop),
            "dst_size": list(self.dst_size), "scale": self.scale,
            "resized_size": list(self.resized_size), "pad": list(self.pad),
        }


def frame_geometry(src_size, dst_size, crop=None) -> FrameGeometry:
    """Calcula la geometría de letterbox centrado (opcionalmente con recorte previo)."""
    sw, sh = int(src_size[0]), int(src_size[1])
    dw, dh = int(dst_size[0]), int(dst_size[1])
    if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0:
        raise ValueError("tamaños de origen y destino deben ser positivos")
    x0, y0, x1, y1 = (float(crop[0]), float(crop[1]), float(crop[2]), float(crop[3])) if crop else (0.0, 0.0, float(sw), float(sh))
    x0, x1 = max(0.0, min(x0, x1)), min(float(sw), max(x0, x1))
    y0, y1 = max(0.0, min(y0, y1)), min(float(sh), max(y0, y1))
    cw, ch = max(1e-9, x1 - x0), max(1e-9, y1 - y0)
    scale = min(dw / cw, dh / ch)
    rw = max(1, int(round(cw * scale)))
    rh = max(1, int(round(ch * scale)))
    # Recalcular escala con el tamaño entero redondeado para que ida/vuelta sea exacta.
    sx, sy = rw / cw, rh / ch
    if abs(sx - sy) < 1e-12:
        scale = sx
    pad_x = int((dw - rw) // 2)
    pad_y = int((dh - rh) // 2)
    return FrameGeometry(
        src_size=(sw, sh), crop=(x0, y0, x1, y1), dst_size=(dw, dh),
        scale=scale, resized_size=(rw, rh), pad=(pad_x, pad_y),
    )
