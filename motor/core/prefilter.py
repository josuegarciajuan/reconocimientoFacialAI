"""Prefiltro barato de imagen para recortes de cara (spec 50, Fase 1).

Objetivo: mejorar la señal que entra al detector y al extractor de embedding
(no el resultado de las puertas de calidad, que se siguen midiendo sobre el
recorte nativo). Todo OpenCV clásico, determinista y sin estado global:

- `denoise_light`: suavizado bilateral ligero (reduce el ruido de compresión
  sin borrar bordes).
- `upscale_crop`: reescalado con Lanczos (más definición que INTER_LINEAR)
  precedido del denoise opcional.
- `unsharp_adaptive`: máscara de enfoque suave (opt-in; no se usa por defecto
  en el embedding para no alterar su distribución).
- `clahe_backlit`: ecualización adaptativa del canal L (opt-in para contraluz).
- `estimate_motion_blur`: varianza del Laplaciano como indicador barato.

Nada de este módulo lanza si OpenCV no está: en un host sin cv2 devuelve la
entrada tal cual (los tests sin OpenCV siguen funcionando con un doble).
"""
from __future__ import annotations


def _as_array(img):
    try:
        import numpy as np

        return img if isinstance(img, np.ndarray) else np.asarray(img)
    except ImportError:  # pragma: no cover
        return img


def denoise_light(img, *, h: int = 5, sigma_color: float = 25.0,
                  sigma_space: float = 25.0):
    """Suavizado bilateral ligero. Si OpenCV no está, devuelve `img`."""
    try:
        import cv2

        return cv2.bilateralFilter(_as_array(img), max(3, int(h)),
                                   float(sigma_color), float(sigma_space))
    except Exception:  # noqa: BLE001 — el prefiltro nunca rompe el flujo
        return img


def upscale_crop(crop, factor: float, *, denoise: bool = True,
                 max_side: float = 0.0):
    """Amplía un recorte con Lanczos (y denoise opcional).

    `max_side` > 0 topa el lado mayor resultante (coste acotado): si el
    recorte ya lo supera, el factor se reduce. Devuelve un array contiguo.
    """
    try:
        import cv2
        import numpy as np

        arr = _as_array(crop)
        f = float(factor)
        if not (f > 0.0) or f != f:  # NaN o no positivo
            return arr
        if max_side and max_side > 0:
            lado = max(arr.shape[0], arr.shape[1])
            if lado * f > max_side:
                f = float(max_side) / float(lado)
        if abs(f - 1.0) <= 1e-3:
            return np.ascontiguousarray(arr)
        src = denoise_light(arr) if denoise else arr
        if f < 1.0:
            interp = cv2.INTER_AREA
        else:
            interp = cv2.INTER_LANCZOS4
        out = cv2.resize(src, None, fx=f, fy=f, interpolation=interp)
        return np.ascontiguousarray(out)
    except Exception:  # noqa: BLE001
        return crop


def unsharp_adaptive(img, *, amount: float = 0.4, radius: float = 1.0):
    """Máscara de enfoque suave (opt-in)."""
    try:
        import cv2

        arr = _as_array(img)
        blur = cv2.GaussianBlur(arr, (0, 0), max(0.1, float(radius)))
        return cv2.addWeighted(arr, 1.0 + float(amount), blur,
                               -float(amount), 0)
    except Exception:  # noqa: BLE001
        return img


def clahe_backlit(img, *, clip: float = 2.0, grid: int = 8):
    """CLAHE sobre el canal L (opt-in para contraluz/sombra)."""
    try:
        import cv2

        arr = _as_array(img)
        lab = cv2.cvtColor(arr, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=float(clip),
                                tileGridSize=(int(grid), int(grid)))
        l2 = clahe.apply(l)
        out = cv2.cvtColor(cv2.merge((l2, a, b)), cv2.COLOR_LAB2BGR)
        return out
    except Exception:  # noqa: BLE001
        return img


def estimate_motion_blur(img, *, ref_side: int = 96) -> float:
    """Varianza del Laplaciano del recorte normalizado (indicador barato).

    Mayor = más bordes/detalle. Ya se usa como `face_sharpness_norm`; aquí se
    expone para el diagnóstico del prefiltro.
    """
    try:
        import cv2
        import numpy as np

        arr = _as_array(img)
        gray = arr if arr.ndim == 2 else cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape[:2]
        if h == 0 or w == 0:
            return 0.0
        side = max(1, int(ref_side))
        interp = cv2.INTER_AREA if min(h, w) > side else cv2.INTER_LINEAR
        gray = cv2.resize(gray, (side, side), interpolation=interp)
        return float(np.var(cv2.Laplacian(gray, cv2.CV_64F)))
    except Exception:  # noqa: BLE001
        return 0.0


def average_crops(crops, *, max_side: float = 0.0, kps_list=None):
    """Promedio temporal (mediana) de recortes alineados de la misma pista.

    Spec 50, Fase 1.4. Los recortes pueden tener tamaños ligeramente distintos
    (la cara cambia de tamaño al avanzar): se reescalan al tamaño del primero
    antes de combinar, de modo que el ruido/compresión de los frames se
    cancela sin inventar detalle. Devuelve None si no hay material válido.

    V3/F11B (C7): si se pasa ``kps_list`` (kps propios de cada recorte) se
    alinean por puntos faciales antes de combinar mediante ``rescue_fusion``;
    nunca se promedian recortes desalineados.
    """
    try:
        import cv2
        import numpy as np

        if kps_list is not None:
            from motor.core.rescue_fusion import fuse_material
            mats = []
            raw_crops = list(crops or [])
            for i, c in enumerate(raw_crops):
                if (c is None or getattr(c, "size", 0) <= 0
                        or getattr(c, "ndim", 0) != 3):
                    continue
                k = kps_list[i] if i < len(kps_list) else None
                if k is None:
                    continue
                mats.append((c, k, 0.0))
            if not mats:
                return None
            return fuse_material(mats, max_frames=4, min_frames=2).image

        validos = [c for c in (crops or []) if c is not None
                   and getattr(c, "size", 0) > 0 and getattr(c, "ndim", 0) == 3]
        if len(validos) < 2:
            return validos[0] if validos else None
        ref = validos[0]
        h, w = ref.shape[:2]
        if h < 8 or w < 8:
            return None
        if max_side and max_side > 0 and max(h, w) > max_side:
            return None
        pila = [ref.astype(np.float32)]
        for c in validos[1:]:
            if c.shape[:2] != (h, w):
                c = cv2.resize(c, (w, h), interpolation=cv2.INTER_AREA
                               if c.shape[0] > h else cv2.INTER_LINEAR)
            pila.append(c.astype(np.float32))
        fused = np.median(np.stack(pila, axis=0), axis=0)
        return np.clip(fused, 0, 255).astype(np.uint8)
    except Exception:  # noqa: BLE001
        return None



# ---------------------------------------------------------------------------
# V3/F5: conservación de resolución original — análisis vs original
# ---------------------------------------------------------------------------

import os as _os


def preserve_native_resolution() -> bool:
    """Flag `RF_PRESERVE_NATIVE_RESOLUTION` (off por defecto; ``os.environ`` > `.env`)."""
    raw = _os.environ.get("RF_PRESERVE_NATIVE_RESOLUTION")
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get("RF_PRESERVE_NATIVE_RESOLUTION")
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def prepare_analysis_and_original(frame, *, max_analysis_side: float = 640.0,
                                  analysis_max_side: float | None = None,
                                  exact_analysis_size=None,
                                  frame_ts: float = 0.0,
                                  stream_source: str = "",
                                  frame_id: str = ""):
    """Crea un `NativeResolutionFrame` con original intacto + análisis reducido.

    El límite de 640 px solo se aplica a la imagen de análisis; el original se
    conserva sin redimensionar ni recomprimir. Devuelve el objeto con geometría
    (tamaños, origen de recorte, factores de escala H/V, ts y origen stream).
    """
    from motor.core.stream_buffer import (NativeResolutionFrame,
                                          analysis_image, _tamano_imagen)
    ow, oh = _tamano_imagen(frame)
    if exact_analysis_size:
        analysis = analysis_image(frame, exact_size=tuple(exact_analysis_size))
    else:
        limite = (float(max_analysis_side if analysis_max_side is None
                        else analysis_max_side) or float(max_analysis_side))
        analysis = analysis_image(frame, max_side=limite)
    return NativeResolutionFrame(
        original=frame, original_size=(ow, oh),
        analysis=analysis, analysis_size=_tamano_imagen(analysis),
        frame_ts=float(frame_ts or 0.0), stream_source=str(stream_source or ""),
        frame_id=str(frame_id or ""))


# ---------------------------------------------------------------------------
# V3/F10: flags e integración de restauración adaptativa (F10L)
# ---------------------------------------------------------------------------


def _ae_env_raw(nombre: str):
    raw = _os.environ.get(nombre)
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    return raw


def _ae_env_bool(nombre: str, defecto: bool) -> bool:
    raw = _ae_env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _ae_env_int(nombre: str, defecto: int) -> int:
    raw = _ae_env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return int(defecto)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(defecto)


def _ae_env_float(nombre: str, defecto: float) -> float:
    raw = _ae_env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return float(defecto)
    try:
        v = float(raw)
        return v if v == v and abs(v) != float("inf") else float(defecto)
    except (TypeError, ValueError):
        return float(defecto)


def adaptive_enhancement_enabled() -> bool:
    """Flag maestro F10 (`RF_AE_ENABLED` o alias `RF_AE`), OFF por defecto."""
    raw1 = _ae_env_raw("RF_AE_ENABLED")
    raw2 = _ae_env_raw("RF_AE")
    return (_ae_env_bool("RF_AE_ENABLED", False)
            or _ae_env_bool("RF_AE", False)
            or (raw1 is not None and str(raw1).strip() != ""
                and str(raw1).strip().lower() in ("1", "true", "yes", "on", "si", "sí"))
            or (raw2 is not None and str(raw2).strip() != ""
                and str(raw2).strip().lower() in ("1", "true", "yes", "on", "si", "sí")))


def adaptive_enhancement_shadow() -> bool:
    """Modo sombra seguro por defecto (`RF_AE_SHADOW=1`): evalúa/registra sin aplicar."""
    return _ae_env_bool("RF_AE_SHADOW", True)


def adaptive_enhancement_apply() -> bool:
    """True solo si F10 está activado y NO en modo sombra."""
    return bool(adaptive_enhancement_enabled()
                and not adaptive_enhancement_shadow())


def adaptive_enhancement_config():
    """`AdaptiveEnhancementConfig` construida desde `.env`/entorno (F10L)."""
    from motor.core.adaptive_enhancement import AdaptiveEnhancementConfig
    max_var = _ae_env_int("RF_AE_MAX_VARIANTS", 2)
    max_var = max(0, min(2, max_var))
    return AdaptiveEnhancementConfig(
        enabled=True,
        gamma_enabled=_ae_env_bool("RF_AE_GAMMA", True),
        clahe_enabled=_ae_env_bool("RF_AE_CLAHE", True),
        denoise_enabled=_ae_env_bool("RF_AE_DENOISE", True),
        sharpen_enabled=_ae_env_bool("RF_AE_SHARPEN", True),
        lanczos_enabled=_ae_env_bool("RF_AE_LANCZOS", True),
        temporal_fusion_enabled=_ae_env_bool("RF_AE_TEMPORAL_FUSION", False),
        max_variants=max_var,
        identity_min_cos=max(0.0, min(1.0, _ae_env_float(
            "RF_AE_IDENTITY_MIN_COS", 0.90))),
        score_min_improvement=max(0.0, _ae_env_float(
            "RF_AE_SCORE_MIN_IMPROVEMENT", 0.02)),
    )
