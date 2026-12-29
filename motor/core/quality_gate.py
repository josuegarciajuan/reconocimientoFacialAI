"""Gate de calidad para validar optimizaciones.

Compara un informe de calidad actual contra una línea base y detecta
regresiones. Toda optimización del camino crítico debe pasar este gate antes de
activarse: si empeora detección o identificación, se rechaza.

Reglas:
- Un caso que pasaba en la base y falla ahora -> regresión.
- Un score que cae más de ``tolerance`` -> regresión.
- Un caso de la base ausente en el informe actual -> regresión.
"""
from __future__ import annotations

import dataclasses
import enum
import json
import os
import time
from typing import Any

from motor.core.quality_reference import QualityReport, QualityResult


@dataclasses.dataclass(frozen=True, slots=True)
class RegressionIssue:
    case_id: str
    dimension: str
    baseline_score: float
    current_score: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "dimension": self.dimension,
            "baseline_score": self.baseline_score,
            "current_score": self.current_score,
            "reason": self.reason,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class RegressionReport:
    passed: bool
    tolerance: float
    baseline_passed: int
    current_passed: int
    issues: list[RegressionIssue]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "tolerance": self.tolerance,
            "baseline_passed": self.baseline_passed,
            "current_passed": self.current_passed,
            "issues": [i.to_dict() for i in self.issues],
        }

    def write(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, ensure_ascii=False, indent=2)


class QualityGateError(RuntimeError):
    """Se ha detectado una regresión de calidad."""


def _index(report: QualityReport) -> dict[tuple[str, str], QualityResult]:
    return {(r.case_id, r.dimension): r for r in report.results}


def compare_reports(
    baseline: QualityReport,
    current: QualityReport,
    *,
    tolerance: float = 0.02,
) -> RegressionReport:
    """Compara dos informes y devuelve las regresiones encontradas."""
    base = _index(baseline)
    cur = _index(current)
    issues: list[RegressionIssue] = []

    for key, b in base.items():
        c = cur.get(key)
        case_id, dimension = key
        if c is None:
            issues.append(
                RegressionIssue(
                    case_id=case_id,
                    dimension=dimension,
                    baseline_score=b.score,
                    current_score=0.0,
                    reason="caso ausente en el informe actual",
                )
            )
            continue
        if b.passed and not c.passed:
            issues.append(
                RegressionIssue(
                    case_id=case_id,
                    dimension=dimension,
                    baseline_score=b.score,
                    current_score=c.score,
                    reason="pasaba antes y falla ahora",
                )
            )
            continue
        if c.score < b.score - tolerance:
            issues.append(
                RegressionIssue(
                    case_id=case_id,
                    dimension=dimension,
                    baseline_score=b.score,
                    current_score=c.score,
                    reason=f"score cae más de {tolerance}",
                )
            )

    return RegressionReport(
        passed=not issues,
        tolerance=float(tolerance),
        baseline_passed=int(baseline.passed),
        current_passed=int(current.passed),
        issues=issues,
    )


def assert_no_regression(
    baseline: QualityReport,
    current: QualityReport,
    *,
    tolerance: float = 0.02,
) -> RegressionReport:
    """Como ``compare_reports`` pero lanza ``QualityGateError`` si hay regresión."""
    report = compare_reports(baseline, current, tolerance=tolerance)
    if not report.passed:
        detail = "; ".join(
            f"{i.case_id}/{i.dimension}: {i.reason} ({i.baseline_score} -> {i.current_score})"
            for i in report.issues
        )
        raise QualityGateError(f"Regresión de calidad: {detail}")
    return report


def load_report(path: str) -> QualityReport:
    """Carga un ``QualityReport`` serializado con ``write``."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    results = [
        QualityResult(
            case_id=str(r["case_id"]),
            dimension=str(r["dimension"]),
            passed=bool(r["passed"]),
            score=float(r["score"]),
            details=dict(r.get("details") or {}),
        )
        for r in data.get("results", [])
    ]
    return QualityReport(
        evaluated_at=float(data.get("evaluated_at", 0.0)),
        total=int(data.get("total", len(results))),
        passed=int(data.get("passed", 0)),
        failed=int(data.get("failed", 0)),
        by_dimension=dict(data.get("by_dimension") or {}),
        results=results,
    )


# ===========================================================================
# V3/F8 — Estados de evidencia, tratamiento por tamaño y conservación
# ===========================================================================
#
# Los estados de EVIDENCIA son independientes de las acciones internas de
# identificación (match/provisional/reinforce/defer/discard de identity_service):
# describen qué se ha hecho con la evidencia visual de una cara/pase. El flag
# `RF_EVIDENCE_STATES_V3` activa su publicación en el sidecar; el módulo es puro
# y no toca galería, BD ni cámaras.


class EvidenceState(str, enum.Enum):
    """Los 9 estados de evidencia de F8 (compatibles con registros antiguos)."""

    DETECTED = "DETECTED"
    CAPTURED_LOW_QUALITY = "CAPTURED_LOW_QUALITY"
    CAPTURED_VALID = "CAPTURED_VALID"
    PENDING_IMPROVEMENT = "PENDING_IMPROVEMENT"
    PENDING_CONSENSUS = "PENDING_CONSENSUS"
    CLASSIFIABLE = "CLASSIFIABLE"
    IDENTIFIED = "IDENTIFIED"
    UNIDENTIFIED = "UNIDENTIFIED"
    REJECTED_NON_FACE = "REJECTED_NON_FACE"


EVIDENCE_STATES = tuple(s.value for s in EvidenceState)

# Estados que representan evidencia conservada (no definitivamente descartada).
EVIDENCE_CONSERVED_STATES = frozenset({
    EvidenceState.CAPTURED_LOW_QUALITY.value,
    EvidenceState.CAPTURED_VALID.value,
    EvidenceState.PENDING_IMPROVEMENT.value,
    EvidenceState.PENDING_CONSENSUS.value,
    EvidenceState.CLASSIFIABLE.value,
    EvidenceState.IDENTIFIED.value,
    EvidenceState.UNIDENTIFIED.value,
})

_NON_FACE_REASONS = frozenset({
    "low_det_score", "low_faceness", "sin_cara", "no_face", "non_face",
    "not_face", "false_positive", "falso_positivo",
})
_BLUR_REASONS = frozenset({
    "low_sharpness", "blurred_pending_improvement", "blur", "blurred",
    "low_blur", "desenfoque",
})
_PENDING_CONSENSUS_REASONS = frozenset({
    "accumulating", "candidate_pending", "gray_pending", "profile_known",
    "profile_cascade", "pose_calib_low", "birth_pending", "small_face_existing",
    "reinforce_skipped",
})
#: Cara real que cae por faceness pero es grande y fiable: se conserva como
#: evidencia pendiente de mejora (no se descarta como "no cara").
_IMPROVE_REASONS = frozenset({"low_faceness_pending_improvement"})


# --- 8.3 Tratamiento por tamaño (el tamaño NO es el único indicador) -------

SIZE_CONTEXT_PX = 16.0
SIZE_RECOVER_PX = 24.0
SIZE_CONSENSUS_PX = 40.0
SIZE_ORDINARY_PX = 56.0


@dataclasses.dataclass(frozen=True, slots=True)
class SizePlan:
    """Tratamiento inicial según el tamaño nativo de la cara (px)."""

    bucket: str
    treatment: str
    min_px: float | None
    max_px: float | None
    auto_identify: bool
    contextual: bool
    recover_best_frame: bool
    consensus: bool
    full_evaluation: bool
    # Tabla F8: NINGÚN tamaño admite a galería por sí solo.
    admits_gallery_by_size: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def size_treatment(native_side_px: float) -> SizePlan:
    """Clasifica el tratamiento inicial según el tamaño nativo de la cara.

    | Tamaño nativo | Tratamiento |
    |---|---|
    | < 16 px       | Evidencia contextual temporal; sin identificación automática |
    | 16-23 px      | Recuperación de mejor fotograma |
    | 24-39 px      | Seguimiento y consenso |
    | 40-55 px      | Evaluación ordinaria según calidad |
    | >= 56 px      | Evaluación completa según calidad |

    La tabla orienta el tratamiento; **no** admite en galería solo por tamaño
    (la admisión sigue gobernada por `should_admit`/calidad existentes).
    """
    try:
        side = float(native_side_px)
    except (TypeError, ValueError):
        side = 0.0
    if side != side or side < 0:
        side = 0.0
    if side < SIZE_CONTEXT_PX:
        return SizePlan("<16", "contextual", None, SIZE_CONTEXT_PX,
                        auto_identify=False, contextual=True,
                        recover_best_frame=False, consensus=False,
                        full_evaluation=False)
    if side < SIZE_RECOVER_PX:
        return SizePlan("16-23", "recover_best_frame",
                        SIZE_CONTEXT_PX, SIZE_RECOVER_PX,
                        auto_identify=False, contextual=False,
                        recover_best_frame=True, consensus=False,
                        full_evaluation=False)
    if side < SIZE_CONSENSUS_PX:
        return SizePlan("24-39", "track_consensus",
                        SIZE_RECOVER_PX, SIZE_CONSENSUS_PX,
                        auto_identify=False, contextual=False,
                        recover_best_frame=False, consensus=True,
                        full_evaluation=False)
    if side < SIZE_ORDINARY_PX:
        return SizePlan("40-55", "ordinary", SIZE_CONSENSUS_PX,
                        SIZE_ORDINARY_PX, auto_identify=False,
                        contextual=False, recover_best_frame=False,
                        consensus=False, full_evaluation=False)
    return SizePlan(">=56", "full", SIZE_ORDINARY_PX, None,
                    auto_identify=False, contextual=False,
                    recover_best_frame=False, consensus=False,
                    full_evaluation=True)


# --- 8.2 / 8.4 Clasificación de estado de evidencia -----------------------


@dataclasses.dataclass(frozen=True, slots=True)
class EvidenceClassification:
    state: EvidenceState
    reason: str
    size_treatment: str
    keep: bool
    auto_identify: bool
    needs_improvement: bool
    needs_consensus: bool
    is_face: bool
    recovery_actions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["state"] = self.state.value
        return d


def normalize_evidence_state(value, *, default: EvidenceState | None = None
                             ) -> EvidenceState | None:
    """Normaliza un estado nuevo o un valor legado a `EvidenceState`."""
    if value is None:
        return default
    if isinstance(value, EvidenceState):
        return value
    txt = str(value).strip()
    if not txt:
        return default
    up = txt.upper().replace("-", "_").replace(" ", "_")
    for st in EvidenceState:
        if up == st.value:
            return st
    low = txt.lower()
    legacy = {
        "asignado": EvidenceState.IDENTIFIED,
        "tentativo": EvidenceState.IDENTIFIED,
        "identificado": EvidenceState.IDENTIFIED,
        "sin_rostro": EvidenceState.UNIDENTIFIED,
        "no_rostro": EvidenceState.REJECTED_NON_FACE,
        "descartado": EvidenceState.REJECTED_NON_FACE,
        "pendiente": EvidenceState.PENDING_CONSENSUS,
    }
    return legacy.get(low, default)


def legacy_evidence_state(*, estado: str | None = None,
                          person: str | None = None,
                          verdict: str | None = None,
                          reason: str | None = None,
                          face_side_px: float | None = None
                          ) -> EvidenceState:
    """Interpreta un registro/sidecar antiguo (sin `evidence_state`)."""
    rs = str(reason or "").strip().lower()
    vd = str(verdict or "").strip().lower()
    es = str(estado or "").strip().lower()
    if person or es in ("asignado", "tentativo") or vd in (
            "match", "provisional", "reinforce", "late_new"):
        if person or vd in ("match", "provisional", "reinforce", "late_new"):
            return EvidenceState.IDENTIFIED
    if rs in _NON_FACE_REASONS or vd in ("non_face", "rejected_non_face"):
        return EvidenceState.REJECTED_NON_FACE
    if rs in _BLUR_REASONS or rs in _IMPROVE_REASONS:
        side = float(face_side_px or 0.0)
        if side and side < SIZE_CONTEXT_PX:
            return EvidenceState.CAPTURED_LOW_QUALITY
        return EvidenceState.PENDING_IMPROVEMENT
    if rs == "small_face" or rs.startswith("birth_"):
        side = float(face_side_px or 0.0)
        if side and side < SIZE_CONTEXT_PX:
            return EvidenceState.CAPTURED_LOW_QUALITY
        if side and side < SIZE_RECOVER_PX:
            return EvidenceState.PENDING_IMPROVEMENT
        if side and side < SIZE_CONSENSUS_PX:
            return EvidenceState.PENDING_CONSENSUS
        return EvidenceState.UNIDENTIFIED
    if es == "sin_rostro":
        return (EvidenceState.REJECTED_NON_FACE if rs in _NON_FACE_REASONS
                else EvidenceState.UNIDENTIFIED)
    if rs in _PENDING_CONSENSUS_REASONS:
        side = float(face_side_px or 0.0)
        if side and side < SIZE_RECOVER_PX:
            return EvidenceState.PENDING_IMPROVEMENT
        return EvidenceState.PENDING_CONSENSUS
    if rs in ("no_evidence", "expired"):
        return EvidenceState.UNIDENTIFIED
    return EvidenceState.IDENTIFIED if person else EvidenceState.UNIDENTIFIED


def initial_evidence_state(*, phase: str = "detected", is_face: bool = True,
                           face_side_px: float = 0.0,
                           sharpness: float = 0.0, det_score: float = 1.0,
                           min_sharpness: float = 25.0,
                           min_det_score: float = 0.55
                           ) -> EvidenceClassification:
    """Estado en la etapa de captura (antes de decidir identidad).

    `phase`: ``detected`` -> DETECTED; ``captured``/``quality`` -> estado de
    captura/calidad (CAPTURED_LOW_QUALITY/CAPTURED_VALID/PENDING_*/CLASSIFIABLE).
    """
    plan = size_treatment(face_side_px)
    ph = str(phase or "detected").strip().lower()
    if not is_face or float(det_score) < float(min_det_score):
        return EvidenceClassification(
            state=(EvidenceState.REJECTED_NON_FACE if not is_face
                   else (EvidenceState.CAPTURED_LOW_QUALITY
                         if ph == "detected" else EvidenceState.REJECTED_NON_FACE)),
            reason="non_face", size_treatment=plan.treatment, keep=False,
            auto_identify=False, needs_improvement=False,
            needs_consensus=False, is_face=bool(is_face))
    if ph == "detected":
        return EvidenceClassification(
            state=EvidenceState.DETECTED, reason="detected",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=plan.recover_best_frame,
            needs_consensus=plan.consensus, is_face=True)
    blur = float(sharpness) < float(min_sharpness)
    if plan.contextual or float(face_side_px) < SIZE_CONTEXT_PX:
        return EvidenceClassification(
            state=EvidenceState.CAPTURED_LOW_QUALITY,
            reason="contextual_low_side", size_treatment=plan.treatment,
            keep=True, auto_identify=False, needs_improvement=blur,
            needs_consensus=False, is_face=True,
            recovery_actions=("contextual_only",))
    if blur:
        return EvidenceClassification(
            state=EvidenceState.PENDING_IMPROVEMENT, reason="low_sharpness",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=True, needs_consensus=False, is_face=True,
            recovery_actions=("keep_best_candidate", "retry_next_frame",
                              "evaluate_retrospective_originals",
                              "deferred_recovery", "keep_unidentified"))
    if plan.recover_best_frame or float(face_side_px) < SIZE_RECOVER_PX:
        return EvidenceClassification(
            state=EvidenceState.PENDING_IMPROVEMENT, reason="recover_best_frame",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=True, needs_consensus=False, is_face=True,
            recovery_actions=("keep_best_candidate", "retry_next_frame"))
    if plan.consensus or float(face_side_px) < SIZE_CONSENSUS_PX:
        return EvidenceClassification(
            state=EvidenceState.PENDING_CONSENSUS, reason="track_consensus",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=False, needs_consensus=True, is_face=True)
    # 40+ px: captura válida y lista para clasificar si la calidad pasa.
    return EvidenceClassification(
        state=(EvidenceState.CLASSIFIABLE if plan.full_evaluation
               else EvidenceState.CAPTURED_VALID),
        reason="captured_valid", size_treatment=plan.treatment, keep=True,
        auto_identify=False, needs_improvement=False, needs_consensus=False,
        is_face=True)


def classify_evidence_state(*, action: str = "", reason: str = "",
                            person: str | None = None,
                            face_side_px: float = 0.0,
                            sharpness: float = 0.0,
                            det_score: float = 1.0,
                            is_face: bool = True,
                            cfg=None) -> EvidenceClassification:
    """Traduce el resultado de una cara a un estado de EVIDENCIA F8.

    Independiente de las acciones de identidad: un `discard` por baja nitidez
    se conserva como `PENDING_IMPROVEMENT`; un `discard` por `low_det_score` o
    `low_faceness` es `REJECTED_NON_FACE`; un match/provisional con persona es
    `IDENTIFIED`; una evidencia válida sin identidad queda `UNIDENTIFIED` o
    `PENDING_CONSENSUS`/`PENDING_IMPROVEMENT` según tamaño.
    """
    plan = size_treatment(face_side_px)
    act = str(action or "").strip().lower()
    rs = str(reason or "").strip().lower()
    side = float(face_side_px or 0.0)
    try:
        det = float(det_score)
    except (TypeError, ValueError):
        det = 1.0
    try:
        sharp = float(sharpness)
    except (TypeError, ValueError):
        sharp = 0.0
    min_det = float(getattr(cfg, "identity_min_det_score", 0.55)
                    if cfg is not None else 0.55)
    min_sharp = float(getattr(cfg, "identity_min_sharpness", 25.0)
                      if cfg is not None else 25.0)

    # 1) No rostro / falso positivo: descarte definitivo como NO_ROSTRO.
    if (not is_face or rs in _NON_FACE_REASONS
            or (act == "discard" and rs == "low_det_score")
            or det < min_det and act == "discard"):
        return EvidenceClassification(
            state=EvidenceState.REJECTED_NON_FACE, reason=rs or "non_face",
            size_treatment=plan.treatment, keep=False, auto_identify=False,
            needs_improvement=False, needs_consensus=False,
            is_face=False)

    # 2) Identidad resuelta -> IDENTIFIED (independiente de la acción interna).
    if person and act in ("match", "provisional", "reinforce"):
        return EvidenceClassification(
            state=EvidenceState.IDENTIFIED, reason=rs or act,
            size_treatment=plan.treatment, keep=True, auto_identify=True,
            needs_improvement=False, needs_consensus=False, is_face=True)

    # 3) Borrosa / baja nitidez: nunca descarte definitivo si hay coherencia.
    coherent = det >= min_det and side >= SIZE_CONTEXT_PX
    if rs in _BLUR_REASONS or (
            act == "discard" and sharp < min_sharp
            and rs in ("", "quality", "low_sharpness")):
        if side < SIZE_CONTEXT_PX:
            return EvidenceClassification(
                state=EvidenceState.CAPTURED_LOW_QUALITY,
                reason="low_sharpness_contextual",
                size_treatment=plan.treatment, keep=coherent,
                auto_identify=False, needs_improvement=False,
                needs_consensus=False, is_face=True,
                recovery_actions=("contextual_only", "retry_next_frame"))
        return EvidenceClassification(
            state=EvidenceState.PENDING_IMPROVEMENT, reason="low_sharpness",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=True, needs_consensus=False, is_face=True,
            recovery_actions=("keep_best_candidate", "retry_next_frame",
                              "evaluate_retrospective_originals",
                              "deferred_recovery", "keep_unidentified"))

    # 3b) Faceness bajo conservado (cara grande y fiable): pendiente de mejora.
    if rs in _IMPROVE_REASONS:
        return EvidenceClassification(
            state=EvidenceState.PENDING_IMPROVEMENT, reason=rs,
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=True, needs_consensus=False, is_face=True,
            recovery_actions=("keep_best_candidate", "retry_next_frame",
                              "evaluate_retrospective_originals",
                              "deferred_recovery", "keep_unidentified"))

    # 4) Tamaño < 16: evidencia contextual temporal, sin identificación auto.
    if side < SIZE_CONTEXT_PX:
        return EvidenceClassification(
            state=EvidenceState.CAPTURED_LOW_QUALITY, reason="contextual_low_side",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=False, needs_consensus=False, is_face=True,
            recovery_actions=("contextual_only",))

    # 5) 16-23: recuperación de mejor fotograma.
    if side < SIZE_RECOVER_PX:
        return EvidenceClassification(
            state=EvidenceState.PENDING_IMPROVEMENT,
            reason=rs or "recover_best_frame",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=True, needs_consensus=False, is_face=True,
            recovery_actions=("keep_best_candidate", "retry_next_frame"))

    # 6) 24-39: seguimiento y consenso.
    if side < SIZE_CONSENSUS_PX:
        return EvidenceClassification(
            state=EvidenceState.PENDING_CONSENSUS,
            reason=rs or "track_consensus", size_treatment=plan.treatment,
            keep=True, auto_identify=False, needs_improvement=False,
            needs_consensus=True, is_face=True)

    # 7) 40+ px: según calidad/acción.
    if act == "defer" or rs in _PENDING_CONSENSUS_REASONS:
        # Calidad suficiente para clasificar; aún sin consenso/identidad.
        return EvidenceClassification(
            state=EvidenceState.PENDING_CONSENSUS, reason=rs or "pending_consensus",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=False, needs_consensus=True, is_face=True)
    if act == "discard":
        if plan.full_evaluation:
            return EvidenceClassification(
                state=EvidenceState.UNIDENTIFIED, reason=rs or "discard",
                size_treatment=plan.treatment, keep=True,
                auto_identify=False, needs_improvement=False,
                needs_consensus=False, is_face=True)
        return EvidenceClassification(
            state=EvidenceState.CAPTURED_VALID, reason=rs or "captured_valid",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=False, needs_consensus=False, is_face=True)
    if plan.full_evaluation:
        return EvidenceClassification(
            state=EvidenceState.CLASSIFIABLE, reason=rs or "classifiable",
            size_treatment=plan.treatment, keep=True, auto_identify=False,
            needs_improvement=False, needs_consensus=False, is_face=True)
    return EvidenceClassification(
        state=EvidenceState.CAPTURED_VALID, reason=rs or "captured_valid",
        size_treatment=plan.treatment, keep=True, auto_identify=False,
        needs_improvement=False, needs_consensus=False, is_face=True)


# --- 8.5 Política de conservación por seguimiento --------------------------


@dataclasses.dataclass
class EvidenceItem:
    evidence_id: str
    track_key: str
    kind: str                    # principal | alternative | derived
    state: str
    reason: str
    original_ref: str
    ts: float
    quality: float = 0.0
    retention_until: float = 0.0
    meta: dict = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "track_key": self.track_key,
            "kind": self.kind,
            "state": self.state,
            "reason": self.reason,
            "original_ref": self.original_ref,
            "ts": self.ts,
            "quality": self.quality,
            "retention_until": self.retention_until,
            "meta": dict(self.meta),
        }


@dataclasses.dataclass
class TrackConservation:
    track_key: str
    principal: EvidenceItem | None = None
    alternatives: list[EvidenceItem] = dataclasses.field(default_factory=list)
    derived: list[EvidenceItem] = dataclasses.field(default_factory=list)
    decision_reason: str = ""
    closed_at: float | None = None

    def best_candidate(self) -> EvidenceItem | None:
        items = [x for x in ([self.principal] + list(self.alternatives)
                             + list(self.derived)) if x is not None]
        if not items:
            return None
        return max(items, key=lambda x: (float(x.quality), -float(x.ts)))


class EvidenceConservationPolicy:
    """Conservación por seguimiento: 1 principal + 3 alternativas + 1 derivado.

    - La primera evidencia válida del seguimiento es la **principal** y su
      `evidence_id` es la referencia a la fotografía original.
    - Se conservan hasta `max_alternatives` (3) alternativas temporales; si se
      llena y llega una mejor, se sustituye la peor.
    - Se conserva 1 derivado mejorado cuando proceda (p. ej. rescate/SR).
    - Cada decisión guarda `reason`; las alternativas guardan `original_ref`.
    - `close(track_key)` elimina las alternativas temporales; `prune(now)`
      elimina las que superan `retention_s`.
    - Nunca crea ni modifica personas/identidades (módulo puro de conservación).
    """

    def __init__(self, cfg=None, *, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.max_alternatives = max(0, int(getattr(
            cfg, "evidence_max_alternatives", 3) if cfg is not None else 3))
        self.max_derived = max(0, int(getattr(
            cfg, "evidence_max_derived", 1) if cfg is not None else 1))
        self.retention_s = max(0.0, float(getattr(
            cfg, "evidence_retention_s", 30.0) if cfg is not None else 30.0))
        self._tracks: dict[str, TrackConservation] = {}
        self.alternatives_removed = 0
        self.tracks_closed = 0

    def _now(self, ts: float | None) -> float:
        if ts is not None:
            try:
                return float(ts)
            except (TypeError, ValueError):
                pass
        try:
            return float(self.clock())
        except Exception:  # noqa: BLE001
            return time.time()

    def track(self, track_key: str) -> TrackConservation:
        key = str(track_key or "")
        tr = self._tracks.get(key)
        if tr is None:
            tr = TrackConservation(track_key=key)
            self._tracks[key] = tr
        return tr

    def register(self, track_key: str, evidence_id: str, *,
                 state, reason: str = "", ts: float | None = None,
                 quality: float = 0.0, original_ref: str | None = None,
                 is_derived: bool = False, meta: dict | None = None
                 ) -> EvidenceItem | None:
        """Registra una evidencia en el seguimiento y aplica los topes."""
        key = str(track_key or "")
        eid = str(evidence_id or "")
        if not key or not eid:
            return None
        est = normalize_evidence_state(state)
        est_s = est.value if est is not None else EvidenceState.UNIDENTIFIED.value
        # Un falso positivo/no rostro no consume la evidencia principal.
        if est == EvidenceState.REJECTED_NON_FACE:
            tr = self.track(key)
            tr.decision_reason = str(reason or "non_face")
            return None
        now = self._now(ts)
        tr = self.track(key)
        tr.decision_reason = str(reason or tr.decision_reason or "")
        try:
            q = float(quality)
        except (TypeError, ValueError):
            q = 0.0

        # Derivado mejorado: 1 por seguimiento (se queda el de mayor calidad).
        if is_derived or est == EvidenceState.CAPTURED_VALID and meta and meta.get("derived"):
            if self.max_derived <= 0 or tr.principal is None:
                # Sin principal, un derivado se guarda como principal normal.
                is_derived = False
            else:
                if len(tr.derived) >= self.max_derived:
                    peor = min(tr.derived, key=lambda x: float(x.quality))
                    if q <= float(peor.quality):
                        return None
                    tr.derived.remove(peor)
                item = EvidenceItem(
                    evidence_id=eid, track_key=key, kind="derived",
                    state=est_s, reason=str(reason or ""),
                    original_ref=str(original_ref or tr.principal.evidence_id),
                    ts=now, quality=q, retention_until=0.0,
                    meta=dict(meta or {}))
                tr.derived.append(item)
                return item

        # Primera evidencia válida: principal (referencia original).
        if tr.principal is None:
            item = EvidenceItem(
                evidence_id=eid, track_key=key, kind="principal",
                state=est_s, reason=str(reason or ""),
                original_ref=eid, ts=now, quality=q, retention_until=0.0,
                meta=dict(meta or {}))
            tr.principal = item
            return item

        # Alternativa temporal (hasta max_alternatives; conserva la mejor).
        if self.max_alternatives <= 0:
            return None
        item = EvidenceItem(
            evidence_id=eid, track_key=key, kind="alternative",
            state=est_s, reason=str(reason or ""),
            original_ref=str(original_ref or tr.principal.evidence_id),
            ts=now, quality=q,
            retention_until=(now + self.retention_s if self.retention_s > 0
                             else 0.0),
            meta=dict(meta or {}))
        if len(tr.alternatives) < self.max_alternatives:
            tr.alternatives.append(item)
            return item
        peor = min(tr.alternatives, key=lambda x: (float(x.quality), float(x.ts)))
        if q > float(peor.quality):
            tr.alternatives.remove(peor)
            tr.alternatives.append(item)
            return item
        return None

    def close(self, track_key: str, *, now: float | None = None) -> list[EvidenceItem]:
        """Cierra el seguimiento: elimina alternativas temporales.

        La evidencia conservada que no alcanzó identidad ni calidad se queda
        como `UNIDENTIFIED` (nunca se descarta definitivamente).
        """
        tr = self._tracks.get(str(track_key or ""))
        if tr is None:
            return []
        removed = list(tr.alternatives)
        tr.alternatives = []
        self.alternatives_removed += len(removed)
        # Evidencia principal/derivada sin identidad resuelta -> UNIDENTIFIED.
        for item in [x for x in ([tr.principal] + list(tr.derived))
                     if x is not None]:
            st = normalize_evidence_state(item.state)
            if st not in (EvidenceState.IDENTIFIED, EvidenceState.UNIDENTIFIED,
                          EvidenceState.REJECTED_NON_FACE):
                item.state = EvidenceState.UNIDENTIFIED.value
        tr.closed_at = self._now(now)
        if tr.principal is not None or tr.derived:
            self.tracks_closed += 1
        return removed

    def prune(self, now: float | None = None) -> list[EvidenceItem]:
        """Elimina alternativas temporales que superan su retención."""
        t = self._now(now)
        removed: list[EvidenceItem] = []
        for tr in self._tracks.values():
            keep = []
            for alt in tr.alternatives:
                if alt.retention_until > 0 and t >= alt.retention_until:
                    removed.append(alt)
                else:
                    keep.append(alt)
            tr.alternatives = keep
        self.alternatives_removed += len(removed)
        return removed

    def best_candidate(self, track_key: str) -> EvidenceItem | None:
        tr = self._tracks.get(str(track_key or ""))
        return tr.best_candidate() if tr is not None else None

    def snapshot(self, track_key: str) -> dict[str, Any]:
        tr = self._tracks.get(str(track_key or ""))
        if tr is None:
            return {"track_key": str(track_key or ""), "principal": None,
                    "alternatives": [], "derived": [], "decision_reason": ""}
        return {
            "track_key": tr.track_key,
            "principal": tr.principal.to_dict() if tr.principal else None,
            "alternatives": [a.to_dict() for a in tr.alternatives],
            "derived": [d.to_dict() for d in tr.derived],
            "decision_reason": tr.decision_reason,
            "closed_at": tr.closed_at,
            "best": tr.best_candidate().to_dict() if tr.best_candidate() else None,
        }

    def active_tracks(self) -> list[str]:
        return [k for k, tr in self._tracks.items() if tr.closed_at is None]

    def stats(self) -> dict[str, Any]:
        return {
            "tracks": len(self._tracks),
            "active_tracks": len(self.active_tracks()),
            "alternatives_removed": int(self.alternatives_removed),
            "tracks_closed": int(self.tracks_closed),
            "max_alternatives": int(self.max_alternatives),
            "max_derived": int(self.max_derived),
            "retention_s": float(self.retention_s),
        }
