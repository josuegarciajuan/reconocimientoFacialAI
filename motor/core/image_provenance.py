"""Metadata estable para distinguir evidencia nativa de imágenes procesadas."""
from __future__ import annotations

import cv2
import numpy as np


def select_max_resolution_frame(primary, members, battery):
    """Devuelve el frame completo de mayor área entre los candidatos del grupo."""
    candidates = [primary]
    for member in members or []:
        try:
            image = battery[member[1]]["img"]
        except (IndexError, KeyError, TypeError):
            continue
        if isinstance(image, np.ndarray) and image.ndim >= 2:
            candidates.append(image)
    return max(candidates, key=lambda image: int(image.shape[0]) * int(image.shape[1]))


def build_image_metadata(original, original_bbox, processed, *, sr_applied: bool,
                         display_upscaled: bool) -> dict:
    """Build bounded, JSON-safe image provenance and quality metadata."""
    oh, ow = original.shape[:2]
    ph, pw = processed.shape[:2]
    x1, y1, x2, y2 = (int(round(v)) for v in original_bbox)
    face_w, face_h = max(0, x2 - x1), max(0, y2 - y1)
    face_side = max(face_w, face_h)
    quality = "insufficient" if face_side < 32 else "limited" if face_side < 64 else "usable"
    sharpness = float(cv2.Laplacian(cv2.cvtColor(original, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    return {
        "original_width": int(ow), "original_height": int(oh),
        "processed_width": int(pw), "processed_height": int(ph),
        "original_face_width": int(face_w), "original_face_height": int(face_h),
        "original_sharpness": round(max(0.0, min(sharpness, 1_000_000.0)), 3),
        "quality_label": quality,
        "sr_applied": bool(sr_applied),
        "display_upscaled": bool(display_upscaled),
    }


def build_evidence_provenance(ctx: dict | None, decision=None, *,
                              original_size=None, processed_size=None,
                              analysis_size=None,
                              transformations: list | None = None) -> dict:
    """Bloque de procedencia de la evidencia (V4.4 U02.02).

    La imagen derivada nunca sustituye silenciosamente al original: se registra
    el id/referencia del original, dimensiones originales y de analisis,
    origen del stream, tiempos (origen y recepcion, null si desconocidos),
    procedencia del recorte, transformaciones, version y resultado terminal.
    """
    ctx = ctx or {}
    verdict = getattr(decision, "action", None)
    reason = getattr(decision, "reason", None)
    person = getattr(decision, "person", None)
    if isinstance(decision, dict):
        verdict = decision.get("verdict", verdict)
        reason = decision.get("reason", reason)
        person = decision.get("person", person)
    bbox = ctx.get("bbox")
    frame_shape = ctx.get("frame_shape")
    try:
        if analysis_size is None and frame_shape is not None and len(frame_shape) >= 2:
            # frame_shape es (h, w, ...) -> (w, h)
            analysis_size = (int(frame_shape[1]), int(frame_shape[0]))
    except Exception:  # noqa: BLE001
        analysis_size = None
    orig = tuple(int(v) for v in (original_size or analysis_size or
                                  (0, 0))) if (original_size or analysis_size) else None
    proc = tuple(int(v) for v in processed_size) if processed_size else None
    trans = list(transformations or [])
    if not trans:
        # Derivadas observables sin detalle interno.
        if proc and orig and proc != orig:
            trans.append("resize")
        trans.append("jpeg_recompress")
    return {
        "original_id": (ctx.get("evidence_original_ref")
                        or ctx.get("source_ref") or ctx.get("foto_id")
                        or None),
        "original_width": orig[0] if orig else None,
        "original_height": orig[1] if orig else None,
        "analysis_width": (int(analysis_size[0]) if analysis_size else None),
        "analysis_height": (int(analysis_size[1]) if analysis_size else None),
        "processed_width": proc[0] if proc else None,
        "processed_height": proc[1] if proc else None,
        "stream_origin": str(ctx.get("source") or ""),
        "ts_origen": ctx.get("ts_captura_origen", ctx.get("ts_origen")),
        "ts_recepcion": ctx.get("ts_recepcion", ctx.get("capture_ts",
                                                       ctx.get("ts"))),
        "crop_provenance": {"bbox": list(bbox) if bbox else None,
                            "analysis_size": list(analysis_size)
                            if analysis_size else None},
        "transformations": trans,
        "evidence_version": int(ctx.get("evidence_version") or 0),
        "terminal_result": {"verdict": verdict, "person": person,
                            "reason": reason},
    }


def build_quality_record(meta: dict | None, *, selection_reason=None) -> dict:
    """Registro de calidad entrada/salida para auditoria (V4.4 U06.01)."""
    meta = meta or {}
    return {
        "native_width": meta.get("original_width"),
        "native_height": meta.get("original_height"),
        "final_width": meta.get("processed_width"),
        "final_height": meta.get("processed_height"),
        "crop": meta.get("original_face_width") is not None and {
            "width": meta.get("original_face_width"),
            "height": meta.get("original_face_height")},
        "sharpness": meta.get("original_sharpness"),
        "noise": meta.get("noise"),
        "provenance": {
            "sr_applied": meta.get("sr_applied"),
            "display_upscaled": meta.get("display_upscaled"),
            "quality_label": meta.get("quality_label"),
        },
        "treatment": meta.get("treatment"),
        "selection_reason": selection_reason,
    }
