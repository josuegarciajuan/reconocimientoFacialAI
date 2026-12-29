"""Selección pura y determinista de originales diversos para recuperación.

Este módulo implementa la política de recursos del punto 3 del plan
(«varios originales por persona/pista»). No decide identidad, no abre ficheros,
no consulta galerías y **no lee ningún score de parecido a una identidad**:
selecciona hasta ``K`` originales distintos de la misma pista/paso usando solo
señales de estabilidad/calidad propias del original, tiempo, pose y espacio.

Invariantes que garantiza:

- **Distintos de verdad**: un mismo ``original_id`` o un mismo hash de
  contenido no cuenta dos veces (una recompresión no es una observación nueva).
- **Asociación verificable**: los candidatos con asociación ambigua se excluyen
  (no forman parte de consenso ni de selección).
- **Mejor preservado**: el original mejor rankeado se elige primero y solo se
  descarta si es imposible meterlo en los límites de bytes.
- **Diversidad temporal/pose**: los siguientes miembros deben separarse del
  conjunto ya elegido en tiempo o pose; no se llenan los ``K`` huecos con
  fotogramas casi idénticos.
- **Orden estable**: todo empate se rompe por campos canónicos, nunca por el
  orden de llegada del llamador.
- **Resultado explicable**: cada candidato termina con un motivo exacto en
  ``selected`` o ``rejected``.

Los límites de bytes y los umbrales de diversidad son parámetros de política
de recursos; no son umbrales faciales y no alteran el pipeline de identidad.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

SELECTION_VERSION = "recovery_selection/v1"

DEFAULT_MAX_K = 4
# Presupuesto inicial de recursos (bytes), acotado a propósito. Configurable.
DEFAULT_MAX_TOTAL_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_ITEM_BYTES = 2 * 1024 * 1024
# Separación mínima para considerar dos originales «diversos».
DEFAULT_MIN_TIME_DELTA_S = 0.5
DEFAULT_MIN_POSE_DELTA_DEG = 15.0
DEFAULT_DIVERSITY_WEIGHT = 0.15

# Motivos estables (contrato observable por tests/telemetría).
R_SELECTED_BEST = "seleccionado_mejor"
R_SELECTED_DIVERSE = "seleccionado_diverso"
R_SELECTED_FILL = "seleccionado_relleno_sin_diversidad"
R_DUP_ID = "duplicado_original_id"
R_DUP_HASH = "duplicado_hash"
R_AMBIGUOUS = "asociacion_ambigua"
R_NO_IDENTITY = "sin_identidad_original"
R_ITEM_BYTES = "excede_bytes_por_original"
R_TOTAL_BYTES = "presupuesto_bytes_agotado"
R_NO_DIVERSITY = "sin_diversidad_suficiente"
R_K_LIMIT = "limite_k"


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """Lee un campo de un mapping o de un objeto, sin lanzar por ausencia."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj.get(name)
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _finite(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _norm_hash(value: Any) -> str:
    raw = _text(value).lower()
    return raw


@dataclass(frozen=True)
class CandidateDecision:
    """Motivo y traza de un candidato (seleccionado o rechazado)."""

    original_id: str
    selected: bool
    reason: str
    quality_score: float = 0.0
    stability_score: float = 0.0
    face_px: float = 0.0
    ts: float | None = None
    byte_size: int = 0
    content_hash: str = ""
    selection_order: int | None = None
    min_time_delta_s: float | None = None
    min_pose_delta_deg: float | None = None

    def to_dict(self) -> dict:
        return {
            "original_id": self.original_id,
            "selected": bool(self.selected),
            "reason": self.reason,
            "quality_score": self.quality_score,
            "stability_score": self.stability_score,
            "face_px": self.face_px,
            "ts": self.ts,
            "byte_size": int(self.byte_size),
            "content_hash": self.content_hash,
            "selection_order": self.selection_order,
            "min_time_delta_s": self.min_time_delta_s,
            "min_pose_delta_deg": self.min_pose_delta_deg,
        }


@dataclass(frozen=True)
class SelectionResult:
    """Resultado determinista y serializable de la selección."""

    version: str
    k: int
    selected: tuple[CandidateDecision, ...]
    rejected: tuple[CandidateDecision, ...]
    total_bytes: int
    best_original_id: str | None
    best_preserved: bool

    @property
    def selected_ids(self) -> tuple[str, ...]:
        return tuple(d.original_id for d in self.selected)

    def reason_for(self, original_id: str) -> str | None:
        for decision in self.selected + self.rejected:
            if decision.original_id == original_id:
                return decision.reason
        return None

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "k": int(self.k),
            "selected": [d.to_dict() for d in self.selected],
            "rejected": [d.to_dict() for d in self.rejected],
            "total_bytes": int(self.total_bytes),
            "best_original_id": self.best_original_id,
            "best_preserved": bool(self.best_preserved),
        }


@dataclass
class _Rec:
    original_id: str
    content_hash: str
    label: str
    quality: float
    stability: float
    face_px: float
    ts: float | None
    yaw: float | None
    pitch: float | None
    byte_size: int
    ambiguous: bool


def _pose_from(raw: Any) -> tuple[float | None, float | None]:
    yaw = _finite(_get(raw, "yaw", "pose_yaw"))
    pitch = _finite(_get(raw, "pitch", "pose_pitch"))
    pose = _get(raw, "pose")
    if isinstance(pose, (list, tuple)) and len(pose) >= 2:
        if yaw is None:
            yaw = _finite(pose[0])
        if pitch is None:
            pitch = _finite(pose[1])
    return yaw, pitch


def _bytes_from(raw: Any) -> int:
    size = _finite(_get(raw, "byte_size", "size_bytes", "bytes", "jpeg_bytes"))
    if size is None:
        jpeg = _get(raw, "jpeg")
        if isinstance(jpeg, (bytes, bytearray, memoryview)):
            size = float(len(jpeg))
    if size is None or size < 0:
        return 0
    return int(size)


def _is_ambiguous(raw: Any) -> bool:
    if bool(_get(raw, "ambiguous", default=False)):
        return True
    state = _text(_get(raw, "association_state", "assoc_state"))
    assoc = _get(raw, "association")
    if isinstance(assoc, Mapping):
        if not state:
            state = _text(assoc.get("state"))
        if bool(assoc.get("ambiguous")):
            return True
    return state.lower() in {"ambiguous", "ambigua", "multiple", "multi"} or \
        state.lower().startswith("ambigu")


def _normalize(raw: Any) -> _Rec:
    original_id = _text(_get(raw, "original_id", "source_original_id"))
    content_hash = _norm_hash(_get(
        raw, "original_sha256", "content_hash", "sha256",
        "source_jpeg_sha256", "jpeg_sha256", "hash"))
    label = original_id or (f"hash:{content_hash}" if content_hash else "")
    quality = _finite(_get(raw, "quality_score", "score", "quality"))
    if quality is None:
        quality = 0.0
    stability = _finite(_get(raw, "stability_score", "stability"))
    if stability is None:
        stability = quality
    face_px = _finite(_get(raw, "face_px", "face_side", "size_px"))
    if face_px is None:
        face_px = 0.0
    ts = _finite(_get(raw, "capture_ts", "ts", "timestamp"))
    yaw, pitch = _pose_from(raw)
    return _Rec(
        original_id=original_id,
        content_hash=content_hash,
        label=label,
        quality=float(quality),
        stability=float(stability),
        face_px=max(0.0, float(face_px)),
        ts=ts,
        yaw=yaw,
        pitch=pitch,
        byte_size=_bytes_from(raw),
        ambiguous=_is_ambiguous(raw),
    )


def _rank_key(rec: _Rec) -> tuple:
    """Orden canónico: calidad, estabilidad, tamaño, tiempo e identidad."""
    return (
        -rec.quality,
        -rec.stability,
        -rec.face_px,
        0 if rec.ts is not None else 1,
        rec.ts if rec.ts is not None else 0.0,
        rec.label,
        rec.content_hash,
    )


def _pair_deltas(a: _Rec, b: _Rec) -> tuple[float | None, float | None]:
    dt = None
    if a.ts is not None and b.ts is not None:
        dt = abs(float(a.ts) - float(b.ts))
    dp = None
    if (a.yaw is not None and a.pitch is not None
            and b.yaw is not None and b.pitch is not None):
        dp = max(abs(a.yaw - b.yaw), abs(a.pitch - b.pitch))
    return dt, dp


def _pair_diversity_ratio(
    a: _Rec,
    b: _Rec,
    min_time_s: float,
    min_pose_deg: float,
) -> float:
    ratios: list[float] = []
    if min_time_s > 0.0:
        dt, _ = _pair_deltas(a, b)
        ratios.append((dt if dt is not None else 0.0) / min_time_s)
    if min_pose_deg > 0.0:
        _, dp = _pair_deltas(a, b)
        ratios.append((dp if dp is not None else 0.0) / min_pose_deg)
    return max(ratios) if ratios else float("inf")


def _min_diversity(
    rec: _Rec,
    selected: Iterable[_Rec],
    min_time_s: float,
    min_pose_deg: float,
) -> tuple[float, float | None, float | None]:
    ratio = float("inf")
    min_dt: float | None = None
    min_dp: float | None = None
    any_selected = False
    for other in selected:
        any_selected = True
        ratio = min(ratio, _pair_diversity_ratio(
            rec, other, min_time_s, min_pose_deg))
        dt, dp = _pair_deltas(rec, other)
        if dt is not None:
            min_dt = dt if min_dt is None else min(min_dt, dt)
        if dp is not None:
            min_dp = dp if min_dp is None else min(min_dp, dp)
    if not any_selected:
        return (float("inf"), None, None)
    return (ratio, min_dt, min_dp)


def _decision(
    rec: _Rec,
    *,
    selected: bool,
    reason: str,
    order: int | None = None,
    min_dt: float | None = None,
    min_dp: float | None = None,
) -> CandidateDecision:
    return CandidateDecision(
        original_id=rec.label,
        selected=selected,
        reason=reason,
        quality_score=rec.quality,
        stability_score=rec.stability,
        face_px=rec.face_px,
        ts=rec.ts,
        byte_size=rec.byte_size,
        content_hash=rec.content_hash,
        selection_order=order,
        min_time_delta_s=min_dt,
        min_pose_delta_deg=min_dp,
    )


def select_diverse_originals(
    candidates: Iterable[Any],
    *,
    k: int = DEFAULT_MAX_K,
    max_total_bytes: int | None = DEFAULT_MAX_TOTAL_BYTES,
    max_item_bytes: int | None = DEFAULT_MAX_ITEM_BYTES,
    min_time_delta_s: float = DEFAULT_MIN_TIME_DELTA_S,
    min_pose_delta_deg: float = DEFAULT_MIN_POSE_DELTA_DEG,
    diversity_weight: float = DEFAULT_DIVERSITY_WEIGHT,
    allow_near_duplicates: bool = False,
) -> SelectionResult:
    """Selecciona hasta ``k`` originales diversos y deterministas.

    ``candidates`` puede ser una secuencia de mappings o de objetos con campos
    equivalentes (``original_id``/``sha256``/``ts``/``quality_score``...).
    Cualquier campo de parecido a una identidad (``identity_score``,
    ``match_score``, ``similarity``...) se ignora deliberadamente: la selección
    no debe sesgarse hacia la persona que luego se intente confirmar.

    Los límites ``<= 0`` o ``None`` significan «sin límite». Los umbrales de
    diversidad ``<= 0`` desactivan esa dimensión (tiempo o pose).
    """
    try:
        k_int = max(0, int(k))
    except (TypeError, ValueError):
        k_int = DEFAULT_MAX_K
    total_limit = math.inf if (max_total_bytes is None
                               or int(max_total_bytes) <= 0) \
        else int(max_total_bytes)
    item_limit = math.inf if (max_item_bytes is None
                              or int(max_item_bytes) <= 0) \
        else int(max_item_bytes)
    min_time = _finite(min_time_delta_s)
    min_time = float(min_time) if min_time is not None else 0.0
    min_pose = _finite(min_pose_delta_deg)
    min_pose = float(min_pose) if min_pose is not None else 0.0
    div_weight = _finite(diversity_weight)
    div_weight = float(div_weight) if div_weight is not None else 0.0

    immediate_rejected: list[tuple[_Rec, str]] = []
    records: list[_Rec] = []
    for raw in candidates or []:
        rec = _normalize(raw)
        if rec.ambiguous:
            immediate_rejected.append((rec, R_AMBIGUOUS))
            continue
        if not rec.original_id and not rec.content_hash:
            immediate_rejected.append((rec, R_NO_IDENTITY))
            continue
        records.append(rec)

    # Ordenar ANTES de deduplicar garantiza que el duplicado conservado sea el
    # mejor y que el resultado no dependa del orden de entrada.
    records.sort(key=_rank_key)
    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    rejected: list[tuple[_Rec, str]] = list(immediate_rejected)
    eligible: list[_Rec] = []
    for rec in records:
        dup_id = bool(rec.original_id) and rec.original_id in seen_ids
        dup_hash = bool(rec.content_hash) and rec.content_hash in seen_hashes
        if dup_id:
            rejected.append((rec, R_DUP_ID))
            continue
        if dup_hash:
            rejected.append((rec, R_DUP_HASH))
            continue
        if rec.original_id:
            seen_ids.add(rec.original_id)
        if rec.content_hash:
            seen_hashes.add(rec.content_hash)
        if rec.byte_size > item_limit:
            rejected.append((rec, R_ITEM_BYTES))
            continue
        eligible.append(rec)

    top_ranked = eligible[0] if eligible else None
    selected_recs: list[_Rec] = []
    selected_decisions: list[CandidateDecision] = []
    remaining = list(eligible)
    total_bytes = 0
    progress = True
    while remaining and len(selected_recs) < k_int and progress:
        progress = False
        # El presupuesto restante solo baja: si no cabe ahora, no cabrá luego.
        fit: list[_Rec] = []
        for rec in remaining:
            if total_bytes + rec.byte_size > total_limit:
                rejected.append((rec, R_TOTAL_BYTES))
            else:
                fit.append(rec)
        remaining = fit
        if not remaining:
            break

        best: _Rec | None = None
        best_utility: float | None = None
        best_meta: tuple[float, float | None, float | None] = (
            float("inf"), None, None)
        for rec in remaining:
            if selected_recs:
                ratio, min_dt, min_dp = _min_diversity(
                    rec, selected_recs, min_time, min_pose)
                diverse = ratio >= 1.0
                if not diverse and not allow_near_duplicates:
                    continue
                bonus = min(1.0, ratio) if math.isfinite(ratio) else 1.0
                utility = rec.quality + rec.stability + div_weight * bonus
            else:
                diverse = True
                ratio = float("inf")
                min_dt = min_dp = None
                utility = rec.quality + rec.stability
            if best is None:
                best, best_utility = rec, utility
                best_meta = (ratio, min_dt, min_dp)
            elif utility > (best_utility or 0.0) + 1e-12:
                best, best_utility = rec, utility
                best_meta = (ratio, min_dt, min_dp)
            elif abs(utility - (best_utility or 0.0)) <= 1e-12 \
                    and _rank_key(rec) < _rank_key(best):
                best, best_utility = rec, utility
                best_meta = (ratio, min_dt, min_dp)

        if best is None:
            break

        ratio, min_dt, min_dp = best_meta
        if not selected_recs:
            reason = R_SELECTED_BEST
        elif ratio >= 1.0:
            reason = R_SELECTED_DIVERSE
        else:
            reason = R_SELECTED_FILL
        remaining.remove(best)
        order = len(selected_recs)
        selected_recs.append(best)
        selected_decisions.append(_decision(
            best, selected=True, reason=reason, order=order,
            min_dt=min_dt, min_dp=min_dp))
        total_bytes += best.byte_size
        progress = True

    for rec in remaining:
        if total_bytes + rec.byte_size > total_limit:
            reason = R_TOTAL_BYTES
        elif len(selected_recs) >= k_int:
            reason = R_K_LIMIT
        else:
            reason = R_NO_DIVERSITY
        rejected.append((rec, reason))

    # Orden estable de rechazados (independiente del orden de entrada).
    rejected.sort(key=lambda item: (_rank_key(item[0]), item[1]))
    rejected_decisions = tuple(
        _decision(rec, selected=False, reason=reason)
        for rec, reason in rejected
    )
    best_id = selected_recs[0].label if selected_recs else None
    best_preserved = bool(
        top_ranked is not None and selected_recs
        and selected_recs[0].label == top_ranked.label
        and selected_recs[0].content_hash == top_ranked.content_hash
    )
    return SelectionResult(
        version=SELECTION_VERSION,
        k=k_int,
        selected=tuple(selected_decisions),
        rejected=rejected_decisions,
        total_bytes=int(total_bytes),
        best_original_id=best_id,
        best_preserved=best_preserved,
    )


# Alias corto para integradores que nombran la operación por su propósito.
select_recovery_originals = select_diverse_originals
