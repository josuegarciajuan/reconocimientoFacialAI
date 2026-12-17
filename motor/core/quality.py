"""Métricas de calidad: enfoque (Laplaciano) y pose."""
from __future__ import annotations

import dataclasses
import os
from typing import TYPE_CHECKING

import cv2
import numpy as np

from .model import Face

if TYPE_CHECKING:  # evita el ciclo de importación config <-> quality
    from .config import Config


def laplacian_variance(gray: np.ndarray) -> float:
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def pose_valida(face: Face, cfg: "Config") -> bool:
    """True solo si la pose es finita y |yaw|/|pitch|/|roll| no exceden los límites.

    Una pose no fiable no debe usarse para enrutar ni para filtrar
    pose-conscientemente (se trata como "desconocida"): las caras pequeñas suelen
    traer yaw/pitch degenerados que clasificaban mal la situación.
    """
    try:
        yaw = float(face.yaw)
        pitch = float(face.pitch)
        roll = float(face.roll)
    except (TypeError, ValueError):
        return False
    if not (np.isfinite(yaw) and np.isfinite(pitch) and np.isfinite(roll)):
        return False
    return (abs(yaw) <= cfg.pose_valid_yaw
            and abs(pitch) <= cfg.pose_valid_pitch
            and abs(roll) <= cfg.pose_valid_roll)


def face_sharpness(img: np.ndarray, face: Face, pad: int = 0) -> float:
    """Varianza del Laplaciano sobre el recorte de la cara (más alto = más enfocada)."""
    x1, y1, x2, y2 = face.bbox
    h, w = img.shape[:2]
    x1 = max(0, x1 - pad)
    y1 = max(0, y1 - pad)
    x2 = min(w, x2 + pad)
    y2 = min(h, y2 + pad)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    return laplacian_variance(gray)


def is_focused(face: Face, img: np.ndarray, min_sharpness: float) -> bool:
    return face_sharpness(img, face) >= min_sharpness


# Lado de referencia de la nitidez normalizada (px). Un recorte se reescala a
# este tamaño antes de medir el Laplaciano, de modo que una cara de 30 px y una
# de 96 px sean comparables.
SHARPNESS_REF_SIDE = 96


def face_sharpness_norm(img: np.ndarray, face: Face, pad: int = 0,
                        ref_side: int = SHARPNESS_REF_SIDE) -> float:
    """Nitidez COMPARABLE ENTRE TAMAÑOS de cara (varianza del Laplaciano).

    `face_sharpness` mide la varianza del Laplaciano sobre el recorte nativo:
    ese valor depende del tamaño de la cara (más píxeles, otra respuesta de
    frecuencia) y en producción resultó estar en otra escala (mínimo 62,
    mediana 2206), por lo que los umbrales 25/60 nunca filtraban nada y una
    única observación creaba identidad siempre.

    Aquí el recorte se normaliza al mismo lado (`ref_side`) antes de medir. Una
    cara pequeña reescalada NO gana detalle (la interpolación suaviza), así que
    su nitidez normalizada baja de forma realista y deja de considerarse
    "excelente". Coste: un `cv2.resize` por cara.
    """
    x1, y1, x2, y2 = (int(round(v)) for v in face.bbox)
    h, w = img.shape[:2]
    x1 = max(0, x1 - pad)
    y1 = max(0, y1 - pad)
    x2 = min(w, x2 + pad)
    y2 = min(h, y2 + pad)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    side = max(1, int(ref_side))
    if gray.shape[0] != side or gray.shape[1] != side:
        interp = cv2.INTER_AREA if min(gray.shape[:2]) > side else cv2.INTER_LINEAR
        gray = cv2.resize(gray, (side, side), interpolation=interp)
    return laplacian_variance(gray)


def face_gradient_energy(img: np.ndarray, face: Face, pad: int = 0,
                         ref_side: int = SHARPNESS_REF_SIDE,
                         density_side: int = 1280) -> float:
    """Energía de gradiente (Sobel) de la cara, comparable entre tamaños.

    Por qué no basta el Laplaciano: sus valores en bruto dependen del tamaño del
    recorte y, sobre todo, **se inflan con los bloques de compresión** del vídeo
    (HEVC/H.265). Medido en la captura del 2026-12-10/11: la foto única de la
    ficha 4 (cara agachada llena de bloques) daba el Laplaciano en bruto MÁS
    ALTO que caras bien enfocadas, así que `identity_min_sharpness` (25 sobre
    esa escala) no filtraba nada.

    La magnitud de Sobel sobre el recorte normalizado a `ref_side` sí separa:
    en la captura del 2026-12-10/11 (n=1.292 caras publicadas, mediana 42,6)
    las dos fichas duplicadas cayeron en el percentil 11 y el 29, mientras el
    nacimiento correcto con una sola observación más flojo quedó en el 83.

    **Densidad fija**: antes de normalizar a `ref_side` el recorte se lleva a la
    densidad de 1280 px de lado mayor (la misma de las evidencias guardadas) si
    el fotograma es mayor. Sin esto el valor dependería de la resolución nativa
    de la cámara (1920 vs 2688) y el mismo umbral serviría para unas cámaras y
    no para otras. Con la corrección, un valor medido en la evidencia de disco
    (1280) se compara directamente con el del stream en vivo.

    Coste: dos `cv2.resize` + dos Sobel sobre un recorte pequeño (< 2 ms).
    """
    x1, y1, x2, y2 = (int(round(v)) for v in face.bbox)
    h, w = img.shape[:2]
    x1 = max(0, x1 - pad)
    y1 = max(0, y1 - pad)
    x2 = min(w, x2 + pad)
    y2 = min(h, y2 + pad)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    # Densidad de referencia: mismo detalle por cara que la evidencia a 1280 px.
    max_side = max(h, w)
    dens = float(density_side or 0)
    if dens > 0 and max_side > dens:
        factor = dens / float(max_side)
        nh = max(1, int(round(gray.shape[0] * factor)))
        nw = max(1, int(round(gray.shape[1] * factor)))
        if nh < gray.shape[0] or nw < gray.shape[1]:
            gray = cv2.resize(gray, (nw, nh), interpolation=cv2.INTER_AREA)
    side = max(1, int(ref_side))
    if gray.shape[0] != side or gray.shape[1] != side:
        interp = cv2.INTER_AREA if min(gray.shape[:2]) > side else cv2.INTER_LINEAR
        gray = cv2.resize(gray, (side, side), interpolation=interp)
    gx = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3)
    return float(np.mean(np.hypot(gx, gy)))


def is_frontal(face: Face, yaw_tol: float = 35.0, pitch_tol: float = 25.0) -> bool:
    return abs(face.yaw) <= yaw_tol and abs(face.pitch) <= pitch_tol


def pose_label(face: Face, yaw_frontal: float = 15.0, yaw_45: float = 22.5,
               yaw_90: float = 67.5, pitch_frontal: float = 20.0) -> str:
    """Etiqueta de pose a partir de yaw/pitch. Los signos se calibran en pruebas reales.

    Las bandas son CONTIGUAS (fix 2026-08-21): la frontera de m45 usa `yaw_frontal`
    (15°) en vez de `yaw_45` (22.5°), eliminando el hueco 15-22.5° que devolvía
    "other" para un giro suave de cabeza. "other" queda como red de seguridad para
    pose degenerada (y pose_compatible la trata como ambigua: nunca descarta).
    """
    yaw, pitch, _ = face.pose
    return pose_label_from(yaw, pitch, yaw_frontal=yaw_frontal, yaw_45=yaw_45,
                           yaw_90=yaw_90, pitch_frontal=pitch_frontal)


def pose_label_from(yaw: float, pitch: float, yaw_frontal: float = 15.0,
                    yaw_45: float = 22.5, yaw_90: float = 67.5,
                    pitch_frontal: float = 20.0) -> str:
    """Etiqueta de pose a partir de yaw/pitch ya calculados (sin objeto Face).

    Misma lógica que `pose_label`; existe para que el stream (que tiene
    `face.pose` pero también puede recibir ángulos sueltos en tests o en la
    capa de decisión) no dependa de construir un `Face`. Una pose no finita se
    trata como `other` (ambigua: nunca descarta).
    """
    try:
        yaw = float(yaw)
        pitch = float(pitch)
    except (TypeError, ValueError):
        return "other"
    if not (yaw == yaw and pitch == pitch):        # NaN
        return "other"
    if abs(pitch) <= pitch_frontal and abs(yaw) <= yaw_frontal:
        return "f"
    if yaw > yaw_90:
        return "pi"       # perfil (calibrar lado)
    if yaw < -yaw_90:
        return "pd"
    if yaw > yaw_frontal:
        return "m45i"
    if yaw < -yaw_frontal:
        return "m45d"
    if pitch < -pitch_frontal:
        return "arr"
    if pitch > pitch_frontal:
        return "aba"
    return "other"


# ===========================================================================
# V3/F9 — Puntuación combinada de la mejor fotografía (0..1)
# ===========================================================================
#
# Pesos iniciales (TASK F9): resolución facial nativa 25 %, nitidez normalizada
# 25 %, frontalidad 15 %, confianza de detección 10 %, iluminación 10 %,
# visibilidad/oclusión 10 %, artefactos de compresión 5 %. Configurables por
# entorno (`os.environ` > `.env` > default); flag reversible `RF_BEST_PHOTO_V3`
# OFF por defecto. La resolución nativa se corrige por `upscale_factor` para
# que una ampliación artificial NO aumente la puntuación.

_DEFECTOS_F9 = {
    "RF_BEST_PHOTO_W_RES": "25",
    "RF_BEST_PHOTO_W_SHARP": "25",
    "RF_BEST_PHOTO_W_FRONT": "15",
    "RF_BEST_PHOTO_W_DET": "10",
    "RF_BEST_PHOTO_W_LIGHT": "10",
    "RF_BEST_PHOTO_W_VIS": "10",
    "RF_BEST_PHOTO_W_COMP": "5",
    "RF_BEST_PHOTO_RES_REF_PX": "128",
    "RF_BEST_PHOTO_SHARP_REF": "120",
}


def _env_raw_f9(nombre: str) -> str | None:
    raw = os.environ.get(nombre)
    if raw is None:
        try:
            from .env import load_env
            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    return raw


def _env_bool_f9(nombre: str, defecto: bool) -> bool:
    raw = _env_raw_f9(nombre)
    if raw is None or str(raw).strip() == "":
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _env_float_f9(nombre: str, defecto: float) -> float:
    raw = _env_raw_f9(nombre)
    if raw is None or str(raw).strip() == "":
        return float(defecto)
    try:
        v = float(raw)
        return v if v == v and abs(v) != float("inf") else float(defecto)
    except (TypeError, ValueError):
        return float(defecto)


def best_photo_enabled() -> bool:
    """Flag reversible de F9 (`RF_BEST_PHOTO_V3`, OFF por defecto)."""
    return _env_bool_f9("RF_BEST_PHOTO_V3", False)


@dataclasses.dataclass(frozen=True, slots=True)
class BestPhotoWeights:
    """Pesos (en %) de la puntuación combinada; se normalizan a suma 1."""

    native_resolution: float = 25.0
    sharpness: float = 25.0
    frontality: float = 15.0
    detection: float = 10.0
    illumination: float = 10.0
    visibility: float = 10.0
    compression: float = 5.0

    def normalized(self) -> "BestPhotoWeights":
        vals = {
            "native_resolution": max(0.0, float(self.native_resolution)),
            "sharpness": max(0.0, float(self.sharpness)),
            "frontality": max(0.0, float(self.frontality)),
            "detection": max(0.0, float(self.detection)),
            "illumination": max(0.0, float(self.illumination)),
            "visibility": max(0.0, float(self.visibility)),
            "compression": max(0.0, float(self.compression)),
        }
        total = sum(vals.values())
        if total <= 0.0 or total != total:
            d = BestPhotoWeights()
            vals = {
                "native_resolution": d.native_resolution,
                "sharpness": d.sharpness,
                "frontality": d.frontality,
                "detection": d.detection,
                "illumination": d.illumination,
                "visibility": d.visibility,
                "compression": d.compression,
            }
            total = sum(vals.values()) or 1.0
        return BestPhotoWeights(**{k: v / total for k, v in vals.items()})

    def as_dict(self, *, normalized: bool = False) -> dict[str, float]:
        w = self.normalized() if normalized else self
        return {
            "native_resolution": float(w.native_resolution),
            "sharpness": float(w.sharpness),
            "frontality": float(w.frontality),
            "detection": float(w.detection),
            "illumination": float(w.illumination),
            "visibility": float(w.visibility),
            "compression": float(w.compression),
        }

    @classmethod
    def desde_entorno(cls) -> "BestPhotoWeights":
        return cls(
            native_resolution=_env_float_f9(
                "RF_BEST_PHOTO_W_RES", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_RES"])),
            sharpness=_env_float_f9(
                "RF_BEST_PHOTO_W_SHARP", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_SHARP"])),
            frontality=_env_float_f9(
                "RF_BEST_PHOTO_W_FRONT", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_FRONT"])),
            detection=_env_float_f9(
                "RF_BEST_PHOTO_W_DET", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_DET"])),
            illumination=_env_float_f9(
                "RF_BEST_PHOTO_W_LIGHT", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_LIGHT"])),
            visibility=_env_float_f9(
                "RF_BEST_PHOTO_W_VIS", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_VIS"])),
            compression=_env_float_f9(
                "RF_BEST_PHOTO_W_COMP", float(_DEFECTOS_F9["RF_BEST_PHOTO_W_COMP"])),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class PhotoFeatures:
    """Características de UNA candidata (unidades nativas, sin ampliar)."""

    native_side_px: float = 0.0     # lado de la cara en el frame nativo (px)
    sharpness_norm: float = 0.0     # face_sharpness_norm
    yaw: float = 0.0
    pitch: float = 0.0
    det_score: float = 0.0
    mean_lum: float = 125.0
    visibility: float = 1.0         # 1 = visible, 0 = oculta
    compression: float = 1.0        # 1 = sin artefactos, 0 = muy comprimida
    upscale_factor: float = 1.0     # >1 si la imagen recibida está interpolada


@dataclasses.dataclass(frozen=True, slots=True)
class PhotoScore:
    """Resultado de la puntuación combinada (0..1) con sus componentes."""

    score: float
    features: dict
    weights: dict
    effective_native_side_px: float = 0.0

    def as_dict(self) -> dict:
        return {
            "score": round(float(self.score), 4),
            "features": {k: round(float(v), 4) for k, v in self.features.items()},
            "weights": {k: round(float(v), 4) for k, v in self.weights.items()},
            "effective_native_side_px": round(
                float(self.effective_native_side_px), 2),
        }


def _clip01(v: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    if x != x:  # NaN
        return 0.0
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


def face_resolution_feature(native_side_px: float, *,
                            upscale_factor: float = 1.0,
                            res_ref_px: float | None = None) -> float:
    """Resolución nativa 0..1; una ampliación artificial no suma puntos.

    El lado efectivo es ``native_side_px / max(1, upscale_factor)``: una cara de
    60 px interpolada ×2 (120 px en la imagen recibida) puntúa como 60 px, no
    como 120.
    """
    try:
        side = float(native_side_px)
    except (TypeError, ValueError):
        side = 0.0
    try:
        up = max(1.0, float(upscale_factor))
    except (TypeError, ValueError):
        up = 1.0
    ref = float(res_ref_px if res_ref_px is not None else _env_float_f9(
        "RF_BEST_PHOTO_RES_REF_PX",
        float(_DEFECTOS_F9["RF_BEST_PHOTO_RES_REF_PX"])))
    ref = max(1.0, ref)
    return _clip01((side / up) / ref)


def face_frontality_feature(yaw: float, pitch: float) -> float:
    """Frontalidad 0..1 a partir de yaw/pitch (grados)."""
    try:
        y = abs(float(yaw))
        p = abs(float(pitch))
    except (TypeError, ValueError):
        return 0.0
    if y != y or p != p:
        return 0.0
    return _clip01(1.0 - (y + 0.5 * p) / 90.0)


def illumination_feature(mean_lum: float) -> float:
    """Acercamiento de la luminancia media a la zona media (0..255)."""
    try:
        m = float(mean_lum)
    except (TypeError, ValueError):
        return 0.0
    if m != m:
        return 0.0
    return _clip01(1.0 - abs(m - 125.0) / 100.0)


def visibility_feature(face=None, *, occlusion_ratio: float | None = None,
                       explicit: float | None = None) -> float:
    """Visibilidad 0..1 (1 = sin oclusión)."""
    if explicit is not None:
        return _clip01(explicit)
    if occlusion_ratio is not None:
        return _clip01(1.0 - float(occlusion_ratio))
    kps = getattr(face, "kps", None) if face is not None else None
    if kps is None:
        return 1.0
    try:
        arr = np.asarray(kps, dtype=np.float32).reshape(-1, 2)
        if arr.shape[0] < 2:
            return 1.0
        bb = getattr(face, "bbox", None)
        if bb is None or len(bb) != 4:
            return 1.0
        x1, y1, x2, y2 = (float(v) for v in bb)
        mx, my = (x2 - x1) * 0.15, (y2 - y1) * 0.15
        inside = ((arr[:, 0] >= x1 - mx) & (arr[:, 0] <= x2 + mx)
                  & (arr[:, 1] >= y1 - my) & (arr[:, 1] <= y2 + my))
        return _clip01(float(inside.sum()) / float(arr.shape[0]))
    except Exception:  # noqa: BLE001
        return 1.0


def compression_artifact_score(img, bbox=None) -> float:
    """1 = sin bloques de compresión; 0 = artefactos muy marcados.

    Mide la energía de gradiente en las fronteras de bloque 8×8 respecto al
    interior del recorte. Una imagen limpia tiene una ratio ~1; los bloques
    JPEG/HEVC disparan la energía justo en los múltiplos de 8.
    """
    try:
        arr = np.asarray(img)
        if arr is None or arr.size == 0:
            return 1.0
        if bbox is not None and len(bbox) == 4:
            h, w = arr.shape[:2]
            x1 = max(0, min(w, int(round(float(bbox[0])))))
            y1 = max(0, min(h, int(round(float(bbox[1])))))
            x2 = max(x1, min(w, int(round(float(bbox[2])))))
            y2 = max(y1, min(h, int(round(float(bbox[3])))))
            if (x2 - x1) >= 8 and (y2 - y1) >= 8:
                arr = arr[y1:y2, x1:x2]
        gray = (arr if arr.ndim == 2
                else cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)).astype(np.float32)
        if gray.shape[0] < 8 or gray.shape[1] < 8:
            return 1.0
        dh = np.abs(np.diff(gray, axis=1))
        dv = np.abs(np.diff(gray, axis=0))
        ratios = []
        if dh.shape[1] >= 8:
            bcols = dh[:, 7::8]
            icols = np.delete(dh, np.s_[7::8], axis=1) if dh.shape[1] > 1 else dh
            bi = float(bcols.mean()) if bcols.size else 0.0
            ii = float(icols.mean()) if icols.size else 0.0
            if ii > 1e-6:
                ratios.append(bi / ii)
            elif bi > 1e-6:
                ratios.append(10.0)
        if dv.shape[0] >= 8:
            brows = dv[7::8, :]
            irows = np.delete(dv, np.s_[7::8], axis=0) if dv.shape[0] > 1 else dv
            bi = float(brows.mean()) if brows.size else 0.0
            ii = float(irows.mean()) if irows.size else 0.0
            if ii > 1e-6:
                ratios.append(bi / ii)
            elif bi > 1e-6:
                ratios.append(10.0)
        if not ratios:
            return 1.0
        ratio = max(ratios)
        return _clip01(1.0 - max(0.0, ratio - 1.0) / 2.0)
    except Exception:  # noqa: BLE001
        return 1.0


def normalize_photo_features(feat: PhotoFeatures, *,
                             res_ref_px: float | None = None,
                             sharp_ref: float | None = None
                             ) -> dict[str, float]:
    """Normaliza las 7 características a 0..1 (resolución sin interpolación)."""
    ref_s = float(sharp_ref if sharp_ref is not None else _env_float_f9(
        "RF_BEST_PHOTO_SHARP_REF",
        float(_DEFECTOS_F9["RF_BEST_PHOTO_SHARP_REF"])))
    ref_s = max(1e-6, ref_s)
    return {
        "native_resolution": face_resolution_feature(
            feat.native_side_px, upscale_factor=feat.upscale_factor,
            res_ref_px=res_ref_px),
        "sharpness": _clip01(float(feat.sharpness_norm) / ref_s),
        "frontality": face_frontality_feature(feat.yaw, feat.pitch),
        "detection": _clip01(feat.det_score),
        "illumination": illumination_feature(feat.mean_lum),
        "visibility": _clip01(feat.visibility),
        "compression": _clip01(feat.compression),
    }


def score_photo_features(feat: PhotoFeatures, *,
                         weights: BestPhotoWeights | None = None,
                         res_ref_px: float | None = None,
                         sharp_ref: float | None = None) -> PhotoScore:
    """Puntuación combinada 0..1 (suma ponderada de las 7 características)."""
    w = (weights or BestPhotoWeights.desde_entorno()).normalized()
    feats = normalize_photo_features(
        feat, res_ref_px=res_ref_px, sharp_ref=sharp_ref)
    wd = w.as_dict()
    total = sum(float(wd[k]) * float(feats.get(k, 0.0)) for k in wd)
    total = _clip01(total)
    try:
        eff = float(feat.native_side_px) / max(1.0, float(feat.upscale_factor))
    except (TypeError, ValueError):
        eff = 0.0
    return PhotoScore(score=total, features=feats, weights=wd,
                      effective_native_side_px=max(0.0, eff))


def face_mean_luminance(img, bbox=None) -> float:
    """Luminancia media (gris 0..255) del recorte de la cara."""
    try:
        arr = np.asarray(img)
        if arr is None or arr.size == 0:
            return 125.0
        h, w = arr.shape[:2]
        if bbox is not None and len(bbox) == 4:
            x1 = max(0, min(w, int(round(float(bbox[0])))))
            y1 = max(0, min(h, int(round(float(bbox[1])))))
            x2 = max(x1, min(w, int(round(float(bbox[2])))))
            y2 = max(y1, min(h, int(round(float(bbox[3])))))
            if x2 > x1 and y2 > y1:
                arr = arr[y1:y2, x1:x2]
        gray = arr if arr.ndim == 2 else cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        return float(gray.mean())
    except Exception:  # noqa: BLE001
        return 125.0


def extract_photo_features(img, face, *,
                           native_side_px: float | None = None,
                           upscale_factor: float = 1.0,
                           sharpness_norm: float | None = None,
                           visibility: float | None = None,
                           occlusion_ratio: float | None = None,
                           compression: float | None = None,
                           mean_lum: float | None = None) -> PhotoFeatures:
    """Extrae `PhotoFeatures` de una cara sobre su imagen ORIGINAL/nativa.

    `native_side_px` debe ser el lado en el frame nativo (no el de un recorte
    ampliado). Si se omite, se usa el bbox de la cara dividido por
    `upscale_factor` para no premiar interpolación.
    """
    bbox = getattr(face, "bbox", None)
    side = native_side_px
    if side is None:
        try:
            side = max(abs(float(bbox[2]) - float(bbox[0])),
                       abs(float(bbox[3]) - float(bbox[1])))
        except (TypeError, ValueError, IndexError):
            side = 0.0
    if sharpness_norm is None:
        try:
            sharpness_norm = float(face_sharpness_norm(img, face))
        except Exception:  # noqa: BLE001
            sharpness_norm = 0.0
    yaw = pitch = 0.0
    try:
        pose = getattr(face, "pose", None)
        if pose is not None:
            yaw, pitch = float(pose[0]), float(pose[1])
    except (TypeError, ValueError, IndexError):
        yaw = pitch = 0.0
    det = float(getattr(face, "det_score", 0.0) or 0.0)
    lum = (float(mean_lum) if mean_lum is not None
           else face_mean_luminance(img, bbox if bbox is not None else None))
    vis = (float(visibility) if visibility is not None
           else visibility_feature(face, occlusion_ratio=occlusion_ratio))
    comp = (float(compression) if compression is not None
            else compression_artifact_score(img, bbox if bbox is not None else None))
    return PhotoFeatures(
        native_side_px=float(side or 0.0),
        sharpness_norm=float(sharpness_norm or 0.0),
        yaw=float(yaw), pitch=float(pitch), det_score=float(det),
        mean_lum=float(lum), visibility=vis, compression=comp,
        upscale_factor=float(upscale_factor or 1.0))


def score_face_photo(img, face, *, weights: BestPhotoWeights | None = None,
                     **kwargs) -> PhotoScore:
    """Conveniencia: extrae features de `img/face` y devuelve `PhotoScore`."""
    feat = extract_photo_features(img, face, **kwargs)
    return score_photo_features(feat, weights=weights)
