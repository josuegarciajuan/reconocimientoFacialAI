"""Contratos del pipeline de reconocimiento facial.

Este módulo define los identificadores, estados y estructuras de datos que usan
todos los componentes del nuevo pipeline. Todo contenido debe ser
JSON-serializable para poder viajar entre procesos, nodos y la base de datos de
trabajos local.

Reglas del contrato:
- Los identificadores son explícitos; los nombres de archivo no son la fuente
  primaria de la información temporal.
- Cada ejecución desde cero tiene una ``run_generation`` que invalida trabajos
  y resultados de generaciones anteriores.
- Un trabajo incluye la configuración efectiva que lo produjo, o una referencia
  versionada verificable.
- Las métricas llevan ``trace_id`` para poder correlacionar etapas de extremo a
  extremo.
"""
from __future__ import annotations

import dataclasses
import enum
import time
import uuid
from typing import Any


class JobStatus(str, enum.Enum):
    """Estados de un trabajo en el registro duradero."""

    PENDIENTE = "pendiente"
    ENVIADO = "enviado"
    EJECUTANDO = "ejecutando"
    RESULTADO_RECIBIDO = "resultado_recibido"
    APLICANDO = "aplicando"
    APLICADO = "aplicado"
    REINTENTO = "reintento"
    REQUIERE_INTERVENCION = "requiere_intervencion"
    CANCELADO = "cancelado"


class ResultKind(str, enum.Enum):
    """Tipo de resultado que puede publicar el pipeline."""

    TEMPRANO = "temprano"
    FINAL = "final"


class PipelineStage(str, enum.Enum):
    """Etapas medibles del pipeline.

    Se usan para etiquetar métricas y para saber qué partes están fallando o
    saturándose.
    """

    CAPTURA = "captura"
    PUBLICACION_UNIDAD = "publicacion_unidad"
    ESPERA_LOCAL = "espera_local"
    ESPERA_POOL = "espera_pool"
    TRANSFERENCIA = "transferencia"
    CARGA_MODELO = "carga_modelo"
    INFERENCIA = "inferencia"
    APLICACION = "aplicacion"
    RESULTADO_TEMPRANO = "resultado_temprano"
    RESULTADO_FINAL = "resultado_final"


@dataclasses.dataclass(frozen=True, slots=True)
class InstanceRef:
    """Referencia completa a una ejecución de una instancia."""

    instance: str
    run_generation: str

    def to_dict(self) -> dict[str, Any]:
        return {"instance": self.instance, "run_generation": self.run_generation}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "InstanceRef":
        return cls(instance=str(d["instance"]), run_generation=str(d["run_generation"]))


@dataclasses.dataclass(frozen=True, slots=True)
class CameraRef:
    """Referencia a una cámara dentro de una instancia."""

    instance: InstanceRef
    local_id: int
    camera_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance.to_dict(),
            "local_id": self.local_id,
            "camera_id": self.camera_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CameraRef":
        return cls(
            instance=InstanceRef.from_dict(d["instance"]),
            local_id=int(d["local_id"]),
            camera_id=str(d["camera_id"]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class MotionEventRef:
    """Evento de movimiento detectado por una cámara."""

    camera: CameraRef
    event_id: str
    started_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera": self.camera.to_dict(),
            "event_id": self.event_id,
            "started_at": self.started_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MotionEventRef":
        return cls(
            camera=CameraRef.from_dict(d["camera"]),
            event_id=str(d["event_id"]),
            started_at=float(d["started_at"]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class FrameRange:
    """Rango de fotogramas dentro de un evento de movimiento."""

    first_frame_idx: int
    last_frame_idx: int
    first_frame_ts: float
    last_frame_ts: float

    def __post_init__(self) -> None:
        if self.last_frame_idx < self.first_frame_idx:
            object.__setattr__(
                self, "last_frame_idx", self.first_frame_idx
            )
        if self.last_frame_ts < self.first_frame_ts:
            object.__setattr__(
                self, "last_frame_ts", self.first_frame_ts
            )

    @property
    def frame_count(self) -> int:
        return max(0, self.last_frame_idx - self.first_frame_idx + 1)

    @property
    def duration_s(self) -> float:
        return max(0.0, self.last_frame_ts - self.first_frame_ts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_frame_idx": self.first_frame_idx,
            "last_frame_idx": self.last_frame_idx,
            "first_frame_ts": self.first_frame_ts,
            "last_frame_ts": self.last_frame_ts,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FrameRange":
        return cls(
            first_frame_idx=int(d["first_frame_idx"]),
            last_frame_idx=int(d["last_frame_idx"]),
            first_frame_ts=float(d["first_frame_ts"]),
            last_frame_ts=float(d["last_frame_ts"]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class ConfigRef:
    """Referencia a la configuración efectiva de un análisis.

    Incluye un hash o versión de los parámetros que afectan al resultado, para
    poder invalidar cachés y asegurar reproducibilidad.
    """

    version: str
    params_hash: str
    params: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "params_hash": self.params_hash,
            "params": self.params,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ConfigRef":
        return cls(
            version=str(d["version"]),
            params_hash=str(d["params_hash"]),
            params=d.get("params"),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class AnalysisUnit:
    """Unidad cerrada de análisis enviada a la pool.

    Puede representar un segmento de un evento de movimiento, un vídeo completo
    o cualquier otra granularidad que permita el análisis progresivo.
    """

    unit_id: str
    event: MotionEventRef
    frame_range: FrameRange
    config: ConfigRef
    source_paths: dict[str, str]
    requested_stages: list[str]
    trace_id: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "event": self.event.to_dict(),
            "frame_range": self.frame_range.to_dict(),
            "config": self.config.to_dict(),
            "source_paths": self.source_paths,
            "requested_stages": self.requested_stages,
            "trace_id": self.trace_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AnalysisUnit":
        return cls(
            unit_id=str(d["unit_id"]),
            event=MotionEventRef.from_dict(d["event"]),
            frame_range=FrameRange.from_dict(d["frame_range"]),
            config=ConfigRef.from_dict(d["config"]),
            source_paths=dict(d.get("source_paths") or {}),
            requested_stages=list(d.get("requested_stages") or []),
            trace_id=str(d["trace_id"]),
            created_at=float(d["created_at"]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class BoundingBox:
    """Caja delimitadora en píxeles, sistema (x1, y1, x2, y2)."""

    x1: float
    y1: float
    x2: float
    y2: float

    def to_dict(self) -> dict[str, Any]:
        return {"x1": self.x1, "y1": self.y1, "x2": self.x2, "y2": self.y2}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BoundingBox":
        return cls(
            x1=float(d["x1"]),
            y1=float(d["y1"]),
            x2=float(d["x2"]),
            y2=float(d["y2"]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class FaceDetection:
    """Detección facial con metadatos de calidad."""

    detection_id: str
    frame_idx: int
    frame_ts: float
    bbox: BoundingBox
    keypoints: dict[str, tuple[float, float]]
    confidence: float
    embedding: list[float] | None
    quality_score: float
    sharpness: float | None
    is_profile: bool | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "detection_id": self.detection_id,
            "frame_idx": self.frame_idx,
            "frame_ts": self.frame_ts,
            "bbox": self.bbox.to_dict(),
            "keypoints": self.keypoints,
            "confidence": self.confidence,
            "embedding": self.embedding,
            "quality_score": self.quality_score,
            "sharpness": self.sharpness,
            "is_profile": self.is_profile,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FaceDetection":
        return cls(
            detection_id=str(d["detection_id"]),
            frame_idx=int(d["frame_idx"]),
            frame_ts=float(d["frame_ts"]),
            bbox=BoundingBox.from_dict(d["bbox"]),
            keypoints={
                str(k): tuple(v) for k, v in (d.get("keypoints") or {}).items()
            },
            confidence=float(d["confidence"]),
            embedding=list(d["embedding"]) if d.get("embedding") is not None else None,
            quality_score=float(d["quality_score"]),
            sharpness=float(d["sharpness"]) if d.get("sharpness") is not None else None,
            is_profile=d.get("is_profile") if d.get("is_profile") is not None else None,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class BodyDetection:
    """Detección de cuerpo/torso asociada a una cara o independiente."""

    detection_id: str
    frame_idx: int
    frame_ts: float
    bbox: BoundingBox
    confidence: float
    face_detection_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "detection_id": self.detection_id,
            "frame_idx": self.frame_idx,
            "frame_ts": self.frame_ts,
            "bbox": self.bbox.to_dict(),
            "confidence": self.confidence,
            "face_detection_id": self.face_detection_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BodyDetection":
        return cls(
            detection_id=str(d["detection_id"]),
            frame_idx=int(d["frame_idx"]),
            frame_ts=float(d["frame_ts"]),
            bbox=BoundingBox.from_dict(d["bbox"]),
            confidence=float(d["confidence"]),
            face_detection_id=d.get("face_detection_id"),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class RecognitionCandidate:
    """Candidato de identificación para una cara o grupo."""

    candidate_id: str
    person_id: int | None
    person_label: str | None
    score: float
    method: str
    is_confirmed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "person_id": self.person_id,
            "person_label": self.person_label,
            "score": self.score,
            "method": self.method,
            "is_confirmed": self.is_confirmed,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RecognitionCandidate":
        return cls(
            candidate_id=str(d["candidate_id"]),
            person_id=int(d["person_id"]) if d.get("person_id") is not None else None,
            person_label=d.get("person_label"),
            score=float(d["score"]),
            method=str(d["method"]),
            is_confirmed=bool(d["is_confirmed"]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class UnitResult:
    """Resultado del análisis de una unidad."""

    unit_id: str
    instance: InstanceRef
    trace_id: str
    kind: ResultKind
    generated_at: float
    faces: list[FaceDetection]
    bodies: list[BodyDetection]
    candidates: list[RecognitionCandidate]
    artifacts: dict[str, str]
    metrics: dict[str, float]
    # Contexto del evento (para agrupar sin depender del nombre del unit_id).
    event_id: str = ""
    local_id: int = 0
    camera_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "instance": self.instance.to_dict(),
            "trace_id": self.trace_id,
            "kind": self.kind.value,
            "generated_at": self.generated_at,
            "faces": [f.to_dict() for f in self.faces],
            "bodies": [b.to_dict() for b in self.bodies],
            "candidates": [c.to_dict() for c in self.candidates],
            "artifacts": self.artifacts,
            "metrics": self.metrics,
            "event_id": self.event_id,
            "local_id": self.local_id,
            "camera_id": self.camera_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "UnitResult":
        return cls(
            unit_id=str(d["unit_id"]),
            instance=InstanceRef.from_dict(d["instance"]),
            trace_id=str(d["trace_id"]),
            kind=ResultKind(d["kind"]),
            generated_at=float(d["generated_at"]),
            faces=[FaceDetection.from_dict(f) for f in d.get("faces") or []],
            bodies=[BodyDetection.from_dict(b) for b in d.get("bodies") or []],
            candidates=[RecognitionCandidate.from_dict(c) for c in d.get("candidates") or []],
            artifacts=dict(d.get("artifacts") or {}),
            metrics=dict(d.get("metrics") or {}),
            event_id=str(d.get("event_id") or ""),
            local_id=int(d.get("local_id") or 0),
            camera_id=str(d.get("camera_id") or ""),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class JobRequest:
    """Petición enviada a la pool para analizar una unidad."""

    job_id: str
    unit: AnalysisUnit
    priority: int
    submitted_at: float
    deadline_at: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "unit": self.unit.to_dict(),
            "priority": self.priority,
            "submitted_at": self.submitted_at,
            "deadline_at": self.deadline_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "JobRequest":
        return cls(
            job_id=str(d["job_id"]),
            unit=AnalysisUnit.from_dict(d["unit"]),
            priority=int(d["priority"]),
            submitted_at=float(d["submitted_at"]),
            deadline_at=float(d["deadline_at"]) if d.get("deadline_at") is not None else None,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class JobResult:
    """Envoltura de un resultado recibido de la pool, con su estado de aplicación."""

    job_id: str
    unit_result: UnitResult
    received_at: float
    applied_at: float | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "unit_result": self.unit_result.to_dict(),
            "received_at": self.received_at,
            "applied_at": self.applied_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "JobResult":
        return cls(
            job_id=str(d["job_id"]),
            unit_result=UnitResult.from_dict(d["unit_result"]),
            received_at=float(d["received_at"]),
            applied_at=float(d["applied_at"]) if d.get("applied_at") is not None else None,
            error=d.get("error"),
        )


class EventReason(str, enum.Enum):
    """Motivo por el que un evento merece conservarse o analizarse."""

    MOTION = "motion"
    FACE = "face"
    CROSSING = "crossing"
    ALARM = "alarm"
    MANUAL = "manual"


class CandidatePriority(enum.IntEnum):
    """Prioridad de inferencia de un candidato (menor valor = más urgente)."""

    ALARM = 0
    NEW_EVENT = 1
    POSSIBLE_NEW_PERSON = 2
    QUALITY_IMPROVEMENT = 3
    BACKGROUND = 4


@dataclasses.dataclass(frozen=True, slots=True)
class FrameCandidate:
    """Fotograma candidato a inferencia dentro de un evento de stream.

    Reemplaza al vídeo como unidad de trabajo: referencia un fotograma concreto
    del búfer en RAM, con su contexto temporal y de calidad. Nunca contiene la
    imagen; el búfer y el spool son los dueños del JPEG.
    """

    candidate_id: str
    event_id: str
    local_id: int
    camera_id: str
    frame_idx: int
    frame_ts: float
    bucket_idx: int
    quality: float = 0.0
    motion_ratio: float = 0.0
    priority: int = int(CandidatePriority.NEW_EVENT)
    keep_evidence: bool = False
    reasons: tuple[str, ...] = ()
    # BBox normalizado (x1, y1, x2, y2) del movimiento del fotograma, o None.
    # El detector de caras lo usa para recortar a resolución nativa solo la
    # zona donde hay movimiento (spec 34, F2). Compatible con dicts antiguos.
    roi: tuple[float, float, float, float] | None = None
    # Pistas corporales activas en este fotograma (cruce ↔ persona):
    # tuple de dicts {track_key, bbox:[x1,y1,x2,y2], ts}. La cara que cae dentro
    # de una única caja hereda esa pista. Fase opcional: dicts antiguos -> ().
    body_tracks: tuple[dict[str, Any], ...] = ()
    # Origen del candidato: "" = substream (captura normal), "hq" = recorte
    # del stream principal captado bajo demanda (spec 50), "retro" = imagen
    # recuperada retrospectivamente del búfer comprimido (V4/S09). Vacío = compat.
    source: str = ""
    # V4/S09: referencia a la evidencia original que motivó la recuperación
    # (p. ej. candidate_id del disparo), tamaño (ancho, alto) del fotograma de
    # referencia del substream para mapear geometría entre resoluciones, e
    # índice de pista de referencia (evita avanzar la pista con índices
    # sintéticos altos usados solo para el búfer).
    source_ref: str = ""
    ref_size: tuple[int, int] = ()
    track_frame_idx: int | None = None
    # V4.3 identidad/HQ: contexto del pase de análisis que pidió HQ.
    hq_context: dict | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "event_id": self.event_id,
            "local_id": self.local_id,
            "camera_id": self.camera_id,
            "frame_idx": self.frame_idx,
            "frame_ts": self.frame_ts,
            "bucket_idx": self.bucket_idx,
            "quality": self.quality,
            "motion_ratio": self.motion_ratio,
            "priority": self.priority,
            "keep_evidence": self.keep_evidence,
            "reasons": list(self.reasons),
            "roi": list(self.roi) if self.roi is not None else None,
            "body_tracks": [dict(t) for t in self.body_tracks],
            "source": self.source,
            "source_ref": self.source_ref,
            "ref_size": list(self.ref_size or ()),
            "track_frame_idx": self.track_frame_idx,
            **({"hq_context": dict(self.hq_context)}
               if isinstance(self.hq_context, dict) else {}),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FrameCandidate":
        roi = d.get("roi")
        if roi is not None:
            try:
                roi = tuple(float(v) for v in roi)
                if len(roi) != 4:
                    roi = None
            except (TypeError, ValueError):
                roi = None
        return cls(
            candidate_id=str(d["candidate_id"]),
            event_id=str(d["event_id"]),
            local_id=int(d["local_id"]),
            camera_id=str(d["camera_id"]),
            frame_idx=int(d["frame_idx"]),
            frame_ts=float(d["frame_ts"]),
            bucket_idx=int(d["bucket_idx"]),
            quality=float(d.get("quality") or 0.0),
            motion_ratio=float(d.get("motion_ratio") or 0.0),
            priority=int(d.get("priority", int(CandidatePriority.NEW_EVENT))),
            keep_evidence=bool(d.get("keep_evidence", False)),
            reasons=tuple(str(r) for r in (d.get("reasons") or ())),
            roi=roi,
            body_tracks=tuple(
                dict(t) for t in (d.get("body_tracks") or ())
                if isinstance(t, dict)
            ),
            source=str(d.get("source") or ""),
            source_ref=str(d.get("source_ref") or ""),
            ref_size=tuple(
                int(v) for v in (d.get("ref_size") or ())
                if v is not None
            )[:2],
            track_frame_idx=(
                None if d.get("track_frame_idx") is None
                else int(d.get("track_frame_idx"))
            ),
            hq_context=(dict(d.get("hq_context"))
                        if isinstance(d.get("hq_context"), dict) else None),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class EvidencePacket:
    """Paquete compacto y durable de un evento (JPEG + metadatos, nunca vídeo).

    Es la unidad de recuperación ante saturación o caída: permite reintentar el
    reconocimiento sin depender de ningún MP4.
    """

    packet_id: str
    event_id: str
    instance: InstanceRef
    local_id: int
    camera_id: str
    generation: str
    started_at: float
    ended_at: float
    candidates: list[FrameCandidate]
    files: dict[str, str]
    config_hash: str
    reasons: tuple[str, ...]
    created_at: float
    attempts: int = 0
    state: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return {
            "packet_id": self.packet_id,
            "event_id": self.event_id,
            "instance": self.instance.to_dict(),
            "local_id": self.local_id,
            "camera_id": self.camera_id,
            "generation": self.generation,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "candidates": [c.to_dict() for c in self.candidates],
            "files": dict(self.files),
            "config_hash": self.config_hash,
            "reasons": list(self.reasons),
            "created_at": self.created_at,
            "attempts": self.attempts,
            "state": self.state,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EvidencePacket":
        return cls(
            packet_id=str(d["packet_id"]),
            event_id=str(d["event_id"]),
            instance=InstanceRef.from_dict(d["instance"]),
            local_id=int(d["local_id"]),
            camera_id=str(d["camera_id"]),
            generation=str(d["generation"]),
            started_at=float(d["started_at"]),
            ended_at=float(d["ended_at"]),
            candidates=[FrameCandidate.from_dict(c) for c in d.get("candidates") or []],
            files=dict(d.get("files") or {}),
            config_hash=str(d.get("config_hash") or ""),
            reasons=tuple(str(r) for r in (d.get("reasons") or ())),
            created_at=float(d.get("created_at") or 0.0),
            attempts=int(d.get("attempts") or 0),
            state=str(d.get("state") or "pending"),
        )


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------


def new_trace_id() -> str:
    """Identificador único para correlacionar métricas de un mismo trabajo."""
    return uuid.uuid4().hex


def new_run_generation() -> str:
    """Generación de ejecución: timestamp + UUID corto.

    Se usa tras un reset o rearranque controlado desde cero.
    """
    return f"{int(time.time())}-{uuid.uuid4().hex[:8]}"


def encode_json(obj: Any) -> Any:
    """Serialización auxiliar para valores no nativos de JSON."""
    if isinstance(obj, enum.Enum):
        return obj.value
    if dataclasses.is_dataclass(obj):
        return obj.to_dict()
    if isinstance(obj, (list, tuple)):
        return [encode_json(v) for v in obj]
    if isinstance(obj, dict):
        return {str(k): encode_json(v) for k, v in obj.items()}
    return obj
