"""Planificación HQ a partir de presencia corporal o región de movimiento.

Esta ruta es anterior e independiente de la detección facial. Conserva una
solicitud por región para no mezclar personas y no atribuye resolución nativa
a transformaciones posteriores: en este punto solo existe un frame fuente.
"""
from __future__ import annotations

import dataclasses
import hashlib

from motor.core.face_body_association import pending_search_regions
from motor.core.hq_history import PassRequest, TrackSample


@dataclasses.dataclass(frozen=True)
class PresenceHQPlan:
    """Solicitud histórica y contexto equivalente para captura HQ directa."""

    request: PassRequest
    context: dict


def _stable_region_id(region, index: int) -> str:
    key = str(getattr(region, "track_key", "") or "").strip()
    if key and key != "motion":
        return key
    bbox = ",".join(f"{float(v):.6f}" for v in region.bbox)
    digest = hashlib.sha256(
        f"{region.kind}:{bbox}".encode("ascii")).hexdigest()[:16]
    return f"{region.kind}-{index}-{digest}"


def build_presence_hq_requests(candidate, *, jpeg: bytes,
                               ref_size=None, request_wall: float | None = None,
                               max_regions: int = 4) -> list[PresenceHQPlan]:
    """Construye solicitudes reproducibles sin requerir una cara previa.

    Una pista corporal válida es un indicio fuerte incluso si la persona está
    quieta/sentada. Un ROI de movimiento sigue siendo solo un indicio y exige
    señal de movimiento plausible, según ``pending_search_regions``.
    """
    payload = bytes(jpeg or b"")
    if not payload:
        return []
    regions = pending_search_regions(
        body_tracks=getattr(candidate, "body_tracks", ()),
        motion_roi=getattr(candidate, "roi", None),
        img_shape=None,
        faces=(),
        motion_ratio=float(getattr(candidate, "motion_ratio", 0.0) or 0.0),
        max_regions=max_regions,
    )
    if not regions:
        return []

    camera_id = str(getattr(candidate, "camera_id", "") or "")
    event_id = str(getattr(candidate, "event_id", "") or "")
    local_id = int(getattr(candidate, "local_id", 0) or 0)
    frame_idx = int(getattr(candidate, "frame_idx", 0) or 0)
    frame_ts = float(getattr(candidate, "frame_ts", 0.0) or 0.0)
    size = tuple(ref_size or getattr(candidate, "ref_size", ()) or ())
    ref = ((int(size[0]), int(size[1])) if len(size) >= 2
           and int(size[0]) > 0 and int(size[1]) > 0 else None)
    frame_sha = hashlib.sha256(payload).hexdigest()
    # El plan puro es reproducible. El adaptador live pasa su wall-clock real;
    # offline/replay usa el tiempo capturado del candidato.
    wall = float(frame_ts if request_wall is None else request_wall)
    plans: list[PresenceHQPlan] = []
    for index, region in enumerate(regions):
        track_id = _stable_region_id(region, index)
        roi = tuple(float(v) for v in region.bbox)
        trigger = f"presence_{region.kind}"
        # Petición ESTABLE por pista/cámara: los fotogramas sucesivos de la
        # misma persona extienden la MISMA ventana (no crean peticiones
        # simultáneas que compitan entre sí en la asociación 1:1).
        request_id = f"presence:{local_id}:{camera_id}:{track_id}"
        session_key = f"{local_id}:{camera_id}:presence:{track_id}"
        req = PassRequest(
            request_id=request_id,
            local_id=local_id,
            camera_id=camera_id,
            event_id=event_id,
            session_key=session_key,
            track_id=track_id,
            first_ts=frame_ts,
            last_ts=frame_ts,
            frame_idx=frame_idx,
            frame_sha256=frame_sha,
            frame_bytes=len(payload),
            ref_size=ref,
            roi_norm=roi,
            samples=(TrackSample(
                ts=frame_ts,
                bbox_norm=roi,
                det_score=float(getattr(region, "score", 0.0) or 0.0),
                frame_idx=frame_idx,
            ),),
            source=trigger,
            request_wall=wall,
        )
        context = {
            "request_id": request_id,
            "event_id": event_id,
            "session_key": session_key,
            "track_id": track_id,
            "ts": frame_ts,
            "bbox": list(roi),
            "trigger": trigger,
            "face_required": False,
            "person_confirmed": region.kind == "body",
            # Declaración conservadora: no se conoce todavía la procedencia del
            # frame HQ y nunca se presenta un escalado como píxel nativo.
            "pixel_provenance": "source_frame",
            "native_pixels": False,
            "upscaled": False,
            "request_wall": wall,
        }
        plans.append(PresenceHQPlan(request=req, context=context))
    return plans
