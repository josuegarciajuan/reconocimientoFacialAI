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


# ===========================================================================
# V3/F9 — Reserva de hasta 4 candidatas diversas y cierre de seguimiento
# ===========================================================================


@dataclass
class BestPhotoCandidate:
    """Una candidata a mejor fotografía del recorrido (con su evidencia)."""

    candidate_id: str
    payload: object = None          # bytes/ndarray/crop asociado a la candidata
    ts: float = 0.0
    original_ref: str = ""          # referencia a la fotografía original
    valid: bool = True
    derived: bool = False
    global_score: float = 0.0       # puntuación facial combinada 0..1 (F9.2)
    native_side_px: float = 0.0     # resolución facial nativa (sin ampliar)
    sharpness_norm: float = 0.0
    frontality: float = 0.0         # 0..1
    exposure: float = 0.0           # 0..1 (iluminación/exposición facial)
    global_quality: float = 0.0     # calidad GLOBAL previa del fotograma (selector)
    fingerprint: object = None      # hash perceptual opcional
    metadata: dict = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}

    def size_bytes(self) -> int:
        p = self.payload
        total = 0
        if p is not None:
            try:
                if isinstance(p, (bytes, bytearray, memoryview)):
                    total += len(p)
                elif isinstance(p, np.ndarray):
                    total += int(p.nbytes)
                else:
                    total += int(len(p))
            except Exception:  # noqa: BLE001
                pass
        meta = self.metadata or {}
        fb = meta.get("frame_bytes")
        if isinstance(fb, (bytes, bytearray, memoryview)):
            total += len(fb)
        hq = meta.get("hq_frame")
        if isinstance(hq, tuple) and len(hq) >= 2:
            try:
                total += int(getattr(hq[1], "nbytes", 0) or 0)
            except Exception:  # noqa: BLE001
                pass
        return total

    def to_dict(self) -> dict:
        meta = {}
        for k, v in (self.metadata or {}).items():
            if k in ("frame_bytes", "hq_frame"):
                continue
            if isinstance(v, (bytes, bytearray, memoryview)):
                meta[k] = f"<{len(v)} bytes>"
            else:
                meta[k] = v
        return {
            "candidate_id": str(self.candidate_id),
            "ts": float(self.ts),
            "original_ref": str(self.original_ref),
            "valid": bool(self.valid),
            "derived": bool(self.derived),
            "global_score": round(float(self.global_score), 4),
            "native_side_px": round(float(self.native_side_px), 2),
            "sharpness_norm": round(float(self.sharpness_norm), 2),
            "frontality": round(float(self.frontality), 4),
            "exposure": round(float(self.exposure), 4),
            "global_quality": round(float(self.global_quality), 4),
            "metadata": meta,
            "bytes": self.size_bytes(),
        }


@dataclass
class BestPhotoResult:
    """Resultado de cerrar el seguimiento (sin liberar aún la referencia)."""

    best_photo: BestPhotoCandidate | None = None
    best_original: BestPhotoCandidate | None = None
    derived: BestPhotoCandidate | None = None
    candidates: list = None
    reason: str = ""
    discarded_invalid: int = 0

    def __post_init__(self):
        if self.candidates is None:
            self.candidates = []

    def to_dict(self) -> dict:
        return {
            "best_photo": self.best_photo.to_dict() if self.best_photo else None,
            "best_original": (self.best_original.to_dict()
                              if self.best_original else None),
            "derived": self.derived.to_dict() if self.derived else None,
            "candidates": [c.to_dict() for c in self.candidates],
            "reason": self.reason,
            "discarded_invalid": int(self.discarded_invalid),
        }


def _payload_fingerprint(payload) -> str | None:
    """Hash perceptual compacto (dHash 8×8) si el payload es una imagen."""
    try:
        if isinstance(payload, (bytes, bytearray, memoryview)):
            buf = np.frombuffer(bytes(payload), dtype=np.uint8)
            arr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        else:
            arr = np.asarray(payload)
        if arr is None or arr.size == 0:
            return None
        if arr.ndim == 3 and arr.shape[2] >= 3:
            gray = cv2.cvtColor(arr[:, :, :3], cv2.COLOR_BGR2GRAY)
        elif arr.ndim == 2:
            gray = arr
        else:
            return None
        small = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
        diff = small[:, 1:] > small[:, :-1]
        return "".join("1" if v else "0" for v in diff.reshape(-1))
    except Exception:  # noqa: BLE001
        return None


def _fingerprint_distance(a, b) -> int:
    if not a or not b or len(a) != len(b):
        return 64
    return sum(1 for x, y in zip(str(a), str(b)) if x != y)


class BestPhotoReserve:
    """Reserva de hasta 4 candidatas diversas por seguimiento (F9.3/F9.4).

    Roles: mejor calidad global, mayor resolución original, mejor frontalidad y
    mayor nitidez. Se evita conservar imágenes prácticamente idénticas
    (fingerprint dHash). Una candidata inválida **nunca** sustituye a la mejor
    evidencia anterior. Al cerrar (`close`) elige la mejor fotografía original,
    expone el derivado si procede y libera la memoria de la reserva.
    """

    ROLES = ("global", "resolution", "frontality", "sharpness")

    def __init__(self, *, max_candidates: int = 4,
                 similarity_hamming: int = 6,
                 weights=None, max_bytes: int = 16 * 1024 * 1024):
        self.max_candidates = max(1, min(4, int(max_candidates)))
        self.similarity_hamming = max(0, int(similarity_hamming))
        self.weights = weights
        # V4/S10: presupuesto de bytes de la reserva por pista (0 = sin tope).
        self.max_bytes = max(0, int(max_bytes or 0))
        self._items: list[BestPhotoCandidate] = []
        self._derived: BestPhotoCandidate | None = None
        self._closed = False
        self.invalid_kept = 0
        self.invalid_dropped = 0
        self.identical_dropped = 0
        self.substitutions = 0
        self.budget_dropped = 0

    # -- utilidades -----------------------------------------------------
    def __len__(self) -> int:
        return len(self._items) + (1 if self._derived is not None else 0)

    def __iter__(self):
        return iter(self.candidates())

    def candidates(self) -> list[BestPhotoCandidate]:
        out = list(self._items)
        if self._derived is not None:
            out.append(self._derived)
        return out

    def memory_bytes(self) -> int:
        return sum(c.size_bytes() for c in self.candidates())

    def fingerprint(self, candidate: BestPhotoCandidate):
        if candidate.fingerprint is not None:
            return candidate.fingerprint
        # V4/S10: cachear el hash para no decodificar el JPEG en cada criterio.
        fp = _payload_fingerprint(candidate.payload)
        candidate.fingerprint = fp
        return fp

    def _metrics(self, c: BestPhotoCandidate) -> dict[str, float]:
        return {
            "global": float(c.global_score),
            "resolution": float(c.native_side_px),
            "frontality": float(c.frontality),
            "exposure_frontality": float(c.frontality) + 0.5 * float(c.exposure),
            "sharpness": float(c.sharpness_norm),
        }

    @staticmethod
    def _winner(items: list[BestPhotoCandidate], role: str
                ) -> BestPhotoCandidate | None:
        if not items:
            return None
        key = {
            "global": lambda c: float(c.global_score),
            "resolution": lambda c: float(c.native_side_px),
            # Rol "mejor exposición/frontalidad": combina ambos (si una
            # candidata antigua no trae exposición, equivale a frontalidad).
            "frontality": lambda c: (float(c.frontality)
                                     + 0.5 * float(c.exposure)),
            "sharpness": lambda c: float(c.sharpness_norm),
        }[role]
        # En empate gana la candidata ya existente (se conserva la anterior).
        best = items[0]
        best_v = key(best)
        for c in items[1:]:
            v = key(c)
            if v > best_v:
                best, best_v = c, v
        return best

    def _similar_existing(self, candidate: BestPhotoCandidate
                          ) -> BestPhotoCandidate | None:
        fp = self.fingerprint(candidate)
        if fp is None:
            return None
        for c in self._items:
            if _fingerprint_distance(fp, self.fingerprint(c)) <= \
                    self.similarity_hamming:
                return c
        return None

    # -- API ------------------------------------------------------------
    def offer(self, candidate_id: str, payload=None, *,
              ts: float = 0.0, original_ref: str = "", valid: bool = True,
              derived: bool = False, global_score: float = 0.0,
              native_side_px: float = 0.0, sharpness_norm: float = 0.0,
              frontality: float = 0.0, exposure: float = 0.0,
              global_quality: float = 0.0, fingerprint=None,
              metadata: dict | None = None) -> bool:
        """Ofrece una candidata. Devuelve True si entra/mejora la reserva."""
        if self._closed:
            return False
        cand = BestPhotoCandidate(
            candidate_id=str(candidate_id), payload=payload, ts=float(ts),
            original_ref=str(original_ref or candidate_id),
            valid=bool(valid), derived=bool(derived),
            global_score=float(global_score or 0.0),
            native_side_px=float(native_side_px or 0.0),
            sharpness_norm=float(sharpness_norm or 0.0),
            frontality=float(frontality or 0.0),
            exposure=float(exposure or 0.0),
            global_quality=float(global_quality or 0.0),
            fingerprint=fingerprint, metadata=dict(metadata or {}))
        return self.add(cand)

    def add(self, candidate: BestPhotoCandidate) -> bool:
        if self._closed or candidate is None:
            return False
        if not candidate.valid or candidate.payload is None:
            # F9.3: una imagen inválida NUNCA sustituye la mejor evidencia.
            if self._items:
                self.invalid_kept += 1
            else:
                self.invalid_dropped += 1
            return False

        # Derivado mejorado: 1 por seguimiento, separado de la reserva de 4
        # originales (así nunca desplaza a la mejor fotografía original).
        if candidate.derived:
            cur = self._derived
            if cur is not None:
                if self._is_similar(candidate, cur):
                    if float(candidate.global_score) <= float(cur.global_score):
                        self.identical_dropped += 1
                        return False
                elif float(candidate.global_score) <= float(cur.global_score):
                    return False
            self._derived = candidate
            return True

        # Prácticamente idéntica a una existente: no duplicar; si la nueva es
        # mejor (mayor score global) sustituye, si no se conserva la anterior.
        dup = self._similar_existing(candidate)
        if dup is not None:
            if float(candidate.global_score) <= float(dup.global_score):
                self.identical_dropped += 1
                return False
            self._items = [c for c in self._items if c is not dup]
            self.substitutions += 1

        pool = list(self._items) + [candidate]
        winners: list[BestPhotoCandidate] = []
        seen_ids = set()
        for role in self.ROLES:
            w = self._winner(pool, role)
            if w is not None and w.candidate_id not in seen_ids:
                winners.append(w)
                seen_ids.add(w.candidate_id)
        # El nuevo solo entra si gana algún rol; si no, se conserva la reserva.
        if not any(w is candidate for w in winners):
            return False
        # Evita que dos ganadores sean casi idénticos (aunque cambie fingerprint
        # por recorte): conserva el de mayor score global. Misma imagen
        # (payload idéntico / mismo fingerprint) nunca ocupa dos roles.
        final: list[BestPhotoCandidate] = []
        for w in sorted(winners, key=lambda c: -float(c.global_score)):
            if any((w.payload is x.payload and w is not x)
                   or self._is_similar(w, x) for x in final):
                self.identical_dropped += 1
                continue
            final.append(w)
        final = final[:self.max_candidates]
        # Presupuesto de bytes: si excede, conserva primero la mejor global y
        # luego las de mayor score hasta que quepa (mínimo 1).
        if self.max_bytes > 0 and final:
            ordered = sorted(final, key=lambda c: -float(c.global_score))
            kept: list[BestPhotoCandidate] = []
            used = 0
            for c in ordered:
                nb = int(c.size_bytes())
                if kept and used + nb > self.max_bytes:
                    self.budget_dropped += 1
                    continue
                kept.append(c)
                used += nb
            final = [c for c in final if any(c is k for k in kept)]
        changed = [id(c) for c in self._items] != [id(c) for c in final]
        if changed:
            self._items = final
        return changed

    def _is_similar(self, a: BestPhotoCandidate,
                    b: BestPhotoCandidate) -> bool:
        fa, fb = self.fingerprint(a), self.fingerprint(b)
        if fa is None or fb is None:
            return False
        return _fingerprint_distance(fa, fb) <= self.similarity_hamming

    def select(self) -> BestPhotoResult:
        """Evalúa candidatas válidas sin liberar la reserva."""
        pool = list(self._items)
        if self._derived is not None:
            pool.append(self._derived)
        valid = [c for c in pool if c.valid and c.payload is not None]
        if not valid:
            return BestPhotoResult(reason="sin_candidatas_validas",
                                   candidates=[],
                                   discarded_invalid=self.invalid_dropped)
        originals = [c for c in valid if not c.derived]
        derived = [c for c in valid if c.derived]
        best_original = (max(originals, key=lambda c: float(c.global_score))
                         if originals else None)
        best_derived = (max(derived, key=lambda c: float(c.global_score))
                        if derived else None)
        best_photo = best_original or best_derived
        if best_photo is None:
            return BestPhotoResult(reason="sin_candidatas",
                                   candidates=valid,
                                   discarded_invalid=self.invalid_dropped)
        reason = "mejor_original" if best_original is not None else "solo_derivado"
        return BestPhotoResult(
            best_photo=best_photo, best_original=best_original,
            derived=best_derived, candidates=self.candidates(),
            reason=reason, discarded_invalid=self.invalid_dropped)

    def close(self) -> BestPhotoResult:
        """Cierra el seguimiento: selecciona, libera payloads y vacía la reserva."""
        result = self.select()
        # Conservar solo la referencia devuelta; el resto se libera.
        keep = [id(x) for x in (result.best_photo, result.best_original,
                                result.derived) if x is not None]
        for c in self.candidates():
            if id(c) not in keep:
                c.payload = None
        self._items = []
        self._derived = None
        self._closed = True
        return result

    def clear(self) -> None:
        """Libera memoria de todas las candidatas sin seleccionar."""
        for c in self.candidates():
            c.payload = None
        self._items = []
        self._derived = None
        self._closed = True

    def stats(self) -> dict:
        return {
            "n": len(self),
            "bytes": self.memory_bytes(),
            "max_candidates": self.max_candidates,
            "invalid_kept": self.invalid_kept,
            "invalid_dropped": self.invalid_dropped,
            "identical_dropped": self.identical_dropped,
            "substitutions": self.substitutions,
            "budget_dropped": self.budget_dropped,
            "derived": self._derived is not None,
            "closed": self._closed,
        }
