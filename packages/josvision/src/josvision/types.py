"""Tipos públicos del contrato (versión de esquema ``josvision.obs/1``).

Semántica clave (ver docs/josvision/contratos.md):
* Tiempo: enteros en µs + dominio de reloj (``clock``). ``t_origin_us`` es el instante en que
  ocurrió lo observado (o su mejor estimación) con error ``t_err_us``; ``t_recv_us`` es cuándo
  llegó al consumidor del contrato. Una marca local posterior a la lectura NO es tiempo de origen.
* Imagen normalizada: origen arriba-izquierda, X→derecha, Y→abajo, izquierda/derecha anatómicas.
  Para distancias hay que usar ``frame_size`` (la unidad X no equivale a la unidad Y).
* Desconocido ≠ cero: un punto oculto no tiene coordenadas.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, NamedTuple, Optional

from .errors import ContractError, UnsupportedVersion
from .jsonio import freeze, thaw

OBS_SCHEMA = "josvision.obs/1"
EVENT_SCHEMA = "josvision.event/1"

# Nombres estables de articulaciones (independientes del proveedor; orden COCO-17).
JOINTS = (
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle",
)

ORIGINS = ("synthetic", "recorded", "live")
NATURES = ("observed", "derived", "predicted", "unknown")
STATUSES = ("ok", "degraded", "no_subject")
KIND_POSE = "body.pose2d"
FRAME_IMAGE = "image_norm"


class Joint(NamedTuple):
    x: Optional[float]
    y: Optional[float]
    visible: bool
    q: float


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _need(d: Mapping, key: str, typ, code: str = "missing_field"):
    if key not in d:
        raise ContractError(f"falta el campo obligatorio '{key}'", code)
    v = d[key]
    if typ is int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ContractError(f"'{key}' debe ser entero", "bad_type")
    elif typ is str:
        if not isinstance(v, str) or not v:
            raise ContractError(f"'{key}' debe ser texto no vacío", "bad_type")
    return v


def _validate_pose(data: Mapping, frame_size) -> None:
    joints = data.get("joints") if isinstance(data, Mapping) else None
    if not isinstance(joints, Mapping):
        raise ContractError("body.pose2d requiere data.joints", "missing_field")
    if frame_size is None:
        raise ContractError("body.pose2d requiere frame_size", "missing_field")
    for name, j in joints.items():
        if name not in JOINTS:
            raise ContractError(f"articulación desconocida '{name}'", "unknown_joint")
        if not isinstance(j, Mapping) or "visible" not in j or "q" not in j:
            raise ContractError(f"articulación '{name}' incompleta", "missing_field")
        q = j["q"]
        if not _finite(q) or not 0.0 <= q <= 1.0:
            raise ContractError(f"calidad fuera de [0,1] en '{name}'", "bad_quality")
        if not isinstance(j["visible"], bool):
            raise ContractError(f"'visible' debe ser booleano en '{name}'", "bad_type")
        x, y = j.get("x"), j.get("y")
        if j["visible"]:
            if x is None or y is None:
                raise ContractError(f"'{name}' visible sin coordenadas", "missing_field")
        for c in (x, y):
            if c is None:
                continue
            if not _finite(c):
                raise ContractError(f"coordenada no finita en '{name}'", "non_finite_number")
            if not 0.0 <= c <= 1.0:
                raise ContractError(f"coordenada fuera de [0,1] en '{name}'", "coordinate_out_of_range")


@dataclass(frozen=True)
class Observation:
    """Medición inmutable que se comparte entre todos los consumidores."""

    obs_id: str
    seq: int
    session_id: str
    source_id: str
    generation: int
    track_id: Optional[str]
    kind: str
    origin: str
    nature: str
    t_origin_us: int
    clock: str
    t_err_us: int
    frame: str
    data: Mapping[str, Any]
    status: str = "ok"
    quality: Optional[float] = None
    frame_size: Optional[tuple] = None
    unit: Optional[str] = None
    t_recv_us: Optional[int] = None
    t_pub_us: Optional[int] = None
    recv_clock: Optional[str] = None
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "data", freeze(self.data))
        object.__setattr__(self, "provenance", freeze(self.provenance))
        if self.frame_size is not None:
            fs = tuple(self.frame_size)
            if len(fs) != 2 or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in fs):
                raise ContractError("frame_size debe ser (ancho, alto) enteros > 0", "bad_frame_size")
            object.__setattr__(self, "frame_size", fs)
        for name in ("obs_id", "session_id", "source_id", "kind", "clock", "frame"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v:
                raise ContractError(f"'{name}' debe ser texto no vacío", "bad_type")
        for name in ("seq", "generation", "t_origin_us", "t_err_us"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ContractError(f"'{name}' debe ser entero", "bad_type")
        if self.seq < 0 or self.generation < 0 or self.t_origin_us < 0 or self.t_err_us < 0:
            raise ContractError("secuencia, generación, tiempo y error no pueden ser negativos", "impossible_time")
        if self.origin not in ORIGINS:
            raise ContractError(f"origin inválido '{self.origin}'", "bad_enum")
        if self.nature not in NATURES:
            raise ContractError(f"nature inválida '{self.nature}'", "bad_enum")
        if self.status not in STATUSES:
            raise ContractError(f"status inválido '{self.status}'", "bad_enum")
        if self.track_id is not None and (not isinstance(self.track_id, str) or not self.track_id):
            raise ContractError("track_id debe ser texto o None", "bad_type")
        if self.quality is not None and (not _finite(self.quality) or not 0.0 <= self.quality <= 1.0):
            raise ContractError("quality fuera de [0,1]", "bad_quality")
        for name in ("t_recv_us", "t_pub_us"):
            v = getattr(self, name)
            if v is not None:
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    raise ContractError(f"'{name}' inválido", "impossible_time")
                if self.recv_clock is None:
                    raise ContractError(f"'{name}' requiere recv_clock", "missing_field")
                if self.recv_clock == self.clock and v + self.t_err_us < self.t_origin_us:
                    raise ContractError("recepción anterior al origen dentro del mismo reloj", "impossible_time")
        if self.t_recv_us is not None and self.t_pub_us is not None and self.t_pub_us < self.t_recv_us:
            raise ContractError("publicación anterior a la recepción", "impossible_time")
        if not isinstance(self.data, Mapping):
            raise ContractError("data debe ser un objeto", "bad_type")
        if self.kind == KIND_POSE and self.status != "no_subject":
            if self.frame != FRAME_IMAGE:
                raise ContractError("body.pose2d usa frame image_norm", "bad_frame")
            _validate_pose(self.data, self.frame_size)
        if self.status == "ok" and self.kind != KIND_POSE and "value" in self.data:
            v = self.data["value"]
            if not _finite(v):
                raise ContractError("valor no finito", "non_finite_number")

    # -- acceso -------------------------------------------------------------
    def joints(self) -> dict:
        """Articulaciones como ``Joint``; vacío si no es pose o no hay sujeto."""
        out = {}
        js = self.data.get("joints") if self.kind == KIND_POSE else None
        for name, j in (js or {}).items():
            out[name] = Joint(j.get("x"), j.get("y"), bool(j["visible"]), float(j["q"]))
        return out

    @property
    def aspect(self) -> float:
        """ancho/alto en píxeles (1.0 si no hay geometría)."""
        if self.frame_size is None:
            return 1.0
        return self.frame_size[0] / self.frame_size[1]

    def track_key(self) -> tuple:
        return (self.session_id, self.source_id, self.generation, self.track_id)

    def content_key(self) -> str:
        from .jsonio import dumps
        d = self.to_dict()
        return dumps(d)

    # -- serialización --------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "schema": OBS_SCHEMA, "obs_id": self.obs_id, "seq": self.seq,
            "session_id": self.session_id, "source_id": self.source_id,
            "generation": self.generation, "track_id": self.track_id, "kind": self.kind,
            "origin": self.origin, "nature": self.nature, "t_origin_us": self.t_origin_us,
            "clock": self.clock, "t_err_us": self.t_err_us, "t_recv_us": self.t_recv_us,
            "t_pub_us": self.t_pub_us, "recv_clock": self.recv_clock, "frame": self.frame,
            "frame_size": list(self.frame_size) if self.frame_size else None,
            "unit": self.unit, "data": thaw(self.data), "quality": self.quality,
            "status": self.status, "provenance": thaw(self.provenance),
        }

    @classmethod
    def from_dict(cls, d: Mapping) -> "Observation":
        if not isinstance(d, Mapping):
            raise ContractError("la observación debe ser un objeto", "bad_type")
        schema = d.get("schema")
        if schema is None:
            raise ContractError("falta 'schema'", "missing_field")
        _check_schema(schema, "josvision.obs")
        for k in ("obs_id", "session_id", "source_id", "kind", "clock", "frame"):
            _need(d, k, str)
        for k in ("seq", "generation", "t_origin_us", "t_err_us"):
            _need(d, k, int)
        for k in ("origin", "nature", "data"):
            if k not in d:
                raise ContractError(f"falta el campo obligatorio '{k}'", "missing_field")
        return cls(
            obs_id=d["obs_id"], seq=d["seq"], session_id=d["session_id"], source_id=d["source_id"],
            generation=d["generation"], track_id=d.get("track_id"), kind=d["kind"],
            origin=d["origin"], nature=d["nature"], t_origin_us=d["t_origin_us"], clock=d["clock"],
            t_err_us=d["t_err_us"], frame=d["frame"], data=d["data"], status=d.get("status", "ok"),
            quality=d.get("quality"), frame_size=d.get("frame_size"), unit=d.get("unit"),
            t_recv_us=d.get("t_recv_us"), t_pub_us=d.get("t_pub_us"), recv_clock=d.get("recv_clock"),
            provenance=d.get("provenance") or {},
        )


def _check_schema(schema: Any, family: str) -> None:
    """Acepta ``<family>/<mayor>``; versiones mayores desconocidas se rechazan.
    Campos nuevos dentro de la misma mayor son aditivos y se ignoran."""
    if not isinstance(schema, str) or "/" not in schema:
        raise ContractError("schema mal formado", "bad_schema")
    fam, _, major = schema.partition("/")
    if fam != family:
        raise ContractError(f"familia de esquema inesperada '{fam}'", "bad_schema")
    if major != "1":
        raise UnsupportedVersion(f"versión de esquema no soportada: {schema}")


@dataclass(frozen=True)
class Tick:
    """Avance explícito del reloj sin muestra nueva (se registra para poder reproducir)."""

    t_us: int


@dataclass(frozen=True)
class Event:
    """Registro de ciclo de vida de un episodio. Un episodio genera un registro por fase."""

    event_id: str
    type: str
    phase: str                       # "confirmed" | "closed"
    session_id: str
    source_id: str
    generation: int
    track_id: Optional[str]
    clock: str
    at_us: int                       # instante de CONFIRMACIÓN de esta fase
    start_us: Optional[int]          # primer instante compatible (cota inferior si no start_observed)
    end_us: Optional[int]            # primer instante no compatible; None si abierto/desconocido
    last_observed_us: Optional[int]
    start_observed: bool
    end_observed: bool
    closure_reason: Optional[str]
    attrs: Mapping[str, Any]
    refs: Mapping[str, Optional[str]]
    quality: Optional[float]
    rule: Mapping[str, Any]

    def to_dict(self) -> dict:
        return {
            "schema": EVENT_SCHEMA, "event_id": self.event_id, "type": self.type, "phase": self.phase,
            "session_id": self.session_id, "source_id": self.source_id, "generation": self.generation,
            "track_id": self.track_id, "clock": self.clock, "at_us": self.at_us,
            "start_us": self.start_us, "end_us": self.end_us,
            "last_observed_us": self.last_observed_us, "start_observed": self.start_observed,
            "end_observed": self.end_observed, "closure_reason": self.closure_reason,
            "attrs": thaw(self.attrs), "refs": thaw(self.refs), "quality": self.quality,
            "rule": thaw(self.rule),
        }

    @classmethod
    def from_dict(cls, d: Mapping) -> "Event":
        _check_schema(d.get("schema"), "josvision.event")
        try:
            return cls(
                event_id=d["event_id"], type=d["type"], phase=d["phase"], session_id=d["session_id"],
                source_id=d["source_id"], generation=d["generation"], track_id=d.get("track_id"),
                clock=d["clock"], at_us=d["at_us"], start_us=d.get("start_us"), end_us=d.get("end_us"),
                last_observed_us=d.get("last_observed_us"), start_observed=d["start_observed"],
                end_observed=d["end_observed"], closure_reason=d.get("closure_reason"),
                attrs=freeze(d.get("attrs") or {}), refs=freeze(d.get("refs") or {}),
                quality=d.get("quality"), rule=freeze(d.get("rule") or {}),
            )
        except KeyError as exc:
            raise ContractError(f"evento sin campo {exc}", "missing_field") from exc


@dataclass(frozen=True)
class Degradation:
    """Aviso explícito: un consumidor no debe seguir usando el último valor como vigente."""

    at_us: int
    source_id: str
    track_key: tuple
    reason: str          # expired | stale_on_arrival | gap | seq_gap | scale_unavailable | subject_lost | ...
    capability: str = "observations"
    detail: str = ""


@dataclass(frozen=True)
class StateView:
    """Resultado de consultar el estado. Consultar no rejuvenece una lectura antigua."""

    source_id: str
    validity: str                 # valid | expired | none | clock_incomparable | degraded
    reason: str
    now_us: int
    last_obs_id: Optional[str]
    last_valid_obs_id: Optional[str]
    last_valid_t_us: Optional[int]
    age_us: Optional[int]
    continuity: str               # continuous | gap | restarted | unknown
    observation: Optional[Observation] = None


@dataclass(frozen=True)
class CapabilityResult:
    capability: str
    available: bool
    reason: str = ""


def iter_pairs(items: Mapping) -> Iterator:
    yield from items.items()
