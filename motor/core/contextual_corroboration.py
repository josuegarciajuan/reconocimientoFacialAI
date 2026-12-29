"""Política pura de corroboración contextual por ropa (punto 4 del plan).

La ropa/torso es un descriptor de color/rejilla: **no es una probabilidad de
identidad**. Este módulo industrializa la política conservadora:

- Solo se evalúa dentro de la banda facial existente ``[match, secure)``; no
  crea una banda nueva ni añade un epsilon elegido por unos casos concretos.
- Exige un ancla de apariencia **previa y segura** (aprendida de una
  identificación facial fiable, nunca del mismo supuesto que se intenta
  confirmar), misma cámara y frescura medida contra ``capture_ts`` (no contra
  el reloj actual durante un replay).
- El candidato facial y el candidato contextual deben coincidir, con ganador
  claro frente al segundo candidato de apariencia.
- **Vetos duros**: contradicción facial fuerte y dos cuerpos simultáneos
  separados en la misma cámara (guarda física). Ninguna ropa los levanta.
- Nunca crea identidades ni autoriza admitir/elevar embeddings débiles: la
  decisión expone siempre ``may_create_identity=False`` y
  ``may_elevate_embedding=False``.
- Las métricas se versionan por separado. Un descriptor o métrica incompatible
  falla como **sin señal** (``None``), nunca como similitud 0 interpretable, y
  no se trasladan umbrales de histograma a coseno ni viceversa.

Módulo puro: sin I/O, sin BD, sin modelos. Usa stdlib + numpy (ya presente en
el proyecto). La geometría reutiliza ``continuity.bbox_geometry``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

CORROBORATION_POLICY_VERSION = "contextual_corroboration/v1"

# Versiones de descriptor y de métrica. La métrica forma parte de la identidad
# del score: no se comparan descriptores/métricas de familias distintas.
DESCRIPTOR_TORSO_HSV_GRID_V1 = "torso_hsv_grid_v1"
DESCRIPTOR_DIM_V1 = 144
METRIC_HIST_INTERSECTION_V1 = "hist_intersection_v1"
METRIC_HIST_GRID_V1 = "hist_grid_v1"
METRIC_COSINE_V1 = "cosine_v1"

SUPPORTED_DESCRIPTOR_VERSIONS = frozenset({DESCRIPTOR_TORSO_HSV_GRID_V1})
SUPPORTED_METRICS = frozenset({
    METRIC_HIST_INTERSECTION_V1,
    METRIC_HIST_GRID_V1,
    METRIC_COSINE_V1,
})

# Decisiones estables.
D_CORROBORATED = "corroborado_contextual"
D_VETO = "veto"
D_NO_CORROBORA = "no_corrobora"
D_SIN_SENAL = "sin_senal"

# Motivos estables.
R_OK = "corroboracion_contextual_valida"
R_POLICY_INVALID = "politica_invalida"
R_BODIES_SIMULTANEOUS = "cuerpos_simultaneos_separados"
R_FACIAL_CONTRADICTION = "contradiccion_facial_fuerte"
R_NO_FACIAL_SCORE = "sin_puntaje_facial"
R_NO_FACIAL_CANDIDATE = "sin_candidato_facial"
R_BAND_LOW = "fuera_de_banda_baja"
R_BAND_HIGH = "fuera_de_banda_alta"
R_FACIAL_AMBIGUOUS = "candidato_facial_ambiguo"
R_NO_ANCHOR = "sin_ancla"
R_NO_SAFE_ANCHOR = "sin_ancla_segura"
R_ANCHOR_SAME_ASSUMPTION = "ancla_mismo_supuesto"
R_ANCHOR_NOT_PRIOR = "ancla_no_previa"
R_ANCHOR_STALE = "ancla_caducada"
R_CAMERA_DIFF = "camara_distinta"
R_CAMERA_UNKNOWN = "camara_no_verificable"
R_TIME_INVALID = "tiempo_invalido"
R_DESCRIPTOR_MISSING = "descriptor_ausente"
R_DESCRIPTOR_INVALID = "descriptor_invalido"
R_DESCRIPTOR_UNUSABLE = "descriptor_no_utilizable"
R_DESCRIPTOR_INCOMPATIBLE = "descriptor_incompatible"
R_METRIC_INCOMPATIBLE = "metrica_incompatible"
R_METRIC_UNSUPPORTED = "metrica_no_soportada"
R_SIM_LOW = "similitud_contextual_insuficiente"
R_TIE = "ganador_contextual_no_claro"
R_CANDIDATE_MISMATCH = "candidato_contextual_distinto"

C05_SYNTHETIC_CLOTHING_SCORE = 0.888


def _get(obj: Any, *names: str, default: Any = None) -> Any:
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
    return "" if value is None else str(value).strip()


@dataclass(frozen=True)
class TorsoObservation:
    """Descriptor de torso con su versión y la métrica declarada."""

    values: Any
    descriptor_version: str = DESCRIPTOR_TORSO_HSV_GRID_V1
    metric: str = ""
    ts: float = 0.0
    camera_id: str = ""
    observation_id: str = ""
    usable: bool = True
    background_dominant: bool = False
    occluded: bool = False


@dataclass(frozen=True)
class AppearanceAnchor:
    """Ancla de apariencia aprendida de una identificación facial previa."""

    person_id: str
    observation_id: str
    camera_id: str
    ts: float
    torso: TorsoObservation | Mapping[str, Any] | None
    verified_facial: bool = False
    facial_score: float | None = None


@dataclass(frozen=True)
class FacialEvidence:
    """Evidencia facial del candidato en el instante de captura."""

    candidate_person_id: str | None
    score: float | None
    second_score: float | None = None
    second_person_id: str | None = None
    strong_contradiction: bool = False
    # Capas independientes ya evaluadas por la fusión: pares (similitud, conf).
    contradiction_layers: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class CandidateObservation:
    """Observación candidata (geometría + torso) para corroboración."""

    camera_id: str
    capture_ts: float
    bbox: tuple[float, float, float, float] | None = None
    key: str = ""
    face_side: float = 0.0
    original_id: str = ""
    torso: TorsoObservation | Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CorroborationPolicy:
    """Parámetros explícitos de la política (sin umbrales faciales nuevos).

    ``metric``, ``min_similarity`` y ``min_margin`` son obligatorios: cada
    métrica tiene su escala y sus umbrales deben venir del consumidor/evaluación
    correspondiente; este módulo no traslada umbrales entre histograma y coseno.
    Para usar la configuración efectiva existente, construir con
    ``policy_from_config``.
    """

    metric: str
    min_similarity: float
    min_margin: float
    band_min: float
    band_max: float
    descriptor_version: str = DESCRIPTOR_TORSO_HSV_GRID_V1
    gray_low: float = 0.38
    veto_conf: float = 0.80
    facial_margin_min: float = 0.07
    max_anchor_age_s: float = 120.0
    same_camera: bool = True
    min_freshness: float = 0.0
    # Guarda física de cuerpos simultáneos (mismos valores que Config).
    same_frame_dt_s: float = 0.05
    max_dist_side: float = 0.5
    min_iou: float = 0.30


@dataclass(frozen=True)
class ContextualDecision:
    decision: str
    allowed: bool
    reason: str
    detail: Mapping[str, Any]
    policy_version: str = CORROBORATION_POLICY_VERSION
    # Invariantes de seguridad: nunca se crean identidades ni se admite cara débil.
    may_create_identity: bool = False
    may_elevate_embedding: bool = False

    def to_dict(self) -> dict:
        return {
            "decision": self.decision,
            "allowed": bool(self.allowed),
            "reason": self.reason,
            "policy_version": self.policy_version,
            "may_create_identity": False,
            "may_elevate_embedding": False,
            "detail": dict(self.detail),
        }


def policy_from_config(
    cfg: Any,
    *,
    metric: str,
    min_similarity: float,
    min_margin: float,
    **overrides: Any,
) -> CorroborationPolicy:
    """Construye la política leyendo la banda/umbrales faciales de ``Config``.

    No inventa ni modifica umbrales faciales: toma ``match_threshold`` (inicio
    de la banda gris), ``secure_threshold`` (techo), ``gray_low``, ``veto_conf``
    y ``margin`` tal como estén en la configuración efectiva.
    """
    params = {
        "metric": metric,
        "min_similarity": min_similarity,
        "min_margin": min_margin,
        "band_min": _finite(getattr(cfg, "match_threshold", None)),
        "band_max": _finite(getattr(cfg, "secure_threshold", None)),
        "gray_low": _finite(getattr(cfg, "gray_low", 0.38)),
        "veto_conf": _finite(getattr(cfg, "veto_conf", 0.80)),
        "facial_margin_min": _finite(getattr(cfg, "margin", 0.07)),
    }
    if overrides:
        params.update(overrides)
    return CorroborationPolicy(**params)


# ---------------------------------------------------------------------------
# Métricas versionadas (sin mezclar histograma y coseno)
# ---------------------------------------------------------------------------

def _smooth_hist_96(hist: np.ndarray) -> np.ndarray:
    """Suavizado 1-D de 5 taps (sigma=1.0) equivalente al consumidor histórico."""
    h = np.asarray(hist, dtype=np.float64).reshape(96, 1)
    # Núcleo gaussiano discreto de 5 taps con sigma=1 (normalizado).
    xs = np.arange(-2.0, 3.0, dtype=np.float64)
    kernel = np.exp(-(xs ** 2) / 2.0)
    kernel /= kernel.sum()
    padded = np.pad(h, ((2, 2), (0, 0)), mode="reflect")
    padded = padded.ravel()
    out = np.zeros(96, dtype=np.float64)
    for i, weight in enumerate(kernel):
        out += float(weight) * padded[i:i + 96]
    return out


def _metric_hist_intersection_v1(a: np.ndarray, b: np.ndarray) -> float:
    ha = _smooth_hist_96(a[:96])
    hb = _smooth_hist_96(b[:96])
    return float(np.clip(np.minimum(ha, hb).sum(), 0.0, 1.0))


def _metric_hist_grid_v1(a: np.ndarray, b: np.ndarray) -> float:
    sim_hist = _metric_hist_intersection_v1(a, b)
    grid_a = a[96:144]
    grid_b = b[96:144]
    sim_grid = 1.0 - float(np.abs(grid_a - grid_b).mean())
    return float(np.clip(0.5 * sim_hist + 0.5 * sim_grid, 0.0, 1.0))


def _metric_cosine_v1(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-12 or nb <= 1e-12:
        return float("nan")
    return float(np.clip(np.dot(a, b) / (na * nb), -1.0, 1.0))


def _metric_needs_hist(metric: str) -> bool:
    return metric in {METRIC_HIST_INTERSECTION_V1, METRIC_HIST_GRID_V1}


def _validate_descriptor(
    values: Any,
    descriptor_version: str,
    metric: str,
) -> tuple[np.ndarray | None, str]:
    if values is None:
        return None, R_DESCRIPTOR_MISSING
    if descriptor_version not in SUPPORTED_DESCRIPTOR_VERSIONS:
        return None, R_DESCRIPTOR_INCOMPATIBLE
    if descriptor_version != DESCRIPTOR_TORSO_HSV_GRID_V1:
        return None, R_DESCRIPTOR_INCOMPATIBLE
    try:
        arr = np.asarray(values, dtype=np.float64).ravel()
    except Exception:  # noqa: BLE001
        return None, R_DESCRIPTOR_INVALID
    if arr.size == 0 or arr.size != DESCRIPTOR_DIM_V1:
        return None, R_DESCRIPTOR_INVALID
    if not bool(np.all(np.isfinite(arr))):
        return None, R_DESCRIPTOR_INVALID
    if _metric_needs_hist(metric) and float(arr[:96].sum()) <= 0.0:
        return None, R_DESCRIPTOR_INVALID
    if metric == METRIC_COSINE_V1 and float(np.linalg.norm(arr)) <= 1e-12:
        return None, R_DESCRIPTOR_INVALID
    return arr, "ok"


def _torso_view(torso: Any) -> TorsoObservation | None:
    if torso is None:
        return None
    if isinstance(torso, TorsoObservation):
        return torso
    if isinstance(torso, Mapping):
        values = torso.get("values")
        if values is None:
            values = torso.get("desc", torso.get("descriptor"))
        return TorsoObservation(
            values=values,
            descriptor_version=_text(torso.get(
                "descriptor_version", DESCRIPTOR_TORSO_HSV_GRID_V1)),
            metric=_text(torso.get("metric", "")),
            ts=float(_finite(torso.get("ts")) or 0.0),
            camera_id=_text(torso.get("camera_id")),
            observation_id=_text(torso.get("observation_id")),
            usable=bool(torso.get("usable", True)),
            background_dominant=bool(torso.get("background_dominant", False)),
            occluded=bool(torso.get("occluded", False)),
        )
    return TorsoObservation(
        values=torso,
        descriptor_version=DESCRIPTOR_TORSO_HSV_GRID_V1,
        metric="",
    )


def _torso_unusable(t: TorsoObservation) -> bool:
    return (not bool(t.usable) or bool(t.background_dominant)
            or bool(t.occluded))


def similarity_with_version(
    query_torso: Any,
    reference_torso: Any,
    policy: CorroborationPolicy,
) -> tuple[float | None, str]:
    """Similitud entre dos torsos SOLO si descriptor y métrica coinciden.

    Devuelve ``(score, "ok")`` o ``(None, motivo)``. Un fallo de versión o de
    métrica es «sin señal», jamás un 0 que pueda interpretarse como parecido.
    """
    if policy.metric not in SUPPORTED_METRICS:
        return None, R_METRIC_UNSUPPORTED
    q = _torso_view(query_torso)
    r = _torso_view(reference_torso)
    if q is None or r is None:
        return None, R_DESCRIPTOR_MISSING
    if _torso_unusable(q) or _torso_unusable(r):
        return None, R_DESCRIPTOR_UNUSABLE
    if q.metric != policy.metric or r.metric != policy.metric:
        return None, R_METRIC_INCOMPATIBLE
    if (q.descriptor_version != policy.descriptor_version
            or r.descriptor_version != policy.descriptor_version):
        return None, R_DESCRIPTOR_INCOMPATIBLE
    qa, reason = _validate_descriptor(
        q.values, q.descriptor_version, policy.metric)
    if qa is None:
        return None, reason
    ra, reason = _validate_descriptor(
        r.values, r.descriptor_version, policy.metric)
    if ra is None:
        return None, reason
    if policy.metric == METRIC_HIST_INTERSECTION_V1:
        score = _metric_hist_intersection_v1(qa, ra)
    elif policy.metric == METRIC_HIST_GRID_V1:
        score = _metric_hist_grid_v1(qa, ra)
    else:
        score = _metric_cosine_v1(qa, ra)
    if not math.isfinite(score):
        return None, R_DESCRIPTOR_INVALID
    return float(score), "ok"


# ---------------------------------------------------------------------------
# Guarda física: dos cuerpos simultáneos separados
# ---------------------------------------------------------------------------

def _body_fields(obj: Any) -> dict:
    ts = _finite(_get(obj, "capture_ts", "ts"))
    face_side = _finite(_get(obj, "face_side"))
    return {
        "camera_id": _text(_get(obj, "camera_id")),
        "ts": ts,
        "bbox": _get(obj, "bbox"),
        "key": _text(_get(obj, "key")),
        "face_side": face_side if face_side is not None else 0.0,
        "original_id": _text(_get(obj, "original_id", "observation_id")),
    }


def _same_frame_key(a_key: str, b_key: str) -> bool:
    if not a_key or not b_key:
        return False
    pa, pb = a_key.split(":"), b_key.split(":")
    if len(pa) < 2 or len(pb) < 2:
        return False
    return pa[0] == pb[0] and pa[1] == pb[1]


def simultaneous_separated_bodies(
    a: Any,
    b: Any,
    policy: CorroborationPolicy,
) -> bool:
    """True si ``a`` y ``b`` son dos cuerpos a la vez en la MISMA cámara.

    Exige misma cámara no vacía, simultaneidad (misma clave de fotograma o
    ``|Δt| <= same_frame_dt_s``) y cajas claramente separadas (distancia
    relativa > ``max_dist_side`` e IoU < ``min_iou``). Si falta geometría o no
    es concluyente devuelve ``False``: no se bloquea sin prueba física.
    """
    fa, fb = _body_fields(a), _body_fields(b)
    if not fa["camera_id"] or fa["camera_id"] != fb["camera_id"]:
        return False
    if fa["bbox"] is None or fb["bbox"] is None:
        return False
    if not _same_frame_key(fa["key"], fb["key"]):
        if fa["ts"] is None or fb["ts"] is None:
            return False
        if abs(fa["ts"] - fb["ts"]) > float(policy.same_frame_dt_s):
            return False
    from motor.core.continuity import bbox_geometry  # pura, sin I/O

    dist, iou, side = bbox_geometry(fa["bbox"], fb["bbox"])
    if side <= 0.0:
        side = max(float(fa["face_side"]), float(fb["face_side"]))
    if side <= 0.0 or not math.isfinite(dist):
        return False
    return bool(
        dist > float(policy.max_dist_side) * side
        and iou < float(policy.min_iou)
    )


# ---------------------------------------------------------------------------
# Evaluación pura
# ---------------------------------------------------------------------------

def _validate_policy(policy: CorroborationPolicy) -> bool:
    if not isinstance(policy, CorroborationPolicy):
        return False
    if policy.metric not in SUPPORTED_METRICS:
        return False
    if policy.descriptor_version not in SUPPORTED_DESCRIPTOR_VERSIONS:
        return False
    vals = [
        _finite(policy.min_similarity), _finite(policy.min_margin),
        _finite(policy.band_min), _finite(policy.band_max),
        _finite(policy.gray_low), _finite(policy.veto_conf),
        _finite(policy.facial_margin_min), _finite(policy.max_anchor_age_s),
        _finite(policy.min_freshness), _finite(policy.same_frame_dt_s),
        _finite(policy.max_dist_side), _finite(policy.min_iou),
    ]
    if any(v is None for v in vals):
        return False
    if float(policy.band_min) >= float(policy.band_max):
        return False
    if not (-1.0 <= float(policy.min_similarity) <= 1.0):
        return False
    if float(policy.min_margin) < 0.0:
        return False
    if not (0.0 <= float(policy.veto_conf) <= 1.0):
        return False
    if float(policy.facial_margin_min) < 0.0:
        return False
    if float(policy.max_anchor_age_s) < 0.0:
        return False
    if not (0.0 <= float(policy.min_freshness) <= 1.0):
        return False
    if float(policy.same_frame_dt_s) < 0.0:
        return False
    if float(policy.max_dist_side) < 0.0 or float(policy.min_iou) < 0.0:
        return False
    return True


def _decision(
    decision: str,
    reason: str,
    detail: dict,
) -> ContextualDecision:
    return ContextualDecision(
        decision=decision,
        allowed=decision == D_CORROBORATED,
        reason=reason,
        detail=detail,
    )


def _facial_view(facial: Any) -> FacialEvidence | None:
    if facial is None:
        return None
    if isinstance(facial, FacialEvidence):
        return facial
    if isinstance(facial, Mapping):
        raw_layers = facial.get("contradiction_layers") or ()
        layers = []
        for item in raw_layers:
            try:
                if isinstance(item, Mapping):
                    s, c = item.get("score"), item.get("confidence")
                else:
                    s, c = item[0], item[1]
                fs, fc = _finite(s), _finite(c)
                if fs is not None and fc is not None:
                    layers.append((fs, fc))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        return FacialEvidence(
            candidate_person_id=_get(
                facial, "candidate_person_id", "person_id", "candidate_id"),
            score=_finite(facial.get("score")),
            second_score=_finite(facial.get("second_score")),
            second_person_id=_get(
                facial, "second_person_id", "second_id"),
            strong_contradiction=bool(facial.get("strong_contradiction", False)),
            contradiction_layers=tuple(layers),
        )
    return None


def _strong_contradiction(facial: FacialEvidence, policy: CorroborationPolicy) -> bool:
    if bool(facial.strong_contradiction):
        return True
    for pair in facial.contradiction_layers or ():
        try:
            s, c = pair[0], pair[1]
            fs, fc = _finite(s), _finite(c)
        except (TypeError, ValueError, IndexError):
            continue
        if fs is None or fc is None:
            continue
        if fs < float(policy.gray_low) and fc >= float(policy.veto_conf):
            return True
    return False


def _anchor_fields(anchor: Any) -> dict:
    torso = _get(anchor, "torso")
    return {
        "person_id": _text(_get(anchor, "person_id", "identity_id")),
        "observation_id": _text(_get(
            anchor, "observation_id", "original_id", "source_observation_id")),
        "camera_id": _text(_get(anchor, "camera_id")),
        "ts": _finite(_get(anchor, "ts", "capture_ts")),
        "torso": torso,
        "verified_facial": bool(_get(anchor, "verified_facial", default=False)),
        "facial_score": _finite(_get(anchor, "facial_score")),
    }


def corroborate_context(
    query: Any,
    facial: Any,
    anchors: Sequence[Any] | None,
    policy: CorroborationPolicy,
    *,
    other_bodies: Sequence[Any] = (),
) -> ContextualDecision:
    """Evalúa si la ropa corrobora al mismo candidato facial (nunca identifica).

    La guarda física de cuerpos simultáneos y la contradicción facial fuerte se
    aplican primero: son vetos duros que ningún score de ropa puede vencer.
    """
    if not _validate_policy(policy):
        return _decision(D_SIN_SENAL, R_POLICY_INVALID, {
            "metric": getattr(policy, "metric", None),
            "descriptor_version": getattr(policy, "descriptor_version", None),
        })

    q = _body_fields(query)
    q_torso_raw = _get(query, "torso")
    base_detail: dict[str, Any] = {
        "metric": policy.metric,
        "descriptor_version": policy.descriptor_version,
        "band": [float(policy.band_min), float(policy.band_max)],
        "query_original_id": q["original_id"],
        "may_create_identity": False,
        "may_elevate_embedding": False,
        "vetoes": [],
        "anchor_rejections": [],
    }

    # 1) Veto físico prioritario: dos cuerpos simultáneos separados.
    for idx, other in enumerate(other_bodies or ()):
        ob = _body_fields(other)
        if (q["original_id"] and ob["original_id"]
                and q["original_id"] == ob["original_id"]):
            continue
        if simultaneous_separated_bodies(query, other, policy):
            base_detail["vetoes"].append(R_BODIES_SIMULTANEOUS)
            base_detail["other_body_index"] = idx
            return _decision(D_VETO, R_BODIES_SIMULTANEOUS, base_detail)

    # 2) Evidencia facial y vetos/banda existente.
    fv = _facial_view(facial)
    if fv is None:
        return _decision(D_SIN_SENAL, R_NO_FACIAL_SCORE, base_detail)
    base_detail["facial_candidate"] = fv.candidate_person_id
    base_detail["facial_score"] = _finite(fv.score)

    if _strong_contradiction(fv, policy):
        base_detail["vetoes"].append(R_FACIAL_CONTRADICTION)
        return _decision(D_VETO, R_FACIAL_CONTRADICTION, base_detail)

    if not _text(fv.candidate_person_id):
        return _decision(D_SIN_SENAL, R_NO_FACIAL_CANDIDATE, base_detail)
    score = _finite(fv.score)
    if score is None:
        return _decision(D_SIN_SENAL, R_NO_FACIAL_SCORE, base_detail)
    if score < float(policy.band_min):
        return _decision(D_SIN_SENAL, R_BAND_LOW, base_detail)
    if score >= float(policy.band_max):
        return _decision(D_NO_CORROBORA, R_BAND_HIGH, base_detail)
    second = _finite(fv.second_score)
    if second is not None and (score - second) < float(policy.facial_margin_min):
        return _decision(D_NO_CORROBORA, R_FACIAL_AMBIGUOUS, base_detail)

    # 3) Descriptor del candidato (ausencia/versión usable = sin señal).
    query_torso = _torso_view(q_torso_raw)
    if query_torso is None or query_torso.values is None:
        return _decision(D_SIN_SENAL, R_DESCRIPTOR_MISSING, base_detail)
    if _torso_unusable(query_torso):
        return _decision(D_SIN_SENAL, R_DESCRIPTOR_UNUSABLE, base_detail)
    # Valida descriptor del query una vez con la métrica de la política.
    _, q_reason = similarity_with_version(
        query_torso, query_torso, policy)
    if q_reason != "ok":
        # La similitud consigo mismo puede fallar por descriptor/métrica/versión.
        decision = D_SIN_SENAL if q_reason in {
            R_DESCRIPTOR_MISSING, R_DESCRIPTOR_INVALID,
            R_DESCRIPTOR_UNUSABLE, R_DESCRIPTOR_INCOMPATIBLE,
            R_METRIC_INCOMPATIBLE, R_METRIC_UNSUPPORTED,
        } else D_NO_CORROBORA
        return _decision(decision, q_reason, base_detail)

    # 4) Anclas seguras, misma cámara, frescura al capture_ts y ganador claro.
    anchor_list = list(anchors or [])
    if not anchor_list:
        return _decision(D_SIN_SENAL, R_NO_ANCHOR, base_detail)
    q_ts = q["ts"]
    if q_ts is None:
        return _decision(D_SIN_SENAL, R_TIME_INVALID, base_detail)
    base_detail["capture_ts"] = q_ts

    # Orden canónico de anclas para que empates/errores sean deterministas.
    def _anchor_sort_key(a: Any):
        f = _anchor_fields(a)
        return (f["person_id"], f["observation_id"],
                f["ts"] if f["ts"] is not None else -1.0,
                f["camera_id"])
    try:
        anchor_list.sort(key=_anchor_sort_key)
    except Exception:  # noqa: BLE001 — objetos raros degradan a orden de entrada
        pass

    rejections: list[dict] = []
    best_by_person: dict[str, dict] = {}
    metric_error: str | None = None
    for anchor in anchor_list:
        af = _anchor_fields(anchor)
        pid = af["person_id"]
        oid = af["observation_id"]

        def _reject(reason: str) -> None:
            rejections.append({
                "person_id": pid, "observation_id": oid, "reason": reason})

        if not pid or not oid:
            _reject(R_NO_SAFE_ANCHOR)
            continue
        if not af["verified_facial"] or af["facial_score"] is None \
                or af["facial_score"] < float(policy.band_max):
            _reject(R_NO_SAFE_ANCHOR)
            continue
        if policy.same_camera:
            if not q["camera_id"] or not af["camera_id"]:
                _reject(R_CAMERA_UNKNOWN)
                continue
            if q["camera_id"] != af["camera_id"]:
                _reject(R_CAMERA_DIFF)
                continue
        if q["original_id"] and oid == q["original_id"]:
            _reject(R_ANCHOR_SAME_ASSUMPTION)
            continue
        anchor_ts = af["ts"]
        if anchor_ts is None:
            _reject(R_TIME_INVALID)
            continue
        if anchor_ts >= q_ts:
            _reject(R_ANCHOR_NOT_PRIOR)
            continue
        age_s = q_ts - anchor_ts
        max_age = float(policy.max_anchor_age_s)
        if max_age > 0.0:
            if age_s > max_age:
                _reject(R_ANCHOR_STALE)
                continue
            freshness = max(0.0, 1.0 - (age_s / max_age))
        else:
            freshness = 1.0
        if freshness < float(policy.min_freshness):
            _reject(R_ANCHOR_STALE)
            continue
        if af["torso"] is None:
            _reject(R_DESCRIPTOR_MISSING)
            continue
        sim, sim_reason = similarity_with_version(
            query_torso, af["torso"], policy)
        if sim is None:
            if sim_reason in {
                R_METRIC_INCOMPATIBLE, R_METRIC_UNSUPPORTED,
                R_DESCRIPTOR_INCOMPATIBLE,
            }:
                metric_error = sim_reason
            _reject(sim_reason)
            continue
        current = best_by_person.get(pid)
        candidate = {
            "person_id": pid,
            "score": sim,
            "anchor_observation_id": oid,
            "anchor_age_s": age_s,
            "freshness": freshness,
            "camera_id": af["camera_id"],
        }
        if current is None or sim > current["score"] + 1e-12:
            best_by_person[pid] = candidate
        elif abs(sim - current["score"]) <= 1e-12:
            # Empate dentro de la misma persona: desempate estable.
            if (oid, af["camera_id"]) < (
                    current["anchor_observation_id"], current["camera_id"]):
                best_by_person[pid] = candidate

    base_detail["anchor_rejections"] = rejections
    if not best_by_person:
        if metric_error:
            return _decision(D_SIN_SENAL, metric_error, base_detail)
        if rejections:
            reasons = sorted({r["reason"] for r in rejections})
            reason = reasons[0] if len(reasons) == 1 else R_NO_SAFE_ANCHOR
            dec = D_NO_CORROBORA
            if reason in {
                R_DESCRIPTOR_MISSING, R_DESCRIPTOR_INVALID,
                R_DESCRIPTOR_UNUSABLE, R_ANCHOR_STALE,
                R_ANCHOR_NOT_PRIOR, R_ANCHOR_SAME_ASSUMPTION,
                R_TIME_INVALID,
            }:
                dec = D_SIN_SENAL
            return _decision(dec, reason, base_detail)
        return _decision(D_SIN_SENAL, R_NO_SAFE_ANCHOR, base_detail)

    ranked = sorted(
        best_by_person.values(),
        key=lambda item: (-item["score"], item["person_id"]),
    )
    top = ranked[0]
    second_ctx = ranked[1] if len(ranked) > 1 else None
    margin = 1.0 if second_ctx is None else (top["score"] - second_ctx["score"])
    base_detail.update({
        "contextual_person_id": top["person_id"],
        "contextual_score": float(top["score"]),
        "contextual_margin": float(margin),
        "second_contextual_person_id": (
            second_ctx["person_id"] if second_ctx else None),
        "second_contextual_score": (
            float(second_ctx["score"]) if second_ctx else None),
        "anchor_observation_id": top["anchor_observation_id"],
        "anchor_age_s": float(top["anchor_age_s"]),
        "anchor_freshness": float(top["freshness"]),
    })

    if top["score"] < float(policy.min_similarity):
        return _decision(D_NO_CORROBORA, R_SIM_LOW, base_detail)
    if second_ctx is not None and margin < float(policy.min_margin):
        return _decision(D_NO_CORROBORA, R_TIE, base_detail)
    if _text(top["person_id"]) != _text(fv.candidate_person_id):
        # La ropa apunta a otra persona: veto, nunca promedio de scores.
        base_detail["vetoes"].append(R_CANDIDATE_MISMATCH)
        return _decision(D_VETO, R_CANDIDATE_MISMATCH, base_detail)

    return _decision(D_CORROBORATED, R_OK, base_detail)


# Alias con el nombre usado en el plan de tareas.
evaluate_contextual_corroboration = corroborate_context


# ---------------------------------------------------------------------------
# Caso C05 obligatorio — fixture sintética (sin datos reales)
# ---------------------------------------------------------------------------

def _synthetic_torso_descriptor() -> np.ndarray:
    """Descriptor sintético válido (144 dims) para la fixture C05."""
    hist = np.zeros(96, dtype=np.float64)
    hist[10] = 1.0
    grid = np.full(48, 0.5, dtype=np.float64)
    return np.concatenate([hist, grid])


def c05_synthetic_fixture() -> dict[str, Any]:
    """Escenario C05 sintético: dos cajas simultáneas separadas en la misma cámara.

    Reproduce la geometría/decisión del caso C05 sin fotos ni datos reales:
    la ropa (score alto sintético, pista 0,888) sugiere la identidad del ancla,
    pero existe otra detección simultánea separada => veto físico obligatorio.
    """
    descriptor = _synthetic_torso_descriptor()
    camera = "24"
    query_ts = 1_000_000.0
    anchor_ts = query_ts - 1.0
    policy = CorroborationPolicy(
        metric=METRIC_HIST_GRID_V1,
        min_similarity=0.80,
        min_margin=0.05,
        band_min=0.48,
        band_max=0.55,
        descriptor_version=DESCRIPTOR_TORSO_HSV_GRID_V1,
    )
    query = CandidateObservation(
        camera_id=camera,
        capture_ts=query_ts,
        bbox=(100.0, 100.0, 116.0, 133.0),
        key="c05-sintetico:0:0",
        face_side=33.0,
        original_id="c05-query-sintetico",
        torso=TorsoObservation(
            values=descriptor,
            descriptor_version=DESCRIPTOR_TORSO_HSV_GRID_V1,
            metric=METRIC_HIST_GRID_V1,
            ts=query_ts,
            camera_id=camera,
            observation_id="c05-query-sintetico",
        ),
    )
    other = CandidateObservation(
        camera_id=camera,
        capture_ts=query_ts,
        bbox=(500.0, 100.0, 516.0, 133.0),
        key="c05-sintetico:0:1",
        face_side=33.0,
        original_id="c05-otro-sintetico",
    )
    anchor = AppearanceAnchor(
        person_id="persona_sintetica_c05",
        observation_id="c05-ancla-sintetica",
        camera_id=camera,
        ts=anchor_ts,
        torso=TorsoObservation(
            values=descriptor,
            descriptor_version=DESCRIPTOR_TORSO_HSV_GRID_V1,
            metric=METRIC_HIST_GRID_V1,
            ts=anchor_ts,
            camera_id=camera,
            observation_id="c05-ancla-sintetica",
        ),
        verified_facial=True,
        facial_score=0.90,
    )
    facial = FacialEvidence(
        candidate_person_id="persona_sintetica_c05",
        score=0.3939,
    )
    return {
        "synthetic": True,
        "clothing_score_hint": C05_SYNTHETIC_CLOTHING_SCORE,
        "query": query,
        "facial": facial,
        "anchors": [anchor],
        "other_bodies": [other],
        "policy": policy,
    }


def evaluate_c05_separated_bodies() -> ContextualDecision:
    """Evalúa la fixture C05: debe devolver veto por cuerpos simultáneos."""
    fixture = c05_synthetic_fixture()
    return corroborate_context(
        fixture["query"],
        fixture["facial"],
        fixture["anchors"],
        fixture["policy"],
        other_bodies=fixture["other_bodies"],
    )
