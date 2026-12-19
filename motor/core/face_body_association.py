"""Asociación cara ↔ región corporal/movimiento (V3/F7) — motor/core/face_body_association.py.

Módulo puro y determinista (sin modelos ni disco). Sustituye la regla antigua
«si no hay ninguna cara → segunda búsqueda» por una asociación explícita:

1. Se parte de las regiones de persona disponibles:
   - ``body_tracks`` del tracker de cruces (regiones corporales fiables), o
   - ``roi`` de movimiento del detector de movimiento si no hay cuerpos.
   Si no hay ninguna región válida se devuelve lista vacía: **nunca se inventan
   personas** ni una región «frame completo» implícita.
2. Cada cara detectada se asigna como máximo a UNA región (y cada región a lo
   sumo a una cara en la asociación primaria), por solapamiento/centro y
   prefiriendo la región más específica. Así una cara grande no «resuelve» dos
   regiones solapadas y no impide recuperar a una segunda persona.
3. Las regiones sin cara asociada son las **no resueltas**, sobre las que F7
   ejecutará búsquedas adicionales (región, multiescala, preprocesado).

Coordenadas: las regiones y las cajas de cara normalizadas se expresan en
``[0, 1]`` relativas al ancho/alto del frame. Se aceptan trackers/ROI en
píxeles si se pasa ``img_shape`` y algún valor supera 1.5.
"""
from __future__ import annotations

import dataclasses
import math


@dataclasses.dataclass(frozen=True)
class Region:
    """Región de persona normalizada (cuerpo fiable o movimiento)."""

    bbox: tuple[float, float, float, float]
    kind: str = "body"          # "body" | "motion"
    track_key: str = ""
    score: float = 1.0


@dataclasses.dataclass
class Association:
    """Resultado de asociar caras a regiones."""

    regions: list[Region]
    face_region: dict[int, int]       # índice de cara -> índice de región
    region_face: dict[int, int]       # índice de región -> índice de cara
    unresolved: list[Region]
    unresolved_idx: list[int]
    unassigned_faces: list[int]


def _finite(v) -> bool:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return False
    return math.isfinite(x)


def valid_bbox(bbox) -> bool:
    """True si ``bbox`` es (x1,y1,x2,y2) finito y con área positiva."""
    if bbox is None or len(bbox) != 4:
        return False
    if not all(_finite(v) for v in bbox):
        return False
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return x2 > x1 and y2 > y1


def clamp_norm(bbox) -> tuple[float, float, float, float] | None:
    """Clamp a [0,1] preservando orden; None si degenera."""
    if not valid_bbox(bbox):
        return None
    x1, y1, x2, y2 = (float(v) for v in bbox)
    x1, x2 = max(0.0, min(1.0, min(x1, x2))), max(0.0, min(1.0, max(x1, x2)))
    y1, y2 = max(0.0, min(1.0, min(y1, y2))), max(0.0, min(1.0, max(y1, y2)))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def to_norm_bbox(bbox, img_shape=None) -> tuple[float, float, float, float] | None:
    """Normaliza una caja que puede venir en píxeles o ya en 0..1."""
    if not valid_bbox(bbox):
        return None
    vals = [float(v) for v in bbox]
    if max(abs(v) for v in vals) > 1.5:
        if not img_shape:
            return None
        try:
            h, w = float(img_shape[0]), float(img_shape[1])
        except (IndexError, TypeError):
            return None
        if h <= 0 or w <= 0:
            return None
        vals = [vals[0] / w, vals[1] / h, vals[2] / w, vals[3] / h]
    return clamp_norm(vals)


def _area(b) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _intersection(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _expand_norm(b, margin: float):
    mx = (b[2] - b[0]) * max(0.0, float(margin))
    my = (b[3] - b[1]) * max(0.0, float(margin))
    return (max(0.0, b[0] - mx), max(0.0, b[1] - my),
            min(1.0, b[2] + mx), min(1.0, b[3] + my))


def _center(b) -> tuple[float, float]:
    return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)


def _point_inside(x: float, y: float, b) -> bool:
    return b[0] <= x <= b[2] and b[1] <= y <= b[3]


def regions_from_body_tracks(body_tracks, img_shape=None, *,
                             min_area: float = 1e-4) -> list[Region]:
    """Regiones ``body`` válidas a partir de ``candidate.body_tracks``."""
    out: list[Region] = []
    if not body_tracks:
        return out
    if isinstance(body_tracks, dict):
        body_tracks = [body_tracks]
    for t in body_tracks:
        bb = t.get("bbox") if isinstance(t, dict) else None
        norm = to_norm_bbox(bb, img_shape)
        if norm is None or _area(norm) < float(min_area):
            continue
        key = str(t.get("track_key") or "") if isinstance(t, dict) else ""
        try:
            score = float(t.get("score", 1.0)) if isinstance(t, dict) else 1.0
        except (TypeError, ValueError):
            score = 1.0
        out.append(Region(bbox=norm, kind="body", track_key=key,
                          score=score))
    return out


def regions_from_motion(motion_roi, img_shape=None, *,
                        min_area: float = 1e-4) -> list[Region]:
    """Región ``motion`` a partir del ROI normalizado de movimiento."""
    norm = to_norm_bbox(motion_roi, img_shape)
    if norm is None or _area(norm) < float(min_area):
        return []
    return [Region(bbox=norm, kind="motion", track_key="motion",
                   score=1.0)]


def select_person_regions(body_tracks=None, motion_roi=None, img_shape=None,
                          *, max_regions: int = 0) -> list[Region]:
    """Elige regiones de persona: cuerpos fiables o, si faltan, movimiento.

    No inventa una persona si no hay ni cuerpos ni ROI de movimiento.
    ``motion`` es solo un indicio de búsqueda, no una persona confirmada:
    para decidir trabajo adicional usar ``pending_search_regions``.
    """
    regs = regions_from_body_tracks(body_tracks, img_shape)
    if not regs:
        regs = regions_from_motion(motion_roi, img_shape)
    if max_regions and int(max_regions) > 0:
        regs = regs[:int(max_regions)]
    return regs


def has_person_indication(region: Region, *, motion_ratio: float = 0.0,
                          min_motion: float = 0.04,
                          min_area: float = 1e-4,
                          max_area: float = 0.90) -> bool:
    """¿La región tiene indicios suficientes para gastar trabajo adicional?

    - ``body``: pista corporal válida (indicio fuerte de persona).
    - ``motion``: ROI de movimiento NO equivale a persona; solo se admite como
      indicio si hay movimiento observado y el área es plausible (ni ruido
      diminuto ni el frame completo).
    """
    if not isinstance(region, Region) or not valid_bbox(region.bbox):
        return False
    area = _area(region.bbox)
    if area < float(min_area):
        return False
    if region.kind == "body":
        return True
    if region.kind != "motion":
        return False
    try:
        mr = float(motion_ratio or 0.0)
    except (TypeError, ValueError):
        mr = 0.0
    if not math.isfinite(mr) or mr < float(min_motion):
        return False
    return float(min_area) <= area <= float(max_area)


def pending_search_regions(body_tracks=None, motion_roi=None, img_shape=None,
                           faces=(), *, motion_ratio: float = 0.0,
                           min_motion: float = 0.04,
                           max_regions: int = 4) -> list[Region]:
    """Regiones pendientes CON indicios para trabajo adicional (camino C).

    Asigna las caras existentes 1-a-1 a regiones compatibles: una cara grande
    en una región no resuelve las demás. Si hay cuerpos, el ROI de movimiento
    no se usa; si solo hay ROI, es un indicio (no una persona) y solo cuenta
    si tiene movimiento/área plausibles y ninguna cara asociada.
    """
    regs = regions_from_body_tracks(body_tracks, img_shape)
    if not regs:
        motion = regions_from_motion(motion_roi, img_shape)
        regs = [r for r in motion
                if has_person_indication(r, motion_ratio=motion_ratio,
                                         min_motion=min_motion)]
    if not regs:
        return []
    assoc = associate_faces_to_regions(faces, regs, img_shape)
    out = []
    for r in assoc.unresolved:
        if has_person_indication(r, motion_ratio=motion_ratio,
                                 min_motion=min_motion):
            out.append(r)
    if max_regions and int(max_regions) > 0:
        out = out[:int(max_regions)]
    return out


def face_bbox_norm(face, img_shape) -> tuple[float, float, float, float] | None:
    """Normaliza la ``bbox`` de una cara (objeto con atributo ``bbox``)."""
    bb = getattr(face, "bbox", None)
    if bb is None and isinstance(face, (tuple, list)) and len(face) == 4:
        bb = face
    return to_norm_bbox(bb, img_shape)


def _pair_score(face_box, region: Region, margin: float) -> float | None:
    exp = _expand_norm(region.bbox, margin)
    fa = _area(face_box)
    if fa <= 0.0:
        return None
    inter = _intersection(face_box, exp)
    cont = (_area(inter) / fa) if inter is not None else 0.0
    cx, cy = _center(face_box)
    inside = _point_inside(cx, cy, exp)
    if not inside and cont < 0.25:
        return None
    # Especificidad: a igual solapamiento, la región más pequeña (persona más
    # concreta) gana; evita que una caja grande de movimiento absorba todo.
    return float(cont + (0.25 if inside else 0.0)
                 - 0.01 * _area(region.bbox))


def associate_faces_to_regions(faces, regions, img_shape, *,
                               margin: float = 0.10) -> Association:
    """Asocia caras a regiones 1-a-1 (cada cara a lo sumo a una región).

    ``unresolved`` contiene las regiones que no recibieron ninguna cara. Si una
    región solapa con otra, una única cara se queda con la mejor (más
    específica) y la otra región sigue sin resolver para una búsqueda extra.
    """
    regs = list(regions or [])
    faces = list(faces or [])
    pairs = []
    for fi, f in enumerate(faces):
        fb = face_bbox_norm(f, img_shape)
        if fb is None:
            continue
        for ri, r in enumerate(regs):
            if not isinstance(r, Region):
                norm = to_norm_bbox(getattr(r, "bbox", r), img_shape)
                if norm is None:
                    continue
                r = Region(bbox=norm)
                regs[ri] = r
            sc = _pair_score(fb, r, margin)
            if sc is None:
                continue
            pairs.append((sc, fi, ri, _area(r.bbox)))

    pairs.sort(key=lambda item: (-item[0], item[3], item[1], item[2]))
    face_region: dict[int, int] = {}
    region_face: dict[int, int] = {}
    used_faces: set[int] = set()
    used_regions: set[int] = set()
    for _score, fi, ri, _ra in pairs:
        if fi in used_faces or ri in used_regions:
            continue
        face_region[fi] = ri
        region_face[ri] = fi
        used_faces.add(fi)
        used_regions.add(ri)
        if len(used_faces) == len(faces) or len(used_regions) == len(regs):
            break

    unresolved_idx = [i for i in range(len(regs)) if i not in region_face]
    unresolved = [regs[i] for i in unresolved_idx]
    unassigned = [i for i in range(len(faces)) if i not in face_region]
    return Association(
        regions=regs,
        face_region=face_region,
        region_face=region_face,
        unresolved=unresolved,
        unresolved_idx=unresolved_idx,
        unassigned_faces=unassigned,
    )
