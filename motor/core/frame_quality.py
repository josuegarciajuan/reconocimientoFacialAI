"""Puntuación barata de calidad por frame (sin inferencia) — motor/core/frame_quality.py

Objetivo (F2b del plan de análisis de stream): decidir qué frame de una ventana merece una
pasada de RetinaFace@1280 sin pagar la inferencia en el resto. Todo lo de este módulo es
OpenCV clásico (~0,1-1 ms por frame a resolución reducida), determinista y sin estado global.

Componentes de la puntuación 0..1:

- `sharp`: nitidez por varianza del Laplaciano en la zona de interés (ROI de movimiento si se
  conoce; si no, el centro del frame). Es el predictor principal de `face_sharpness`.
- `steady`: 1 - desenfoque de movimiento, medido como cuánto cambia el ROI entre frames
  consecutivos (diferencia de píxel normalizada). Un frame de un barrido sale "poco steady".
- `light`: cuánto se aleja la luminancia media de la zona media (penaliza regiones quemadas
  o casi negras, donde RetinaFace baja el recall).

No sustituye a `motor/core/quality.py` (que mide SOBRE una cara ya detectada); lo complementa:
aquí no existe bbox de cara todavía.
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class FrameQuality:
    score: float      # puntuación combinada 0..1 (mayor = mejor candidato)
    sharp: float      # nitidez normalizada 0..1
    steady: float     # 1 - movimiento en el ROI 0..1
    light: float      # acercamiento de la luminancia a la zona media 0..1
    lap_var: float    # varianza Laplaciana cruda (diagnóstico/umbrales por cámara)
    mean_lum: float   # luminancia media del ROI (0..255)

    def as_dict(self) -> dict:
        return {
            "score": round(self.score, 4), "sharp": round(self.sharp, 4),
            "steady": round(self.steady, 4), "light": round(self.light, 4),
            "lap_var": round(self.lap_var, 2), "mean_lum": round(self.mean_lum, 2),
        }


class FrameQualityScorer:
    """Mide la calidad de un frame comparándolo con el anterior (desenfoque de movimiento).

    Pasos: reducción a gris + reescalado a `analysis_side` (por defecto 320 px de lado mayor),
    ROI opcional recortada, Laplaciano, luminancia y diferencia temporal. Parámetros con
    nombres claros para que el barrido de F2b pueda ajustarlos por cámara si hiciera falta.
    """

    def __init__(self, analysis_side: int = 320, lap_ref: float = 120.0,
                 motion_ref: float = 18.0, weights: tuple[float, float, float] = (0.9, 0.0, 0.1),
                 mode: str = "blocks"):
        self.analysis_side = max(64, int(analysis_side))
        # `lap_ref`: varianza Laplaciana del ROI que se considera "nítido" (1.0). 120 es
        # conservador para escenas de interior; el barrido puede reajustarlo con datos.
        self.lap_ref = float(max(1e-6, lap_ref))
        # `motion_ref`: diferencia media (0..255) entre frames consecutivos que se considera
        # "movimiento total" (0.0 en steady). 18 ≈ barrido claro en interior.
        self.motion_ref = float(max(1e-6, motion_ref))
        # `mode`: "blocks" puntúa la nitidez con el percentil 95 de la varianza Laplaciana
        # por bloques 4x4 (la cara suele ser la zona más nítida del encuadre) y "full" con
        # la varianza del ROI entero. Medido en el banco (calibrate_quality.py): "blocks"
        # predice la calidad del crop mejor que el frame completo; `steady` correlaciona
        # NEGATIVO con la calidad (un frame estático no es más nítido), por eso su peso
        # por defecto es 0.
        self.mode = mode if mode in ("blocks", "full") else "blocks"
        w_s, w_st, w_l = weights
        total = float(w_s + w_st + w_l) or 1.0
        self.w_sharp, self.w_steady, self.w_light = w_s / total, w_st / total, w_l / total
        self._prev_gray: np.ndarray | None = None

    # ------------------------------------------------------------------ utilidades
    def reset(self) -> None:
        """Olvida el frame anterior (fin de clip / reencuadre / track nuevo)."""
        self._prev_gray = None

    @staticmethod
    def _as_array(frame) -> np.ndarray:
        """Acepta ndarray, subclases y objetos con `__array__` (tests/instrumentación)."""
        if isinstance(frame, np.ndarray):
            return frame
        conv = getattr(frame, "__array__", None)
        return np.asarray(conv() if callable(conv) else frame)

    def _prepare(self, frame) -> np.ndarray:
        frame = self._as_array(frame)
        h, w = frame.shape[:2]
        side = max(h, w)
        if side > self.analysis_side:
            s = self.analysis_side / float(side)
            frame = cv2.resize(frame, (max(1, int(round(w * s))), max(1, int(round(h * s)))),
                               interpolation=cv2.INTER_AREA)
        if frame.ndim == 2:
            return frame
        return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    @staticmethod
    def _roi(gray: np.ndarray, roi) -> np.ndarray:
        """Recorta el ROI (fracciones 0..1 o píxeles del original) del gris analizado."""
        h, w = gray.shape[:2]
        if roi is None:
            return gray[h // 4:max(h // 4 + 1, h - h // 4),
                        w // 4:max(w // 4 + 1, w - w // 4)]
        x1, y1, x2, y2 = (float(v) for v in roi)
        # `roi` se da en fracciones 0..1 cuando todos los valores son <= 1.
        if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.0:
            x1, x2 = x1 * w, x2 * w
            y1, y2 = y1 * h, y2 * h
        x1 = max(0, min(w - 1, int(x1)))
        y1 = max(0, min(h - 1, int(y1)))
        x2 = max(x1 + 1, min(w, int(x2)))
        y2 = max(y1 + 1, min(h, int(y2)))
        sub = gray[y1:y2, x1:x2]
        return sub if sub.size else gray

    # ------------------------------------------------------------------ medida
    def score(self, frame: np.ndarray, roi=None) -> FrameQuality:
        gray = self._prepare(frame)
        sub = self._roi(gray, roi)

        lap = cv2.Laplacian(sub, cv2.CV_64F)
        lap_var = float(lap.var())
        if self.mode == "blocks":
            hh, ww = sub.shape[:2]
            bh, bw = max(1, hh // 4), max(1, ww // 4)
            vals = [float(lap[y:y + bh, x:x + bw].var())
                    for y in range(0, hh - bh + 1, bh) for x in range(0, ww - bw + 1, bw)]
            lap_var = float(np.percentile(vals, 95)) if vals else lap_var
        sharp = min(1.0, lap_var / self.lap_ref)

        mean_lum = float(sub.mean())
        # Zona media de trabajo 70..180; fuera de ella cae rápido a 0.
        light = max(0.0, 1.0 - abs(mean_lum - 125.0) / 100.0)

        if self._prev_gray is not None and self._prev_gray.shape == gray.shape:
            motion = float(self._roi(cv2.absdiff(gray, self._prev_gray), roi).mean())
        else:
            motion = 0.0
        steady = max(0.0, 1.0 - motion / self.motion_ref)
        self._prev_gray = gray

        score = self.w_sharp * sharp + self.w_steady * steady + self.w_light * light
        return FrameQuality(score=score, sharp=sharp, steady=steady, light=light,
                            lap_var=lap_var, mean_lum=mean_lum)

    def score_native(self, native_frame, roi=None) -> FrameQuality:
        """Puntúa usando la imagen de ANÁLISIS del `NativeResolutionFrame`.

        No reduce ni modifica el original: usa el derivado de análisis si
        existe (y el original intacto queda como referencia de resolución).
        """
        analysis = getattr(native_frame, "analysis", None)
        if analysis is None:
            analysis = getattr(native_frame, "original", native_frame)
        return self.score(analysis, roi=roi)
