"""Métricas de diagnóstico para restauración adaptativa (F10, librería aislada).

Módulo **puro y determinista**: no lee configuración global, no abre ficheros,
no usa modelos ni red y no tiene estado. Entrada: un recorte facial ``numpy``
en BGR (o gris). Salida: ``EnhancementDiagnostics`` con las medidas que la capa
`motor.core.adaptive_enhancement` usa para decidir si merece la pena tratar la
imagen (y con qué), y para no procesar imágenes que ya son suficientes.

Medidas:
- **Luminosidad**: media, percentiles p05/p50/p95 y desviación (contraste).
- **Saturación**: proporción de píxeles quemados (>= 250) y negros (<= 5).
- **Nitidez**: varianza del Laplaciano nativa y normalizada a 96 px (comparable
  entre tamaños, mismo criterio que ``quality.face_sharpness_norm``).
- **Ruido**: estimador de Immerkær (1996) sobre el Laplaciano 3x3.
- **Resolución nativa**: ancho, alto y lado mayor.
- **Compresión**: artefactos de bloque 8x8 (1 = limpio, 0 = muy comprimido).
- **Detalle**: energía media de gradiente (Sobel) comparable tras normalizar.
- **Orientación**: yaw/pitch si el llamador los aporta y etiqueta gruesa.

Nada de este módulo lanza si OpenCV no estuviera disponible para una imagen
concreta: se devuelven ceros conservadores salvo entrada inválida (None o
imagen vacía), que sí es ``ValueError``.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import cv2
import numpy as np

# Mismo lado de referencia que `motor.core.quality.SHARPNESS_REF_SIDE`: la
# nitidez normalizada es comparable entre recortes de distinto tamaño.
SHARPNESS_REF_SIDE = 96

# Umbrales de saturación de píxel (8 bits).
SAT_BRIGHT = 250
SAT_DARK = 5

# Orientación gruesa (mismos márgenes que `quality.is_frontal` por defecto).
YAW_FRONTAL_DEG = 35.0
PITCH_FRONTAL_DEG = 25.0


@dataclass(frozen=True)
class EnhancementDiagnostics:
    """Medidas de un recorte facial (solo datos; no decide tratamientos)."""

    width: int
    height: int
    side: int                    # lado mayor en píxeles (resolución nativa)
    lum_mean: float              # luminancia media 0..255
    lum_p05: float
    lum_p50: float
    lum_p95: float
    lum_std: float               # contraste (desviación de la luminancia)
    lum_range: float             # p95 - p05
    saturated_bright_ratio: float  # proporción de píxeles >= SAT_BRIGHT
    saturated_dark_ratio: float    # proporción de píxeles <= SAT_DARK
    saturated_ratio: float         # suma de ambos
    laplacian_var: float         # nitidez nativa (varianza del Laplaciano)
    sharpness_norm: float        # nitidez normalizada a SHARPNESS_REF_SIDE
    noise_sigma: float           # ruido estimado (Immerkær)
    compression_score: float     # 1=sin bloques, 0=artefactos muy marcados
    detail_energy: float         # energía media de gradiente (Sobel)
    yaw: float | None            # grados si se aportó; si no, None
    pitch: float | None
    orientation: str             # "frontal" | "perfil" | "desconocida"

    def as_dict(self) -> dict:
        """Representación plana con redondeo estable (para informes/tests)."""
        d = asdict(self)
        for k, v in list(d.items()):
            if isinstance(v, float):
                d[k] = round(v, 4)
        return d


def _as_bgr_u8(image) -> np.ndarray:
    """Normaliza la entrada a BGR uint8 contiguo (acepta gris/BGRA)."""
    if image is None:
        raise ValueError("imagen None")
    arr = image if isinstance(image, np.ndarray) else np.asarray(image)
    if arr.size == 0 or arr.ndim not in (2, 3):
        raise ValueError("imagen vacía o con dimensiones inválidas")
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    elif arr.shape[2] == 4:
        arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
    elif arr.shape[2] == 1:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    return np.ascontiguousarray(arr)


def _orientation(yaw: float | None, pitch: float | None) -> str:
    if yaw is None or pitch is None:
        return "desconocida"
    return ("frontal"
            if abs(float(yaw)) <= YAW_FRONTAL_DEG
            and abs(float(pitch)) <= PITCH_FRONTAL_DEG
            else "perfil")


def _noise_sigma(gray: np.ndarray) -> float:
    """Estimador rápido de ruido de Immerkær (1996).

    Convoluciona con la máscara 3x3 ``[[1,-2,1],[-2,4,-2],[1,-2,1]]`` y escala
    el valor absoluto medio por ``sqrt(pi/2)``. Determinista y ~0,1 ms en un
    recorte de cara. Si la imagen es demasiado pequeña devuelve 0.0.
    """
    h, w = gray.shape[:2]
    if h < 3 or w < 3:
        return 0.0
    m = np.array([[1, -2, 1], [-2, 4, -2], [1, -2, 1]], dtype=np.float32)
    conv = cv2.filter2D(gray.astype(np.float32), -1, m)
    interior = conv[1:-1, 1:-1]
    denom = 6.0 * float((w - 2) * (h - 2))
    if denom <= 0.0:
        return 0.0
    return float(np.sqrt(np.pi / 2.0) * float(np.sum(np.abs(interior))) / denom)


def _sharpness_norm(gray: np.ndarray, ref_side: int = SHARPNESS_REF_SIDE) -> float:
    side = max(1, int(ref_side))
    if gray.shape[0] != side or gray.shape[1] != side:
        interp = cv2.INTER_AREA if min(gray.shape[:2]) > side else cv2.INTER_LINEAR
        gray = cv2.resize(gray, (side, side), interpolation=interp)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _compression_score(gray: np.ndarray) -> float:
    """1 = sin bloques 8x8; 0 = artefactos de compresión muy marcados."""
    try:
        g = gray.astype(np.float32)
        if g.shape[0] < 8 or g.shape[1] < 8:
            return 1.0
        dh = np.abs(np.diff(g, axis=1))
        dv = np.abs(np.diff(g, axis=0))
        ratios = []
        if dh.shape[1] >= 8:
            b = dh[:, 7::8]
            inter = np.delete(dh, np.s_[7::8], axis=1) if dh.shape[1] > 1 else dh
            bi = float(b.mean()) if b.size else 0.0
            ii = float(inter.mean()) if inter.size else 0.0
            if ii > 1e-6:
                ratios.append(bi / ii)
            elif bi > 1e-6:
                ratios.append(10.0)
        if dv.shape[0] >= 8:
            b = dv[7::8, :]
            inter = np.delete(dv, np.s_[7::8], axis=0) if dv.shape[0] > 1 else dv
            bi = float(b.mean()) if b.size else 0.0
            ii = float(inter.mean()) if inter.size else 0.0
            if ii > 1e-6:
                ratios.append(bi / ii)
            elif bi > 1e-6:
                ratios.append(10.0)
        if not ratios:
            return 1.0
        ratio = max(ratios)
        return float(max(0.0, min(1.0, 1.0 - max(0.0, ratio - 1.0) / 2.0)))
    except Exception:  # noqa: BLE001
        return 1.0


def _detail_energy(gray: np.ndarray,
                   ref_side: int = SHARPNESS_REF_SIDE) -> float:
    side = max(1, int(ref_side))
    if gray.shape[0] != side or gray.shape[1] != side:
        interp = cv2.INTER_AREA if min(gray.shape[:2]) > side else cv2.INTER_LINEAR
        gray = cv2.resize(gray, (side, side), interpolation=interp)
    gx = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3)
    return float(np.mean(np.hypot(gx, gy)))


def measure(image, *, yaw: float | None = None,
            pitch: float | None = None) -> EnhancementDiagnostics:
    """Mide un recorte facial BGR (o gris) sin modificar la imagen.

    ``yaw``/``pitch`` son opcionales: si se aportan se guardan en el resultado y
    se calcula la orientación gruesa; si faltan, ``orientation="desconocida"``.
    """
    bgr = _as_bgr_u8(image)
    h, w = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    lum = gray.astype(np.float32)
    p05, p50, p95 = (float(v) for v in np.percentile(lum, [5, 50, 95]))
    total = float(lum.size) or 1.0
    bright = float(np.count_nonzero(gray >= SAT_BRIGHT))
    dark = float(np.count_nonzero(gray <= SAT_DARK))
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return EnhancementDiagnostics(
        width=int(w),
        height=int(h),
        side=int(max(h, w)),
        lum_mean=float(np.mean(lum)),
        lum_p05=p05,
        lum_p50=p50,
        lum_p95=p95,
        lum_std=float(np.std(lum)),
        lum_range=float(p95 - p05),
        saturated_bright_ratio=bright / total,
        saturated_dark_ratio=dark / total,
        saturated_ratio=(bright + dark) / total,
        laplacian_var=lap_var,
        sharpness_norm=_sharpness_norm(gray),
        noise_sigma=_noise_sigma(gray),
        compression_score=_compression_score(gray),
        detail_energy=_detail_energy(gray),
        yaw=None if yaw is None else float(yaw),
        pitch=None if pitch is None else float(pitch),
        orientation=_orientation(yaw, pitch),
    )
