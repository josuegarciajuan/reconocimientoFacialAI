#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Detección de cruces de línea — motor/cruces.py

Motor puro y testeable extraído de `procesa_videosV6.py`, con correcciones:

  P1. Falsos positivos por luz: filtro de área mín/máx + ratio de aspecto + persistencia.
  P2. Duplicados: tracking + histéresis por lado estable (un evento por transición).
  P3. Foto exacta: el evento guarda el frame del instante del cruce.
  P4. Config centralizada (dataclass), sin parámetros mágicos.
  P5. Segmento finito: solo cuenta el cruce ENTRE los extremos dibujados (con
      margen), no la prolongación infinita de la recta.
  P6. Un único MOG2/tracking por cámara para todas sus líneas (`CrossingEngine`).

Coordenadas:
- Las líneas se guardan en el lienzo del panel (`CANVAS_WIDTH × CANVAS_HEIGHT`).
- `scale_line_to_frame()` las lleva a la resolución del fotograma que se procesa.
- `point_to_canvas()` devuelve el punto del evento al sistema del panel (el que
  espera `cruces_lineas` y la UI).

Usa `cv2.createBackgroundSubtractorMOG2` (disponible en opencv-python-headless;
el legacy usaba `cv2.bgsegm.createBackgroundSubtractorMOG` que NO está en headless).

Sin acoplamiento a BD/PHP: devuelve objetos `CrossingEvent`; la persistencia la
hace el orquestador (`procesa_video.py` o `core/stream_crossings.py`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

# Sistema de coordenadas canónico del panel (lienzo del trazador).
CANVAS_WIDTH = 750
CANVAS_HEIGHT = 562

# Ventana temporal máxima del dedup en modo spatial: los fragmentos del mismo
# cuerpo cruzan prácticamente a la vez; dos personas separadas ~0,5 s no.
SPATIAL_DEDUP_WINDOW_S = 0.3


@dataclass
class Line:
    x1: float
    y1: float
    x2: float
    y2: float
    line_id: str = ""


@dataclass
class CrossingEvent:
    line_id: str
    direction: int          # 1: lado A -> lado B ; 2: lado B -> lado A (calibrar con el panel)
    x: float
    y: float
    timestamp: float
    frame: np.ndarray       # frame más cercano al instante del cruce (para la foto)
    # True si `frame` es el fotograma ANTERIOR a la lectura que confirmó el
    # cambio de lado (el cruce geométrico quedó entre ambos fotogramas).
    frame_is_prev: bool = False
    # Pista corporal que produjo el cruce (para asociarlo a una cara/persona).
    # `bbox` va en coordenadas del fotograma PROCESADO (x, y, w, h); el llamador
    # la normaliza a [0,1] usando las dimensiones reales del fotograma.
    track_id: int = 0
    bbox: tuple[float, float, float, float] | None = None
    frames: int = 0


@dataclass
class CrossingConfig:
    area_min: float = 800.0
    area_max: float = 0.9 * 640 * 480     # descarta cambios globales (flash de luz)
    aspect_min: float = 0.2
    aspect_max: float = 5.0
    # Con pocos fps reales (1-3), exigir 3 frames pierde pasos rápidos. El lado
    # estable ya filtra el ruido; 2 frames bastan para una transición válida.
    min_track_frames: int = 2             # persistencia mínima del objeto (anti-parpadeo)
    track_ttl: int = 20                   # frames sin ver al objeto antes de olvidarlo
    track_ttl_s: float = 3.0              # ...o segundos (con pocos fps, evita tracks fantasma)
    iou_threshold: float = 0.25           # solape para asociar el mismo objeto entre frames
    hysteresis: float = 10.0              # px a cada lado para fijar el lado ESTABLE
    # Dedup de EVENTOS por línea: dos cruces del mismo paso llegan con puntos muy
    # próximos y separados por poco tiempo (fragmentos del blob, varios tracks
    # del mismo objeto, jitter del bbox). Se descarta el segundo.
    # Dedup de EVENTOS por línea: fragmentos del mismo cuerpo y su reflejo en un
    # cristal proyectan a puntos MUY distintos de la línea (hasta los extremos),
    # así que a 1-2 fps la única señal fiable es el tiempo. Un cruce por línea y
    # ventana: dos personas que pasan con menos de `dedup_seconds` entre medias
    # son indistinguibles a esos fps y antes se contaban dos veces.
    dedup_seconds: float = 2.0            # ventana temporal del dedup (0 = desactivado)
    dedup_radius_px: float = 0.0          # 0 = sin límite de distancia
    # Modo de dedup de EVENTOS:
    #   "time"    = comportamiento histórico: un evento por línea y ventana
    #               temporal (dedup_seconds), sin mirar la posición.
    #   "spatial" = además exige que el evento anterior sea compatible
    #               espacialmente (bbox solapada/cercana o punto de cruce a
    #               menos de `dedup_width_factor * person_width_px` a lo largo
    #               de la línea, en px del lienzo). Separación temporal efectiva
    #               acotada al tiempo que tarda un cuerpo en cubrir su ancho.
    dedup_mode: str = "time"
    person_width_px: float = 60.0         # ancho de referencia de una persona (px lienzo)
    dedup_width_factor: float = 0.6       # fracción del ancho = mismo cuerpo
    # Un cambio de lado solo cuenta si se observa en N lecturas seguidas: corta
    # los picos de una sola lectura (ruido del bbox).
    stable_confirm: int = 2
    # Un mismo track no vuelve a cruzar la misma línea durante este tiempo: una
    # persona sentada/parada junto a la línea oscila y generaba cruces repetidos
    # cada minuto. Un paso real genera un track nuevo al entrar/salir de escena.
    track_cooldown_s: float = 60.0
    history: int = 150
    var_threshold: float = 25.0           # MOG2 (más bajo = más sensible)
    detect_shadows: bool = False
    # Cruce solo dentro del segmento dibujado (+ margen en px a cada extremo).
    segment_margin_px: float = 10.0
    # Asociación entre frames cuando el IoU es bajo (pocos fps / personas rápidas).
    gate_dist_min_px: float = 40.0        # desplazamiento mínimo admitido
    gate_dist_factor: float = 1.5         # × tamaño de la caja del track
    gate_size_ratio: float = 0.3          # similitud de área mínima entre cajas
    ref_dt: float = 0.125                 # dt de referencia (8 fps)

    @classmethod
    def from_env(cls, ruta: str | None = None) -> "CrossingConfig":
        """Config con los overrides del `.env` (RF_CRUCE_*)."""
        from .core.env import get, get_float, get_int  # import tardío: mantiene el módulo puro

        cfg = cls()
        cfg.area_min = get_float(ruta, "RF_CRUCE_AREA_MIN", cfg.area_min)
        cfg.min_track_frames = get_int(ruta, "RF_CRUCE_MIN_TRACK_FRAMES", cfg.min_track_frames)
        cfg.var_threshold = get_float(ruta, "RF_CRUCE_VAR_THRESHOLD", cfg.var_threshold)
        cfg.segment_margin_px = get_float(ruta, "RF_CRUCE_SEGMENT_MARGIN", cfg.segment_margin_px)
        cfg.dedup_seconds = get_float(ruta, "RF_CRUCE_DEDUP_SECONDS", cfg.dedup_seconds)
        cfg.dedup_radius_px = get_float(ruta, "RF_CRUCE_DEDUP_RADIUS", cfg.dedup_radius_px)
        modo = (get(ruta, "RF_CRUCE_DEDUP_MODE", cfg.dedup_mode) or "").strip().lower()
        if modo in ("time", "spatial"):
            cfg.dedup_mode = modo
        cfg.person_width_px = get_float(ruta, "RF_CRUCE_PERSON_WIDTH_PX",
                                        cfg.person_width_px)
        cfg.dedup_width_factor = get_float(ruta, "RF_CRUCE_DEDUP_WIDTH_FACTOR",
                                           cfg.dedup_width_factor)
        cfg.stable_confirm = get_int(ruta, "RF_CRUCE_STABLE_CONFIRM", cfg.stable_confirm)
        cfg.track_cooldown_s = get_float(ruta, "RF_CRUCE_TRACK_COOLDOWN",
                                         cfg.track_cooldown_s)
        return cfg


def scale_line_to_frame(line: Line, frame_w: int, frame_h: int) -> Line:
    """Lleva una línea del lienzo del panel a la resolución del fotograma."""
    sx = (frame_w / CANVAS_WIDTH) if frame_w > 0 else 1.0
    sy = (frame_h / CANVAS_HEIGHT) if frame_h > 0 else 1.0
    return Line(line.x1 * sx, line.y1 * sy, line.x2 * sx, line.y2 * sy,
                line_id=line.line_id)


def point_to_canvas(x: float, y: float, frame_w: int, frame_h: int) -> tuple[float, float]:
    """Lleva un punto del fotograma al lienzo del panel."""
    sx = (frame_w / CANVAS_WIDTH) if CANVAS_WIDTH else 1.0
    sy = (frame_h / CANVAS_HEIGHT) if CANVAS_HEIGHT else 1.0
    return (x / sx if sx else x, y / sy if sy else y)


def signed_distance(line: Line, p: tuple[float, float]) -> float:
    """Distancia perpendicular con signo (px) del punto a la recta de la línea."""
    dx = line.x2 - line.x1
    dy = line.y2 - line.y1
    length = math.hypot(dx, dy)
    if length == 0:
        return 0.0
    return (dx * (p[1] - line.y1) - dy * (p[0] - line.x1)) / length


def project_param(line: Line, p: tuple[float, float]) -> float:
    """Parámetro `t` de la proyección del punto sobre el segmento.

    t < 0: antes del primer extremo; 0..1: dentro; t > 1: después del segundo.
    """
    dx = line.x2 - line.x1
    dy = line.y2 - line.y1
    l2 = dx * dx + dy * dy
    if l2 <= 0:
        return 0.0
    return ((p[0] - line.x1) * dx + (p[1] - line.y1) * dy) / l2


def segment_intersection(p: tuple[float, float], q: tuple[float, float],
                         line: Line) -> tuple[float, float, float, float] | None:
    """Intersección del movimiento p→q con el segmento de la línea.

    Devuelve `(x, y, u, t)`: punto de cruce, parámetro `u` sobre p→q y `t`
    sobre la línea (0..1 dentro del segmento). None si son paralelos.
    """
    x1, y1 = p
    x2, y2 = q
    x3, y3 = line.x1, line.y1
    x4, y4 = line.x2, line.y2
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(den) < 1e-9:
        return None
    u = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
    t = ((x1 - x3) * (y1 - y2) - (y1 - y3) * (x1 - x2)) / den
    return (x1 + u * (x2 - x1), y1 + u * (y2 - y1), u, t)


def distance_to_segment(line: Line, p: tuple[float, float]) -> float:
    """Distancia euclídea al segmento (no a la recta infinita)."""
    t = max(0.0, min(1.0, project_param(line, p)))
    x = line.x1 + t * (line.x2 - line.x1)
    y = line.y1 + t * (line.y2 - line.y1)
    return math.hypot(p[0] - x, p[1] - y)


def iou(b1, b2) -> float:
    x1, y1, w1, h1 = b1
    x2, y2, w2, h2 = b2
    ix1, iy1 = max(x1, x2), max(y1, y2)
    ix2, iy2 = min(x1 + w1, x2 + w2), min(y1 + h1, y2 + h2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    union = (w1 * h1) + (w2 * h2) - inter
    return inter / union if union > 0 else 0.0


def bbox_overlap_ratio(a, b) -> float:
    """Intersección / área del bbox menor (1.0 si uno contiene al otro)."""
    x1, y1, w1, h1 = a
    x2, y2, w2, h2 = b
    a1, a2 = w1 * h1, w2 * h2
    if a1 <= 0 or a2 <= 0:
        return 0.0
    ix1, iy1 = max(x1, x2), max(y1, y2)
    ix2, iy2 = min(x1 + w1, x2 + w2), min(y1 + h1, y2 + h2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    return inter / min(a1, a2)


def bbox_gap(a, b) -> float:
    """Separación euclídea entre dos bboxes (0 si se solapan o tocan)."""
    x1, y1, w1, h1 = a
    x2, y2, w2, h2 = b
    gx = max(0.0, max(x1 - (x2 + w2), x2 - (x1 + w1)))
    gy = max(0.0, max(y1 - (y2 + h2), y2 - (y1 + h1)))
    return math.hypot(gx, gy)


class _Track:
    __slots__ = ("tid", "bbox", "centroid", "prev_canvas", "prev_ts",
                 "origin_canvas", "frames", "stale", "last_ts", "stable",
                 "last_cross", "pending_side", "pending_n", "pending_frame")

    def __init__(self, tid, bbox, centroid, ts: float, prev_canvas=None):
        self.tid = tid
        self.bbox = bbox
        self.centroid = centroid
        self.prev_canvas = prev_canvas
        self.prev_ts = ts
        self.origin_canvas = prev_canvas
        self.frames = 1
        self.stale = 0
        self.last_ts = ts
        self.stable: dict[str, int] = {}      # lado estable por línea
        self.last_cross: dict[str, float] = {}
        self.pending_side: dict[str, int] = {}   # lado candidato por línea
        self.pending_n: dict[str, int] = {}      # lecturas seguidas del candidato
        # Mejor fotograma visto al iniciar el cambio de lado, por línea:
        # (imagen, es_anterior). Es el que se guarda como evidencia si el
        # cruce se confirma, para que la persona salga sobre la línea.
        self.pending_frame: dict[str, tuple] = {}


class PersonDetector:
    """Detector de PERSONAS completas (F7) — MOG2 + filtro de área/aspecto.

    Reutiliza la maquinaria MOG2 de CrossingEngine pero SIN lógica de línea:
    devuelve los bounding boxes de los objetos en movimiento en cada frame
    (personas), aunque NO tengan cara visible (identificar "de espaldas").
    """

    def __init__(self, cfg: CrossingConfig | None = None):
        self.cfg = cfg or CrossingConfig()
        self.fgbg = cv2.createBackgroundSubtractorMOG2(
            history=self.cfg.history,
            varThreshold=self.cfg.var_threshold,
            detectShadows=self.cfg.detect_shadows,
        )
        self.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

    def process(self, frame: np.ndarray) -> list[tuple[int, int, int, int]]:
        """Devuelve [(x, y, w, h), ...] de los objetos en movimiento del frame."""
        fg = self.fgbg.apply(frame)
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, self.kernel)
        fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, self.kernel)
        fg = cv2.dilate(fg, None, iterations=2)

        contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in contours:
            area = cv2.contourArea(c)
            if area < self.cfg.area_min or area > self.cfg.area_max:
                continue
            x, y, w, h = cv2.boundingRect(c)
            ar = h / max(1, w)
            if not (self.cfg.aspect_min <= ar <= self.cfg.aspect_max):
                continue
            out.append((x, y, w, h))
        return out


def bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    """IoU entre dos bboxes (x, y, w, h) — para dedup de crops de cuerpo."""
    return iou(a, b)


def bbox_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    """¿Se solapan dos bboxes? (para saber si una cara está dentro de una persona)."""
    x1, y1, w1, h1 = a
    x2, y2, w2, h2 = b
    return not (x1 + w1 < x2 or x2 + w2 < x1 or y1 + h1 < y2 or y2 + h2 < y1)


class CrossingEngine:
    """Detección de cruces para TODAS las líneas de una cámara.

    Un único MOG2 y un único tracking por fotograma; después evalúa cada track
    contra cada línea. Con varias líneas por cámara evita repetir el trabajo
    (antes había un MOG2 por línea).
    """

    def __init__(self, lines: list[Line], cfg: CrossingConfig | None = None,
                 coord_scale: tuple[float, float] = (1.0, 1.0)):
        # `coord_scale` = (sx, sy) del fotograma al lienzo del panel. Las LÍNEAS
        # se reciben ya en coordenadas del lienzo y la geometría (distancias,
        # proyección, histéresis) se evalúa SIEMPRE en ese espacio. El panel
        # estira la imagen a 750×562 (no es un escalado uniforme), así que
        # evaluar en píxeles del vídeo deformaría ángulos y proyecciones.
        self.lines = list(lines)
        self.cfg = cfg or CrossingConfig()
        self.coord_scale = (float(coord_scale[0]) or 1.0,
                            float(coord_scale[1]) or 1.0)
        self.fgbg = cv2.createBackgroundSubtractorMOG2(
            history=self.cfg.history,
            varThreshold=self.cfg.var_threshold,
            detectShadows=self.cfg.detect_shadows,
        )
        self.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self.tracks: list[_Track] = []
        self._next_id = 0
        self.frames = 0
        self.crossings = 0
        self.rejected_outside_segment = 0
        self.rejected_short_track = 0
        self.rejected_dedup = 0
        self.rejected_dedup_time = 0
        self.rejected_dedup_space = 0
        self.by_line: dict[str, int] = {}
        self._last_cross: dict[str, float] = {}
        # Cruces recientes por línea para el dedup espacial+temporal:
        # (ts, x_canvas, y_canvas, t_linea, bbox_canvas, ventana_s).
        self._recent: dict[str, list[tuple]] = {}
        self.rejected_static = 0
        # Fotograma anterior (referencia, sin copia): permite elegir la imagen
        # más cercana a la línea cuando el cambio de lado se confirma después.
        self._prev_frame = None

    # -- detección de objetos ------------------------------------------

    def _candidates(self, frame: np.ndarray) -> list[tuple[tuple, tuple]]:
        fg = self.fgbg.apply(frame)
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, self.kernel)
        fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, self.kernel)
        fg = cv2.dilate(fg, None, iterations=2)

        contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cands = []
        for c in contours:
            area = cv2.contourArea(c)
            if area < self.cfg.area_min or area > self.cfg.area_max:
                continue
            x, y, w, h = cv2.boundingRect(c)
            ar = h / max(1, w)
            if not (self.cfg.aspect_min <= ar <= self.cfg.aspect_max):
                continue
            cands.append(((x, y, w, h), (x + w / 2.0, y + h / 2.0)))
        return cands

    # -- asociación entre frames ---------------------------------------

    def _pair_cost(self, t: _Track, bb, centroid, ts: float) -> float | None:
        """Coste de asociar una detección con un track; None si no es plausible."""
        solape = iou(t.bbox, bb)
        if solape >= self.cfg.iou_threshold:
            # Coincidencia por IoU: se prioriza (coste negativo).
            return -1.0 - solape

        w1, h1 = t.bbox[2], t.bbox[3]
        w2, h2 = bb[2], bb[3]
        a1, a2 = max(1, w1 * h1), max(1, w2 * h2)
        if min(a1, a2) / max(a1, a2) < self.cfg.gate_size_ratio:
            return None

        d = math.hypot(centroid[0] - t.centroid[0], centroid[1] - t.centroid[1])
        dt = max(1e-3, ts - t.last_ts)
        factor = min(4.0, max(1.0, dt / max(1e-3, self.cfg.ref_dt)))
        allowed = max(self.cfg.gate_dist_min_px,
                      self.cfg.gate_dist_factor * max(w1, h1)) * factor
        if d > allowed:
            return None
        return d / allowed

    def _match(self, cands, ts: float) -> dict[int, _Track]:
        pares: list[tuple[float, int, _Track]] = []
        for i, (bb, centroid) in enumerate(cands):
            for t in self.tracks:
                cost = self._pair_cost(t, bb, centroid, ts)
                if cost is not None:
                    pares.append((cost, i, t))
        pares.sort(key=lambda p: p[0])

        matched: dict[int, _Track] = {}
        usados: set[int] = set()
        for _cost, i, t in pares:
            if i in matched or t.tid in usados:
                continue
            matched[i] = t
            usados.add(t.tid)
        return matched

    # -- evaluación de líneas ------------------------------------------

    def _eval_line(self, track: _Track, line: Line, frame, ts: float,
                   punto: tuple[float, float],
                   events: list[CrossingEvent],
                   prev_frame=None) -> None:
        lid = line.line_id
        dist = signed_distance(line, punto)
        if dist >= self.cfg.hysteresis:
            side = 1
        elif dist <= -self.cfg.hysteresis:
            side = -1
        else:
            # Dentro de la franja: el candidato pendiente se descarta.
            track.pending_side.pop(lid, None)
            track.pending_n.pop(lid, None)
            track.pending_frame.pop(lid, None)
            return

        prev = track.stable.get(lid, 0)
        if prev == 0:
            track.stable[lid] = side
            return
        if side == prev:
            track.pending_side.pop(lid, None)
            track.pending_n.pop(lid, None)
            track.pending_frame.pop(lid, None)
            return

        # Cambio de lado: exigir `stable_confirm` lecturas seguidas para que un
        # pico aislado del bbox no cuente como paso.
        n = track.pending_n.get(lid, 0) + 1
        track.pending_side[lid] = side
        track.pending_n[lid] = n
        if n == 1:
            # Primer aviso del paso: el cruce geométrico ocurrió entre el
            # fotograma anterior y este. Se guarda como evidencia el de los dos
            # en que el centroide está MÁS CERCA de la línea: con pocos fps el
            # de confirmación ya puede tener a la persona lejos o fuera de plano.
            d_cur = abs(dist)
            d_prev = abs(signed_distance(line, track.prev_canvas)) \
                if track.prev_canvas is not None else float("inf")
            if prev_frame is not None and d_prev <= d_cur:
                track.pending_frame[lid] = (prev_frame, True, track.prev_ts)
            else:
                track.pending_frame[lid] = (frame, False, ts)
        if n < max(1, self.cfg.stable_confirm):
            return

        # Cambio de lado estable: el punto válido es donde la TRAYECTORIA
        # (frame anterior -> actual) corta la línea, no el centroide actual.
        # Con pocos fps el centroide puede quedar más allá de un extremo
        # aunque el paso real haya cruzado dentro del segmento.
        punto_cruce = punto
        if track.prev_canvas is not None:
            inter = segment_intersection(track.prev_canvas, punto, line)
            if inter is not None:
                punto_cruce = (inter[0], inter[1])

        def _accept() -> None:
            track.stable[lid] = side
            track.pending_side.pop(lid, None)
            track.pending_n.pop(lid, None)
            track.pending_frame.pop(lid, None)

        t = project_param(line, punto_cruce)
        length = math.hypot(line.x2 - line.x1, line.y2 - line.y1) or 1.0
        margen = self.cfg.segment_margin_px / length
        if not (-margen <= t <= 1.0 + margen):
            self.rejected_outside_segment += 1
            _accept()
            return

        if track.frames < self.cfg.min_track_frames:
            self.rejected_short_track += 1
            _accept()
            return

        # Objeto estático junto a la línea (persona sentada/parada): su bbox
        # oscila y vuelve a cruzar una y otra vez. Un paso real llega con un
        # track nuevo, así que el cooldown por track no cuesta recall.
        last = track.last_cross.get(lid, -float("inf"))
        if ts - last < max(self.cfg.dedup_seconds, self.cfg.track_cooldown_s):
            self.rejected_static += 1
            _accept()
            return

        # Dedup temporal: fragmentos del mismo objeto (y su reflejo) generan
        # varios tracks que cruzan la misma línea en el mismo instante.
        sx_c, sy_c = self.coord_scale
        bbox_canvas = None
        if track.bbox is not None:
            bx, by, bw, bh = (float(v) for v in track.bbox)
            bbox_canvas = (bx / sx_c, by / sy_c, bw / sx_c, bh / sy_c)

        if self.cfg.dedup_seconds > 0:
            recientes = [c for c in self._recent.get(lid, ())
                         if ts - c[0] <= self.cfg.dedup_seconds]
            if self.cfg.dedup_mode == "spatial":
                dup = self._is_spatial_duplicate(
                    recientes, ts, punto_cruce, t, bbox_canvas, line)
                self._recent[lid] = recientes
                if dup:
                    self.rejected_dedup += 1
                    self.rejected_dedup_space += 1
                    _accept()
                    return
            else:
                for c in recientes:
                    c_ts, c_x, c_y = c[0], c[1], c[2]
                    if (self.cfg.dedup_radius_px <= 0
                            or math.hypot(punto_cruce[0] - c_x,
                                          punto_cruce[1] - c_y)
                            <= self.cfg.dedup_radius_px):
                        self._recent[lid] = recientes
                        self.rejected_dedup += 1
                        self.rejected_dedup_time += 1
                        _accept()
                        return
                self._recent[lid] = recientes

        # Compatibilidad con el panel/legacy: dirección 1 = de distancia
        # positiva a negativa (A -> B en el sentido del trazado).
        direction = 1 if (prev > 0 > side) else 2
        ev_frame, is_prev, ev_ts = track.pending_frame.get(lid, (frame, False, ts))
        events.append(CrossingEvent(
            line_id=lid,
            direction=direction,
            x=punto_cruce[0], y=punto_cruce[1],
            timestamp=ev_ts, frame=ev_frame,
            frame_is_prev=bool(is_prev),
            track_id=int(getattr(track, "tid", 0)),
            bbox=tuple(float(v) for v in track.bbox) if track.bbox is not None else None,
            frames=int(getattr(track, "frames", 0)),
        ))
        self.crossings += 1
        self.by_line[lid] = self.by_line.get(lid, 0) + 1
        track.last_cross[lid] = ts
        self._last_cross[lid] = ts
        win = (self._spatial_window_s(track, ts, punto)
               if self.cfg.dedup_mode == "spatial" else self.cfg.dedup_seconds)
        self._recent.setdefault(lid, []).append(
            (ts, punto_cruce[0], punto_cruce[1], t, bbox_canvas, win))
        _accept()

    def _spatial_window_s(self, track: _Track, ts: float,
                          punto: tuple[float, float]) -> float:
        """Ventana temporal efectiva en modo spatial.

        En modo spatial el dedup solo debe fusionar fragmentos simultáneos del
        mismo cuerpo (varios blobs que cruzan en el mismo instante o en frames
        contiguos), no a dos personas que cruzan el mismo carril con ~0,5 s de
        diferencia. Se acota `dedup_seconds` a una ventana corta (constante
        SPATIAL_DEDUP_WINDOW_S): así una persona con ~0,5 s de separación se
        conserva aunque sus cajas se solapen.
        """
        if self.cfg.dedup_seconds <= 0:
            return 0.0
        return min(self.cfg.dedup_seconds, SPATIAL_DEDUP_WINDOW_S)

    def _is_spatial_duplicate(
        self,
        recientes: list[tuple],
        ts: float,
        punto_cruce: tuple[float, float],
        t: float,
        bbox_canvas: tuple[float, float, float, float] | None,
        line: Line,
    ) -> bool:
        """¿El evento actual es duplicado de alguno reciente según spatial?"""
        length = math.hypot(line.x2 - line.x1, line.y2 - line.y1) or 1.0
        width_thresh = self.cfg.dedup_width_factor * self.cfg.person_width_px
        gap_thresh = 0.4 * self.cfg.person_width_px
        for c in recientes:
            c_ts = c[0]
            c_x, c_y = c[1], c[2]
            c_t = c[3] if len(c) > 3 else project_param(line, (c_x, c_y))
            c_bbox = c[4] if len(c) > 4 else None
            c_win = c[5] if len(c) > 5 else self.cfg.dedup_seconds
            if ts - c_ts > c_win:
                continue
            if c_bbox is not None and bbox_canvas is not None:
                # (a) mismo cuerpo fragmentado/duplicado con caja solapada.
                if bbox_overlap_ratio(bbox_canvas, c_bbox) >= 0.3:
                    return True
                # (b) cruce muy próximo a lo largo de la línea y cajas cercanas.
                if (abs(t - c_t) * length < width_thresh
                        and bbox_gap(bbox_canvas, c_bbox) <= gap_thresh):
                    return True
            elif abs(t - c_t) * length < width_thresh:
                return True
        return False

    def process(self, frame: np.ndarray, ts: float) -> list[CrossingEvent]:
        """Procesa un frame y devuelve los cruces de TODAS las líneas."""
        self.frames += 1
        prev_frame = self._prev_frame
        self._prev_frame = frame
        cands = self._candidates(frame)

        for t in self.tracks:
            t.stale += 1

        matched = self._match(cands, ts)
        events: list[CrossingEvent] = []

        sx, sy = self.coord_scale
        for i, t in matched.items():
            bb, centroid = cands[i]
            t.stale = 0
            t.bbox = bb
            t.centroid = centroid
            t.frames += 1
            t.last_ts = ts
            punto = (centroid[0] / sx, centroid[1] / sy)
            for line in self.lines:
                self._eval_line(t, line, frame, ts, punto, events,
                                prev_frame=prev_frame)
            t.prev_canvas = punto
            t.prev_ts = ts

        for i, (bb, centroid) in enumerate(cands):
            if i not in matched:
                punto = (centroid[0] / sx, centroid[1] / sy)
                self.tracks.append(_Track(self._next_id, bb, centroid, ts,
                                          prev_canvas=punto))
                self._next_id += 1

        self.tracks = [
            t for t in self.tracks
            if t.stale <= self.cfg.track_ttl
            and (ts - t.last_ts) <= max(0.0, self.cfg.track_ttl_s)
        ]
        return events

    def snapshot_tracks(self) -> list[dict]:
        """Instantánea de las pistas activas (para asociar caras a cuerpos).

        `bbox` va en coordenadas del fotograma procesado (x, y, w, h).
        """
        return [
            {
                "track_id": int(t.tid),
                "bbox": tuple(float(v) for v in t.bbox) if t.bbox is not None else None,
                "frames": int(t.frames),
                "last_ts": float(t.last_ts),
            }
            for t in self.tracks
        ]

    def stats(self) -> dict:
        return {
            "frames": self.frames,
            "tracks": len(self.tracks),
            "crossings": self.crossings,
            "rejected_outside_segment": self.rejected_outside_segment,
            "rejected_short_track": self.rejected_short_track,
            "rejected_static": self.rejected_static,
            "rejected_dedup": self.rejected_dedup,
            "rejected_dedup_time": self.rejected_dedup_time,
            "rejected_dedup_space": self.rejected_dedup_space,
            "by_line": dict(self.by_line),
        }


class CrossingDetector:
    """Compatibilidad: un detector por línea sobre un `CrossingEngine`.

    El motor clásico y el stream usan `CrossingEngine` directamente cuando hay
    varias líneas; esta clase mantiene la API histórica (`process(frame, ts)`)
    para tests, harness y calibración.
    """

    def __init__(self, line: Line, cfg: CrossingConfig | None = None):
        self.line = line
        self.cfg = cfg or CrossingConfig()
        self.engine = CrossingEngine([line], self.cfg)

    def process(self, frame: np.ndarray, timestamp: float) -> list[CrossingEvent]:
        return self.engine.process(frame, timestamp)

    @property
    def tracks(self):
        return self.engine.tracks
