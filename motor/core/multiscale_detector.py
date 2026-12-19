"""Detección facial multiescala, escalonada y por mosaicos (V3/F7).

Extensión localizada para recuperar caras pequeñas/secundarias sin multiplicar
falsos positivos. El módulo es puro e inyectable (el detector real se pasa como
callable), por lo que se prueba en aislado sin modelos ni cámara.

Etapas progresivas (se detienen cuando todas las regiones relevantes tienen
cara asociada):

1. ``economic``  — detección barata sobre imagen reducida (o caras iniciales ya
   calculadas por el llamador).
2. ``motion``    — regiones de movimiento aún no resueltas.
3. ``body``      — regiones corporales sin cara asociada.
4. ``multiscale``— mosaicos solapados (20 % por defecto) en imágenes grandes y
   recortes pequeños ampliados; prioriza regiones no resueltas; limita el nº de
   mosaicos según presupuesto (F2).
5. ``adaptive``  — segunda evaluación con preprocesamiento adaptativo (CLAHE o
   gamma) sobre regiones no resueltas, solo si hay presupuesto.

Todas las detecciones se mapean a coordenadas originales y se fusionan por
solapamiento (IoU) y correspondencia (centros/tamaño) para que las zonas
solapadas de los mosaicos no dupliquen caras.

Flag reversible: ``RF_MULTISCALE_DETECT=1`` (default 0 = apagado). El resto de
knobs se documentan en ``MultiscaleConfig.desde_entorno``.
"""
from __future__ import annotations

import copy
import dataclasses
import math
import os

import cv2
import numpy as np

from .face_body_association import (Association, Region,
                                    associate_faces_to_regions, valid_bbox)


# ---------------------------------------------------------------------------
# Configuración / flags reversibles
# ---------------------------------------------------------------------------

_ENV_DEF = {
    "RF_MULTISCALE_DETECT": "0",
    "RF_MULTISCALE_OVERLAP": "0.20",
    "RF_MULTISCALE_TILE_ROWS": "2",
    "RF_MULTISCALE_TILE_COLS": "2",
    "RF_MULTISCALE_MAX_TILES": "4",
    "RF_MULTISCALE_TILE_TRIGGER_PX": "960",
    "RF_MULTISCALE_REDUCE_SCALE": "0.5",
    "RF_MULTISCALE_SMALL_PX": "160",
    "RF_MULTISCALE_REGION_UPSCALE": "2.0",
    "RF_MULTISCALE_REGION_MAX_SIDE": "640",
    "RF_MULTISCALE_MAX_REGIONS": "4",
    "RF_MULTISCALE_DEDUPE_IOU": "0.35",
    "RF_MULTISCALE_CENTER_RATIO": "0.35",
    "RF_MULTISCALE_STAGES": "economic,motion,body,multiscale,adaptive",
    "RF_MULTISCALE_ADAPTIVE_MODE": "clahe",
    "RF_MULTISCALE_PRIORITY_EXTRA": "4",
    "RF_MULTISCALE_PRIORITY_ADAPTIVE": "5",
    # V4/S12: trabajo C acotado por evento (un intento nativo antes de ampliar).
    "RF_MULTISCALE_MAX_JOBS_EVENT": "1",
    "RF_MULTISCALE_MIN_MOTION": "0.04",
}


def _env_raw(nombre: str) -> str | None:
    raw = os.environ.get(nombre)
    if raw is None:
        try:
            from .env import load_env
            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    return raw


def _env_bool(nombre: str, defecto: bool) -> bool:
    raw = _env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _env_float(nombre: str, defecto: float) -> float:
    raw = _env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return float(defecto)
    try:
        v = float(raw)
        return v if math.isfinite(v) else float(defecto)
    except (TypeError, ValueError):
        return float(defecto)


def _env_int(nombre: str, defecto: int) -> int:
    raw = _env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return int(defecto)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(defecto)


def multiscale_enabled() -> bool:
    """Flag reversible de F7 (``RF_MULTISCALE_DETECT``, OFF por defecto)."""
    return _env_bool("RF_MULTISCALE_DETECT", False)


#: Rangos de tamaño para informe S12 (píxeles nativos; NO son permisos de
#: identificación, solo clasificación diagnóstica).
SIZE_BUCKET_LABELS = ("<16", "16-23", "24-39", "40-55", ">=56")


def face_size_bucket(side) -> str:
    """Devuelve el rango de tamaño (lado mayor en px) de una cara."""
    try:
        v = float(side)
    except (TypeError, ValueError):
        v = 0.0
    if not math.isfinite(v):
        v = 0.0
    if v < 16.0:
        return "<16"
    if v < 24.0:
        return "16-23"
    if v < 40.0:
        return "24-39"
    if v < 56.0:
        return "40-55"
    return ">=56"


def empty_size_hist() -> dict:
    return {k: 0 for k in SIZE_BUCKET_LABELS}


def add_size_hist(hist: dict | None, sides) -> dict:
    """Suma lados (px) a un histograma de buckets; devuelve el histograma."""
    out = empty_size_hist()
    if isinstance(hist, dict):
        for k, v in hist.items():
            if k in out:
                try:
                    out[k] = int(v or 0)
                except (TypeError, ValueError):
                    out[k] = 0
    for s in (sides or ()):
        out[face_size_bucket(s)] = int(out.get(face_size_bucket(s), 0)) + 1
    return out


@dataclasses.dataclass(frozen=True)
class MultiscaleConfig:
    """Parámetros F7 con defaults conservadores."""

    enabled: bool = False
    overlap: float = 0.20
    tile_rows: int = 2
    tile_cols: int = 2
    max_tiles: int = 4
    tile_trigger_px: int = 960
    reduce_scale: float = 0.5
    small_px: float = 160.0
    region_upscale: float = 2.0
    region_max_side: float = 640.0
    max_regions: int = 4
    dedupe_iou: float = 0.35
    center_ratio: float = 0.35
    stages: tuple[str, ...] = (
        "economic", "motion", "body", "multiscale", "adaptive")
    adaptive_mode: str = "clahe"
    adaptive_gamma: float = 1.2
    priority_extra: int = 4
    priority_adaptive: int = 5
    max_jobs_per_event: int = 1
    min_motion_indication: float = 0.04

    def etapas(self) -> tuple[str, ...]:
        valid = {"economic", "motion", "body", "multiscale", "adaptive"}
        out = tuple(s.strip().lower() for s in (self.stages or ())
                    if str(s).strip().lower() in valid)
        return out or ("economic",)

    @classmethod
    def desde_entorno(cls) -> "MultiscaleConfig":
        stages_raw = _env_raw("RF_MULTISCALE_STAGES")
        if stages_raw is None or not str(stages_raw).strip():
            stages_raw = _ENV_DEF["RF_MULTISCALE_STAGES"]
        overlap = min(0.45, max(0.0, _env_float(
            "RF_MULTISCALE_OVERLAP", float(_ENV_DEF["RF_MULTISCALE_OVERLAP"]))))
        rows = max(1, _env_int("RF_MULTISCALE_TILE_ROWS",
                               int(_ENV_DEF["RF_MULTISCALE_TILE_ROWS"])))
        cols = max(1, _env_int("RF_MULTISCALE_TILE_COLS",
                               int(_ENV_DEF["RF_MULTISCALE_TILE_COLS"])))
        return cls(
            enabled=_env_bool("RF_MULTISCALE_DETECT", False),
            overlap=overlap,
            tile_rows=rows,
            tile_cols=cols,
            max_tiles=max(1, _env_int(
                "RF_MULTISCALE_MAX_TILES",
                int(_ENV_DEF["RF_MULTISCALE_MAX_TILES"]))),
            tile_trigger_px=max(1, _env_int(
                "RF_MULTISCALE_TILE_TRIGGER_PX",
                int(_ENV_DEF["RF_MULTISCALE_TILE_TRIGGER_PX"]))),
            reduce_scale=min(1.0, max(0.1, _env_float(
                "RF_MULTISCALE_REDUCE_SCALE",
                float(_ENV_DEF["RF_MULTISCALE_REDUCE_SCALE"])))),
            small_px=max(1.0, _env_float(
                "RF_MULTISCALE_SMALL_PX",
                float(_ENV_DEF["RF_MULTISCALE_SMALL_PX"]))),
            region_upscale=max(1.0, _env_float(
                "RF_MULTISCALE_REGION_UPSCALE",
                float(_ENV_DEF["RF_MULTISCALE_REGION_UPSCALE"]))),
            region_max_side=max(64.0, _env_float(
                "RF_MULTISCALE_REGION_MAX_SIDE",
                float(_ENV_DEF["RF_MULTISCALE_REGION_MAX_SIDE"]))),
            max_regions=max(1, _env_int(
                "RF_MULTISCALE_MAX_REGIONS",
                int(_ENV_DEF["RF_MULTISCALE_MAX_REGIONS"]))),
            dedupe_iou=min(1.0, max(0.05, _env_float(
                "RF_MULTISCALE_DEDUPE_IOU",
                float(_ENV_DEF["RF_MULTISCALE_DEDUPE_IOU"])))),
            center_ratio=min(1.0, max(0.05, _env_float(
                "RF_MULTISCALE_CENTER_RATIO",
                float(_ENV_DEF["RF_MULTISCALE_CENTER_RATIO"])))),
            stages=tuple(s.strip().lower()
                         for s in str(stages_raw).split(",") if s.strip()),
            adaptive_mode=str(_env_raw("RF_MULTISCALE_ADAPTIVE_MODE")
                              or _ENV_DEF["RF_MULTISCALE_ADAPTIVE_MODE"]).strip().lower(),
            priority_extra=max(1, _env_int(
                "RF_MULTISCALE_PRIORITY_EXTRA",
                int(_ENV_DEF["RF_MULTISCALE_PRIORITY_EXTRA"]))),
            priority_adaptive=max(1, _env_int(
                "RF_MULTISCALE_PRIORITY_ADAPTIVE",
                int(_ENV_DEF["RF_MULTISCALE_PRIORITY_ADAPTIVE"]))),
            max_jobs_per_event=max(1, _env_int(
                "RF_MULTISCALE_MAX_JOBS_EVENT",
                int(_ENV_DEF["RF_MULTISCALE_MAX_JOBS_EVENT"]))),
            min_motion_indication=min(1.0, max(0.0, _env_float(
                "RF_MULTISCALE_MIN_MOTION",
                float(_ENV_DEF["RF_MULTISCALE_MIN_MOTION"])))),
        )


# ---------------------------------------------------------------------------
# Mosaicos solapados
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Tile:
    x1: int
    y1: int
    x2: int
    y2: int
    row: int = 0
    col: int = 0

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    def norm(self, width: int, height: int) -> tuple[float, float, float, float]:
        return (self.x1 / max(1, width), self.y1 / max(1, height),
                self.x2 / max(1, width), self.y2 / max(1, height))


def generate_tiles(width: int, height: int, *, rows: int = 2, cols: int = 2,
                   overlap: float = 0.20) -> list[Tile]:
    """Divide la imagen en ``rows×cols`` mosaicos con solapamiento relativo.

    El solapamiento se mide respecto al tamaño de cada mosaico: con
    ``overlap=0.20`` dos mosaicos contiguos comparten un 20 % de su lado. La
    última fila/columna se ancla al borde para cubrir el 100 % de la imagen.
    """
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        return []
    rows = max(1, int(rows))
    cols = max(1, int(cols))
    ov = min(0.45, max(0.0, float(overlap)))

    def _axis(total: int, parts: int) -> list[tuple[int, int]]:
        if parts <= 1:
            return [(0, total)]
        tile_len = total / (parts - (parts - 1) * ov)
        step = tile_len * (1.0 - ov)
        out = []
        for i in range(parts):
            start = int(round(i * step))
            end = int(round(i * step + tile_len))
            if i == parts - 1:
                end = total
            start = max(0, min(total - 1, start))
            end = max(start + 1, min(total, end))
            out.append((start, end))
        return out

    ys = _axis(h, rows)
    xs = _axis(w, cols)
    tiles: list[Tile] = []
    for r, (y1, y2) in enumerate(ys):
        for c, (x1, x2) in enumerate(xs):
            tiles.append(Tile(x1=x1, y1=y1, x2=x2, y2=y2, row=r, col=c))
    return tiles


def _inter_norm(a, b) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    return (x2 - x1) * (y2 - y1)


def prioritize_tiles(tiles: list[Tile], unresolved_boxes, width: int,
                     height: int) -> list[Tile]:
    """Ordena mosaicos por solapamiento con regiones no resueltas (estable)."""
    boxes = []
    for b in (unresolved_boxes or ()):
        norm = getattr(b, "bbox", b)
        if valid_bbox(norm):
            boxes.append(tuple(float(v) for v in norm))
    if not boxes:
        return list(tiles)

    def _key(t: Tile):
        tn = t.norm(width, height)
        score = sum(_inter_norm(tn, b) for b in boxes)
        return (-score, t.row, t.col)

    return sorted(tiles, key=_key)


# ---------------------------------------------------------------------------
# Mapeo a coordenadas originales y fusión de duplicados
# ---------------------------------------------------------------------------


def map_face_to_original(face, ox: float, oy: float, factor: float = 1.0):
    """Mapea una cara del recorte/mosaico (posiblemente ampliado) al original."""
    try:
        factor = float(factor)
    except (TypeError, ValueError):
        factor = 1.0
    if not (factor > 0.0) or not math.isfinite(factor):
        factor = 1.0
    ox, oy = float(ox), float(oy)
    bbox = getattr(face, "bbox", None)
    changes: dict = {}
    if bbox is not None:
        try:
            x1, y1, x2, y2 = (float(v) for v in bbox)
            changes["bbox"] = (
                int(round(ox + x1 / factor)),
                int(round(oy + y1 / factor)),
                int(round(ox + x2 / factor)),
                int(round(oy + y2 / factor)),
            )
        except (TypeError, ValueError, IndexError):
            pass
    for name in ("kps", "landmarks"):
        arr = getattr(face, name, None)
        if arr is None:
            continue
        try:
            pts = np.asarray(arr, dtype=np.float32).reshape(-1, 2).copy()
            pts[:, 0] = pts[:, 0] / factor + ox
            pts[:, 1] = pts[:, 1] / factor + oy
            changes[name] = pts
        except (TypeError, ValueError):
            continue
    if not changes:
        return face
    if dataclasses.is_dataclass(face):
        try:
            return dataclasses.replace(face, **changes)
        except Exception:  # noqa: BLE001
            pass
    clone = copy.copy(face)
    for k, v in changes.items():
        try:
            setattr(clone, k, v)
        except Exception:  # noqa: BLE001
            pass
    return clone


def _iou(box_a, box_b) -> float:
    try:
        ax1, ay1, ax2, ay2 = (float(v) for v in box_a)
        bx1, by1, bx2, by2 = (float(v) for v in box_b)
    except (TypeError, ValueError):
        return 0.0
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    aa = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    ab = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = aa + ab - inter
    return float(inter / union) if union > 0.0 else 0.0


def _bbox_side(box) -> float:
    try:
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return 0.0
    return max(abs(x2 - x1), abs(y2 - y1))


def _center(box) -> tuple[float, float]:
    return ((float(box[0]) + float(box[2])) / 2.0,
            (float(box[1]) + float(box[3])) / 2.0)


def _same_face(a, b, *, iou_threshold: float, center_ratio: float) -> bool:
    ba, bb = getattr(a, "bbox", None), getattr(b, "bbox", None)
    if ba is None or bb is None:
        return False
    if _iou(ba, bb) >= float(iou_threshold):
        return True
    sa, sb = _bbox_side(ba), _bbox_side(bb)
    if sa <= 0.0 or sb <= 0.0:
        return False
    if max(sa, sb) / min(sa, sb) > 2.0:
        return False
    ca, cb = _center(ba), _center(bb)
    dist = math.hypot(ca[0] - cb[0], ca[1] - cb[1])
    if dist > float(center_ratio) * min(sa, sb):
        return False
    # Correspondencia por centro sin IoU alto: exigir contención mutua
    # suficiente para no fusionar dos caras vecinas distintas.
    try:
        aa = max(0.0, float(ba[2]) - float(ba[0])) * max(
            0.0, float(ba[3]) - float(ba[1]))
        ab = max(0.0, float(bb[2]) - float(bb[0])) * max(
            0.0, float(bb[3]) - float(bb[1]))
        inter = _inter_norm(tuple(float(v) for v in ba),
                            tuple(float(v) for v in bb))
        menor = min(aa, ab)
        if menor <= 0.0 or (inter / menor) < 0.6:
            return False
    except (TypeError, ValueError, IndexError):
        return False
    return True


def merge_detections(faces, *, iou_threshold: float = 0.35,
                     center_ratio: float = 0.35):
    """Fusiona detecciones duplicadas por solapamiento y correspondencia.

    Conserva la detección de mayor ``det_score``. Devuelve una lista nueva.
    """
    out = []
    for f in (faces or ()):
        fb = getattr(f, "bbox", None)
        if fb is None:
            out.append(f)
            continue
        replaced = False
        for i, g in enumerate(out):
            if _same_face(f, g, iou_threshold=iou_threshold,
                          center_ratio=center_ratio):
                sf = float(getattr(f, "det_score", 0.0) or 0.0)
                sg = float(getattr(g, "det_score", 0.0) or 0.0)
                if sf > sg:
                    out[i] = f
                replaced = True
                break
        if not replaced:
            out.append(f)
    return out


def new_faces(base, extra, *, iou_threshold: float = 0.35,
              center_ratio: float = 0.35):
    """Devuelve solo las detecciones de ``extra`` que no existen en ``base``.

    Sirve para que el camino opcional (C) procese únicamente caras nuevas y no
    vuelva a manejar/duplicar las ya resueltas en la primera inferencia (B).
    """
    base_list = list(base or ())
    nuevos = []
    for f in (extra or ()):
        fb = getattr(f, "bbox", None)
        if fb is None:
            continue
        dup = any(_same_face(f, b, iou_threshold=iou_threshold,
                             center_ratio=center_ratio)
                  for b in base_list)
        if dup:
            continue
        if any(_same_face(f, g, iou_threshold=iou_threshold,
                          center_ratio=center_ratio) for g in nuevos):
            continue
        nuevos.append(f)
    return nuevos


def search_signature(region, *, upscale: bool = False,
                     preprocess: bool = False):
    """Firma estable de una búsqueda (región + ampliación + preprocesado)."""
    bb = region.bbox if isinstance(region, Region) else region
    try:
        box = tuple(round(float(v), 4) for v in bb)
    except (TypeError, ValueError):
        box = ()
    return (box, bool(upscale), bool(preprocess))


# ---------------------------------------------------------------------------
# Preprocesamiento adaptativo y detección en región
# ---------------------------------------------------------------------------


def preprocess_adaptive(img, mode: str = "clahe", gamma: float = 1.2):
    """Mejora local de contraste para la segunda evaluación (F7.2 etapa 5).

    ``clahe``: ecualización adaptativa del canal de luminancia (LAB en color,
    directamente en gris). ``gamma``: corrección de potencia. ``auto``: usa
    CLAHE. Nunca lanza: ante fallo devuelve una copia del original.
    """
    try:
        arr = np.asarray(img)
        if arr.size == 0:
            return arr.copy()
        m = str(mode or "clahe").strip().lower()
        if m == "gamma":
            try:
                g = float(gamma)
            except (TypeError, ValueError):
                g = 1.2
            g = max(0.1, min(5.0, g))
            lut = np.array(
                [((i / 255.0) ** (1.0 / g)) * 255.0 for i in range(256)],
                dtype=np.uint8)
            if arr.ndim == 2:
                return cv2.LUT(arr, lut)
            return cv2.LUT(arr, lut)
        # clahe / auto (default)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        if arr.ndim == 2:
            return clahe.apply(arr)
        if arr.shape[2] == 4:
            bgr = arr[:, :, :3]
        else:
            bgr = arr
        lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        l2 = clahe.apply(l_ch)
        out = cv2.cvtColor(cv2.merge((l2, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
        if arr.shape[2] == 4:
            out = np.dstack([out, arr[:, :, 3]])
        return out
    except Exception:  # noqa: BLE001 — el preprocesado nunca rompe
        return np.asarray(img).copy()


def _region_norm_to_px(region: Region, width: int, height: int):
    bb = region.bbox if isinstance(region, Region) else region
    x1 = max(0, min(width, int(round(float(bb[0]) * width))))
    y1 = max(0, min(height, int(round(float(bb[1]) * height))))
    x2 = max(0, min(width, int(round(float(bb[2]) * width))))
    y2 = max(0, min(height, int(round(float(bb[3]) * height))))
    return x1, y1, x2, y2


def _resize_crop(crop, factor: float, max_side: float):
    try:
        f = float(factor)
    except (TypeError, ValueError):
        f = 1.0
    if not (f > 0.0):
        f = 1.0
    ch, cw = crop.shape[:2]
    if max_side and max_side > 0 and max(cw, ch) > 0:
        cap = float(max_side) / float(max(cw, ch))
        if cap > 0:
            f = min(f, cap)
    if abs(f - 1.0) <= 1e-3:
        return np.ascontiguousarray(crop), 1.0
    interp = cv2.INTER_AREA if f < 1.0 else cv2.INTER_LINEAR
    return cv2.resize(crop, None, fx=f, fy=f, interpolation=interp), f


def detect_region(img, detector, region, cfg: MultiscaleConfig | None = None,
                  *, upscale: bool = False, preprocess: bool = False):
    """Detecta en el recorte de ``region`` y mapea a coordenadas originales.

    Devuelve ``(faces, called)``. Si la región es degenerada no llama al
    detector. Con ``upscale=True`` amplía recortes pequeños hasta
    ``cfg.small_px`` (tope ``cfg.region_max_side``). Con ``preprocess=True``
    aplica ``cfg.adaptive_mode`` al recorte antes de detectar.
    """
    cfg = cfg or MultiscaleConfig()
    arr = np.asarray(img)
    if arr.ndim < 2:
        return [], False
    h, w = arr.shape[:2]
    if w <= 0 or h <= 0:
        return [], False
    if not isinstance(region, Region):
        norm = None
        try:
            norm = tuple(float(v) for v in region)
        except (TypeError, ValueError):
            norm = None
        if norm is None or not valid_bbox(norm):
            return [], False
        region = Region(bbox=norm)
    if not valid_bbox(region.bbox):
        return [], False
    x1, y1, x2, y2 = _region_norm_to_px(region, w, h)
    cw, ch = x2 - x1, y2 - y1
    if cw < 8 or ch < 8:
        return [], False
    crop = arr[y1:y2, x1:x2]
    factor = 1.0
    if upscale and max(cw, ch) < float(cfg.small_px):
        factor = float(cfg.region_upscale)
        crop, factor = _resize_crop(crop, factor, float(cfg.region_max_side))
    if preprocess:
        crop = preprocess_adaptive(crop, cfg.adaptive_mode,
                                   cfg.adaptive_gamma)
    got = detector(crop) or []
    mapped = [map_face_to_original(f, x1, y1, factor) for f in got]
    return mapped, True


# ---------------------------------------------------------------------------
# Mosaicos
# ---------------------------------------------------------------------------


def run_tiled_detection(img, detector, cfg: MultiscaleConfig | None = None, *,
                        unresolved_boxes=None, budget=None,
                        resolve_check=None):
    """Ejecuta detección por mosaicos solapados priorizando no resueltas.

    Devuelve ``(faces, tiles_used, calls, duplicates_removed)``. Respeta
    ``cfg.max_tiles``, ``budget`` (prioridad F2; False detiene la etapa) y
    ``resolve_check(faces)`` (si devuelve True se detiene al resolver todas las
    regiones). Si hay regiones no resueltas solo se gastan mosaicos que las
    solapan: no se barren zonas ya resueltas ni sin indicios.
    """
    cfg = cfg or MultiscaleConfig()
    arr = np.asarray(img)
    if arr.ndim < 2:
        return [], 0, 0, 0
    h, w = arr.shape[:2]
    tiles = generate_tiles(w, h, rows=cfg.tile_rows, cols=cfg.tile_cols,
                           overlap=cfg.overlap)
    boxes = []
    for b in (unresolved_boxes or ()):
        bb = getattr(b, "bbox", b)
        if valid_bbox(bb):
            boxes.append(tuple(float(v) for v in bb))
    tiles = prioritize_tiles(tiles, boxes, w, h)
    if boxes:
        only = [t for t in tiles
                if any(_inter_norm(t.norm(w, h), b) > 0.0 for b in boxes)]
        if only:
            tiles = only
    tiles = tiles[:max(1, int(cfg.max_tiles))]
    merged = []
    raw_count = 0
    used = 0
    calls = 0
    for t in tiles:
        if budget is not None:
            try:
                if not bool(budget(int(cfg.priority_extra))):
                    break
            except Exception:  # noqa: BLE001
                break
        if t.width < 8 or t.height < 8:
            continue
        crop = arr[t.y1:t.y2, t.x1:t.x2]
        got = detector(crop) or []
        calls += 1
        used += 1
        mapped = [map_face_to_original(f, t.x1, t.y1, 1.0) for f in got]
        raw_count += len(mapped)
        merged = merge_detections(merged + mapped,
                                  iou_threshold=cfg.dedupe_iou,
                                  center_ratio=cfg.center_ratio)
        if resolve_check is not None:
            try:
                if bool(resolve_check(merged)):
                    break
            except Exception:  # noqa: BLE001
                pass
    return merged, used, calls, max(0, raw_count - len(merged))


# ---------------------------------------------------------------------------
# Pipeline escalonado
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class StagedResult:
    faces: list = dataclasses.field(default_factory=list)
    stages_run: list = dataclasses.field(default_factory=list)
    stages_skipped: list = dataclasses.field(default_factory=list)
    unresolved_before: list = dataclasses.field(default_factory=list)
    unresolved_after: list = dataclasses.field(default_factory=list)
    tiles_used: int = 0
    regions_searched: int = 0
    adaptive_used: bool = False
    duplicates_removed: int = 0
    calls: int = 0
    added_faces: list = dataclasses.field(default_factory=list)
    repeated_skipped: int = 0
    native_crops: int = 0
    budget_denied: int = 0

    def stats(self) -> dict:
        return {
            "stages_run": list(self.stages_run),
            "stages_skipped": list(self.stages_skipped),
            "unresolved_before": len(self.unresolved_before),
            "unresolved_after": len(self.unresolved_after),
            "tiles_used": int(self.tiles_used),
            "regions_searched": int(self.regions_searched),
            "adaptive_used": bool(self.adaptive_used),
            "duplicates_removed": int(self.duplicates_removed),
            "calls": int(self.calls),
            "added_faces": len(self.added_faces),
            "repeated_skipped": int(self.repeated_skipped),
            "native_crops": int(self.native_crops),
            "budget_denied": int(self.budget_denied),
        }


class StagedMultiscalePipeline:
    """Ejecuta las etapas F7.2 en orden y se detiene si no quedan regiones.

    ``detector(img)`` devuelve caras en coordenadas de ``img``. ``budget`` es
    un callable opcional ``budget(prioridad) -> bool`` (gobernador F2). El
    llamador puede aportar ``initial_faces`` ya calculadas (etapa económica del
    worker) y ``regions`` (cuerpos o movimiento de
    ``face_body_association.select_person_regions``).
    """

    def __init__(self, detector, cfg: MultiscaleConfig | None = None, *,
                 detector_high=None, budget=None):
        self.detector = detector
        self.detector_high = detector_high or detector
        self.cfg = cfg or MultiscaleConfig()
        self.budget = budget

    def _budget_check(self, prioridad: int, result: StagedResult) -> bool:
        if self.budget is None:
            return True
        try:
            if bool(self.budget(int(prioridad))):
                return True
        except Exception:  # noqa: BLE001
            pass
        result.budget_denied += 1
        return False

    def _allowed(self, nombre: str, prioridad: int, result: StagedResult) -> bool:
        if nombre not in self.cfg.etapas():
            result.stages_skipped.append(nombre)
            return False
        if not self._budget_check(prioridad, result):
            result.stages_skipped.append(nombre)
            return False
        return True

    def _assoc(self, faces, regions, shape) -> Association:
        return associate_faces_to_regions(faces, regions, shape)

    def _merge(self, base, extra, result: StagedResult):
        base_list = list(base)
        extra_list = list(extra)
        before = len(base_list) + len(extra_list)
        merged = merge_detections(base_list + extra_list,
                                  iou_threshold=self.cfg.dedupe_iou,
                                  center_ratio=self.cfg.center_ratio)
        result.duplicates_removed += max(0, before - len(merged))
        # Nuevas = no equivalentes a ninguna cara ya presente en `base`.
        for f in merged:
            if any(_same_face(f, b, iou_threshold=self.cfg.dedupe_iou,
                              center_ratio=self.cfg.center_ratio)
                   for b in base_list):
                continue
            if any(_same_face(f, g, iou_threshold=self.cfg.dedupe_iou,
                              center_ratio=self.cfg.center_ratio)
                   for g in result.added_faces):
                continue
            result.added_faces.append(f)
        return merged

    def run(self, img, *, initial_faces=None, regions=None,
            force_tiles: bool = False, pre_searched=None) -> StagedResult:
        cfg = self.cfg
        arr = np.asarray(img)
        result = StagedResult()
        if arr.ndim < 2 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
            return result
        h, w = arr.shape[:2]
        shape = (h, w)
        regs = list(regions or [])
        searched = set(pre_searched or ())

        # Etapa 1: detección económica.
        if "economic" in cfg.etapas():
            if initial_faces is not None:
                faces = list(initial_faces)
                result.stages_run.append("economic")
            else:
                scale = float(cfg.reduce_scale)
                if scale < 0.999:
                    small = cv2.resize(
                        arr, None, fx=scale, fy=scale,
                        interpolation=cv2.INTER_AREA)
                    got = self.detector(small) or []
                    result.calls += 1
                    faces = [map_face_to_original(f, 0, 0, scale)
                             for f in got]
                else:
                    faces = list(self.detector(arr) or [])
                    result.calls += 1
                result.stages_run.append("economic")
                result.added_faces.extend(new_faces([], faces))
        else:
            faces = list(initial_faces or [])
            result.stages_skipped.append("economic")

        faces = merge_detections(faces, iou_threshold=cfg.dedupe_iou,
                                 center_ratio=cfg.center_ratio)

        if regs:
            assoc = self._assoc(faces, regs, shape)
            result.unresolved_before = list(assoc.unresolved)
        else:
            assoc = self._assoc(faces, [], shape)

        def _unresolved() -> list[Region]:
            if not regs:
                return []
            return self._assoc(faces, regs, shape).unresolved

        def _resolved_all() -> bool:
            return bool(regs) and not _unresolved()

        def _search_region(r, *, detector, upscale, preprocess, priority):
            nonlocal faces
            sig = search_signature(r, upscale=upscale,
                                   preprocess=preprocess)
            if sig in searched:
                result.repeated_skipped += 1
                return "repeated"
            if not self._budget_check(priority, result):
                return "denied"
            searched.add(sig)
            got, called = detect_region(
                arr, detector, r, cfg, upscale=upscale,
                preprocess=preprocess)
            if called:
                result.regions_searched += 1
                result.calls += 1
                if not upscale and not preprocess:
                    result.native_crops += 1
            faces = self._merge(faces, got, result)
            return "searched" if called else "empty"

        # Etapa 2: regiones de movimiento sin resolver (indicio, no persona).
        if "motion" in cfg.etapas():
            pending = [r for r in _unresolved() if r.kind == "motion"]
            if not pending:
                result.stages_skipped.append("motion")
            elif not self._allowed("motion", cfg.priority_extra, result):
                pass
            else:
                result.stages_run.append("motion")
                for r in pending[:max(1, cfg.max_regions)]:
                    st = _search_region(
                        r, detector=self.detector, upscale=False,
                        preprocess=False, priority=cfg.priority_extra)
                    if st == "denied" or _resolved_all():
                        break
        else:
            result.stages_skipped.append("motion")

        # Etapa 3: regiones corporales sin cara asociada.
        if "body" in cfg.etapas() and not _resolved_all():
            pending = [r for r in _unresolved() if r.kind == "body"]
            if not pending:
                result.stages_skipped.append("body")
            elif not self._allowed("body", cfg.priority_extra, result):
                pass
            else:
                result.stages_run.append("body")
                for r in pending[:max(1, cfg.max_regions)]:
                    st = _search_region(
                        r, detector=self.detector, upscale=False,
                        preprocess=False, priority=cfg.priority_extra)
                    if st == "denied" or _resolved_all():
                        break
        elif "body" in cfg.etapas():
            result.stages_skipped.append("body")
        else:
            result.stages_skipped.append("body")

        # V4/S12: el ROI de movimiento NO equivale a persona. Si las únicas
        # regiones son de movimiento (sin cuerpo fiable), tras el recorte
        # nativo no se amplía presupuesto a mosaicos/adaptativo.
        solo_movimiento = bool(regs) and not force_tiles and all(
            getattr(r, "kind", "") == "motion" for r in regs)

        # Etapa 4: multiescala (mosaicos solapados + regiones pequeñas).
        if "multiscale" in cfg.etapas():
            unresolved = _unresolved()
            grande = max(w, h) >= int(cfg.tile_trigger_px)
            if solo_movimiento:
                result.stages_skipped.append("multiscale")
            elif regs and not unresolved and not force_tiles:
                result.stages_skipped.append("multiscale")
            elif not self._allowed("multiscale", cfg.priority_extra, result):
                pass
            else:
                result.stages_run.append("multiscale")
                # 4a) regiones pequeñas sin resolver: recorte ampliado.
                pequeñas = []
                for r in unresolved[:max(1, cfg.max_regions)]:
                    x1, y1, x2, y2 = _region_norm_to_px(r, w, h)
                    if max(x2 - x1, y2 - y1) < float(cfg.small_px):
                        pequeñas.append(r)
                for r in pequeñas:
                    st = _search_region(
                        r, detector=self.detector, upscale=True,
                        preprocess=False, priority=cfg.priority_extra)
                    if st == "denied" or _resolved_all():
                        break
                # 4b) mosaicos solapados en imágenes grandes (o forzados).
                if (grande or force_tiles) and not _resolved_all():
                    boxes = [b.bbox for b in _unresolved()]
                    if regs:
                        def _resolved_merged(tile_faces):
                            comb = merge_detections(
                                list(faces) + list(tile_faces),
                                iou_threshold=cfg.dedupe_iou,
                                center_ratio=cfg.center_ratio)
                            return not self._assoc(
                                comb, regs, shape).unresolved
                        resolve_check = _resolved_merged
                    else:
                        resolve_check = None
                    got, used, calls, dups = run_tiled_detection(
                        arr, self.detector, cfg,
                        unresolved_boxes=boxes, budget=self.budget,
                        resolve_check=resolve_check)
                    result.tiles_used += used
                    result.calls += calls
                    result.duplicates_removed += dups
                    faces = self._merge(faces, got, result)
        else:
            result.stages_skipped.append("multiscale")

        # Etapa 5: segunda evaluación con preprocesamiento adaptativo.
        if "adaptive" in cfg.etapas():
            unresolved = _unresolved()
            if solo_movimiento:
                result.stages_skipped.append("adaptive")
            elif not unresolved and not force_tiles:
                result.stages_skipped.append("adaptive")
            elif not self._allowed("adaptive", cfg.priority_adaptive, result):
                pass
            else:
                result.stages_run.append("adaptive")
                result.adaptive_used = True
                if unresolved:
                    for r in unresolved[:max(1, cfg.max_regions)]:
                        st = _search_region(
                            r, detector=self.detector_high, upscale=True,
                            preprocess=True,
                            priority=cfg.priority_adaptive)
                        if st == "denied" or _resolved_all():
                            break
                else:
                    # Sin regiones explícitas: una segunda pasada sobre el
                    # frame adaptado solo si se solicitó (force_tiles).
                    if force_tiles:
                        prep = preprocess_adaptive(
                            arr, cfg.adaptive_mode, cfg.adaptive_gamma)
                        got = self.detector_high(prep) or []
                        result.calls += 1
                        faces = self._merge(faces, list(got), result)
        else:
            result.stages_skipped.append("adaptive")

        final = _unresolved() if regs else []
        result.faces = faces
        result.unresolved_after = list(final)
        return result


# ---------------------------------------------------------------------------
# Cobertura por tamaño de rostro (para tests/informes)
# ---------------------------------------------------------------------------


def face_side_px(face) -> float:
    bb = getattr(face, "bbox", None)
    return _bbox_side(bb) if bb is not None else 0.0


def ground_truth_side_px(item) -> float:
    """Lado mayor de una caja ground-truth (Face, dict o tupla de 4)."""
    if isinstance(item, dict):
        bb = item.get("bbox")
    elif isinstance(item, (tuple, list)) and len(item) == 4 and not isinstance(
            item[0], (tuple, list, dict)):
        bb = item
    else:
        bb = getattr(item, "bbox", item)
    return _bbox_side(bb) if bb is not None else 0.0


def coverage_by_face_size(detected, ground_truth, *,
                          thresholds=(32.0, 64.0, 128.0),
                          iou_threshold: float = 0.5) -> dict:
    """Cobertura (recall) por rango de tamaño de la cara ground-truth.

    Devuelve un dict por rango ``"<=32"``, ``"32-64"`` ... con
    ``{"total", "covered", "pct"}``. Una cara detectada cubre a lo sumo una
    ground-truth (emparejamiento greedy por IoU descendente).
    """
    edges = sorted(float(t) for t in thresholds)
    labels = []
    prev = None
    for e in edges:
        labels.append((prev, e, f"<={int(e)}" if prev is None
                       else f"{int(prev)}-{int(e)}"))
        prev = e
    labels.append((prev, None, f">{int(prev)}" if prev is not None else "all"))

    gt = list(ground_truth or ())
    det = list(detected or ())
    pairs = []
    for gi, g in enumerate(gt):
        gb = g.get("bbox") if isinstance(g, dict) else (
            g if isinstance(g, (tuple, list)) and len(g) == 4 else
            getattr(g, "bbox", None))
        if gb is None:
            continue
        for di, d in enumerate(det):
            db = getattr(d, "bbox", None)
            if db is None:
                continue
            v = _iou(gb, db)
            if v >= float(iou_threshold):
                pairs.append((v, gi, di))
    pairs.sort(reverse=True)
    used_g, used_d = set(), set()
    matched_g = set()
    for _v, gi, di in pairs:
        if gi in used_g or di in used_d:
            continue
        used_g.add(gi)
        used_d.add(di)
        matched_g.add(gi)

    out = {}
    for lo, hi, name in labels:
        tot = cov = 0
        for gi, g in enumerate(gt):
            side = ground_truth_side_px(g)
            if lo is not None and side <= lo:
                continue
            if hi is not None and side > hi:
                continue
            tot += 1
            if gi in matched_g:
                cov += 1
        out[name] = {
            "total": tot,
            "covered": cov,
            "pct": round(100.0 * cov / tot, 1) if tot else 0.0,
        }
    return out
