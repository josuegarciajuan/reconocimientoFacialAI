"""Política pura de elegibilidad para el rescate multiframe (V3/F11B).

Fuente única de verdad para decidir si un pase descartado/diferido puede
enviarse a la cola de rescate. No importa el worker ni toca disco: recibe
configuración/observación/material y devuelve una decisión determinista.

Reglas del contrato F11A §6:
- Motivos *discard* elegibles: ``small_face``, ``low_sharpness``,
  ``low_det_score``, ``low_faceness``.
- Motivos *defer* de calidad elegibles (F11A C3): ``accumulating``,
  ``candidate_pending``, ``small_face_existing``. El sufijo ``:n`` se
  normaliza (``accumulating:3`` -> ``accumulating``).
- Se exige ``obs.embedding`` no nulo y al menos ``min_frames`` recortes
  válidos (crop >=16 px y kps (N,2) finitos). El mínimo efectivo nunca es
  menor que 1. V4/S14 admite trabajo desde 1 recorte válido (conservando el
  mejor original) y la fusión multiframe exige >=3 recortes compatibles de la
  misma pista/evento (tope 4).
- La guarda de carga es **relativa** (``loadavg1 / cpu_count``); ``<= 0`` la
  desactiva. Nunca se usa un umbral absoluto tipo loadavg > 6.0.
- La pausa por breaker, el governor F2 y la idempotencia de la cola se
  evalúan en ``evaluate_request`` con causas explícitas (nada de returns
  silenciosos).
"""
from __future__ import annotations

import dataclasses
import os
from typing import Any, Iterable

# Motivos de descarte que el rescate puede intentar recuperar.
DISCARD_REASONS = frozenset({
    "small_face", "low_sharpness", "low_det_score", "low_faceness",
})
# Motivos de diferido de calidad (identity_service) que también son elegibles.
# `gray_pending` y `low_faceness_pending_improvement` son evidencia facial real
# que puede mejorar con otros originales; su elegibilidad es SOLO para recuperar
# evidencia, nunca para relajar las puertas de identidad.
DEFER_REASONS = frozenset({
    "accumulating", "candidate_pending", "small_face_existing",
    "gray_pending", "low_faceness_pending_improvement",
})
RESCUE_REASONS = DISCARD_REASONS | DEFER_REASONS

# Causas de salida del embudo (skipped) y del resultado de la tarea (rejected).
SKIPPED_CAUSES = (
    "disabled", "reason_not_eligible", "no_embedding", "no_material",
    "low_material", "ttl", "bad_crop", "no_kps", "hq_off",
    "duplicate_session", "duplicate_evt", "breaker_paused", "load",
    "governor", "queue_full", "bad_request",
)
REJECTED_CAUSES = (
    "low_cos", "no_embs", "low_score", "margin", "stale",
    "sink:error", "sink:no_crop", "sink:not_kept", "sink:noop",
    "exception", "ttl",
)

MIN_CROP_SIDE = 16
MAX_SESSIONS = 256
MAX_FRAMES = 4


def _env_raw(name: str):
    """Compatibilidad: valor crudo con precedencia entorno > `.env`."""
    from motor.core.env import lookup_pref
    return lookup_pref(None, name)[0]


def env_bool(name: str, default: bool) -> bool:
    """Booleano env-first con política explícita: inválido -> default."""
    from motor.core.env import get_bool_pref
    return get_bool_pref(None, name, bool(default))


def env_int(name: str, default: int) -> int:
    """Entero env-first con política explícita: inválido -> default."""
    from motor.core.env import get_int_pref
    return get_int_pref(None, name, int(default))


def env_float(name: str, default: float) -> float:
    """Float env-first con política explícita: inválido -> default."""
    from motor.core.env import get_float_pref
    return get_float_pref(None, name, float(default))


# Familia completa de flags de rescate (para el informe de efectivos).
RESCUE_FLAG_SPECS = (
    ("RF_RESCUE", "bool", "rescue_enabled", False),
    ("RF_RESCUE_MIN_FRAMES", "int", "rescue_min_frames", 1),
    ("RF_RESCUE_MIN_COS", "float", "rescue_min_cos", 0.45),
    ("RF_RESCUE_MIN_SCORE", "float", "rescue_min_score", 0.60),
    ("RF_RESCUE_MAX_QUEUE", "int", "rescue_max_queue", 64),
    ("RF_RESCUE_MAX_AGE_S", "float", "rescue_max_age_s", 30.0),
    ("RF_RESCUE_MAX_LOAD", "float", "rescue_max_load", 0.0),
    ("RF_RESCUE_BREAKER_FAILS", "int", "rescue_breaker_fails", 50),
    ("RF_RESCUE_MAX_RETRIES", "int", "rescue_max_retries", 1),
    ("RF_RESCUE_FUSION", "bool", "rescue_fusion", True),
    ("RF_RESCUE_FUSION_MIN_FRAMES", "int", "rescue_fusion_min_frames", 3),
    ("RF_RESCUE_FUSION_MAX_RESIDUAL", "float",
     "rescue_fusion_max_residual", 0.35),
    ("RF_RESCUE_FUSION_MIN_CORR", "float", "rescue_fusion_min_corr", 0.25),
)


def effective_flags(cfg: Any = None) -> dict:
    """Mapa de flags RF_RESCUE* efectivos con su fuente (sin datos de entorno).

    Fuente ``environ`` / ``dotenv`` si el flag está definido; ``cfg`` si solo
    existe en la configuración ya construida; ``default`` si no hay valor.
    Un valor inválido se reporta con ``invalid: true`` y su default aplicado.
    """
    from motor.core.env import describe_pref, lookup_pref
    out: dict = {}
    for key, kind, attr, default in RESCUE_FLAG_SPECS:
        base = default
        if cfg is not None and attr:
            base = getattr(cfg, attr, default)
        raw, _source = lookup_pref(None, key)
        if raw is None:
            entry = {
                "value": base,
                "source": "cfg" if (cfg is not None and attr) else "default",
            }
        else:
            entry = describe_pref(None, key, kind, base)
            entry["value"] = _cast_flag(entry.get("value"), kind)
        out[key] = entry
    return out


def _cast_flag(value, kind: str):
    try:
        if kind == "bool":
            return bool(value)
        if kind == "int":
            return int(value)
        return float(value)
    except (TypeError, ValueError):
        return value


def normalize_reason(reason: Any) -> str:
    """Normaliza el motivo: minúsculas, sin espacios y sin sufijo ``:n``."""
    s = str(reason or "").strip().lower()
    if ":" in s:
        s = s.split(":", 1)[0].strip()
    return s


def reason_allowed(reason: Any) -> bool:
    """True si el motivo normalizado pertenece a la allowlist de rescate."""
    return normalize_reason(reason) in RESCUE_REASONS


rescue_reason_allowed = reason_allowed


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def material_parts(frame: Any) -> tuple[Any, Any, Any]:
    """Extrae ``(crop, kps, ts)`` de tupla/lista, dict o dataclass."""
    if isinstance(frame, (tuple, list)):
        crop = frame[0] if len(frame) > 0 else None
        kps = frame[1] if len(frame) > 1 else None
        ts = frame[2] if len(frame) > 2 else None
        return crop, kps, ts
    if isinstance(frame, dict):
        return frame.get("crop"), frame.get("kps"), frame.get("ts")
    return (getattr(frame, "crop", None), getattr(frame, "kps", None),
            getattr(frame, "ts", None))


def validate_frame(frame: Any, *, min_side: int = MIN_CROP_SIDE
                   ) -> tuple[bool, str]:
    """Valida un recorte de material. Devuelve ``(ok, cause)``."""
    crop, kps, _ts = material_parts(frame)
    if crop is None or not hasattr(crop, "shape"):
        return False, "bad_crop"
    try:
        shape = tuple(crop.shape)
    except Exception:  # noqa: BLE001
        return False, "bad_crop"
    if len(shape) < 2:
        return False, "bad_crop"
    h, w = int(shape[0]), int(shape[1])
    if h <= 0 or w <= 0 or min(h, w) < int(min_side):
        return False, "bad_crop"
    if kps is None:
        return False, "no_kps"
    try:
        import numpy as np
        arr = np.asarray(kps, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[1] != 2 or arr.shape[0] < 2:
            return False, "no_kps"
        if arr.size and not bool(np.all(np.isfinite(arr))):
            return False, "no_kps"
    except Exception:  # noqa: BLE001
        return False, "no_kps"
    return True, ""


def _frame_ts(frame: Any) -> float | None:
    _crop, _kps, ts = material_parts(frame)
    if ts is None:
        return None
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


@dataclasses.dataclass
class MaterialSelection:
    """Resultado de filtrar/validar la lista de recortes de una pista."""

    valid: list = dataclasses.field(default_factory=list)
    bad_crop: int = 0
    no_kps: int = 0
    ttl: int = 0
    raw_count: int = 0

    @property
    def cause_if_empty(self) -> str:
        if self.raw_count <= 0:
            return "no_material"
        if self.valid:
            return ""
        if self.ttl and not (self.bad_crop or self.no_kps):
            return "ttl"
        if self.bad_crop:
            return "bad_crop"
        if self.no_kps:
            return "no_kps"
        return "no_material"


def select_material(material: Iterable[Any] | None, *,
                    now: float | None = None,
                    max_age_s: float = 30.0,
                    max_frames: int = MAX_FRAMES,
                    min_side: int = MIN_CROP_SIDE) -> MaterialSelection:
    """Valida y filtra por TTL los recortes del material de rescate."""
    sel = MaterialSelection()
    try:
        raw = list(material or ())
    except TypeError:
        raw = []
    sel.raw_count = len(raw)
    limit = max(1, int(max_frames or MAX_FRAMES))
    age = float(max_age_s or 0.0)
    current = None
    if age > 0.0:
        current = float(now) if now is not None else None
    for frame in raw:
        ok, cause = validate_frame(frame, min_side=min_side)
        if not ok:
            if cause == "bad_crop":
                sel.bad_crop += 1
            else:
                sel.no_kps += 1
            continue
        if age > 0.0 and current is not None:
            ts = _frame_ts(frame)
            if ts is not None and (current - ts) > age:
                sel.ttl += 1
                continue
        if len(sel.valid) < limit:
            sel.valid.append(frame)
    return sel


def resolve_enabled(cfg: Any = None, enabled: bool | None = None) -> bool:
    if enabled is not None:
        return bool(enabled)
    # Precedencia entorno de proceso > `.env` > cfg/default. Un valor inválido
    # aplica el default (off si no hay cfg) y no se interpreta como True.
    from motor.core.env import resolve_pref
    fallback = bool(getattr(cfg, "rescue_enabled", False)) if cfg is not None else False
    value, _source, _valid = resolve_pref(None, "RF_RESCUE", "bool", fallback)
    return bool(value)


def resolve_min_frames(cfg: Any = None, min_frames: int | None = None) -> int:
    """Mínimo efectivo de recortes para encolar (nunca un piso duro 2)."""
    if min_frames is None:
        min_frames = getattr(cfg, "rescue_min_frames", 1) if cfg else 1
    try:
        value = int(min_frames)
    except (TypeError, ValueError):
        value = 1
    return max(1, value)


def resolve_max_age(cfg: Any = None, max_age_s: float | None = None) -> float:
    if max_age_s is None:
        max_age_s = getattr(cfg, "rescue_max_age_s", 30.0) if cfg else 30.0
    try:
        return max(0.0, float(max_age_s))
    except (TypeError, ValueError):
        return 0.0


def load_ratio(load1: float | None, cpu_count: int | None = None) -> float:
    """Ratio relativo de carga ``loadavg1 / cpu_count`` (>=0)."""
    try:
        load = max(0.0, float(load1 or 0.0))
    except (TypeError, ValueError):
        return 0.0
    try:
        cpus = int(cpu_count) if cpu_count is not None else int(os.cpu_count() or 1)
    except (TypeError, ValueError):
        cpus = 1
    return load / float(max(1, cpus))


def load_exceeded(load1: float | None, cpu_count: int | None,
                  max_load: float | None) -> bool:
    """Guarda de carga relativa; ``max_load <= 0`` la desactiva."""
    try:
        threshold = float(max_load or 0.0)
    except (TypeError, ValueError):
        threshold = 0.0
    if threshold <= 0.0:
        return False
    if load1 is None:
        return False
    return load_ratio(load1, cpu_count) > threshold


def current_load1() -> float | None:
    try:
        return float(os.getloadavg()[0])
    except Exception:  # noqa: BLE001
        return None


def resolve_max_load(cfg: Any = None, max_load: float | None = None) -> float:
    """Umbral relativo efectivo (``loadavg1 / cpu_count``).

    ``<= 0`` desactiva la guarda. El valor legado ``6.0`` (que era un umbral
    ABSOLUTO sobre loadavg y bloqueaba hosts con carga base alta como mail,
    loadavg ~67) se interpreta como guarda desactivada; para activar la guarda
    relativa se configura un ratio explícito menor (p. ej. 0.8–2.0).
    """
    if max_load is None:
        from motor.core.env import resolve_pref
        fallback = getattr(cfg, "rescue_max_load", 0.0) if cfg else 0.0
        max_load, _source, _valid = resolve_pref(
            None, "RF_RESCUE_MAX_LOAD", "float", fallback)
    try:
        threshold = float(max_load or 0.0)
    except (TypeError, ValueError):
        threshold = 0.0
    if threshold <= 0.0 or threshold >= 6.0:
        return 0.0
    return threshold


_UNSET = object()


def rescue_eligible(reason: Any, obs: Any = _UNSET, material: Any = _UNSET,
                    *, cfg: Any = None, enabled: bool | None = None,
                    now: float | None = None, max_age_s: float | None = None,
                    min_frames: int | None = None,
                    min_side: int = MIN_CROP_SIDE,
                    max_frames: int = MAX_FRAMES) -> bool:
    """Predicado de elegibilidad (fuente única, pura y determinista).

    Exige master flag, motivo permitido, embedding presente y al menos
    ``min_frames`` recortes válidos (crop/kps vigentes por TTL). Si se omite
    ``obs``/``material`` (sentinel) se evalúa solo lo aportado, lo que permite
    reutilizar el predicado para tablas de motivos; si se pasan explícitamente
    (incluido ``None``) se aplican las condiciones del contrato.
    """
    if not resolve_enabled(cfg, enabled):
        return False
    if not reason_allowed(reason):
        return False
    if obs is not _UNSET:
        if obs is None or _get(obs, "embedding", None) is None:
            return False
    if material is not _UNSET:
        age = resolve_max_age(cfg, max_age_s)
        min_n = resolve_min_frames(cfg, min_frames)
        sel = select_material(material, now=now, max_age_s=age,
                              max_frames=max_frames, min_side=min_side)
        if len(sel.valid) < min_n:
            return False
    return True


@dataclasses.dataclass
class PolicyResult:
    eligible: bool
    cause: str = ""
    normalized_reason: str = ""
    material: tuple = ()
    info: dict = dataclasses.field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.eligible)


def evaluate_request(reason: Any, *, cfg: Any = None, obs: Any = None,
                     material: Any = None, session_key: str = "",
                     event_id: str = "", enabled: bool | None = None,
                     now: float | None = None,
                     max_age_s: float | None = None,
                     min_frames: int | None = None,
                     min_side: int = MIN_CROP_SIDE,
                     max_frames: int = MAX_FRAMES,
                     paused_until: float = 0.0,
                     governor_ok: bool = True,
                     already_seen: bool = False,
                     load1: float | None = None,
                     cpu_count: int | None = None,
                     max_load: float | None = None) -> PolicyResult:
    """Evalúa una petición completa y devuelve la causa exacta de skip."""
    norm = normalize_reason(reason)
    info: dict = {"raw_reason": str(reason or "")}
    if not resolve_enabled(cfg, enabled):
        return PolicyResult(False, "disabled", norm, (), info)
    if not session_key:
        return PolicyResult(False, "bad_request", norm, (), info)
    if norm not in RESCUE_REASONS:
        return PolicyResult(False, "reason_not_eligible", norm, (), info)
    if obs is None or _get(obs, "embedding", None) is None:
        return PolicyResult(False, "no_embedding", norm, (), info)

    age = resolve_max_age(cfg, max_age_s)
    min_n = resolve_min_frames(cfg, min_frames)
    sel = select_material(material, now=now, max_age_s=age,
                          max_frames=max_frames, min_side=min_side)
    info["material_valid"] = len(sel.valid)
    info["material_ttl"] = sel.ttl
    if not sel.valid:
        return PolicyResult(False, sel.cause_if_empty, norm, (), info)
    if len(sel.valid) < min_n:
        return PolicyResult(False, "low_material", norm, tuple(sel.valid),
                            info)

    if already_seen:
        return PolicyResult(False, "duplicate_session", norm,
                            tuple(sel.valid), info)
    try:
        if now is not None and float(paused_until or 0.0) > float(now):
            return PolicyResult(False, "breaker_paused", norm,
                                tuple(sel.valid), info)
    except (TypeError, ValueError):
        pass
    if not governor_ok:
        return PolicyResult(False, "governor", norm, tuple(sel.valid), info)

    threshold = resolve_max_load(cfg, max_load)
    if threshold > 0.0:
        l1 = current_load1() if load1 is None else float(load1)
        if load_exceeded(l1, cpu_count, threshold):
            info["load_ratio"] = round(load_ratio(l1, cpu_count), 4)
            return PolicyResult(False, "load", norm, tuple(sel.valid), info)

    return PolicyResult(True, "", norm, tuple(sel.valid), info)


@dataclasses.dataclass
class RescueRequest:
    """Entrada inmutable al rescate (contrato F11A §6)."""

    generation: str
    session_key: str
    event_id: str = ""
    camera_id: str = ""
    local_id: int = 1
    frame_idx: int = 0
    ts: float = 0.0
    reason: str = ""
    obs: Any = None
    material: list = dataclasses.field(default_factory=list)
    meta: dict = dataclasses.field(default_factory=dict)

    @property
    def evidence_id(self) -> str:
        generation = str(self.generation or "")
        session = str(self.session_key or "")
        return f"{generation}:{session}"

    def normalized_reason(self) -> str:
        return normalize_reason(self.reason)


def select_material_diverse(material: Iterable[Any] | None, *,
                             max_frames: int = MAX_FRAMES) -> list:
    """Conserva hasta ``max_frames`` recortes diversos y nunca los primeros 4.

    No se usa una métrica de identidad para elegir material. La prioridad es
    tamaño del recorte (más detalle potencial) y después cercanía temporal;
    se evita quedarse con una ráfaga de fotogramas casi idénticos.
    """
    frames = list(material or [])
    limit = max(1, int(max_frames))
    if len(frames) <= limit:
        return frames

    def _key(item):
        crop, _kps, ts = material_parts(item)
        try:
            shape = getattr(crop, "shape", (0, 0))
            area = int(shape[0]) * int(shape[1])
        except Exception:  # noqa: BLE001
            area = 0
        return (area, float(ts or 0.0))

    chosen: list = []
    remaining = list(frames)
    while remaining and len(chosen) < limit:
        diverse = []
        for item in remaining:
            _c, _k, ts = material_parts(item)
            try:
                ts_f = float(ts or 0.0)
            except (TypeError, ValueError):
                ts_f = 0.0
            if not chosen or all(
                    abs(ts_f - float(material_parts(c)[2] or 0.0)) >= 0.15
                    for c in chosen):
                diverse.append(item)
        pool = diverse or remaining
        best = max(pool, key=_key)
        chosen.append(best)
        for idx, item in enumerate(remaining):
            if item is best:
                remaining.pop(idx)
                break
    return sorted(chosen, key=lambda item: float(material_parts(item)[2] or 0.0))


def copy_material(material: Iterable[Any] | None, *,
                  max_frames: int = MAX_FRAMES,
                  now: float | None = None,
                  max_age_s: float = 0.0) -> list:
    """Copia recortes/kps al encolar; nunca referencia buffers vivos."""
    out: list = []
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        np = None
    sel = select_material(material, now=now, max_age_s=max_age_s,
                          max_frames=max_frames)
    for frame in sel.valid:
        crop, kps, ts = material_parts(frame)
        try:
            crop_c = crop.copy()
        except Exception:  # noqa: BLE001
            crop_c = crop
        if np is not None:
            try:
                kps_c = np.asarray(kps, dtype=np.float32).copy()
            except Exception:  # noqa: BLE001
                kps_c = kps
        else:
            kps_c = kps
        out.append((crop_c, kps_c, float(ts or 0.0)))
    return out


def make_request(*, generation: str, session_key: str, event_id: str = "",
                 camera_id: str = "", local_id: int = 1, frame_idx: int = 0,
                 ts: float = 0.0, reason: Any = "", obs: Any = None,
                 material: Iterable[Any] | None = None,
                 meta: dict | None = None, max_frames: int = MAX_FRAMES,
                 now: float | None = None,
                 max_age_s: float = 0.0) -> RescueRequest:
    """Construye una ``RescueRequest`` normalizando motivo y copiando material."""
    return RescueRequest(
        generation=str(generation or ""),
        session_key=str(session_key or ""),
        event_id=str(event_id or ""),
        camera_id=str(camera_id or ""),
        local_id=int(local_id or 0),
        frame_idx=int(frame_idx or 0),
        ts=float(ts or 0.0),
        reason=normalize_reason(reason),
        obs=obs,
        material=copy_material(material, max_frames=max_frames, now=now,
                               max_age_s=max_age_s),
        meta=dict(meta or {}),
    )
