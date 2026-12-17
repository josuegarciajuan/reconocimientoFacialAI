#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generador sintético de secuencias para el detector de cruces.

Produce fotogramas (fondo gris con ruido leve + siluetas claras en movimiento)
pensados para probar `motor/cruces.py` sin depender de vídeos reales. Se usa
desde los tests y desde `motor/eval_cruces_suite.py`.

Convenciones:
- Los fotogramas se generan en el espacio del LIENZO del panel (750×562 por
  defecto), que es donde `CrossingEngine` evalúa la geometría. Así las medidas
  en px del lienzo (p.ej. `person_width_px`) coinciden con las de la imagen.
- Cada persona tiene posición y velocidad propias; `person_crossing_line()`
  ayuda a construir una persona que cruza la línea en `cross_t` segundos y a
  `lane_px` px del punto medio (a lo largo de la línea).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterator

import cv2
import numpy as np

from motor.cruces import CANVAS_HEIGHT, CANVAS_WIDTH, Line


@dataclass
class Person:
    """Silueta en movimiento (posición en t=0 y velocidad en px/s del lienzo)."""

    x0: float
    y0: float
    vx: float
    vy: float
    width: float = 40.0
    height: float = 80.0
    shape: str = "rect"          # "rect" | "ellipse"
    value: int = 235
    # Oscilación opcional en x (para personas paradas/jitter): x += amp*sin(...)
    osc_amp: float = 0.0
    osc_hz: float = 0.0
    # Trayectoria por tramos `(t, x, y)` (interpolación lineal). Si se define,
    # sustituye a `(x0,y0) + v*t`; útil para parar/arrancar o cambiar de carril.
    keyframes: list[tuple[float, float, float]] | None = None
    # Ventana de visibilidad en segundos (fuera de ella no se dibuja).
    visible_from: float = -1e12
    visible_until: float = 1e12

    def center(self, t: float) -> tuple[float, float]:
        if self.keyframes:
            kf = self.keyframes
            if t <= kf[0][0]:
                x, y = kf[0][1], kf[0][2]
            elif t >= kf[-1][0]:
                x, y = kf[-1][1], kf[-1][2]
            else:
                x, y = kf[-1][1], kf[-1][2]
                for (t0, x0, y0), (t1, x1, y1) in zip(kf, kf[1:]):
                    if t0 <= t <= t1:
                        if t1 <= t0:
                            x, y = x1, y1
                        else:
                            a = (t - t0) / (t1 - t0)
                            x = x0 + (x1 - x0) * a
                            y = y0 + (y1 - y0) * a
                        break
            if self.osc_amp:
                x += self.osc_amp * math.sin(2.0 * math.pi * self.osc_hz * t)
            return (x, y)
        x = self.x0 + self.vx * t
        if self.osc_amp:
            x += self.osc_amp * math.sin(2.0 * math.pi * self.osc_hz * t)
        return (x, self.y0 + self.vy * t)


def person_crossing_line(
    line: Line,
    *,
    lane_px: float = 0.0,
    cross_t: float = 0.8,
    speed: float = 200.0,
    direction: int = 1,
    width: float = 40.0,
    height: float = 80.0,
    shape: str = "rect",
    **extra,
) -> Person:
    """Persona que cruza `line` en `cross_t` s, desplazada `lane_px` a lo largo.

    `direction` +1 mueve el centro hacia el lado de distancia con signo
    positiva (normal `(-uy, ux)`); -1 al contrario.
    """
    dx = line.x2 - line.x1
    dy = line.y2 - line.y1
    ln = math.hypot(dx, dy) or 1.0
    ux, uy = dx / ln, dy / ln
    nx, ny = -uy, ux
    mx = (line.x1 + line.x2) / 2.0
    my = (line.y1 + line.y2) / 2.0
    sign = 1.0 if direction >= 0 else -1.0
    vx = nx * speed * sign
    vy = ny * speed * sign
    x_cross = mx + ux * lane_px
    y_cross = my + uy * lane_px
    x0 = x_cross - vx * cross_t
    y0 = y_cross - vy * cross_t
    return Person(x0, y0, vx, vy, width=width, height=height,
                  shape=shape, **extra)


def _background(width: int, height: int, rng: np.random.Generator,
                noise: float) -> np.ndarray:
    base = np.full((height, width), 120.0, dtype=np.float32)
    if noise > 0:
        base += rng.normal(0.0, noise, size=(height, width))
    frame = np.clip(base, 0, 255).astype(np.uint8)
    return cv2.merge((frame, frame, frame))


def _draw_person(frame: np.ndarray, p: Person, t: float) -> None:
    if t < p.visible_from or t > p.visible_until:
        return
    cx, cy = p.center(t)
    hw, hh = p.width / 2.0, p.height / 2.0
    h, w = frame.shape[:2]
    if cx + hw < 0 or cx - hw >= w or cy + hh < 0 or cy - hh >= h:
        return
    color = (p.value, p.value, p.value)
    if p.shape == "ellipse":
        cv2.ellipse(frame, (int(round(cx)), int(round(cy))),
                    (max(1, int(round(hw))), max(1, int(round(hh)))),
                    0, 0, 360, color, -1)
    else:
        x1 = int(round(cx - hw))
        y1 = int(round(cy - hh))
        x2 = int(round(cx + hw))
        y2 = int(round(cy + hh))
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, -1)


def iter_sequence(
    line: Line | None,
    people: list[Person],
    *,
    fps: float,
    duration_s: float = 3.0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    warmup_s: float = 2.0,
    noise: float = 5.0,
    seed: int = 0,
    flash: tuple[float, float, float] | None = None,
    frame_hook=None,
) -> Iterator[tuple[np.ndarray, float]]:
    """Genera `(frame, ts)` de una secuencia sintética.

    - `warmup_s`: fotogramas de fondo sin personas (mínimo 5) para que MOG2
      estabilice el modelo de fondo; sus `ts` son negativos.
    - `flash = (inicio_s, duracion_s, delta)`: suma `delta` a todo el frame
      (cambio global de luz) en ese intervalo para comprobar que no genera
      cruces.
    - `frame_hook(t, frame)`: gancho opcional para modificaciones ad-hoc.
    """
    fps = float(fps)
    if fps <= 0:
        raise ValueError("fps debe ser > 0")
    step = 1.0 / fps
    rng = np.random.default_rng(seed)
    warm_frames = max(5, int(round(warmup_s * fps)))
    # Calentamiento: solo fondo.
    for k in range(warm_frames):
        ts = -step * (warm_frames - k)
        frame = _background(width, height, rng, noise)
        if frame_hook is not None:
            frame_hook(ts, frame)
        yield frame, float(ts)

    n_frames = max(1, int(round(duration_s * fps)) + 1)
    for k in range(n_frames):
        ts = k * step
        frame = _background(width, height, rng, noise)
        for p in people:
            _draw_person(frame, p, ts)
        if flash is not None:
            t0, dur, delta = flash
            if t0 <= ts <= t0 + dur:
                frame = np.clip(frame.astype(np.int16) + int(round(delta)),
                                0, 255).astype(np.uint8)
        if frame_hook is not None:
            frame_hook(ts, frame)
        yield frame, float(ts)


def generate_sequence(
    line: Line | None,
    people: list[Person],
    *,
    fps: float,
    duration_s: float = 3.0,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    warmup_s: float = 2.0,
    noise: float = 5.0,
    seed: int = 0,
    flash: tuple[float, float, float] | None = None,
    frame_hook=None,
) -> list[tuple[np.ndarray, float]]:
    """Igual que `iter_sequence` pero devuelve la lista completa."""
    return list(iter_sequence(
        line, people, fps=fps, duration_s=duration_s, width=width,
        height=height, warmup_s=warmup_s, noise=noise, seed=seed,
        flash=flash, frame_hook=frame_hook,
    ))
