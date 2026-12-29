"""Contratos inmutables de recuperación multifotograma (sin modelos ni BD).

Define las estructuras serializables que viajan entre captura, cola durable,
spool, worker y evaluación:

- ``RecoveryProvenance``: origen estable (instancia/local/cámara/generación de
  origen/pista/evento/petición/revisión).
- ``RecoveryTiming``: relojes separados, dominio declarado e incertidumbre.
- ``RecoveryGeometry``: tamaño/bbox reales del original y de referencia.
- ``RecoveryMember``: un original JPEG seleccionado con checksum y referencia.
- ``RecoveryBundle``: lote versionado de miembros para una petición/revisión.
- ``RecoveryOutcome``: resultado de consumo (cara, contexto, pendiente,
  incompatible o fallo operativo).

Reglas de diseño:
- Todo es JSON-serializable y de solo lectura (``frozen``).
- Las versiones desconocidas se rechazan de forma explícita: el llamador debe
  conservar el manifiesto para un lector compatible sin interpretarlo con
  valores por defecto que afirmen procedencia segura.
- Los campos opcionales nuevos tienen valores por defecto para leer manifiestos
  anteriores; los campos obligatorios ausentes se rechazan.
- Los IDs son estables y no dependen de PID, hora de reintento ni índices
  sintéticos del búfer. Los ``*_id`` se construyen con los helpers
  deterministas de este módulo.
- Los binarios no viven aquí: solo se referencia un JPEG relativo seguro y su
  SHA-256. Nunca se aceptan referencias a vídeo ni rutas con traversal.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
from typing import Any
from urllib.parse import quote

SCHEMA_VERSION = 1
MIN_SCHEMA_VERSION = 1
MAX_SCHEMA_VERSION = 1
SUPPORTED_SCHEMA_VERSIONS = frozenset(range(MIN_SCHEMA_VERSION, MAX_SCHEMA_VERSION + 1))

#: Dominios temporales admitidos. ``unknown`` nunca puede declararse demostrado.
TIME_DOMAINS = (
    "pts",
    "source_clock",
    "reception_wall",
    "reception_mono",
    "unknown",
)
#: Métodos de alineación admitidos.
ALIGNMENT_METHODS = (
    "pts_direct",
    "source_clock",
    "reception_aligned",
    "none",
    "unknown",
)
#: Estados lógicos de un miembro dentro del lote.
MEMBER_STATES = (
    "selected",
    "delivered",
    "consumed",
    "duplicate",
    "unnecessary",
    "rejected",
)
#: Estados durables del bundle (coinciden con el spool).
BUNDLE_STATES = (
    "pending",
    "prepared",
    "claimed",
    "waiting_application",
    "applied",
    "dead_letter",
)
#: Estados posibles de un resultado de recuperación.
OUTCOME_STATES = (
    "resolved_face",
    "contextual_continuity",
    "pending",
    "incompatible",
    "operational_failure",
)
TERMINAL_OUTCOME_STATES = frozenset(
    s for s in OUTCOME_STATES if s != "pending"
)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+=|%\-]{0,511}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_JPEG_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}\.(?:jpg|jpeg)$", re.IGNORECASE)


class RecoveryContractError(ValueError):
    """Violación del contrato de recuperación (campo inválido o incompatible)."""


# ---------------------------------------------------------------------------
# Validación auxiliar
# ---------------------------------------------------------------------------


def _fail(msg: str) -> None:
    raise RecoveryContractError(msg)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite(value: object, field: str) -> float:
    if not _is_number(value):
        _fail(f"{field} debe ser numérico")
    f = float(value)  # type: ignore[arg-type]
    if not math.isfinite(f):
        _fail(f"{field} debe ser finito")
    return f


def _optional_finite(value: object, field: str) -> float | None:
    if value is None:
        return None
    return _finite(value, field)


def _int_field(value: object, field: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str):
            try:
                value = int(value)
            except ValueError:
                _fail(f"{field} debe ser entero")
        else:
            _fail(f"{field} debe ser entero")
    i = int(value)  # type: ignore[arg-type]
    if minimum is not None and i < minimum:
        _fail(f"{field} debe ser >= {minimum}")
    return i


def _bool_field(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        _fail(f"{field} debe ser booleano")
    return value


def _check_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        _fail(f"{field} debe ser un identificador no vacío")
    if ".." in value or not _ID_RE.fullmatch(value):
        _fail(f"{field} contiene caracteres no permitidos")
    return value


def _check_nonempty_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{field} debe ser texto no vacío")
    return value


def _check_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        _fail(f"{field} debe ser texto")
    if any(ord(ch) < 32 for ch in value):
        _fail(f"{field} contiene caracteres de control")
    return value


def _check_sha256(value: object, field: str = "sha256") -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        _fail(f"{field} debe ser un SHA-256 hexadecimal en minúsculas")
    return value


def validate_jpeg_ref(value: object, field: str = "jpeg_ref") -> str:
    """Valida una referencia JPEG relativa y sin traversal/vídeo."""
    if not isinstance(value, str) or not value:
        _fail(f"{field} debe ser una referencia JPEG no vacía")
    if ".." in value or "/" in value or "\\" in value or "\x00" in value:
        _fail(f"{field} no puede contener rutas ni traversal")
    if not _JPEG_REF_RE.fullmatch(value):
        _fail(f"{field} debe ser un nombre .jpg/.jpeg seguro")
    return value


def _check_reasons(value: object, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        _fail(f"{field} debe ser una secuencia de textos")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            _fail(f"{field} contiene un motivo no textual")
        out.append(item)
    return tuple(out)


def _schema_version_from_raw(raw: dict[str, Any]) -> int:
    if "schema_version" not in raw or raw.get("schema_version") is None:
        # Manifiesto legado sin versión explícita: se interpreta como v1 solo
        # si los campos obligatorios validan; nunca se asume una versión nueva.
        return SCHEMA_VERSION
    v = raw.get("schema_version")
    if isinstance(v, bool):
        _fail("schema_version inválida")
    if isinstance(v, int):
        iv = v
    elif isinstance(v, float) and v.is_integer():
        iv = int(v)
    elif isinstance(v, str):
        s = v.strip()
        try:
            f = float(s)
        except ValueError:
            _fail(f"schema_version inválida: {v!r}")
        if not f.is_integer():
            _fail(f"schema_version inválida: {v!r}")
        iv = int(f)
    else:
        _fail(f"schema_version inválida: {v!r}")
    if iv not in SUPPORTED_SCHEMA_VERSIONS:
        _fail(f"schema_version no soportada: {iv}")
    return iv


def _require(raw: dict[str, Any], key: str, context: str) -> Any:
    if key not in raw:
        _fail(f"{context}: falta campo obligatorio {key!r}")
    return raw[key]


def _seg(value: object) -> str:
    return quote(str(value), safe="._-")


# ---------------------------------------------------------------------------
# Identificadores estables
# ---------------------------------------------------------------------------


def build_origin_key(
    instance: str,
    local_id: int,
    camera_id: str,
    origin_generation: str,
    track_id: str,
) -> str:
    """``origin_key`` = instancia + local + cámara + generación origen + pista."""
    _check_str(instance, "instance")
    if not instance:
        _fail("instance no puede estar vacío")
    _check_str(camera_id, "camera_id")
    if not camera_id:
        _fail("camera_id no puede estar vacío")
    _check_str(origin_generation, "origin_generation")
    if not origin_generation:
        _fail("origin_generation no puede estar vacío")
    _check_str(track_id, "track_id")
    if not track_id:
        _fail("track_id no puede estar vacío")
    loc = _int_field(local_id, "local_id", minimum=0)
    return "origin|" + "|".join(
        _seg(v)
        for v in (instance, loc, camera_id, origin_generation, track_id)
    )


def build_bundle_id(
    origin_key: str,
    request_id: str,
    revision: int,
    selection_version: int = 1,
) -> str:
    """``bundle_id`` = origen + petición + revisión + versión de selección."""
    _check_id(origin_key, "origin_key")
    _check_id(request_id, "request_id")
    rev = _int_field(revision, "revision", minimum=0)
    sel = _int_field(selection_version, "selection_version", minimum=1)
    out = f"bundle|{_seg(origin_key)}|{_seg(request_id)}|r{rev}|s{sel}"
    return _check_id(out, "bundle_id")


def build_original_id(
    sequence: int,
    pts: float | None = None,
    dts: float | None = None,
) -> str:
    """Identidad estable del original: secuencia de origen/paquete y PTS/DTS."""
    seq = _int_field(sequence, "sequence", minimum=0)
    parts = ["orig", f"seq={seq}"]
    if pts is not None:
        parts.append(f"pts={_finite(pts, 'pts')!r}")
    if dts is not None:
        parts.append(f"dts={_finite(dts, 'dts')!r}")
    return _check_id("|".join(parts), "original_id")


def build_member_id(bundle_id: str, original_id: str) -> str:
    """``member_id``: lote + identidad estable del original seleccionado."""
    _check_id(bundle_id, "bundle_id")
    _check_id(original_id, "original_id")
    return _check_id(f"member|{_seg(bundle_id)}|{_seg(original_id)}", "member_id")


def build_decision_key(bundle_id: str, resolution_revision: int = 0) -> str:
    """``decision_key``: clave estable del pase y revisión de resolución."""
    _check_id(bundle_id, "bundle_id")
    rev = _int_field(resolution_revision, "resolution_revision", minimum=0)
    return _check_id(f"decision|{_seg(bundle_id)}|rr{rev}", "decision_key")


# ---------------------------------------------------------------------------
# Procedencia, tiempo y geometría
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryProvenance:
    """Procedencia estable de una petición/pista (no depende del proceso)."""

    instance: str
    local_id: int
    camera_id: str
    origin_generation: str
    track_id: str
    event_id: str = ""
    request_id: str = ""
    revision: int = 0

    def __post_init__(self) -> None:
        _check_str(self.instance, "provenance.instance")
        if not self.instance:
            _fail("provenance.instance no puede estar vacío")
        object.__setattr__(
            self, "local_id", _int_field(self.local_id, "provenance.local_id", minimum=0)
        )
        _check_str(self.camera_id, "provenance.camera_id")
        if not self.camera_id:
            _fail("provenance.camera_id no puede estar vacío")
        _check_str(self.origin_generation, "provenance.origin_generation")
        if not self.origin_generation:
            _fail("provenance.origin_generation no puede estar vacío")
        _check_str(self.track_id, "provenance.track_id")
        if not self.track_id:
            _fail("provenance.track_id no puede estar vacío")
        _check_str(self.event_id, "provenance.event_id")
        _check_str(self.request_id, "provenance.request_id")
        object.__setattr__(
            self, "revision", _int_field(self.revision, "provenance.revision", minimum=0)
        )

    @property
    def origin_key(self) -> str:
        return build_origin_key(
            self.instance,
            self.local_id,
            self.camera_id,
            self.origin_generation,
            self.track_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance,
            "local_id": self.local_id,
            "camera_id": self.camera_id,
            "origin_generation": self.origin_generation,
            "track_id": self.track_id,
            "event_id": self.event_id,
            "request_id": self.request_id,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RecoveryProvenance":
        if not isinstance(raw, dict):
            _fail("provenance debe ser un objeto")
        required = ("instance", "local_id", "camera_id", "origin_generation", "track_id")
        for key in required:
            _require(raw, key, "RecoveryProvenance")
        return cls(
            instance=str(raw["instance"]),
            local_id=raw["local_id"],
            camera_id=str(raw["camera_id"]),
            origin_generation=str(raw["origin_generation"]),
            track_id=str(raw["track_id"]),
            event_id=str(raw.get("event_id") or ""),
            request_id=str(raw.get("request_id") or ""),
            revision=raw.get("revision", 0),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryTiming:
    """Relojes separados y dominio temporal declarado.

    ``reception_mono_ts`` solo es comparable dentro de su proceso/arranque y
    exige ``monotonic_boot_id``. Un dominio ``unknown`` nunca puede llevar un
    método de alineación demostrado.
    """

    pts: float | None = None
    dts: float | None = None
    time_base: float | None = None
    source_ts: float | None = None
    reception_wall_ts: float | None = None
    reception_mono_ts: float | None = None
    monotonic_boot_id: str = ""
    connection_epoch: str = ""
    time_domain: str = "unknown"
    uncertainty_s: float | None = None
    alignment_method: str = "unknown"
    reference_ts: float | None = None

    def __post_init__(self) -> None:
        for field in (
            "pts",
            "dts",
            "source_ts",
            "reception_wall_ts",
            "reception_mono_ts",
            "reference_ts",
        ):
            val = getattr(self, field)
            if val is not None:
                object.__setattr__(self, field, _finite(val, field))
        if self.time_base is not None:
            tb = _finite(self.time_base, "time_base")
            if tb <= 0:
                _fail("time_base debe ser > 0")
            object.__setattr__(self, "time_base", tb)
        _check_str(self.monotonic_boot_id, "monotonic_boot_id")
        _check_str(self.connection_epoch, "connection_epoch")
        if self.time_domain not in TIME_DOMAINS:
            _fail(f"time_domain inválido: {self.time_domain!r}")
        if self.alignment_method not in ALIGNMENT_METHODS:
            _fail(f"alignment_method inválido: {self.alignment_method!r}")
        if self.uncertainty_s is not None:
            u = _finite(self.uncertainty_s, "uncertainty_s")
            if u < 0:
                _fail("uncertainty_s debe ser >= 0")
            object.__setattr__(self, "uncertainty_s", u)
        if self.time_domain == "unknown":
            if self.alignment_method in ("pts_direct", "source_clock"):
                _fail("dominio unknown no puede declarar alineación demostrada")
        else:
            if self.uncertainty_s is None:
                _fail("dominio temporal conocido exige uncertainty_s")
        if self.time_domain == "reception_mono" and self.reception_mono_ts is not None:
            if not self.monotonic_boot_id:
                _fail("reception_mono_ts exige monotonic_boot_id")
        if self.reception_mono_ts is not None and not self.monotonic_boot_id:
            _fail("reception_mono_ts exige monotonic_boot_id")

    @property
    def is_demonstrated(self) -> bool:
        """Solo PTS o reloj de fuente demuestran tiempo de captura."""
        return (
            self.time_domain in ("pts", "source_clock")
            and self.alignment_method in ("pts_direct", "source_clock")
            and self.uncertainty_s is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pts": self.pts,
            "dts": self.dts,
            "time_base": self.time_base,
            "source_ts": self.source_ts,
            "reception_wall_ts": self.reception_wall_ts,
            "reception_mono_ts": self.reception_mono_ts,
            "monotonic_boot_id": self.monotonic_boot_id,
            "connection_epoch": self.connection_epoch,
            "time_domain": self.time_domain,
            "uncertainty_s": self.uncertainty_s,
            "alignment_method": self.alignment_method,
            "reference_ts": self.reference_ts,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RecoveryTiming":
        if not isinstance(raw, dict):
            _fail("timing debe ser un objeto")
        return cls(
            pts=raw.get("pts"),
            dts=raw.get("dts"),
            time_base=raw.get("time_base"),
            source_ts=raw.get("source_ts"),
            reception_wall_ts=raw.get("reception_wall_ts"),
            reception_mono_ts=raw.get("reception_mono_ts"),
            monotonic_boot_id=str(raw.get("monotonic_boot_id") or ""),
            connection_epoch=str(raw.get("connection_epoch") or ""),
            time_domain=str(raw.get("time_domain") or "unknown"),
            uncertainty_s=raw.get("uncertainty_s"),
            alignment_method=str(raw.get("alignment_method") or "unknown"),
            reference_ts=raw.get("reference_ts"),
        )


def _check_bbox(value: object, field: str) -> tuple[float, float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        _fail(f"{field} debe tener 4 coordenadas")
    x1, y1, x2, y2 = (_finite(v, field) for v in value)
    if x2 < x1 or y2 < y1:
        _fail(f"{field} debe estar ordenado (x2>=x1, y2>=y1)")
    return (x1, y1, x2, y2)


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryGeometry:
    """Geometría real del original y de la referencia (sin mezclar escalas)."""

    width: int | None = None
    height: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    bbox_space: str = "normalized"
    ref_width: int | None = None
    ref_height: int | None = None
    ref_bbox: tuple[float, float, float, float] | None = None

    def __post_init__(self) -> None:
        for field in ("width", "height", "ref_width", "ref_height"):
            val = getattr(self, field)
            if val is not None:
                iv = _int_field(val, field)
                if iv <= 0:
                    _fail(f"{field} debe ser > 0")
                object.__setattr__(self, field, iv)
        if self.bbox_space not in ("normalized", "pixels"):
            _fail(f"bbox_space inválido: {self.bbox_space!r}")
        bbox = None if self.bbox is None else _check_bbox(self.bbox, "bbox")
        if bbox is not None:
            if self.bbox_space == "normalized":
                if any(v < 0.0 or v > 1.0 for v in bbox):
                    _fail("bbox normalizado debe estar entre 0 y 1")
            else:
                if self.width is None or self.height is None:
                    _fail("bbox en píxeles exige width/height")
                if bbox[2] > self.width or bbox[3] > self.height:
                    _fail("bbox en píxeles excede width/height")
            object.__setattr__(self, "bbox", bbox)
        ref_bbox = (
            None if self.ref_bbox is None else _check_bbox(self.ref_bbox, "ref_bbox")
        )
        if ref_bbox is not None:
            if self.ref_width is None or self.ref_height is None:
                _fail("ref_bbox exige ref_width/ref_height")
            if any(v < 0 for v in ref_bbox) or ref_bbox[2] > self.ref_width or (
                ref_bbox[3] > self.ref_height
            ):
                _fail("ref_bbox excede la geometría de referencia")
            object.__setattr__(self, "ref_bbox", ref_bbox)

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "bbox_space": self.bbox_space,
            "ref_width": self.ref_width,
            "ref_height": self.ref_height,
            "ref_bbox": list(self.ref_bbox) if self.ref_bbox is not None else None,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RecoveryGeometry":
        if not isinstance(raw, dict):
            _fail("geometry debe ser un objeto")
        return cls(
            width=raw.get("width"),
            height=raw.get("height"),
            bbox=raw.get("bbox"),
            bbox_space=str(raw.get("bbox_space") or "normalized"),
            ref_width=raw.get("ref_width"),
            ref_height=raw.get("ref_height"),
            ref_bbox=raw.get("ref_bbox"),
        )


# ---------------------------------------------------------------------------
# Miembro, lote y resultado
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryMember:
    """Original seleccionado: identidad estable, tiempo, geometría y JPEG."""

    member_id: str
    original_id: str
    provenance: RecoveryProvenance
    sha256: str
    jpeg_ref: str
    timing: RecoveryTiming = dataclasses.field(default_factory=RecoveryTiming)
    geometry: RecoveryGeometry = dataclasses.field(default_factory=RecoveryGeometry)
    quality: float = 0.0
    state: str = "selected"
    reasons: tuple[str, ...] = ()
    sequence: int = 0

    def __post_init__(self) -> None:
        _check_id(self.member_id, "member_id")
        _check_id(self.original_id, "original_id")
        if not isinstance(self.provenance, RecoveryProvenance):
            _fail("member.provenance debe ser RecoveryProvenance")
        _check_sha256(self.sha256, "member.sha256")
        validate_jpeg_ref(self.jpeg_ref, "member.jpeg_ref")
        if not isinstance(self.timing, RecoveryTiming):
            _fail("member.timing debe ser RecoveryTiming")
        if not isinstance(self.geometry, RecoveryGeometry):
            _fail("member.geometry debe ser RecoveryGeometry")
        q = _finite(self.quality, "member.quality")
        if q < 0:
            _fail("member.quality debe ser >= 0")
        object.__setattr__(self, "quality", q)
        if self.state not in MEMBER_STATES:
            _fail(f"member.state inválido: {self.state!r}")
        object.__setattr__(
            self, "reasons", _check_reasons(self.reasons, "member.reasons")
        )
        object.__setattr__(
            self, "sequence", _int_field(self.sequence, "member.sequence", minimum=0)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "original_id": self.original_id,
            "provenance": self.provenance.to_dict(),
            "sha256": self.sha256,
            "jpeg_ref": self.jpeg_ref,
            "timing": self.timing.to_dict(),
            "geometry": self.geometry.to_dict(),
            "quality": self.quality,
            "state": self.state,
            "reasons": list(self.reasons),
            "sequence": self.sequence,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RecoveryMember":
        if not isinstance(raw, dict):
            _fail("RecoveryMember debe ser un objeto")
        for key in ("member_id", "original_id", "provenance", "sha256", "jpeg_ref"):
            _require(raw, key, "RecoveryMember")
        timing = raw.get("timing")
        geometry = raw.get("geometry")
        return cls(
            member_id=str(raw["member_id"]),
            original_id=str(raw["original_id"]),
            provenance=RecoveryProvenance.from_dict(raw["provenance"]),
            sha256=str(raw["sha256"]),
            jpeg_ref=str(raw["jpeg_ref"]),
            timing=RecoveryTiming.from_dict(timing) if timing is not None else RecoveryTiming(),
            geometry=RecoveryGeometry.from_dict(geometry)
            if geometry is not None
            else RecoveryGeometry(),
            quality=raw.get("quality", 0.0),
            state=str(raw.get("state") or "selected"),
            reasons=_check_reasons(raw.get("reasons"), "member.reasons"),
            sequence=raw.get("sequence", 0),
        )


def dedupe_members(
    members: tuple[RecoveryMember, ...] | list[RecoveryMember],
) -> tuple[RecoveryMember, ...]:
    """Elimina miembros repetidos por ``original_id`` o ``sha256``.

    Conserva el primero en orden estable. Un ``member_id`` repetido con
    contenido distinto es un error (identidad estable corrupta).
    """
    seen_by_id: dict[str, RecoveryMember] = {}
    seen_original: set[str] = set()
    seen_hash: set[str] = set()
    out: list[RecoveryMember] = []
    for m in members:
        if not isinstance(m, RecoveryMember):
            _fail("se esperaba RecoveryMember")
        prev = seen_by_id.get(m.member_id)
        if prev is not None:
            if prev == m:
                continue
            _fail(f"member_id duplicado con contenido distinto: {m.member_id}")
        seen_by_id[m.member_id] = m
        if m.original_id in seen_original or m.sha256 in seen_hash:
            continue
        seen_original.add(m.original_id)
        seen_hash.add(m.sha256)
        out.append(m)
    return tuple(out)


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryBundle:
    """Lote versionado de originales de una misma petición/pista."""

    schema_version: int
    bundle_id: str
    provenance: RecoveryProvenance
    reason: str
    members: tuple[RecoveryMember, ...]
    window_start: float | None = None
    window_end: float | None = None
    selection_version: int = 1
    processing_generation: str = ""
    created_at: float = 0.0
    state: str = "pending"
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        sv = _int_field(self.schema_version, "schema_version")
        if sv not in SUPPORTED_SCHEMA_VERSIONS:
            _fail(f"schema_version no soportada: {sv}")
        object.__setattr__(self, "schema_version", sv)
        _check_id(self.bundle_id, "bundle_id")
        if not isinstance(self.provenance, RecoveryProvenance):
            _fail("bundle.provenance debe ser RecoveryProvenance")
        _check_nonempty_str(self.reason, "bundle.reason")
        ws = _optional_finite(self.window_start, "window_start")
        we = _optional_finite(self.window_end, "window_end")
        if ws is not None and we is not None and we < ws:
            _fail("window_end no puede ser anterior a window_start")
        object.__setattr__(self, "window_start", ws)
        object.__setattr__(self, "window_end", we)
        object.__setattr__(
            self,
            "selection_version",
            _int_field(self.selection_version, "selection_version", minimum=1),
        )
        _check_str(self.processing_generation, "processing_generation")
        created = _finite(self.created_at, "created_at")
        if created < 0:
            _fail("created_at debe ser >= 0")
        object.__setattr__(self, "created_at", created)
        if self.state not in BUNDLE_STATES:
            _fail(f"bundle.state inválido: {self.state!r}")
        object.__setattr__(
            self, "reasons", _check_reasons(self.reasons, "bundle.reasons")
        )
        if not isinstance(self.members, (list, tuple)):
            _fail("bundle.members debe ser una secuencia")
        deduped = dedupe_members(tuple(self.members))
        if not deduped:
            _fail("bundle sin miembros")
        for m in deduped:
            if m.provenance != self.provenance:
                _fail(
                    f"procedencia del miembro {m.member_id} no coincide con el lote"
                )
        seqs = [m.sequence for m in deduped]
        if any(s > 0 for s in seqs):
            if any(s <= 0 for s in seqs) or any(
                a >= b for a, b in zip(seqs, seqs[1:])
            ):
                _fail("secuencia de miembros inválida o no creciente")
        refs = [m.jpeg_ref.lower() for m in deduped]
        if len(set(refs)) != len(refs):
            _fail("jpeg_ref duplicado entre miembros")
        object.__setattr__(self, "members", deduped)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "bundle_id": self.bundle_id,
            "provenance": self.provenance.to_dict(),
            "reason": self.reason,
            "members": [m.to_dict() for m in self.members],
            "window_start": self.window_start,
            "window_end": self.window_end,
            "selection_version": self.selection_version,
            "processing_generation": self.processing_generation,
            "created_at": self.created_at,
            "state": self.state,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RecoveryBundle":
        if not isinstance(raw, dict):
            _fail("RecoveryBundle debe ser un objeto")
        version = _schema_version_from_raw(raw)
        for key in ("bundle_id", "provenance", "reason", "members"):
            _require(raw, key, "RecoveryBundle")
        raw_members = raw["members"]
        if not isinstance(raw_members, (list, tuple)):
            _fail("RecoveryBundle.members debe ser una lista")
        members = tuple(RecoveryMember.from_dict(m) for m in raw_members)
        return cls(
            schema_version=version,
            bundle_id=str(raw["bundle_id"]),
            provenance=RecoveryProvenance.from_dict(raw["provenance"]),
            reason=str(raw["reason"]),
            members=members,
            window_start=raw.get("window_start"),
            window_end=raw.get("window_end"),
            selection_version=raw.get("selection_version", 1),
            processing_generation=str(raw.get("processing_generation") or ""),
            created_at=raw.get("created_at", 0.0),
            state=str(raw.get("state") or "pending"),
            reasons=_check_reasons(raw.get("reasons"), "bundle.reasons"),
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "RecoveryBundle":
        try:
            raw = json.loads(text)
        except (json.JSONDecodeError, TypeError) as exc:
            _fail(f"JSON inválido: {exc}")
        return cls.from_dict(raw)


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    """Resultado de consumo de un lote.

    ``resolved_face`` exige persona; ``contextual_continuity`` exige persona y
    ancla previa (la ropa nunca crea identidad por sí sola). Los demás estados
    no llevan persona y exigen motivo visible.
    """

    schema_version: int
    outcome_id: str
    bundle_id: str
    decision_key: str
    state: str
    reason: str
    processing_generation: str = ""
    person_id: str | None = None
    anchor_ref: str = ""
    consumed_member_ids: tuple[str, ...] = ()
    pending_member_ids: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    created_at: float = 0.0

    def __post_init__(self) -> None:
        sv = _int_field(self.schema_version, "schema_version")
        if sv not in SUPPORTED_SCHEMA_VERSIONS:
            _fail(f"schema_version no soportada: {sv}")
        object.__setattr__(self, "schema_version", sv)
        _check_id(self.outcome_id, "outcome_id")
        _check_id(self.bundle_id, "outcome.bundle_id")
        _check_id(self.decision_key, "decision_key")
        if self.state not in OUTCOME_STATES:
            _fail(f"outcome.state inválido: {self.state!r}")
        _check_nonempty_str(self.reason, "outcome.reason")
        _check_str(self.processing_generation, "processing_generation")
        if self.person_id is not None:
            _check_id(self.person_id, "person_id")
        _check_str(self.anchor_ref, "anchor_ref")
        if self.state == "resolved_face":
            if not self.person_id:
                _fail("resolved_face exige person_id")
        elif self.state == "contextual_continuity":
            if not self.person_id:
                _fail("contextual_continuity exige person_id anclado")
            if not self.anchor_ref:
                _fail("contextual_continuity exige anchor_ref de identidad previa")
        else:
            if self.person_id is not None:
                _fail(f"outcome {self.state} no puede llevar person_id")
        consumed = self._member_ids(self.consumed_member_ids, "consumed_member_ids")
        pending = self._member_ids(self.pending_member_ids, "pending_member_ids")
        if set(consumed) & set(pending):
            _fail("consumed_member_ids y pending_member_ids no pueden solaparse")
        object.__setattr__(self, "consumed_member_ids", consumed)
        object.__setattr__(self, "pending_member_ids", pending)
        object.__setattr__(
            self, "reasons", _check_reasons(self.reasons, "outcome.reasons")
        )
        created = _finite(self.created_at, "created_at")
        if created < 0:
            _fail("created_at debe ser >= 0")
        object.__setattr__(self, "created_at", created)

    @staticmethod
    def _member_ids(value: object, field: str) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            _fail(f"{field} debe ser una secuencia de identificadores")
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            mid = _check_id(item, field)
            if mid in seen:
                _fail(f"{field} contiene duplicado {mid!r}")
            seen.add(mid)
            out.append(mid)
        return tuple(out)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_OUTCOME_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "outcome_id": self.outcome_id,
            "bundle_id": self.bundle_id,
            "decision_key": self.decision_key,
            "state": self.state,
            "reason": self.reason,
            "processing_generation": self.processing_generation,
            "person_id": self.person_id,
            "anchor_ref": self.anchor_ref,
            "consumed_member_ids": list(self.consumed_member_ids),
            "pending_member_ids": list(self.pending_member_ids),
            "reasons": list(self.reasons),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "RecoveryOutcome":
        if not isinstance(raw, dict):
            _fail("RecoveryOutcome debe ser un objeto")
        version = _schema_version_from_raw(raw)
        for key in ("outcome_id", "bundle_id", "decision_key", "state", "reason"):
            _require(raw, key, "RecoveryOutcome")
        return cls(
            schema_version=version,
            outcome_id=str(raw["outcome_id"]),
            bundle_id=str(raw["bundle_id"]),
            decision_key=str(raw["decision_key"]),
            state=str(raw["state"]),
            reason=str(raw["reason"]),
            processing_generation=str(raw.get("processing_generation") or ""),
            person_id=raw.get("person_id"),
            anchor_ref=str(raw.get("anchor_ref") or ""),
            consumed_member_ids=tuple(raw.get("consumed_member_ids") or ()),
            pending_member_ids=tuple(raw.get("pending_member_ids") or ()),
            reasons=_check_reasons(raw.get("reasons"), "outcome.reasons"),
            created_at=raw.get("created_at", 0.0),
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "RecoveryOutcome":
        try:
            raw = json.loads(text)
        except (json.JSONDecodeError, TypeError) as exc:
            _fail(f"JSON inválido: {exc}")
        return cls.from_dict(raw)


def sha256_bytes(data: bytes) -> str:
    """SHA-256 hexadecimal minúsculas para checksums de JPEG."""
    return hashlib.sha256(data).hexdigest()
