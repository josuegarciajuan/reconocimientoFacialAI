"""Evidencia combinada reutilizable (pool en caliente + barrido de consolidación).

Una cara sola (en banda débil) NO es identidad. La regla conservadora del
proyecto es que un par solo se considera "la misma persona" si suma >= 2
señales INDEPENDIENTES y al menos una de ellas es la cara (ancla por defecto).
Este módulo concentra:

- los umbrales por señal (`RF_COMBINED_*`), antes duplicados en
  `consolidar_nacidos._combined_pair_signals`;
- el cómputo de señales para un par de OBSERVACIONES en memoria (sin galería):
  es lo que necesita el pool de pendientes del servicio de identidad, donde el
  candidato todavía no es una ficha de `face_enc_v2`;
- la guarda espacial NO topológica: "dos cuerpos a la vez en la MISMA cámara"
  (mismo fotograma o instante de captura + cajas en posiciones distintas).

Nada de topología entre cámaras: la cámara solo se usa para afirmar que dos
cajas no pueden ser el mismo cuerpo cuando aparecen simultáneamente en el mismo
fotograma.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

FACE = "face"
SIL = "sil"
TORSO = "torso"
RUNNERUP = "runnerup"

# Señales que reconoce `qualify_signals`, con el umbral de config asociado.
_THRESHOLDS = {
    FACE: "combined_face_band_min",
    SIL: "combined_sil_min",
    TORSO: "combined_torso_min",
}


def _cfg_float(cfg: Any, name: str, default: float) -> float:
    try:
        return float(getattr(cfg, name, default))
    except (TypeError, ValueError):
        return float(default)


def _cfg_int(cfg: Any, name: str, default: int) -> int:
    try:
        return int(getattr(cfg, name, default))
    except (TypeError, ValueError):
        return int(default)


def _unit(value) -> np.ndarray:
    v = np.asarray(value, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-12 else v


def _obs_list(value) -> list:
    """Normaliza a lista: acepta una observación, un embedding o una lista."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def centroid(observations) -> np.ndarray | None:
    """Centroide L2-normalizado de una lista de observaciones/embeddings."""
    vecs = []
    for o in _obs_list(observations):
        emb = getattr(o, "embedding", o)
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        if v.size:
            vecs.append(v)
    if not vecs:
        return None
    c = np.stack(vecs).mean(axis=0)
    n = float(np.linalg.norm(c))
    return c / n if n > 1e-12 else None


def face_cosine(a, b) -> float:
    """Coseno entre dos observaciones (usa su embedding) o dos vectores."""
    ca = centroid(a)
    cb = centroid(b)
    if ca is None or cb is None or ca.size != cb.size:
        return 0.0
    return float(np.clip(np.dot(ca, cb), -1.0, 1.0))


def qualify_signals(raw: dict, cfg: Any, *,
                    min_signals: int | None = None,
                    require_face: bool | None = None) -> dict:
    """Filtra señales crudas por umbral y aplica ancla de cara / mínimo.

    `raw` = {nombre: valor_crudo}; los nombres desconocidos se ignoran. El
    resultado solo contiene las señales que SUPERAN su umbral (redondeadas a 4
    decimales, igual que el barrido). Si `require_face` (config
    `combined_require_face`, por defecto True) y no hay señal de cara, el par
    no es candidato. Con `min_signals` se exige además ese número de señales
    independientes (el barrido lo comprueba por su cuenta, así que allí se
    pasa None).
    """
    accepted: dict[str, float] = {}
    for name, value in (raw or {}).items():
        if value is None:
            continue
        th_name = _THRESHOLDS.get(name)
        if th_name is None:
            continue
        try:
            value_f = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value_f):
            continue
        if value_f >= _cfg_float(cfg, th_name, 0.0):
            accepted[name] = round(value_f, 4)
    need_face = (bool(getattr(cfg, "combined_require_face", True))
                 if require_face is None else bool(require_face))
    if need_face and FACE not in accepted:
        return {}
    if min_signals is not None and len(accepted) < max(1, int(min_signals)):
        return {}
    return accepted


# -- señales por observación ------------------------------------------------

def _torso_values(observations, limit: int = 4):
    out = []
    for o in _obs_list(observations)[-max(1, limit):]:
        desc = getattr(o, "torso", None)
        if desc is None:
            continue
        arr = np.asarray(desc, dtype=np.float32).ravel()
        if arr.size >= 96 and float(np.abs(arr).sum()) > 0.0:
            out.append(arr)
    return out


def _sil_values(observations, limit: int = 4):
    out = []
    for o in _obs_list(observations)[-max(1, limit):]:
        desc = getattr(o, "sil", None)
        if desc is None:
            continue
        arr = np.asarray(desc, dtype=np.float32).ravel()
        if arr.size:
            out.append(arr)
    return out


def _best_sil(a, b) -> float | None:
    from motor.core.zones import silhouette_sim  # noqa: E402 — numpy ya cargado

    sa, sb = _sil_values(a), _sil_values(b)
    if not sa or not sb:
        return None
    best = 0.0
    for x in sa:
        for y in sb:
            best = max(best, float(silhouette_sim(x, y)))
    return best


def _best_torso(a, b) -> float | None:
    from motor.core.appearance import _hist_intersection  # noqa: E402

    ta, tb = _torso_values(a), _torso_values(b)
    if not ta or not tb:
        return None
    best = 0.0
    for x in ta:
        for y in tb:
            best = max(best, float(_hist_intersection(x[:96], y[:96])))
    return best


def observation_signals(a, b, cfg: Any, *, include_appearance: bool = True) -> dict:
    """Señales crudas (sin filtrar) entre dos grupos/listas de observaciones.

    La cara siempre se calcula; silueta y torso solo si las observaciones los
    llevan (el worker los adjunta en el camino caliente cuando el pool tiene
    pendientes). Las señales ausentes se omiten del dict.
    """
    raw: dict[str, float | None] = {FACE: face_cosine(a, b)}
    if include_appearance:
        # La silueta es degenerada en producción (todos los pares distintos
        # >= 0,975): queda desactivada salvo `combined_use_sil` explícito.
        if bool(getattr(cfg, "combined_use_sil", False)):
            raw[SIL] = _best_sil(a, b)
        raw[TORSO] = _best_torso(a, b)
    return raw


def pair_evidence(a, b, cfg: Any, *,
                  min_signals: int | None = None) -> dict:
    """Evidencia combinada aceptada para el par de observaciones, o {}.

    `min_signals=None` usa `combined_min_signals` de la config (barrido); el
    pool en caliente pasa `pending_pool_min_signals`.
    """
    if min_signals is None:
        min_signals = _cfg_int(cfg, "combined_min_signals", 2)
    return qualify_signals(observation_signals(a, b, cfg), cfg,
                           min_signals=min_signals)


# -- guarda espacial: dos cuerpos a la vez en la MISMA cámara ---------------

def _valid_box(box) -> bool:
    try:
        return box is not None and len(box) >= 4
    except TypeError:
        return False


def _same_frame(a, b) -> bool:
    """¿Mismo fotograma? `key` = "event_id:frame_idx:idx" (stream)."""
    ka = str(getattr(a, "key", "") or "")
    kb = str(getattr(b, "key", "") or "")
    if not ka or not kb:
        return False
    pa, pb = ka.split(":"), kb.split(":")
    if len(pa) < 2 or len(pb) < 2:
        return False
    if pa[0] != pb[0]:
        return False
    return pa[1] == pb[1]


def same_frame_distinct_bodies(a, b, cfg: Any = None) -> bool:
    """True si `a` y `b` son DOS cuerpos a la vez en la MISMA cámara.

    No usa topología entre cámaras: exige misma `camera_id`, simultaneidad
    (mismo event_id+frame_idx en la `key`, o capturas a <= `pending_pool_same_
    frame_dt_s` segundos) y cajas claramente separadas (distancia relativa y
    IoU, los mismos umbrales que `continuity`). Si falta la caja o la
    geometría no es concluyente devuelve False: NO se bloquea sin prueba.
    Es un bloqueo duro: ninguna evidencia de apariencia lo levanta.
    """
    cam_a = str(getattr(a, "camera_id", "") or "")
    cam_b = str(getattr(b, "camera_id", "") or "")
    if not cam_a or cam_a != cam_b:
        return False
    box_a = getattr(a, "bbox", None)
    box_b = getattr(b, "bbox", None)
    if not (_valid_box(box_a) and _valid_box(box_b)):
        return False
    if not _same_frame(a, b):
        try:
            dt = abs(float(getattr(a, "ts", 0.0) or 0.0)
                     - float(getattr(b, "ts", 0.0) or 0.0))
        except (TypeError, ValueError):
            return False
        tol = _cfg_float(cfg, "pending_pool_same_frame_dt_s", 0.05)
        if dt > max(0.0, tol):
            return False
    from motor.core.continuity import bbox_geometry  # noqa: E402

    dist, iou, side = bbox_geometry(box_a, box_b)
    if side <= 0.0:
        side = max(float(getattr(a, "face_side", 0.0) or 0.0),
                   float(getattr(b, "face_side", 0.0) or 0.0))
    if side <= 0.0 or not math.isfinite(dist):
        return False
    max_dist = _cfg_float(cfg, "continuity_max_dist_side", 0.5)
    min_iou = _cfg_float(cfg, "continuity_min_iou", 0.30)
    return bool(dist > max_dist * side and iou < min_iou)


def any_same_frame_conflict(a, others, cfg: Any = None) -> bool:
    """¿`a` coexiste en el mismo fotograma con alguna observación de `others`?"""
    return any(same_frame_distinct_bodies(a, b, cfg) for b in others or [])
