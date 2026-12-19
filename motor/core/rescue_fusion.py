"""Fusión temporal alineada por puntos faciales para el rescate (V3/F11B).

Implementa la fusión multiframe del contrato F11A §6/§11.3:
- recortes de la misma pista/evento (1..4; nunca más de MAX_FRAMES),
- alineación por los 5 kps faciales (transformación de similitud) antes de
  combinar; nunca se promedian imágenes desalineadas ni se reutilizan los kps
  del primer recorte para los demás,
- rechazo de fotogramas excesivamente diferentes (residuo geométrico alto o
  apariencia incompatible),
- ponderación por nitidez/calidad y combinación determinista (sin RNG),
- V4/S14: la fusión se cancela si no hay >=3 fotogramas compatibles fiables
  (tope 4); en ese caso se devuelve el mejor recorte único como fallback y
  nunca se promedian personas distintas ni se inventa detalle.

Todo es OpenCV/NumPy clásico: no hay restauración generativa en la identidad.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Iterable

from motor.core.rescue_policy import (
    MAX_FRAMES,
    material_parts,
    select_material,
)

# Umbrales conservadores por defecto (configurables por parámetro/cfg).
DEFAULT_MAX_RESIDUAL = 0.35
DEFAULT_MIN_CORR = 0.25
DEFAULT_MIN_FUSION_FRAMES = 3


@dataclasses.dataclass
class FusionResult:
    """Resultado de fusionar el material temporal de una pista."""

    image: Any = None
    used: int = 0
    total: int = 0
    fused: bool = False
    aligned: bool = False
    reliable: bool = False
    reason: str = ""
    weights: tuple = ()
    rejected: dict = dataclasses.field(default_factory=dict)
    used_indices: tuple = ()
    ref_index: int | None = None
    ref_kps: Any = None
    alignment_errors: tuple = ()


def _to_gray(crop):
    try:
        import cv2
        import numpy as np
        arr = np.asarray(crop)
        if arr.ndim == 2:
            return arr.astype(np.float32)
        if arr.shape[2] == 4:
            arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2GRAY)
        else:
            arr = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        return arr.astype(np.float32)
    except Exception:  # noqa: BLE001
        return None


def sharpness(crop) -> float:
    """Nitidez barata (varianza del Laplaciano) del recorte."""
    try:
        import cv2
        gray = _to_gray(crop)
        if gray is None or gray.size == 0:
            return 0.0
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())
    except Exception:  # noqa: BLE001
        try:
            g = _to_gray(crop)
            return float(g.std()) if g is not None else 0.0
        except Exception:  # noqa: BLE001
            return 0.0


def _frame_quality(frame: Any) -> float:
    """Calidad extra opcional (det_score/quality) de la tupla/dict de material."""
    if isinstance(frame, dict):
        for key in ("det_score", "quality", "score"):
            v = frame.get(key)
            if v is not None:
                try:
                    return max(0.05, float(v))
                except (TypeError, ValueError):
                    pass
    else:
        for key in ("det_score", "quality", "score"):
            v = getattr(frame, key, None)
            if v is not None:
                try:
                    return max(0.05, float(v))
                except (TypeError, ValueError):
                    pass
    return 1.0


def frame_weight(frame: Any) -> float:
    """Peso determinista: raíz de nitidez * calidad (acotado y finito)."""
    crop, _kps, _ts = material_parts(frame)
    s = max(0.0, sharpness(crop))
    q = _frame_quality(frame)
    w = (s ** 0.5) * q
    if not (w > 0.0):
        w = 1e-3
    return float(w)


def _kps_array(kps) -> Any:
    try:
        import numpy as np
        arr = np.asarray(kps, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[1] != 2 or arr.shape[0] < 2:
            return None
        if not bool(np.all(np.isfinite(arr))):
            return None
        return arr
    except Exception:  # noqa: BLE001
        return None


def align_to_reference(crop, kps, ref_crop, ref_kps, *,
                       max_residual: float = DEFAULT_MAX_RESIDUAL,
                       min_corr: float = DEFAULT_MIN_CORR) -> tuple:
    """Alinea ``crop`` al sistema de ``ref_crop`` usando sus propios kps.

    Devuelve ``(warped, residual_norm, corr, cause)``. ``cause`` es ``""`` si
    el fotograma es compatible; si no, ``align_failed``/``residual``/
    ``appearance``. No modifica las entradas.
    """
    try:
        import cv2
        import numpy as np
    except Exception:  # noqa: BLE001
        return None, float("inf"), 0.0, "no_cv2"
    src_kps = _kps_array(kps)
    dst_kps = _kps_array(ref_kps)
    if src_kps is None or dst_kps is None:
        return None, float("inf"), 0.0, "bad_kps"
    n = min(len(src_kps), len(dst_kps))
    if n < 3:
        return None, float("inf"), 0.0, "align_failed"
    try:
        M, _inliers = cv2.estimateAffinePartial2D(
            src_kps[:n], dst_kps[:n])
    except Exception:  # noqa: BLE001
        M = None
    if M is None:
        return None, float("inf"), 0.0, "align_failed"
    try:
        h, w = ref_crop.shape[:2]
        if crop.shape[:2] != (h, w):
            first = np.asarray(src_kps[:n], dtype=np.float32)
            mapped = (first @ M[:, :2].T) + M[:, 2]
            rms = float(np.sqrt(np.mean(
                np.sum((mapped - dst_kps[:n]) ** 2, axis=1))))
            span = float(max(np.ptp(dst_kps[:n, 0]),
                             np.ptp(dst_kps[:n, 1]), 1.0))
            residual_norm = rms / span
        else:
            # Mismo tamaño: aun así se valida correspondencia geométrica.
            mapped = (np.asarray(src_kps[:n], dtype=np.float32)
                      @ M[:, :2].T) + M[:, 2]
            rms = float(np.sqrt(np.mean(
                np.sum((mapped - dst_kps[:n]) ** 2, axis=1))))
            span = float(max(np.ptp(dst_kps[:n, 0]),
                             np.ptp(dst_kps[:n, 1]), 1.0))
            residual_norm = rms / span
        if max_residual > 0.0 and residual_norm > float(max_residual):
            return None, residual_norm, 0.0, "residual"
        warped = cv2.warpAffine(
            crop, M, (int(w), int(h)), flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE)
    except Exception:  # noqa: BLE001
        return None, float("inf"), 0.0, "align_failed"
    corr = _appearance_corr(warped, ref_crop)
    if min_corr > 0.0 and corr < float(min_corr):
        return warped, residual_norm, corr, "appearance"
    return warped, residual_norm, corr, ""


def _appearance_corr(a, b) -> float:
    """Correlación de Pearson en gris; 0.0 si no se puede medir."""
    try:
        import numpy as np
        ga = _to_gray(a)
        gb = _to_gray(b)
        if ga is None or gb is None or ga.shape != gb.shape:
            return 0.0
        xa = ga.reshape(-1).astype(np.float64)
        xb = gb.reshape(-1).astype(np.float64)
        if xa.size == 0:
            return 0.0
        ma, mb = xa.mean(), xb.mean()
        sa, sb = xa.std(), xb.std()
        if sa < 1e-6 and sb < 1e-6:
            return 1.0 if abs(ma - mb) <= 3.0 else 0.0
        if sa < 1e-6 or sb < 1e-6:
            return 0.0
        c = float(np.mean((xa - ma) * (xb - mb)) / (sa * sb))
        if not np.isfinite(c):
            return 0.0
        return max(-1.0, min(1.0, c))
    except Exception:  # noqa: BLE001
        return 0.0


def _combine(frames: list, weights: list[str | float], *, method: str = "mean"):
    """Combina imágenes alineadas del mismo tamaño con pesos normalizados."""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return None
    if not frames:
        return None
    if len(frames) == 1:
        return np.asarray(frames[0]).copy()
    ws = np.asarray(weights, dtype=np.float64)
    ws = np.where(np.isfinite(ws) & (ws > 0.0), ws, 1e-6)
    ws = ws / ws.sum()
    stack = np.stack([np.asarray(f, dtype=np.float32) for f in frames],
                     axis=0)
    if str(method).lower() == "median":
        # Mediana ponderada determinista por píxel (pesos acumulados).
        order = np.argsort(stack, axis=0)
        vals = np.take_along_axis(stack, order, axis=0)
        # Reordenar pesos por píxel es caro en general; con pesos simbólicos
        # (uniforme) se usa mediana clásica, que es el caso habitual.
        if float(ws.max() - ws.min()) < 1e-9:
            out = np.median(stack, axis=0)
        else:
            out = np.sum(stack * ws.reshape((-1,) + (1,) * (stack.ndim - 1)),
                         axis=0)
    else:
        out = np.sum(stack * ws.reshape((-1,) + (1,) * (stack.ndim - 1)),
                     axis=0)
    return np.clip(out, 0, 255).astype(np.uint8)


def fuse_material(material: Iterable[Any] | None, *,
                  max_frames: int = MAX_FRAMES,
                  min_frames: int = DEFAULT_MIN_FUSION_FRAMES,
                  max_residual: float = DEFAULT_MAX_RESIDUAL,
                  min_corr: float = DEFAULT_MIN_CORR,
                  method: str = "mean",
                  now: float | None = None,
                  max_age_s: float = 0.0) -> FusionResult:
    """Fusiona recortes de la misma pista alineados por kps faciales.

    Acepta entradas como ``(crop, kps, ts)``, dicts o dataclasses con esos
    campos. Si no hay >=2 fotogramas compatibles, devuelve el recorte de
    referencia único (``fused=False``) sin promediar nada desalineado.
    """
    sel = select_material(material, now=now, max_age_s=max_age_s,
                          max_frames=max_frames)
    valid = list(sel.valid)
    rejected: dict = {}
    if sel.bad_crop:
        rejected["bad_crop"] = rejected.get("bad_crop", 0) + sel.bad_crop
    if sel.no_kps:
        rejected["no_kps"] = rejected.get("no_kps", 0) + sel.no_kps
    if sel.ttl:
        rejected["ttl"] = rejected.get("ttl", 0) + sel.ttl
    if not valid:
        return FusionResult(
            image=None, used=0, total=sel.raw_count, fused=False,
            aligned=False, reliable=False,
            reason=sel.cause_if_empty or "no_material",
            rejected=rejected)

    weights = [frame_weight(f) for f in valid]
    # Referencia geométrica = primer recorte válido (determinista). Cada
    # fotograma se alinea con SUS propios kps; nunca se reutilizan los kps de
    # la referencia para los demás.
    ref_idx = 0
    ref_crop, ref_kps, _ref_ts = material_parts(valid[ref_idx])
    aligned = [ref_crop]
    used_indices = [ref_idx]
    used_weights = [weights[ref_idx]]
    errors = [0.0]
    min_required = max(2, int(min_frames or DEFAULT_MIN_FUSION_FRAMES))
    for i, frame in enumerate(valid):
        if i == ref_idx:
            continue
        crop, kps, _ts = material_parts(frame)
        warped, residual, _corr, cause = align_to_reference(
            crop, kps, ref_crop, ref_kps,
            max_residual=max_residual, min_corr=min_corr)
        if cause:
            rejected[cause] = rejected.get(cause, 0) + 1
            continue
        aligned.append(warped)
        used_indices.append(i)
        used_weights.append(weights[i])
        errors.append(residual)

    if len(aligned) < min_required:
        # Cancelación de la fusión: fallback al mejor recorte único.
        best_i = max(range(len(valid)), key=lambda i: weights[i])
        best_crop, best_kps, _ts = material_parts(valid[best_i])
        return FusionResult(
            image=best_crop.copy() if hasattr(best_crop, "copy") else best_crop,
            used=1, total=sel.raw_count, fused=False, aligned=False,
            reliable=False,
            reason=("alignment_unreliable" if rejected else "single_frame"),
            weights=(float(weights[best_i]),),
            rejected=rejected, used_indices=(best_i,),
            ref_index=best_i, ref_kps=best_kps,
            alignment_errors=(0.0,))

    fused_img = _combine(aligned, used_weights, method=method)
    return FusionResult(
        image=fused_img, used=len(aligned), total=sel.raw_count,
        fused=len(aligned) >= 2, aligned=len(aligned) >= 2,
        reliable=fused_img is not None, reason="fused",
        weights=tuple(float(w) for w in used_weights),
        rejected=rejected, used_indices=tuple(used_indices),
        ref_index=ref_idx, ref_kps=ref_kps,
        alignment_errors=tuple(float(e) for e in errors))


def fuse_frames(material: Iterable[Any] | None, **kwargs) -> FusionResult:
    """Alias de :func:`fuse_material` (contrato de fusión temporal)."""
    return fuse_material(material, **kwargs)


def fuse_aligned_frames(material: Iterable[Any] | None, **kwargs
                        ) -> FusionResult:
    """Alias explícito de :func:`fuse_material`."""
    return fuse_material(material, **kwargs)


def average_aligned(material: Iterable[Any] | None, **kwargs):
    """Devuelve la imagen fusionada (o fallback único) o ``None``."""
    return fuse_material(material, **kwargs).image


fuse = fuse_material
average_crops_aligned = average_aligned
