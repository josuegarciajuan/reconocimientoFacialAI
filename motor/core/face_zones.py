"""Zonas de caras autocalibradas por cámara — motor/core/face_zones.py

Objetivo (spec 34, F2): aprender SIN intervención humana DÓNDE aparecen las
caras en cada cámara para poder detectar a resolución NATIVA dentro de esa
zona. Hoy el frame completo se reduce a 640 px y una cara de 30 px en 1080p
queda en ~10 px (indetectable).

Este módulo es **puro**: no importa OpenCV, ni modelos, ni toca disco. Recibe
detecciones ya calculadas (coordenadas y lado normalizados 0..1) y mantiene:

- una rejilla ``GRID_W × GRID_H`` con el nº de caras y la suma de lados por
  celda (masa de detecciones);
- un histograma de lados por BANDA VERTICAL (fila de la rejilla) que permite
  estimar la MEDIANA del lado de cara y, con ella, el factor de ampliación;
- un histograma por HORA del día para decidir cuándo hay evidencia suficiente
  (``ready``). Se exige que haya caras en ``min_hours`` horas distintas para no
  activar la zona con una sola ráfaga.

``zones()`` devuelve 1..``max_zonas`` cajas normalizadas que cubren el 98 % de
la masa de detecciones: celdas ordenadas por conteo descendente, componentes
conexas 4-vecinos, margen del 15 % y clamp a [0, 1]. Todo determinista.

Convenciones de coordenadas (las usa el llamador, p. ej. el worker de
inferencia):
- ``cx`` y ``cy`` son normales respecto al ancho y al alto del frame.
- ``side`` (lado de la cara) se normaliza respecto al **ancho** del frame, de
  modo que ``side * frame_w`` devuelve píxeles. Es la referencia que usa
  ``upscale_for``.
"""
from __future__ import annotations

import math
import time

VERSION = 1

# Rejilla por defecto: 32x18 = 576 celdas (~2 % del frame cada una en 16:9).
GRID_W = 32
GRID_H = 18

# Resolución del histograma de lados (bucket = 1/1000 del ancho del frame).
_SIDE_BUCKETS = 1000


def _clamp01(v: float) -> float:
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return float(v)


def _clamp_range(v: float, lo: float, hi: float) -> float:
    if v < lo:
        return lo
    if v > hi:
        return hi
    return float(v)


def _r(v: float, nd: int = 6) -> float:
    """Redondeo estable para que el JSON no acumule ruido de coma flotante."""
    return round(float(v), nd)


class FaceZoneModel:
    """Modelo de zonas de caras de UNA cámara (puro y serializable)."""

    def __init__(
        self,
        camera_id: str = "",
        grid_w: int = GRID_W,
        grid_h: int = GRID_H,
        *,
        min_faces: int = 50,
        min_hours: int = 3,
        max_zonas: int = 3,
        upscale_max: float = 2.5,
        target_side_px: float = 64.0,
    ):
        self.camera_id = str(camera_id)
        self.grid_w = max(1, int(grid_w))
        self.grid_h = max(1, int(grid_h))
        self.min_faces = max(1, int(min_faces))
        self.min_hours = max(1, int(min_hours))
        self.max_zonas = max(1, int(max_zonas))
        self.upscale_max = max(1.0, float(upscale_max))
        self.target_side_px = max(1.0, float(target_side_px))
        self.n_faces = 0
        self.updated = 0.0
        # Por celda: [nº de caras, suma del lado normalizado].
        self._cells: list[list[float]] = [
            [0, 0.0] for _ in range(self.grid_w * self.grid_h)
        ]
        # Por banda vertical (fila): {bucket_de_lado: conteo}.
        self._bands: list[dict[int, int]] = [{} for _ in range(self.grid_h)]
        # Por hora del día: nº de caras.
        self.hours: dict[int, int] = {}
        # Última resolución nativa vista (solo informativa para la CLI).
        self.frame_w = 0
        self.frame_h = 0

    # -- alimentación --------------------------------------------------

    def add_face(self, cx: float, cy: float, side: float,
                 w: float = 0.0, h: float = 0.0, hora: int | None = None) -> None:
        """Acumula una detección. Barato y tolerante a valores fuera de rango.

        ``cx``/``cy``/``side`` en 0..1 (se hace clamp). ``w``/``h`` se aceptan
        por compatibilidad: si ``side`` viene a 0 se deriva de ellos. ``hora`` es
        la hora local (0-23) del frame; si es None se usa la hora actual.
        """
        try:
            cx = float(cx)
            cy = float(cy)
            side = float(side)
        except (TypeError, ValueError):
            return
        if not (cx == cx and cy == cy and side == side):   # NaN
            return
        cx = _clamp01(cx)
        cy = _clamp01(cy)
        if side <= 0.0:
            try:
                side = max(float(w), float(h))
            except (TypeError, ValueError):
                side = 0.0
        side = _clamp01(side)

        col = min(self.grid_w - 1, int(cx * self.grid_w))
        row = min(self.grid_h - 1, int(cy * self.grid_h))
        cell = self._cells[row * self.grid_w + col]
        cell[0] += 1
        cell[1] += side

        bucket = int(round(side * _SIDE_BUCKETS))
        bands = self._bands[row]
        bands[bucket] = bands.get(bucket, 0) + 1

        if hora is None:
            hora = time.localtime().tm_hour
        try:
            hora = int(hora) % 24
        except (TypeError, ValueError):
            hora = 0
        self.hours[hora] = self.hours.get(hora, 0) + 1

        self.n_faces += 1
        self.updated = time.time()

    # -- estado ---------------------------------------------------------

    @property
    def ready(self) -> bool:
        """Hay evidencia suficiente: nº de caras y horas distintas."""
        if self.n_faces < self.min_faces:
            return False
        horas = sum(1 for n in list(self.hours.values()) if n > 0)
        return horas >= self.min_hours

    def reset(self) -> None:
        self.n_faces = 0
        self.updated = 0.0
        self._cells = [[0, 0.0] for _ in range(self.grid_w * self.grid_h)]
        self._bands = [{} for _ in range(self.grid_h)]
        self.hours = {}
        self.frame_w = 0
        self.frame_h = 0

    def merge(self, other: "FaceZoneModel", *, source_wins: bool = False) -> None:
        """Fusiona ``other`` en este modelo (dos procesos pueden escribir).

        ``source_wins=True`` (usado por el guardado incremental) suma también
        las celdas del otro modelo aunque éste ya tenga datos. El resultado es
        conmutativo salvo por ``updated`` (se conserva el mayor).
        """
        if other is None:
            return
        if other.grid_w != self.grid_w or other.grid_h != self.grid_h:
            # Rejillas distintas: se reescala el otro modelo celda a celda.
            for r in range(other.grid_h):
                for c in range(other.grid_w):
                    src = other._cells[r * other.grid_w + c]
                    if src[0] <= 0:
                        continue
                    nr = min(self.grid_h - 1,
                             int((r + 0.5) / other.grid_h * self.grid_h))
                    nc = min(self.grid_w - 1,
                             int((c + 0.5) / other.grid_w * self.grid_w))
                    dst = self._cells[nr * self.grid_w + nc]
                    dst[0] += src[0]
                    dst[1] += src[1]
        else:
            for i, src in enumerate(other._cells):
                if src[0] <= 0:
                    continue
                self._cells[i][0] += src[0]
                self._cells[i][1] += src[1]

        for r in range(min(self.grid_h, other.grid_h)):
            dst_band = self._bands[r]
            for bucket, count in list(other._bands[r].items()):
                dst_band[bucket] = dst_band.get(bucket, 0) + count

        for hora, count in list(other.hours.items()):
            self.hours[int(hora)] = self.hours.get(int(hora), 0) + int(count)

        self.n_faces += int(other.n_faces)
        self.updated = max(float(self.updated), float(other.updated))
        if not self.frame_w and other.frame_w:
            self.frame_w = int(other.frame_w)
        if not self.frame_h and other.frame_h:
            self.frame_h = int(other.frame_h)

    # -- zonas ----------------------------------------------------------

    def _cell_count(self, r: int, c: int) -> int:
        return int(self._cells[r * self.grid_w + c][0])

    def _components(self, selected: set[tuple[int, int]]) -> list[set[tuple[int, int]]]:
        """Componentes conexas 4-vecinos sobre las celdas seleccionadas."""
        pending = set(selected)
        comps: list[set[tuple[int, int]]] = []
        while pending:
            seed = min(pending, key=lambda rc: (rc[0], rc[1]))
            pending.discard(seed)
            comp = {seed}
            stack = [seed]
            while stack:
                r, c = stack.pop()
                for nr, nc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
                    if (nr, nc) in pending:
                        pending.discard((nr, nc))
                        comp.add((nr, nc))
                        stack.append((nr, nc))
            comps.append(comp)
        return comps

    @staticmethod
    def _box_of(comp: set[tuple[int, int]], grid_w: int, grid_h: int):
        rows = [r for r, _ in comp]
        cols = [c for _, c in comp]
        return (min(cols) / grid_w, min(rows) / grid_h,
                (max(cols) + 1) / grid_w, (max(rows) + 1) / grid_h)

    @staticmethod
    def _area(box) -> float:
        return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])

    @classmethod
    def _union(cls, a, b):
        return (min(a[0], b[0]), min(a[1], b[1]),
                max(a[2], b[2]), max(a[3], b[3]))

    def zones(self) -> list[tuple[float, float, float, float]]:
        """1..``max_zonas`` cajas normalizadas que cubren el 98 % de la masa."""
        cells: list[tuple[int, int, int]] = []
        for r in range(self.grid_h):
            for c in range(self.grid_w):
                n = self._cell_count(r, c)
                if n > 0:
                    cells.append((n, r, c))
        if not cells:
            return []

        total = sum(n for n, _, _ in cells)
        need = total * 0.98

        ordered = sorted(cells, key=lambda t: (-t[0], t[1], t[2]))
        selected: set[tuple[int, int]] = set()
        acc = 0
        for n, r, c in ordered:
            selected.add((r, c))
            acc += n
            if acc >= need:
                break

        boxes = []
        for comp in self._components(selected):
            box = self._box_of(comp, self.grid_w, self.grid_h)
            mass = sum(self._cell_count(r, c) for r, c in comp)
            boxes.append({"box": box, "mass": mass})

        # Reducir a `max_zonas` fusionando el par más "barato" (menor área de
        # unión) hasta que quepan. Fusionar (no descartar) conserva la cobertura.
        while len(boxes) > self.max_zonas:
            best = None
            best_key = None
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    union = self._union(boxes[i]["box"], boxes[j]["box"])
                    key = (self._area(union), i, j)
                    if best_key is None or key < best_key:
                        best_key = key
                        best = (i, j)
            i, j = best
            union = self._union(boxes[i]["box"], boxes[j]["box"])
            mass = boxes[i]["mass"] + boxes[j]["mass"]
            boxes = [b for k, b in enumerate(boxes) if k not in (i, j)]
            boxes.append({"box": union, "mass": mass})

        boxes.sort(key=lambda b: (-b["mass"], b["box"][1], b["box"][0]))

        result = []
        for b in boxes:
            x1, y1, x2, y2 = b["box"]
            w = x2 - x1
            h = y2 - y1
            x1, x2 = x1 - 0.15 * w, x2 + 0.15 * w
            y1, y2 = y1 - 0.15 * h, y2 + 0.15 * h
            x1, y1 = _clamp01(x1), _clamp01(y1)
            x2, y2 = _clamp01(x2), _clamp01(y2)
            if x2 <= x1:
                x2 = min(1.0, x1 + 1.0 / self.grid_w)
            if y2 <= y1:
                y2 = min(1.0, y1 + 1.0 / self.grid_h)
            result.append((_r(x1), _r(y1), _r(x2), _r(y2)))
        return result

    # -- tamaño de cara / ampliación ------------------------------------

    def _rows_for(self, caja_norm) -> list[int]:
        try:
            y1 = _clamp01(float(caja_norm[1]))
            y2 = _clamp01(float(caja_norm[3]))
        except (TypeError, ValueError, IndexError):
            return list(range(self.grid_h))
        r0 = min(self.grid_h - 1, int(y1 * self.grid_h))
        # `y2` es exclusivo: se resta un epsilon para no coger una fila de más.
        r1 = min(self.grid_h - 1, int(max(0.0, y2 - 1e-9) * self.grid_h))
        if r1 < r0:
            r1 = r0
        return list(range(r0, r1 + 1))

    def median_side_norm(self, caja_norm) -> float | None:
        """Mediana del lado NORMALIZADO en las bandas que cruza la caja."""
        hist: dict[int, int] = {}
        for r in self._rows_for(caja_norm):
            # `list(...)`: otro hilo puede estar añadiendo a la banda.
            for bucket, count in list(self._bands[r].items()):
                hist[bucket] = hist.get(bucket, 0) + count
        total = sum(hist.values())
        if total <= 0:
            return None
        target = total / 2.0
        acc = 0
        for bucket in sorted(hist):
            acc += hist[bucket]
            if acc >= target:
                return bucket / _SIDE_BUCKETS
        return max(hist) / _SIDE_BUCKETS

    def median_side_px(self, caja_norm, frame_w: float) -> float | None:
        """Mediana del lado en píxeles (normalización respecto al ancho)."""
        med = self.median_side_norm(caja_norm)
        if med is None or frame_w <= 0:
            return None
        return float(med) * float(frame_w)

    def upscale_for(self, caja_norm, lado_objetivo_px: float | None = None,
                    frame_w: float = 1920.0,
                    upscale_max: float | None = None) -> float:
        """Factor de ampliación para que la cara mediana alcance el objetivo.

        ``factor = clamp(lado_objetivo_px / lado_mediano_px, 1.0, upscale_max)``.
        Sin datos en la banda devuelve 1.0 (comportamiento neutro).

        ``frame_w`` es el ancho NATIVO del frame que se está analizando: la
        mediana está normalizada respecto al ancho, así que multiplicarla por
        ``frame_w`` la devuelve a píxeles de ESE frame.
        """
        objetivo = (self.target_side_px if lado_objetivo_px is None
                    else float(lado_objetivo_px))
        tope = self.upscale_max if upscale_max is None else float(upscale_max)
        tope = max(1.0, tope)
        med_px = self.median_side_px(caja_norm, frame_w)
        if not med_px or med_px <= 0.0:
            return 1.0
        return _clamp_range(objetivo / med_px, 1.0, tope)

    # -- serialización --------------------------------------------------

    def to_dict(self) -> dict:
        """Modelo completo JSON-serializable (sin floats raros ni sets)."""
        cells = []
        for r in range(self.grid_h):
            for c in range(self.grid_w):
                n, s = self._cells[r * self.grid_w + c]
                if n > 0:
                    cells.append([r, c, int(n), _r(s, 4)])
        bands = []
        for band in self._bands:
            bands.append([[int(k), int(v)] for k, v in sorted(band.items())])
        return {
            "version": VERSION,
            "camera_id": self.camera_id,
            "updated": _r(self.updated, 3),
            "n_faces": int(self.n_faces),
            "grid": {"w": int(self.grid_w), "h": int(self.grid_h)},
            "cells": cells,
            "bands": bands,
            "hours": {str(int(h)): int(n) for h, n in sorted(self.hours.items())},
            "params": {
                "min_faces": int(self.min_faces),
                "min_hours": int(self.min_hours),
                "max_zonas": int(self.max_zonas),
                "upscale_max": _r(self.upscale_max, 3),
                "target_side_px": _r(self.target_side_px, 3),
            },
            "frame": {"w": int(self.frame_w), "h": int(self.frame_h)},
            # Informativo: se recalcula en `from_dict` (determinista).
            "zonas": [list(z) for z in self.zones()],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "FaceZoneModel":
        """Reconstruye desde ``to_dict``. Tolera dicts incompletos/viejos."""
        grid = d.get("grid") or {}
        gw = int(grid.get("w") or GRID_W)
        gh = int(grid.get("h") or GRID_H)
        params = d.get("params") or {}
        m = cls(
            camera_id=str(d.get("camera_id") or ""),
            grid_w=gw,
            grid_h=gh,
            min_faces=int(params.get("min_faces", 50) or 50),
            min_hours=int(params.get("min_hours", 3) or 3),
            max_zonas=int(params.get("max_zonas", 3) or 3),
            upscale_max=float(params.get("upscale_max", 2.5) or 2.5),
            target_side_px=float(params.get("target_side_px", 64.0) or 64.0),
        )
        m.updated = float(d.get("updated") or 0.0)
        m.n_faces = int(d.get("n_faces") or 0)
        frame = d.get("frame") or {}
        m.frame_w = int(frame.get("w") or 0)
        m.frame_h = int(frame.get("h") or 0)

        for row in d.get("cells") or []:
            try:
                r, c, n, s = int(row[0]), int(row[1]), int(row[2]), float(row[3])
            except (TypeError, ValueError, IndexError):
                continue
            if not (0 <= r < gh and 0 <= c < gw):
                continue
            m._cells[r * gw + c] = [max(0, n), max(0.0, s)]

        bands = d.get("bands") or []
        for r in range(min(gh, len(bands))):
            band = bands[r]
            if isinstance(band, dict):
                items = band.items()
            else:
                items = band
            for pair in items:
                try:
                    bucket, count = int(pair[0]), int(pair[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if count > 0:
                    m._bands[r][bucket] = count

        hours = d.get("hours") or {}
        for hora, count in hours.items():
            try:
                m.hours[int(hora)] = int(count)
            except (TypeError, ValueError):
                continue
        return m
