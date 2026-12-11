"""Métricas de calidad: enfoque (Laplaciano) y pose."""
from __future__ import annotations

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
