"""Mapeo geometrico preciso entre resoluciones/encuadres (V4.4 U02.03).

Objetivo: transformar una caja (bbox) de una fuente de video al sistema de
coordenadas de otra fuente/resolucion de forma DEMOSTRABLE. Si el encuadre no
es determinable (relaciones de aspecto distintas sin informacion de
letterbox/recorte), la correspondencia se declara NO DEMOSTRADA (None) y nunca
se asume que dos fuentes comparten encuadre por ser la misma camara.

Modelo de transformacion: escala (sx, sy) + desplazamiento (ox, oy). Cobra
todos los casos: mismo aspecto (escala pura), letterboxing (escala uniforme +
margenes), recorte (offset negativo) y regiones anidadas (composicion).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Transform:
    sx: float
    sy: float
    ox: float = 0.0
    oy: float = 0.0

    def map_point(self, x: float, y: float) -> tuple[float, float]:
        return (float(x) * self.sx + self.ox, float(y) * self.sy + self.oy)

    def map_bbox(self, bbox) -> tuple[float, float, float, float]:
        x1, y1, x2, y2 = (float(v) for v in bbox)
        ax, ay = self.map_point(x1, y1)
        bx, by = self.map_point(x2, y2)
        return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))

    def compose(self, other: "Transform") -> "Transform":
        """`self` (A->B) seguido de `other` (B->C) => A->C."""
        return Transform(self.sx * other.sx, self.sy * other.sy,
                         self.ox * other.sx + other.ox,
                         self.oy * other.sy + other.oy)


def _aspect_ratio(size) -> float:
    w, h = float(size[0]), float(size[1])
    return (w / h) if h > 0 else 0.0


def _close(a: float, b: float, tol: float = 1e-3) -> bool:
    return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(a)), abs(float(b)))


def letterbox_content_rect(src_size, dst_size) -> tuple[float, float, float, float] | None:
    """Región de contenido (x1,y1,x2,y2) al encajar `src` en `dst` por letterbox.

    Escala uniforme (min de escalas) y centrado. Devuelve None si faltan datos.
    """
    try:
        sw, sh = float(src_size[0]), float(src_size[1])
        dw, dh = float(dst_size[0]), float(dst_size[1])
        if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0:
            return None
        s = min(dw / sw, dh / sh)
        cw, ch = sw * s, sh * s
        ox = (dw - cw) / 2.0
        oy = (dh - ch) / 2.0
        return (ox, oy, ox + cw, oy + ch)
    except Exception:  # noqa: BLE001
        return None


def derive_transform(src_size, dst_size, *,
                     mode: str = "scale",
                     content_rect=None,
                     crop_offset=(0.0, 0.0)) -> Transform | None:
    """Deriva la transformacion `src -> dst` de forma verificable.

    - mode="scale": escala independiente por eje (sx=dw/sw, sy=dh/sh). Solo es
      geometricamente correcta como "mismo encuadre" si el aspecto coincide;
      para aspect distinto el llamador debe usar letterbox/crop.
    - mode="letterbox": escala uniforme + margenes centrados (usa content_rect
      si se da o lo calcula).
    - mode="crop": `content_rect` (en coords destino) indica la region que
      ocupa el contenido; si no se da, no determinable.
    - `crop_offset` (px en origen) se resta antes de escalar (recorte de origen).
    """
    try:
        sw, sh = float(src_size[0]), float(src_size[1])
        dw, dh = float(dst_size[0]), float(dst_size[1])
        if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0:
            return None
        ox_c, oy_c = float(crop_offset[0]), float(crop_offset[1])
        if mode == "scale":
            return Transform(dw / sw, dh / sh, -ox_c * (dw / sw), -oy_c * (dh / sh))
        rect = content_rect
        if mode == "crop":
            if rect is None:
                return None
            x1, y1, x2, y2 = (float(v) for v in rect)
            if x2 <= x1 or y2 <= y1:
                return None
            # contenido de dst (x1..x2) cubre el src completo
            return Transform((x2 - x1) / sw, (y2 - y1) / sh, x1, y1)
        if mode == "letterbox":
            if rect is None:
                rect = letterbox_content_rect((sw, sh), (dw, dh))
            if rect is None:
                return None
            x1, y1, x2, y2 = (float(v) for v in rect)
            if x2 <= x1 or y2 <= y1:
                return None
            return Transform((x2 - x1) / sw, (y2 - y1) / sh, x1, y1)
        return None
    except Exception:  # noqa: BLE001
        return None


def same_framing_transform(src_size, dst_size) -> Transform | None:
    """Transformacion asumiendo mismo encuadre (solo si el aspecto coincide).

    Si las relaciones de aspecto difieren mas de 1 %, devuelve None: la
    correspondencia por escala pura NO es demostrable.
    """
    try:
        a_src, a_dst = _aspect_ratio(src_size), _aspect_ratio(dst_size)
        if not _close(a_src, a_dst, tol=0.01):
            return None
        return derive_transform(src_size, dst_size, mode="scale")
    except Exception:  # noqa: BLE001
        return None


def max_bbox_error(bbox_a, bbox_b) -> float:
    """Error maximo por coordenada entre dos bboxes."""
    return max(abs(float(x) - float(y)) for x, y in zip(bbox_a, bbox_b))
