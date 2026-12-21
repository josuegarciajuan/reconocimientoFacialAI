"""Perfiles de percepcion versionados y evaluacion honesta de cumplimiento.

Un perfil declara que necesita una aplicacion (FPS de entrada y de percepcion,
latencia, cobertura, calidad, capacidades obligatorias/opcionales, hardware).
``evaluate_profile`` devuelve un veredicto con los motivos exactos de
incumplimiento. Nunca se ajustan umbrales para 'aprobar': si el hardware o la
fuente no llegan, se cuantifica la diferencia.

Los perfiles se pueden cargar desde JSON sin modificar el motor
(``load_profile`` / ``load_profile_dir``).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional

DEFAULT_PROFILES: dict[str, dict] = {
    "GENERAL_REALTIME": {
        "id": "GENERAL_REALTIME", "version": "general-realtime/1",
        "description": "Percepcion visual general en tiempo real.",
        "input_fps_target": 30.0, "input_fps_min": 20.0,
        "perception_fps_target": 30.0, "perception_fps_min": 20.0,
        "resolution_target": [640, 480], "resolution_min": [320, 240],
        "max_p95_ms": 100.0, "max_p99_ms": 150.0, "max_ms": 400.0,
        "max_age_ms": 300.0, "max_gap_ms": 250.0, "min_quality": 0.5,
        "required_capabilities": ["body.pose2d"],
        "optional_capabilities": ["arms"],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "avoid_preprocess_repeat", "use_available_hardware",
            "adapt_input_within_profile", "reduce_optional_capabilities",
            "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 2000.0, "min_rate_hz": 10.0, "max_gap_ms": 250.0, "min_samples": 2},
        "priority": 50, "certifies_realtime": True, "hardware_requirements": {},
    },
    "FAST_GESTURES": {
        "id": "FAST_GESTURES", "version": "fast-gestures/1",
        "description": "Gestos rapidos: objetivo 30-60 FPS y p95 <= 80 ms.",
        "input_fps_target": 60.0, "input_fps_min": 30.0,
        "perception_fps_target": 60.0, "perception_fps_min": 30.0,
        "resolution_target": [640, 480], "resolution_min": [320, 240],
        "max_p95_ms": 80.0, "max_p99_ms": 120.0, "max_ms": 300.0,
        "max_age_ms": 150.0, "max_gap_ms": 120.0, "min_quality": 0.5,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": ["arms"],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "reduce_simulation_or_ui_cost",
            "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 1000.0, "min_rate_hz": 20.0, "max_gap_ms": 120.0, "min_samples": 2},
        "priority": 80, "certifies_realtime": True, "hardware_requirements": {},
    },
    "DANCE": {
        "id": "DANCE", "version": "dance/1",
        "description": "Baile y coreografias: 30-60 FPS, p95 <= 80 ms y cobertura para gestos rapidos.",
        "input_fps_target": 60.0, "input_fps_min": 30.0,
        "perception_fps_target": 30.0, "perception_fps_min": 20.0,
        "resolution_target": [640, 480], "resolution_min": [320, 240],
        "max_p95_ms": 80.0, "max_p99_ms": 120.0, "max_ms": 300.0,
        "max_age_ms": 150.0, "max_gap_ms": 120.0, "min_quality": 0.5,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": ["arms"],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "reduce_optional_capabilities",
            "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 4000.0, "min_rate_hz": 20.0, "max_gap_ms": 120.0, "min_samples": 3},
        "priority": 75, "certifies_realtime": True, "hardware_requirements": {},
    },
    "PERSON_TRACKING": {
        "id": "PERSON_TRACKING", "version": "person-tracking/1",
        "description": "Deteccion y seguimiento de personas: 20-30 FPS, p95 <= 150 ms.",
        "input_fps_target": 30.0, "input_fps_min": 20.0,
        "perception_fps_target": 25.0, "perception_fps_min": 15.0,
        "resolution_target": [640, 360], "resolution_min": [320, 240],
        "max_p95_ms": 150.0, "max_p99_ms": 250.0, "max_ms": 600.0,
        "max_age_ms": 400.0, "max_gap_ms": 400.0, "min_quality": 0.4,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": [],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 5000.0, "min_rate_hz": 8.0, "max_gap_ms": 400.0, "min_samples": 2},
        "priority": 40, "certifies_realtime": True, "hardware_requirements": {},
    },
    "OBJECT_INTERACTION": {
        "id": "OBJECT_INTERACTION", "version": "object-interaction/1",
        "description": "Interacciones persona-objeto: 25-30 FPS, p95 <= 100 ms.",
        "input_fps_target": 30.0, "input_fps_min": 25.0,
        "perception_fps_target": 30.0, "perception_fps_min": 25.0,
        "resolution_target": [640, 480], "resolution_min": [640, 360],
        "max_p95_ms": 100.0, "max_p99_ms": 150.0, "max_ms": 400.0,
        "max_age_ms": 300.0, "max_gap_ms": 200.0, "min_quality": 0.5,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": ["objects"],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 6000.0, "min_rate_hz": 15.0, "max_gap_ms": 200.0, "min_samples": 3},
        "priority": 60, "certifies_realtime": True, "hardware_requirements": {},
    },
    "SPORT": {
        "id": "SPORT", "version": "sport/1",
        "description": "Deportes y juegos rapidos: 30-60 FPS, p95 <= 80 ms.",
        "input_fps_target": 60.0, "input_fps_min": 30.0,
        "perception_fps_target": 60.0, "perception_fps_min": 30.0,
        "resolution_target": [640, 480], "resolution_min": [320, 240],
        "max_p95_ms": 80.0, "max_p99_ms": 120.0, "max_ms": 300.0,
        "max_age_ms": 150.0, "max_gap_ms": 120.0, "min_quality": 0.5,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": ["arms"],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 2000.0, "min_rate_hz": 20.0, "max_gap_ms": 120.0, "min_samples": 3},
        "priority": 85, "certifies_realtime": True, "hardware_requirements": {},
    },
    "MOBILE_PERCEPTION": {
        "id": "MOBILE_PERCEPTION", "version": "mobile-perception/1",
        "description": "Plataforma movil: presupuesto configurable segun caso de uso. No certifica seguridad.",
        "input_fps_target": 30.0, "input_fps_min": 10.0,
        "perception_fps_target": 15.0, "perception_fps_min": 5.0,
        "resolution_target": [640, 360], "resolution_min": [160, 120],
        "max_p95_ms": 250.0, "max_p99_ms": 400.0, "max_ms": 1000.0,
        "max_age_ms": 800.0, "max_gap_ms": 800.0, "min_quality": 0.3,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": [],
        "drop_policy": "latest_frame", "degradation_policy": [
            "deduplicate_inference", "reduce_optional_capabilities",
            "reject_new_requests", "declare_insufficient_capacity"],
        "history": {"max_age_ms": 3000.0, "min_rate_hz": 4.0, "max_gap_ms": 800.0, "min_samples": 2},
        "priority": 30, "certifies_realtime": False, "hardware_requirements": {},
    },
    "DIAGNOSTIC": {
        "id": "DIAGNOSTIC", "version": "diagnostic/1",
        "description": "Banco de diagnostico: admite fuentes lentas; no acredita tiempo real.",
        "input_fps_target": 5.0, "input_fps_min": 1.0,
        "perception_fps_target": 5.0, "perception_fps_min": 1.0,
        "resolution_target": [320, 240], "resolution_min": [64, 48],
        "max_p95_ms": None, "max_p99_ms": None, "max_ms": None,
        "max_age_ms": 5000.0, "max_gap_ms": 5000.0, "min_quality": 0.0,
        "required_capabilities": ["body.pose2d"], "optional_capabilities": [],
        "drop_policy": "latest_frame", "degradation_policy": ["declare_insufficient_capacity"],
        "history": {"max_age_ms": 10000.0, "min_rate_hz": 0.5, "max_gap_ms": 5000.0, "min_samples": 1},
        "priority": 10, "certifies_realtime": False, "hardware_requirements": {},
    },
}

PROFILE_IDS = tuple(DEFAULT_PROFILES)

_REQUIRED_KEYS = (
    "id", "version", "input_fps_target", "input_fps_min",
    "perception_fps_target", "perception_fps_min", "max_p95_ms", "max_p99_ms",
    "max_age_ms", "max_gap_ms", "min_quality", "required_capabilities",
    "optional_capabilities", "drop_policy", "degradation_policy", "history",
    "priority", "certifies_realtime",
)
_ALLOWED_KEYS = set(_REQUIRED_KEYS) | {
    "description", "resolution_target", "resolution_min", "max_ms",
    "hardware_requirements", "schema",
}
_HISTORY_KEYS = {"max_age_ms", "min_rate_hz", "max_gap_ms", "min_samples"}


class ProfileError(ValueError):
    """Configuracion de perfil invalida con motivo descriptivo."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _num(d: Mapping, key: str, *, allow_none: bool = False) -> Optional[float]:
    v = d.get(key)
    if v is None:
        if allow_none:
            return None
        raise ProfileError("missing_value", f"falta '{key}'")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ProfileError("bad_type", f"'{key}' debe ser numerico")
    return float(v)


def validate_profile(data: Mapping) -> dict:
    """Valida un perfil. Devuelve una copia normalizada o lanza ProfileError."""
    if not isinstance(data, Mapping):
        raise ProfileError("bad_type", "un perfil debe ser un objeto")
    unknown = set(data) - _ALLOWED_KEYS
    if unknown:
        raise ProfileError("unknown_field", f"campos desconocidos: {sorted(unknown)}")
    for key in _REQUIRED_KEYS:
        if key not in data:
            raise ProfileError("missing_field", f"falta el campo obligatorio '{key}'")
    pid = data["id"]
    if not isinstance(pid, str) or not pid:
        raise ProfileError("bad_id", "'id' debe ser texto no vacio")
    if not isinstance(data["version"], str) or not data["version"]:
        raise ProfileError("bad_version", "'version' debe ser texto no vacio")
    in_target = _num(data, "input_fps_target")
    in_min = _num(data, "input_fps_min")
    pe_target = _num(data, "perception_fps_target")
    pe_min = _num(data, "perception_fps_min")
    p95 = _num(data, "max_p95_ms", allow_none=True)
    p99 = _num(data, "max_p99_ms", allow_none=True)
    max_ms = _num(data, "max_ms", allow_none=True)
    age = _num(data, "max_age_ms")
    gap = _num(data, "max_gap_ms")
    quality = _num(data, "min_quality")
    if in_target <= 0 or in_min <= 0 or pe_target <= 0 or pe_min <= 0:
        raise ProfileError("out_of_range", "los FPS deben ser positivos")
    if in_min > in_target:
        raise ProfileError("inconsistent", "input_fps_min no puede superar input_fps_target")
    if pe_min > pe_target:
        raise ProfileError("inconsistent", "perception_fps_min no puede superar perception_fps_target")
    if p95 is not None and p95 <= 0:
        raise ProfileError("out_of_range", "max_p95_ms debe ser positivo")
    if p95 is not None and p99 is not None and p99 < p95:
        raise ProfileError("inconsistent", "max_p99_ms no puede ser menor que max_p95_ms")
    if p99 is not None and max_ms is not None and max_ms < p99:
        raise ProfileError("inconsistent", "max_ms no puede ser menor que max_p99_ms")
    if age <= 0 or gap <= 0:
        raise ProfileError("out_of_range", "max_age_ms y max_gap_ms deben ser positivos")
    if not 0.0 <= quality <= 1.0:
        raise ProfileError("out_of_range", "min_quality debe estar en [0,1]")
    for key in ("required_capabilities", "optional_capabilities", "degradation_policy"):
        if not isinstance(data[key], list):
            raise ProfileError("bad_type", f"'{key}' debe ser una lista")
    hist = data["history"]
    if not isinstance(hist, Mapping) or set(hist) - _HISTORY_KEYS:
        raise ProfileError("bad_history", "'history' debe ser un objeto con claves conocidas")
    for key in ("max_age_ms", "min_rate_hz", "max_gap_ms", "min_samples"):
        if key not in hist:
            raise ProfileError("bad_history", f"falta history.{key}")
    if not isinstance(data["priority"], int) or isinstance(data["priority"], bool):
        raise ProfileError("bad_type", "'priority' debe ser entero")
    if not isinstance(data["certifies_realtime"], bool):
        raise ProfileError("bad_type", "'certifies_realtime' debe ser booleano")
    for key in ("resolution_target", "resolution_min"):
        if key in data and data[key] is not None:
            res = data[key]
            if (not isinstance(res, (list, tuple)) or len(res) != 2
                    or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in res)):
                raise ProfileError("bad_resolution", f"'{key}' debe ser [ancho, alto] enteros positivos")
    out = dict(data)
    out.setdefault("description", "")
    out.setdefault("hardware_requirements", {})
    out["history"] = dict(hist)
    return out


def get_profile(profile_id: str) -> dict:
    if profile_id not in DEFAULT_PROFILES:
        raise ProfileError("unknown_profile",
                           f"perfil desconocido {profile_id!r} (disponibles: {list(PROFILE_IDS)})")
    return validate_profile(DEFAULT_PROFILES[profile_id])


def load_profile(data: Mapping) -> dict:
    return validate_profile(data)


def load_profile_file(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except json.JSONDecodeError as exc:
            raise ProfileError("bad_json", f"JSON invalido en {path}: {exc}") from exc
    return validate_profile(data)


def load_profile_dir(directory: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        profile = load_profile_file(os.path.join(directory, name))
        out[profile["id"]] = profile
    return out


# --------------------------------------------------------------------------
# Evaluacion
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ProfileVerdict:
    profile_id: str
    profile_version: str
    satisfied: bool
    certifies_realtime: bool
    reasons: list
    deficits: dict
    degraded: list

    def as_dict(self) -> dict:
        return {
            "profile_id": self.profile_id, "profile_version": self.profile_version,
            "satisfied": self.satisfied, "certifies_realtime": self.certifies_realtime,
            "reasons": list(self.reasons), "deficits": dict(self.deficits),
            "degraded": list(self.degraded),
        }


def _deficit(measured, required) -> Optional[float]:
    if measured is None or required is None:
        return None
    return round(float(measured) - float(required), 3)


def evaluate_profile(profile: Mapping, metrics: Mapping[str, Any]) -> ProfileVerdict:
    """Compara prestaciones medidas con el perfil. Lo no medido impide certificar."""
    p = validate_profile(profile)
    reasons: list[str] = []
    deficits: dict[str, Any] = {}
    degraded: list[str] = []

    def check_min(name: str, key: str, required: Optional[float]):
        if required is None:
            return
        measured = metrics.get(name)
        if measured is None:
            reasons.append(f"not_measured:{name}")
            return
        if float(measured) < float(required):
            reasons.append(f"{name}_below_min")
            deficits[name] = _deficit(measured, required)

    check_min("input_fps", "input_fps_min", p["input_fps_min"])
    check_min("perception_fps", "perception_fps_min", p["perception_fps_min"])
    if metrics.get("visual_fps") is not None:
        check_min("visual_fps", "perception_fps_min", p["perception_fps_min"])

    for metric, key in (("p95_ms", "max_p95_ms"), ("p99_ms", "max_p99_ms"), ("max_ms", "max_ms")):
        limit = p.get(key)
        if limit is None:
            continue
        measured = metrics.get(metric)
        if measured is None:
            reasons.append(f"not_measured:{metric}")
            continue
        if float(measured) > float(limit):
            reasons.append(f"{metric}_over_budget")
            deficits[metric] = _deficit(measured, limit)

    for metric, key in (("max_age_ms", "max_age_ms"), ("max_gap_ms", "max_gap_ms")):
        limit = p.get(key)
        measured = metrics.get(metric)
        if limit is None:
            continue
        if measured is None:
            reasons.append(f"not_measured:{metric}")
            continue
        if float(measured) > float(limit):
            reasons.append(f"{metric}_exceeds")
            deficits[metric] = _deficit(measured, limit)

    quality_min = p.get("min_quality")
    if quality_min:
        q = metrics.get("quality")
        if q is None:
            reasons.append("not_measured:quality")
        elif float(q) < float(quality_min):
            reasons.append("quality_below_min")
            deficits["quality"] = _deficit(q, quality_min)

    present = metrics.get("capabilities_present")
    if present is not None:
        present_set = set(present)
        for cap in p["required_capabilities"]:
            if cap not in present_set:
                reasons.append(f"required_capability_missing:{cap}")
        for cap in p["optional_capabilities"]:
            if cap not in present_set:
                degraded.append(f"optional_capability_absent:{cap}")
    else:
        reasons.append("not_measured:capabilities_present")

    if metrics.get("identity_mismatches"):
        reasons.append("frame_result_mismatch")
    if metrics.get("expired_used"):
        reasons.append("expired_result_used")
    coverage = metrics.get("coverage_state")
    if coverage is not None and coverage != "OK":
        reasons.append(f"coverage_not_ok:{coverage}")
    if p["certifies_realtime"] and metrics.get("source_timing_known") is False:
        reasons.append("source_timing_unknown")
    if p["certifies_realtime"] and "source_timing_known" not in metrics:
        reasons.append("not_measured:source_timing_known")

    satisfied = not reasons
    if not p["certifies_realtime"] and satisfied:
        degraded.append("profile_does_not_certify_realtime")
    return ProfileVerdict(
        profile_id=p["id"], profile_version=p["version"], satisfied=satisfied,
        certifies_realtime=bool(p["certifies_realtime"]), reasons=reasons,
        deficits=deficits, degraded=degraded,
    )


def profile_summary(profile: Mapping) -> dict:
    p = validate_profile(profile)
    return {k: p[k] for k in ("id", "version", "description", "input_fps_target",
                              "input_fps_min", "perception_fps_target", "perception_fps_min",
                              "max_p95_ms", "max_p99_ms", "max_age_ms", "max_gap_ms",
                              "min_quality", "required_capabilities", "optional_capabilities",
                              "priority", "certifies_realtime")}
