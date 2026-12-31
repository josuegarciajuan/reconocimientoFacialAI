"""Consumidor de inferencia del pipeline de stream.

Cierra el circuito: toma candidatos del broker, decodifica el fotograma del
búfer, detecta caras y delega la identidad en `AutonomousIdentityService`:

- `match`       → publica en la identidad existente;
- `provisional` → crea identidad nueva y publica;
- `reinforce`   → refuerza la provisional abierta en la sesión;
- `defer` / `discard` → no publica (sin bandeja manual).

En todos los casos, libera el fotograma del búfer.

Todo lo pesado (modelo, OpenCV) se inyecta o se importa perezosamente para poder
testear sin RTSP ni modelos.
"""
from __future__ import annotations

import collections
import copy
import dataclasses
import json
import logging
import os
import statistics
import sys
import threading
import time
import types
import uuid
from collections import deque

import numpy as np

from motor.core.inference_broker import AttemptResult
from motor.core.stream_cascade import StreamCascade
from motor.core.camara_calib import ContextoCamara
from motor.core.profiling import (cpu_now, get_stage_profiler,
                                  stage_profile_enabled)
from motor.core.optional_path import (OBLIGATORIOS, PRIORIDADES_OPCIONAL,
                                      OptionalMessage, OptionalWorker)
from motor.core import quality_gate as qg
from motor.core.identity_service import (
    DEFER,
    DISCARD,
    MATCH,
    PROVISIONAL,
    REINFORCE,
    AdmissionCandidate,
    AutonomousIdentityService,
    Observation,
)

# Antigüedad máxima (en frames) de una pista para seguir asociando caras.
TRACK_MAX_AGE = 30

# Raíz del proyecto (no se importa de `stream_runner` para evitar el ciclo).
PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# Listas paralelas por encoding que el store mantiene alineadas (store._FACE_KEYS).
_FACE_LIST_KEYS = ("encodings", "quality", "poses", "added_at", "sources", "sil")

logger = logging.getLogger(__name__)


class _NullCtx:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _null_ctx():
    return _NullCtx()


def iou(a, b) -> float:
    """Intersection-over-Union de dos bboxes (x1, y1, x2, y2). Pura y acotada."""
    ax1, ay1, ax2, ay2 = (float(v) for v in a)
    bx1, by1, bx2, by2 = (float(v) for v in b)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return float(inter / union) if union > 0.0 else 0.0


def _unit(embedding) -> np.ndarray:
    v = np.asarray(embedding, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def _emb_norm(face) -> float | None:
    """Norma del embedding crudo de `face` (docs/specs/33), o None."""
    v = getattr(face, "emb_norm", None)
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else float(v))


def _expand_norm(roi, margin: float = 0.25):
    """Expande un bbox normalizado un `margin` relativo de su ancho/alto."""
    x1, y1, x2, y2 = (float(v) for v in roi)
    w = max(0.0, x2 - x1)
    h = max(0.0, y2 - y1)
    px, py = margin * w, margin * h
    return (_clamp01(x1 - px), _clamp01(y1 - py),
            _clamp01(x2 + px), _clamp01(y2 + py))


def _intersect_norm(a, b):
    x1 = max(float(a[0]), float(b[0]))
    y1 = max(float(a[1]), float(b[1]))
    x2 = min(float(a[2]), float(b[2]))
    y2 = min(float(a[3]), float(b[3]))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _area_norm(box) -> float:
    if box is None:
        return 0.0
    return max(0.0, float(box[2]) - float(box[0])) * max(0.0, float(box[3]) - float(box[1]))


def _replace_face(face, **changes):
    """`dataclasses.replace` tolerante: solo pasa campos que el objeto tiene."""
    try:
        names = {f.name for f in dataclasses.fields(face)}
    except TypeError:
        return face
    allowed = {k: v for k, v in changes.items() if k in names}
    if not allowed:
        return face
    try:
        return dataclasses.replace(face, **allowed)
    except Exception:  # noqa: BLE001 — un fake/objeto raro nunca debe romper
        return face


def should_admit(store, person, embedding, sharpness, face_side, cfg, *,
                 bootstrap: bool = False, secure: bool = False,
                 session_verified: bool = False) -> tuple[bool, str]:
    """¿Debe este embedding entrar en la galería de `person`?

    Guardas (en orden), devolviendo la razón de rechazo:
      - "small"    : cara por debajo del lado mínimo de admisión.
      - "blur"     : nitidez por debajo de `identity_min_sharpness`.
      - "dup"      : casi idéntica (cos > `identity_dup_cosine`) a una ya guardada.
      - "low_cos"  : no alcanza `admission_cosine` contra la propia persona.
      - "no_margin": no supera a la mejor persona externa por `admission_margin`.
      - "capped"   : la persona alcanzó `identity_max_encodings`; el llamador
                     debe SUSTITUIR el encoding de menor calidad (no descartar).
      - "ok"       : admisible.

    `secure=True` (la observación hizo un match SEGURO) baja el lado mínimo de
    admisión a `identity_match_min_side`: una cara de 40-55 px bien identificada
    es una plantilla útil. Sin esto la galería no aprende poses nuevas y la
    mayoría de personas se queda con un único encoding (medido en producción:
    149 de 162), lo que degrada el centroide y multiplica los fallos de match.
    """
    # El lado mínimo de ADMISIÓN solo protege las identidades que ya existen.
    # En el alta (bootstrap) se usa el suelo de existencia (`identity_min_face_side`):
    # si una cara de 40-55 px creara una identidad SIN ningún encoding, la
    # galería no la vería en la siguiente observación y se crearía otra
    # identidad: justo el duplicado que esta guarda debe evitar.
    if bootstrap:
        min_side = cfg.identity_min_face_side
    elif secure and bool(getattr(cfg, "identity_secure_admission", True)):
        min_side = cfg.identity_match_min_side
    else:
        min_side = cfg.identity_gallery_min_side
    if float(face_side) < float(min_side):
        return False, "small"
    if float(sharpness) < float(cfg.identity_min_sharpness):
        return False, "blur"

    emb = _unit(embedding)
    encs = store.person_encodings(person) if person else None
    best_this = 0.0
    if encs is not None and len(encs):
        sims = np.asarray(encs, dtype=np.float32) @ emb
        best_this = float(np.max(sims))
        if best_this > float(cfg.identity_dup_cosine):
            return False, "dup"

    # `session_verified`: la observación viene de una sesión/pista ya asignada
    # (REINFORCE, o un match confirmado por la cascada). La coherencia de la
    # pista ya garantiza que es la misma persona, así que las guardas de
    # coseno/margen (pensadas para altas sueltas) NO deben bloquear el
    # aprendizaje de poses nuevas: eran la causa de que 149 de 162 personas se
    # quedaran con un único encoding y de que el centroide no mejorara.
    if encs is not None and len(encs) and not bootstrap:
        # El umbral de coseno contra la PROPIA persona no se exige si la
        # observación viene de una pista ya verificada: una pose nueva legítima
        # puede quedar por debajo de admission_cosine y aun así ser la misma
        # persona (era lo que congelaba las galerías en 1 encoding).
        if session_verified:
            # Pista ya verificada: la coherencia la garantiza la sesión (y el
            # `dup` de arriba sigue vigente). Ni el coseno contra la propia
            # persona ni el margen externo deben congelar la galería.
            best_this = max(best_this, float(cfg.admission_cosine))
        elif best_this < float(cfg.admission_cosine):
            return False, "low_cos"
        # El margen frente a la mejor persona EXTERNA se mantiene salvo en un
        # match SEGURO o en una pista verificada: es la guarda anti-contaminación
        # (una cara que "se parece a todas" no entra en una galería concreta).
        if not secure:
            best_other = 0.0
            for cod in store.persons():
                if cod == person:
                    continue
                other = store.person_encodings(cod)
                if other is None or len(other) == 0:
                    continue
                sims = np.asarray(other, dtype=np.float32) @ emb
                best_other = max(best_other, float(np.max(sims)))
            if (best_this - best_other) < float(cfg.admission_margin):
                return False, "no_margin"

    if encs is not None and len(encs) >= int(cfg.identity_max_encodings):
        return True, "capped"
    return True, "ok"


def replace_worst_encoding(store, person, embedding, sharpness,
                           pose: str = "", source=None) -> bool:
    """Sustituye el encoding de MENOR calidad de `person` por uno nuevo.

    Se usa al alcanzar `identity_max_encodings`: mantiene el tamaño de la
    galería acotado sin descartar la observación nueva. Si el store no expone
    `quality`, cae al más antiguo (índice 0). Nunca lanza por listas cortas.
    """
    p = store.person(person) or {}
    encs = list(p.get("encodings") or [])
    if not encs:
        return False
    quals = p.get("quality") or []
    if len(quals) == len(encs):
        idx = min(range(len(encs)), key=lambda i: float(quals[i]))
    else:
        idx = 0
    newp = copy.deepcopy(p)
    for k in _FACE_LIST_KEYS:
        lst = newp.get(k)
        if isinstance(lst, list) and len(lst) > idx:
            del lst[idx]
    store.restore_person(person, newp)
    store.add(person, [embedding], [sharpness], [pose], sources=[source])
    return True



def _default_decode(jpeg: bytes):
    import cv2
    import numpy as np

    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)


def _default_crop(img, face):
    import cv2  # noqa: F401

    h, w = img.shape[:2]
    x1, y1, x2, y2 = [int(round(v)) for v in face.bbox]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return img
    return img[y1:y2, x1:x2]


def _default_encode(img, quality: int = 95) -> bytes:
    import cv2

    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else b""


def evidence_jpeg(img, cfg) -> bytes:
    """Frame nativo de evidencia ("Foto completa", ADR-0003).

    Lado mayor acotado a `evidence_max_side` y JPEG `evidence_jpeg_quality`, igual
    que el frame de `procesa_video`. Devuelve b"" si `save_original_frame` está
    desactivado o si no se puede codificar (la publicación de la cara sigue).
    """
    if not getattr(cfg, "save_original_frame", True):
        return b""
    try:
        import cv2

        h, w = img.shape[:2]
        max_side = int(getattr(cfg, "evidence_max_side", 1280) or 0)
        if max_side > 0 and max(h, w) > max_side:
            s = max_side / float(max(h, w))
            img = cv2.resize(img, (max(1, int(round(w * s))), max(1, int(round(h * s)))),
                             interpolation=cv2.INTER_AREA)
        quality = int(getattr(cfg, "evidence_jpeg_quality", 80) or 80)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
        return buf.tobytes() if ok else b""
    except Exception:  # noqa: BLE001 — la evidencia nunca rompe la publicación
        return b""


def _default_analyze(img, det_size, min_score):
    from motor.core.model import analyze

    return analyze(img, det_size=det_size, min_score=min_score)


def _crop_norm_region(img, box, *, margin: float = 0.05):
    """Recorta `img` según una caja normalizada (o en píxeles) con margen.

    Se usa solo para la evidencia de presencia sin cara (spec 34). Ante
    cualquier duda (caja inválida, imagen no ndarray) devuelve el frame entero:
    nunca rompe la publicación.
    """
    if box is None:
        return img
    try:
        if len(box) != 4:
            return img
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return img
    shape = getattr(img, "shape", None)
    try:
        h, w = int(shape[0]), int(shape[1])
    except (TypeError, ValueError, IndexError):
        return img
    if h <= 0 or w <= 0:
        return img
    # Convención normalizada (0..1); si viene en píxeles, se normaliza.
    if max(abs(x1), abs(y1), abs(x2), abs(y2)) > 1.5:
        x1, y1, x2, y2 = x1 / w, y1 / h, x2 / w, y2 / h
    if x2 <= x1 or y2 <= y1:
        return img
    bw, bh = x2 - x1, y2 - y1
    x1 = max(0.0, x1 - bw * margin)
    y1 = max(0.0, y1 - bh * margin)
    x2 = min(1.0, x2 + bw * margin)
    y2 = min(1.0, y2 + bh * margin)
    px1, py1 = max(0, int(x1 * w)), max(0, int(y1 * h))
    px2, py2 = min(w, int(round(x2 * w))), min(h, int(round(y2 * h)))
    if px2 - px1 < 8 or py2 - py1 < 8:
        return img
    try:
        return img[py1:py2, px1:px2]
    except Exception:  # noqa: BLE001 — el recorte nunca rompe el flujo
        return img


def _frame_size(img) -> tuple[float, float]:
    """(ancho, alto) del fotograma, o (0, 0) si no es una imagen válida.

    Se usa para normalizar el bbox del filtro de objetos (spec 41). Nunca lanza:
    en tests y publicaciones tardías `img` puede no ser un ndarray.
    """
    shape = getattr(img, "shape", None)
    try:
        h, w = float(shape[0]), float(shape[1])
    except (TypeError, ValueError, IndexError):
        return 0.0, 0.0
    if h <= 0 or w <= 0:
        return 0.0, 0.0
    return w, h


def album_filename(camera_id: str, ts: float, foto_id: str) -> str:
    """Nombre canónico que `clasificadorV2.php::extrae_datos()` sabe interpretar.

    Formato `{cam}_{Y-m-d}_{H:M:S}_{offset}_{foto_id}.jpg`.

    Restricciones REALES de `extrae_datos()` (no evidentes en su código):
    - token 2 = fecha `Y-m-d`;
    - token 3 se corta por "." y se usa como hora: hoy solo `H:M:S` con dos
      puntos lo parsea `strtotime` (`"2026-12-02 16"` devuelve false y la
      estancia acaba en 1970);
    - token 4 = segundos a sumar (numérico; si no, `strtotime` falla);
    - token 5 = foto_id (último segmento → `fotos.identificador_unico`).
    """
    lt = time.localtime(float(ts or time.time()))
    date = time.strftime("%Y-%m-%d", lt)
    hora = time.strftime("%H:%M:%S", lt)
    return f"{camera_id}_{date}_{hora}_0_{foto_id}.jpg"


def _write_evidence(root: str, local: str, cam: str, foto_id: str, frame: bytes) -> bool:
    """Escribe el frame nativo en el staging que consume la ingesta PHP.

    Ruta: motor/photo_evidence/<local>/<cam>/<foto_id>.jpg (contrato de
    libs/photo_images.php). Nunca lanza: si falla, la foto se publica igual y
    el publicador lo registra (log + contador) para trazarlo. Reintenta una vez
    y limpia el temporal en cualquier fallo.
    """
    ev_dir = os.path.join(root, "motor", "photo_evidence", local, cam)
    tmp = os.path.join(ev_dir, "." + foto_id + ".tmp")
    target = os.path.join(ev_dir, foto_id + ".jpg")
    for attempt in range(2):
        try:
            os.makedirs(ev_dir, exist_ok=True)
            with open(tmp, "wb") as fh:
                fh.write(frame)
            os.replace(tmp, target)
            return True
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            if attempt == 0:
                continue
    return False


def _associate_body_track(face_bbox, img_shape, body_tracks):
    """Asocia una cara con UNA pista corporal, si es inequívoca.

    Criterio conservador: el centro de la cara dentro de la caja del cuerpo
    (con 10 % de holgura). Si cae en 0 o en >1 cajas, no se asocia.
    Devuelve (track_key|None, bbox|[x1,y1,x2,y2]|None).
    """
    if not body_tracks or img_shape is None or face_bbox is None:
        return (None, None)
    try:
        h, w = img_shape[0], img_shape[1]
    except (IndexError, TypeError):
        return (None, None)
    if not w or not h:
        return (None, None)
    try:
        x1, y1, x2, y2 = (float(v) for v in face_bbox)
    except (TypeError, ValueError):
        return (None, None)
    cx = (x1 + x2) / 2.0 / w
    cy = (y1 + y2) / 2.0 / h
    matches = []
    for t in body_tracks:
        bb = t.get("bbox") if isinstance(t, dict) else None
        if not bb or len(bb) != 4:
            continue
        bx1, by1, bx2, by2 = (float(v) for v in bb)
        if bx2 <= bx1 or by2 <= by1:
            continue
        mx = (bx2 - bx1) * 0.10
        my = (by2 - by1) * 0.10
        if bx1 - mx <= cx <= bx2 + mx and by1 - my <= cy <= by2 + my:
            matches.append(t)
    if len(matches) == 1:
        return (str(matches[0].get("track_key") or ""), list(matches[0].get("bbox") or []))
    return (None, None)


def _p_fiable_valor(obs, cfg) -> float | None:
    """p_fiable de la observación (spec 50, F3); None si no se puede medir."""
    try:
        from motor.core.calidad_fiable import p_fiable

        return round(float(p_fiable(obs)), 4)
    except Exception:  # noqa: BLE001
        return None


def _evidence_provenance_fields(ctx: dict, *, decision=None, img_shape=None,
                                processed_shape=None, sharpness=None,
                                treatment=None, photo_score=None) -> dict:
    """Construye los bloques provenance/temporal/calidad_evidencia (V4.4).

    No lanza: si algo falta, deja campos null/desconocidos en vez de inventar.
    """
    out = {}
    try:
        from motor.core.image_provenance import (
            build_evidence_provenance, build_quality_record)
        from motor.core.temporal_trace import build_temporal_trace
        orig = ((int(img_shape[1]), int(img_shape[0]))
                if img_shape is not None and len(img_shape) >= 2 else None)
        proc = ((int(processed_shape[1]), int(processed_shape[0]))
                if processed_shape is not None and len(processed_shape) >= 2
                else None)
        prov = build_evidence_provenance(
            ctx, decision, original_size=orig, processed_size=proc)
        out["provenance"] = prov
        out["temporal"] = build_temporal_trace(
            recepcion=ctx.get("ts_recepcion", ctx.get("capture_ts",
                                                      ctx.get("ts"))),
            candidato=ctx.get("ts_candidato", ctx.get("ts")),
            solicitud_hq=ctx.get("ts_solicitud_hq"),
            procesamiento=ctx.get("ts_procesamiento"),
            captura_origen=ctx.get("ts_captura_origen"),
            dominio_captura=ctx.get("dominio_captura"))
        out["calidad_evidencia"] = build_quality_record({
            "original_width": prov.get("original_width"),
            "original_height": prov.get("original_height"),
            "processed_width": prov.get("processed_width"),
            "processed_height": prov.get("processed_height"),
            "original_sharpness": (sharpness if sharpness is not None
                                   else ctx.get("sharpness")),
            "noise": ctx.get("noise"),
            "treatment": (treatment if treatment is not None
                          else ctx.get("enhancement")),
            "quality_label": None,
        }, selection_reason=photo_score)
    except Exception:  # noqa: BLE001 — metadatos nunca rompen la publicación
        pass
    return out


#: Razones de una publicación `sin_rostro` que NO corresponden a una cara
#: detectada (presencia de cuerpo/ROI sin detección facial).
_SIN_CARA_REASONS = frozenset({"sin_cara", "no_face", "non_face", "not_face"})


def _n_caras_pase(d: dict, sin_rostro: bool) -> int:
    """Número real de caras del pase para el sidecar (`n_caras`).

    Antes se escribía 1 fijo: una presencia sin cara (`sin_cara`, recorte de
    cuerpo) quedaba como "cara detectada" y el panel la listaba en "Caras sin
    identificar" (y el resto del contrato la trataba como cara). Ahora:
      0 -> presencia sin ninguna cara detectada;
      1 -> hay una cara (asignada, tentativa, diferida o descartada).
    """
    try:
        explicit = d.get("n_caras")
        if explicit is not None:
            return max(0, int(explicit))
    except (TypeError, ValueError):
        pass
    if not sin_rostro:
        return 1
    reason = str(d.get("reason") or "").strip().lower()
    if reason in _SIN_CARA_REASONS:
        return 0
    try:
        side = float(d.get("face_side") or 0.0)
    except (TypeError, ValueError):
        side = 0.0
    if side > 0.0:
        return 1
    if d.get("face_bbox"):
        return 1
    return 0


def build_sidecar(d: dict) -> dict:
    """Sidecar de avistamiento (spec 37) a partir de la decisión publicada.

    Spec 41: el sink del stream escribía el JPEG pero NO el sidecar, así que
    `clasificadorV2.php` caía siempre al camino clásico (`INSERT` sin
    avistamiento, estado sin tentativa). Aquí se genera el contrato completo:
    clave idempotente, tiempos de captura, calidad y estado tentativo/asignado.
    """
    person = str(d.get("person") or "")
    verdict = str(d.get("verdict") or "")
    tentativa = bool(d.get("tentativa")) or verdict in (
        "provisional", "late_new_tentative")
    # Pase sin identidad resuelta (descarte/defer): la evidencia se conserva
    # como avistamiento `sin_rostro`, nunca inventando una persona (spec 37).
    sin_rostro = bool(d.get("sin_rostro")) or not person
    generation = str(d.get("generation") or "")
    session_key = str(d.get("session_key") or "") or str(d.get("key") or "")
    clave = f"{generation}:{session_key}" if generation and session_key else ""
    ts = d.get("ts")
    side = d.get("face_side")
    ev_state = str(d.get("evidence_state") or "").strip()
    if not ev_state:
        try:
            ev_state = qg.legacy_evidence_state(
                estado="sin_rostro" if sin_rostro else (
                    "tentativo" if tentativa else "asignado"),
                person=None if sin_rostro else person,
                verdict=verdict, reason=d.get("reason"),
                face_side_px=side).value
        except Exception:  # noqa: BLE001
            ev_state = ""
    try:
        size_treat = qg.size_treatment(float(side or 0.0)).treatment
    except Exception:  # noqa: BLE001
        size_treat = ""
    return {
        "clave": clave,
        "generation": generation,
        "session_key": session_key,
        "track_key": d.get("track_key"),
        "event_id": d.get("event_id"),
        "local_id": int(d.get("local_id") or 1),
        "camera_id": str(d.get("camera_id") or ""),
        "ts_ini": ts,
        "ts_fin": ts,
        "n_frames": 1,
        "n_caras": _n_caras_pase(d, sin_rostro),
        "mejor_lado_px": side,
        "mejor_nitidez": d.get("sharpness"),
        "mejor_faceness": d.get("faceness"),
        "pose_mejor": d.get("pose"),
        "calidad": d.get("calidad"),
        "estado": "sin_rostro" if sin_rostro else (
            "tentativo" if tentativa else "asignado"),
        "person": None if sin_rostro else (person or None),
        "verdict": verdict or None,
        "reason": d.get("reason"),
        # V3/F8: estado de evidencia independiente del estado de identidad.
        "evidence_state": ev_state or None,
        "evidence_reason": d.get("evidence_reason") or d.get("reason"),
        "evidence_role": d.get("evidence_role"),
        "evidence_original_ref": d.get("evidence_original_ref"),
        "evidence_track_key": d.get("evidence_track_key") or session_key or None,
        "size_treatment": size_treat or None,
        # Spec 50: origen de la captura ("" = substream, "hq" = main, "rescue").
        "source": str(d.get("source") or ""),
        "p_fiable": d.get("p_fiable"),
        "apariencia_persona": d.get("apariencia_persona"),
        "apariencia_cos": d.get("apariencia_cos"),
        "score": d.get("score"),
        "second": d.get("second"),
        "second_person": d.get("second_person"),
        "tentativa": tentativa,
        "embedding_ref": session_key or None,
        "foto_id": d.get("foto_id"),
        "ts": ts,
        # Evidencia espacial (asociación cruce ↔ persona).
        "capture_ts": d.get("capture_ts", ts),
        "frame_idx": d.get("frame_idx"),
        "body_track_key": d.get("body_track_key"),
        "body_bbox": d.get("body_bbox"),
        "face_bbox": d.get("face_bbox"),
        # V3/F10: restauración adaptativa (tratamientos, método, motivo,
        # frames considerados y derivados evaluados). Compatible con sidecars
        # antiguos: la clave solo aparece cuando F10 está activo.
        "enhancement": d.get("enhancement"),
        # V4/S10: versión de la evidencia (actualización idempotente de la misma
        # foto por pista) y selección de mejor fotografía (solo si aplica).
        "evidence_version": int(d.get("evidence_version") or 0),
        "best_photo": d.get("best_photo"),
        # V4.4 U01/U02/U06: trazabilidad temporal, procedencia y calidad.
        # Si el publicador no trae la traza, se deriva de los campos planos
        # (sin inventar captura_origen: queda desconocida).
        "temporal": (d.get("temporal") or _temporal_fallback(d)),
        "provenance": d.get("provenance"),
        "calidad_evidencia": d.get("calidad_evidencia"),
    }


def _temporal_fallback(d: dict) -> dict | None:
    try:
        from motor.core.temporal_trace import from_sidecar_fields
        return from_sidecar_fields(d)
    except Exception:  # noqa: BLE001
        return None


def _write_sidecar(path: str, payload: dict) -> bool:
    """Escribe `<jpg>.json` de forma atómica. Nunca lanza por OSError."""
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def file_publisher(root: str):
    """Publicador que escribe la foto en el contrato de álbum del clasificador.

    `clasificadorV2.php` ingiere `motor/caras/<local>/<cam>/<persona>/` y crea
    persona/estancia/foto. No escribimos BD directamente.

    Orden (spec 41): sidecar PRIMERO, JPEG después. La ingesta lee el sidecar al
    ver el JPEG; si el JPEG apareciera antes, se ingeriría por el camino clásico
    y se perdería el avistamiento (y el estado tentativo).
    """

    # Contadores de evidencia (se exponen vía `publish.evidence_stats()` y
    # PublicationSink.stats()["evidence"]).
    evidence_counts = {"written": 0, "failed": 0, "no_frame": 0, "no_crop": 0}

    def publish(d: dict) -> None:
        sin_rostro = bool(d.get("sin_rostro")) or not d.get("person")
        person = str(d.get("person") or "")
        if sin_rostro:
            # Pase sin identidad resuelta: carpeta estable; manda el sidecar
            # (estado sin_rostro, person null). No se crea una persona.
            person = "sin_rostro"
        cam = str(d.get("camera_id") or "")
        local = str(d.get("local_id") or 1)
        crop = d.get("crop") or b""
        if not person or not cam or not crop:
            if not crop:
                evidence_counts["no_crop"] += 1
            raise RuntimeError("publicación incompleta (persona/cámara/foto)")
        out_dir = os.path.join(root, "motor", "caras", local, cam, person)
        os.makedirs(out_dir, exist_ok=True)
        foto_id = str(d.get("foto_id") or uuid.uuid4().hex[:10])
        name = album_filename(cam, float(d.get("ts") or time.time()), foto_id)
        target = os.path.join(out_dir, name)
        # 1) Sidecar con la clave de idempotencia y el estado del avistamiento.
        _write_sidecar(target + ".json", build_sidecar({
            **d, "foto_id": foto_id, "sin_rostro": sin_rostro,
            "person": None if sin_rostro else person}))
        # 2) Evidencia nativa ANTES que el álbum: clasificadorV2.php la mueve a
        #    admin/fotos_originales/<fotos.id>.jpg al ingerir la foto.
        frame = d.get("frame") or b""
        if frame:
            ev_sc = os.path.join(
                root, "motor", "photo_evidence", str(local), str(cam),
                foto_id + ".jpg.json")
            # V4.7 B04: sidecar ANTES del JPEG (la ingesta mueve jpg+sidecar
            # juntos; evita la carrera que dejaba el sidecar sin mover) y con
            # dimensiones reales del JPEG de evidencia (no del frame_shape de
            # analisis, que puede diferir tras evidence_jpeg).
            try:
                from motor.core.evidence_readback import (
                    jpeg_dimensions_bytes)
                dims = jpeg_dimensions_bytes(frame)
                fs = d.get("frame_shape")
                w = h = None
                if dims is not None:
                    w, h = int(dims[0]), int(dims[1])
                elif isinstance(fs, (list, tuple)) and len(fs) >= 2:
                    h, w = int(fs[0]), int(fs[1])
                sc_payload = {
                    "foto_id": foto_id,
                    "evidence_version": int(d.get("evidence_version") or 1),
                    "source": str(d.get("source") or ""),
                    "ts": d.get("ts"),
                }
                if w is not None and h is not None and w > 0 and h > 0:
                    sc_payload["width"] = int(w)
                    sc_payload["height"] = int(h)
                try:
                    os.makedirs(os.path.dirname(ev_sc), exist_ok=True)
                except OSError:
                    pass
                _write_sidecar(ev_sc, sc_payload)
            except Exception:  # noqa: BLE001
                pass
            if _write_evidence(root, local, cam, foto_id, frame):
                evidence_counts["written"] += 1
            else:
                evidence_counts["failed"] += 1
                try:
                    if os.path.exists(ev_sc):
                        os.unlink(ev_sc)
                except OSError:
                    pass
                logger.warning(
                    "evidencia: no se pudo escribir el frame completo "
                    "(local=%s cam=%s foto_id=%s); la foto se publica igual",
                    local, cam, foto_id)
        else:
            evidence_counts["no_frame"] += 1
        # 3) JPEG final (lo único que dispara la ingesta).
        tmp = os.path.join(out_dir, "." + name + ".tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(crop)
            os.replace(tmp, target)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise

    publish.evidence_stats = lambda: dict(evidence_counts)
    return publish


class InferenceWorker:
    def __init__(
        self,
        *,
        broker,
        supervisor,
        buffer_for,
        release,
        store,
        cfg,
        sink=None,
        review_store=None,
        identity=None,
        generation: str = "",
        local_id: int = 1,
        review_root: str | None = None,
        det_size=(640, 640),
        det_size_low=(640, 640),
        det_size_high=None,
        min_score: float = 0.3,
        escalate_face_side: float = 48.0,
        escalate_score: float = 0.6,
        escalate_every_negatives: int = 4,
        analyze_fn=None,
        analyze_low_fn=None,
        analyze_high_fn=None,
        decode_fn=None,
        crop_fn=None,
        encode_fn=None,
        clock=time.time,
        idle_sleep: float = 0.05,
        on_face_found=None,
        cfg_for=None,
        facezones_for=None,
        facezones_save=None,
        max_frame_age_s: float = 30.0,
        latency_window: int = 256,
        candidates_path=None,
        profile_ms=None,
        on_sin_identidad=None,
        on_hq_history_request=None,
        on_hq_delivery=None,
        on_retro_feedback=None,
        stage_profiler=None,
        resource_governor=None,
        resource_budget=None,
        storage_protection=None,
        deferred_reserve_every: int = 8,
    ):
        self.broker = broker
        self.supervisor = supervisor
        self.buffer_for = buffer_for
        self.release = release
        self.store = store
        # Config GLOBAL + overrides por cámara (docs/specs/31). `cfg` es una
        # property sobre un thread-local: el pool procesa fotogramas de varias
        # cámaras en hilos distintos sin pisarse la configuración.
        self._base_cfg = cfg
        self._cfg_for = cfg_for or (lambda _cam: self._base_cfg)
        self._tls = threading.local()
        self.sink = sink
        # V4.7 B02: fuente REAL de correspondencia temporal (recupera el
        # fotograma original por frame_id del buffer/retro). None = sin fuente
        # => correspondencia `unknown` y la confirmacion HQ se rechaza.
        self.frame_resolver = None
        # `review_store`/`review_root` quedan por compatibilidad con llamadores
        # antiguos, pero el camino del stream YA NO escribe una bandeja manual.
        self.review_store = review_store
        self.identity = identity or AutonomousIdentityService(
            store, cfg, cfg_for=self._cfg_for,
            hq_ledger_path=os.path.join(
                str(review_root or os.getcwd()), "motor", "logs",
                f"hq_confirm_ledger_{int(local_id or 1)}.json"))
        # V4.6 F05/F08: al cerrar una sesion de identidad se cancelan de forma
        # terminal las esperas HQ asociadas (tambien si el cierre lo inicia el
        # propio servicio).
        try:
            def _on_session_closed(sk, _self=self):
                try:
                    _self._ensure_runtime_attrs()
                    _self._hq_resolve_pending(str(sk), "cancelled")
                except Exception:  # noqa: BLE001
                    pass
            setattr(self.identity, "on_session_closed", _on_session_closed)
        except Exception:  # noqa: BLE001
            pass
        self.generation = str(generation)
        self.local_id = int(local_id)
        self.review_root = review_root or os.getcwd()
        self.det_size = det_size
        self.det_size_low = det_size_low
        self.det_size_high = det_size_high or det_size
        self.min_score = float(min_score)
        self.escalate_face_side = float(escalate_face_side)
        self.escalate_score = float(escalate_score)
        self.escalate_every_negatives = max(1, int(escalate_every_negatives))
        if analyze_fn is not None:
            low = high = analyze_fn
        else:
            low = analyze_low_fn or (
                lambda img: _default_analyze(img, self.det_size_low, self.min_score))
            high = analyze_high_fn or (
                lambda img: _default_analyze(img, self.det_size_high, self.min_score))
        self.analyze_low = low
        self.analyze_high = high
        self.decode = decode_fn or _default_decode
        self.crop = crop_fn or _default_crop
        self.encode = encode_fn or _default_encode
        self.clock = clock
        self.idle_sleep = float(idle_sleep)
        # V4/S05: reserva de progreso para diferidos (1 turno cada N intentos
        # en vivo). No bloquea primeras frescas: 0 la desactiva.
        self.deferred_reserve_every = max(0, int(deferred_reserve_every or 0))
        self._live_since_deferred = 0
        self._deferred_reserve_taken = 0
        self.on_face_found = on_face_found
        # Spec 50, Fase 2: aviso al runner para pedir captura HQ cuando una
        # cara cae por calidad (disparo reactivo). Opcional.
        self.on_sin_identidad = on_sin_identidad
        # V4.9: ruta HQ HISTÓRICA (búfer comprimido del main). Recibe un
        # PassRequest INMUTABLE y devuelve el estado de admisión; si está
        # presente, sustituye a la apertura de main bajo demanda.
        self.on_hq_history_request = on_hq_history_request
        self.on_hq_delivery = on_hq_delivery
        # Trayectoria reciente por pase (session_key) para el PassRequest.
        self._hq_trajectory = collections.OrderedDict()
        self.on_retro_feedback = on_retro_feedback
        # Frescura: un fotograma que ya no representa el presente no se infiere.
        # 0 desactiva la guarda (tests con timestamps históricos).
        self.max_frame_age_s = max(0.0, float(max_frame_age_s))
        # Series acotadas para p50/p95/máx (no crecen sin límite).
        win = max(16, int(latency_window))
        self._latency = collections.deque(maxlen=win)
        self._queue_wait = collections.deque(maxlen=win)
        self._frame_age = collections.deque(maxlen=win)
        self._end_to_end = collections.deque(maxlen=win)
        self.stale_skipped = 0
        self.out_of_order = 0
        self.publish_skipped_stale = 0
        # V4/S02: resultado explícito de cada intento + tiempos monotónicos.
        self.attempt_outcomes: collections.Counter = collections.Counter()
        self.attempts_total = 0
        self.inferences_real = 0
        self.attempt_post_failure = 0
        self.detector_ok_total = 0
        self._attempt_timings = {
            k: collections.deque(maxlen=win) for k in (
                "wait_s", "read_s", "decode_s", "detect_s", "handle_s",
                "publish_s", "total_s")}
        self._last_done: dict[str, int] = {}
        self._last_publish_ts: dict[str, float] = {}
        # Heartbeat del bucle: el runner lo usa para distinguir "worker muerto o
        # bloqueado" de "saturación recuperable".
        self.heartbeat_ts = float(self.clock())
        self.loops = 0
        # Ruta del JSON de candidatos sin identidad (persistencia entre reinicios).
        self.candidates_path = candidates_path

        # Spec 36: pases recientes en memoria (no se leen ficheros en el camino
        # caliente) y ledger de evidencia por identidad. El deque es la guarda de
        # nacimiento: un pase que vuelve a la MISMA posición de otro reciente de
        # otra persona es un corte de pista, no una persona nueva.
        self._recent_passes: deque = deque(maxlen=200)
        self._recent_lock = threading.Lock()
        self.evidence = None
        if bool(getattr(cfg, "identity_evidence", True)):
            try:
                from motor.core.identity_evidence import EvidenceStore
                self.evidence = EvidenceStore(
                    self.review_root or PROYECTO, int(local_id),
                    cap=int(getattr(cfg, "identity_evidence_cap", 80) or 80))
            except Exception:  # noqa: BLE001 — instrumentar nunca rompe el stream
                self.evidence = None

        # F2 (spec 34): zonas de caras autocalibradas. `facezones_for(cam)` y
        # `facezones_save(cam, modelo)` los inyecta el runner (almacén en disco).
        self.facezones_for = facezones_for
        self.facezones_save = facezones_save
        self._zones_models: dict[str, object] = {}
        self._zones_lock = threading.RLock()
        self._zones_pending: dict[str, int] = {}
        self._zones_last_save: dict[str, float] = {}
        self.detect_roi = 0
        self._detect_roi_by_cam: dict[str, int] = {}
        self._detect_calls: dict[str, int] = {}

        self.processed = 0
        self.faces = 0
        self.matches = 0
        self.provisional = 0
        self.reinforced = 0
        self.deferred = 0
        self.discarded = 0
        self.errors = 0
        # Spec 41: detecciones dentro de una región de objeto confirmada que
        # NO crearon identidad (foto enmarcada, cartel, pantalla).
        self.objects_suppressed = 0
        self._object_cache: dict[str, tuple[float, list]] = {}
        self.low_calls = 0
        self.high_calls = 0
        self.escalated = 0
        # A1 (spec 34): escalados resueltos sobre el recorte de la cara (sin
        # pasada 1280 del frame completo).
        self.crop_escalations = 0
        self.low_negatives = 0
        self._negativas: dict[str, int] = {}
        # A3 (spec 34): perfilado por etapa. Sin `RF_PROFILE` no se mide nada.
        self.profile_enabled = bool(getattr(cfg, "profile_enabled", False))
        self._prof: dict[str, tuple[float, int]] = {}
        self._prof_lock = threading.Lock()
        # V3/F1: perfilado por etapa con wall+CPU y percentiles (RF_STAGE_PROFILE,
        # off por defecto). Comparte el perfilador del proceso ("stream") si el
        # runner lo inyecta; si no, se crea perezosamente cuando el flag está on.
        self.stage_profiler = (
            stage_profiler if stage_profiler is not None
            else (get_stage_profiler("stream") if stage_profile_enabled()
                  else None))
        # V3/F2: gestor de recursos opcional (None si el flag está apagado).
        self.resource_governor = resource_governor
        # V3/F14B: presupuesto global compartido y protección de almacenamiento
        # (solo activos si el runner los inyecta; flags off por defecto).
        self.resource_budget = resource_budget
        self.storage_protection = storage_protection
        # V3/F5: conservación de resolución original (flag off por defecto).
        try:
            from motor.core.prefilter import preserve_native_resolution
            self.preserve_native = bool(preserve_native_resolution())
        except Exception:  # noqa: BLE001
            self.preserve_native = False
        self._native_store = None
        if self.preserve_native:
            try:
                from motor.core.stream_buffer import ResolutionReferenceStore
                _pres = (self.resource_budget
                         if self.resource_budget is not None
                         else getattr(self.storage_protection, "presupuesto",
                                      None))
                self._native_store = ResolutionReferenceStore(
                    presupuesto=_pres,
                    owner_id=f"native:{int(local_id)}:{os.getpid()}")
            except Exception:  # noqa: BLE001
                self._native_store = None
        # Admisión a galería (medición).
        self.admitted = 0
        self.admission_skipped = 0
        self.admission_reasons: dict[str, int] = {}
        # Tracks por cámara: lista de (tid, bbox, last_frame_idx, last_ts).
        self._tracks: dict[str, list[tuple[int, tuple, int, float]]] = {}
        self._next_tid = 0
        # A3: candado de decisión (3 hilos comparten worker y servicio).
        self._decision_lock = threading.RLock()
        self.lock_wait_s = 0.0
        # Tiempo que se retiene el candado de decisión (diagnóstico de atascos).
        self._decision_hold_ms: list = []
        # Un solo hilo líder ejecuta identity.tick() por intervalo.
        self._tick_leader_lock = threading.Lock()
        self._tick_leader_last = 0.0
        self.hq_assist_requests = 0
        self.hq_assist_confirmed = 0
        self.hq_assist_rejected = 0
        self.birth_deferred_hq = 0
        # V4.4 U03.03 / V4.5 F02.01: peticiones HQ realmente admitidas y su
        # plazo (reloj monotónico) para diferir el nacimiento. Registro
        # INDEPENDIENTE del de publicación de fotos HQ (ver
        # `_hq_media_pending`): antes ambos contratos compartían `_hq_pending`
        # y se pisaban. Acotado; nunca espera indefinida.
        self._hq_identity_pending: collections.OrderedDict = (
            collections.OrderedDict())
        # V4.10: sesiones con pase HQ histórico admitido (se conservan hasta
        # que el candidato se consume o vence el plazo: el HQ puede tardar
        # 20-30 s y la pista/sesión no debe cerrarse antes).
        self._hq_pending_sessions: dict[str, float] = {}
        self._hq_identity_lock = threading.RLock()
        # Contadores terminales de la espera de identidad (V4.5 F02.02).
        self._hq_identity_terminal: dict[str, int] = {}
        # Metadatos por persona para la admisión (pose/silueta del encoding).
        self._pose_cache: dict[str, str] = {}
        self._sil_cache: dict[str, object] = {}
        self._torso_cache: dict[str, object] = {}
        self.torso_admitted = 0
        self.symmetry_used = 0
        self.profile_resolved = 0
        # Escalera previa al nacimiento (docs/specs/34).
        self.birth_checked = 0
        self.birth_would_assign = 0
        self.birth_ambiguous = 0
        self.birth_assigned = 0
        # C1/C3: escalera de decisión para perfiles/oblicuas.
        self.late_published = 0
        # Fotos HQ del stream: frames de busto (crop + bbox local) acumulados
        # por pista para la restauración multi-frame del worker único.
        self._hq_frames: dict[str, list[tuple[float, object, list[float]]]] = {}
        # Spec 50, Fase 4 / V3/F11B: material de rescate (crop original + kps
        # locales + ts) por pista, cola diferida idempotente, métricas del
        # embudo y executor de un hilo para el rescate asíncrono (prioridad
        # baja, gobernado por F2).
        self._rescue_material: dict[str, list[tuple[object, object, float]]] = {}
        self._rescue_material_event: dict[str, str] = {}
        self._rescue_results: list[dict] = []
        self._rescue_executor = None
        self._rescue_queue = None
        self._rescue_metrics = None
        self._rescue_inflight = 0
        self._recovery_executor = None
        self._recovery_pump_inflight = False
        self._recovery_scheduler = None
        self._rescue_pump_lock = threading.Lock()
        self._rescue_paused_until = 0.0
        self._rescue_fail_streak = 0
        self.rescue_queued = 0
        self.rescue_done = 0
        self.rescue_matched = 0
        self.rescue_rejected = 0
        self.rescue_breaker_trips = 0
        self.body_redetected = 0
        # V3/F8: estados de evidencia y política de conservación (OFF default).
        self._evidence_policy = None
        self.evidence_state_counts: dict[str, int] = {}
        self.evidence_alternatives_removed = 0
        self.evidence_tracks_closed = 0
        # V3/F9: reserva de mejores fotografías por seguimiento (OFF default).
        self._best_photo_pools: dict[str, object] = {}
        self._best_photo_weights = None
        self.best_photo_offered = 0
        self.best_photo_selected = 0
        self.best_photo_alternatives = 0
        self.best_photo_invalid_kept = 0
        self.best_photo_released_bytes = 0
        self.best_photo_persisted = 0
        self.best_photo_updates = 0
        self.best_photo_up_to_date = 0
        self.best_photo_errors = 0
        self._best_photo_last: dict = {}
        # V4/S10: evidencia publicada por pista (para actualizarla de forma
        # idempotente con la ganadora F9, misma foto_id/clave y versión).
        self._published_evidence: dict[str, dict] = {}
        self._best_photo_pending_update: dict[str, dict] = {}
        self._best_photo_state_lock = threading.RLock()
        # V4/S10: medición de codificaciones/decodificaciones reales.
        self.decode_calls = 0
        self.encode_calls = 0
        self._encode_error_jpeg_calls = 0
        # V3/F10: restauración adaptativa (F10L) tras flags; default OFF/sombra.
        self.ae_embedding_fn = None
        self.ae_scorer = None
        self.ae_saturated_fn = None
        self.ae_counters: dict = {
            "planned": 0, "derivatives": 0, "applied": 0,
            "shadow": 0, "good_enough": 0, "saturated": 0,
            "evaluated": 0, "original_selected": 0,
            "original_better": 0, "queued": 0, "denied": 0,
            "chosen": {}, "rejected": {}, "artifacts": {},
        }
        self.ae_last: dict = {}
        self._ae_recent: list = []
        self._ae_seen: dict = {}
        # V3/F7: detección multiescala escalonada (flags OFF por defecto).
        self.multiscale_config = None
        self.multiscale_budget_ok = None
        self.multiscale_detected = 0
        self.multiscale_regions = 0
        self.multiscale_tiles = 0
        self.multiscale_adaptive = 0
        self.multiscale_duplicates = 0
        self.multiscale_calls = 0
        # V4/S12: medición de trabajo adicional, denegaciones y tamaños.
        self.multiscale_denied = 0
        self.multiscale_native_crops = 0
        self.multiscale_repeated_skipped = 0
        self.multiscale_extra_jobs = 0
        self.multiscale_extra_events = 0
        self.multiscale_extra_wall_s = 0.0
        self.multiscale_extra_cpu_s = 0.0
        self.multiscale_face_sizes_native = {}
        self.multiscale_face_sizes_effective = {}
        self.optional_extra_valid = 0
        self.optional_extra_denied = 0
        self._extra_event_state: dict = {}
        self._extra_event_lock = threading.Lock()
        # V4.5 F02.01: registro de PUBLICACIÓN de fotos HQ (foto_id -> rec).
        # Distinto de `_hq_identity_pending` (espera de identidad).
        self._hq_media_pending: dict[str, dict] = {}
        self._hq_media_lock = threading.RLock()
        self.hq_queued = 0
        # V4/S09: consumo real, inferencia, comparación y mejora de evidencia
        # retro HQ; se compara la calidad contra la mejor evidencia publicada
        # de la pista antes de aceptar una nueva foto retrospectiva.
        self.retro_consumed = 0
        self.retro_inferred = 0
        self.retro_faces = 0
        self.retro_compared = 0
        self.retro_improved = 0
        self.retro_not_improved = 0
        self.retro_stale = 0
        self.retro_failed = 0
        self._evidence_best_quality: dict[str, float] = {}
        self.cascade = None
        if bool(getattr(cfg, "stream_cascade", True)):
            try:
                from motor.core.stream_cascade import StreamCascade
                vlm = None
                openai_cmp = None
                if bool(getattr(cfg, "vlm_enabled", False)):
                    try:
                        from motor.core.vlm_local import VLMClient
                        vlm = VLMClient(cfg, self.review_root)
                    except Exception:  # noqa: BLE001
                        vlm = None
                if bool(getattr(cfg, "openai_enabled", False)):
                    try:
                        from motor.core.llm_openai import OpenAICompare
                        openai_cmp = OpenAICompare(cfg, self.review_root)
                    except Exception:  # noqa: BLE001
                        openai_cmp = None
                # 2026-12-04: hasta ahora se construía SIN clientes: el VLM
                # estaba "activo" en .env pero nunca se llamaba.
                self.cascade = StreamCascade(
                    store, cfg, self.review_root, local_id=local_id,
                    vlm=vlm, openai=openai_cmp)
            except Exception:  # noqa: BLE001 — sin escalera se degrada a DEFER
                self.cascade = None

    # -- configuración efectiva -----------------------------------------

    @property
    def cfg(self):
        """Config efectiva del hilo actual (global o de la cámara en curso)."""
        return getattr(getattr(self, "_tls", None), "cfg",
                       getattr(self, "_base_cfg", None))

    @cfg.setter
    def cfg(self, value) -> None:
        self._base_cfg = value

    def usar_camara(self, camera_id):
        """Context manager: fija la config de `camera_id` solo en este hilo."""
        return ContextoCamara(self, camera_id)

    # -- una unidad -----------------------------------------------------

    def _ensure_runtime_attrs(self) -> None:
        if not hasattr(self, "frame_resolver"):
            self.frame_resolver = None
        """Completa los campos de frescura si la instancia no pasó por `__init__`.

        Algunos tests y llamadores antiguos construyen el worker a mano
        (`__new__` + atributos): sin esto, la guarda de frescura rompería con
        `AttributeError` en vez de degradar.
        """
        if not hasattr(self, "max_frame_age_s"):
            self.max_frame_age_s = 0.0
        for _n in ("hq_assist_requests", "hq_assist_confirmed",
                   "hq_assist_rejected", "birth_deferred_hq"):
            if not hasattr(self, _n):
                setattr(self, _n, 0)
        if not hasattr(self, "_hq_identity_pending"):
            self._hq_identity_pending = collections.OrderedDict()
        if not hasattr(self, "_hq_pending_sessions"):
            self._hq_pending_sessions = {}
        if not hasattr(self, "_hq_identity_lock"):
            self._hq_identity_lock = threading.RLock()
        if not hasattr(self, "_hq_identity_terminal"):
            self._hq_identity_terminal = {}
        # V4.6 F03/F04/F09/A10: contadores y estado nuevos que deben existir
        # tambien en workers construidos a mano (tests/llamadores antiguos).
        if not hasattr(self, "_hq_temporal_counts"):
            self._hq_temporal_counts = {}
        for _n in ("hq_assist_shadow_proposed", "hq_assist_shadow_no_change",
                   "hq_assist_shadow_rejected", "hq_assist_temporal_rejected",
                   "hq_assist_direct_confirmed", "hq_assist_duplicates",
                   "hq_assist_no_change", "evidence_readback_ok",
                   "evidence_readback_fail"):
            if not hasattr(self, _n):
                setattr(self, _n, 0)
        # V4/S07: camino opcional (C) y candados de publicación/media.
        if not hasattr(self, "_optional_worker"):
            self._optional_worker = None
        if not hasattr(self, "_optional_start_lock"):
            self._optional_start_lock = threading.Lock()
        if not hasattr(self, "_optional_ready"):
            self._optional_ready = False
        if not hasattr(self, "_publish_lock"):
            self._publish_lock = threading.RLock()
        if not hasattr(self, "_media_lock"):
            self._media_lock = threading.RLock()
        if not hasattr(self, "_optional_budget_ts"):
            self._optional_budget_ts = 0.0
        if not hasattr(self, "optional_extra_faces"):
            self.optional_extra_faces = 0
        if not hasattr(self, "optional_extra_calls"):
            self.optional_extra_calls = 0
        if not hasattr(self, "optional_extra_valid"):
            self.optional_extra_valid = 0
        if not hasattr(self, "optional_extra_denied"):
            self.optional_extra_denied = 0
        if not hasattr(self, "_extra_event_state"):
            self._extra_event_state = {}
        if not hasattr(self, "_extra_event_lock"):
            self._extra_event_lock = threading.Lock()
        if not hasattr(self, "multiscale_denied"):
            self.multiscale_denied = 0
        if not hasattr(self, "multiscale_native_crops"):
            self.multiscale_native_crops = 0
        if not hasattr(self, "multiscale_repeated_skipped"):
            self.multiscale_repeated_skipped = 0
        if not hasattr(self, "multiscale_extra_jobs"):
            self.multiscale_extra_jobs = 0
        if not hasattr(self, "multiscale_extra_events"):
            self.multiscale_extra_events = 0
        if not hasattr(self, "multiscale_extra_wall_s"):
            self.multiscale_extra_wall_s = 0.0
        if not hasattr(self, "multiscale_extra_cpu_s"):
            self.multiscale_extra_cpu_s = 0.0
        if not hasattr(self, "multiscale_face_sizes_native"):
            self.multiscale_face_sizes_native = {}
        if not hasattr(self, "multiscale_face_sizes_effective"):
            self.multiscale_face_sizes_effective = {}
        if not hasattr(self, "stale_skipped"):
            self.stale_skipped = 0
        if not hasattr(self, "out_of_order"):
            self.out_of_order = 0
        if not hasattr(self, "publish_skipped_stale"):
            self.publish_skipped_stale = 0
        if not hasattr(self, "_last_done"):
            self._last_done = {}
        if not hasattr(self, "_last_publish_ts"):
            self._last_publish_ts = {}
        if not hasattr(self, "attempt_outcomes"):
            self.attempt_outcomes = collections.Counter()
            self.attempts_total = 0
            self.inferences_real = 0
            self.attempt_post_failure = 0
            self.detector_ok_total = 0
            self._attempt_timings = {
                k: collections.deque(maxlen=64) for k in (
                    "wait_s", "read_s", "decode_s", "detect_s", "handle_s",
                    "publish_s", "total_s")}
        win = 64
        if not hasattr(self, "_latency"):
            self._latency = collections.deque(maxlen=win)
            self._queue_wait = collections.deque(maxlen=win)
            self._frame_age = collections.deque(maxlen=win)
            self._end_to_end = collections.deque(maxlen=win)
        if not hasattr(self, "heartbeat_ts"):
            clock = getattr(self, "clock", None) or time.time
            self.heartbeat_ts = float(clock())
        if not hasattr(self, "loops"):
            self.loops = 0
        # Spec 41: el filtro de objetos se evalúa en `_apply_decision`, que
        # también usan los tests con worker construido a mano.
        if not hasattr(self, "_object_cache"):
            self._object_cache = {}
        if not hasattr(self, "objects_suppressed"):
            self.objects_suppressed = 0
        if not hasattr(self, "_hq_frames"):
            self._hq_frames = {}
        if not hasattr(self, "_hq_media_pending"):
            self._hq_media_pending = {}
        if not hasattr(self, "_hq_media_lock"):
            self._hq_media_lock = threading.RLock()
        if not hasattr(self, "hq_queued"):
            self.hq_queued = 0
        for _c in ("retro_consumed", "retro_inferred", "retro_faces",
                   "retro_compared", "retro_improved", "retro_not_improved",
                   "retro_stale", "retro_failed"):
            if not hasattr(self, _c):
                setattr(self, _c, 0)
        if not hasattr(self, "_evidence_best_quality"):
            self._evidence_best_quality = {}
        if not hasattr(self, "_rescue_material"):
            self._rescue_material = {}
        if not hasattr(self, "_rescue_material_event"):
            self._rescue_material_event = {}
        if not hasattr(self, "_rescue_results"):
            self._rescue_results = []
        if not hasattr(self, "_rescue_executor"):
            self._rescue_executor = None
        if not hasattr(self, "_rescue_queue"):
            self._rescue_queue = None
        if not hasattr(self, "_rescue_metrics"):
            try:
                from motor.core.rescue_metrics import RescueMetrics
                self._rescue_metrics = RescueMetrics()
            except Exception:  # noqa: BLE001
                self._rescue_metrics = None
        if not hasattr(self, "_rescue_inflight"):
            self._rescue_inflight = 0
        if not hasattr(self, "_recovery_executor"):
            self._recovery_executor = None
        if not hasattr(self, "_recovery_pump_inflight"):
            self._recovery_pump_inflight = False
        if not hasattr(self, "_recovery_scheduler"):
            self._recovery_scheduler = None
        if not hasattr(self, "_rescue_pump_lock"):
            self._rescue_pump_lock = threading.Lock()
        if not hasattr(self, "_rescue_paused_until"):
            self._rescue_paused_until = 0.0
        if not hasattr(self, "_rescue_fail_streak"):
            self._rescue_fail_streak = 0
        # V4/S04: contadores del consumidor de la cola diferida (F3).
        for _c in ("deferred_processed", "deferred_completed",
                   "deferred_missing", "_deferred_reserve_taken"):
            if not hasattr(self, _c):
                setattr(self, _c, 0)
        if not hasattr(self, "_live_since_deferred"):
            self._live_since_deferred = 0
        if not hasattr(self, "deferred_reserve_every"):
            self.deferred_reserve_every = 8
        for _c in ("rescue_queued", "rescue_done", "rescue_matched",
                   "rescue_rejected", "rescue_breaker_trips",
                   "body_redetected"):
            if not hasattr(self, _c):
                setattr(self, _c, 0)
        if not hasattr(self, "_evidence_policy"):
            self._evidence_policy = None
        if not hasattr(self, "evidence_state_counts"):
            self.evidence_state_counts = {}
        if not hasattr(self, "evidence_alternatives_removed"):
            self.evidence_alternatives_removed = 0
        if not hasattr(self, "evidence_tracks_closed"):
            self.evidence_tracks_closed = 0
        if not hasattr(self, "_best_photo_pools"):
            self._best_photo_pools = {}
        if not hasattr(self, "_best_photo_weights"):
            self._best_photo_weights = None
        for _c in ("best_photo_offered", "best_photo_selected",
                   "best_photo_alternatives", "best_photo_invalid_kept",
                   "best_photo_released_bytes", "best_photo_persisted",
                   "best_photo_updates", "best_photo_up_to_date",
                   "best_photo_errors", "decode_calls", "encode_calls",
                   "_encode_error_jpeg_calls"):
            if not hasattr(self, _c):
                setattr(self, _c, 0)
        if not hasattr(self, "_best_photo_last"):
            self._best_photo_last = {}
        if not hasattr(self, "_published_evidence"):
            self._published_evidence = {}
        if not hasattr(self, "_best_photo_pending_update"):
            self._best_photo_pending_update = {}
        if not hasattr(self, "_best_photo_state_lock"):
            self._best_photo_state_lock = threading.RLock()
        if not hasattr(self, "ae_embedding_fn"):
            self.ae_embedding_fn = None
        if not hasattr(self, "ae_scorer"):
            self.ae_scorer = None
        if not hasattr(self, "ae_saturated_fn"):
            self.ae_saturated_fn = None
        if not hasattr(self, "ae_counters"):
            self.ae_counters = {
                "planned": 0, "derivatives": 0, "applied": 0,
                "shadow": 0, "good_enough": 0, "saturated": 0,
                "evaluated": 0, "original_selected": 0,
                "original_better": 0, "queued": 0, "denied": 0,
                "chosen": {}, "rejected": {}, "artifacts": {},
            }
        else:
            for _k in ("evaluated", "original_selected", "original_better",
                       "queued", "denied"):
                self.ae_counters.setdefault(_k, 0)
        if not hasattr(self, "ae_last"):
            self.ae_last = {}
        if not hasattr(self, "_ae_recent"):
            self._ae_recent = []
        if not hasattr(self, "_ae_seen"):
            self._ae_seen = {}
        if not hasattr(self, "multiscale_config"):
            self.multiscale_config = None
        if not hasattr(self, "multiscale_budget_ok"):
            self.multiscale_budget_ok = None
        for _c in ("multiscale_detected", "multiscale_regions",
                   "multiscale_tiles", "multiscale_adaptive",
                   "multiscale_duplicates", "multiscale_calls",
                   "multiscale_denied", "multiscale_native_crops",
                   "multiscale_repeated_skipped", "multiscale_extra_jobs",
                   "multiscale_extra_events"):
            if not hasattr(self, _c):
                setattr(self, _c, 0)
        for _h in ("multiscale_face_sizes_native",
                   "multiscale_face_sizes_effective"):
            if not hasattr(self, _h):
                setattr(self, _h, {})
        if not hasattr(self, "stage_profiler"):
            self.stage_profiler = (get_stage_profiler("stream")
                                   if stage_profile_enabled() else None)
        if not hasattr(self, "resource_governor"):
            self.resource_governor = None
        if not hasattr(self, "resource_budget"):
            self.resource_budget = None
        if not hasattr(self, "storage_protection"):
            self.storage_protection = None
        if not hasattr(self, "rescue_storage_rejected"):
            self.rescue_storage_rejected = 0
        if not hasattr(self, "hq_storage_rejected"):
            self.hq_storage_rejected = 0
        if not hasattr(self, "preserve_native"):
            try:
                from motor.core.prefilter import preserve_native_resolution
                self.preserve_native = bool(preserve_native_resolution())
            except Exception:  # noqa: BLE001
                self.preserve_native = False
        if not hasattr(self, "_native_store"):
            self._native_store = None
        for _c in ("rescue_governor_skipped", "hq_governor_skipped"):
            if not hasattr(self, _c):
                setattr(self, _c, 0)

    # -- V3/F8: estados de evidencia y conservación --------------------

    def _f8_enabled(self) -> bool:
        cfg = self.cfg
        return bool(getattr(cfg, "evidence_states_v3", False)
                    or getattr(cfg, "keep_low_quality", False))

    def _evidence_policy_obj(self):
        pol = getattr(self, "_evidence_policy", None)
        if pol is None:
            pol = qg.EvidenceConservationPolicy(self.cfg, clock=self.clock)
            self._evidence_policy = pol
        return pol

    def _sync_evidence_policy_counters(self, pol) -> None:
        if pol is None:
            return
        self.evidence_alternatives_removed = int(
            getattr(pol, "alternatives_removed", 0) or 0)
        self.evidence_tracks_closed = int(
            getattr(pol, "tracks_closed", 0) or 0)

    def _close_evidence_track(self, session_key: str) -> list:
        pol = getattr(self, "_evidence_policy", None)
        if pol is None:
            return []
        removed = pol.close(str(session_key))
        self._sync_evidence_policy_counters(pol)
        return removed

    @staticmethod
    def _evidence_quality(ctx: dict) -> float:
        try:
            side = float(ctx.get("side") or 0.0)
        except (TypeError, ValueError):
            side = 0.0
        try:
            sharp = float(ctx.get("sharpness") or 0.0)
        except (TypeError, ValueError):
            sharp = 0.0
        try:
            det = float(ctx.get("det_score") or 0.0)
        except (TypeError, ValueError):
            det = 0.0
        # El tamaño manda en el ranking de "mejor candidata" (30 -> 60 px).
        return float(side) + min(1.0, max(0.0, sharp / 100.0)) * 0.5 + det * 0.1

    def _notify_retro(self, kind: str, camera_id: str, n: int = 1) -> None:
        fn = getattr(self, "on_retro_feedback", None)
        if fn is None:
            return
        try:
            fn(kind, str(camera_id or ""), int(n or 1))
        except Exception:  # noqa: BLE001 — la métrica nunca rompe la inferencia
            pass

    def _best_evidence_quality_get(self, key: str) -> float | None:
        d = getattr(self, "_evidence_best_quality", None)
        if not isinstance(d, dict):
            d = self._evidence_best_quality = {}
        v = d.get(str(key or ""))
        try:
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    def _best_evidence_quality_set(self, key: str, quality: float) -> None:
        d = getattr(self, "_evidence_best_quality", None)
        if not isinstance(d, dict):
            d = self._evidence_best_quality = {}
        k = str(key or "")
        if not k:
            return
        try:
            q = float(quality or 0.0)
        except (TypeError, ValueError):
            q = 0.0
        prev = d.get(k)
        if prev is not None:
            try:
                q = max(q, float(prev))
            except (TypeError, ValueError):
                pass
        d[k] = q
        if len(d) > 1024:
            d.pop(next(iter(d)))

    # -- V3/F9: mejor fotografía del recorrido -------------------------

    def _f9_enabled(self) -> bool:
        try:
            from motor.core.quality import best_photo_enabled
            return bool(best_photo_enabled())
        except Exception:  # noqa: BLE001
            return False

    def _f9_weights(self):
        if getattr(self, "_best_photo_weights", None) is None:
            try:
                from motor.core.quality import BestPhotoWeights
                self._best_photo_weights = BestPhotoWeights.desde_entorno()
            except Exception:  # noqa: BLE001
                self._best_photo_weights = None
        return self._best_photo_weights

    def _encode_bytes(self, img, *args, **kwargs) -> bytes:
        """Codifica contando cuántas veces se codifica realmente (V4/S10)."""
        self.encode_calls = int(getattr(self, "encode_calls", 0) or 0) + 1
        return self.encode(img, *args, **kwargs)

    def _photo_score_for_face(self, img, face, bbox, obs, *, global_quality=0.0):
        """Calcula UNA vez la puntuación F9 y reutiliza las medidas de la obs.

        Devuelve ``(PhotoScore, features, side)``. El lado nativo no se amplía
        (`upscale_factor=1.0`); la nitidez normalizada ya viene medida en la
        observación (escala comparable), evitando recalcularla.
        """
        from motor.core import quality as _q
        side = float(getattr(obs, "face_side", 0.0) or 0.0)
        if side <= 0.0 and bbox is not None:
            try:
                side = max(abs(float(bbox[2]) - float(bbox[0])),
                           abs(float(bbox[3]) - float(bbox[1])))
            except (TypeError, ValueError, IndexError):
                side = 0.0
        shar = getattr(obs, "sharpness_norm", None)
        if shar is None:
            shar = float(getattr(obs, "sharpness", 0.0) or 0.0)
        feat = _q.extract_photo_features(
            img, face, native_side_px=side, upscale_factor=1.0,
            sharpness_norm=float(shar))
        ps = _q.score_photo_features(feat, weights=self._f9_weights())
        self._last_photo_features = {
            "score": float(ps.score),
            "features": dict(ps.features),
            "side": side,
            "sharpness_norm": float(shar),
            "global_quality": float(global_quality or 0.0),
        }
        return ps, feat, side

    def _offer_best_photo(self, session_key, img, face, bbox, obs, *,
                          global_quality: float | None = None,
                          crop_payload=None, frame_bytes: bytes | None = None,
                          photo_score=None, photo_features=None,
                          hq_frame=None, candidate_quality: float = 0.0) -> None:
        """Registra una candidata F9 en la reserva de su seguimiento.

        V4/S10: si se ya dispone del recorte codificado (`crop_payload`) y del
        JPEG de evidencia (`frame_bytes`) se reutilizan (no se re-codifica ni se
        vuelve a decodificar). El cálculo de calidad facial se hace una sola vez
        y se comparte con la publicación cuando está disponible.
        """
        if not self._f9_enabled() or not session_key:
            return
        try:
            from motor.core.frame_quality import BestPhotoReserve
            ps = photo_score
            side = float(getattr(obs, "face_side", 0.0) or 0.0)
            shar = getattr(obs, "sharpness_norm", None)
            if shar is None:
                shar = float(getattr(obs, "sharpness", 0.0) or 0.0)
            if ps is None:
                ps, _feat, side = self._photo_score_for_face(
                    img, face, bbox, obs,
                    global_quality=float(global_quality or 0.0))
            else:
                if side <= 0.0 and bbox is not None:
                    try:
                        side = max(abs(float(bbox[2]) - float(bbox[0])),
                                   abs(float(bbox[3]) - float(bbox[1])))
                    except (TypeError, ValueError, IndexError):
                        side = 0.0
            pools = self._best_photo_pools
            pool = pools.get(str(session_key))
            if pool is None:
                pool = BestPhotoReserve(weights=self._f9_weights())
                pools[str(session_key)] = pool
            payload = crop_payload
            if payload is None and img is not None and face is not None:
                try:
                    payload = self.crop(img, face)
                except Exception:  # noqa: BLE001
                    payload = None
            if payload is not None and hasattr(payload, "copy") and not isinstance(
                    payload, (bytes, bytearray, memoryview)):
                try:
                    payload = payload.copy()
                except Exception:  # noqa: BLE001
                    pass
            if payload is None:
                self.best_photo_invalid_kept = int(
                    getattr(self, "best_photo_invalid_kept", 0)) + 1
                return
            cid = str(getattr(obs, "key", "") or
                      f"{session_key}:{int(getattr(obs, 'ts', 0.0) or 0.0)}")
            gq = (float(global_quality) if global_quality is not None
                  else float(candidate_quality or 0.0))
            meta = {
                "camera_id": str(getattr(obs, "camera_id", "")),
                "features": dict(ps.features),
                "effective_native_side_px": ps.effective_native_side_px,
                "global_quality": gq,
                "face_quality": float(ps.score),
                "bbox": [float(v) for v in (bbox or ())],
                "hq_bbox": [float(v) for v in (bbox or ())],
                "sharpness_norm": float(shar),
            }
            if frame_bytes:
                meta["frame_bytes"] = bytes(frame_bytes)
            if hq_frame is not None:
                meta["hq_frame"] = hq_frame
            ok = pool.offer(
                cid, payload=payload,
                ts=float(getattr(obs, "ts", 0.0) or 0.0),
                original_ref=str(getattr(obs, "key", "") or session_key),
                valid=True, global_score=ps.score,
                native_side_px=side, sharpness_norm=float(shar),
                frontality=float(ps.features.get("frontality", 0.0)),
                exposure=float(ps.features.get("illumination", 0.0)),
                global_quality=gq,
                metadata=meta)
            self.best_photo_offered = int(
                getattr(self, "best_photo_offered", 0)) + 1
            if not ok:
                self.best_photo_invalid_kept = int(
                    getattr(self, "best_photo_invalid_kept", 0)) + int(
                        getattr(pool, "invalid_kept", 0) or 0)
            if len(pools) > 256:
                # Límite de memoria: cierra el seguimiento más antiguo.
                old = next(iter(pools))
                self._finalize_best_photo_track(old)
        except Exception:  # noqa: BLE001 — F9 nunca rompe la captura
            pass

    def _best_photo_payload_bytes(self, candidate) -> bytes:
        """Devuelve bytes JPEG del ganador reutilizando el recorte si ya lo es."""
        p = getattr(candidate, "payload", None)
        if p is None:
            return b""
        if isinstance(p, (bytes, bytearray, memoryview)):
            return bytes(p)
        try:
            return self._encode_bytes(np.ascontiguousarray(p))
        except Exception:  # noqa: BLE001
            try:
                return self.encode(np.ascontiguousarray(p))
            except Exception:  # noqa: BLE001
                return b""

    def _publish_best_photo_update(self, session_key) -> bool:
        """Publica/actualiza la evidencia con la mejor foto elegida (V4/S10).

        - misma pista/sesión y misma `foto_id` (la ingesta PHP actualiza la
          MISMA evidencia, no crea otra),
        - clave de sink versionada (`best_photo:<gen>:<track>:vN`) para que un
          reintento sea idempotente y una mejora posterior avance de versión,
        - nunca sustituye si la publicada ya puntúa igual o mejor,
        - conserva el original ganador (no derivados),
        - llega a disco aunque no haya job HQ pendiente.
        """
        key = str(session_key or "")
        if not key:
            return False
        with getattr(self, "_best_photo_state_lock", threading.RLock()):
            pending = (getattr(self, "_best_photo_pending_update", {}) or {}).get(key)
            rec = (getattr(self, "_published_evidence", {}) or {}).get(key)
        if not pending or not rec or self.sink is None:
            return False
        best = pending.get("best")
        if best is None or getattr(best, "payload", None) is None:
            with getattr(self, "_best_photo_state_lock", threading.RLock()):
                self._best_photo_pending_update.pop(key, None)
            return False
        try:
            prev_score = float(rec.get("photo_score") or -1.0)
            new_score = float(getattr(best, "global_score", 0.0) or 0.0)
            if prev_score >= 0.0 and new_score <= prev_score + 1e-9:
                with getattr(self, "_best_photo_state_lock", threading.RLock()):
                    self._best_photo_pending_update.pop(key, None)
                self.best_photo_up_to_date = int(
                    getattr(self, "best_photo_up_to_date", 0)) + 1
                return False
            crop = self._best_photo_payload_bytes(best)
            if not crop:
                self.best_photo_errors = int(
                    getattr(self, "best_photo_errors", 0)) + 1
                return False
            meta = dict(getattr(best, "metadata", None) or {})
            frame = meta.get("frame_bytes") or rec.get("frame") or b""
            version = int(rec.get("version") or 0) + 1
            gen = str(getattr(self, "generation", "") or "")
            rep_key = f"best_photo:{gen}:{key}:v{version}"
            bbox = meta.get("bbox") or rec.get("bbox") or []
            side = float(getattr(best, "native_side_px", 0.0) or 0.0)
            decision_fields = dict(rec.get("decision_fields") or {})
            ctx_meta = dict(rec.get("ctx_fields") or {})
            payload_decision = {
                "key": rep_key,
                "generation": gen,
                "event_id": rec.get("event_id"),
                "camera_id": rec.get("camera_id"),
                "local_id": rec.get("local_id"),
                "verdict": decision_fields.get("verdict"),
                "reason": decision_fields.get("reason"),
                "sin_rostro": bool(rec.get("sin_rostro")),
                "person": rec.get("person"),
                "score": float(decision_fields.get("score") or 0.0),
                "second": float(decision_fields.get("second") or 0.0),
                "second_person": decision_fields.get("second_person"),
                "det_score": float(decision_fields.get("det_score") or 0.0),
                "face_side": side,
                "pose": ctx_meta.get("pose"),
                "yaw": float(ctx_meta.get("yaw") or 0.0),
                "pitch": float(ctx_meta.get("pitch") or 0.0),
                "crop": crop,
                "frame": frame,
                "bbox": [float(v) for v in (bbox or [])],
                "ts": rec.get("ts"),
                "frame_idx": rec.get("frame_idx"),
                "session_key": key,
                "track_key": key,
                "capture_ts": rec.get("capture_ts", rec.get("ts")),
                "body_track_key": ctx_meta.get("body_track_key"),
                "body_bbox": ctx_meta.get("body_bbox"),
                "face_bbox": ctx_meta.get("face_bbox"),
                "frame_shape": (ctx_meta.get("frame_shape")
                                or rec.get("frame_shape")),
                "sharpness": float(meta.get("sharpness_norm")
                                   or ctx_meta.get("sharpness") or 0.0),
                "faceness": ctx_meta.get("faceness"),
                "calidad": ctx_meta.get("calidad"),
                "foto_id": rec.get("foto_id"),
                "source": ctx_meta.get("source") or "",
                "p_fiable": ctx_meta.get("p_fiable"),
                "apariencia_persona": ctx_meta.get("apariencia_persona"),
                "apariencia_cos": ctx_meta.get("apariencia_cos"),
                "profile_only": bool(ctx_meta.get("profile_only")),
                "evidence_state": rec.get("evidence_state"),
                "evidence_reason": "mejor_fotografia_f9",
                "evidence_role": "principal",
                "evidence_original_ref": str(getattr(best, "original_ref", "") or ""),
                "evidence_track_key": key,
                "size_treatment": rec.get("size_treatment"),
                "evidence_version": version,
                "best_photo": {
                    "candidate_id": str(getattr(best, "candidate_id", "") or ""),
                    "score": round(new_score, 4),
                    "previous_score": (round(float(prev_score), 4)
                                       if prev_score >= 0.0 else None),
                    "global_quality": round(float(getattr(
                        best, "global_quality", 0.0) or 0.0), 4),
                    "native_side_px": round(float(getattr(
                        best, "native_side_px", 0.0) or 0.0), 2),
                    "ts": float(getattr(best, "ts", 0.0) or 0.0),
                    "version": version,
                    "derived": False,
                    "reason": pending.get("reason") or "mejor_original",
                },
                "enhancement": ctx_meta.get("enhancement"),
            }
            # Escritor único (mismo candado que las publicaciones normales).
            plock = getattr(self, "_publish_lock", None)
            if plock is not None:
                plock.acquire()
            try:
                status = self.sink.apply(payload_decision)
            finally:
                if plock is not None:
                    plock.release()
            if status == "applied":
                with getattr(self, "_best_photo_state_lock",
                             threading.RLock()):
                    rec = dict((self._published_evidence.get(key) or rec))
                    rec["version"] = version
                    rec["photo_score"] = new_score
                    rec["frame"] = frame
                    rec["bump"] = int(rec.get("bump", 0) or 0) + 1
                    rec["bbox"] = [float(v) for v in (bbox or [])]
                    self._published_evidence[key] = rec
                    self._best_photo_pending_update.pop(key, None)
                self.best_photo_persisted = int(
                    getattr(self, "best_photo_persisted", 0)) + 1
                self.best_photo_updates = int(
                    getattr(self, "best_photo_updates", 0)) + 1
                try:
                    self._best_photo_last["persisted"] = True
                    self._best_photo_last["version"] = version
                    self._best_photo_last["foto_id"] = rec.get("foto_id")
                except Exception:  # noqa: BLE001
                    pass
                return True
            if status == "duplicate":
                # Ya aplicado en un reintento: no reescribir, conservar.
                with getattr(self, "_best_photo_state_lock",
                             threading.RLock()):
                    self._best_photo_pending_update.pop(key, None)
                self.best_photo_up_to_date = int(
                    getattr(self, "best_photo_up_to_date", 0)) + 1
                return False
            self.best_photo_errors = int(
                getattr(self, "best_photo_errors", 0)) + 1
            return False
        except Exception:  # noqa: BLE001 — la mejora nunca rompe la captura
            self.best_photo_errors = int(
                getattr(self, "best_photo_errors", 0)) + 1
            return False

    def _finalize_best_photo_track(self, session_key) -> None:
        """Cierra la reserva F9 de una pista (elige y libera memoria).

        V4/S10: la ganadora se conserva para actualizar la evidencia en disco
        (aunque no haya HQ pendiente) mediante una actualización idempotente de
        la MISMA foto/pista con control de versión.
        """
        pools = getattr(self, "_best_photo_pools", None)
        if not pools:
            return
        pool = pools.pop(str(session_key), None)
        if pool is None:
            return
        try:
            stats = pool.stats()
            originals_snapshot = []
            if self._ae_enabled():
                try:
                    for _c in pool.candidates():
                        if getattr(_c, "derived", False) or not getattr(
                                _c, "valid", True):
                            continue
                        _p = getattr(_c, "payload", None)
                        if _p is None:
                            continue
                        if isinstance(_p, (bytes, bytearray, memoryview)):
                            _data = bytes(_p)
                        else:
                            try:
                                _data = np.asarray(_p).copy()
                            except Exception:  # noqa: BLE001
                                continue
                        originals_snapshot.append({
                            "id": str(getattr(_c, "candidate_id", "") or ""),
                            "payload": _data,
                            "metadata": dict(getattr(_c, "metadata", None) or {}),
                        })
                except Exception:  # noqa: BLE001
                    originals_snapshot = []
            res = pool.close()
            self.best_photo_released_bytes = int(
                getattr(self, "best_photo_released_bytes", 0)) + int(
                    stats.get("bytes", 0) or 0)
            if res.best_photo is not None:
                self.best_photo_selected = int(
                    getattr(self, "best_photo_selected", 0)) + 1
                self._best_photo_last = {
                    "session_key": str(session_key),
                    "best_photo": res.best_photo.to_dict(),
                    "reason": res.reason,
                    "persisted": False,
                    "alternatives": [
                        c.to_dict() for c in (res.candidates or [])
                        if c is not res.best_photo and not c.derived],
                }
                # Actualiza la evidencia HQ pendiente (misma foto_id/out path,
                # sin crear un avistamiento nuevo) si existe un job abierto.
                try:
                    pending_hq = [r for r in (self._hq_media_pending or {}).values()
                                  if r.get("session_key") == str(session_key)]
                    meta = dict(res.best_photo.metadata or {})
                    if pending_hq and getattr(res.best_photo, "payload", None) is not None:
                        hq = meta.get("hq_frame")
                        if hq is not None:
                            self._hq_frames[str(session_key)] = [hq]
                        fb = meta.get("hq_bbox")
                        if fb is not None and hq is None:
                            self._hq_frames[str(session_key)] = [(
                                float(res.best_photo.global_score),
                                res.best_photo.payload, list(fb))]
                except Exception:  # noqa: BLE001
                    pass
                # V4/S10: guarda la ganadora para persistir/actualizar en C.
                with getattr(self, "_best_photo_state_lock",
                             threading.RLock()):
                    pend = getattr(self, "_best_photo_pending_update", None)
                    if pend is None:
                        pend = self._best_photo_pending_update = {}
                    pend[str(session_key)] = {
                        "best": res.best_photo,
                        "reason": res.reason,
                        "ts": float(getattr(res.best_photo, "ts", 0.0) or 0.0),
                    }
                    if len(pend) > 512:
                        pend.pop(next(iter(pend)))
                # V4/S13: F10 en C sobre los originales de la pista (prioriza
                # el mejor original antes de tratar cualquier degradada).
                try:
                    if originals_snapshot and self._ae_enabled():
                        _bmeta = originals_snapshot[0].get("metadata") or {}
                        self._enqueue_image_enhance(
                            originals_snapshot,
                            session_key=str(session_key),
                            camera_id=str(_bmeta.get("camera_id", "")),
                            frame_idx=int(getattr(res.best_photo, "ts", 0) or 0),
                            ts=float(getattr(res.best_photo, "ts", 0.0) or 0.0),
                            bbox=tuple(_bmeta.get("bbox") or ()),
                            original_id=f"{session_key}:f9")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self._submit_optional(
                        "late_publish",
                        {"best_photo_update": True,
                         "session_key": str(session_key), "decision": None},
                        priority=PRIORIDADES_OPCIONAL["late_publish"],
                        mandatory=True,
                        camera_id=str((res.best_photo.metadata or {}).get(
                            "camera_id", "")),
                        ts=float(getattr(res.best_photo, "ts", 0.0) or 0.0),
                        size_bytes=int(getattr(res.best_photo,
                                               "size_bytes", lambda: 0)()))
                except Exception:  # noqa: BLE001
                    self._publish_best_photo_update(session_key)
            self.best_photo_alternatives = int(
                getattr(self, "best_photo_alternatives", 0)) + max(
                    0, int(stats.get("n", 0) or 0) - 1)
        except Exception:  # noqa: BLE001
            pass

    def _release_track_refs(self, session_key) -> dict:
        """F14B: libera referencias y cachés temporales al cerrar una pista."""
        key = str(session_key or "")
        out = {"session_key": key, "hq": 0, "rescue_material": 0,
               "native": {}}
        if not key:
            return out
        try:
            if self._hq_frames.pop(key, None) is not None:
                out["hq"] = 1
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._rescue_material.pop(key, None) is not None:
                out["rescue_material"] = 1
            evmap = getattr(self, "_rescue_material_event", None)
            if isinstance(evmap, dict):
                evmap.pop(key, None)
        except Exception:  # noqa: BLE001
            pass
        try:
            st = getattr(self, "_native_store", None)
            if st is not None:
                out["native"] = st.release_track(key)
        except Exception:  # noqa: BLE001
            pass
        return out

    # -- V3/F10: restauración adaptativa (F10L) ------------------------

    def _ae_enabled(self) -> bool:
        try:
            from motor.core.prefilter import adaptive_enhancement_enabled
            return bool(adaptive_enhancement_enabled())
        except Exception:  # noqa: BLE001
            return False

    def _ae_shadow(self) -> bool:
        try:
            from motor.core.prefilter import adaptive_enhancement_shadow
            return bool(adaptive_enhancement_shadow())
        except Exception:  # noqa: BLE001
            return True

    def _ae_saturated(self) -> bool:
        """Estado de saturación F2/F10 inyectado (broker/gobernador)."""
        fn = getattr(self, "ae_saturated_fn", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:  # noqa: BLE001
                return True
        try:
            br = getattr(self, "broker", None)
            if br is not None:
                try:
                    st = br.stats() if callable(getattr(br, "stats", None)) else None
                    if isinstance(st, dict) and st.get("saturated"):
                        return True
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if bool(getattr(br, "saturated", False)):
                        return True
                    pend = int(br.pending()) if callable(getattr(br, "pending", None)) else 0
                    mx = int(getattr(br, "max_items", 0) or 0)
                    if mx > 0 and pend >= mx:
                        return True
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
        try:
            gov = getattr(self, "resource_governor", None)
            if gov is not None:
                # V4.8 C04: el estado CRITICO si satura; en ALTO el governor
                # bloqueaba la mejora adaptativa PARA SIEMPRE (todos los
                # contadores AE a 0 con el governor en ALTO por latencia/PSI).
                # Se permite un goteo acotado (1 trabajo por intervalo) que
                # conserva el objetivo de no inundar CPU y produce trabajo real.
                if str(getattr(gov, "estado_efectivo", lambda: getattr(
                        gov, "estado", ""))() or "").upper() == "CRITICO":
                    return True
                permite = getattr(gov, "permite_prioridad", None)
                if callable(permite) and not bool(permite(5)):
                    trickle = getattr(gov, "permite_trickle", None)
                    ok_trickle = False
                    if callable(trickle):
                        try:
                            ok_trickle = bool(trickle("ae", prioridad=5))
                        except Exception:  # noqa: BLE001
                            ok_trickle = False
                    if ok_trickle:
                        self.ae_governor_trickle = int(getattr(
                            self, "ae_governor_trickle", 0)) + 1
                    else:
                        return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _ae_embedding_for(self, face, bbox):
        fn = getattr(self, "ae_embedding_fn", None)
        if callable(fn):
            return lambda im: fn(im)
        kps = getattr(face, "kps", None)
        if kps is None:
            return None
        try:
            arr = np.asarray(kps, dtype=np.float32).reshape(-1, 2).copy()
            x1 = max(0, int(round(float(bbox[0]))))
            y1 = max(0, int(round(float(bbox[1]))))
            arr[:, 0] -= x1
            arr[:, 1] -= y1
        except Exception:  # noqa: BLE001
            return None

        def _emb(im):
            try:
                return self._reembed_generic(im, arr)
            except Exception:  # noqa: BLE001
                return None
        return _emb

    def _ae_scorer_for(self, obs, native_side: float):
        fn = getattr(self, "ae_scorer", None)
        if callable(fn):
            return lambda im: float(fn(im))
        try:
            from motor.core import quality as _q
            import types as _types
            yaw = float(getattr(obs, "yaw", 0.0) or 0.0)
            pitch = float(getattr(obs, "pitch", 0.0) or 0.0)
            det = float(getattr(obs, "det_score", 0.9) or 0.9)
            side0 = float(native_side or 1.0)

            def _score(im):
                try:
                    h, w = np.asarray(im).shape[:2]
                    fake = _types.SimpleNamespace(
                        bbox=(0, 0, int(w), int(h)), det_score=det,
                        pose=(yaw, pitch, 0.0), kps=None)
                    return float(_q.score_face_photo(
                        im, fake, native_side_px=side0,
                        upscale_factor=1.0).score)
                except Exception:  # noqa: BLE001
                    return 0.0
            return _score
        except Exception:  # noqa: BLE001
            return None

    def _ae_evaluate(self, crop, face, bbox, obs):
        """Evalúa F10L sobre el recorte; devuelve (meta_sidecar, img_a_aplicar)."""
        if not self._ae_enabled():
            return None, None
        try:
            from motor.core import adaptive_enhancement as ae
            from motor.core import prefilter as _pf
            arr = crop if isinstance(crop, np.ndarray) else np.asarray(crop)
            if arr is None or arr.size == 0 or arr.ndim not in (2, 3):
                return None, None
            if arr.ndim == 2:
                import cv2
                arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
            elif arr.shape[2] == 4:
                import cv2
                arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
            arr = np.ascontiguousarray(arr)
            cfg_ae = _pf.adaptive_enhancement_config()
            shadow = self._ae_shadow()
            saturated = self._ae_saturated()
            yaw = float(getattr(obs, "yaw", 0.0) or 0.0)
            pitch = float(getattr(obs, "pitch", 0.0) or 0.0)
            side = float(getattr(obs, "face_side", 0.0) or 0.0)
            res = ae.enhance(
                arr, config=cfg_ae,
                embedding_fn=self._ae_embedding_for(face, bbox),
                scorer=self._ae_scorer_for(obs, side),
                saturated=saturated,
                temporal_frames=None, aligned_frames=False,
                yaw=yaw, pitch=pitch)
            labels = [d.label for d in res.derivatives]
            applied_img = None
            applied_labels = []
            if (not shadow) and res.chosen and res.chosen in labels:
                d = next(x for x in res.derivatives if x.label == res.chosen)
                if d.image is not None and getattr(d, "recommended", False):
                    # Solo derivados recomendados (compatibles + mejora); nunca
                    # toca la decisión de identidad ni el frame original.
                    applied_img = np.ascontiguousarray(d.image)
                    applied_labels = [res.chosen]
            artifacts = list(res.plan.artifacts or ())
            reasons = list(res.plan.reasons or ())
            derivs = []
            for d in res.derivatives:
                derivs.append({
                    "label": d.label,
                    "steps": list(d.steps or ()),
                    "identity_cos": (round(float(d.identity_cos), 4)
                                     if d.identity_cos is not None else None),
                    "identity_compatible": d.identity_compatible,
                    "score_original": (round(float(d.score_original), 4)
                                       if d.score_original is not None else None),
                    "score_derivative": (round(float(d.score_derivative), 4)
                                         if d.score_derivative is not None else None),
                    "recommended": bool(d.recommended),
                    "evaluation_only": bool(d.evaluation_only),
                    "reason": str(d.reason or ""),
                })
            meta = {
                "method": "adaptive_enhancement_v1",
                "frames_considered": 1,
                "enabled": True,
                "shadow": bool(shadow),
                "saturated": bool(saturated),
                "good_enough": bool(res.plan.good_enough),
                "planned": [s.name for s in res.plan.steps],
                "treatments_derived": labels,
                "treatments_applied": applied_labels,
                "chosen": res.chosen,
                "reason": "; ".join(reasons),
                "reasons": reasons,
                "skipped": dict(res.plan.skipped or {}),
                "artifacts": artifacts,
                "derivatives": derivs,
                "original_preserved": True,
                "identity_used_original": True,
            }
            # Contadores del worker (métricas opcionales de panel).
            c = self.ae_counters
            c["planned"] = int(c.get("planned", 0)) + len(res.plan.steps)
            c["derivatives"] = int(c.get("derivatives", 0)) + len(labels)
            if res.plan.good_enough:
                c["good_enough"] = int(c.get("good_enough", 0)) + 1
            if shadow:
                c["shadow"] = int(c.get("shadow", 0)) + 1
            if saturated:
                c["saturated"] = int(c.get("saturated", 0)) + 1
            if applied_labels:
                c["applied"] = int(c.get("applied", 0)) + len(applied_labels)
                for lb in applied_labels:
                    ch = c.setdefault("chosen", {})
                    ch[lb] = int(ch.get(lb, 0)) + 1
            for d in res.derivatives:
                if d.reason in ("identity_incompatible", "no_improvement",
                                "embedding_error", "unverified",
                                "evaluation_only", "no_identity_check"):
                    rj = c.setdefault("rejected", {})
                    rj[d.reason] = int(rj.get(d.reason, 0)) + 1
            for a in artifacts:
                ar = c.setdefault("artifacts", {})
                ar[a] = int(ar.get(a, 0)) + 1
            return meta, applied_img
        except Exception:  # noqa: BLE001 — F10 nunca rompe la captura
            return None, None

    def _ae_auto_embedding_fn(self):
        """Embedding de verificación para C (sin restauración generativa)."""
        fn = getattr(self, "ae_embedding_fn", None)
        if callable(fn):
            return fn

        def _emb(im):
            try:
                from motor.core.model import analyze
                faces = analyze(np.ascontiguousarray(im),
                                det_size=(640, 640), min_score=0.2)
                if not faces:
                    return None
                f = max(faces, key=lambda x: float(
                    getattr(x, "det_score", 0.0) or 0.0))
                return getattr(f, "embedding", None)
            except Exception:  # noqa: BLE001
                return None
        return _emb

    @staticmethod
    def _ae_decode_original(payload):
        try:
            import cv2
            if isinstance(payload, np.ndarray):
                arr = payload
            elif isinstance(payload, (bytes, bytearray, memoryview)):
                buf = np.frombuffer(bytes(payload), dtype=np.uint8)
                arr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
            else:
                arr = np.asarray(payload)
            if arr is None or getattr(arr, "size", 0) == 0:
                return None
            if arr.ndim == 2:
                arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
            elif arr.ndim == 3 and arr.shape[2] == 4:
                arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
            return np.ascontiguousarray(arr)
        except Exception:  # noqa: BLE001
            return None

    def _enqueue_image_enhance(self, originals, *, session_key="",
                               camera_id="", local_id=0, frame_idx=0,
                               ts=0.0, bbox=(), event_id="",
                               original_id="") -> str:
        """Encola F10 en C con originales inmutables separados del derivado."""
        if not self._ae_enabled() or not originals:
            return "disabled"
        self._ensure_runtime_attrs()
        key = str(original_id or session_key or "")
        if key:
            with getattr(self, "_best_photo_state_lock",
                         threading.RLock()):
                seen = getattr(self, "_ae_seen", None)
                if seen is None:
                    seen = self._ae_seen = {}
                if key in seen:
                    return "duplicate"
                seen[key] = float(ts or 0.0)
                if len(seen) > 512:
                    seen.pop(next(iter(seen)))
        total = 0
        for o in originals:
            p = o.get("payload") if isinstance(o, dict) else None
            try:
                total += len(p) if isinstance(
                    p, (bytes, bytearray, memoryview)) else int(
                    getattr(p, "nbytes", 0) or 0)
            except Exception:  # noqa: BLE001
                pass
        res = self._submit_optional(
            "image_enhance",
            {"originals": tuple(originals), "session_key": str(session_key or ""),
             "original_id": str(original_id or "")},
            priority=PRIORIDADES_OPCIONAL["image_enhance"],
            mandatory=False, event_id=str(event_id or ""),
            camera_id=str(camera_id or ""), local_id=int(local_id or 0),
            frame_idx=int(frame_idx or 0), ts=float(ts or 0.0),
            geometry=tuple(float(v) for v in (bbox or ())),
            size_bytes=total)
        c = self.ae_counters
        if res in ("queued", "executed_inline",
                   "executed_inline_mandatory", "executed_inline_fallback"):
            c["queued"] = int(c.get("queued", 0) or 0) + 1
        elif res == "dropped_governor":
            c["denied"] = int(c.get("denied", 0) or 0) + 1
        return res

    def _optional_image_enhance(self, msg: OptionalMessage) -> None:
        """V4/S13: F10 exclusivamente en C (diagnóstico + hasta 2 variantes).

        Prioriza otro original mejor de la pista antes de tocar una imagen
        degradada; si ya es suficiente no trata; conserva el original intacto
        y registra parámetros, id original/derivado y resultado. Nunca cambia
        galería ni identidad (no se usa restauración generativa).
        """
        self._ensure_runtime_attrs()
        if not self._ae_enabled():
            return
        p = msg.payload or {}
        originals_raw = list(p.get("originals") or ())
        originals = []
        for o in originals_raw:
            if not isinstance(o, dict):
                continue
            oid = str(o.get("id") or o.get("original_id") or "")
            arr = self._ae_decode_original(o.get("payload"))
            if arr is None:
                continue
            originals.append({"id": oid, "image": arr,
                              "meta": dict(o.get("metadata") or {})})
        c = self.ae_counters
        c["evaluated"] = int(c.get("evaluated", 0) or 0) + 1
        if not originals:
            c["rejected"] = dict(c.get("rejected") or {})
            c["rejected"]["no_original"] = int(
                c["rejected"].get("no_original", 0) or 0) + 1
            return
        try:
            from motor.core import adaptive_enhancement as ae
            from motor.core import prefilter as _pf
            cfg_ae = _pf.adaptive_enhancement_config()
            meta0 = originals[0].get("meta") or {}
            yaw = float(meta0.get("yaw", 0.0) or 0.0)
            pitch = float(meta0.get("pitch", 0.0) or 0.0)
            side = float(meta0.get("side", 0.0) or 0.0)
            det = float(meta0.get("det_score", 0.9) or 0.9)
            if side <= 0.0:
                side = float(min(originals[0]["image"].shape[:2]))
            scorer = self._ae_scorer_for(
                types.SimpleNamespace(yaw=yaw, pitch=pitch, det_score=det),
                side)
            sel = ae.select_best_original(
                originals, config=cfg_ae, scorer=scorer,
                yaw=yaw, pitch=pitch)
            selected_id = str(sel.get("selected_id") or "")
            c["original_selected"] = int(
                c.get("original_selected", 0) or 0) + 1
            # Diagnóstico resumido de TODOS los originales (ids/medidas).
            diag_list = [{
                "original_id": e["id"],
                "good_enough": bool(e["good_enough"]),
                "quality": round(float(e["quality"]), 4),
                "diagnostics": e["diagnostics"].as_dict(),
            } for e in (sel.get("evaluated") or ())]
            if sel.get("recovered_other_original"):
                c["original_better"] = int(
                    c.get("original_better", 0) or 0) + 1
            if sel.get("good_enough"):
                c["good_enough"] = int(c.get("good_enough", 0) or 0) + 1
                meta = {
                    "method": "adaptive_enhancement_v2",
                    "stage": "C_optional",
                    "evaluated": True,
                    "original_id": selected_id,
                    "derivative_id": "",
                    "selected_original_id": selected_id,
                    "recovered_other_original": bool(
                        sel.get("recovered_other_original")),
                    "good_enough": True,
                    "shadow": bool(self._ae_shadow()),
                    "saturated": bool(self._ae_saturated()),
                    "planned": [], "treatments_applied": [],
                    "chosen": None, "reason": "good_enough_original",
                    "artifacts": [], "skipped": {},
                    "diagnostics": (sel["diagnostics"].as_dict()
                                    if sel.get("diagnostics") else {}),
                    "derivatives": [], "original_preserved": True,
                    "identity_used_original": True,
                }
                self._ae_record_result(meta, diag_list)
                return
            shadow = self._ae_shadow()
            saturated = self._ae_saturated()
            res = ae.enhance(
                sel["selected"], config=cfg_ae,
                embedding_fn=self._ae_auto_embedding_fn(),
                scorer=scorer, saturated=saturated,
                temporal_frames=None, aligned_frames=False,
                yaw=yaw, pitch=pitch, original_id=selected_id)
            labels = [d.label for d in res.derivatives]
            applied_img = None
            applied_labels = []
            applied_did = ""
            if not shadow and res.chosen and res.chosen in labels:
                d = next(x for x in res.derivatives
                         if x.label == res.chosen and x.recommended)
                if d.image is not None:
                    applied_img = np.ascontiguousarray(d.image)
                    applied_labels = [res.chosen]
                    applied_did = str(d.derivative_id or "")
            derivs = []
            for d in res.derivatives:
                derivs.append({
                    "label": d.label, "steps": list(d.steps or ()),
                    "original_id": str(d.original_id or selected_id),
                    "derivative_id": str(d.derivative_id or ""),
                    "params": dict(d.params or {}),
                    "artifacts": list(d.artifacts or ()),
                    "identity_cos": (round(float(d.identity_cos), 4)
                                     if d.identity_cos is not None else None),
                    "identity_compatible": d.identity_compatible,
                    "score_original": (round(float(d.score_original), 4)
                                       if d.score_original is not None else None),
                    "score_derivative": (round(float(d.score_derivative), 4)
                                         if d.score_derivative is not None else None),
                    "recommended": bool(d.recommended),
                    "evaluation_only": bool(d.evaluation_only),
                    "reason": str(d.reason or ""),
                })
            meta = {
                "method": "adaptive_enhancement_v2",
                "stage": "C_optional",
                "evaluated": True,
                "original_id": selected_id,
                "derivative_id": applied_did,
                "selected_original_id": selected_id,
                "recovered_other_original": bool(
                    sel.get("recovered_other_original")),
                "good_enough": bool(res.plan.good_enough),
                "shadow": bool(shadow),
                "saturated": bool(saturated),
                "planned": [s.name for s in res.plan.steps],
                "treatments_derived": labels,
                "treatments_applied": applied_labels,
                "chosen": res.chosen,
                "reason": "; ".join(res.plan.reasons or ()),
                "skipped": dict(res.plan.skipped or {}),
                "artifacts": list(res.plan.artifacts or ()),
                "diagnostics": res.diagnostics.as_dict(),
                "derivatives": derivs,
                "original_preserved": True,
                "identity_used_original": True,
                "derivative_separate": bool(applied_img is not None),
            }
            c["planned"] = int(c.get("planned", 0) or 0) + len(res.plan.steps)
            c["derivatives"] = int(c.get("derivatives", 0) or 0) + len(labels)
            if shadow:
                c["shadow"] = int(c.get("shadow", 0) or 0) + 1
            if saturated:
                c["saturated"] = int(c.get("saturated", 0) or 0) + 1
            if applied_labels:
                c["applied"] = int(c.get("applied", 0) or 0) + len(applied_labels)
                ch = c.setdefault("chosen", {})
                for lb in applied_labels:
                    ch[lb] = int(ch.get(lb, 0) or 0) + 1
            for d in res.derivatives:
                if d.reason not in ("recommended",):
                    rj = c.setdefault("rejected", {})
                    rj[d.reason] = int(rj.get(d.reason, 0) or 0) + 1
            for a in (list(res.plan.artifacts or ())
                      + [x for d in res.derivatives for x in (d.artifacts or ())]):
                ar = c.setdefault("artifacts", {})
                ar[a] = int(ar.get(a, 0) or 0) + 1
            self._ae_record_result(meta, diag_list)
            if applied_img is not None:
                # El derivado NO sustituye al original publicado ni a la
                # observación de identidad; se conserva/registra aparte.
                self._ae_store_derivative(meta["derivative_id"], applied_img,
                                          meta)
        except Exception:  # noqa: BLE001 — F10 nunca rompe el worker
            c["rejected"] = dict(c.get("rejected") or {})
            c["rejected"]["error"] = int(c["rejected"].get("error", 0) or 0) + 1

    def _ae_record_result(self, meta: dict, diag_list: list) -> None:
        try:
            self.ae_last = dict(meta)
            rec = dict(meta)
            rec["originals_evaluated"] = diag_list
            with getattr(self, "_best_photo_state_lock", threading.RLock()):
                recent = getattr(self, "_ae_recent", None)
                if recent is None:
                    recent = self._ae_recent = []
                recent.append(rec)
                del recent[:-64]
        except Exception:  # noqa: BLE001
            pass

    def _ae_store_derivative(self, derivative_id: str, image,
                             meta: dict) -> None:
        """Conserva el derivado separado del original (acotado en memoria)."""
        try:
            cache = getattr(self, "_ae_derivatives", None)
            if cache is None:
                cache = self._ae_derivatives = {}
            cache[str(derivative_id)] = {
                "meta": dict(meta), "shape": tuple(image.shape),
            }
            while len(cache) > 32:
                cache.pop(next(iter(cache)))
        except Exception:  # noqa: BLE001
            pass

    # -- V4/S07: camino opcional (C) -------------------------------------

    def _optional_obj(self):
        w = getattr(self, "_optional_worker", None)
        if w is not None:
            return w
        cfg = self.cfg or getattr(self, "_base_cfg", None)
        max_items = int(getattr(cfg, "optional_max_items", 128) or 128)
        max_mb = float(getattr(cfg, "optional_max_bytes_mb", 64.0) or 64.0)
        max_age = float(getattr(cfg, "optional_max_age_s", 30.0) or 30.0)
        w = OptionalWorker(
            self._optional_dispatch,
            max_items=max_items,
            max_bytes=int(max_mb * 1024 * 1024),
            max_age_s=max_age,
            governor=getattr(self, "resource_governor", None),
        )
        self._optional_worker = w
        return w

    def _start_optional(self) -> None:
        """Arranca el único trabajador opcional del proceso (idempotente)."""
        self._ensure_runtime_attrs()
        lock = getattr(self, "_optional_start_lock", None)
        if lock is None:
            lock = self._optional_start_lock = threading.Lock()
        with lock:
            w = self._optional_obj()
            if not getattr(self, "_optional_ready", False):
                w.start()
                self._optional_ready = True

    def _stop_optional(self, *, drain: bool = True) -> None:
        w = getattr(self, "_optional_worker", None)
        if w is None:
            return
        try:
            w.stop(drain=drain)
        except Exception:  # noqa: BLE001
            pass
        self._optional_ready = False

    def _submit_optional_message(self, msg: OptionalMessage) -> str:
        """Envía un mensaje inmutable al camino opcional (C).

        Sin hilo arrancado (tests/llamadas directas) se ejecuta en línea; en
        producción se encola o, si es obligatorio y la cola está llena/cerrada,
        se ejecuta en línea para no perder la publicación.
        """
        self._ensure_runtime_attrs()
        try:
            return self._optional_obj().submit(msg)
        except Exception:  # noqa: BLE001 — nunca rompe el camino inmediato
            try:
                self._optional_dispatch(msg)
                return "executed_inline_fallback"
            except Exception:  # noqa: BLE001
                return "error"

    def _submit_optional(self, kind: str, payload, *, priority=None,
                         mandatory=None, task_id: str = "", event_id: str = "",
                         camera_id: str = "", local_id: int = 0,
                         frame_idx: int = 0, ts: float = 0.0,
                         geometry=(), size_bytes: int = 0) -> str:
        prio = int(priority if priority is not None
                   else PRIORIDADES_OPCIONAL.get(kind, 5))
        mand = bool(mandatory if mandatory is not None
                    else (kind in OBLIGATORIOS))
        msg = OptionalMessage(
            kind=str(kind),
            task_id=str(task_id or f"{kind}:{uuid.uuid4().hex[:8]}"),
            priority=prio, mandatory=mand,
            event_id=str(event_id or ""), camera_id=str(camera_id or ""),
            local_id=int(local_id or 0), frame_idx=int(frame_idx or 0),
            ts=float(ts or 0.0), geometry=tuple(geometry or ()),
            payload=payload, size_bytes=max(0, int(size_bytes or 0)),
            enqueued_at=float(time.monotonic()),
        )
        return self._submit_optional_message(msg)

    @staticmethod
    def _candidate_snapshot(candidate):
        """Copia inmutable mínima del candidato para el camino opcional."""
        bt = []
        for t in (getattr(candidate, "body_tracks", ()) or ()):
            bt.append(dict(t) if isinstance(t, dict) else t)
        roi = getattr(candidate, "roi", None)
        return types.SimpleNamespace(
            candidate_id=str(getattr(candidate, "candidate_id", "") or ""),
            event_id=str(getattr(candidate, "event_id", "") or ""),
            camera_id=str(getattr(candidate, "camera_id", "") or ""),
            local_id=int(getattr(candidate, "local_id", 0) or 0),
            frame_idx=int(getattr(candidate, "frame_idx", 0) or 0),
            frame_ts=float(getattr(candidate, "frame_ts", 0.0) or 0.0),
            source=str(getattr(candidate, "source", "") or ""),
            motion_ratio=float(getattr(candidate, "motion_ratio", 0.0) or 0.0),
            body_tracks=tuple(bt),
            roi=tuple(roi) if roi is not None else None,
        )

    def _enqueue_extra_search(self, candidate, img, *,
                              initial_faces=(), pending=None) -> str:
        """Encola la búsqueda adicional (cuerpo/región) como trabajo C.

        V4/S12: solo se propone si hay regiones pendientes CON indicios
        (cuerpo o ROI con movimiento); se reserva un cupo por evento para no
        encolar trabajo repetido en cada fotograma.
        """
        self._ensure_runtime_attrs()
        cfg = self.cfg
        cfg_ms = self._multiscale_cfg()
        f7_on = bool(cfg_ms is not None
                     and getattr(cfg_ms, "enabled", False))
        if not f7_on and not bool(
                getattr(cfg, "body_redetect_enabled", True)):
            return "disabled"
        try:
            h, w = img.shape[:2]
        except (AttributeError, ValueError, TypeError):
            return "no_shape"
        if h <= 0 or w <= 0:
            return "no_shape"
        if pending is None:
            pending = self._pending_extra_regions(
                candidate, initial_faces, (h, w), cfg_ms)
        pending = tuple(pending or ())
        if not pending:
            return "no_pending"
        cam = str(getattr(candidate, "camera_id", "") or "")
        event_id = str(getattr(candidate, "event_id", "") or "")
        cid = str(getattr(candidate, "candidate_id", "") or "")
        max_jobs = int(getattr(cfg_ms, "max_jobs_per_event", 1) or 1)             if f7_on else 1
        if not self._extra_event_reserve(cam, event_id, cid, max_jobs):
            self.optional_extra_skipped = int(
                getattr(self, "optional_extra_skipped", 0) or 0) + 1
            return "skipped_event_budget"
        nbytes = int(getattr(img, "nbytes", 0) or 0)
        try:
            geo = tuple(float(v) for v in (getattr(candidate, "roi", None) or ()))
        except (TypeError, ValueError):
            geo = ()
        return self._submit_optional(
            "extra_search",
            {"candidate": self._candidate_snapshot(candidate), "img": img,
             "faces": tuple(initial_faces or ()),
             "pending": pending, "f7": bool(f7_on)},
            priority=PRIORIDADES_OPCIONAL["extra_search"],
            mandatory=False,
            event_id=event_id,
            camera_id=cam,
            local_id=int(getattr(candidate, "local_id", 0) or 0),
            frame_idx=int(getattr(candidate, "frame_idx", 0) or 0),
            ts=float(getattr(candidate, "frame_ts", 0.0) or 0.0),
            geometry=geo,
            size_bytes=nbytes,
        )

    def _enqueue_presence_publish(self, candidate, img) -> None:
        """Encola la publicación obligatoria de presencia sin cara."""
        if self.sink is None:
            # Compatibilidad: sin sink no hay nada que publicar (y en tests el
            # método original devuelve "no_sink" sin efectos).
            try:
                self._publish_presencia_sin_cara(candidate, img)
            except Exception:  # noqa: BLE001
                pass
            return
        cfg = self.cfg
        if not bool(getattr(cfg, "stream_publish_presencia_sin_cara", True)):
            return
        if not bool(getattr(cfg, "stream_publish_sin_rostro", True)):
            return
        nbytes = int(getattr(img, "nbytes", 0) or 0)
        try:
            geo = tuple(float(v) for v in (getattr(candidate, "roi", None) or ()))
        except (TypeError, ValueError):
            geo = ()
        self._submit_optional(
            "presence_publish",
            {"candidate": self._candidate_snapshot(candidate), "img": img},
            priority=PRIORIDADES_OPCIONAL["presence_publish"],
            mandatory=True,
            event_id=str(getattr(candidate, "event_id", "") or ""),
            camera_id=str(getattr(candidate, "camera_id", "") or ""),
            local_id=int(getattr(candidate, "local_id", 0) or 0),
            frame_idx=int(getattr(candidate, "frame_idx", 0) or 0),
            ts=float(getattr(candidate, "frame_ts", 0.0) or 0.0),
            geometry=geo,
            size_bytes=nbytes,
        )

    def _optional_dispatch(self, msg: OptionalMessage) -> None:
        kind = str(getattr(msg, "kind", "") or "")
        if kind == "late_publish":
            self._optional_late_publish(msg)
        elif kind == "presence_publish":
            self._optional_presence_publish(msg)
        elif kind == "sin_rostro_publish":
            self._optional_sin_rostro_publish(msg)
        elif kind == "extra_search":
            self._optional_extra_search(msg)
        elif kind == "media_optional":
            self._optional_media(msg)
        elif kind == "image_enhance":
            self._optional_image_enhance(msg)
        elif kind == "maintenance":
            self._optional_maintenance(msg)
        else:
            raise ValueError(f"kind opcional desconocido: {kind}")

    def _optional_late_publish(self, msg: OptionalMessage) -> None:
        """Publicación tardía obligatoria (evidencia ya decidida por sesión)."""
        p = msg.payload or {}
        if p.get("best_photo_update"):
            self._publish_best_photo_update(str(p.get("session_key") or ""))
            return
        decision = p.get("decision")
        ctx = p.get("ctx") or {}
        rep = p.get("rep")
        if decision is None:
            return
        cam = str(getattr(msg, "camera_id", "") or "")
        es_late = bool(p.get("late", True))
        with (self.usar_camara(cam) if cam else _null_ctx()):
            if (es_late and getattr(decision, "action", None) == PROVISIONAL
                    and getattr(self, "cascade", None) is not None
                    and rep is not None):
                dlock = getattr(self, "_decision_lock", None)
                dacq = False
                if dlock is not None:
                    dlock.acquire()
                    dacq = True
                try:
                    decision = self._birth_cascade_late(decision, rep)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    if dacq:
                        dlock.release()
            self._apply_decision(decision, ctx)
            if es_late:
                self.late_published += 1

    def _optional_presence_publish(self, msg: OptionalMessage) -> None:
        """Presencia sin cara: publicación obligatoria fuera del camino B."""
        p = msg.payload or {}
        cand = p.get("candidate")
        img = p.get("img")
        if cand is None or img is None:
            return
        cam = str(getattr(msg, "camera_id", "") or "")
        with (self.usar_camara(cam) if cam else _null_ctx()):
            self._publish_presencia_sin_cara(cand, img)

    def _optional_sin_rostro_publish(self, msg: OptionalMessage) -> None:
        """Publicación obligatoria de un pase sin identidad resuelta."""
        p = msg.payload or {}
        cand = p.get("candidate")
        img = p.get("img")
        decision = p.get("decision")
        if cand is None or img is None or decision is None:
            return
        cam = str(getattr(msg, "camera_id", "") or "")
        with (self.usar_camara(cam) if cam else _null_ctx()):
            # Las mutaciones de sesión/admisión se serializan dentro de
            # `_apply_decision`; el sink lento no retiene el candado de
            # decisión (la primera oportunidad de B sigue libre).
            self._publish_sin_rostro(
                cand, img, p.get("face"), p.get("bbox"), decision,
                p.get("session_key"), p.get("obs"),
                ae_meta=p.get("ae_meta"), ae_image=p.get("ae_image"),
                photo_score=p.get("photo_score"))

    def _enqueue_sin_rostro_publish(self, candidate, img, face, bbox,
                                    decision, session_key, obs, *,
                                    ae_meta=None, ae_image=None,
                                    photo_score=None) -> None:
        """Encola la publicación obligatoria de un pase sin identidad."""
        try:
            d_copy = copy.copy(decision)
        except Exception:  # noqa: BLE001
            d_copy = decision
        try:
            geo = tuple(float(v) for v in (bbox or ()))
        except (TypeError, ValueError):
            geo = ()
        size = int(getattr(img, "nbytes", 0) or 0)
        if ae_image is not None:
            size += int(getattr(ae_image, "nbytes", 0) or 0)
        self._submit_optional(
            "sin_rostro_publish",
            {"candidate": self._candidate_snapshot(candidate), "img": img,
             "face": face, "bbox": bbox, "decision": d_copy,
             "session_key": session_key, "obs": obs,
             "ae_meta": ae_meta, "ae_image": ae_image,
             "photo_score": photo_score},
            priority=PRIORIDADES_OPCIONAL["presence_publish"],
            mandatory=True,
            event_id=str(getattr(candidate, "event_id", "") or ""),
            camera_id=str(getattr(candidate, "camera_id", "") or ""),
            local_id=int(getattr(candidate, "local_id", 0) or 0),
            frame_idx=int(getattr(candidate, "frame_idx", 0) or 0),
            ts=float(getattr(candidate, "frame_ts", 0.0) or 0.0),
            geometry=geo, size_bytes=size)

    def _extra_f7_search(self, cand, img, initial_faces, pending, cfg_ms):
        """F7 en camino C: 1 recorte nativo por evento y luego ampliación."""
        self._ensure_runtime_attrs()
        try:
            h, w = img.shape[:2]
        except (AttributeError, ValueError, TypeError):
            return []
        if h <= 0 or w <= 0:
            return []
        from motor.core.multiscale_detector import (
            detect_region, merge_detections, new_faces, search_signature)
        pending = list(pending or ())
        if not pending:
            pending = self._pending_extra_regions(
                cand, initial_faces, (h, w), cfg_ms)
        if not pending:
            return []
        prio_native = int(getattr(cfg_ms, "priority_extra", 4) or 4)
        if not self._multiscale_budget_counted(prio_native):
            self.optional_extra_denied = int(
                getattr(self, "optional_extra_denied", 0) or 0) + 1
            return []
        # Preferir regiones corporales (indicio fuerte) sobre movimiento.
        target = sorted(
            pending, key=lambda r: (0 if getattr(r, "kind", "") == "body"
                                    else 1))[0]

        def _det_native(im):
            self.multiscale_calls = int(
                getattr(self, "multiscale_calls", 0) or 0) + 1
            out = list(self.analyze_low(im) or [])
            self._record_effective_sizes_raw(out, getattr(im, "shape", None))
            return out

        got, called = detect_region(
            img, _det_native, target, cfg_ms,
            upscale=False, preprocess=False)
        if called:
            self.multiscale_native_crops = int(
                getattr(self, "multiscale_native_crops", 0) or 0) + 1
            self.multiscale_regions = int(
                getattr(self, "multiscale_regions", 0) or 0) + 1
        nuevas_nativas = new_faces(initial_faces, got)
        if nuevas_nativas:
            self.multiscale_detected = int(
                getattr(self, "multiscale_detected", 0) or 0) + len(
                    nuevas_nativas)
            self._record_native_sizes(nuevas_nativas)
        iou = float(getattr(cfg_ms, "dedupe_iou", 0.35) or 0.35)
        cr = float(getattr(cfg_ms, "center_ratio", 0.35) or 0.35)
        all_faces = merge_detections(
            list(initial_faces) + list(got),
            iou_threshold=iou, center_ratio=cr)
        searched = {search_signature(target, upscale=False,
                                     preprocess=False)}
        restantes = self._pending_extra_regions(
            cand, all_faces, (h, w), cfg_ms)
        nuevas_pipeline = []
        if restantes:
            out2, _res = self._run_staged_core(
                img, cand, all_faces, cfg_ms, regions=restantes,
                pre_searched=searched)
            nuevas_pipeline = new_faces(all_faces, out2)
        return new_faces(
            initial_faces, list(nuevas_nativas) + list(nuevas_pipeline))

    def _optional_extra_search(self, msg: OptionalMessage) -> None:
        """Búsqueda adicional (cuerpo/región) fuera de la primera inferencia."""
        self._ensure_runtime_attrs()
        p = msg.payload or {}
        cand = p.get("candidate")
        img = p.get("img")
        if cand is None or img is None:
            return
        # Orden por pista: no buscar en un fotograma ya superado.
        cam = str(getattr(cand, "camera_id", "") or "")
        try:
            idx = int(getattr(cand, "frame_idx", 0) or 0)
        except (TypeError, ValueError):
            idx = 0
        last_done = getattr(self, "_last_done", {}).get(cam)
        if last_done is not None and idx < int(last_done):
            self.optional_extra_skipped = int(
                getattr(self, "optional_extra_skipped", 0) or 0) + 1
            return
        # Frescura: una búsqueda extra sobre un frame viejo no aporta.
        try:
            max_age = float(getattr(self, "max_frame_age_s", 0.0) or 0.0)
            fts = float(getattr(cand, "frame_ts", 0.0) or 0.0)
            if (max_age > 0.0 and fts > 0.0
                    and (float(self.clock()) - fts) > max_age):
                self.optional_extra_skipped = int(
                    getattr(self, "optional_extra_skipped", 0) or 0) + 1
                return
        except Exception:  # noqa: BLE001
            pass
        self.optional_extra_calls = int(
            getattr(self, "optional_extra_calls", 0) or 0) + 1
        self.multiscale_extra_jobs = int(
            getattr(self, "multiscale_extra_jobs", 0) or 0) + 1
        initial_faces = tuple(p.get("faces") or ())
        pending = p.get("pending") or ()
        cfg_ms = self._multiscale_cfg()
        f7_on = bool(cfg_ms is not None
                     and getattr(cfg_ms, "enabled", False))
        t_busq = time.perf_counter()
        c_busq = cpu_now()
        try:
            if f7_on:
                faces = self._extra_f7_search(
                    cand, img, initial_faces, pending, cfg_ms)
            else:
                with (self.usar_camara(cam) if cam else _null_ctx()):
                    raw = self._redetect_body(img, cand)
                if initial_faces:
                    from motor.core.multiscale_detector import new_faces
                    faces = new_faces(initial_faces, raw)
                else:
                    faces = list(raw or ())
        except Exception:  # noqa: BLE001 — la búsqueda extra nunca rompe nada
            return
        finally:
            self.multiscale_extra_wall_s = float(getattr(
                self, "multiscale_extra_wall_s", 0.0) or 0.0) + max(
                    0.0, time.perf_counter() - t_busq)
            self.multiscale_extra_cpu_s = float(getattr(
                self, "multiscale_extra_cpu_s", 0.0) or 0.0) + max(
                    0.0, cpu_now() - c_busq)
        if not faces:
            return
        self.body_redetected = int(getattr(self, "body_redetected", 0) or 0) + 1
        self.optional_extra_faces = int(
            getattr(self, "optional_extra_faces", 0) or 0) + len(faces)
        if self.on_face_found is not None:
            try:
                self.on_face_found(cam, getattr(cand, "event_id", ""))
            except Exception:  # noqa: BLE001
                pass
        lock = getattr(self, "_decision_lock", None)
        acquired = False
        if lock is not None:
            lock.acquire()
            acquired = True
        try:
            with (self.usar_camara(cam) if cam else _null_ctx()):
                for fidx, face in enumerate(faces):
                    antes_ok = (int(getattr(self, "matches", 0))
                                + int(getattr(self, "provisional", 0))
                                + int(getattr(self, "reinforced", 0)))
                    self._handle(cand, img, face, fidx)
                    despues_ok = (int(getattr(self, "matches", 0))
                                  + int(getattr(self, "provisional", 0))
                                  + int(getattr(self, "reinforced", 0)))
                    if despues_ok > antes_ok:
                        self.optional_extra_valid = int(
                            getattr(self, "optional_extra_valid", 0) or 0) + 1
        finally:
            if acquired:
                lock.release()
        self._drain_pending()

    def _optional_media(self, msg: OptionalMessage) -> None:
        """HQ / mejor fotografía / volcado HQ (opcional, sin bloquear B)."""
        p = msg.payload or {}
        img = p.get("img")
        face = p.get("face")
        bbox = p.get("bbox")
        obs = p.get("obs")
        key = p.get("session_key")
        cam = str(getattr(msg, "camera_id", "") or "")
        lock = getattr(self, "_media_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            with (self.usar_camara(cam) if cam else _null_ctx()):
                hq_frame = None
                if p.get("hq") and img is not None:
                    hq_frame = self._remember_hq_frame(key, img, face, bbox)
                if (p.get("best") and obs is not None
                        and (img is not None or p.get("crop_payload") is not None)):
                    self._offer_best_photo(
                        key, img, face, bbox, obs,
                        global_quality=p.get("global_quality"),
                        crop_payload=p.get("crop_payload"),
                        frame_bytes=p.get("frame_bytes"),
                        photo_score=p.get("photo_score"),
                        photo_features=p.get("photo_features"),
                        hq_frame=hq_frame)
                if p.get("flush_hq"):
                    self._flush_stream_hq(force=False)
        finally:
            if lock is not None:
                lock.release()

    def _optional_maintenance(self, msg: OptionalMessage) -> None:
        p = msg.payload or {}
        if p.get("op") == "consolidation":
            self._enqueue_consolidation(str(p.get("person") or ""))

    def _optional_stats(self) -> dict:
        w = getattr(self, "_optional_worker", None)
        st = w.stats() if w is not None else {
            "started": False, "alive": False, "workers": 1,
            "queued": 0, "executed": 0, "errors": 0,
            "inline_mandatory": 0, "inline_executed": 0,
            "dropped_governor": 0, "dropped_capacity": 0,
            "dropped_bytes": 0, "dropped_age": 0, "dropped_shutdown": 0,
            "priorities": dict(PRIORIDADES_OPCIONAL),
        }
        st["extra_search_calls"] = int(
            getattr(self, "optional_extra_calls", 0) or 0)
        st["extra_search_faces"] = int(
            getattr(self, "optional_extra_faces", 0) or 0)
        st["extra_search_skipped"] = int(
            getattr(self, "optional_extra_skipped", 0) or 0)
        st["extra_search_valid"] = int(
            getattr(self, "optional_extra_valid", 0) or 0)
        st["extra_search_denied"] = int(
            getattr(self, "optional_extra_denied", 0) or 0)
        st["paths"] = {
            "A_capture_evidence": "capture_worker+broker",
            "B_first_inference": "process_once",
            "C_optional": "optional-worker",
        }
        return st

    def _renew_resource_budget(self) -> None:
        """V4/S07: renueva el TTL de las reservas de ESTE proceso.

        El presupuesto global es un fichero con `flock` compartido por los
        procesos del servidor; sin latido, una reserva viva caducaría por TTL
        y otro motor podría sobrecomprometer la memoria. La renovación es
        periódica (cada ~5 s < TTL 15 s) y barata (una escritura atómica).
        """
        pres = getattr(self, "resource_budget", None)
        if pres is None:
            return
        fn = getattr(pres, "renovar_proceso", None)
        if not callable(fn):
            return
        try:
            fn(pid=os.getpid())
        except Exception:  # noqa: BLE001 — el presupuesto nunca rompe el bucle
            pass

    def process_once(self) -> int:
        self._ensure_runtime_attrs()
        # V4.5 F02.03: mantenimiento de esperas HQ aunque no llegue trafico
        # (el vencimiento produce resultado terminal sin esperar a otro frame).
        try:
            self._hq_prune_pending()
        except Exception:  # noqa: BLE001
            pass
        pop_meta = getattr(self.broker, "pop_with_meta", None)
        if pop_meta is not None:
            candidate, queue_wait_s = pop_meta()
        else:  # brokers antiguos/fakes
            candidate, queue_wait_s = self.broker.pop(), 0.0
        if candidate is None:
            return 0
        before = int(getattr(self, "processed", 0) or 0)
        out = self._process_candidate(candidate, queue_wait_s=queue_wait_s)
        if int(getattr(self, "processed", 0) or 0) > before:
            self._live_since_deferred = int(
                getattr(self, "_live_since_deferred", 0) or 0) + 1
        return out

    def process_deferred_once(self) -> int:
        """Consumidor productivo de la cola diferida (V4/S04, F3).

        - Solo se consume cuando no hay trabajo inmediato pendiente/inflight
          (el diferido nunca compite con las primeras frescas).
        - Toma una referencia propia (copia inmutable del JPEG) con TTL y
          descarta si el evento ya quedó resuelto antes de empezar.
        - El resultado es terminal y libera la referencia una sola vez; no
          actualiza `last_done` ni la serie de latencia en vivo.
        """
        self._ensure_runtime_attrs()
        broker = getattr(self, "broker", None)
        take = getattr(broker, "take_deferred", None)
        if take is None:
            return 0
        reserve_due = False
        try:
            pending = int(broker.pending())
            inflight = int(broker.in_flight())
            pf_fn = getattr(broker, "pending_first", None)
            pending_first = int(pf_fn()) if callable(pf_fn) else pending
            reserve_every = int(
                getattr(self, "deferred_reserve_every", 0) or 0)
            reserve_due = (
                reserve_every > 0
                and int(getattr(self, "_live_since_deferred", 0) or 0)
                >= reserve_every)
            # V4/S05: reserva de progreso para diferidos sin impedir las
            # primeras frescas:
            #   - sin trabajo inmediato: consume;
            #   - solo mejoras pendientes (sin primeras): consume;
            #   - con primeras pendientes: un turno reservado cada N intentos.
            if pending == 0 and inflight == 0:
                allowed = True
            elif pending_first == 0:
                allowed = True
            elif reserve_due:
                allowed = True
            else:
                allowed = False
        except Exception:  # noqa: BLE001
            allowed = True
        if not allowed:
            return 0
        try:
            entry = take(ahora=self.clock())
        except TypeError:
            entry = take()
        if not entry:
            return 0
        self._live_since_deferred = 0
        if reserve_due:
            self._deferred_reserve_taken = int(
                getattr(self, "_deferred_reserve_taken", 0) or 0) + 1
        candidate = entry.get("candidate")
        payload = entry.get("payload")
        cid = str(entry.get("candidate_id") or "")
        if candidate is None or not payload:
            self.deferred_missing = int(
                getattr(self, "deferred_missing", 0)) + 1
            try:
                broker.complete_deferred(cid,
                                         result=AttemptResult.MISSING_FRAME)
            except Exception:  # noqa: BLE001
                pass
            return 0
        frame_override = types.SimpleNamespace(
            frame_idx=int(getattr(candidate, "frame_idx", 0) or 0),
            frame_ts=float(getattr(candidate, "frame_ts", 0.0) or 0.0),
            jpeg=payload,
            source=str(getattr(candidate, "source", "") or ""),
        )
        return self._process_candidate(
            candidate, queue_wait_s=0.0, deferred=True,
            frame_override=frame_override)

    def _process_candidate(self, candidate, *, queue_wait_s: float = 0.0,
                           deferred: bool = False,
                           frame_override=None) -> int:
        self._ensure_runtime_attrs()
        started = float(self.clock())
        attempt_mono = time.perf_counter()
        camera_id = str(candidate.camera_id)
        try:
            frame_ts = float(candidate.frame_ts or started)
        except (TypeError, ValueError):
            frame_ts = started
        frame_age = max(0.0, started - frame_ts)
        source = str(getattr(candidate, "source", "") or "")
        es_hq_confirm = source == "hq_confirm"
        es_hq = source in ("hq", "hq_confirm")
        es_retro = source == "retro"
        es_extra = bool(es_hq or es_retro)
        retro_consumed_ok = False
        retro_inferred_ok = False

        outcome = AttemptResult.UNKNOWN
        post_failure = False
        read_s = decode_s = detect_s = handle_s = 0.0
        t_handle = None
        faces = []
        native_frame = None
        count_processed = False
        tls = getattr(self, "_tls", None)
        prev_deferred = bool(getattr(tls, "deferred_mode", False)) if tls else False
        if tls is not None:
            tls.publish_s = 0.0
            # Marca el contexto para publicar como tardío idempotente.
            tls.deferred_mode = bool(deferred)
        phase = "read"
        try:
            # 1) Frescura: no se procesa trabajo obsoleto (ni se publica tarde).
            # El diferido conserva su timestamp original: su TTL se controla al
            # salir de la cola diferida, no por la guarda de frescura en vivo.
            _max_age = float(self.max_frame_age_s or 0.0)
            if es_retro:
                # V4/S09: la recuperación retrospectiva es histórica por
                # definición; se le da su propio TTL acotado, no la frescura
                # en vivo del stream.
                try:
                    _retro_age = float(getattr(
                        self.cfg, "retro_max_age_s", 60.0) or 60.0)
                except Exception:  # noqa: BLE001
                    _retro_age = 60.0
                _max_age = max(_max_age, _retro_age) if _max_age > 0 else _retro_age
            if es_hq_confirm:
                # V4.9: el fotograma HQ histórico se recupera del intervalo del
                # pase (puede tener 20-30 s o más); se le da su propio TTL en
                # lugar de la frescura en vivo del substream.
                _hqctx = getattr(candidate, "hq_context", None)
                if isinstance(_hqctx, dict) and str(
                        _hqctx.get("source_kind") or "") == "hq_history":
                    try:
                        _hist_age = float(getattr(
                            self.cfg, "hq_history_max_age_s", 120.0) or 120.0)
                    except Exception:  # noqa: BLE001
                        _hist_age = 120.0
                    _max_age = (max(_max_age, _hist_age)
                                if _max_age > 0 else _hist_age)
            if (not deferred and _max_age > 0.0
                    and frame_age > _max_age):
                outcome = AttemptResult.STALE
                self.stale_skipped += 1
                if es_retro:
                    self.retro_stale = int(
                        getattr(self, "retro_stale", 0)) + 1
                    self._notify_retro("fallida", camera_id, 1)
                self._record(queue_wait_s, frame_age, 0.0, frame_age, started)
                return 0

            # 2) Orden: nunca un fotograma anterior al ya resuelto de esa cámara.
            # Los candidatos HQ (recorte del main, spec 50) y retro (V4/S09)
            # usan su propio espacio de índices y no compiten con el orden del
            # substream.
            last_done = self._last_done.get(camera_id)
            try:
                frame_idx = int(candidate.frame_idx)
            except (TypeError, ValueError):
                frame_idx = 0
            if (not deferred and not es_extra and last_done is not None
                    and frame_idx < last_done):
                outcome = AttemptResult.OUT_OF_ORDER
                self.out_of_order += 1
                if es_retro:
                    self._notify_retro("fallida", camera_id, 1)
                return 0

            count_processed = True
            try:
                marca_buf = self._stage_t0()
                t_read = time.perf_counter()
                try:
                    frame = (frame_override if frame_override is not None
                             else self.buffer_for(candidate))
                finally:
                    read_s = max(0.0, time.perf_counter() - t_read)
                    self._stage_t1("buffer_read", marca_buf)
                if frame is None:
                    outcome = AttemptResult.MISSING_FRAME
                    if es_retro:
                        self._notify_retro("fallida", camera_id, 1)
                    return 0
                t_decode = self._prof_t0()
                phase = "decode"
                t_dec_mono = time.perf_counter()
                self.decode_calls = int(
                    getattr(self, "decode_calls", 0) or 0) + 1
                img = self.decode(frame.jpeg)
                decode_s = max(0.0, time.perf_counter() - t_dec_mono)
                self._prof_t1("decode", t_decode)
                if img is None:
                    outcome = AttemptResult.DECODE_ERROR
                    if es_retro:
                        self._notify_retro("fallida", camera_id, 1)
                    return 0
                if es_retro and not retro_consumed_ok:
                    # Bytes HQ realmente leídos y decodificados por el
                    # consumidor (no solo contados en el servicio).
                    retro_consumed_ok = True
                    self.retro_consumed = int(
                        getattr(self, "retro_consumed", 0)) + 1
                    self._notify_retro("consumida", camera_id, 1)
                # V3/F5: conservar la referencia ORIGINAL mientras dure el
                # procesado (el análisis usa derivados; el original no se reduce).
                if getattr(self, "preserve_native", False):
                    try:
                        from motor.core.stream_buffer import NativeResolutionFrame
                        native_frame = NativeResolutionFrame.from_original(
                            img, frame_ts=float(candidate.frame_ts or self.clock()),
                            stream_source=str(getattr(candidate, "source", "")
                                              or "stream"),
                            frame_id=str(candidate.candidate_id))
                        if self._native_store is not None:
                            self._native_store.add(
                                candidate.candidate_id, native_frame,
                                event_id=str(candidate.event_id or ""))
                        tls = getattr(self, "_tls", None)
                        if tls is not None:
                            tls.native_frame = native_frame
                    except Exception:  # noqa: BLE001
                        native_frame = None
                with self.usar_camara(candidate.camera_id):
                    phase = "detect"
                    t_det_mono = time.perf_counter()
                    try:
                        # V4.10 (AC07): el candidato `hq_confirm` YA ES el
                        # recorte del ROI (`HistoryFrame.jpeg` = crop). Aplicar
                        # aquí `candidate.roi` (coordenadas del frame ORIGEN)
                        # sobre el recorte ya recortado desplazaba la región de
                        # detección y la cara quedaba fuera -> "sin_caras_en_hq"
                        # (0 evaluaciones biométricas aunque el supervisor
                        # aceptara el candidato). Se detecta sobre el recorte
                        # completo; el mapeo al frame origen lo hace
                        # `_select_hq_face` con `crop_roi`.
                        _det_roi = (None if es_hq_confirm
                                    else getattr(candidate, "roi", None))
                        # AC07/AC05: el recorte HQ vive en su PROPIO espacio de
                        # coordenadas. No se le aplican las zonas aprendidas
                        # del frame completo (ROI distinta) ni se registran
                        # sus caras en ese modelo (contaminaría el aprendizaje).
                        faces = self._detect(
                            img, candidate.camera_id, roi=_det_roi,
                            zones=not es_hq_confirm)
                        # V4/S12: la detección adicional (F7) es SIEMPRE camino
                        # C opcional; B solo hace la detección inicial y decide
                        # si quedan regiones pendientes con indicios. Una cara
                        # grande no resuelve las demás regiones (asociación 1-1).
                        self._record_native_sizes(faces)
                        # Guarda física de cuerpos simultáneos: las otras
                        # detecciones del MISMO fotograma viajan al contexto
                        # de corroboración de ropa (veto, nunca promedio).
                        try:
                            self._tls.frame_faces = list(faces)
                        except Exception:  # noqa: BLE001
                            pass
                        f7_cfg = self._multiscale_cfg()
                        pendientes = self._pending_extra_regions(
                            candidate, faces,
                            getattr(img, "shape", None), f7_cfg)
                        if pendientes:
                            self._enqueue_extra_search(
                                candidate, img, initial_faces=faces,
                                pending=pendientes)
                    finally:
                        detect_s = max(0.0, time.perf_counter() - t_det_mono)
                    # Marcar detector_ok ANTES de procesar caras: un fallo de
                    # publicación posterior no borra la inferencia real (S02).
                    outcome = (AttemptResult.DETECTOR_OK_FACES if faces
                               else AttemptResult.DETECTOR_OK_EMPTY)
                    self._mark_detector_ok(outcome)
                    if es_retro and not retro_inferred_ok:
                        retro_inferred_ok = True
                        self.retro_inferred = int(
                            getattr(self, "retro_inferred", 0)) + 1
                        self._notify_retro("inferida", camera_id, 1)
                        if faces:
                            self.retro_faces = int(
                                getattr(self, "retro_faces", 0)) + 1
                    if es_hq and faces:
                        self.hq_faces = int(getattr(self, "hq_faces", 0)) + 1
                    if faces and self.on_face_found is not None:
                        try:
                            self.on_face_found(candidate.camera_id,
                                               candidate.event_id)
                        except Exception:  # noqa: BLE001
                            pass
                    phase = "handle"
                    t_handle = time.perf_counter()
                    hq_ctx = (getattr(candidate, "hq_context", None)
                              if es_hq_confirm else None)
                    hq_face_idx = 0
                    hq_ambiguous = False
                    if es_hq_confirm:
                        # V4.4 U03.01: la confirmación HQ solo se aplica a UNA
                        # cara inequívocamente asociada al pase de origen. El
                        # mismo hq_context a varias caras (contenido del
                        # defecto) queda prohibido: si no hay correspondencia
                        # única, no se confirma nada ni se procesa como pase
                        # nuevo.
                        hq_face_idx = self._select_hq_face(faces, hq_ctx, img)
                        if hq_face_idx is None:
                            hq_ambiguous = True
                            # V4.9: una selección vacía NO es un intento de
                            # identidad; no incrementa hq_assist_requests ni
                            # hq_assist_rejected (solo se cuenta la selección
                            # fallida con su motivo).
                            self.hq_selection_failed = int(
                                getattr(self, "hq_selection_failed", 0)) + 1
                            reasons = getattr(
                                self, "hq_selection_reasons", None)
                            if reasons is None:
                                reasons = self.hq_selection_reasons = {}
                            if not getattr(faces, "__len__", lambda: 0)():
                                rkey = "sin_caras_en_hq"
                            elif getattr(faces, "__len__", lambda: 0)() > 1:
                                rkey = "multiples_caras_en_hq"
                            else:
                                rkey = "sin_correspondencia"
                            reasons[rkey] = int(reasons.get(rkey, 0)) + 1
                            faces = []
                    for idx, face in enumerate(faces):
                        if hq_ctx is not None and idx == hq_face_idx:
                            self._handle(candidate, img, face, idx,
                                         hq_confirm=hq_ctx)
                        else:
                            self._handle(candidate, img, face, idx)
                        self._drain_pending()
                    if not faces and not hq_ambiguous:
                        # Presencia sin ninguna cara detectada (spec 34): pase
                        # real con cuerpo/ROI pero sin rostro utilizable.
                        # V4/S07: publicación obligatoria fuera de B (encode
                        # JPEG + escritura pueden ser lentos).
                        self._enqueue_presence_publish(candidate, img)
                    handle_s = max(0.0, time.perf_counter() - t_handle)
            except Exception:  # noqa: BLE001
                if phase == "detect":
                    outcome = AttemptResult.DETECTOR_ERROR
                elif phase == "handle":
                    # El detector ya respondió: se conserva detector_ok_* y se
                    # marca el fallo posterior por separado.
                    post_failure = True
                elif phase == "decode":
                    outcome = AttemptResult.DECODE_ERROR
                elif phase == "read":
                    outcome = AttemptResult.MISSING_FRAME
                if es_retro:
                    self.retro_failed = int(
                        getattr(self, "retro_failed", 0)) + 1
                    if not retro_inferred_ok:
                        self._notify_retro("fallida", camera_id, 1)
                self.errors += 1
                if self.errors <= 5 or self.errors % 100 == 0:
                    import traceback
                    traceback.print_exc(file=sys.stderr)
        finally:
            if t_handle is not None and handle_s == 0.0:
                handle_s = max(0.0, time.perf_counter() - t_handle)
            if native_frame is not None:
                try:
                    if self._native_store is not None:
                        self._native_store.release(candidate.candidate_id)
                    else:
                        native_frame.release()
                    tls = getattr(self, "_tls", None)
                    if tls is not None and getattr(tls, "native_frame", None) is native_frame:
                        tls.native_frame = None
                except Exception:  # noqa: BLE001
                    pass
            publish_s = float(getattr(getattr(self, "_tls", None),
                                      "publish_s", 0.0) or 0.0)
            total_s = max(0.0, time.perf_counter() - attempt_mono)
            self._record_attempt(outcome, post_failure, queue_wait_s, read_s,
                                 decode_s, detect_s, handle_s, publish_s,
                                 total_s)
            if deferred:
                self._complete_deferred_attempt(candidate, outcome,
                                                post_failure)
            else:
                self._complete_attempt(candidate, outcome, post_failure)
            if count_processed:
                if deferred:
                    # El diferido NO actualiza last_done ni la serie de
                    # latencia en vivo (evita falsear frescura/orden del stream).
                    self.deferred_processed = int(
                        getattr(self, "deferred_processed", 0)) + 1
                else:
                    self.processed += 1
                    if not es_extra:
                        self._last_done[camera_id] = max(
                            self._last_done.get(camera_id, frame_idx), frame_idx)
                    latency = max(0.0, float(self.clock()) - started)
                    self._record(queue_wait_s, frame_age, latency,
                                 frame_age + latency, started)
                    # V4/S07: el volcado de jobs HQ (escritura JSON) es
                    # opcional y no bloquea la primera inferencia siguiente.
                    if getattr(self, "_hq_media_pending", None):
                        self._submit_optional(
                            "media_optional", {"flush_hq": True},
                            priority=PRIORIDADES_OPCIONAL["media_optional"],
                            mandatory=False, camera_id=camera_id)
                    # V3/F11B: reanuda la cola diferida si el governor F2 volvió
                    # a NORMAL o si venció el due_ts de un reintento (sin hilos
                    # propios). F11B (rescate) queda separado de F3 (cola de
                    # primeros diferidos), que consume `process_deferred_once`.
                    try:
                        if getattr(self, "_rescue_queue", None) is not None:
                            self._rescue_pump()
                    except Exception:  # noqa: BLE001 — nunca rompe el bucle
                        pass
            if deferred and tls is not None:
                tls.deferred_mode = prev_deferred
        return len(faces)

    # -- V4/S02: intentos y tiempos monotónicos --------------------------

    def _mark_detector_ok(self, outcome: AttemptResult) -> None:
        """Marca que el detector respondió correctamente (aunque sea vacío)."""
        self.detector_ok_total = int(
            getattr(self, "detector_ok_total", 0) or 0) + 1

    def _diag_bump(self, name: str, n: int = 1) -> None:
        """Contador ligero de diagnóstico (no altera comportamiento)."""
        try:
            setattr(self, str(name), int(getattr(self, str(name), 0)) + int(n))
        except Exception:  # noqa: BLE001
            pass

    def _notify_hq_delivery(self, candidate, outcome: AttemptResult) -> None:
        """AC08: ACK/NACK real al servicio histórico al terminar el candidato.

        Solo para candidatos ``hq_confirm`` con ``request_id`` del pase. Un
        error de detector/decodificación es NACK (reintentable); una
        inferencia real (aunque sin caras) es ACK de entrega procesada.
        """
        ctx = getattr(candidate, "hq_context", None)
        if isinstance(ctx, dict):
            sk = str(ctx.get("session_key") or "")
            if sk:
                self._hq_pending_session_clear(sk)
        cb = getattr(self, "on_hq_delivery", None)
        if cb is None:
            return
        if str(getattr(candidate, "source", "") or "") != "hq_confirm":
            return
        if not isinstance(ctx, dict):
            return
        rid = str(ctx.get("request_id") or "")
        if not rid:
            return
        ok = outcome in (AttemptResult.DETECTOR_OK_FACES,
                         AttemptResult.DETECTOR_OK_EMPTY)
        member_id = str(ctx.get("recovery_member_id") or "") or None
        try:
            if member_id:
                try:
                    cb(rid, ok, str(getattr(outcome, "value", outcome) or ""),
                       member_id=member_id)
                except TypeError:
                    cb(rid, ok, str(getattr(outcome, "value", outcome) or ""))
            else:
                cb(rid, ok, str(getattr(outcome, "value", outcome) or ""))
        except Exception:  # noqa: BLE001 — nunca rompe la inferencia
            pass

    def _complete_attempt(self, candidate, outcome: AttemptResult,
                          post_failure: bool) -> None:
        """Cierra el intento una sola vez, conservando compatibilidad de fakes."""
        self._notify_hq_delivery(candidate, outcome)
        sup = self.supervisor
        try:
            sup.complete_with(self.release, candidate, result=outcome,
                              post_failure=post_failure)
        except TypeError:
            sup.complete_with(self.release, candidate)

    def _complete_deferred_attempt(self, candidate, outcome: AttemptResult,
                                   post_failure: bool) -> None:
        """Cierra una referencia diferida sin tocar el pin del búfer vivo.

        El payload pertenece al consumidor/cola diferida: se cierra el intento
        en el broker (idempotente) y se suelta la referencia; nunca se llama al
        `release` del worker (eso liberaría un frame del búfer que no es suyo).
        """
        self._notify_hq_delivery(candidate, outcome)
        broker = getattr(self, "broker", None)
        cid = str(getattr(candidate, "candidate_id", "") or "")
        fn = getattr(broker, "complete_deferred", None)
        if callable(fn):
            try:
                fn(cid, result=outcome, post_failure=post_failure)
            except TypeError:
                fn(cid, result=outcome)
            except Exception:  # noqa: BLE001
                pass
            self.deferred_completed = int(
                getattr(self, "deferred_completed", 0)) + 1
        else:
            # Broker antiguo/fake sin soporte diferido: cerrar sin soltar pin.
            try:
                broker.complete(candidate, result=outcome,
                                post_failure=post_failure)
            except Exception:  # noqa: BLE001
                pass

    def _record_attempt(self, outcome: AttemptResult, post_failure: bool,
                        wait_s: float, read_s: float, decode_s: float,
                        detect_s: float, handle_s: float, publish_s: float,
                        total_s: float) -> None:
        key = outcome.value
        self.attempt_outcomes[key] = int(self.attempt_outcomes.get(key, 0)) + 1
        self.attempts_total = int(getattr(self, "attempts_total", 0)) + 1
        real = outcome in (AttemptResult.DETECTOR_OK_FACES,
                           AttemptResult.DETECTOR_OK_EMPTY)
        if real:
            self.inferences_real = int(getattr(self, "inferences_real", 0)) + 1
        if post_failure:
            self.attempt_post_failure = int(
                getattr(self, "attempt_post_failure", 0)) + 1
        timings = getattr(self, "_attempt_timings", None)
        if timings is not None:
            for name, val in (("wait_s", wait_s), ("read_s", read_s),
                              ("decode_s", decode_s), ("detect_s", detect_s),
                              ("handle_s", handle_s), ("publish_s", publish_s),
                              ("total_s", total_s)):
                dq = timings.get(name)
                if dq is not None:
                    dq.append(max(0.0, float(val or 0.0)))

    def attempt_metrics(self) -> dict:
        """Bloque versionado de trazabilidad de intentos (M1/M2, agregados)."""
        timings = getattr(self, "_attempt_timings", {}) or {}
        observed = getattr(self, "attempt_outcomes", {}) or {}
        # Todas las categorías presentes (0 si aún no se han observado) para
        # que un cero real no se confunda con un campo ausente de versión vieja.
        counters = {r.value: int(observed.get(r.value, 0))
                    for r in AttemptResult}
        counters["unknown"] = int(observed.get("unknown", 0))
        return {
            "version": 2,
            "counters": counters,
            "total": int(getattr(self, "attempts_total", 0) or 0),
            "inferences_real": int(getattr(self, "inferences_real", 0) or 0),
            "detector_ok": int(getattr(self, "detector_ok_total", 0) or 0),
            "post_failure": int(getattr(self, "attempt_post_failure", 0) or 0),
            "errors": int(getattr(self, "errors", 0) or 0),
            "timings_monotonic_s": {
                k: self._summary(v) for k, v in timings.items()},
            "clock_domains": {
                "durations": "monotonic_perf_counter",
                "source_frame_ts": "epoch_wall",
                "queue_wait": "broker_wall_clock",
            },
            "privacy": "solo_agregados",
        }

    # -- métricas de latencia -------------------------------------------

    def _record(self, queue_wait_s: float, frame_age_s: float,
                latency_s: float, end_to_end_s: float, started: float) -> None:
        """Guarda una muestra acotada de cada etapa (barato y sin lock global)."""
        self._queue_wait.append(max(0.0, float(queue_wait_s)))
        self._frame_age.append(max(0.0, float(frame_age_s)))
        if latency_s > 0.0:
            self._latency.append(float(latency_s))
        self._end_to_end.append(max(0.0, float(end_to_end_s)))
        self.heartbeat_ts = max(float(self.heartbeat_ts), float(started))

    @staticmethod
    def _summary(samples) -> dict:
        # Copia antes de iterar: los hilos de inferencia añaden muestras al
        # mismo deque mientras el hilo de estado lo resume (deque mutado).
        vals = sorted(float(v) for v in list(samples))
        if not vals:
            return {"n": 0, "p50": 0.0, "p95": 0.0, "max": 0.0, "avg": 0.0}

        def pct(p: float) -> float:
            idx = min(len(vals) - 1, max(0, int(round(p * (len(vals) - 1)))))
            return round(vals[idx], 3)

        return {
            "n": len(vals),
            "p50": pct(0.50),
            "p95": pct(0.95),
            "max": round(vals[-1], 3),
            "avg": round(statistics.fmean(vals), 3),
        }

    # -- V3/F7: detección multiescala / asociación cara-cuerpo --------

    def _multiscale_cfg(self):
        """Config F7 (``RF_MULTISCALE_DETECT`` y knobs); OFF = None/disabled.

        Se cachea por instancia para no leer `.env` en cada candidato.
        """
        cfg = getattr(self, "multiscale_config", None)
        if cfg is not None:
            return cfg
        if hasattr(self, "_multiscale_cfg_cache"):
            return self._multiscale_cfg_cache
        try:
            from motor.core.multiscale_detector import MultiscaleConfig
            cfg = MultiscaleConfig.desde_entorno()
        except Exception:  # noqa: BLE001 — nunca romper la inferencia
            cfg = None
        self._multiscale_cfg_cache = cfg
        return cfg

    def _multiscale_budget(self, prioridad: int) -> bool:
        """Presupuesto F2 para etapas adicionales de F7."""
        fn = getattr(self, "multiscale_budget_ok", None)
        if fn is not None:
            try:
                return bool(fn(int(prioridad)))
            except Exception:  # noqa: BLE001
                return False
        gov = getattr(self, "resource_governor", None)
        if gov is None:
            return True
        try:
            permite = getattr(gov, "permite_prioridad", None)
            if callable(permite):
                return bool(permite(int(prioridad)))
            return True
        except Exception:  # noqa: BLE001 — ante duda no gastar
            return False

    def _multiscale_budget_counted(self, prioridad: int) -> bool:
        ok = False
        try:
            ok = bool(self._multiscale_budget(int(prioridad)))
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            self.multiscale_denied = int(
                getattr(self, "multiscale_denied", 0) or 0) + 1
        return ok

    # -- V4/S12: tamaños, indicios y presupuesto por evento --------------

    @staticmethod
    def _bbox_side_px(face) -> float:
        bb = getattr(face, "bbox", None)
        if bb is None:
            return 0.0
        try:
            return max(abs(float(bb[2]) - float(bb[0])),
                       abs(float(bb[3]) - float(bb[1])))
        except (TypeError, ValueError, IndexError):
            return 0.0

    def _add_size_hist(self, name: str, sides) -> None:
        try:
            from motor.core.multiscale_detector import add_size_hist
            hist = add_size_hist(getattr(self, name, None), sides)
            setattr(self, name, hist)
        except Exception:  # noqa: BLE001
            pass

    def _record_native_sizes(self, faces) -> None:
        sides = [self._bbox_side_px(f) for f in (faces or ())]
        sides = [s for s in sides if s > 0.0]
        if sides:
            self._add_size_hist("multiscale_face_sizes_native", sides)

    def _record_effective_sizes_raw(self, faces, shape) -> None:
        """Registra tamaños en la entrada efectiva del detector.

        ``faces`` están en coordenadas de la imagen ``shape`` que recibió
        ``analyze_low``; el modelo reescala esa entrada a ``det_size_low``.
        """
        if not faces or shape is None:
            return
        try:
            h, w = int(shape[0]), int(shape[1])
        except (TypeError, ValueError, IndexError):
            return
        if h <= 0 or w <= 0:
            return
        det = float(getattr(self, "det_size_low", (640, 640))[0]
                    if isinstance(getattr(self, "det_size_low", None), tuple)
                    else getattr(self, "det_size_low", 640) or 640)
        factor = det / float(max(h, w))
        sides = [self._bbox_side_px(f) * factor for f in faces]
        sides = [s for s in sides if s > 0.0]
        if sides:
            self._add_size_hist("multiscale_face_sizes_effective", sides)

    def _pending_extra_regions(self, candidate, faces, shape, cfg_ms=None):
        """Regiones pendientes con indicios (cuerpo o ROI con movimiento)."""
        try:
            from motor.core.face_body_association import (
                pending_search_regions)
        except Exception:  # noqa: BLE001
            return []
        max_regs = int(getattr(cfg_ms, "max_regions", 4) or 4) if cfg_ms else 4
        min_motion = float(getattr(cfg_ms, "min_motion_indication", 0.04)
                           or 0.04) if cfg_ms else 0.04
        return pending_search_regions(
            getattr(candidate, "body_tracks", ()) or (),
            getattr(candidate, "roi", None), shape, faces,
            motion_ratio=float(getattr(candidate, "motion_ratio", 0.0) or 0.0),
            min_motion=min_motion, max_regions=max_regs)

    def _extra_event_reserve(self, camera_id: str, event_id: str,
                             candidate_id: str, max_jobs: int) -> bool:
        """Reserva el trabajo C adicional por evento (una vez por defecto)."""
        key = (str(camera_id or ""), str(event_id or candidate_id or ""))
        now = time.monotonic()
        with self._extra_event_lock:
            # Podar entradas viejas/cardinalidad acotada (sin crecimiento).
            if len(self._extra_event_state) > 512:
                cutoff = now - 120.0
                for k, v in list(self._extra_event_state.items()):
                    try:
                        if float(v.get("ts", 0.0)) < cutoff:
                            self._extra_event_state.pop(k, None)
                    except Exception:  # noqa: BLE001
                        self._extra_event_state.pop(k, None)
                while len(self._extra_event_state) > 512:
                    self._extra_event_state.pop(
                        next(iter(self._extra_event_state)), None)
            st = self._extra_event_state.get(key)
            if st is None:
                st = {"ts": now, "jobs": 0}
                self._extra_event_state[key] = st
                self.multiscale_extra_events = int(
                    getattr(self, "multiscale_extra_events", 0) or 0) + 1
            if int(st.get("jobs", 0)) >= max(1, int(max_jobs)):
                return False
            st["jobs"] = int(st.get("jobs", 0)) + 1
            st["ts"] = now
            return True

    def _run_staged_core(self, img, candidate, inicial, cfg_ms, *,
                         regions=None, pre_searched=None):
        """Ejecuta F7 (etapas 2-5) sobre regiones pendientes con indicios."""
        from motor.core.multiscale_detector import (
            StagedMultiscalePipeline, new_faces)
        try:
            h, w = img.shape[:2]
        except (AttributeError, ValueError):
            return list(inicial), None
        if h <= 0 or w <= 0:
            return list(inicial), None
        if regions is None:
            regions = self._pending_extra_regions(
                candidate, inicial, (h, w), cfg_ms)
        regions = list(regions or ())
        if not regions:
            return list(inicial), None

        def _det_low(im):
            self.multiscale_calls = int(
                getattr(self, "multiscale_calls", 0) or 0) + 1
            out = list(self.analyze_low(im) or [])
            self._record_effective_sizes_raw(out, getattr(im, "shape", None))
            return out

        def _det_high(im):
            self.multiscale_calls = int(
                getattr(self, "multiscale_calls", 0) or 0) + 1
            out = list(self.analyze_low(im) or [])
            self._record_effective_sizes_raw(out, getattr(im, "shape", None))
            return out

        pipe = StagedMultiscalePipeline(
            _det_low, cfg_ms, detector_high=_det_high,
            budget=self._multiscale_budget_counted)
        res = pipe.run(img, initial_faces=list(inicial), regions=regions,
                       pre_searched=pre_searched)
        out = list(res.faces or [])
        nuevas = new_faces(inicial, out)
        self.multiscale_detected = int(
            getattr(self, "multiscale_detected", 0) or 0) + len(nuevas)
        self.multiscale_regions = int(
            getattr(self, "multiscale_regions", 0) or 0) + int(
                res.regions_searched)
        self.multiscale_tiles = int(
            getattr(self, "multiscale_tiles", 0) or 0) + int(res.tiles_used)
        self.multiscale_native_crops = int(
            getattr(self, "multiscale_native_crops", 0) or 0) + int(
                res.native_crops)
        self.multiscale_repeated_skipped = int(
            getattr(self, "multiscale_repeated_skipped", 0) or 0) + int(
                res.repeated_skipped)
        if res.adaptive_used:
            self.multiscale_adaptive = int(
                getattr(self, "multiscale_adaptive", 0) or 0) + 1
        self.multiscale_duplicates = int(
            getattr(self, "multiscale_duplicates", 0) or 0) + int(
                res.duplicates_removed)
        self._record_native_sizes(nuevas)
        # Compatibilidad de métrica antigua: recuperación con región corporal
        # cuando la detección inicial no vio ninguna cara.
        if not inicial and out and any(
                getattr(r, "kind", "") == "body" for r in regions):
            self.body_redetected = int(
                getattr(self, "body_redetected", 0) or 0) + 1
        return out, res

    def _detect_multiscale_staged(self, img, candidate, faces) -> list:
        """Ejecuta las etapas 2-5 de F7 sobre regiones no resueltas.

        Sustituye la regla «si no hay cara → reintento» por asociación
        cara↔región: cada región corporal/movimiento sin cara recibe búsqueda
        adicional; nunca se inventan personas si no hay regiones con indicios.
        """
        cfg_ms = self._multiscale_cfg()
        if cfg_ms is None or not bool(getattr(cfg_ms, "enabled", False)):
            return faces
        out, _res = self._run_staged_core(
            img, candidate, list(faces or ()), cfg_ms)
        return out

    def _redetect_body(self, img, candidate) -> list:
        """Wrapper con perfilado por etapa de ``_redetect_body_impl``."""
        marca = self._stage_t0()
        try:
            return self._redetect_body_impl(img, candidate)
        finally:
            self._stage_t1("face_redetect", marca)

    def _redetect_body_impl(self, img, candidate) -> list:
        """Reintenta la detección sobre la caja del cuerpo/ROI ampliada (C9).

        Conservador: como mucho 2 cajas por fotograma, ampliación topada por
        `body_redetect_max_side`, y solo cuando la detección normal no vio
        ninguna cara. Las caras se mapean a coordenadas del frame nativo.
        """
        cfg = self.cfg
        if not bool(getattr(cfg, "body_redetect_enabled", True)):
            return []
        try:
            h, w = img.shape[:2]
        except (AttributeError, ValueError):
            return []
        if h <= 0 or w <= 0:
            return []
        cajas = []
        for t in (getattr(candidate, "body_tracks", ()) or ()):
            bb = t.get("bbox") if isinstance(t, dict) else None
            if bb is not None and len(bb) == 4:
                cajas.append([float(v) for v in bb])
        roi = getattr(candidate, "roi", None)
        if not cajas and roi is not None and len(roi) == 4:
            cajas.append([float(v) for v in roi])
        if not cajas:
            return []
        up = float(getattr(cfg, "body_redetect_upscale", 2.5) or 2.5)
        max_side = float(getattr(cfg, "body_redetect_max_side", 1280) or 1280)
        from motor.core.prefilter import upscale_crop

        out = []
        for bb in cajas[:2]:
            # Las pistas llegan normalizadas 0..1; se acepta también px.
            if max(abs(v) for v in bb) <= 1.5:
                px = [bb[0] * w, bb[1] * h, bb[2] * w, bb[3] * h]
            else:
                px = bb
            x1 = max(0, int(round(min(px[0], px[2]))))
            y1 = max(0, int(round(min(px[1], px[3]))))
            x2 = min(w, int(round(max(px[0], px[2]))))
            y2 = min(h, int(round(max(px[1], px[3]))))
            if (x2 - x1) < 16 or (y2 - y1) < 16:
                continue
            crop = img[y1:y2, x1:x2]
            factor = up
            cap = max_side / float(max(x2 - x1, y2 - y1))
            if cap > 0:
                factor = min(factor, cap)
            crop_in = upscale_crop(
                crop, factor,
                denoise=bool(getattr(cfg, "prefilter_denoise", True)),
                max_side=max_side)
            canal = factor if factor > 0 else 1.0
            faces = list(self.analyze_low(crop_in) or [])
            if faces:
                self._record_effective_sizes_raw(
                    faces, getattr(crop_in, "shape", None))
            if not faces:
                continue
            out.extend(self._map_face(f, x1, y1, canal) for f in faces)
        return out

    def _detect(self, img, camera_id: str, roi=None, *, zones=True) -> list:
        """Wrapper con perfilado por etapa de ``_detect_impl``."""
        marca = self._stage_t0()
        lock = getattr(self, "_detect_serial_lock", None)
        if lock is None:
            lock = self._detect_serial_lock = threading.Lock()
        try:
            # El trabajo durable corre en su propio hilo: la detección se
            # serializa con el directo (modelo y contadores compartidos).
            with lock:
                return self._detect_impl(img, camera_id, roi=roi, zones=zones)
        finally:
            self._stage_t1("face_detect", marca)

    def _detect_impl(self, img, camera_id: str, roi=None, *, zones=True) -> list:
        """Detección en dos etapas sobre el frame completo (comportamiento
        actual) o, si la cámara tiene zona aprendida ``ready``, sobre un recorte
        NATIVO de la zona (con ampliación) para ver caras pequeñas.

        ``roi`` es el bbox normalizado de movimiento del frame (opcional); se
        usa para limitar la zona y para no quedarse ciego cuando el movimiento
        cae fuera de las zonas aprendidas. Sin zonas listas el resultado es
        EXACTAMENTE el de antes (frame completo 640/1280).

        ``zones=False`` (V4.10 AC07): la imagen es un RECORTE con su propio
        espacio de coordenadas (p. ej. candidato histórico HQ). No se aplican
        ni se aprenden zonas del frame completo.
        """
        cam = str(camera_id)
        n = self._detect_calls.get(cam, 0) + 1
        self._detect_calls[cam] = n

        if not zones:
            faces = self._two_stage(img, cam)
            if not faces:
                # V4.10 (AC07): recorte HQ aislado. Si la pasada baja (640) no
                # ve la cara (recorte pequeño/borroso/lejano), se intenta la
                # pasada ALTA sobre el mismo recorte antes de declarar vacío.
                try:
                    self.high_calls += 1
                    faces = list(self.analyze_high(img) or [])
                    self._record_effective_sizes_raw(
                        faces, getattr(img, "shape", None))
                except Exception:  # noqa: BLE001 — nunca inventar caras
                    faces = []
            return faces

        cfg = self.cfg
        enabled = bool(getattr(cfg, "facezone_enabled", True))
        model = self._zones_model(cam) if enabled else None
        ready = bool(model is not None and getattr(model, "ready", False))
        explore_every = int(getattr(cfg, "facezone_explore_every", 10) or 0)
        explore = bool(ready and explore_every > 0 and (n % explore_every == 0))

        if enabled and ready and not explore:
            in_roi = self._detect_in_roi(img, cam, model, roi)
            if in_roi is not None:
                faces = in_roi
                self._register_zones(model, faces, img, cam)
                self.detect_roi += 1
                self._detect_roi_by_cam[cam] = self._detect_roi_by_cam.get(cam, 0) + 1
                return faces

        # Frame completo (exploración, sin zonas listas o movimiento fuera de
        # las zonas). Las caras también alimentan el mapa de calor.
        faces = self._two_stage(img, cam)
        if model is not None:
            self._register_zones(model, faces, img, cam)
        return faces

    def _two_stage(self, img, camera_id: str) -> list:
        """Pasada 640 y, solo si hace falta, segunda pasada sobre el RECORTE.

        Una cara que necesita escalado (lado < `escalate_face_side` o
        `det_score` < `escalate_score`) ya NO se re-analiza el frame completo a
        1280: se recorta a su alrededor, se amplía hasta que la cara mida
        ~`escalate_target_side` px y se analiza a 640 (A1, spec 34). Coste
        medido: 2 pasadas de ~460 ms ≈ 920 ms frente a 460 + 1573 ms con el
        frame completo a 1280 → ~640 ms menos por escalado.

        La calidad del embedding también mejora: el detector ve la cara a
        ~190 px (640 / 3.4) en vez de ~18 px, y ArcFace la alinea sobre más
        píxeles reales (menos interpolación, menos ruido de compresión).

        Sin caras, el escalado cada N negativas sigue usando el frame completo.
        Si el recorte no es viable (bbox degenerado) se cae a `analyze_high`
        exactamente como antes (red de seguridad).
        """
        t_low = self._prof_t0()
        low = list(self.analyze_low(img) or [])
        self._record_effective_sizes_raw(low, getattr(img, "shape", None))
        self._prof_t1("detect_low", t_low)
        self.low_calls += 1

        if low:
            self._negativas[camera_id] = 0
            pendientes = [f for f in low if self._needs_escalate(f)]
            if not pendientes:
                return low

            self.escalated += 1
            cfg = self.cfg
            margin = float(getattr(cfg, "escalate_margin", 1.2) or 0.0)
            target = float(getattr(cfg, "escalate_target_side", 112.0) or 112.0)
            max_crop = float(getattr(cfg, "escalate_max_crop", 640) or 640.0)

            extra = []
            for f in pendientes:
                t_esc = self._prof_t0()
                mapped = self._escalate_face_crop(
                    img, f, margin=margin, target=target, max_crop=max_crop)
                self._prof_t1("detect_escalado", t_esc)
                if mapped is None:
                    # Red de seguridad: comportamiento previo (frame completo).
                    self.high_calls += 1
                    t_high = self._prof_t0()
                    high = list(self.analyze_high(img) or [])
                    self._record_effective_sizes_raw(
                        high, getattr(img, "shape", None))
                    self._prof_t1("detect_escalado", t_high)
                    if high:
                        return high
                    return low
                self.crop_escalations += 1
                extra.extend(mapped)
            # Fusiona la pasada baja con lo aportado por cada recorte. Antes el
            # resultado de `analyze_high` SUSTITUÍA a `low`: las demás caras del
            # frame se perdían. La fusión conserva todas y deduplica.
            return self._merge_faces(low, extra)

        self.low_negatives += 1
        n = self._negativas.get(camera_id, 0) + 1
        if n >= self.escalate_every_negatives:
            self._negativas[camera_id] = 0
            self.high_calls += 1
            self.escalated += 1
            high = list(self.analyze_high(img) or [])
            self._record_effective_sizes_raw(
                high, getattr(img, "shape", None))
            return high
        self._negativas[camera_id] = n
        return []

    def _needs_escalate(self, face) -> bool:
        """¿La cara necesita la segunda pasada (pequeña o de score bajo)?"""
        try:
            bbox = getattr(face, "bbox", (0, 0, 0, 0))
            side = max(abs(float(bbox[2]) - float(bbox[0])),
                       abs(float(bbox[3]) - float(bbox[1])))
        except (TypeError, ValueError, IndexError):
            return False
        score = float(getattr(face, "det_score", 1.0) or 0.0)
        return side < self.escalate_face_side or score < self.escalate_score

    def _escalate_face_crop(self, img, face, *, margin: float,
                            target: float, max_crop: float):
        """Analiza el RECORTE ampliado de `face` y lo mapea a `img`.

        Devuelve la lista de caras en coordenadas de `img` (``bbox``/``kps``/
        ``landmarks`` deshecha la ampliación; ``embedding`` intacto) o ``None``
        si el recorte no es viable y procede caer a `analyze_high`.

        Geometría: bbox expandido ``margin`` relativo por lado (1.2 → 3.4x el
        tamaño de la cara), recortado a los límites del frame; el factor de
        escala lleva el lado de la cara a ``target`` px, topado para que el
        lado mayor del recorte no pase de ``max_crop`` (coste acotado).
        """
        try:
            h, w = img.shape[:2]
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
        except (AttributeError, TypeError, ValueError):
            return None
        if h <= 0 or w <= 0:
            return None
        bw, bh = abs(x2 - x1), abs(y2 - y1)
        side = max(bw, bh)
        if side < 2.0 or bw <= 0.0 or bh <= 0.0:
            return None
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        half_w = (bw / 2.0) * (1.0 + 2.0 * margin)
        half_h = (bh / 2.0) * (1.0 + 2.0 * margin)
        rx1 = max(0, min(w - 1, int(round(cx - half_w))))
        ry1 = max(0, min(h - 1, int(round(cy - half_h))))
        rx2 = max(0, min(w, int(round(cx + half_w))))
        ry2 = max(0, min(h, int(round(cy + half_h))))
        cw, ch = rx2 - rx1, ry2 - ry1
        if cw < 8 or ch < 8:
            return None
        # Escala para que la cara mida ~target dentro del recorte; el tope de
        # lado mayor evita pagar resizes/ memoria de recortes enormes.
        factor = target / side
        cap = max_crop / float(max(cw, ch))
        if cap > 0.0:
            factor = min(factor, cap)
        if not (factor > 0.0) or factor != factor:  # NaN o no positivo
            return None

        crop = img[ry1:ry2, rx1:rx2]
        if abs(factor - 1.0) > 1e-3:
            if bool(getattr(self.cfg, "prefilter_enabled", True)):
                from motor.core.prefilter import upscale_crop

                crop_in = upscale_crop(
                    crop, factor,
                    denoise=bool(getattr(self.cfg, "prefilter_denoise", True)),
                    max_side=float(max_crop or 0))
            else:
                import cv2

                interp = cv2.INTER_AREA if factor < 1.0 else cv2.INTER_LINEAR
                crop_in = cv2.resize(crop, None, fx=factor, fy=factor,
                                     interpolation=interp)
        else:
            # Vista sin ampliar: contigua para backends que no admiten vistas.
            crop_in = np.ascontiguousarray(crop)

        faces = list(self.analyze_low(crop_in) or [])
        self._record_effective_sizes_raw(faces, getattr(crop_in, "shape", None))
        self.low_calls += 1
        return [self._map_face(f, rx1, ry1, factor) for f in faces]

    @staticmethod
    def _merge_faces(base, extra, min_iou: float = 0.5) -> list:
        """Fusiona dos listas de caras deduplicando por IoU (coordenadas comunes).

        Para una misma cara se conserva la de MAYOR `det_score` (la del recorte
        ampliado suele serlo, y su embedding es el de más calidad). Una cara
        nueva que no solapa con ninguna se añade: nada de la pasada baja se
        pierde.
        """
        out = list(base)
        for f in extra:
            fbox = getattr(f, "bbox", None)
            best_i, best_v = None, 0.0
            if fbox is not None:
                for i, g in enumerate(out):
                    gbox = getattr(g, "bbox", None)
                    if gbox is None:
                        continue
                    v = iou(fbox, gbox)
                    if v > best_v:
                        best_v, best_i = v, i
            if best_i is not None and best_v >= min_iou:
                fscore = float(getattr(f, "det_score", 0.0) or 0.0)
                gscore = float(getattr(out[best_i], "det_score", 0.0) or 0.0)
                if fscore > gscore:
                    out[best_i] = f
            else:
                out.append(f)
        return out

    # -- perfilado por etapa (A3) ---------------------------------------

    #: Alias de las etapas del profiler antiguo a los nombres canónicos V3.
    _STAGE_CANON = {
        "embed": "feature_extract",
        "decide": "identity_lookup",
        "publish": "evidence_publish",
    }

    def _stage_enabled(self) -> bool:
        sp = getattr(self, "stage_profiler", None)
        return bool(sp is not None and getattr(sp, "enabled", False))

    def _stage_t0(self):
        """Marca (wall, cpu) para el StageProfiler, o None si está apagado."""
        if not self._stage_enabled():
            return None
        return (time.perf_counter(), cpu_now())

    def _stage_t1(self, stage: str, t0) -> None:
        if t0 is None:
            return
        sp = getattr(self, "stage_profiler", None)
        if sp is None or not getattr(sp, "enabled", False):
            return
        wall = time.perf_counter() - t0[0]
        cpu = cpu_now() - t0[1]
        sp.add(stage, wall, cpu)
        alias = self._STAGE_CANON.get(stage)
        if alias:
            sp.add(alias, wall, cpu)

    def _prof_t0(self):
        """Marca de tiempo de la etapa, o None si el perfilado está apagado.

        Activo con cualquiera de los dos flags: ``RF_PROFILE`` (A3, antiguo,
        ``profile_ms``) o ``RF_STAGE_PROFILE`` (V3, ``stage_profile``).
        """
        if getattr(self, "profile_enabled", False) or self._stage_enabled():
            return (time.perf_counter(), cpu_now())
        return None

    def _prof_t1(self, stage: str, t0) -> None:
        if t0 is None:
            return
        if isinstance(t0, tuple):
            wall0, cpu0 = t0
        else:
            wall0, cpu0 = t0, t0
        wall = time.perf_counter() - wall0
        cpu = cpu_now() - cpu0
        if getattr(self, "profile_enabled", False):
            lock = getattr(self, "_prof_lock", None)
            prof = getattr(self, "_prof", None)
            if lock is not None and prof is not None:
                dt_ms = wall * 1000.0
                with lock:
                    total, n = prof.get(stage, (0.0, 0))
                    prof[stage] = (total + dt_ms, n + 1)
        sp = getattr(self, "stage_profiler", None)
        if sp is not None and getattr(sp, "enabled", False):
            sp.add(stage, wall, cpu)
            alias = self._STAGE_CANON.get(stage)
            if alias:
                sp.add(alias, wall, cpu)

    def profile_stats(self) -> dict:
        """Media móvil simple (acumulada) por etapa y nº de muestras."""
        if not getattr(self, "profile_enabled", False):
            return {}
        lock = getattr(self, "_prof_lock", None)
        prof = getattr(self, "_prof", None)
        if lock is None or prof is None:
            return {}
        with lock:
            items = dict(prof)
        return {str(k): {"mean_ms": round(total / n, 3), "n": int(n)}
                for k, (total, n) in items.items() if n > 0}

    def stage_profile_stats(self) -> dict:
        """Estadística por etapa (wall/CPU: media, P50, P95, máx, n)."""
        sp = getattr(self, "stage_profiler", None)
        if sp is None or not getattr(sp, "enabled", False):
            return {}
        return sp.snapshot()

    def _detect_in_roi(self, img, cam: str, model, roi):
        """Detecta sobre el recorte NATIVO de zona(s) indicada(s) y MAPEA.

        Devuelve la lista de caras con ``bbox``/``kps``/``landmarks`` en
        coordenadas del frame nativo, o ``None`` si debe caerse al frame
        completo (sin zonas, caja degenerada o movimiento fuera de las zonas).

        V4/S12: si el movimiento solapa varias zonas, se buscan TODAS las zonas
        indicadas (1-3) y se fusionan las caras: una cara grande en una zona no
        resuelve las demás regiones. Con ``roi`` ausente se mantiene la zona
        mayor (evita multiplicar coste sin indicio). Coste por zona acotado
        (1 recorte nativo + 1 resize topado a 1280 px + 1 pasada 640).
        """
        try:
            h, w = img.shape[:2]
        except (AttributeError, ValueError):
            return None
        if h <= 0 or w <= 0:
            return None

        zonas = list(model.zones() or [])
        if not zonas:
            return None

        if roi is not None:
            try:
                exp = _expand_norm(roi, 0.25)
            except (TypeError, ValueError, IndexError):
                exp = None
            if exp is not None:
                area_exp = _area_norm(exp)
                candidatas = []
                for z in zonas:
                    inter = _intersect_norm(z, exp)
                    if inter is None:
                        continue
                    a = _area_norm(inter)
                    zarea = _area_norm(z)
                    # Fracción sobre el MENOR de los dos: cubre tanto "la
                    # persona (movimiento) es más grande que la zona" como
                    # "la zona es grande y el movimiento la ocupa en parte".
                    denom = max(1e-9, min(area_exp, zarea))
                    score = a / denom
                    if score >= 0.5:
                        candidatas.append((score, zarea, inter))
                # El movimiento debe caer MAYORITARIAMENTE dentro de alguna
                # zona; si no, se vuelve al frame completo (no perder caras
                # que aparezcan fuera de lo aprendido).
                if not candidatas:
                    return None
                candidatas.sort(key=lambda t: (-t[0], -t[1]))
                cajas = [c[2] for c in candidatas[:max(1, int(
                    getattr(model, "max_zonas", 3) or 3))]]
            else:
                cajas = [max(zonas, key=_area_norm)]
        else:
            cajas = [max(zonas, key=_area_norm)]

        objetivo = float(getattr(self.cfg, "facezone_target_side_px", 64.0))
        up_max = float(getattr(self.cfg, "facezone_upscale_max", 2.5))
        out = []
        for caja in cajas:
            x1 = int(round(max(0.0, min(1.0, float(caja[0]))) * w))
            y1 = int(round(max(0.0, min(1.0, float(caja[1]))) * h))
            x2 = int(round(max(0.0, min(1.0, float(caja[2]))) * w))
            y2 = int(round(max(0.0, min(1.0, float(caja[3]))) * h))
            x1, y1 = max(0, min(w, x1)), max(0, min(h, y1))
            x2, y2 = max(0, min(w, x2)), max(0, min(h, y2))
            if (x2 - x1) < 8 or (y2 - y1) < 8:
                continue

            crop = img[y1:y2, x1:x2]
            crop_w, crop_h = x2 - x1, y2 - y1

            med_px = model.median_side_px(caja, float(w))
            if med_px and med_px > 0.0:
                factor = min(max(objetivo / med_px, 1.0), max(1.0, up_max))
            else:
                factor = 1.0
            # Tope de coste: el recorte ampliado no pasa de ~1280 px de lado.
            limit = (1280.0 / max(crop_w, crop_h)
                     if max(crop_w, crop_h) > 0 else 1.0)
            factor = min(factor, max(1.0, limit))

            if factor > 1.001:
                if bool(getattr(self.cfg, "prefilter_enabled", True)):
                    # Spec 50, Fase 1: denoise ligero + Lanczos en vez de
                    # INTER_LINEAR (más definición en el recorte que ve el
                    # detector).
                    from motor.core.prefilter import upscale_crop

                    crop_in = upscale_crop(
                        crop, factor,
                        denoise=bool(getattr(
                            self.cfg, "prefilter_denoise", True)),
                        max_side=float(getattr(
                            self.cfg, "prefilter_max_side", 1280) or 0))
                else:
                    import cv2

                    crop_in = cv2.resize(
                        crop, None, fx=factor, fy=factor,
                        interpolation=cv2.INTER_LINEAR)
            else:
                # Vista sin ampliar: se hace contigua porque algunos backends
                # de OpenCV/onnxruntime no aceptan recortes no contiguos.
                crop_in = np.ascontiguousarray(crop)

            faces = self._two_stage(crop_in, cam)
            mapped = [self._map_face(f, x1, y1, factor) for f in faces]
            if mapped:
                out = self._merge_faces(out, mapped)
        return out

    @staticmethod
    def _map_face(face, ox: int, oy: int, factor: float):
        """Mapea una cara del recorte ampliado a coordenadas NATIVAS.

        ``bbox``/``kps``/``landmarks`` estaban en píxeles del recorte (ya
        ampliado): se deshace la ampliación (``/factor``) y se suma el offset
        del recorte. El ``embedding`` se conserva TAL CUAL: se calculó sobre el
        recorte ampliado, que tiene más píxeles reales por cara.
        """
        if not factor or factor <= 0:
            factor = 1.0

        def mx(v):
            return float(ox) + float(v) / factor

        def my(v):
            return float(oy) + float(v) / factor

        bbox = getattr(face, "bbox", None)
        changes = {}
        if bbox is not None:
            try:
                changes["bbox"] = (int(round(mx(bbox[0]))), int(round(my(bbox[1]))),
                                   int(round(mx(bbox[2]))), int(round(my(bbox[3]))))
            except (TypeError, ValueError, IndexError):
                pass
        for name in ("kps", "landmarks"):
            arr = getattr(face, name, None)
            if arr is None:
                continue
            try:
                pts = np.asarray(arr, dtype=np.float32).reshape(-1, 2).copy()
                pts[:, 0] = pts[:, 0] / factor + float(ox)
                pts[:, 1] = pts[:, 1] / factor + float(oy)
                changes[name] = pts
            except (TypeError, ValueError):
                continue
        return _replace_face(face, **changes)

    def _zones_model(self, cam: str):
        """Modelo de zonas de la cámara (cacheado), o None si no hay almacén."""
        if self.facezones_for is None:
            return None
        model = self._zones_models.get(cam)
        if model is not None:
            return model
        try:
            model = self.facezones_for(cam)
        except Exception:  # noqa: BLE001 — nunca romper la inferencia
            model = None
        if model is not None:
            self._zones_models[cam] = model
            self._apply_zone_params(model)
        return model

    def _apply_zone_params(self, model) -> None:
        """Umbrales de zonas desde la config efectiva de la cámara."""
        cfg = self.cfg
        try:
            model.min_faces = int(getattr(cfg, "facezone_min_faces", 50) or 50)
            model.min_hours = int(getattr(cfg, "facezone_min_hours", 3) or 3)
            model.max_zonas = int(getattr(cfg, "facezone_max_zonas", 3) or 3)
            model.upscale_max = max(
                1.0, float(getattr(cfg, "facezone_upscale_max", 2.5) or 2.5))
            model.target_side_px = max(
                1.0, float(getattr(cfg, "facezone_target_side_px", 64.0) or 64.0))
        except Exception:  # noqa: BLE001
            pass

    def _register_zones(self, model, faces, img, cam: str) -> None:
        """Registra las caras (coordenadas nativas) y guarda de forma incremental.

        Se guarda cada 25 caras o 60 s por cámara. Todo bajo un lock: el modelo
        no es thread-safe y hay varios hilos de inferencia por proceso.
        """
        if model is None:
            return
        try:
            h, w = img.shape[:2]
        except (AttributeError, ValueError):
            return
        if h <= 0 or w <= 0:
            return
        self._apply_zone_params(model)
        try:
            hora = int(time.localtime(float(self.clock())).tm_hour)
        except (TypeError, ValueError, OSError):
            hora = None
        added = 0
        with self._zones_lock:
            try:
                model.frame_w = int(w)
                model.frame_h = int(h)
            except Exception:  # noqa: BLE001
                pass
            for f in faces or []:
                bbox = getattr(f, "bbox", None)
                if bbox is None:
                    continue
                try:
                    x1, y1, x2, y2 = (float(v) for v in bbox)
                except (TypeError, ValueError):
                    continue
                side = max(abs(x2 - x1), abs(y2 - y1))
                if side <= 0:
                    continue
                model.add_face(((x1 + x2) / 2.0) / w, ((y1 + y2) / 2.0) / h,
                               side / w, hora=hora)
                added += 1
            if added:
                self._zones_pending[cam] = self._zones_pending.get(cam, 0) + added
                now = float(self.clock())
                if cam not in self._zones_last_save:
                    # Ventana de guardado desde la PRIMERA cara de la cámara.
                    self._zones_last_save[cam] = now
                last = float(self._zones_last_save.get(cam, 0.0) or 0.0)
                if (self._zones_pending[cam] >= 25
                        or (last > 0.0 and (now - last) >= 60.0)):
                    self._save_zones(cam, model, now)

    def _save_zones(self, cam: str, model, now: float | None = None) -> None:
        if self.facezones_save is None:
            return
        try:
            self.facezones_save(cam, model)
            self._zones_pending[cam] = 0
            self._zones_last_save[cam] = (float(self.clock()) if now is None
                                          else float(now))
        except Exception:  # noqa: BLE001 — el guardado nunca rompe el flujo
            pass

    def facezones_status(self) -> dict:
        """Estado por cámara de las zonas (ready, n_faces, zonas, detect_roi)."""
        out: dict[str, dict] = {}
        for cam, model in list(self._zones_models.items()):
            try:
                # Bajo el lock: otro hilo de inferencia puede estar mutando el
                # modelo (dicts internos) y una lectura sin lock podría verlos
                # a medio actualizar.
                with self._zones_lock:
                    out[str(cam)] = {
                        "ready": bool(model.ready),
                        "n_faces": int(model.n_faces),
                        "zonas": [list(z) for z in model.zones()],
                        "detect_roi": int(self._detect_roi_by_cam.get(cam, 0)),
                    }
            except Exception:  # noqa: BLE001
                continue
        return out

    def _track_for(self, camera_id: str, bbox, frame_idx: int,
                   ts: float | None = None) -> int:
        """Asocia la cara a una pista de esa cámara o crea una nueva.

        Mantiene por cámara `(tid, bbox, last_frame_idx, last_ts)`. Una pista
        sigue viva mientras no pasen `TRACK_MAX_AGE` frames SIN procesar ni
        `identity_track_max_age_s` segundos reales: el stream procesa frames
        sueltos (13-60 frames de separación entre eventos), así que caducar
        solo por índice de frame rompía la pista en cada aparición y cada
        aparición creaba una identidad (medido: 109 de 164 con una sola foto).

        Asociación: primero IoU >= `identity_track_iou`; si no, por distancia
        de centro (<= `identity_track_center_dist` veces el lado mayor) con
        tamaño comparable (ratio <= 2). El centro es estable aunque la caja
        cambie de tamaño al acercarse la persona.
        """
        tracks = self._tracks.setdefault(str(camera_id), [])
        max_age_s = float(getattr(self.cfg, "identity_track_max_age_s", 3.0) or 0.0)
        center_dist = float(getattr(self.cfg, "identity_track_center_dist", 0.6) or 0.0)
        if ts is None:
            ts = self.clock()

        def _alive(t) -> bool:
            if frame_idx - t[2] <= TRACK_MAX_AGE:
                return True
            return bool(max_age_s > 0 and (ts - float(t[3])) <= max_age_s)

        # F3 (spec 34): una pista que muere CIERRA su sesión de identidad en el
        # acto. Antes solo se resolvía al caducar el TTL (120 s) o cuando
        # llegaba otra cara de la cámara: un pase corto podía quedarse sin
        # publicar. `close()` devuelve las decisiones, que se publican al
        # drenar `pending` en el llamador.
        # V4.10: si la pista tiene un pase HQ histórico admitido pendiente, NO
        # se cierra hasta consumirlo o vencer el plazo (HQ puede tardar >30 s).
        def _keep(t) -> bool:
            if _alive(t):
                return True
            clave_t = f"{int(self.local_id)}:{camera_id}:{int(t[0])}"
            return self._hq_pending_session_active(clave_t)

        vivos = [t for t in tracks if _keep(t)]
        if len(vivos) != len(tracks):
            muertas = [t for t in tracks if not _keep(t)]
            tracks[:] = vivos
            for t in muertas:
                clave = f"{int(self.local_id)}:{camera_id}:{int(t[0])}"
                try:
                    self._hq_pending_session_clear(clave)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.identity.close(clave)
                except Exception:  # noqa: BLE001 — nunca romper la inferencia
                    pass
                # V4.6 F05/F08: cancelar de forma TERMINAL las esperas HQ de la
                # pista que se cierra.
                try:
                    self._hq_resolve_pending(clave, "cancelled")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    # F8.5: al cerrar el seguimiento se eliminan alternativas.
                    self._close_evidence_track(clave)
                except Exception:  # noqa: BLE001
                    pass
                _mlock = getattr(self, "_media_lock", None)
                if _mlock is not None:
                    _mlock.acquire()
                try:
                    try:
                        # F9.4: al cerrar el seguimiento se elige la mejor foto y
                        # se libera la reserva de candidatas.
                        self._finalize_best_photo_track(clave)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        # F14B: cerrar pista libera referencias/cachés temporales.
                        self._release_track_refs(clave)
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    if _mlock is not None:
                        _mlock.release()

        def _center(b):
            return ((float(b[0]) + float(b[2])) / 2.0,
                    (float(b[1]) + float(b[3])) / 2.0)

        def _side(b):
            return max(abs(float(b[2]) - float(b[0])),
                       abs(float(b[3]) - float(b[1])))

        best = None
        best_iou = 0.0
        new_side = max(1.0, _side(bbox))
        nx, ny = _center(bbox)
        for i, t in enumerate(tracks):
            v = iou(bbox, t[1])
            if v > best_iou:
                best_iou, best = v, i
        if best is not None and best_iou >= float(self.cfg.identity_track_iou):
            tid = tracks[best][0]
            tracks[best] = (tid, tuple(bbox), frame_idx, ts)
            return tid

        # Fallback por proximidad de centro (IoU falla al cambiar el tamaño).
        best = None
        best_d = 1e9
        for i, t in enumerate(tracks):
            side = max(new_side, _side(t[1]))
            ratio = max(side, 1.0) / max(1.0, min(new_side, _side(t[1])))
            if ratio > 2.0:
                continue
            cx, cy = _center(t[1])
            d = ((nx - cx) ** 2 + (ny - cy) ** 2) ** 0.5
            if d <= center_dist * side and d < best_d:
                best_d, best = d, i
        if best is not None:
            tid = tracks[best][0]
            tracks[best] = (tid, tuple(bbox), frame_idx, ts)
            return tid

        tid = self._next_tid
        self._next_tid += 1
        tracks.append((tid, tuple(bbox), frame_idx, ts))
        return tid

    def _remember_hq_frame(self, session_key, img, face, bbox) -> None:
        """Acumula el mejor recorte de busto de la pista para la foto HQ.

        Se guarda la imagen del busto (no el frame completo) y el bbox local que
        espera `photo_worker`: un job con varios frames activa MF-SR y reduce
        ruido/compresión antes de Real-ESRGAN/GFPGAN. Es best-effort: nunca
        bloquea la publicación si OpenCV/superres no están disponibles.
        """
        try:
            if not getattr(self.cfg, "stream_hq_enabled", True):
                return
            key = str(session_key or "")
            if not key or img is None or bbox is None:
                return
            from motor.core.superres import _busto_crop
            z, fb = _busto_crop(img, bbox, self.cfg)
            if z is None or getattr(z, "size", 0) == 0:
                return
            side = max(abs(float(bbox[2]) - float(bbox[0])),
                       abs(float(bbox[3]) - float(bbox[1])))
            sharp = float(getattr(face, "det_score", 0.0) or 0.0)
            # nitidez del recorte como criterio relativo (mismo dominio)
            try:
                import cv2
                g = cv2.cvtColor(z, cv2.COLOR_BGR2GRAY)
                sharp = float(cv2.Laplacian(g, cv2.CV_64F).var()) + sharp
            except Exception:  # noqa: BLE001
                pass
            score = sharp * (max(1.0, side) ** 0.5)
            keep = max(1, int(getattr(self.cfg, "stream_hq_frames", 4) or 4))
            bucket = self._hq_frames.setdefault(key, [])
            entry = (score, z.copy(), [float(v) for v in fb])
            bucket.append(entry)
            bucket.sort(key=lambda t: -t[0])
            del bucket[keep:]
            if len(self._hq_frames) > 256:
                # acotado: se descarta el más antiguo (dict conserva orden)
                self._hq_frames.pop(next(iter(self._hq_frames)), None)
            return entry
        except Exception:  # noqa: BLE001 — la foto HQ nunca rompe la decisión
            return None

    # -- V3/F11B: rescate multiframe y cola diferida ---------------------

    def _rescue_now(self) -> float:
        """Reloj inyectado del worker (determinismo; nunca RNG)."""
        try:
            clk = getattr(self, "clock", None)
            if callable(clk):
                return float(clk())
        except Exception:  # noqa: BLE001
            pass
        return float(time.time())

    @staticmethod
    def _rescue_trickle_ttl_s() -> float:
        """Vigencia máxima del crédito de goteo (mismo intervalo que el governor)."""
        try:
            v = float(os.environ.get("RF_RESOURCE_TRICKLE_S") or 15.0)
        except (TypeError, ValueError):
            v = 15.0
        return max(1.0, min(60.0, v))

    def _rescue_enabled(self) -> bool:
        """Flag efectivo RF_RESCUE (entorno > .env > cfg). Defensa en profundidad."""
        try:
            from motor.core import rescue_policy as rp
            return bool(rp.resolve_enabled(self.cfg))
        except Exception:  # noqa: BLE001
            return False

    def _rescue_metrics_obj(self):
        metrics = getattr(self, "_rescue_metrics", None)
        if metrics is None:
            from motor.core.rescue_metrics import RescueMetrics
            metrics = RescueMetrics()
            try:
                self._rescue_metrics = metrics
            except Exception:  # noqa: BLE001
                pass
        return metrics

    def _rescue_queue_obj(self):
        q = getattr(self, "_rescue_queue", None)
        if q is None:
            from motor.core.rescue_queue import RescueQueue
            from motor.core import rescue_policy as rp
            cfg = self.cfg
            if cfg is None:
                cfg = getattr(self, "_base_cfg", None)
            max_q = rp.env_int(
                "RF_RESCUE_MAX_QUEUE",
                int(getattr(cfg, "rescue_max_queue", 64) or 64))
            max_retries = rp.env_int(
                "RF_RESCUE_MAX_RETRIES",
                int(getattr(cfg, "rescue_max_retries", 1) or 0))
            max_age = float(getattr(cfg, "rescue_max_age_s", 30.0) or 0.0)
            sp = getattr(self, "storage_protection", None)
            pres = (getattr(self, "resource_budget", None)
                    or getattr(sp, "presupuesto", None))
            q = RescueQueue(
                max_queue=max_q, max_attempts=max(1, max_retries + 1),
                max_age_s=max_age, clock=lambda: self._rescue_now(),
                priority=7, storage=sp, presupuesto=pres,
                owner_id=f"rescue:{int(getattr(self, 'local_id', 1) or 1)}:"
                         f"{os.getpid()}")
            try:
                self._rescue_queue = q
            except Exception:  # noqa: BLE001
                pass
        return q

    def _rescue_sync_legacy(self) -> None:
        """Mantiene los contadores planos históricos sincronizados con el embudo."""
        try:
            m = self._rescue_metrics_obj()
            self.rescue_queued = int(m.queued)
            self.rescue_done = int(m.done)
            self.rescue_matched = int(m.matched)
            self.rescue_rejected = int(m.total_rejected())
            self.rescue_breaker_trips = int(m.breaker_trips)
        except Exception:  # noqa: BLE001
            pass

    def _rescue_stats(self) -> dict:
        """Embudo de rescate serializable para `inference.rescue`."""
        eff = {}
        try:
            from motor.core import rescue_policy as rp
            eff = rp.effective_flags(self.cfg)
        except Exception:  # noqa: BLE001
            eff = {}
        try:
            m = self._rescue_metrics_obj()
            st = m.stats()
            q = getattr(self, "_rescue_queue", None)
            st["queue"] = q.stats() if q is not None else {}
            st["governor_skipped"] = int(
                getattr(self, "rescue_governor_skipped", 0) or 0)
            # V4/S14: resultados terminales verificables y acotados (sin
            # datos biométricos ni imágenes).
            st["results"] = list(getattr(self, "_rescue_results", []) or [])
            # V4/S01: flag/fuente efectivos (sin imprimir entorno completo).
            st["effective_flags"] = eff
            return st
        except Exception:  # noqa: BLE001
            return {
                "considered": 0,
                "skipped": {},
                "queued": int(getattr(self, "rescue_queued", 0)),
                "started": int(getattr(self, "rescue_done", 0)),
                "done": int(getattr(self, "rescue_done", 0)),
                "matched": int(getattr(self, "rescue_matched", 0)),
                "rejected": {},
                "deferred": 0,
                "breaker_trips": int(
                    getattr(self, "rescue_breaker_trips", 0)),
                "funnel": {},
                "queue": {},
                "effective_flags": eff,
            }

    def _remember_rescue_material(self, key: str, img, face, bbox,
                                  event_id=None) -> None:
        """Guarda crop original + kps locales + ts de la pista para el rescate.

        V3/F11B (C5): se llama siempre desde `_handle`, independiente de HQ.
        El material es copia (nunca referencia el buffer vivo) y queda acotado
        a 4 recortes por pista y 256 pistas (I5). V4/S14: el material queda
        atado al evento de la pista; al cambiar de evento se reinicia el cubo
        para no fusionar recortes de eventos/personas distintas.
        """
        try:
            if not self._rescue_enabled():
                return
            if not key or img is None or bbox is None:
                return
            kps = getattr(face, "kps", None)
            if kps is None:
                return
            import numpy as np
            from motor.core import rescue_policy as rp
            from motor.core.rescue_policy import MAX_FRAMES, MAX_SESSIONS

            fw = abs(float(bbox[2]) - float(bbox[0]))
            fh = abs(float(bbox[3]) - float(bbox[1]))
            pad = int(0.35 * max(fw, fh)) + 10
            h, w = img.shape[:2]
            x1 = max(0, int(round(float(bbox[0]) - pad)))
            y1 = max(0, int(round(float(bbox[1]) - pad)))
            x2 = min(w, int(round(float(bbox[2]) + pad)))
            y2 = min(h, int(round(float(bbox[3]) + pad)))
            if (x2 - x1) < 16 or (y2 - y1) < 16:
                return
            crop = img[y1:y2, x1:x2].copy()
            kk = np.asarray(kps, dtype=np.float32).reshape(-1, 2)
            if kk.shape[0] < 2 or not bool(np.all(np.isfinite(kk))):
                return
            kk = kk.copy()
            kk[:, 0] -= x1
            kk[:, 1] -= y1
            storage = getattr(self, "storage_protection", None)
            if storage is not None:
                en_uso = 0
                for buckets in (self._rescue_material or {}).values():
                    for item in buckets:
                        try:
                            en_uso += int(getattr(item[0], "nbytes", 0) or 0)
                        except Exception:  # noqa: BLE001
                            pass
                try:
                    chk = storage.puede_escribir(
                        int(getattr(crop, "nbytes", 0) or 0),
                        categoria="candidates", en_uso_bytes=en_uso)
                except Exception:  # noqa: BLE001
                    chk = {"ok": True}
                if not chk.get("ok"):
                    self.rescue_storage_rejected = int(
                        getattr(self, "rescue_storage_rejected", 0)) + 1
                    return
            skey = str(key)
            ev = None if event_id is None else str(event_id or "")
            prev_ev = self._rescue_material_event.get(skey)
            if ev is not None and prev_ev is not None and prev_ev != ev:
                self._rescue_material[skey] = []
            if ev is not None:
                self._rescue_material_event[skey] = ev
            bucket = self._rescue_material.setdefault(skey, [])
            bucket.append((crop, kk, float(self._rescue_now())))
            # No quedarse con los cuatro primeros: un recorte posterior más
            # grande o mejor puede sustituir a uno flojo de la ráfaga.
            self._rescue_material[skey] = rp.select_material_diverse(
                bucket, max_frames=int(MAX_FRAMES))
            while len(self._rescue_material) > int(MAX_SESSIONS):
                old_key = next(iter(self._rescue_material))
                self._rescue_material.pop(old_key, None)
                self._rescue_material_event.pop(old_key, None)
        except Exception:  # noqa: BLE001
            pass

    def _recovery_scheduler_obj(self):
        """Scheduler durable opt-in (misma raíz que ``recovery_spool_root``)."""
        root = str(getattr(self.cfg, "recovery_spool_root", "") or "").strip()
        if not root:
            return None
        try:
            if getattr(self, "_recovery_scheduler", None) is not None:
                return self._recovery_scheduler
            from motor.core.recovery_scheduler import RecoveryScheduler
            from motor.core.recovery_spool import RecoverySpool
            gov = getattr(self, "resource_governor", None)

            def _permit(_ctx):
                if gov is None:
                    return True
                try:
                    if bool(gov.permite_prioridad(7)):
                        return True
                    tr = getattr(gov, "permite_trickle", None)
                    return bool(tr("recovery-scheduler", prioridad=7)) if callable(tr) else False
                except Exception:  # noqa: BLE001
                    return False

            self._recovery_scheduler = RecoveryScheduler(
                RecoverySpool(root), owner=f"worker-{os.getpid()}",
                max_executions_per_window=int(getattr(
                    self.cfg, "recovery_scheduler_max_executions", 4) or 4),
                permission_fn=_permit)
            return self._recovery_scheduler
        except Exception:  # noqa: BLE001
            return None

    #: Incertidumbre declarada de un instante obtenido solo por recepción.
    _RECOVERY_RECEPTION_UNCERTAINTY_S = 1.0

    def _recovery_member_geometry(self, crop, kps):
        """Geometría real del recorte y caja de los kps (normalizada).

        Permite verificar después que la cara detectada en el original es la
        misma a la que pertenecían los puntos de la pista (asociación), en vez
        de escoger la detección con mayor score dentro del recorte.
        """
        from motor.core.recovery_contracts import RecoveryGeometry
        try:
            h, w = int(crop.shape[0]), int(crop.shape[1])
        except Exception:  # noqa: BLE001
            return RecoveryGeometry()
        if w <= 0 or h <= 0:
            return RecoveryGeometry()
        try:
            import numpy as np
            arr = np.asarray(kps, dtype=np.float32).reshape(-1, 2)
            arr = arr[np.isfinite(arr).all(axis=1)]
        except Exception:  # noqa: BLE001
            arr = None
        if arr is None or arr.shape[0] < 2:
            return RecoveryGeometry(width=w, height=h)
        x1, y1 = float(arr[:, 0].min()), float(arr[:, 1].min())
        x2, y2 = float(arr[:, 0].max()), float(arr[:, 1].max())
        side = max(1.0, x2 - x1, y2 - y1)
        pad = 0.25 * side
        nx1 = max(0.0, min(1.0, (x1 - pad) / w))
        ny1 = max(0.0, min(1.0, (y1 - pad) / h))
        nx2 = max(0.0, min(1.0, (x2 + pad) / w))
        ny2 = max(0.0, min(1.0, (y2 + pad) / h))
        if nx2 - nx1 <= 1e-6 or ny2 - ny1 <= 1e-6:
            return RecoveryGeometry(width=w, height=h)
        return RecoveryGeometry(
            width=w, height=h, bbox=(nx1, ny1, nx2, ny2),
            bbox_space="normalized")

    def _recovery_pick_face(self, img, faces, geometry, *, min_iou: float = 0.3):
        """Elige la detección ASOCIADA a la geometría guardada del miembro."""
        try:
            h, w = int(img.shape[0]), int(img.shape[1])
        except Exception:  # noqa: BLE001
            return None, "sin_imagen"
        exp = getattr(geometry, "bbox", None) if geometry is not None else None
        if not exp:
            # Sin geometría del original solo se acepta una cara inequívoca.
            if len(faces) == 1:
                return faces[0], "unica_cara"
            return None, "sin_geometria"
        try:
            if str(getattr(geometry, "bbox_space", "normalized")) == "normalized":
                ex = (float(exp[0]) * w, float(exp[1]) * h,
                      float(exp[2]) * w, float(exp[3]) * h)
            else:
                ex = (float(exp[0]), float(exp[1]),
                      float(exp[2]), float(exp[3]))
        except Exception:  # noqa: BLE001
            return None, "geometria_invalida"

        def _iou(a, b):
            ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
            ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
            ua = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
            ub = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
            den = ua + ub - inter
            return (inter / den) if den > 0 else 0.0

        best, best_iou = None, 0.0
        for f in faces:
            bb = getattr(f, "bbox", None)
            if not bb or len(bb) < 4:
                continue
            try:
                fb = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
            except (TypeError, ValueError):
                continue
            sc = _iou(fb, ex)
            if sc > best_iou + 1e-9:
                best, best_iou = f, sc
        if best is None or best_iou < float(min_iou):
            return None, "asociacion_no_demostrada"
        return best, "ok"

    def _persist_recovery_durable(self, decision, obs, session_key, material,
                                  *, event_id="", camera_id="", local_id=1,
                                  request_id=""):
        """Guarda un lote compacto cuando directo no puede ejecutarlo.

        Solo actúa si el operador configuró ``recovery_spool_root``. No cambia
        la decisión de identidad ni introduce un segundo escritor: el lote
        queda pendiente para el planificador durable. La procedencia temporal
        se declara como RECEPCIÓN (nunca como reloj de captura demostrado).
        """
        root = str(getattr(self.cfg, "recovery_spool_root", "") or "").strip()
        if not root:
            return None
        try:
            import hashlib
            from motor.core import rescue_policy as rp
            from motor.core.recovery_contracts import (
                RecoveryBundle, RecoveryMember, RecoveryProvenance,
                RecoveryTiming, build_bundle_id, build_member_id,
            )
            from motor.core.recovery_spool import RecoverySpool
            frames = list(material or [])
            if not frames:
                return None
            payload = []
            for frame in frames:
                c, kps, ts = rp.material_parts(frame)
                if c is None:
                    continue
                try:
                    jpeg = self._encode_bytes(c)
                except Exception:  # noqa: BLE001
                    continue
                if not jpeg:
                    continue
                payload.append((c, kps, float(ts or 0.0), jpeg))
            if not payload:
                return None
            prov = RecoveryProvenance(
                instance=str(getattr(self.cfg, "instance_id", "")
                             or f"local:{int(local_id or 1)}"),
                local_id=int(local_id or 1),
                camera_id=str(camera_id or "unknown"),
                origin_generation=str(getattr(self, "generation", "")
                                      or "unknown"),
                track_id=str(session_key or "unknown"),
                event_id=str(event_id or ""),
                request_id=str(request_id or session_key or ""),
            )
            # Identidad de bundle determinista por selección: una revisión con
            # otros originales es otro lote; la misma selección es idempotente.
            hashes = [hashlib.sha256(p[3]).hexdigest() for p in payload]
            sel_digest = hashlib.sha256(
                "|".join(sorted(hashes)).encode("ascii")).hexdigest()[:16]
            req_key = (f"{request_id or session_key or 'unknown'}:"
                       f"{sel_digest}")
            bid = build_bundle_id(prov.origin_key, req_key, 0, 1)
            members, jpegs = [], {}
            for i, (crop, kps, ts, jpeg) in enumerate(payload):
                sha = hashes[i]
                oid = f"sha256:{sha}"
                mid = build_member_id(bid, oid)
                ref = f"m{i}.jpg"
                timing = RecoveryTiming(
                    source_ts=float(ts),
                    reception_wall_ts=float(ts),
                    time_domain="reception_wall",
                    alignment_method="reception_aligned",
                    uncertainty_s=float(
                        self._RECOVERY_RECEPTION_UNCERTAINTY_S))
                members.append(RecoveryMember(
                    member_id=mid, original_id=oid, provenance=prov,
                    sha256=sha, jpeg_ref=ref, timing=timing,
                    geometry=self._recovery_member_geometry(crop, kps),
                    quality=float(max(0, int(getattr(crop, "size", 0) or 0))),
                    sequence=i + 1))
                jpegs[mid] = jpeg
            if not members:
                return None
            bundle = RecoveryBundle(
                schema_version=1, bundle_id=bid, provenance=prov,
                reason=str(getattr(decision, "reason", "") or "rescue"),
                members=tuple(members), created_at=float(
                    getattr(obs, "ts", 0.0) or 0.0))
            sched = self._recovery_scheduler_obj()
            if sched is not None:
                adm = sched.admit(bundle, jpegs)
                return adm.path
            return RecoverySpool(root).write_bundle(bundle, jpegs)
        except Exception:  # noqa: BLE001 — nunca rompe la inferencia
            return None

    def _recovery_durable_pump(self) -> None:
        """Consume un bundle durable (opt-in) y aplica la decisión normal.

        Solo se usa con ``recovery_spool_root`` configurado. Exige tiempo de
        captura demostrado (miembro a miembro) y asociación geométrica de la
        cara detectada al miembro guardado; si no, termina con causa visible en
        vez de inventar identidad. Cualquier fallo transitorio deja la lease
        para reintento.
        """
        sched = self._recovery_scheduler_obj()
        if sched is None:
            return
        disp = None
        try:
            disp = sched.dispatch_one()
            if disp is None:
                return
            bundle, jpegs = sched.spool.read_bundle(disp.bundle_id)
            demonstrated = [
                m for m in bundle.members
                if bool(getattr(m.timing, "is_demonstrated", False))]
            if not demonstrated:
                sched.dead_letter(disp, "temporal_no_demostrada")
                return
            import cv2
            import numpy as np
            from motor.core.identity_service import Observation
            from motor.core.quality import face_sharpness
            obs_list = []
            skipped = 0
            used_member = None
            ctx_media = {}
            for m in demonstrated:
                jpg = jpegs.get(m.member_id) or b""
                if not jpg:
                    continue
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8),
                                   cv2.IMREAD_COLOR)
                if img is None:
                    continue
                try:
                    faces = self._detect(
                        img, str(bundle.provenance.camera_id),
                        roi=None, zones=False) or []
                except Exception:  # noqa: BLE001
                    faces = []
                if not faces:
                    continue
                face, assoc = self._recovery_pick_face(
                    img, faces, getattr(m, "geometry", None))
                if face is None:
                    skipped += 1
                    continue
                bbox = getattr(face, "bbox", (0, 0, 0, 0))
                side = max(abs(float(bbox[2]) - float(bbox[0])),
                           abs(float(bbox[3]) - float(bbox[1])))
                try:
                    sharp = float(face_sharpness(img, face))
                except Exception:  # noqa: BLE001
                    sharp = 0.0
                ts_member = float(
                    getattr(m.timing, "source_ts", None)
                    or getattr(m.timing, "reception_wall_ts", 0.0) or 0.0)
                obs_m = Observation(
                    embedding=getattr(face, "embedding", None),
                    sharpness=sharp,
                    det_score=float(getattr(face, "det_score", 0.0) or 0.0),
                    face_side=side, ts=ts_member,
                    key=m.member_id, original_id=str(m.original_id),
                    camera_id=str(bundle.provenance.camera_id),
                    face_side_stream=side,
                    emb_norm=getattr(face, "emb_norm", None),
                    bbox=list(bbox), frame_w=img.shape[1],
                    frame_h=img.shape[0],
                    event_id=str(bundle.provenance.event_id or ""),
                    generation=str(getattr(self, "generation", "") or ""))
                obs_list.append(obs_m)
                if used_member is None:
                    used_member = m
                    fb = self._normalize_bbox(
                        bbox, img.shape[1], img.shape[0])
                    try:
                        shape = getattr(img, "shape", None)
                        crop_disp = self._display_crop(img, face, bbox)
                        crop_b = self._encode_bytes(crop_disp) or jpg
                    except Exception:  # noqa: BLE001
                        crop_b = jpg
                    ctx_media = {
                        "crop": crop_b, "frame": jpg, "bbox": list(bbox),
                        "frame_shape": shape, "side": side,
                        "face": face, "embedding": obs_m.embedding,
                        "sharpness": sharp, "face_bbox": fb,
                        "torso": None, "pose": None,
                    }
            if not obs_list:
                sched.dead_letter(
                    disp, "asociacion_no_demostrada" if skipped
                    else "sin_cara_en_bundle")
                return
            # La decisión de identidad se serializa con el directo (sesiones en
            # memoria sin candado propio): mismo candado que `_handle`.
            _dl, _held = self._acquire_decision(5.0)
            try:
                rec = self.identity.recover_with_originals(
                    obs_list, session_key=str(bundle.provenance.track_id),
                    local_id=int(bundle.provenance.local_id),
                    camera_id=str(bundle.provenance.camera_id),
                    idempotency_key=bundle.bundle_id,
                    meta={"temporal": "demonstrated"})
            finally:
                self._release_decision(_dl, _held)
            status = str(rec.get("status") or "")
            try:
                idem_state = (getattr(self.identity, "_hq_confirm_seen", None)
                              or {}).get(bundle.bundle_id)
            except Exception:  # noqa: BLE001
                idem_state = None
            if status in ("duplicate", "duplicate_original"):
                if idem_state == "applied":
                    sched.complete(disp)
                else:
                    sched.dead_letter(disp, "duplicado_sin_aplicar")
                return
            if status in ("terminal_error", "provenance_mismatch", "rejected"):
                sched.dead_letter(
                    disp, str(rec.get("reason") or status))
                return
            if status != "confirmed" or rec.get("decision") is None:
                # Sin consenso suficiente no se inventa identidad: terminal
                # explícito que conserva la evidencia del lote.
                sched.dead_letter(
                    disp, str(rec.get("reason") or "pendiente_sin_consenso"))
                return
            decision = rec["decision"]
            first = used_member or bundle.members[0]
            jpg0 = jpegs.get(first.member_id) or b""
            ts_first = float(
                getattr(first.timing, "source_ts", None)
                or getattr(first.timing, "reception_wall_ts", 0.0) or 0.0)
            ctx = {
                "sin_rostro": False,
                "crop": ctx_media.get("crop") or jpg0,
                "frame": ctx_media.get("frame") or jpg0,
                "event_id": str(bundle.provenance.event_id or ""),
                "camera_id": str(bundle.provenance.camera_id),
                "local_id": int(bundle.provenance.local_id),
                "ts": ts_first,
                "bbox": ctx_media.get("bbox"),
                "frame_idx": 0,
                "side": float(ctx_media.get("side") or 0.0),
                "pose": None, "yaw": 0.0, "pitch": 0.0,
                "profile_only": False,
                "frame_shape": ctx_media.get("frame_shape"),
                "face": ctx_media.get("face"),
                "face_bbox": ctx_media.get("face_bbox"),
                "embedding": ctx_media.get("embedding"),
                "sharpness": float(ctx_media.get("sharpness") or 0.0),
                "torso": ctx_media.get("torso"),
                "session_key": str(bundle.provenance.track_id),
                "rep_key": first.member_id, "source": "recovery_durable",
                "capture_ts": ts_first, "late": True,
                # Cierra la confirmación SOLO tras el escritor; un fallo
                # libera la clave para reintento sin contar éxito ficticio.
                "hq_idem_key": str(bundle.bundle_id),
            }
            status_apply = self._apply_decision(decision, ctx)
            if status_apply in ("applied", "duplicate"):
                sched.complete(disp)
            elif status_apply == "no_crop":
                sched.dead_letter(disp, f"aplicacion_{status_apply}")
            # Otro estado: fallo transitorio; la lease vence y se reintenta.
        except Exception as exc:  # noqa: BLE001 — nunca tumba el worker
            # Error interno no transitorio: terminal explícito (conserva el
            # lote) en vez de reintentar la misma excepción sin fin.
            try:
                if disp is not None:
                    sched.dead_letter(
                        disp, f"error_interno:{type(exc).__name__}")
            except Exception:  # noqa: BLE001
                pass
            return

    def _recovery_pump_async(self) -> None:
        """Lanza el consumo durable FUERA del hilo del directo (1 slot)."""
        try:
            if self._recovery_scheduler_obj() is None:
                return
            if bool(getattr(self, "_recovery_pump_inflight", False)):
                return
            ex = getattr(self, "_recovery_executor", None)
            if ex is None:
                from concurrent.futures import ThreadPoolExecutor
                ex = self._recovery_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="recovery")
            self._recovery_pump_inflight = True

            def _run():
                try:
                    self._recovery_durable_pump()
                finally:
                    self._recovery_pump_inflight = False

            ex.submit(_run)
        except Exception:  # noqa: BLE001 — nunca tumba el directo
            self._recovery_pump_inflight = False

    def _rescue_maybe(self, decision, obs, session_key, *, crop=None,
                      frame=None, camera_id, local_id, event_id, frame_idx,
                      bbox, ts, face_shape=None, material=None):
        """Evalúa y encola un rescate (F11B C1–C7) con embudo exacto."""
        # 0) V4/S01: apagado efectivo antes de admitir (governor incluido):
        #    OFF se registra como skipped{disabled}, sin crear cola ni encolar.
        try:
            cfg = self.cfg
            if cfg is not None:
                from motor.core import rescue_policy as rp
                if not rp.resolve_enabled(cfg):
                    self._rescue_metrics_obj().skip("disabled")
                    self._rescue_sync_legacy()
                    return False
        except Exception:  # noqa: BLE001
            return False
        # 1) Governor F2 (prioridad restauración=7): se respeta antes de mirar
        #    el material y se registra skipped{governor} (sin return silencioso).
        gov = getattr(self, "resource_governor", None)
        governor_ok = True
        if gov is not None:
            try:
                governor_ok = bool(gov.permite_prioridad(7))
            except Exception:  # noqa: BLE001
                governor_ok = True
            if not governor_ok:
                # V4.8 C04: no quedar bloqueado PARA SIEMPRE en ALTO. Se
                # concede trabajo de rescate con goteo acotado (1 por
                # intervalo) mientras el governor no esté en CRITICO.
                trickle = getattr(gov, "permite_trickle", None)
                if callable(trickle):
                    try:
                        governor_ok = bool(trickle("rescue", prioridad=7))
                    except Exception:  # noqa: BLE001
                        governor_ok = False
                if governor_ok:
                    self.rescue_governor_trickle = int(
                        getattr(self, "rescue_governor_trickle", 0)) + 1
                    # El permiso se consumió aquí; se transfiere como crédito
                    # ACOTADO al despacho para no pedirlo dos veces en el mismo
                    # goteo. Caduca y nunca vale en CRITICO.
                    self._rescue_trickle_credit = 1
                    self._rescue_trickle_credit_until = (
                        float(self._rescue_now()) + self._rescue_trickle_ttl_s())
            if not governor_ok:
                self.rescue_governor_skipped = int(
                    getattr(self, "rescue_governor_skipped", 0)) + 1
                try:
                    self._rescue_metrics_obj().skip("governor")
                    self._rescue_sync_legacy()
                except Exception:  # noqa: BLE001
                    pass
                self._persist_recovery_durable(
                    decision, obs, session_key,
                    list((getattr(self, "_rescue_material", None) or {}).get(
                        str(session_key or "")) or material or []),
                    event_id=str(event_id or ""),
                    camera_id=str(camera_id or ""),
                    local_id=int(local_id or 0))
                return False
        try:
            from motor.core import rescue_policy as rp
            cfg = self.cfg
            if cfg is None:
                return False
            metrics = self._rescue_metrics_obj()
            queue = self._rescue_queue_obj()
            now = self._rescue_now()
            reason_raw = str(getattr(decision, "reason", "") or "")
            skey = str(session_key or "")
            stored_ev = self._rescue_material_event.get(skey)
            if (stored_ev is not None and event_id
                    and str(stored_ev) != str(event_id)):
                material = []
            elif material is None:
                material = list(self._rescue_material.get(skey) or [])
            else:
                material = list(material or [])
            generation = str(getattr(self, "generation", "") or "")
            evidence_id = f"{generation}:{session_key}"
            already_seen = bool(generation and session_key
                                and queue.is_known(evidence_id))
            paused_until = float(getattr(self, "_rescue_paused_until", 0.0) or 0.0)
            res = rp.evaluate_request(
                reason_raw, cfg=cfg, obs=obs, material=material,
                session_key=str(session_key or ""), event_id=str(event_id or ""),
                now=now,
                min_frames=getattr(cfg, "rescue_min_frames", 1),
                max_age_s=getattr(cfg, "rescue_max_age_s", 30.0),
                paused_until=paused_until, governor_ok=governor_ok,
                already_seen=already_seen,
                max_frames=rp.MAX_FRAMES)
            if not res.eligible:
                metrics.skip(res.cause or "reason_not_eligible")
                self._rescue_sync_legacy()
                if str(res.cause or "") in ("ttl", "governor", "load"):
                    self._persist_recovery_durable(
                        decision, obs, session_key, material,
                        event_id=str(event_id or ""),
                        camera_id=str(camera_id or ""),
                        local_id=int(local_id or 0))
                return False
            # Material copiado al encolar (I5): nunca el buffer del frame.
            request = rp.make_request(
                generation=generation, session_key=str(session_key or ""),
                event_id=str(event_id or ""),
                camera_id=str(camera_id or ""), local_id=int(local_id or 0),
                frame_idx=int(frame_idx or 0), ts=float(ts or 0.0),
                reason=res.normalized_reason, obs=obs,
                material=res.material, now=now,
                max_age_s=float(getattr(cfg, "rescue_max_age_s", 30.0) or 0.0),
                meta={"camera_id": str(camera_id or ""),
                      "local_id": int(local_id or 0),
                      "event_id": str(event_id or ""),
                      "frame_idx": int(frame_idx or 0),
                      "bbox": list(bbox or []) if bbox is not None else None,
                      "ts": float(ts or 0.0),
                      "face_shape": face_shape,
                      "crop_bytes": crop, "frame_bytes": frame})
            if not request.material:
                metrics.skip("bad_crop")
                self._rescue_sync_legacy()
                return False
            outcome = queue.enqueue(request, now=now, priority=7)
            if not outcome.ok:
                metrics.skip(outcome.cause or "duplicate_session")
                self._rescue_sync_legacy()
                return False
            metrics.enqueue()
            self._rescue_sync_legacy()
            self._rescue_pump()
            return True
        except Exception:  # noqa: BLE001 — el rescate nunca rompe la decisión
            try:
                self._rescue_metrics_obj().skip("exception")
                self._rescue_sync_legacy()
            except Exception:  # noqa: BLE001
                pass
            return False

    def _rescue_record_result(self, job, status: str, cause: str) -> None:
        """Guarda un resultado terminal verificable y acotado del rescate."""
        try:
            meta = dict(getattr(job, "meta", None) or {})
            ctrl = meta.get("rescue_control") if isinstance(
                meta.get("rescue_control"), dict) else {}
            row = {
                "evidence_id": str(getattr(job, "evidence_id", "") or ""),
                "event_id": str(getattr(job, "event_id", "") or ""),
                "camera_id": str(getattr(job, "camera_id", "") or ""),
                "local_id": int(getattr(job, "local_id", 0) or 0),
                "reason": str(getattr(job, "reason", "") or ""),
                "status": str(status or ""),
                "cause": str(cause or ""),
                "improved": bool(ctrl.get("improved", False)),
                "original_score": ctrl.get("original_score"),
                "rescue_score": ctrl.get("rescue_score"),
                "fused": bool(ctrl.get("fused", False)),
                "frames": int(ctrl.get("frames", 0) or 0),
                "ts": float(self._rescue_now()),
            }
            res = getattr(self, "_rescue_results", None)
            if res is None:
                res = self._rescue_results = []
            res.append(row)
            del res[:-32]
        except Exception:  # noqa: BLE001
            pass

    def _rescue_cancel_pending(self, cause: str = "shutdown") -> int:
        """Cancela trabajos pendientes con terminal explícito (V4/S14)."""
        n = 0
        try:
            q = getattr(self, "_rescue_queue", None)
            if q is None:
                return 0
            metrics = self._rescue_metrics_obj()
            for job in list(q.pending_jobs()):
                if q.cancel(job.evidence_id, cause=cause):
                    if not int(getattr(job, "attempts", 0) or 0):
                        metrics.start()
                    metrics.finish_deferred(str(cause or "cancelled"))
                    self._rescue_record_result(job, "deferred", cause)
                    n += 1
            if n:
                self._rescue_sync_legacy()
        except Exception:  # noqa: BLE001
            pass
        return n

    def _rescue_pump(self) -> None:
        """Despacha trabajos listos a 1 trabajador; respeta pausa del governor."""
        try:
            lock = getattr(self, "_rescue_pump_lock", None)
            if lock is None:
                self._rescue_pump_lock = threading.Lock()
                lock = self._rescue_pump_lock
            with lock:
                # V4/S01: con el rescate apagado no se drena ni se despacha nada.
                if not self._rescue_enabled():
                    return
                queue = self._rescue_queue_obj()
                metrics = self._rescue_metrics_obj()
                now = self._rescue_now()
                # Caducados en cola: terminales deferred (I3/I7), incluso si
                # hay un trabajo en ejecución (TTL independiente del slot).
                for job in queue.drain_expired(now):
                    if not int(getattr(job, "attempts", 0) or 0):
                        metrics.start()
                    metrics.finish_deferred("ttl")
                    self._rescue_record_result(job, "deferred", "ttl")
                    self._persist_recovery_durable(
                        getattr(job, "meta", {}) and type(
                            "D", (), {"reason": job.reason})(),
                        getattr(job, "obs", None), str(job.session_key or ""),
                        list(getattr(job, "material", []) or []),
                        event_id=str(getattr(job, "event_id", "") or ""),
                        camera_id=str(getattr(job, "camera_id", "") or ""),
                        local_id=int(getattr(job, "local_id", 0) or 0),
                        request_id=str(getattr(job, "generation", "") or ""))
                if int(getattr(self, "_rescue_inflight", 0) or 0) >= 1:
                    self._rescue_sync_legacy()
                    self._recovery_pump_async()
                    return
                gov = getattr(self, "resource_governor", None)
                # Un goteo concedido al admitir debe poder despacharse: si la
                # cola vuelve a consultar prioridad 7 a secas, el trabajo
                # caduca sin ejecutarse en ALTO/MODERADO. El permiso se pide
                # aquí, una sola vez, y se pasa explícitamente al pop.
                permit = True
                credit_used = False
                estado_gov = ""
                if gov is not None:
                    try:
                        permit = bool(gov.permite_prioridad(7))
                        try:
                            estado_gov = str(gov.estado_efectivo() or "")
                        except Exception:  # noqa: BLE001
                            estado_gov = str(getattr(gov, "estado", "") or "")
                        credit = int(getattr(
                            self, "_rescue_trickle_credit", 0) or 0)
                        until = float(getattr(
                            self, "_rescue_trickle_credit_until", 0.0) or 0.0)
                        credit_ok = bool(
                            credit > 0 and now <= until
                            and estado_gov not in ("CRITICO",))
                        if not permit and credit_ok:
                            # Crédito vigente de un goteo ya concedido: no se
                            # consume una segunda concesión.
                            permit = True
                            credit_used = True
                        elif not permit:
                            trickle = getattr(gov, "permite_trickle", None)
                            if callable(trickle):
                                # Sin `ahora`: el governor usa su propio reloj.
                                permit = bool(trickle(
                                    "rescue", prioridad=7))
                        if credit and not credit_ok:
                            # Caducado o el estado pasó a CRITICO: se anula.
                            self._rescue_trickle_credit = 0
                            self._rescue_trickle_credit_until = 0.0
                    except Exception:  # noqa: BLE001
                        permit = False
                queue.update_governor(gov, now=now)
                job = queue.pop(now=now, governor=gov, governor_ok=permit)
                if job is not None and credit_used:
                    self._rescue_trickle_credit = 0
                    self._rescue_trickle_credit_until = 0.0
                if job is None:
                    self._rescue_sync_legacy()
                    self._recovery_pump_async()
                    return
                if int(getattr(job, "attempts", 0) or 0) == 1:
                    metrics.start()
                self._rescue_sync_legacy()
                self._rescue_inflight = 1
                ex = getattr(self, "_rescue_executor", None)
                if ex is None:
                    from concurrent.futures import ThreadPoolExecutor
                    ex = ThreadPoolExecutor(max_workers=1,
                                            thread_name_prefix="rescue")
                    self._rescue_executor = ex
                ex.submit(self._rescue_run_job, job)
        except Exception:  # noqa: BLE001
            try:
                self._rescue_sync_legacy()
            except Exception:  # noqa: BLE001
                pass

    def _rescue_run_job(self, job) -> None:
        """Ejecuta un trabajo de la cola y registra su resultado terminal."""
        status = "rejected"
        cause = "exception"
        try:
            if self._rescue_enabled():
                status, cause = self._rescue_execute(job)
            else:
                status, cause = "rejected", "disabled"
        except Exception:  # noqa: BLE001
            status, cause = "rejected", "exception"
        finally:
            try:
                queue = self._rescue_queue_obj()
                metrics = self._rescue_metrics_obj()
                cfg = self.cfg or getattr(self, "_base_cfg", None)
                # Reintento limitado solo para fallos transitorios (exception).
                if status == "retry":
                    if not self._rescue_enabled():
                        status, cause = "rejected", "disabled"
                    else:
                        delay = float(getattr(cfg, "rescue_retry_delay_s", 0.0) or 0.0) \
                            if cfg is not None else 0.0
                        if queue.retry(job, now=self._rescue_now(),
                                       delay_s=delay, error="exception"):
                            metrics.retry()
                        else:
                            status, cause = "rejected", "exception"
                if status != "retry":
                    if status == "matched":
                        ctrl = (getattr(job, "meta", None) or {}).get(
                            "rescue_control") or {}
                        metrics.finish_matched(
                            improved=ctrl.get("improved"),
                            original_score=ctrl.get("original_score"),
                            rescue_score=ctrl.get("rescue_score"))
                        self._rescue_fail_streak = 0
                    elif status == "deferred":
                        metrics.finish_deferred(str(cause or "ttl"))
                    else:
                        status = "rejected"
                        cause = str(cause or "exception")
                        metrics.finish_rejected(cause)
                        self._rescue_fail_streak = int(
                            getattr(self, "_rescue_fail_streak", 0) or 0) + 1
                    queue.complete(job, status, cause if status == "rejected"
                                   else (cause if status == "deferred" else ""),
                                   now=self._rescue_now())
                    self._rescue_record_result(job, status, cause)
                    # Breaker por racha de rechazos (mismo comportamiento F4).
                    try:
                        lim = int(getattr(cfg, "rescue_breaker_fails", 50) or 50)
                        fails = int(getattr(self, "_rescue_fail_streak", 0) or 0)
                        if lim > 0 and fails >= lim:
                            self._rescue_paused_until = (
                                self._rescue_now() + 600.0)
                            self._rescue_fail_streak = 0
                            metrics.breaker_trip()
                    except Exception:  # noqa: BLE001
                        pass
                self._rescue_sync_legacy()
            except Exception:  # noqa: BLE001
                pass
            try:
                with self._rescue_pump_lock:
                    self._rescue_inflight = 0
            except Exception:  # noqa: BLE001
                self._rescue_inflight = 0
            self._rescue_pump()
            try:
                self._stage_t1("restore", getattr(job, "_t0", 0.0))
            except Exception:  # noqa: BLE001
                pass

    def _rescue_execute(self, job) -> tuple[str, str]:
        """Fusión alineada + SR + doble embedding + match conservador (I4)."""
        import numpy as np
        from motor.core.model import reembed_face
        from motor.core.superres import enhance
        from motor.core.identity_service import (
            IdentityDecision, Observation, MATCH)
        from motor.core import rescue_fusion as rf
        from motor.core import rescue_policy as rp

        cam = str(getattr(job, "camera_id", "") or
                  (job.meta or {}).get("camera_id") or "")
        try:
            cfg = self._cfg_for(cam) if callable(
                getattr(self, "_cfg_for", None)) else self.cfg
        except Exception:  # noqa: BLE001
            cfg = self.cfg
        if cfg is None:
            return "rejected", "exception"
        if not rp.resolve_enabled(cfg):
            return "rejected", "disabled"
        now = self._rescue_now()
        max_age = float(getattr(cfg, "rescue_max_age_s", 30.0) or 0.0)
        ts = float(getattr(job, "ts", 0.0) or 0.0)
        if max_age > 0.0 and ts > 0.0 and (now - ts) > max_age:
            return "deferred", "ttl"
        exp = float(getattr(job, "expires_at", 0.0) or 0.0)
        if exp > 0.0 and now > exp:
            return "deferred", "ttl"
        session_key = str(getattr(job, "session_key", "") or "")
        generation = str(getattr(job, "generation", "") or
                         getattr(self, "generation", "") or "")
        rep_key = (f"rescue:{generation}:{session_key}"
                   if generation else f"rescue:{session_key}")
        # I2: una sola aplicación por (generation, session_key). Si el sink ya
        # aplicó esta clave (p. ej. tras reinicio del worker), no se publica.
        try:
            if self.sink is not None and hasattr(self.sink, "is_applied") \
                    and self.sink.is_applied(rep_key):
                return "rejected", "sink:duplicate"
        except Exception:  # noqa: BLE001
            pass

        obs = getattr(job, "obs", None)
        if obs is None or getattr(obs, "embedding", None) is None:
            return "rejected", "no_embs"
        e0 = np.asarray(obs.embedding, dtype=np.float32)
        n0 = float(np.linalg.norm(e0))
        if not np.isfinite(n0) or n0 <= 1e-9:
            return "rejected", "no_embs"
        e0 = e0 / n0
        min_cos = float(getattr(cfg, "rescue_min_cos", 0.45) or 0.45)

        meta = dict(getattr(job, "meta", None) or {})
        material = list(getattr(job, "material", None) or [])
        # Fusión temporal alineada por kps (>=2 compatibles); con 1 recorte
        # válido se procesa igual (SR + re-embedding), sin promediar nada.
        fusion = rf.FusionResult()
        try:
            if rp.env_bool("RF_RESCUE_FUSION", bool(
                    getattr(cfg, "rescue_fusion", True))):
                fusion = rf.fuse_material(
                    material, max_frames=rp.MAX_FRAMES,
                    min_frames=rp.env_int(
                        "RF_RESCUE_FUSION_MIN_FRAMES",
                        int(getattr(cfg, "rescue_fusion_min_frames",
                                    rf.DEFAULT_MIN_FUSION_FRAMES)
                            or rf.DEFAULT_MIN_FUSION_FRAMES)),
                    max_residual=rp.env_float(
                        "RF_RESCUE_FUSION_MAX_RESIDUAL",
                        float(getattr(
                            cfg, "rescue_fusion_max_residual",
                            rf.DEFAULT_MAX_RESIDUAL)
                            or rf.DEFAULT_MAX_RESIDUAL)),
                    min_corr=rp.env_float(
                        "RF_RESCUE_FUSION_MIN_CORR",
                        float(getattr(
                            cfg, "rescue_fusion_min_corr",
                            rf.DEFAULT_MIN_CORR)
                            or rf.DEFAULT_MIN_CORR)),
                    now=now, max_age_s=max_age)
        except Exception:  # noqa: BLE001
            fusion = rf.FusionResult()

        # V4/S14: solo se fusionan >=3 recortes compatibles (tope 4). Si la
        # fusión no es fiable (menos de 3, incompatible, movimiento/duda) se
        # conserva el MEJOR ORIGINAL único como control; nunca se promedian
        # embeddings de recortes/personas distintas.
        candidates = []
        if (getattr(fusion, "image", None) is not None
                and getattr(fusion, "ref_kps", None) is not None):
            candidates.append((fusion.image, fusion.ref_kps))
        else:
            sel = rp.select_material(material, now=now, max_age_s=max_age,
                                     max_frames=rp.MAX_FRAMES)
            if sel.valid:
                best = max(sel.valid, key=rf.frame_weight)
                c, k, _t = rp.material_parts(best)
                candidates.append((c, k))
        if not candidates:
            return "rejected", "no_embs"

        embs = []
        any_emb = False
        err_count = 0
        for c, kps in candidates[:rp.MAX_FRAMES + 1]:
            try:
                up = enhance(c, cfg)
                if up is None:
                    continue
                sx = up.shape[1] / float(max(1, c.shape[1]))
                sy = up.shape[0] / float(max(1, c.shape[0]))
                kk = np.asarray(kps, dtype=np.float32).copy()
                kk[:, 0] *= sx
                kk[:, 1] *= sy
                e = reembed_face(up, kk)
                if e is None:
                    continue
                e = np.asarray(e, dtype=np.float32)
                n = float(np.linalg.norm(e))
                if not np.isfinite(n) or n <= 1e-9:
                    continue
                any_emb = True
                e = e / n
                if float(np.dot(e, e0)) >= min_cos:
                    embs.append(e)
            except Exception:  # noqa: BLE001
                err_count += 1
                continue
        if not embs:
            if err_count and not any_emb:
                return "retry", "exception"
            return "rejected", ("low_cos" if any_emb else "no_embs")
        mean = np.mean(np.stack(embs, axis=0), axis=0).astype(np.float32)
        nm = float(np.linalg.norm(mean))
        if not np.isfinite(nm) or nm <= 1e-9:
            return "rejected", "no_embs"
        mean = mean / nm

        rescue_obs = Observation(
            embedding=mean, sharpness=float(getattr(obs, "sharpness", 0.0)),
            det_score=float(getattr(obs, "det_score", 0.0)),
            face_side=float(getattr(obs, "face_side", 0.0)),
            pose=getattr(obs, "pose", None),
            yaw=float(getattr(obs, "yaw", 0.0)),
            pitch=float(getattr(obs, "pitch", 0.0)),
            ts=ts, key=str(getattr(job, "evidence_id", "") or ""),
            camera_id=cam)

        lock = getattr(self, "_decision_lock", None)
        if lock is None:
            from contextlib import nullcontext
            ctx_lock = nullcontext()
        else:
            ctx_lock = lock

        # Cifras de imagen a publicar: recorte fusionado (o mejor suelto)
        # re-codificado por el worker; el frame completo solo si venía del
        # pase original (nunca se referencia el buffer vivo).
        crop_bytes = meta.get("crop_bytes")
        frame_bytes = meta.get("frame_bytes") or b""
        if not crop_bytes:
            try:
                base_img = (fusion.image if getattr(fusion, "image", None)
                            is not None else candidates[0][0])
                crop_bytes = self._encode_bytes(np.ascontiguousarray(base_img))
            except Exception:  # noqa: BLE001
                crop_bytes = b""
        if not crop_bytes:
            return "rejected", "sink:no_crop"

        try:
            with ctx_lock:
                # V4/S14: el ORIGINAL queda como control (se puntúa sin
                # modificarlo) para medir mejora neta y resultado verificable.
                orig = None
                try:
                    orig = self.identity._score(obs)
                except Exception:  # noqa: BLE001
                    orig = None
                orig_person = getattr(orig, "person", None) if orig is not None else None
                try:
                    orig_score = float(getattr(orig, "best_score", 0.0) or 0.0)
                except (TypeError, ValueError):
                    orig_score = 0.0
                res = self.identity._score(rescue_obs)
                best = getattr(res, "person", None)
                score = float(getattr(res, "best_score", 0.0) or 0.0)
                second = float(getattr(res, "second_score", 0.0) or 0.0)
                min_score = float(getattr(cfg, "rescue_min_score", 0.60)
                                  or 0.60)
                improved = bool(
                    best is not None and (
                        orig is None
                        or (orig_person is not None and str(best) != str(orig_person))
                        or score > orig_score + 1e-6))
                meta["rescue_control"] = {
                    "original_person": (None if orig_person is None
                                        else str(orig_person)),
                    "original_score": round(float(orig_score), 6),
                    "rescue_score": round(float(score), 6),
                    "improved": improved,
                    "fused": bool(getattr(fusion, "fused", False)),
                    "frames": int(getattr(fusion, "used", 0) or 0),
                    "fusion_reason": str(getattr(fusion, "reason", "") or ""),
                    "rejected": dict(getattr(fusion, "rejected", {}) or {}),
                }
                job.meta = meta
                # Conservador (I4): solo match a identidad existente, score
                # seguro y margen >= 0.05; nunca crea persona ni admite.
                if not best or score < min_score:
                    return "rejected", "low_score"
                if (score - second) < 0.05:
                    return "rejected", "margin"
                decision = IdentityDecision(
                    MATCH, "rescue", person=str(best), session_key=session_key,
                    score=score, second=second, representative=rescue_obs,
                    candidates=[])
                # ctx SIN "embedding": no admite en galería (I4). "late": True
                # evita la guarda stale y no retrocede _last_publish_ts (I6).
                ctx = {
                    "sin_rostro": False, "crop": crop_bytes,
                    "frame": frame_bytes,
                    "event_id": meta.get("event_id") or getattr(
                        job, "event_id", ""),
                    "camera_id": cam,
                    "local_id": meta.get("local_id", getattr(
                        job, "local_id", 1)),
                    "ts": ts,
                    "bbox": meta.get("bbox"),
                    "frame_idx": meta.get("frame_idx", getattr(
                        job, "frame_idx", 0)),
                    "side": float(getattr(obs, "face_side", 0.0) or 0.0),
                    "pose": getattr(obs, "pose", None),
                    "yaw": float(getattr(obs, "yaw", 0.0) or 0.0),
                    "pitch": float(getattr(obs, "pitch", 0.0) or 0.0),
                    "det_score": float(getattr(obs, "det_score", 0.0) or 0.0),
                    "session_key": session_key,
                    "rep_key": rep_key,
                    "sharpness": float(getattr(obs, "sharpness", 0.0) or 0.0),
                    "frame_shape": meta.get("face_shape"),
                    "source": "rescue",
                    "late": True,
                    "rescue_reason": getattr(job, "reason", ""),
                    "rescue_fused": bool(getattr(fusion, "fused", False)),
                    "rescue_frames": int(getattr(fusion, "used", 1) or 1),
                }
                status = self._apply_decision(decision, ctx)
                if status == "applied":
                    return "matched", ""
                return "rejected", f"sink:{status or 'error'}"
        except Exception:  # noqa: BLE001
            return "retry", "exception"

    def _rescue_task(self, obs, session_key, material, crop, frame, meta) -> None:
        """Compatibilidad directa (sin cola) del antiguo _rescue_task F4."""
        try:
            if not self._rescue_enabled():
                return
            from motor.core.rescue_queue import RescueJob
            generation = str(getattr(self, "generation", "") or "")
            job = RescueJob(
                generation=generation, session_key=str(session_key or ""),
                reason=str((meta or {}).get("reason") or ""),
                event_id=str((meta or {}).get("event_id") or ""),
                camera_id=str((meta or {}).get("camera_id") or ""),
                local_id=int((meta or {}).get("local_id") or 1),
                frame_idx=int((meta or {}).get("frame_idx") or 0),
                ts=float((meta or {}).get("ts") or 0.0), obs=obs,
                material=list(material or []), meta=dict(meta or {}),
                payload={"crop_bytes": crop, "frame_bytes": frame})
            meta = dict(job.meta)
            meta.setdefault("crop_bytes", crop)
            meta.setdefault("frame_bytes", frame)
            job.meta = meta
            metrics = self._rescue_metrics_obj()
            metrics.start()
            status, cause = self._rescue_execute(job)
            if status == "matched":
                metrics.finish_matched()
            elif status == "deferred":
                metrics.finish_deferred(cause)
            else:
                metrics.finish_rejected(cause)
                self._rescue_fail_streak = int(
                    getattr(self, "_rescue_fail_streak", 0) or 0) + 1
            self._rescue_sync_legacy()
        except Exception:  # noqa: BLE001
            try:
                self._rescue_metrics_obj().finish_rejected("exception")
                self._rescue_sync_legacy()
            except Exception:  # noqa: BLE001
                pass

    def _queue_stream_hq(self, ctx: dict, person: str, foto_id: str) -> None:
        """Programa la foto HQ diferida (se encola cuando la pista sume frames).

        Antes se encolaba en la primera publicación (1 frame) y se descartaba
        la caché de la pista. Ahora se guarda la publicación pendiente y
        `_flush_stream_hq` la vuelca cuando hay >=2 frames o vence el plazo;
        así MF-SR recibe varios fotogramas cuando la pista los tiene.
        """
        gov = getattr(self, "resource_governor", None)
        if gov is not None and not gov.permite_prioridad(5):
            self.hq_governor_skipped = int(
                getattr(self, "hq_governor_skipped", 0)) + 1
            return
        try:
            if not getattr(self.cfg, "stream_hq_enabled", True):
                return
            if not person or not foto_id:
                return
            key = str(ctx.get("session_key") or "")
            if not key:
                return
            if getattr(self, "_hq_media_pending", None) is None:
                self._hq_media_pending = {}
            with self._hq_media_get_lock():
                if len(self._hq_media_pending) >= 512:
                    # Acotado: descarta la publicación más antigua.
                    try:
                        oldest = min(
                            self._hq_media_pending.items(),
                            key=lambda kv: kv[1].get("created", 0.0))[0]
                        self._hq_media_pending.pop(oldest, None)
                    except Exception:  # noqa: BLE001
                        pass
                self._hq_media_pending[str(foto_id)] = {
                    "local_id": ctx.get("local_id") or 1,
                    "camera_id": str(ctx.get("camera_id") or ""),
                    "ts": ctx.get("ts"),
                    "session_key": key,
                    "person": str(person),
                    "foto_id": str(foto_id),
                    "created": time.time(),
                }
        except Exception:  # noqa: BLE001
            pass

    def _write_stream_hq_job(self, rec: dict, frames: list) -> bool:
        """Escribe un job PNG+JSON para `photo_worker` (contrato rf-photo)."""
        try:
            if not frames or not rec.get("camera_id") or not rec.get("person"):
                return False
            import cv2
            local = str(rec.get("local_id") or 1)
            cam = str(rec.get("camera_id") or "")
            person = str(rec.get("person") or "")
            foto_id = str(rec.get("foto_id") or "")
            root = self.review_root or PROYECTO
            storage = getattr(self, "storage_protection", None)
            if storage is not None:
                estimado = 0
                for item in frames:
                    try:
                        estimado += int(getattr(item[1], "nbytes", 0) or 0)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    chk = storage.puede_escribir(estimado,
                                                 categoria="candidates")
                except Exception:  # noqa: BLE001
                    chk = {"ok": True}
                if not chk.get("ok"):
                    self.hq_storage_rejected = int(
                        getattr(self, "hq_storage_rejected", 0)) + 1
                    return False
            out_dir = os.path.join(root, "motor", "caras", local, cam, person)
            out_path = os.path.join(
                out_dir, album_filename(
                    cam, float(rec.get("ts") or time.time()), foto_id))
            qdir = os.path.join(root, "motor", "photo_queue", local, cam)
            os.makedirs(qdir, exist_ok=True)
            items = []
            for i, (_score, z, fb) in enumerate(frames):
                src_path = os.path.join(qdir, f"{foto_id}_f{i}.png")
                if not cv2.imwrite(src_path, z, [cv2.IMWRITE_PNG_COMPRESSION, 3]):
                    continue
                items.append({"src": src_path,
                              "bbox": [int(round(v)) for v in fb]})
            if not items:
                return False
            job = {"frames": items, "out": out_path, "ts": time.time()}
            tmp = os.path.join(qdir, "." + foto_id + ".json.tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(job, fh)
            os.replace(tmp, os.path.join(qdir, foto_id + ".json"))
            self.hq_queued += 1
            return True
        except Exception:  # noqa: BLE001 — HQ es diferible; nunca rompe el stream
            return False

    def _hq_media_get_lock(self):
        lk = getattr(self, "_hq_media_lock", None)
        if lk is None:
            lk = threading.RLock()
            self._hq_media_lock = lk
        return lk

    def _flush_stream_hq(self, force: bool = False) -> None:
        """Vuelca las publicaciones HQ cuando hay frames suficientes o vencen.

        V4.5 F02.01: usa SOLO el registro de publicación `_hq_media_pending`
        (foto_id -> rec), nunca el de espera de identidad.
        """
        try:
            if not getattr(self, "_hq_media_pending", None):
                return
            if getattr(self, "_hq_media_pending", None) is None:
                self._hq_media_pending = {}
            now = time.time()
            flush_s = float(getattr(self.cfg, "stream_hq_flush_s", 2.0) or 2.0)
            with self._hq_media_get_lock():
                items = list(self._hq_media_pending.items())
            for fid, rec in items:
                frames = self._hq_frames.get(rec.get("session_key") or "") or []
                age = now - float(rec.get("created") or now)
                if not frames:
                    if age >= flush_s or force:
                        with self._hq_media_get_lock():
                            self._hq_media_pending.pop(fid, None)
                    continue
                if not force and len(frames) < 2 and age < flush_s:
                    continue
                self._write_stream_hq_job(rec, list(frames))
                with self._hq_media_get_lock():
                    self._hq_media_pending.pop(fid, None)
            # Liberar cachés de pistas que ya no tienen publicaciones pendientes.
            with self._hq_media_get_lock():
                pending_keys = {r.get("session_key")
                                for r in self._hq_media_pending.values()}
            for key in list(self._hq_frames):
                if key not in pending_keys:
                    self._hq_frames.pop(key, None)
        except Exception:  # noqa: BLE001
            pass

    def _display_crop(self, img, face, bbox):
        """Recorte de display: busto nativo si aporta más píxeles que el tight.

        Con `RF_PRESERVE_NATIVE_RESOLUTION=1` extrae la cara directamente de la
        imagen ORIGINAL transformando la caja al espacio nativo (sin ampliar ni
        recomprimir); nunca devuelve una versión reducida por el límite 640.
        """
        if getattr(self, "preserve_native", False) and bbox is not None:
            tls = getattr(self, "_tls", None)
            native = getattr(tls, "native_frame", None) if tls else None
            if native is not None and getattr(native, "original", None) is img:
                try:
                    crop, _meta = native.extract_face(bbox, from_original=True)
                    if getattr(crop, "size", 0) > 0:
                        if not getattr(self.cfg, "busto_enabled", True):
                            return crop
                        try:
                            from motor.core.superres import busto_frame
                            busto = busto_frame(img, bbox, self.cfg)
                            if (busto is not None
                                    and getattr(busto, "size", 0)
                                    >= getattr(crop, "size", 0)):
                                return busto
                        except Exception:  # noqa: BLE001
                            pass
                        return crop
                except Exception:  # noqa: BLE001
                    pass
        tight = self.crop(img, face)
        if not getattr(self.cfg, "busto_enabled", True):
            return tight
        try:
            from motor.core.superres import busto_frame

            busto = busto_frame(img, bbox, self.cfg)
            if busto is not None and getattr(busto, "size", 0) >= getattr(tight, "size", 0):
                return busto
        except Exception:  # noqa: BLE001 — el display nunca rompe el flujo
            pass
        return tight

    def _admit(self, person, embedding, sharpness, face_side, *, bootstrap,
               secure, camera_id, frame_idx, session_verified=False,
               frontal=True, sil=None, score=0.0) -> None:
        """Aplica la admisión a galería y cuenta el resultado.

        `frontal=False` (oblicua/perfil): la cara NO entra en la galería aunque
        el match sea correcto (su embedding contamina el centroide); sí se
        admite el torso en `_admit_torso`.
        """
        # Anti-contaminación (2026-12-04): un MATCH/REINFORCE solo reinyecta su
        # embedding si es frontal, lo bastante grande y con score SEGURO. Un
        # match de banda gris a 0.45-0.55 (p. ej. una cara con gorra) admitía
        # basura en la galería y el error se retroalimentaba: cada nueva foto de
        # esa persona "confirmaba" el error con más fuerza.
        if not bootstrap:
            min_score = float(getattr(self.cfg, "identity_admit_min_score", 0.60))
            min_side = float(getattr(self.cfg, "identity_admit_min_side", 45.0))
            if not frontal:
                self.admission_skipped += 1
                self._indirect_reasons_note("not_frontal")
                return
            if float(score) < min_score:
                self.admission_skipped += 1
                self._indirect_reasons_note("gray_score")
                return
            if float(face_side) < min_side:
                self.admission_skipped += 1
                self._indirect_reasons_note("admit_small")
                return
        try:
            ok, reason = should_admit(
                self.store, person, embedding, sharpness, face_side, self.cfg,
                bootstrap=bootstrap, secure=secure,
                session_verified=session_verified)
        except Exception:  # noqa: BLE001 — fail-closed: no contaminar la galería
            ok, reason = False, "error"

        self.admission_reasons[reason] = self.admission_reasons.get(reason, 0) + 1
        try:
            self.identity.record_admission(ok, reason)
        except Exception:  # noqa: BLE001
            pass

        if not ok:
            self.admission_skipped += 1
            return
        self.admitted += 1
        source = f"stream:{camera_id}:{frame_idx}"
        try:
            if reason == "capped":
                replace_worst_encoding(self.store, person, embedding, sharpness,
                                       pose=self._pose_cache.get(person, ""),
                                       source=source)
            else:
                self.store.add(person, [embedding], [sharpness],
                               [self._pose_cache.get(person, "")],
                               sources=[source], sils=[sil])
        except Exception:  # noqa: BLE001 — la galería se reintenta en la próxima
            pass

    def _indirect_reasons_note(self, reason: str) -> None:
        """Contador de rechazos que no pasan por `should_admit`."""
        self.admission_reasons[reason] = self.admission_reasons.get(reason, 0) + 1

    def _admit_torso(self, person, torso_desc, *, frontal: bool,
                     camera_id: str = "", score=None) -> None:
        """Guarda el descriptor de ropa del query en la persona (L1b).

        Solo con match fiable: el torso es una galería de APOYO, nunca debe
        contaminarse con la ropa de otra persona. La procedencia (cámara y
        score de la admisión facial que lo aprendió) se conserva en `src` para
        que la corroboración pueda verificar que el ancla es segura.
        """
        if torso_desc is None or not bool(getattr(self.cfg, "stream_torso_admit", True)):
            return
        try:
            cam = str(camera_id or "").strip()
            src = ""
            try:
                sc = float(score) if score is not None else None
            except (TypeError, ValueError):
                sc = None
            if cam and sc is not None and 0.0 <= sc <= 1.0:
                src = f"stream:{cam}:{self.local_id}:{sc:.4f}"
            else:
                src = f"stream:{self.local_id}"
            self.store.add_appearance(person, torso_desc, ts=self.clock(),
                                      src=src)
            self.torso_admitted += 1
        except Exception:  # noqa: BLE001
            pass

    def _analyze_generic(self, img, det_size, min_score: float):
        """Analiza con el proveedor configurado (proceso aislado si existe).

        Acepta int o tuple/list ((1280,1280)); V4.9 hacía `int((1280,1280))`,
        que lanzaba TypeError y el analizador histórico lo convertía en "sin
        caras" (el detector nunca se ejecutaba). Se normaliza explícitamente y
        se rechaza un tamaño no cuadrado en lugar de coaccionar en silencio.
        """
        from motor.core.hq_history import detector_size_scalar
        ds = detector_size_scalar(det_size)
        fn = getattr(self, "analyze_fn_generic", None)
        if callable(fn):
            return fn(img, ds, float(min_score))
        return _default_analyze(img, (ds, ds), float(min_score))

    def _reembed_generic(self, img, kps):
        """Embedding ArcFace directo (proceso aislado si existe)."""
        fn = getattr(self, "reembed_fn", None)
        if callable(fn):
            return fn(img, kps)
        from motor.core.model import reembed_face
        return reembed_face(img, kps)

    def _hq_face_region_hit(self, face, hq_ctx, img):
        """¿El centro de `face` (coords HQ) cae en la región del pase origen?

        Mapea la bbox de análisis (`hq_ctx["bbox"]`) al tamaño de la imagen
        HQ usando `hq_ctx["ref_size"]`. Devuelve True/False, o None si falta
        información para verificarlo (correspondencia no demostrable).
        """
        try:
            from motor.core import geometry_map as gmap
            bbox_an = hq_ctx.get("bbox") if isinstance(hq_ctx, dict) else None
            ref = hq_ctx.get("ref_size") if isinstance(hq_ctx, dict) else None
            shape = getattr(img, "shape", None)
            if (not bbox_an or not ref or len(ref) < 2
                    or shape is None or len(shape) < 2):
                return None
            dst_size = (int(shape[1]), int(shape[0]))
            src_size = (int(ref[0]), int(ref[1]))
            # V4.8 C01: el gestor HQ entrega un RECORTE del ROI normalizado
            # (`crop_roi`), no el fotograma principal completo. Comparar
            # aspect ratios del recorte contra el frame de analisis hacia que
            # `same_framing_transform` devolviera None y se rechazara TODA
            # confirmacion HQ (hq_assist rejected=100 %). Con `crop_roi` la
            # correspondencia es demostrable: el centro de la cara en el
            # recorte, re-mapeado al frame completo por el ROI, debe caer en
            # la bbox normalizada del pase.
            crop_roi = (hq_ctx.get("crop_roi")
                        if isinstance(hq_ctx, dict) else None)
            try:
                roi_vals = ([float(v) for v in crop_roi]
                            if crop_roi is not None and len(crop_roi) == 4
                            else None)
            except (TypeError, ValueError):
                roi_vals = None
            if (roi_vals is not None
                    and all(0.0 <= v <= 1.0 for v in roi_vals)
                    and roi_vals[2] > roi_vals[0]
                    and roi_vals[3] > roi_vals[1]):
                bx1 = float(bbox_an[0]) / max(1.0, float(src_size[0]))
                by1 = float(bbox_an[1]) / max(1.0, float(src_size[1]))
                bx2 = float(bbox_an[2]) / max(1.0, float(src_size[0]))
                by2 = float(bbox_an[3]) / max(1.0, float(src_size[1]))
                exp = (min(bx1, bx2), min(by1, by2),
                       max(bx1, bx2), max(by1, by2))
                fb = getattr(face, "bbox", (0, 0, 0, 0))
                fx = ((float(fb[0]) + float(fb[2])) / 2.0) / max(
                    1.0, float(dst_size[0]))
                fy = ((float(fb[1]) + float(fb[3])) / 2.0) / max(
                    1.0, float(dst_size[1]))
                gx = roi_vals[0] + fx * (roi_vals[2] - roi_vals[0])
                gy = roi_vals[1] + fy * (roi_vals[3] - roi_vals[1])
                mw = 0.25 * max(1e-6, exp[2] - exp[0])
                mh = 0.25 * max(1e-6, exp[3] - exp[1])
                return ((exp[0] - mw) <= gx <= (exp[2] + mw)
                        and (exp[1] - mh) <= gy <= (exp[3] + mh))
            # V4.4 U02.03: transformacion DEMOSTRABLE. Si los encuadres no
            # comparten aspecto y no hay content_rect/letterbox conocido, la
            # correspondencia no es demostrable -> None.
            rect = hq_ctx.get("content_rect") if isinstance(hq_ctx, dict) else None
            if rect is not None:
                tf = gmap.derive_transform(src_size, dst_size, mode="crop",
                                           content_rect=rect)
            else:
                tf = gmap.same_framing_transform(src_size, dst_size)
            if tf is None:
                return None
            x1, y1, x2, y2 = tf.map_bbox(bbox_an)
            fb = getattr(face, "bbox", (0, 0, 0, 0))
            cx = (float(fb[0]) + float(fb[2])) / 2.0
            cy = (float(fb[1]) + float(fb[3])) / 2.0
            mw = 0.25 * max(1.0, x2 - x1)
            mh = 0.25 * max(1.0, y2 - y1)
            return ((x1 - mw) <= cx <= (x2 + mw)
                    and (y1 - mh) <= cy <= (y2 + mh))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _roi_normalizada(bbox, img):
        """V4.6 A13/F04: bbox en pixeles -> ROI normalizada 0..1 (x1,y1,x2,y2).

        Si el bbox ya viene normalizado (todo <= 1) se valida tal cual. Si el
        resultado no es una region valida devuelve None (nunca un recorte
        erroneo).
        """
        try:
            if bbox is None or len(bbox) != 4:
                return None
            vals = [float(v) for v in bbox]
            if not all(v == v for v in vals):
                return None
            if max(abs(v) for v in vals) <= 1.0:
                x1, y1, x2, y2 = vals
            else:
                shape = getattr(img, "shape", None)
                if shape is None or len(shape) < 2:
                    return None
                h, w = float(shape[0]), float(shape[1])
                if w <= 0 or h <= 0:
                    return None
                x1, y1, x2, y2 = (v / dw for v, dw in (
                    (vals[0], w), (vals[1], h), (vals[2], w), (vals[3], h)))
            x1, x2 = sorted((x1, x2))
            y1, y2 = sorted((y1, y2))
            x1 = min(1.0, max(0.0, x1))
            y1 = min(1.0, max(0.0, y1))
            x2 = min(1.0, max(0.0, x2))
            y2 = min(1.0, max(0.0, y2))
            if x2 - x1 < 0.005 or y2 - y1 < 0.005:
                return None
            return (round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6))
        except (TypeError, ValueError):
            return None

    def _select_hq_face(self, faces, hq_ctx, img):
        """Índice de la ÚNICA cara HQ asociada al pase de origen, o None.

        V4.4 U03.01: nunca se entrega el mismo hq_context a varias caras. Con
        una sola cara se acepta salvo contradicción explícita; con varias se
        exige que exactamente una caiga en la región mapeada.
        """
        if isinstance(hq_ctx, dict) and str(
                hq_ctx.get("source_kind") or "") == "hq_history":
            # V4.9: el frame entregado es un recorte NATIVO alrededor de la cara
            # ya asociada de forma única por MainHistoryService (geometría +
            # tiempo validados en el servicio). Se exige exactamente una cara
            # detectada en ese recorte; con >1 no se confirma.
            if len(faces) == 1:
                self.hq_select_ok = int(getattr(self, "hq_select_ok", 0)) + 1
                return 0
            if len(faces) > 1:
                self.hq_select_multi = int(
                    getattr(self, "hq_select_multi", 0)) + 1
            else:
                self.hq_select_miss = int(
                    getattr(self, "hq_select_miss", 0)) + 1
            return None
        if not faces:
            return None
        if len(faces) == 1:
            # V4.5 F04/D04: una sola deteccion NO convierte una geometria
            # desconocida (r is None) en correspondencia valida. Solo se
            # acepta si la region mapeada se demuestra (r is True).
            r = self._hq_face_region_hit(faces[0], hq_ctx, img)
            if r is True:
                self.hq_select_ok = int(
                    getattr(self, "hq_select_ok", 0)) + 1
                return 0
            if r is False:
                self.hq_select_miss = int(
                    getattr(self, "hq_select_miss", 0)) + 1
            else:
                self.hq_select_unknown = int(
                    getattr(self, "hq_select_unknown", 0)) + 1
            return None
        hits = []
        for i, f in enumerate(faces):
            if self._hq_face_region_hit(f, hq_ctx, img) is True:
                hits.append(i)
        if len(hits) == 1:
            self.hq_select_ok = int(getattr(self, "hq_select_ok", 0)) + 1
            return hits[0]
        self.hq_select_multi = int(getattr(self, "hq_select_multi", 0)) + 1
        return None

    def _hq_get_lock(self):
        lk = getattr(self, "_hq_identity_lock", None)
        if lk is None:
            lk = threading.RLock()
            self._hq_identity_lock = lk
        return lk

    def _hq_terminal_note(self, terminal: str) -> None:
        """Cuenta una resolucion TERMINAL de la espera de identidad HQ."""
        try:
            term = getattr(self, "_hq_identity_terminal", None)
            if term is None:
                term = self._hq_identity_terminal = {}
            term[terminal] = int(term.get(terminal, 0)) + 1
        except Exception:  # noqa: BLE001
            pass

    def _hq_prune_pending(self, now: float | None = None) -> None:
        """Resuelve de forma TERMINAL las esperas de identidad vencidas.

        V4.5 F02.02/F02.03/D06: retirar la entrada NO es suficiente; cada
        vencimiento deja un resultado terminal contabilizado (``expired``).
        La entrada guarda su estado en una maquina sencilla:
        WAITING -> EXPIRED | RESOLVED | CANCELLED.
        """
        try:
            now = time.monotonic() if now is None else float(now)
            pend = getattr(self, "_hq_identity_pending", None)
            if pend is None:
                return
            with self._hq_get_lock():
                for k in [k for k, rec in list(pend.items())
                          if self._hq_deadline(rec) <= now]:
                    pend.pop(k, None)
                    self._hq_terminal_note("expired")
                # V4.6 F08/A10: la eviccion por limite 512 es un resultado
                # TERMINAL explicito (no un simple pop sin contabilizar).
                while len(pend) > 512:
                    pend.popitem(last=False)
                    self._hq_terminal_note("expired")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _hq_deadline(rec) -> float:
        """Plazo monotónico de una entrada de espera (acepta formato viejo)."""
        if isinstance(rec, dict):
            try:
                return float(rec.get("deadline"))
            except (TypeError, ValueError):
                return 0.0
        try:
            return float(rec)
        except (TypeError, ValueError):
            return 0.0

    def _hq_pending_session_set(self, session_key: str,
                                seconds: float | None = None) -> None:
        """Marca una sesión con pase HQ admitido pendiente de consumir."""
        skey = str(session_key or "")
        if not skey:
            return
        try:
            if seconds is None:
                seconds = float(getattr(
                    self.cfg, "hq_history_window_s", 45.0) or 45.0)
        except (TypeError, ValueError):
            seconds = 45.0
        # El tail RTSP puede tardar ~30 s + decodificación: margen mínimo.
        deadline = time.monotonic() + max(45.0, float(seconds))
        d = getattr(self, "_hq_pending_sessions", None)
        if not isinstance(d, dict):
            d = self._hq_pending_sessions = {}
        d[skey] = deadline

    def _hq_pending_session_active(self, session_key: str) -> bool:
        d = getattr(self, "_hq_pending_sessions", None)
        if not isinstance(d, dict):
            return False
        skey = str(session_key or "")
        deadline = float(d.get(skey, 0.0) or 0.0)
        if deadline <= 0.0:
            return False
        if time.monotonic() >= deadline:
            d.pop(skey, None)
            return False
        return True

    def _hq_pending_session_clear(self, session_key: str) -> None:
        d = getattr(self, "_hq_pending_sessions", None)
        if isinstance(d, dict):
            d.pop(str(session_key or ""), None)

    def _hq_note_request(self, session_key: str, obs, admitted) -> None:
        """Registra una petición HQ ADMITIDA para diferir el nacimiento.

        V4.4 U03.03: solo se aplaza por una solicitud realmente admitida
        (``started``/``active``), nunca por una rechazada (governor/pausa/
        presupuesto). El plazo usa reloj monotónico.
        V4.5 F02.02: una solicitud repetida NO prolonga indefinidamente la
        espera (el plazo se acota a `created + hq_assist_max_age_s`).
        """
        try:
            cfg = self.cfg
            if not bool(getattr(cfg, "hq_identity_assist", False)):
                return
            wait_s = float(getattr(cfg, "hq_assist_wait_birth_s", 0.0) or 0.0)
            if wait_s <= 0:
                return
            if isinstance(admitted, str) and admitted in (
                    "started", "active", "queued", "extended",
                    "deduplicated"):
                now = time.monotonic()
                pend = getattr(self, "_hq_identity_pending", None)
                if pend is None:
                    pend = collections.OrderedDict()
                    self._hq_identity_pending = pend
                max_age = float(getattr(cfg, "hq_assist_max_age_s", 0.0) or 0.0)
                with self._hq_get_lock():
                    prev = pend.get(str(session_key))
                    created = now
                    if isinstance(prev, dict):
                        created = float(prev.get("created", now))
                    deadline = now + wait_s
                    if max_age > 0:
                        deadline = min(deadline, created + max_age)
                    pend[str(session_key)] = {
                        "created": created,
                        "deadline": deadline,
                        "state": "WAITING",
                    }
                self._hq_prune_pending(now)
        except Exception:  # noqa: BLE001
            pass

    def _hq_resolve_pending(self, session_key: str, terminal: str) -> None:
        """Cierra de forma terminal una espera de identidad HQ."""
        try:
            pend = getattr(self, "_hq_identity_pending", None)
            if not pend:
                return
            with self._hq_get_lock():
                rec = pend.pop(str(session_key), None)
            if rec is not None:
                self._hq_terminal_note(terminal)
        except Exception:  # noqa: BLE001
            pass

    def _hq_cancel_all(self, terminal: str = "cancelled") -> None:
        """Cancela TODAS las esperas (desactivar flag, cierre, parada)."""
        try:
            pend = getattr(self, "_hq_identity_pending", None)
            if not pend:
                return
            with self._hq_get_lock():
                n = len(pend)
                pend.clear()
            for _ in range(n):
                self._hq_terminal_note(terminal)
        except Exception:  # noqa: BLE001
            pass

    def _hq_birth_defer_active(self, session_key: str, obs) -> bool:
        """¿Debe diferirse el nacimiento de este pase esperando HQ?"""
        try:
            cfg = self.cfg
            if not bool(getattr(cfg, "hq_identity_assist", False)):
                # V4.5 F02.02: desactivar el flag cancela las esperas vivas.
                self._hq_cancel_all("cancelled")
                return False
            wait_s = float(getattr(cfg, "hq_assist_wait_birth_s", 0.0) or 0.0)
            if wait_s <= 0:
                self._hq_cancel_all("cancelled")
                return False
            side = float(getattr(obs, "face_side", 0.0) or 0.0)
            min_side = float(getattr(cfg, "hq_assist_min_analysis_side",
                                    40.0) or 40.0)
            if side >= min_side:
                return False
            if not bool(getattr(cfg, "hq_capture_enabled", True)):
                self._hq_cancel_all("cancelled")
                return False
            now = time.monotonic()
            self._hq_prune_pending(now)
            pend = getattr(self, "_hq_identity_pending", {})
            with self._hq_get_lock():
                rec = pend.get(str(session_key))
            return rec is not None and now < self._hq_deadline(rec)
        except Exception:  # noqa: BLE001
            return False

    def _hq_assist_allowed(self, hq_confirm) -> bool:
        """Guarda RF_HQ_ASSIST_REQUIRE_HQ_OFFER (V4.4 U03-A).

        Con el flag ON solo se confirma si HQ esta habilitado/activo (el
        contexto trae ``hq_active`` de una sesion HQ real). Con el flag OFF no
        añade restriccion (comportamiento V4.3).
        """
        try:
            cfg = self.cfg
            if not bool(getattr(cfg, "hq_capture_enabled", True)):
                return False
            if bool(getattr(cfg, "hq_assist_require_hq_offer", False)):
                return bool(isinstance(hq_confirm, dict)
                            and hq_confirm.get("hq_active"))
            return True
        except Exception:  # noqa: BLE001
            return False

    def _resolve_original_frame(self, local_id, camera_id, frame_id, frame_idx):
        """V4.7 B02: recupera el fotograma ORIGINAL de la fuente real.

        Devuelve dict con ok/sha256/size/ts/clock_domain o None. No es una
        auto-declaración: la fuente (buffer/retro) debe poder devolver el
        fotograma concreto; si no, la correspondencia es unknown.
        """
        fn = getattr(self, "frame_resolver", None)
        if not callable(fn):
            return None
        try:
            res = fn(int(local_id or 0), str(camera_id or ""),
                     str(frame_id or ""), frame_idx)
            return res if isinstance(res, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def _hq_history_clock_tol(self) -> float:
        try:
            v = getattr(self.cfg, "hq_history_clock_tol_s", None)
            if v is not None:
                return max(0.05, float(v))
        except Exception:  # noqa: BLE001
            pass
        try:
            from motor.core.hq_history import HistoryConfig
            return float(HistoryConfig.from_env().clock_tol_s)
        except Exception:  # noqa: BLE001
            return 0.9

    def _hq_history_temporal_state(self, candidate, hq_ctx):
        """V4.9: correspondencia temporal del HQ HISTÓRICO (ventana del pase).

        A diferencia del HQ `live` legado (fotograma principal RECIENTE), aquí
        el fotograma se recupera del búfer del intervalo EXACTO del pase. Se
        exige: coherencia de pase (request_id/event_id/session_key/track_id),
        captura dentro de la ventana con tolerancia, incertidumbre de reloj
        acotada, asociación ÚNICA con geometría válida y trazabilidad real del
        fotograma (keyframe/paquete + sha256/bytes recuperables del búfer).
        Cualquier `unknown`/`incompatible` rechaza sin mutar identidad.
        """
        try:
            req_id = str(hq_ctx.get("request_id") or "").strip()
            event_id = str(hq_ctx.get("event_id") or "").strip()
            session_key = str(hq_ctx.get("session_key") or "").strip()
            track_id = str(hq_ctx.get("track_id") or "").strip()
            if not req_id or not event_id or not session_key or not track_id:
                return ("unknown", "hq_history_metadatos_incompletos")
            if event_id != str(getattr(candidate, "event_id", "") or ""):
                return ("incompatible", "evento_hq_distinto")
            w_start = hq_ctx.get("window_start")
            w_end = hq_ctx.get("window_end")
            cap = hq_ctx.get("capture_ts")
            if w_start is None or w_end is None or cap is None:
                return ("unknown", "ventana_o_captura_ausente")
            try:
                w_start, w_end, cap = float(w_start), float(w_end), float(cap)
            except (TypeError, ValueError):
                return ("unknown", "ventana_invalida")
            if w_end < w_start:
                return ("incompatible", "ventana_invertida")
            tol = self._hq_history_clock_tol()
            if cap < w_start - tol or cap > w_end + tol:
                return ("incompatible", "frames_fuera_de_ventana")
            # V4.10 (D08): incertidumbre ausente/inválida NO equivale a 0
            # (cierto). NaN/negativo también se rechazan.
            unc_raw = hq_ctx.get("clock_uncertainty_s", None)
            if unc_raw is None:
                return ("unknown", "incertidumbre_ausente")
            try:
                unc = float(unc_raw)
            except (TypeError, ValueError):
                return ("unknown", "incertidumbre_invalida")
            if not (unc >= 0.0) or unc > tol:
                return ("unknown", "reloj_incierto")
            assoc = hq_ctx.get("association")
            if not isinstance(assoc, dict):
                return ("unknown", "asociacion_ausente")
            st = str(assoc.get("state") or "")
            if st != "unique":
                return ("incompatible",
                        f"asociacion_{st or 'desconocida'}")
            method = str(assoc.get("method") or "").strip()
            if not method:
                return ("unknown", "geometria_desconocida")
            if not bool(hq_ctx.get("hq_active")):
                return ("unknown", "hq_no_activo")
            # Trazabilidad real del fotograma principal (hash/tamaño).
            frame_id = str(hq_ctx.get("frame_id")
                           or getattr(candidate, "candidate_id", "")
                           or "").strip()
            if not frame_id:
                return ("unknown", "sin_frame_id_hq")
            frame_sha = str(hq_ctx.get("frame_sha256") or "").strip()
            try:
                frame_bytes = int(hq_ctx.get("frame_bytes") or 0)
            except (TypeError, ValueError):
                frame_bytes = 0
            if not frame_sha or frame_bytes <= 0:
                return ("unknown", "sin_huella_original")
            if hq_ctx.get("keyframe_seq") is None:
                return ("unknown", "sin_keyframe_trazable")
            frame_idx = hq_ctx.get("frame_idx")
            if frame_idx is None:
                frame_idx = getattr(candidate, "frame_idx", None)
            res = self._resolve_original_frame(
                getattr(candidate, "local_id", 0),
                getattr(candidate, "camera_id", ""), frame_id, frame_idx)
            if not res or not bool(res.get("ok")):
                return ("unknown", "fotograma_original_no_recuperable")
            r_sha = str(res.get("sha256") or "").strip()
            try:
                r_size = int(res.get("size") or 0)
            except (TypeError, ValueError):
                r_size = 0
            if not r_sha or r_size <= 0:
                return ("unknown", "fotograma_original_incompleto")
            if r_sha != frame_sha or r_size != frame_bytes:
                return ("incompatible", "huella_o_tamano_no_coincide")
            return ("demonstrated", "ok")
        except Exception:  # noqa: BLE001
            return ("unknown", "error")

    def _hq_temporal_state(self, candidate, hq_ctx):
        """V4.7 B02: correspondencia temporal REAL del pase HQ.

        NO se acepta un par de timestamps ni metadatos auto-declarados
        (``frame_retrievable=True`` por defecto). Se recupera el fotograma
        ORIGINAL de la fuente real (buffer/retro) y se verifica su tamaño y
        huella sha256, ademas de un dominio de reloj coherente y un instante
        dentro de la tolerancia. Sin fuente o sin fotograma recuperable =>
        ``unknown``; huella/tamano incoherentes => ``incompatible``. Ambos
        RECHAZAN la confirmacion (nunca se convierten en valido).
        """
        try:
            if not isinstance(hq_ctx, dict):
                return ("unknown", "sin_contexto")
            if str(hq_ctx.get("source_kind") or "") == "hq_history":
                return self._hq_history_temporal_state(candidate, hq_ctx)
            src_ts = hq_ctx.get("ts")
            if src_ts is None:
                src_ts = hq_ctx.get("trigger_ts")
            dst_ts = getattr(candidate, "frame_ts", None)
            if src_ts is None or dst_ts is None:
                return ("unknown", "sin_timestamps")
            try:
                src_ts = float(src_ts)
                dst_ts = float(dst_ts)
            except (TypeError, ValueError):
                return ("unknown", "timestamps_invalidos")
            try:
                open_s = float(getattr(
                    self.cfg, "hq_open_timeout_ms", 8000) or 0) / 1000.0
            except (TypeError, ValueError):
                open_s = 8.0
            tol = float(getattr(self.cfg, "hq_assist_max_age_s", 10.0)
                        or 10.0) + max(0.0, open_s)
            # V4.8 C06: el fotograma HQ es un fotograma principal RECIENTE
            # (capturado tras la peticion), no el fotograma del instante
            # exacto. Cuando el contexto trae `request_wall` (lo anade el
            # runner al pedir/refrescar la sesion), la ventana se mide desde la
            # PETICION (cubre la apertura real del main), no desde el ts del
            # fotograma de analisis: con colas de inferencia lentas (p95 ~40 s)
            # exigir |hq_ts - frame_ts| <= tol rechazaba todo HQ valido. Se
            # sigue rechazando un fotograma anterior al pase o fuera de
            # ventana, y la huella/tamano del fotograma original se verifican
            # siempre.
            try:
                req_wall = hq_ctx.get("request_wall")
                req_wall = (float(req_wall) if req_wall is not None else None)
            except (TypeError, ValueError):
                req_wall = None
            if req_wall is not None:
                if abs(dst_ts - req_wall) > tol:
                    return ("incompatible", "sin_correspondencia_en_tolerancia")
                if dst_ts < src_ts - 2.0:
                    return ("incompatible", "fotograma_hq_anterior_al_pase")
            elif abs(dst_ts - src_ts) > tol:
                return ("incompatible", "sin_correspondencia_en_tolerancia")
            # Trazabilidad del fotograma del instante original.
            frame_id = str(hq_ctx.get("frame_id") or "").strip()
            clock_domain = str(hq_ctx.get("clock_domain") or "").strip().lower()
            try:
                frame_bytes = int(hq_ctx.get("frame_bytes") or 0)
            except (TypeError, ValueError):
                frame_bytes = 0
            if not frame_id:
                return ("unknown", "sin_frame_id_origen")
            if frame_bytes <= 0:
                return ("unknown", "sin_bytes_consumidos")
            if clock_domain not in ("captura", "device", "wall", "camara"):
                return ("unknown", "reloj_desconocido")
            frame_sha = str(hq_ctx.get("frame_sha256") or "").strip()
            if not frame_sha:
                return ("unknown", "sin_huella_original")
            hq_frame_id = str(
                getattr(candidate, "candidate_id", "") or "").strip()
            if not hq_frame_id:
                return ("unknown", "sin_frame_id_hq")
            if str(getattr(candidate, "event_id", "") or "") != str(
                    hq_ctx.get("event_id") or ""):
                return ("incompatible", "evento_hq_distinto")
            # Fuente REAL de recuperacion del fotograma original.
            frame_idx = hq_ctx.get("frame_idx")
            if frame_idx is None:
                frame_idx = getattr(candidate, "frame_idx", None)
            res = self._resolve_original_frame(
                getattr(candidate, "local_id", 0),
                getattr(candidate, "camera_id", ""), frame_id, frame_idx)
            if not res or not bool(res.get("ok")):
                return ("unknown", "fotograma_original_no_recuperable")
            r_sha = str(res.get("sha256") or "").strip()
            try:
                r_size = int(res.get("size") or 0)
            except (TypeError, ValueError):
                r_size = 0
            if not r_sha or r_size <= 0:
                return ("unknown", "fotograma_original_incompleto")
            if r_sha != frame_sha or r_size != frame_bytes:
                return ("incompatible", "huella_o_tamano_no_coincide")
            r_clock = str(res.get("clock_domain") or "").strip().lower()
            if r_clock and r_clock not in ("captura", "device", "wall", "camara"):
                return ("unknown", "reloj_fuente_desconocido")
            if not bool(hq_ctx.get("frame_retrievable", True)):
                return ("unknown", "fotograma_original_no_recuperable")
            return ("demonstrated", "ok")
        except Exception:  # noqa: BLE001
            return ("unknown", "error")


    def _record_hq_sample(self, session_key: str, ts: float, roi_norm,
                          det_score: float, frame_idx: int) -> tuple:
        """Guarda la muestra de trayectoria del pase (inmutable, acotada)."""
        from motor.core.hq_history import TrackSample
        traj = getattr(self, "_hq_trajectory", None)
        if not isinstance(traj, dict):
            traj = self._hq_trajectory = collections.OrderedDict()
        key = str(session_key)
        lst = list(traj.get(key, ()))
        if roi_norm is not None:
            try:
                lst.append(TrackSample(
                    ts=float(ts),
                    bbox_norm=tuple(float(v) for v in roi_norm),
                    det_score=float(det_score or 0.0),
                    frame_idx=int(frame_idx or 0)))
            except (TypeError, ValueError):
                pass
        if len(lst) > 64:
            lst = lst[-64:]
        traj[key] = tuple(lst)
        while len(traj) > 512:
            try:
                traj.popitem(last=False)
            except KeyError:
                break
        return tuple(lst)

    def _maybe_request_hq(self, candidate, img, bbox, session_key, obs, ts,
                          hq_confirm=None) -> None:
        """V4.9: disparo HQ único — ruta HISTÓRICA (búfer del main) o legado.

        Sustituye la apertura de una sesión RTSP principal por una petición
        de VENTANA HISTÓRICA inmutable (`PassRequest`) al servicio compartido
        del runner. Si `on_hq_history_request` no está cableado, cae a la ruta
        legada `on_sin_identidad` (compatibilidad de pruebas/despliegue).
        Los candidatos `hq`/`hq_confirm` nunca vuelven a pedir HQ (sin bucles).
        """
        if self.on_sin_identidad is None and self.on_hq_history_request is None:
            return
        src = str(getattr(candidate, "source", "") or "")
        if hq_confirm is not None or src in ("hq", "hq_confirm"):
            return
        # V4.6 A13/F04: el contrato de ROI es NORMALIZADO 0..1.
        ref_size = (list(img.shape[1::-1])
                    if getattr(img, "shape", None) is not None
                    and len(img.shape) >= 2 else None)
        roi_norm = self._roi_normalizada(bbox, img)
        try:
            nbytes = int(getattr(img, "nbytes", 0) or 0)
        except (TypeError, ValueError):
            nbytes = 0
        if nbytes <= 0 and ref_size is not None:
            try:
                nbytes = int(ref_size[0]) * int(ref_size[1]) * 3
            except (TypeError, ValueError):
                nbytes = 0
        # V4.7 B02: la trazabilidad NO se auto-declara. Se recupera el
        # fotograma ORIGINAL de la fuente real (buffer/retro).
        hq_fid = str(getattr(candidate, "candidate_id", "")
                     or f"{candidate.event_id}:{candidate.frame_idx}")
        hq_fidx = int(getattr(candidate, "frame_idx", 0) or 0)
        src_res = self._resolve_original_frame(
            getattr(candidate, "local_id", 0),
            getattr(candidate, "camera_id", ""), hq_fid, hq_fidx)
        if src_res and src_res.get("ok"):
            src_sha = str(src_res.get("sha256") or "")
            try:
                src_size = int(src_res.get("size") or 0)
            except (TypeError, ValueError):
                src_size = 0
            src_clock = str(src_res.get("clock_domain") or "captura")
            src_ok = bool(src_sha and src_size > 0)
        else:
            src_sha, src_size, src_clock, src_ok = "", 0, "", False

        cam_id = str(getattr(candidate, "camera_id", "") or "")
        event_id = str(getattr(candidate, "event_id", "") or "")
        local_id = int(getattr(candidate, "local_id", 0) or 0)
        skey = str(session_key or "")
        det_score = float(getattr(obs, "det_score", 0.0) or 0.0)
        samples = self._record_hq_sample(skey, ts, roi_norm, det_score,
                                         hq_fidx)

        if callable(self.on_hq_history_request):
            # V4.9: ruta histórica — petición INMUTABLE por pase.
            from motor.core.hq_history import PassRequest
            track_id = skey.rsplit(":", 1)[-1] if skey else ""
            last_ts = float(ts)
            first_ts = float(samples[0].ts) if samples else last_ts
            if samples and (last_ts - first_ts) > 60.0:
                first_ts = last_ts
            request_id = f"{local_id}:{cam_id}:{event_id}:{skey}"
            try:
                pass_req = PassRequest(
                    request_id=request_id, local_id=local_id,
                    camera_id=cam_id, event_id=event_id, session_key=skey,
                    track_id=track_id, first_ts=first_ts, last_ts=last_ts,
                    frame_idx=hq_fidx, frame_sha256=src_sha,
                    frame_bytes=int(src_size),
                    ref_size=(tuple(int(v) for v in ref_size)
                              if ref_size else None),
                    roi_norm=(tuple(roi_norm)
                              if roi_norm is not None else None),
                    samples=samples, source="analysis",
                    request_wall=time.time())
            except Exception:  # noqa: BLE001
                pass_req = None
            if pass_req is not None:
                try:
                    admitted = self.on_hq_history_request(pass_req)
                except Exception:  # noqa: BLE001
                    admitted = None
                status = None
                if isinstance(admitted, dict):
                    status = str(admitted.get("status") or "")
                    if admitted.get("admitted") is False:
                        status = status or "rejected"
                elif admitted is not None:
                    status = str(admitted)
                self.hq_history_requests = int(
                    getattr(self, "hq_history_requests", 0)) + 1
                acc = status in ("queued", "extended", "deduplicated",
                                 "started", "active")
                if acc:
                    self.hq_history_admitted = int(
                        getattr(self, "hq_history_admitted", 0)) + 1
                else:
                    self.hq_history_rejected = int(
                        getattr(self, "hq_history_rejected", 0)) + 1
                    reasons = getattr(self, "hq_history_reject_reasons", None)
                    if reasons is None:
                        reasons = self.hq_history_reject_reasons = {}
                    rk = status or "sin_respuesta"
                    reasons[rk] = int(reasons.get(rk, 0)) + 1
                self._hq_note_request(skey, obs, status if acc else "rejected")
                if acc:
                    self._hq_pending_session_set(skey)
                return

        if self.on_sin_identidad is None:
            return
        ctx_hq = {
            "camera_id": cam_id,
            "event_id": event_id,
            "session_key": skey,
            "frame_idx": hq_fidx,
            "ts": float(ts),
            "bbox": (list(bbox) if bbox is not None else None),
            "roi_norm": list(roi_norm) if roi_norm is not None else None,
            "ref_size": ref_size,
            "frame_id": hq_fid,
            "frame_sha256": src_sha,
            "frame_bytes": int(src_size),
            "frame_retrievable": bool(src_ok),
            "clock_domain": src_clock,
        }
        admitted = None
        try:
            admitted = self.on_sin_identidad(
                cam_id, roi_norm, context=ctx_hq)
        except TypeError:
            admitted = self.on_sin_identidad(cam_id, roi_norm)
        # V4.4 U03.03: solo una petición ADMITIDA habilita el diferimiento
        # del nacimiento (plazo monotónico acotado).
        self._hq_note_request(skey, obs, admitted)

    def _handle(self, candidate, img, face, idx: int,
                hq_confirm: dict | None = None) -> None:
        # AC10/AC14: estado de confirmación HQ para el recibo correlacionado.
        hq_status_local = ""
        hq_hist_req_id = ""
        # A3: "embed" cubre la preparación de la observación (embedding ya
        # calculado por el detector + calidad/nitidez/pose de la cara).
        t_embed = self._prof_t0()
        embedding = getattr(face, "embedding", None)
        if embedding is None:
            return
        self.faces += 1
        from motor.core.quality import (face_gradient_energy, face_sharpness,
                                        face_sharpness_norm, pose_label_from)

        bbox = getattr(face, "bbox", (0, 0, 0, 0))
        side = max(abs(bbox[2] - bbox[0]), abs(bbox[3] - bbox[1]))
        try:
            sharpness = float(face_sharpness(img, face))
        except Exception:  # noqa: BLE001 — la nitidez nunca debe romper el flujo
            sharpness = 0.0
        sharpness_norm = None
        if bool(getattr(self.cfg, "identity_sharpness_normalize", True)):
            try:
                sharpness_norm = float(face_sharpness_norm(img, face))
            except Exception:  # noqa: BLE001 — degradar a la nitidez nativa
                sharpness_norm = None
        # Energía de gradiente (2026-12-11): el Laplaciano en bruto se infla con
        # los bloques de compresión y no distingue una cara agachada y borrosa
        # de una enfocada. Solo se calcula si la puerta de nacimiento la va a
        # mirar (`birth_min_quality_grad > 0`): < 2 ms por cara.
        gradient = None
        if float(getattr(self.cfg, "birth_min_quality_grad", 0.0) or 0.0) > 0.0:
            try:
                gradient = float(face_gradient_energy(img, face))
            except Exception:  # noqa: BLE001 — la calidad nunca rompe el flujo
                gradient = None

        # B1 (2026-12-04): la pose SÍ se propaga. Antes Observation.pose=None y
        # el store guardaba [None]: una cara de perfil entraba como si fuera
        # frontal y contaminaba la galería (las 5 coladas revisadas eran
        # perfiles; varias eran el ÚNICO encoding de su persona).
        yaw = pitch = 0.0
        raw_pose = getattr(face, "pose", None)
        if raw_pose is not None:
            try:
                yaw, pitch = float(raw_pose[0]), float(raw_pose[1])
            except (TypeError, ValueError, IndexError):
                yaw = pitch = 0.0
        try:
            pose_label = pose_label_from(
                yaw, pitch,
                yaw_frontal=self.cfg.yaw_frontal, yaw_45=self.cfg.yaw_45,
                yaw_90=self.cfg.yaw_90, pitch_frontal=self.cfg.pitch_frontal)
        except Exception:  # noqa: BLE001
            pose_label = None
        # F4.2.2: simetría de perfil. SOLO afecta a la consulta (nunca crea ni
        # escribe en la galería). `shadow` registra; `aux` mezcla la variante
        # simétrica con bajo peso para comparar perfiles. Default `off`.
        if str(getattr(self.cfg, "symmetry", "off")).lower() in ("shadow", "aux") \
                and pose_label in ("pi", "pd", "m45i", "m45d"):
            try:
                from motor.core import symmetry as _sym
                _crop = self.crop(img, face)
                # V4.12: reflejar la mitad VISIBLE según el lado del perfil.
                _lado_vis = _sym.side_for_pose(pose_label)
                _sym_img = (_sym.symmetry_crop(_crop, side=_lado_vis)
                            if _crop is not None else None)
                if _sym_img is not None:
                    _faces = self._analyze_generic(
                        _sym_img,
                        int(getattr(self.cfg, "crop_det_size", 640)), 0.3)
                    if _faces:
                        _se = max(_faces, key=lambda f: f.det_score).embedding
                        _n = float(np.linalg.norm(_se))
                        _raw = np.asarray(embedding, dtype=np.float32)
                        _rn = float(np.linalg.norm(_raw))
                        if _n > 1e-9 and _rn > 1e-9:
                            _se = _se / _n
                            _raw = _raw / _rn
                            if str(getattr(self.cfg, "symmetry")) == "aux":
                                _mixed = 0.75 * _raw + 0.25 * _se
                                _mn = float(np.linalg.norm(_mixed))
                                if _mn > 1e-9:
                                    embedding = _mixed / _mn
                            self.symmetry_used += 1
            except Exception:  # noqa: BLE001 — la simetría nunca rompe el flujo
                pass
        self._prof_t1("embed", t_embed)

        ts = float(candidate.frame_ts or self.clock())
        # El bbox es del frame analizado (substream). Los umbrales de identidad
        # se calibraron en px del stream principal: se escala el lado y se
        # conserva el lado real del recorte para el faceness.
        side_stream = float(side)
        side_native = side_stream
        _scale_fn = getattr(self, "native_scale_for", None)
        if callable(_scale_fn):
            try:
                _sc = float(_scale_fn(str(candidate.camera_id)) or 1.0)
                if 0.0 < _sc and _sc != 1.0:
                    side_native = side_stream * _sc
            except Exception:  # noqa: BLE001 — escala best-effort
                side_native = side_stream
        obs = Observation(
            embedding=embedding,
            sharpness=sharpness,
            det_score=float(getattr(face, "det_score", 1.0) or 0.0),
            face_side=side_native,
            face_side_stream=side_stream,
            pose=pose_label,
            yaw=yaw,
            pitch=pitch,
            ts=ts,
            key=f"{candidate.event_id}:{candidate.frame_idx}:{idx}",
            camera_id=str(candidate.camera_id),
            sharpness_norm=sharpness_norm,
            gradient=gradient,
            emb_norm=_emb_norm(face),
            bbox=list(bbox or []),
            frame_w=_frame_size(img)[0],
            frame_h=_frame_size(img)[1],
            event_id=str(getattr(candidate, "event_id", "") or ""),
            generation=str(getattr(self, "generation", "") or ""),
            from_hq=(str(getattr(candidate, "source", "") or "")
                     in ("hq", "hq_confirm")),
        )
        camera_id = str(candidate.camera_id)
        frame_idx = int(candidate.frame_idx)
        session_key = None
        person = None
        decision = None
        # V4.5 F03/D02: clave de idempotencia HQ cuya confirmacion durable se
        # cierra al aplicar la decision con el escritor.
        hq_idem_key = None
        profile_only = False
        # V4/S13: F10 ya NO se evalúa en la primera inferencia (B). El
        # diagnóstico y las variantes conservadoras se ejecutan exclusivamente
        # en el camino opcional (C, `image_enhance`), después de publicar la
        # evidencia original y priorizando otro original mejor de la pista.
        ae_meta = None
        ae_image = None

        # Pool de pendientes global por local (2026-12-10): si está activo, la
        # observación transporta torso/silueta ANTES de decidir. Así una
        # captura pendiente de otra cámara puede corroborar que es la misma
        # persona (evidencia combinada). El torso ya se calculaba siempre más
        # abajo para la admisión: aquí solo se adelanta, sin coste extra.
        torso_desc = None
        if bool(getattr(self.cfg, "pending_pool_cross_camera", True)) and \
                bool(getattr(self.cfg, "stream_torso_enabled", True)):
            torso_desc = StreamCascade.query_torso(img, face, self.cfg)
            sil_desc = None
            try:
                from motor.core.zones import silhouette_descriptor
                sil_desc = silhouette_descriptor(face)
                sil_desc = sil_desc if getattr(sil_desc, "size", 0) else None
            except Exception:  # noqa: BLE001
                sil_desc = None
            obs = dataclasses.replace(
                obs, torso=torso_desc, sil=sil_desc)

        # V4.3/T03.5: lo que NO muta estado se calcula fuera del candado:
        # * la puntuación de foto (calidad de imagen, pura),
        # * el coseno contra la galería (instantánea inmutable de FaceStore,
        #   versionada por mtime/tamaño; si cambia, decide recalcula dentro).
        hq_on = bool(getattr(self.cfg, "stream_hq_enabled", True))
        best_on = bool(self._f9_enabled())
        photo_ps = None
        if best_on:
            try:
                photo_ps, _pf, _pside = self._photo_score_for_face(
                    img, face, bbox, obs,
                    global_quality=float(
                        getattr(candidate, "quality", 0.0) or 0.0))
            except Exception:  # noqa: BLE001
                photo_ps = None
        try:
            prescore = getattr(self.identity, "prescore", None)
            if callable(prescore):
                prescore(obs, camera_id)
        except Exception:  # noqa: BLE001 — el precálculo nunca rompe la decisión
            pass

        # A3 (2026-12-04): 3 hilos comparten este worker y el servicio de
        # identidad (sesiones/tracks) sin protección. Con dos frames de la
        # misma persona en paralelo se creaban DOS provisionales. La sección
        # crítica cubre pista -> decisión -> publicación -> admisión; el
        # decode/embedding/encode del crop queda FUERA del candado.
        # La decisión de una cara ya capturada nunca se descarta por esperar
        # al candado: se espera (backpressure) en lugar de perderla.
        post_lock_hq: list = []
        self._decision_lock.acquire()
        t_hold = time.monotonic()
        try:
            t0 = time.time()
            source_c = str(getattr(candidate, "source", "") or "")
            track_bbox = bbox
            track_idx = getattr(candidate, "track_frame_idx", None)
            track_frame_idx = (int(track_idx) if track_idx is not None
                               else frame_idx)
            if source_c == "retro":
                # V4/S09: la imagen HQ nativa y el substream tienen tamaños
                # distintos; se mapea la bbox a la geometría de referencia
                # para asociar la MISMA pista/evidencia del evento original.
                try:
                    rs = tuple(getattr(candidate, "ref_size", ()) or ())
                    shp = getattr(img, "shape", None)
                    if len(rs) >= 2 and shp is not None and len(shp) >= 2:
                        sx = float(rs[0]) / max(1.0, float(shp[1]))
                        sy = float(rs[1]) / max(1.0, float(shp[0]))
                        track_bbox = (float(bbox[0]) * sx, float(bbox[1]) * sy,
                                      float(bbox[2]) * sx, float(bbox[3]) * sy)
                except Exception:  # noqa: BLE001
                    track_bbox = bbox
            if (isinstance(hq_confirm, dict)
                    and bool(getattr(self.cfg, "hq_assist_require_same_track",
                                     True))
                    and hq_confirm.get("session_key")):
                session_key = str(hq_confirm.get("session_key"))
                tid = session_key.rsplit(":", 1)[-1]
            else:
                tid = self._track_for(camera_id, track_bbox, track_frame_idx, ts)
                session_key = f"{int(candidate.local_id)}:{camera_id}:{tid}"
            # V3/F11B (C5): el material de rescate no depende de HQ (es barato
            # y debe existir antes de la decisión). V4/S07: HQ y mejor foto
            # pasan al camino opcional (C) con imagen propia en el mensaje.
            self._remember_rescue_material(
                session_key, img, face, bbox,
                event_id=str(getattr(candidate, "event_id", "") or ""))
            # V4.8 C01: disparo HQ unico para TODA cara procesable (MATCH,
            # PROVISIONAL, REINFORCE y tambien descartes/diferidos), con
            # contexto de pase y trazabilidad real. Los candidatos HQ ya no
            # vuelven a pedir HQ (sin bucles ni peticiones duplicadas).
            # La petición HQ (y la escritura de su ledger con fsync) se
            # ejecuta al soltar el candado de decisión: no debe retenerlo.
            post_lock_hq.append(
                (candidate, img, bbox, session_key, obs, ts, hq_confirm))
            if hq_on:
                try:
                    geo = tuple(float(v) for v in (bbox or ()))
                except (TypeError, ValueError):
                    geo = ()
                self._submit_optional(
                    "media_optional",
                    {"hq": hq_on, "best": False, "img": img, "face": face,
                     "bbox": bbox, "obs": obs, "session_key": session_key},
                    priority=PRIORIDADES_OPCIONAL["media_optional"],
                    mandatory=False,
                    event_id=str(getattr(candidate, "event_id", "") or ""),
                    camera_id=camera_id,
                    local_id=int(getattr(candidate, "local_id", 0) or 0),
                    frame_idx=frame_idx, ts=ts, geometry=geo,
                    size_bytes=int(getattr(img, "nbytes", 0) or 0))
                
            t_decide = self._prof_t0()
            if (isinstance(hq_confirm, dict)
                    and str(hq_confirm.get("source_kind") or "")
                    == "hq_history"):
                hq_hist_req_id = str(hq_confirm.get("request_id") or "")
                # V4.10 (AC11): si la sesión original ya no existe (captura por
                # presencia sin cara previa, o sesión cerrada tras vencer el
                # plazo), el hallazgo histórico se procesa como observación
                # normal (match/nacimiento con sus guardas) en vez de
                # rechazarse por `no_session`.
                try:
                    _sk = str(hq_confirm.get("session_key") or "")
                    _sessions = getattr(self.identity, "_sessions", None)
                    if isinstance(_sessions, dict) and not _sessions.get(_sk):
                        hq_confirm = None
                        self._diag_bump("hq_hist_fallback")
                except Exception:  # noqa: BLE001
                    pass
            _pending_hq_recovery = False
            if (isinstance(hq_confirm, dict)
                    and str(hq_confirm.get("source_kind") or "") == "hq_history"):
                try:
                    _sk_hq = str(hq_confirm.get("session_key") or session_key)
                    _sess_hq = getattr(self.identity, "_sessions", {}).get(_sk_hq, [])
                    _pending_hq_recovery = not any(
                        getattr(s, "person", None) is not None for s in _sess_hq)
                except Exception:  # noqa: BLE001
                    _pending_hq_recovery = False
            if _pending_hq_recovery:
                # Ruta de recuperación (no de refuerzo): una pista sin persona
                # no puede usar confirm_with_hq. Se exige la MISMA validación
                # temporal/procedencia del original que la ruta HQ histórica.
                _t_state, _t_reason = self._hq_temporal_state(
                    candidate, hq_confirm)
                if _t_state != "demonstrated":
                    self.hq_assist_temporal_rejected = int(
                        getattr(self, "hq_assist_temporal_rejected", 0)) + 1
                    reasons = getattr(self, "hq_temporal_reasons", None)
                    if reasons is None:
                        reasons = self.hq_temporal_reasons = {}
                    rk = f"{_t_state}:{_t_reason}"
                    reasons[rk] = int(reasons.get(rk, 0)) + 1
                    return
                try:
                    _rid_rec = str(hq_confirm.get("request_id") or "")
                    _miembro_rec = str(
                        hq_confirm.get("recovery_member_id")
                        or hq_confirm.get("sha256") or "")
                    _rec_idem = (
                        f"{getattr(candidate, 'event_id', '')}:{session_key}:"
                        f"recover:{_rid_rec}" + (f":{_miembro_rec}" if _miembro_rec else ""))
                    # La deduplicación de recuperación usa la identidad ESTABLE
                    # del original (hash), no el índice sintético del búfer.
                    _orig_rec = str(
                        hq_confirm.get("sha256")
                        or hq_confirm.get("frame_sha256")
                        or _miembro_rec
                        or getattr(obs, "key", "") or "")
                    _obs_rec = dataclasses.replace(
                        obs, original_id=_orig_rec) if _orig_rec else obs
                    rec = self.identity.recover_with_originals(
                        [_obs_rec], session_key=session_key,
                        local_id=int(candidate.local_id), camera_id=camera_id,
                        idempotency_key=_rec_idem,
                        meta={"temporal": _t_state,
                              "recovery_original": _orig_rec})
                except Exception:  # noqa: BLE001
                    rec = {"status": "rejected", "decision": None}
                if str(rec.get("status") or "") != "confirmed" or rec.get("decision") is None:
                    self.hq_assist_rejected = int(
                        getattr(self, "hq_assist_rejected", 0)) + 1
                    if str(rec.get("status") or "") == "pending":
                        self.hq_assist_deferred = int(
                            getattr(self, "hq_assist_deferred", 0)) + 1
                    return
                decision = rec.get("decision")
                person = getattr(decision, "person", None)
                hq_status_local = "confirmed"
                hq_idem_key = _rec_idem
            elif isinstance(hq_confirm, dict):
                # V4.6 F03/A04: confirmación HQ DIRECTA (sin modo sombra).
                # Solo confirma o refuerza una sesión existente con persona;
                # idempotente; nunca nace por HQ; la decisión se aplica con el
                # escritor único y solo entonces se cuenta confirmada.
                # V4.9: hq_assist_requests es SOLO un intento REAL de
                # identidad (justo antes de confirm_with_hq). Un rechazo de
                # guarda previa (oferta/temporal/selección) se cuenta en su
                # contador específico y NO como request.
                if not self._hq_assist_allowed(hq_confirm):
                    # RF_HQ_ASSIST_REQUIRE_HQ_OFFER: sin oferta HQ activa no se
                    # confirma (ni se muta identidad).
                    self.hq_assist_not_allowed = int(
                        getattr(self, "hq_assist_not_allowed", 0)) + 1
                    return
                # V4.10 (AC09): para el HQ HISTÓRICO la clave idempotente NO
                # puede depender de `frame_idx` (en hq_confirm es un
                # 2_000_000+secuencia LOCAL del proceso -> cambia tras
                # reinicio -> doble publicación). Se usa una clave ESTABLE
                # derivada del pase (evento+sesión+request_id, que a su vez es
                # local:cam:evento:sesion). La ruta live conserva su clave.
                if (str(hq_confirm.get("source_kind") or "") == "hq_history"):
                    _rid = str(hq_confirm.get("request_id") or "").strip()
                    if not _rid:
                        _rid = f"{candidate.local_id}:{candidate.camera_id}:" \
                               f"{getattr(candidate, 'event_id', '')}:" \
                               f"{session_key}"
                    _member = str(hq_confirm.get("recovery_member_id") or "")
                    idem = (f"{getattr(candidate, 'event_id', '')}:"
                            f"{session_key}:hqhist:{_rid}"
                            + (f":{_member}" if _member else ""))
                else:
                    idem = (f"{getattr(candidate, 'event_id', '')}:"
                            f"{frame_idx}:{session_key}")
                hq_idem_key = idem
                # V4.6 F04/A05: correspondencia temporal REAL (demostrable por
                # trazabilidad del fotograma original). `unknown` RECHAZA: no
                # puede convertirse en valido en ningun consumidor.
                temporal_state, temporal_reason = self._hq_temporal_state(
                    candidate, hq_confirm)
                tc = getattr(self, "_hq_temporal_counts", None)
                if tc is None:
                    tc = self._hq_temporal_counts = {}
                tc[temporal_state] = int(tc.get(temporal_state, 0)) + 1
                if temporal_state != "demonstrated":
                    # Rechazo previo al intento de identidad: contador
                    # específico (no es un request real).
                    self.hq_assist_temporal_rejected = int(
                        getattr(self, "hq_assist_temporal_rejected", 0)) + 1
                    reasons = getattr(self, "hq_temporal_reasons", None)
                    if reasons is None:
                        reasons = self.hq_temporal_reasons = {}
                    rk = f"{temporal_state}:{temporal_reason}"
                    reasons[rk] = int(reasons.get(rk, 0)) + 1
                    hq_idem_key = None
                    return
                # V4.6 F05/A06: la ruta PRODUCTIVA aporta TODOS los metadatos
                # de procedencia (no depende de que los tests los inyecten).
                try:
                    ev_ts = float(hq_confirm.get("ts"))
                except (TypeError, ValueError):
                    ev_ts = None
                meta_hq = {
                    "temporal": temporal_state,
                    "temporal_reason": temporal_reason,
                    "track_key": str(session_key),
                    "event_ts": ev_ts,
                    "session_closed": False,
                    "require_complete": True,
                    "generation": str(getattr(self, "generation", "") or ""),
                    "event_id": str(getattr(candidate, "event_id", "") or ""),
                }
                # V4.9: procedencia HQ histórica (si aplica) en la evidencia.
                try:
                    if str(hq_confirm.get("source_kind") or "") == "hq_history":
                        meta_hq.update({
                            "hq_source_kind": "hq_history",
                            "request_id": hq_confirm.get("request_id"),
                            "window_start": hq_confirm.get("window_start"),
                            "window_end": hq_confirm.get("window_end"),
                            "capture_ts": hq_confirm.get("capture_ts"),
                            "keyframe_seq": hq_confirm.get("keyframe_seq"),
                            "packet_seq": hq_confirm.get("packet_seq"),
                            "codec": hq_confirm.get("codec"),
                            "association": hq_confirm.get("association"),
                            "clock_uncertainty_s": hq_confirm.get(
                                "clock_uncertainty_s"),
                        })
                except Exception:  # noqa: BLE001
                    pass
                self.hq_assist_requests = int(
                    getattr(self, "hq_assist_requests", 0)) + 1
                res = self.identity.confirm_with_hq(
                    obs, session_key=session_key,
                    event_id=str(getattr(candidate, "event_id", "") or ""),
                    local_id=int(candidate.local_id), camera_id=camera_id,
                    meta=meta_hq, idempotency_key=idem)
                status_hq = str(res.get("status") or "rejected")
                hq_status_local = status_hq
                if status_hq == "confirmed":
                    # V4.5 F02.02: la espera de identidad queda RESUELTA.
                    self._hq_resolve_pending(session_key, "resolved")
                if status_hq == "duplicate":
                    # Ya aplicada en el ledger durable: no se republica.
                    self.hq_assist_duplicates = int(
                        getattr(self, "hq_assist_duplicates", 0)) + 1
                    hq_idem_key = None
                    return
                if status_hq != "confirmed":
                    self.hq_assist_rejected = int(
                        getattr(self, "hq_assist_rejected", 0)) + 1
                    hq_idem_key = None
                    _hq_first = str(getattr(
                        self.cfg, "hq_first_mode", "off") or "off").lower()
                    if _hq_first != "active":
                        if _hq_first == "shadow":
                            self.hq_first_shadow = int(
                                getattr(self, "hq_first_shadow", 0)) + 1
                        return
                    # H2 active: la cara HQ (principal, nativa) decide como una
                    # observación normal: puede crear persona o hacer match,
                    # no solo confirmar a quien ya asignó el substream.
                    self.hq_first_active = int(
                        getattr(self, "hq_first_active", 0)) + 1
                    try:
                        _defer_b = self._hq_birth_defer_active(
                            session_key, obs)
                        decision = self.identity.decide(
                            obs, local_id=int(candidate.local_id),
                            camera_id=camera_id, session_key=session_key,
                            defer_birth=_defer_b)
                    except TypeError:
                        decision = self.identity.decide(
                            obs, local_id=int(candidate.local_id),
                            camera_id=camera_id, session_key=session_key)
                    if str(getattr(decision, "reason", "")) == "hq_birth_wait":
                        self.birth_deferred_hq = int(
                            getattr(self, "birth_deferred_hq", 0)) + 1
                    person = getattr(decision, "person", None)
                else:
                    dec = res.get("decision")
                    if dec is None:
                        # V4.7 B05: sesión ya confirmada/durable sin mejora de
                        # representante; NO se publica de nuevo y se RESUELVE la
                        # clave de forma durable (no queda pending para siempre).
                        self.hq_assist_no_change = int(
                            getattr(self, "hq_assist_no_change", 0)) + 1
                        try:
                            rel = getattr(self.identity,
                                          "release_hq_confirmation", None)
                            if callable(rel):
                                rel(str(idem), applied=True,
                                    reason="no_change")
                        except Exception:  # noqa: BLE001
                            pass
                        hq_idem_key = None
                        return
                    decision = dec
                    person = getattr(dec, "person", None)
            else:
                # V4.4 U03.03/U03.04: el diferimiento de nacimiento se decide
                # ANTES de crear el código (dentro de identity.decide, sin
                # mutar la sesión). Ya no se reemplaza una decisión PROVISIONAL
                # por DEFER después de haber asignado código y auditado.
                defer_birth = self._hq_birth_defer_active(session_key, obs)
                if defer_birth:
                    decision = self.identity.decide(
                        obs, local_id=int(candidate.local_id),
                        camera_id=camera_id, session_key=session_key,
                        defer_birth=True)
                else:
                    # Compatibilidad con dobles de prueba/identity sin el kwarg.
                    decision = self.identity.decide(
                        obs, local_id=int(candidate.local_id),
                        camera_id=camera_id, session_key=session_key)
                if str(getattr(decision, "reason", "")) == "hq_birth_wait":
                    self.birth_deferred_hq = int(
                        getattr(self, "birth_deferred_hq", 0)) + 1
            self._prof_t1("decide", t_decide)
            self.lock_wait_s += time.time() - t0

            # C3 (2026-12-04): perfil/oblicua -> escalera (torso/atributos/
            # VLM/OpenAI). El pase NUNCA se descarta por ser perfil.
            if torso_desc is None and bool(getattr(
                    self.cfg, "stream_torso_enabled", True)):
                torso_desc = StreamCascade.query_torso(img, face, self.cfg)
            if (decision.action == PROVISIONAL and not decision.profile_only
                    and self.cascade is not None):
                decision = self._birth_cascade(
                    decision, obs, img, face, bbox, camera_id, session_key,
                    torso_desc, pose_label)
            if (decision.action == DEFER
                    and decision.reason == "profile_cascade"
                    and self.cascade is not None):
                resolved = self._resolve_profile(
                    obs, decision, face, img, bbox, torso_desc)
                if resolved is not None:
                    person = resolved
                    profile_only = True
                    # El pase queda PUBLICADO como match (la escalera confirmó);
                    # el vertido `defer` en el sink lo dejaría sin evidencia.
                    decision = dataclasses.replace(
                        decision, action=MATCH, reason="match_profile",
                        person=resolved)
                else:
                    self.deferred += 1
                    self._stash_media(session_key, obs.key, img, face, bbox)
                    self._enqueue_sin_rostro_publish(
                        candidate, img, face, bbox, decision, session_key, obs,
                        ae_meta=ae_meta, ae_image=ae_image,
                        photo_score=photo_ps)
                    return
            elif decision.action == DISCARD:
                self.discarded += 1
                self._enqueue_sin_rostro_publish(
                    candidate, img, face, bbox, decision, session_key, obs,
                    ae_meta=ae_meta, ae_image=ae_image,
                    photo_score=photo_ps)
                return
            elif decision.action == DEFER:
                self.deferred += 1
                self._stash_media(session_key, obs.key, img, face, bbox)
                self._enqueue_sin_rostro_publish(
                    candidate, img, face, bbox, decision, session_key, obs,
                    ae_meta=ae_meta, ae_image=ae_image,
                    photo_score=photo_ps)
                return

            # El filtro de objetos confirmados se evalúa en `_apply_decision`
            # (una sola vez) para cubrir también la publicación tardía.
            person = person or decision.person
            if not person:
                return

            # Pista corporal que contiene esta cara (asociación conservadora).
            face_bbox = None
            body_track_key = None
            body_bbox = None
            shape = getattr(img, "shape", None)
            if shape is not None and bbox is not None:
                try:
                    sh, sw = shape[0], shape[1]
                    if sw and sh:
                        face_bbox = [float(bbox[0]) / sw, float(bbox[1]) / sh,
                                     float(bbox[2]) / sw, float(bbox[3]) / sh]
                        body_track_key, body_bbox = _associate_body_track(
                            bbox, shape, getattr(candidate, "body_tracks", ()))
                except (IndexError, TypeError, ValueError):
                    face_bbox = None

            # Publicar la evidencia (un único camino para match y provisional).
            t_encode = self._prof_t0()
            display_img = (ae_image if ae_image is not None
                           else self._display_crop(img, face, bbox))
            crop = self._encode_bytes(display_img)
            frame_ev = evidence_jpeg(img, self.cfg)
            self._prof_t1("encode", t_encode)
            if best_on:
                try:
                    geo_b = tuple(float(v) for v in (bbox or ()))
                except (TypeError, ValueError):
                    geo_b = ()
                self._submit_optional(
                    "media_optional",
                    {"hq": False, "best": True, "img": None, "face": face,
                     "bbox": bbox, "obs": obs, "session_key": session_key,
                     "crop_payload": crop, "frame_bytes": frame_ev,
                     "global_quality": float(
                         getattr(candidate, "quality", 0.0) or 0.0),
                     "photo_score": photo_ps},
                    priority=PRIORIDADES_OPCIONAL["media_optional"],
                    mandatory=False,
                    event_id=str(getattr(candidate, "event_id", "") or ""),
                    camera_id=camera_id,
                    local_id=int(getattr(candidate, "local_id", 0) or 0),
                    frame_idx=frame_idx, ts=ts, geometry=geo_b,
                    size_bytes=len(crop or b"") + len(frame_ev or b""))
            if hq_hist_req_id:
                self._diag_bump("hq_hist_pub_ctx")
                if person:
                    self._diag_bump("hq_hist_pub_person")
                else:
                    self._diag_bump("hq_hist_pub_no_person")
            _ctx_corr = self._contextual_corroboration(
                obs, decision, person, ts, camera_id)
            if _ctx_corr is not None:
                try:
                    self._diag_bump("contextual_checks")
                except Exception:  # noqa: BLE001
                    pass
            pub_ctx = {
                "contextual_corroboration": _ctx_corr,
                "hq_idem_key": hq_idem_key,
                "hq_request_id": (str(hq_confirm.get("request_id") or "")
                                  if isinstance(hq_confirm, dict)
                                  else hq_hist_req_id),
                "hq_source_kind": (
                    "hq_history" if hq_hist_req_id else
                    (str(hq_confirm.get("source_kind") or "")
                     if isinstance(hq_confirm, dict) else "")),
                "hq_confirmed": bool(
                    hq_status_local == "confirmed"
                    or (hq_hist_req_id and person)),
                "hq_confirmation_path": (
                    "hq_confirm" if hq_status_local == "confirmed" else
                    ("historical_fallback_normal"
                     if (hq_hist_req_id and person) else "")),
                "crop": crop, "frame": frame_ev, "event_id": candidate.event_id,
                "camera_id": candidate.camera_id, "local_id": candidate.local_id,
                "ts": ts, "bbox": bbox, "frame_idx": frame_idx,
                "side": side, "pose": pose_label, "yaw": yaw, "pitch": pitch,
                "profile_only": profile_only, "session_key": session_key,
                "embedding": embedding, "sharpness": sharpness, "face": face,
                "torso": torso_desc,
                "frame_shape": getattr(img, "shape", None),
                "face_bbox": face_bbox,
                "body_track_key": body_track_key,
                "body_bbox": body_bbox,
                "capture_ts": ts,
                "source": source_c,
                "source_ref": str(getattr(candidate, "source_ref", "") or ""),
                "p_fiable": _p_fiable_valor(obs, self.cfg),
                "enhancement": ae_meta,
                "photo_score": (float(photo_ps.score)
                                if photo_ps is not None else None),
                "evidence_version": 1,
                # V4/S04/S09: el diferido y la recuperación retrospectiva
                # publican como tardíos (conservan su ts histórico, evitan la
                # guarda de orden y son idempotentes por clave de sesión).
                # V4.10: la evidencia recuperada de un pase HQ histórico es
                # tardía por definición (ts anterior al último publicado): debe
                # saltar la guarda de orden para poder publicarse y verificarse.
                "late": (self._is_deferred_mode() or source_c == "retro"
                         or bool(hq_hist_req_id)),
            }
            try:
                pub_ctx.update(_evidence_provenance_fields(
                    pub_ctx, decision=decision,
                    img_shape=getattr(img, "shape", None),
                    processed_shape=getattr(display_img, "shape", None),
                    sharpness=sharpness, treatment=ae_meta,
                    photo_score=pub_ctx.get("photo_score")))
            except Exception:  # noqa: BLE001 — metadatos nunca rompen la publicacion
                pass
            # V4/S07: la publicación inmediata (admisión + escritura del sink)
            # es obligatoria pero puede ser lenta: se ejecuta en el camino
            # opcional (C) con escritor único, sin retener la primera
            # oportunidad de otros eventos.
            self._submit_optional(
                "late_publish",
                {"decision": decision, "ctx": pub_ctx, "rep": None,
                 "late": False},
                priority=PRIORIDADES_OPCIONAL["late_publish"],
                mandatory=True,
                event_id=str(getattr(candidate, "event_id", "") or ""),
                camera_id=str(getattr(candidate, "camera_id", "") or ""),
                local_id=int(getattr(candidate, "local_id", 0) or 0),
                frame_idx=frame_idx, ts=ts,
                geometry=tuple(float(v) for v in (bbox or ())),
                size_bytes=len(crop or b"") + len(frame_ev or b""))
        finally:
            self._decision_lock.release()
            try:
                _hold = (time.monotonic() - t_hold) * 1000.0
                hist = self._decision_hold_ms
                hist.append(_hold)
                if len(hist) > 512:
                    del hist[:len(hist) - 512]
            except Exception:  # noqa: BLE001
                pass
            for _hq_args in post_lock_hq:
                try:
                    self._maybe_request_hq(*_hq_args)
                except Exception:  # noqa: BLE001 — el HQ nunca rompe la captura
                    pass

        # Sesiones caducadas: publicar lo resuelto (nada se pierde).
        self._drain_pending()

    def _birth_cascade(self, decision, obs, img, face, bbox, camera_id,
                       session_key, torso_desc, pose_label):
        """Antes de crear una persona, reconfirma con la escalera (spec 34).

        `shadow`: calcula y registra qué habría hecho; la decisión no cambia.
        `active`: si exactamente un candidato reúne >= 2 acuerdos independientes
        se asigna a él en vez de nacer. Ante cualquier fallo se deja nacer.
        """
        mode = str(getattr(self.cfg, "stream_cascade_birth", "shadow"))
        if mode not in ("shadow", "active"):
            return decision
        try:
            with self.identity.usar_camara(camera_id):
                scores = dict(self.identity._score(obs).scores or {})
            try:
                from motor.core.zones import silhouette_descriptor
                sil = silhouette_descriptor(face)
                sil = sil if getattr(sil, "size", 0) else None
            except Exception:  # noqa: BLE001
                sil = None
            res = self.cascade.birth_check(
                scores=scores, pose_label=pose_label,
                sharpness=float(obs.sharpness), torso_desc=torso_desc,
                silueta=sil, session_size=int(decision.observations or 1),
                # Spec 36: guarda de corte de pista. `current` es el pase que
                # ahora nacería; `recent_passes` son los ya publicados (deque en
                # memoria, sin E/S). Si hay continuidad física con otra persona
                # y margen biométrico, la escalera la asigna en vez de crear.
                recent_passes=self.recent_passes(),
                current={"ts": float(getattr(obs, "ts", 0.0) or 0.0),
                         "camera_id": str(camera_id),
                         "bbox": list(bbox or []),
                         "face_side": float(getattr(obs, "face_side", 0.0) or 0.0)})
        except Exception:  # noqa: BLE001 — nunca bloquea el nacimiento
            return decision
        self.birth_checked += 1
        if res.get("ambiguous"):
            self.birth_ambiguous += 1
        target = res.get("person")
        if target:
            self.birth_would_assign += 1
        self._log_birth(camera_id, decision, res, mode)
        if mode != "active" or not target:
            return decision
        try:
            self.identity.revert_provisional(session_key, decision.person)
            self.identity.confirm_profile_session(session_key, target)
        except Exception:  # noqa: BLE001
            return decision
        self.birth_assigned += 1
        return dataclasses.replace(
            decision, action=MATCH, reason="match_cascade_birth", person=target,
            score=float(res.get("score") or 0.0), candidates=[],
            admission_score=0.0, admission_source="", admission_verified=False)

    def _log_birth(self, camera_id, decision, res, mode, late=False) -> None:
        """Una línea JSON por comprobación (para medir las capas en sombra)."""
        path = os.path.join(self.review_root, "motor", "stream_published",
                            f"cascade_birth_{self.local_id}.jsonl")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            row = {"ts": round(self.clock(), 1), "cam": str(camera_id),
                   "mode": mode, "born": decision.person,
                   "obs": int(decision.observations or 0),
                   "late": bool(late),
                   "assign": res.get("person"), "score": res.get("score"),
                   "ambiguous": bool(res.get("ambiguous")),
                   # Spec 36: por qué se asignó (continuidad física vs escalera)
                   # y el detalle medido (dt, dist_side, iou) para validarla.
                   "assigned_by": res.get("assigned_by"),
                   "detail": res.get("detail"),
                   "cands": res.get("candidates")}
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _publish_presencia_sin_cara(self, candidate, img) -> str:
        """Registra un pase real cuando NO se detectó ninguna cara.

        Conservador: solo publica si hay evidencia de persona (una pista
        corporal del tracker o un ROI de movimiento con área/movimiento
        mínimos). Una clave por evento (`sin_rostro:evt:<event_id>`) garantiza
        una sola presencia por pase y evita inundar el listado de movimiento
        puro. No crea persona ni entra en galería.
        """
        if not bool(getattr(self.cfg, "stream_publish_presencia_sin_cara", True)):
            return "disabled"
        if not bool(getattr(self.cfg, "stream_publish_sin_rostro", True)):
            return "disabled"
        if self.sink is None:
            return "no_sink"
        event_id = str(getattr(candidate, "event_id", "") or "")
        if not event_id:
            return "no_event"
        session_key = f"evt:{event_id}"
        key = f"sin_rostro:{session_key}"
        try:
            if hasattr(self.sink, "is_applied") and self.sink.is_applied(key):
                return "duplicate"
        except Exception:  # noqa: BLE001
            pass
        body_tracks = tuple(getattr(candidate, "body_tracks", ()) or ())
        roi = getattr(candidate, "roi", None)
        motion = float(getattr(candidate, "motion_ratio", 0.0) or 0.0)
        area = 0.0
        try:
            if roi is not None and len(roi) == 4:
                area = (max(0.0, float(roi[2]) - float(roi[0]))
                        * max(0.0, float(roi[3]) - float(roi[1])))
        except (TypeError, ValueError):
            area = 0.0
        min_motion = float(getattr(self.cfg, "stream_presencia_min_motion", 0.04) or 0.04)
        min_roi = float(getattr(self.cfg, "stream_presencia_min_roi", 0.02) or 0.02)
        if not body_tracks and not (area >= min_roi and motion >= min_motion):
            return "no_presence"
        box = None
        for t in body_tracks:
            bb = t.get("bbox") if isinstance(t, dict) else None
            try:
                if bb and len(bb) == 4:
                    bx1, by1, bx2, by2 = (float(v) for v in bb)
                    if bx2 > bx1 and by2 > by1:
                        box = (bx1, by1, bx2, by2)
                        break
            except (TypeError, ValueError):
                continue
        if box is None and roi is not None and len(roi) == 4:
            try:
                box = tuple(float(v) for v in roi)
            except (TypeError, ValueError):
                box = None
        crop_img = _crop_norm_region(img, box)
        try:
            crop = self._encode_bytes(crop_img)
            frame_ev = evidence_jpeg(img, self.cfg)
        except Exception:  # noqa: BLE001 — la evidencia nunca rompe el flujo
            return "encode_error"
        if not crop:
            return "no_crop"
        ts = float(getattr(candidate, "frame_ts", None) or self.clock())
        decision = types.SimpleNamespace(
            action="discard", reason="sin_cara", person=None, score=0.0,
            second=0.0, second_person=None, candidates=[])
        body_key = None
        if body_tracks:
            first = body_tracks[0]
            if isinstance(first, dict):
                body_key = str(first.get("track_key") or "") or None
        return self._apply_decision(decision, {
            "sin_rostro": True, "crop": crop, "frame": frame_ev,
            "event_id": event_id,
            "camera_id": candidate.camera_id,
            "local_id": candidate.local_id,
            "ts": ts, "bbox": [float(v) for v in (box or ())],
            "frame_idx": int(getattr(candidate, "frame_idx", 0) or 0),
            "side": 0.0, "pose": None, "yaw": 0.0, "pitch": 0.0,
            "det_score": 0.0, "session_key": session_key, "rep_key": key,
            "sharpness": 0.0, "face_bbox": None,
            "body_track_key": body_key,
            "body_bbox": list(box) if box else None,
            "frame_shape": getattr(img, "shape", None), "capture_ts": ts,
            "source": str(getattr(candidate, "source", "") or ""),
            "late": (self._is_deferred_mode()
                     or str(getattr(candidate, "source", "") or "") == "retro"),
        })

    def _publish_sin_rostro(self, candidate, img, face, bbox, decision,
                            session_key, obs, *, ae_meta=None,
                            ae_image=None, photo_score=None) -> str:
        """Registra la evidencia de un pase SIN identidad resuelta.

        Se llama cuando la decisión es DISCARD/DEFER: antes esa cara se perdía
        por completo y no aparecía en ningún sitio (spec 34). El pase se escribe
        como avistamiento `sin_rostro` (person null) con la clave de la pista,
        de modo que si más tarde se resuelve la identidad, la ingesta actualiza
        el MISMO avistamiento en vez de duplicarlo.
        """
        if not bool(getattr(self.cfg, "stream_publish_sin_rostro", True)):
            return "disabled"
        if self.sink is None or not session_key:
            return "no_sink"
        f8_on = self._f8_enabled()
        if f8_on:
            # F8.5: cada observación de la pista tiene su propia clave para
            # poder conservar hasta 3 alternativas temporales; la política
            # (EvidenceConservationPolicy) aplica el tope y la limpieza.
            obs_key = str(getattr(obs, "key", "") or
                          f"{getattr(candidate, 'event_id', '')}:"
                          f"{getattr(candidate, 'frame_idx', 0)}:0")
            key = f"sin_rostro:{session_key}:{obs_key}"
        else:
            key = f"sin_rostro:{session_key}"
        event_id = str(getattr(candidate, "event_id", "") or "")
        # V3/F11B (C1): la idempotencia del sink protege la PUBLICATION, no la
        # evaluación del rescate. Se evalúa/encola antes del return "duplicate"
        # para que un defer previo o una presencia sin cara no oculten el caso.
        try:
            self._rescue_maybe(
                decision, obs, session_key, crop=None, frame=None,
                camera_id=str(getattr(candidate, "camera_id", "")),
                local_id=int(getattr(candidate, "local_id", 0) or 0),
                event_id=event_id,
                frame_idx=int(getattr(candidate, "frame_idx", 0) or 0),
                bbox=bbox,
                ts=float(getattr(candidate, "frame_ts", None) or self.clock()),
                face_shape=getattr(img, "shape", None),
                material=self._rescue_material.get(session_key))
        except Exception:  # noqa: BLE001 — el rescate nunca rompe la decisión
            pass
        try:
            if hasattr(self.sink, "is_applied") and self.sink.is_applied(key):
                return "duplicate"
            # Si el evento ya tiene una presencia sin cara (evt), no se duplica
            # el pase con el recorte de la cara descartada.
            if not f8_on and event_id and self.sink.is_applied(
                    f"sin_rostro:evt:{event_id}"):
                return "duplicate"
        except Exception:  # noqa: BLE001
            pass
        try:
            display_img = (ae_image if ae_image is not None
                           else self._display_crop(img, face, bbox))
            crop = self._encode_bytes(display_img)
            frame_ev = evidence_jpeg(img, self.cfg)
        except Exception:  # noqa: BLE001 — la evidencia nunca rompe el flujo
            return "encode_error"
        if not crop:
            return "no_crop"
        if self._f9_enabled() and session_key:
            try:
                self._offer_best_photo(
                    session_key, img, face, bbox, obs,
                    global_quality=float(getattr(candidate, "quality", 0.0) or 0.0),
                    crop_payload=crop, frame_bytes=frame_ev,
                    photo_score=photo_score)
            except Exception:  # noqa: BLE001
                pass
        ts = float(getattr(candidate, "frame_ts", None) or self.clock())
        # Fase 5 (D10): pista tentativa por apariencia (solo informativa; no
        # decide identidad, no admite en galería, no crea personas).
        ap_persona = ""
        ap_cos = 0.0
        cod, cos, plausible = None, 0.0, False
        try:
            torso = getattr(obs, "torso", None)
            if (torso is not None
                    and bool(getattr(self.cfg, "apariencia_enabled", True))
                    and self.store is not None):
                from motor.core.apariencia_match import best_match
                cod, cos = best_match(
                    torso, self.store, list(self.store.persons() or []),
                    min_cos=float(getattr(self.cfg, "apariencia_min_cos", 0.80) or 0.80),
                    max_age_s=float(getattr(self.cfg, "apariencia_max_age_s", 120.0) or 0.0),
                    now=time.time())
                if cod:
                    # Continuidad (Fase 5): la pista por apariencia solo vale si
                    # esa persona se vio hace poco en la MISMA cámara; si no,
                    # no es contexto de este pase.
                    try:
                        cam_ap = str(getattr(candidate, "camera_id", "") or "")
                        max_age = float(getattr(
                            self.cfg, "apariencia_max_age_s", 120.0) or 120.0)
                        ahora_ap = time.time()
                        plausible = any(
                            str(p.get("person")) == str(cod)
                            and str(p.get("camera_id")) == cam_ap
                            and (ahora_ap - float(p.get("ts") or 0.0)) <= max_age
                            for p in self.recent_passes())
                    except Exception:  # noqa: BLE001
                        plausible = False
                else:
                    plausible = False
                if cod and plausible:
                    ap_persona, ap_cos = str(cod), float(cos)
                    self.apariencia_hits = int(getattr(self, "apariencia_hits", 0)) + 1
        except Exception:  # noqa: BLE001
            ap_persona, ap_cos = "", 0.0
        ctx_sr = {
            "sin_rostro": True, "crop": crop, "frame": frame_ev,
            "apariencia_persona": ap_persona, "apariencia_cos": ap_cos,
            "event_id": candidate.event_id,
            "camera_id": candidate.camera_id,
            "local_id": candidate.local_id,
            "ts": ts, "bbox": bbox,
            "frame_idx": int(getattr(candidate, "frame_idx", 0) or 0),
            "side": float(getattr(obs, "face_side", 0.0) or 0.0),
            "pose": getattr(obs, "pose", None),
            "yaw": float(getattr(obs, "yaw", 0.0) or 0.0),
            "pitch": float(getattr(obs, "pitch", 0.0) or 0.0),
            "det_score": float(getattr(obs, "det_score", 0.0) or 0.0),
            "session_key": session_key, "rep_key": key,
            "sharpness": float(getattr(obs, "sharpness", 0.0) or 0.0),
            "face_bbox": None, "body_track_key": None, "body_bbox": None,
            "frame_shape": getattr(img, "shape", None), "capture_ts": ts,
            "enhancement": ae_meta,
            "photo_score": (float(photo_score.score)
                            if photo_score is not None and hasattr(
                                photo_score, "score") else None),
            "evidence_version": 1,
            "source": str(getattr(candidate, "source", "") or ""),
            "late": (self._is_deferred_mode()
                     or str(getattr(candidate, "source", "") or "") == "retro"),
        }
        try:
            ctx_sr.update(_evidence_provenance_fields(
                ctx_sr, decision=decision,
                img_shape=getattr(img, "shape", None),
                processed_shape=getattr(display_img, "shape", None),
                sharpness=float(getattr(obs, "sharpness", 0.0) or 0.0),
                treatment=ae_meta,
                photo_score=ctx_sr.get("photo_score")))
        except Exception:  # noqa: BLE001
            pass
        status = self._apply_decision(decision, ctx_sr)
        # V4.8 C01: el disparo HQ ya se hizo en el unico punto de `_handle`
        # (`_maybe_request_hq`, con contexto y trazabilidad) para toda cara
        # procesable; aqui no se duplica.
        return status

    @staticmethod
    def _parse_appearance_src(src):
        """Procedencia de una ancla de apariencia: ``stream:<cam>:<loc>:<score>``.

        Las entradas antiguas (sin cámara/score verificables) no son anclas
        seguras: devuelve None en vez de inventar procedencia.
        """
        if not isinstance(src, str):
            return None
        parts = src.split(":")
        if len(parts) < 4 or parts[0] != "stream":
            return None
        camera = parts[1].strip()
        if not camera:
            return None
        try:
            score = float(parts[-1])
        except (TypeError, ValueError):
            return None
        if not (-1.0 <= score <= 1.0):
            return None
        return camera, score

    @staticmethod
    def _contextual_torso_usable(torso):
        """Un array NumPy (o secuencia) con datos reales, sin truthiness."""
        if torso is None:
            return False
        try:
            size = int(getattr(torso, "size", len(torso)))
        except Exception:  # noqa: BLE001
            return False
        return size > 0

    @staticmethod
    def _normalize_bbox(bbox, frame_w, frame_h):
        try:
            if not bbox or len(bbox) < 4:
                return None
            fw, fh = float(frame_w or 0), float(frame_h or 0)
            if fw <= 0 or fh <= 0:
                return None
            return (float(bbox[0]) / fw, float(bbox[1]) / fh,
                    float(bbox[2]) / fw, float(bbox[3]) / fh)
        except (TypeError, ValueError):
            return None

    def _update_contextual_stats(self, result: dict) -> None:
        try:
            stats = getattr(self, "contextual_decisions", None)
            if not isinstance(stats, dict):
                stats = self.contextual_decisions = {}
            key = str(result.get("decision") or "unknown")
            stats[key] = int(stats.get(key, 0)) + 1
        except Exception:  # noqa: BLE001
            pass

    def _contextual_corroboration(self, obs, decision, person, ts,
                                  camera_id):
        """Evaluación contextual ADITIVA (no cambia la identidad decidida).

        Solo se ejecuta si ``contextual_corroboration_mode`` != off. Devuelve
        el dict de la política para observabilidad/auditoría; la activación de
        una confirmación contextual requerirá el gate histórico A3.
        """
        mode = str(getattr(self.cfg, "contextual_corroboration_mode",
                           "off") or "off").lower()
        if mode not in ("shadow", "active"):
            return None
        if not person or self.store is None:
            return None
        torso_q = getattr(obs, "torso", None)
        if not self._contextual_torso_usable(torso_q):
            return None
        try:
            from motor.core.contextual_corroboration import (
                AppearanceAnchor, CandidateObservation, FacialEvidence,
                METRIC_HIST_GRID_V1, TorsoObservation, corroborate_context,
                policy_from_config,
            )
            score = float(getattr(decision, "score", 0.0) or 0.0)
            if score <= 0.0:
                return None
            # Anclas SOLO con procedencia verificable (cámara + score de la
            # admisión facial que las aprendió). Si no hay procedencia, la
            # entrada se ignora: no se fabrica un ancla "segura".
            persons = []
            try:
                fn_persons = getattr(self.store, "persons", None)
                if callable(fn_persons):
                    persons = [str(p) for p in list(fn_persons())[:64]]
            except Exception:  # noqa: BLE001
                persons = []
            if str(person) not in persons:
                persons.insert(0, str(person))
            anchors = []
            for cod in persons:
                try:
                    app = self.store.person_appearance(cod) or {}
                except Exception:  # noqa: BLE001
                    continue
                descs = list(app.get("desc") or [])
                tss = list(app.get("ts") or [])
                srcs = list(app.get("src") or [])
                seen_anchor = 0
                for i, d in enumerate(descs):
                    if seen_anchor >= 8:
                        break
                    src_i = srcs[i] if i < len(srcs) else ""
                    parsed = self._parse_appearance_src(src_i)
                    if parsed is None:
                        continue
                    cam_a, score_a = parsed
                    ts_a = float(tss[i]) if i < len(tss) else 0.0
                    anchors.append(AppearanceAnchor(
                        person_id=str(cod), observation_id=f"{cod}:{i}",
                        camera_id=cam_a,
                        ts=ts_a,
                        torso=TorsoObservation(
                            values=d, metric=METRIC_HIST_GRID_V1,
                            ts=ts_a, camera_id=cam_a,
                            observation_id=f"{cod}:{i}"),
                        verified_facial=True, facial_score=score_a))
                    seen_anchor += 1
            if not anchors:
                self.contextual_checks = int(
                    getattr(self, "contextual_checks", 0)) + 1
                return {
                    "decision": "sin_senal", "allowed": False,
                    "reason": "sin_ancla_con_procedencia", "mode": mode,
                    "may_create_identity": False,
                    "may_elevate_embedding": False,
                }
            fw = float(getattr(obs, "frame_w", 0.0) or 0.0)
            fh = float(getattr(obs, "frame_h", 0.0) or 0.0)
            q_bbox = self._normalize_bbox(
                getattr(obs, "bbox", None), fw, fh)
            key_q = str(getattr(obs, "key", "") or "")
            kparts = key_q.split(":")
            q = CandidateObservation(
                camera_id=str(camera_id), capture_ts=float(ts),
                bbox=q_bbox,
                key=key_q,
                face_side=((q_bbox[2] - q_bbox[0])
                           if q_bbox is not None else 0.0),
                original_id=key_q,
                torso=TorsoObservation(
                    values=torso_q, metric=METRIC_HIST_GRID_V1,
                    ts=float(ts), camera_id=str(camera_id),
                    observation_id=key_q))
            # Otras detecciones del MISMO fotograma: guarda física de cuerpos
            # simultáneos separados (veto duro, nunca promedio de scores).
            other_bodies = []
            try:
                tls = getattr(self, "_tls", None)
                frame_faces = list(getattr(tls, "frame_faces", None) or [])
            except Exception:  # noqa: BLE001
                frame_faces = []
            cur_bbox = tuple(getattr(obs, "bbox", ()) or ())
            for j, f_other in enumerate(frame_faces):
                bb = getattr(f_other, "bbox", None)
                if not bb or len(bb) < 4:
                    continue
                if cur_bbox and tuple(bb) == cur_bbox:
                    continue
                ob = self._normalize_bbox(bb, fw, fh)
                if ob is None:
                    continue
                k_other = (f"{kparts[0]}:{kparts[1]}:{j}"
                           if len(kparts) >= 2 else f"other:{j}")
                other_bodies.append({
                    "camera_id": str(camera_id), "capture_ts": float(ts),
                    "bbox": ob, "key": k_other,
                    "face_side": max(0.0, ob[2] - ob[0]),
                })
            pol = policy_from_config(
                self.cfg, metric=METRIC_HIST_GRID_V1,
                min_similarity=float(getattr(
                    self.cfg, "contextual_min_similarity", 0.80)),
                min_margin=float(getattr(
                    self.cfg, "contextual_min_margin", 0.05)))
            res = corroborate_context(
                q, FacialEvidence(
                    candidate_person_id=str(person),
                    score=float(score),
                    second_score=float(
                        getattr(decision, "second_score",
                                getattr(decision, "second", 0.0)) or 0.0)),
                anchors, pol, other_bodies=other_bodies)
            self.contextual_checks = int(
                getattr(self, "contextual_checks", 0)) + 1
            out = {**dict(res.detail or {}),
                   "decision": res.decision, "allowed": bool(res.allowed),
                   "reason": res.reason, "mode": mode,
                   "may_create_identity": False,
                   "may_elevate_embedding": False}
            self._update_contextual_stats(out)
            return out
        except Exception:  # noqa: BLE001 — la observación nunca rompe el flujo
            return None

    def _is_deferred_mode(self) -> bool:
        """True si el hilo actual procesa una referencia de la cola diferida."""
        return bool(getattr(getattr(self, "_tls", None), "deferred_mode", False))

    def _acquire_decision(self, timeout: float = 5.0):
        # `timeout` se conserva por compatibilidad de firma, pero la espera es
        # bloqueante: una decisión ya iniciada no se pierde ni muta sin candado.
        del timeout
        dl = getattr(self, "_decision_lock", None)
        if dl is None:
            return None, False
        dl.acquire()
        return dl, True

    @staticmethod
    def _release_decision(dl, held) -> None:
        if dl is not None and held:
            try:
                dl.release()
            except Exception:  # noqa: BLE001
                pass

    def _apply_decision(self, decision, ctx: dict) -> str:
        """Publica una decisión (inmediata o tardía) con escritor único.

        V4/S07: el camino inmediato (B) y el trabajador opcional (C) pueden
        publicar; el candado `_publish_lock` serializa la escritura y preserva
        el orden/idempotencia del sink. La adquisición es interna para que
        cualquier llamador herede la garantía.
        """
        self._ensure_runtime_attrs()
        lock = getattr(self, "_publish_lock", None)
        if lock is None:
            lock = self._publish_lock = threading.RLock()
        # Interbloqueo del 29-dic (oficina parada 18 h): `_handle` tomaba
        # `_decision_lock` y, con la cola opcional llena, publicaba en línea
        # (`_apply_decision`) pidiendo `_publish_lock`; el hilo opcional tenía
        # `_publish_lock` y pedía `_decision_lock`. Regla V4.12: los dos
        # candados NUNCA se tienen a la vez. Las mutaciones van con
        # `_decision_lock` (dentro de `_apply_decision_locked`, que lo suelta
        # antes de escribir al sink); la escritura al sink y la post-publicación
        # se serializan solo con `_publish_lock`.
        status = self._apply_decision_locked(decision, ctx)
        with lock:
            if status == "applied":
                sk = str(ctx.get("session_key") or "")
                if sk:
                    try:
                        self._publish_best_photo_update(sk)
                    except Exception:  # noqa: BLE001
                        pass
            # V4.5 F03/D02: cerrar la confirmación HQ SOLO tras el escritor.
            # Si no se aplicó (error/duplicado/retención), se libera la
            # clave para permitir el reintento sin contar exito ficticio.
            idem = ctx.get("hq_idem_key")
            if idem:
                try:
                    rel = getattr(self.identity, "release_hq_confirmation",
                                  None)
                    durable = status in ("applied", "duplicate")
                    if callable(rel):
                        rel_out = rel(str(idem),
                                      applied=durable,
                                      reason=str(status))
                        # V4.6 F03: solo se cuenta confirmacion cuando el
                        # escritor aplico o devolvio duplicado durable (nunca
                        # por un fallo ni por una sombra).
                        if (durable
                                and isinstance(rel_out, dict)
                                and rel_out.get("state") in (
                                    "applied", "duplicate")):
                            self.hq_assist_confirmed = int(
                                getattr(self, "hq_assist_confirmed", 0)) + 1
                            self.hq_assist_direct_confirmed = int(
                                getattr(self, "hq_assist_direct_confirmed",
                                        0)) + 1
                except Exception:  # noqa: BLE001
                    pass
            if status == "applied":
                # V4.5 F06/D07: verificar por LECTURA que la evidencia final
                # quedó en disco y coincide con el foto_id publicado.
                try:
                    self._verify_evidence_readback(ctx)
                except Exception:  # noqa: BLE001
                    pass
            return status

    def _verify_evidence_readback(self, ctx: dict) -> None:
        """V4.6 F09/A11: lectura real de la evidencia final TRAS publicar.

        La ruta del sidecar se calcula DESPUES de que el publicador escriba el
        archivo (antes se calculaba antes de publicar y nunca verificaba una
        publicacion nueva). Nunca inventa exito: si la imagen o el sidecar no
        existen o no coinciden (foto_id/version), se registra el fallo.
        """
        try:
            self._ensure_runtime_attrs()
            from motor.core import evidence_readback as er
            root = self.review_root or PROYECTO
            local = ctx.get("local_id")
            cam = ctx.get("camera_id")
            foto_id = ctx.get("_foto_id")
            if foto_id is None or local is None or cam is None:
                return
            ev_path = er.evidence_path(str(root), local, cam, foto_id)
            sc = ev_path + ".json"
            # V4.7 B04: verificar la foto final real (staging o ubicacion post-
            # ingesta) con la huella/bytes/dimensiones de la foto seleccionada.
            import hashlib as _hl
            frame = ctx.get("frame") or b""
            exp_sha = _hl.sha256(frame).hexdigest() if frame else None
            exp_min = len(frame) if frame else 1
            exp_dims = None
            try:
                if frame:
                    exp_dims = er.jpeg_dimensions_bytes(frame)
            except Exception:  # noqa: BLE001
                exp_dims = None
            if exp_dims is None:
                fs = ctx.get("frame_shape")
                try:
                    if fs is not None and len(fs) >= 2:
                        exp_dims = (int(fs[1]), int(fs[0]))
                except (TypeError, ValueError):
                    exp_dims = None
            # V4.9: reintento acotado para carreras staging→final (nunca oculta
            # un fallo definitivo: se conserva el motivo concreto).
            res = er.readback_evidence(
                str(root), local, cam, foto_id,
                sidecar_path=None,
                expected_sha256=exp_sha,
                expected_min_bytes=exp_min,
                expected_dimensions=exp_dims,
                require_sidecar=True,
                retries=3, retry_delay_s=0.05)
            if ctx.get("hq_request_id"):
                self._diag_bump("hq_hist_readback")
                if res.get("ok"):
                    self._diag_bump("hq_hist_readback_ok")
            if res.get("ok"):
                self.evidence_readback_ok = int(
                    getattr(self, "evidence_readback_ok", 0)) + 1
                try:
                    self._append_hq_e2e_receipt(ctx, res, root)
                except Exception:  # noqa: BLE001 — recibo nunca rompe publicación
                    pass
            else:
                self.evidence_readback_fail = int(
                    getattr(self, "evidence_readback_fail", 0)) + 1
                self._last_evidence_readback_fail = {
                    "local": local, "camera_id": cam, "foto_id": foto_id,
                    "why": res.get("reason") or "no_encontrada_o_incoherente",
                    "attempts": res.get("attempts"),
                    "path": res.get("path"),
                    "size": res.get("size"),
                    "dimensions": res.get("dimensions"),
                    "expected_dimensions": (list(exp_dims)
                                            if exp_dims else None),
                    "sha256": res.get("sha256"),
                    "expected_sha256": exp_sha,
                    "sidecar_ok": res.get("sidecar_ok"),
                }
            # V4.10: los recibos emitidos antes de la ingesta PHP quedan en
            # staging; reconciliar contra final_index/readback final.
            try:
                self._reconcile_hq_receipts(root)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            self.evidence_readback_fail = int(
                getattr(self, "evidence_readback_fail", 0)) + 1

    def _reconcile_hq_receipts(self, root: str) -> int:
        """Eleva recibos staging a definitivos cuando la ingesta final existe."""
        lst = getattr(self, "_hq_e2e_receipts", None)
        if not isinstance(lst, list) or not lst:
            return 0
        from motor.core import evidence_readback as er
        upgraded = 0
        for rec in list(lst):
            if not isinstance(rec, dict) or rec.get("php_ingested"):
                continue
            corr = str(rec.get("correlation_id") or "")
            if not corr:
                continue
            try:
                fin = er.find_final_evidence(str(root), corr)
            except Exception:  # noqa: BLE001
                fin = None
            if not fin:
                continue
            _jpg, _sc, info = fin
            try:
                res = er.readback_evidence(
                    str(root), rec.get("local_id"), rec.get("camera_id"), corr,
                    expected_sha256=rec.get("sha256") or None,
                    require_sidecar=True, retries=0)
            except Exception:  # noqa: BLE001
                continue
            if not (res.get("ok") and res.get("location") == "final"):
                continue
            try:
                db_row = int(info.get("foto_id"))
            except (TypeError, ValueError):
                db_row = None
            if not db_row:
                continue
            rec.update({
                "php_ingested": True,
                "db_row": db_row,
                "location": "final",
                "readback_ok": True,
                "sha256": str(res.get("sha256") or rec.get("sha256") or ""),
                "ts": float(self.clock()),
            })
            upgraded += 1
            self._diag_bump("hq_receipts_upgraded_final")
            try:
                import json as _json
                path = os.path.join(str(root), "motor", "logs",
                                    "hq_e2e_receipts.jsonl")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(_json.dumps(rec, ensure_ascii=False,
                                         separators=(",", ":")) + "\n")
                    fh.flush()
            except OSError:
                pass
        return upgraded

    def _append_hq_e2e_receipt(self, ctx: dict, res: dict,
                               root: str) -> None:
        """AC10/AC14: recibo correlacionado del recorrido HQ completo.

        Solo se emite cuando la confirmación HQ fue durable y el readback real
        de la evidencia final (JPEG+sidecar+ingesta PHP con foto_id) coincide.
        Una lectura en staging SIN ingesta PHP no acredita la cadena completa:
        el recibo se guarda con ``php_ingested``/``db_row`` reales (False/None)
        y el verificador lo rechaza hasta que existan los definitivos.
        """
        if not bool(ctx.get("hq_confirmed")):
            self._diag_bump("hq_receipt_skip_noconf")
            return
        rid = str(ctx.get("hq_request_id") or "")
        if not rid:
            self._diag_bump("hq_receipt_skip_norid")
            return
        info = res.get("final_info") or {}
        db_row = info.get("foto_id")
        try:
            db_row = int(db_row) if db_row is not None else None
        except (TypeError, ValueError):
            db_row = None
        receipt = {
            "correlation_id": str(res.get("correlation_id")
                                  or ctx.get("_foto_id") or ""),
            "request_id": rid,
            "generation": str(getattr(self, "generation", "") or ""),
            "confirmed": True,
            "ledger_applied": True,
            "confirmation_path": str(
                ctx.get("hq_confirmation_path") or "hq_confirm"),
            "jpeg_published": bool(res.get("exists")),
            "sidecar_published": bool(res.get("sidecar_ok")),
            "php_ingested": bool(info.get("path")),
            "db_row": db_row,
            "readback_ok": bool(res.get("ok")),
            "sha256": str(res.get("sha256") or ""),
            "location": str(res.get("location") or ""),
            "camera_id": str(ctx.get("camera_id") or ""),
            "local_id": ctx.get("local_id"),
            "ts": float(self.clock()),
        }
        lst = getattr(self, "_hq_e2e_receipts", None)
        if not isinstance(lst, list):
            lst = self._hq_e2e_receipts = []
        lst.append(receipt)
        if len(lst) > 64:
            del lst[:-64]
        # Persistencia append-only para auditoría externa (gitignored).
        try:
            import json as _json
            path = os.path.join(str(root), "motor", "logs",
                                "hq_e2e_receipts.jsonl")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(receipt, ensure_ascii=False,
                                     separators=(",", ":")) + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        except OSError:
            pass
        self._diag_bump("hq_receipts_emitted")

    def _apply_decision_locked(self, decision, ctx: dict) -> str:
        self._ensure_runtime_attrs()
        # V4/S07: las mutaciones de sesión/admisión/evidencia ocurren bajo el
        # candado de decisión; la escritura del sink (posiblemente lenta) se
        # hace con el candado de publicación pero SIN retener el de decisión,
        # para que el camino inmediato B de otros eventos no espere.
        _dl, _held = self._acquire_decision(5.0)
        sin_rostro = bool(ctx.get("sin_rostro"))
        person = decision.person
        if not person and not sin_rostro:
            self._release_decision(_dl, _held)
            return "noop"

        # Spec 41: filtro de OBJETOS confirmados. Va aquí (y no solo en el
        # camino inmediato) porque una foto inmóvil se publica a menudo como
        # decisión TARDÍA de sesión: comprobarlo en `_handle` dejaba pasar
        # justo el caso que queremos evitar. Solo afecta a NACIMIENTOS
        # (PROVISIONAL): un match a una identidad existente se publica igual.
        if (not sin_rostro and decision.action == PROVISIONAL
                and bool(getattr(self.cfg, "object_registry_suppress", True))):
            obj = self._match_object(
                str(ctx.get("camera_id") or ""), ctx.get("bbox"),
                ctx.get("frame_shape"))
            if obj is not None:
                self._suppress_object(decision, ctx, obj)
                self._release_decision(_dl, _held)
                return "object"

        rep_key = (ctx.get("rep_key") or
                   f"{ctx.get('event_id')}:{ctx.get('frame_idx')}:0")
        crop = ctx.get("crop") or b""
        if not crop:
            self._release_decision(_dl, _held)
            return "no_crop"

        # Guarda de orden de publicación: un resultado de un fotograma anterior
        # al ya publicado para esa cámara no puede convertirse en el "actual".
        # Las publicaciones tardías de sesión (`late`) sí conservan su ts
        # histórico y no entran en esta comparación.
        cam_pub = str(ctx.get("camera_id") or "")
        ts_pub = float(ctx.get("ts") or 0.0)
        if (not ctx.get("late") and cam_pub and ts_pub > 0.0
                and ts_pub < self._last_publish_ts.get(cam_pub, 0.0) - 0.001):
            self.publish_skipped_stale += 1
            self._release_decision(_dl, _held)
            return "stale"

        foto_id = str(ctx.get("foto_id") or uuid.uuid4().hex[:10])
        # V4.6 F09/A11: solo se anota el foto_id; la ruta de la evidencia y del
        # sidecar se calcula DESPUES de publicar (en `_verify_evidence_readback`).
        ctx["_foto_id"] = foto_id
        status = "error"
        # V3/F8: estado de evidencia independiente del estado de identidad y
        # política de conservación (1 principal + 3 alternativas + 1 derivado).
        ev_state = str(getattr(decision, "evidence_state", "") or "")
        ev_reason = str(getattr(decision, "evidence_reason", "") or
                        getattr(decision, "reason", "") or "")
        ev_role = None
        ev_original_ref = None
        ev_dropped = False
        ev_track_key = str(ctx.get("session_key") or "")
        source_ev = str(ctx.get("source") or "")
        retro_ev = source_ev == "retro"
        # V4/S09: comparación explícita de la evidencia retrospectiva HQ con
        # la mejor evidencia ya publicada de la pista. Solo se publica si
        # mejora (no se sobrescribe ni se duplica evidencia peor).
        if retro_ev and ev_track_key:
            self.retro_compared = int(
                getattr(self, "retro_compared", 0)) + 1
            prev_q = self._best_evidence_quality_get(ev_track_key)
            if prev_q is not None:
                q_now = self._evidence_quality(ctx)
                if q_now <= float(prev_q) + 1e-9:
                    self.retro_not_improved = int(
                        getattr(self, "retro_not_improved", 0)) + 1
                    self._notify_retro("no_mejora", cam_pub, 1)
                    self._release_decision(_dl, _held)
                    return "retro_not_better"
        try:
            if not ev_state:
                try:
                    det_ev = float(ctx.get("det_score")
                                   if ctx.get("det_score") is not None
                                   else 1.0)
                except (TypeError, ValueError):
                    det_ev = 1.0
                cls_ev = qg.classify_evidence_state(
                    action=str(getattr(decision, "action", "") or ""),
                    reason=str(getattr(decision, "reason", "") or ""),
                    person=None if sin_rostro else person,
                    face_side_px=float(ctx.get("side") or 0.0),
                    sharpness=float(ctx.get("sharpness") or 0.0),
                    det_score=det_ev, is_face=True, cfg=self.cfg)
                ev_state = cls_ev.state.value
                ev_reason = cls_ev.reason or ev_reason
            else:
                norm_ev = qg.normalize_evidence_state(ev_state)
                if norm_ev is not None:
                    ev_state = norm_ev.value
            self.evidence_state_counts[ev_state] = int(
                self.evidence_state_counts.get(ev_state, 0)) + 1
            if self._f8_enabled() and ev_track_key:
                pol = self._evidence_policy_obj()
                pol.prune(now=float(ctx.get("ts") or self.clock()))
                is_derived = (bool(ctx.get("derived"))
                              or str(ctx.get("source") or "") == "rescue")
                if ev_state in qg.EVIDENCE_CONSERVED_STATES:
                    snap_prev = pol.snapshot(ev_track_key)
                    item = pol.register(
                        ev_track_key, foto_id, state=ev_state,
                        reason=ev_reason,
                        ts=float(ctx.get("ts") or self.clock()),
                        quality=self._evidence_quality(ctx),
                        is_derived=is_derived,
                        meta={"camera_id": ctx.get("camera_id"),
                              "side": ctx.get("side"),
                              "source": ctx.get("source"),
                              "late": bool(ctx.get("late"))})
                    if item is not None:
                        ev_role = item.kind
                        ev_original_ref = item.original_ref
                    elif snap_prev.get("principal") is not None:
                        # Tope de alternativas/derivados alcanzado y la nueva
                        # evidencia no mejora la peor: no se publica otra foto.
                        ev_dropped = True
                        ev_role = "dropped_cap"
                else:
                    ev_role = "rejected"
                self._sync_evidence_policy_counters(pol)
        except Exception:  # noqa: BLE001 — F8 nunca rompe la publicación
            ev_role = ev_role or None
        if not ev_state:
            ev_state = None
        if ev_dropped:
            self._release_decision(_dl, _held)
            return "not_kept"
        t_pub = self._prof_t0()
        t_pub_mono = time.perf_counter()
        # Liberar el candado de decisión durante la escritura del sink. La
        # escritura se serializa con `_publish_lock` (nunca junto al de
        # decisión: ver `_apply_decision`, interbloqueo del 29-dic).
        self._release_decision(_dl, _held)
        _held = False
        if self.sink is not None:
            _plock = getattr(self, "_publish_lock", None)
            if _plock is not None:
                _plock.acquire()
            try:
                status = self.sink.apply({
                "key": rep_key,
                "generation": self.generation,
                "event_id": ctx.get("event_id"),
                "camera_id": ctx.get("camera_id"),
                "local_id": ctx.get("local_id"),
                "verdict": decision.action,
                "reason": decision.reason,
                "sin_rostro": sin_rostro,
                "person": None if sin_rostro else person,
                "score": float(decision.score or 0.0),
                "second": float(decision.second or 0.0),
                # Spec 36: el 2º mejor CON identidad, para poder medir y
                # fusionar un parecido persistente (no solo el número).
                "second_person": getattr(decision, "second_person", None),
                # `det_score`: el de la cara si hay frame; si no (publicación
                # tardía) el que trae el contexto. Antes un tardío lo escribía 0.
                "det_score": float(ctx.get("det_score")
                                   if ctx.get("det_score") is not None
                                   else getattr(ctx.get("face"), "det_score", 0.0) or 0.0),
                "face_side": float(ctx.get("side") or 0.0),
                "pose": ctx.get("pose"),
                "yaw": float(ctx.get("yaw") or 0.0),
                "pitch": float(ctx.get("pitch") or 0.0),
                "crop": crop,
                "frame": ctx.get("frame") or b"",
                "bbox": [float(v) for v in (ctx.get("bbox") or [])],
                "ts": ctx.get("ts"),
                "frame_idx": ctx.get("frame_idx"),
                "session_key": ctx.get("session_key"),
                "track_key": ctx.get("session_key"),
                # Evidencia espacial (asociación cruce ↔ persona).
                "capture_ts": ctx.get("capture_ts", ctx.get("ts")),
                "body_track_key": ctx.get("body_track_key"),
                "body_bbox": ctx.get("body_bbox"),
                "face_bbox": ctx.get("face_bbox"),
                # V4.7 B04: dimensiones reales del fotograma para el sidecar
                # de evidencia (antes width/height quedaban null).
                "frame_shape": ctx.get("frame_shape"),
                # Métricas para el sidecar de avistamiento (spec 41).
                "sharpness": ctx.get("sharpness"),
                "faceness": ctx.get("faceness"),
                "calidad": ctx.get("calidad"),
                "foto_id": foto_id,
                "source": str(ctx.get("source") or
                              getattr(ctx.get("face"), "source", "") or ""),
                "p_fiable": ctx.get("p_fiable"),
                "apariencia_persona": ctx.get("apariencia_persona"),
                "apariencia_cos": ctx.get("apariencia_cos"),
                "profile_only": bool(ctx.get("profile_only")),
                # V3/F8: estado de evidencia y trazabilidad de conservación.
                "evidence_state": ev_state,
                "evidence_reason": ev_reason,
                "evidence_role": ev_role,
                "evidence_original_ref": ev_original_ref,
                "evidence_track_key": ev_track_key or None,
                "size_treatment": qg.size_treatment(
                    float(ctx.get("side") or 0.0)).treatment,
                "enhancement": ctx.get("enhancement"),
                "evidence_version": int(ctx.get("evidence_version") or 0),
                "best_photo": ctx.get("best_photo"),
                "temporal": ctx.get("temporal"),
                "provenance": ctx.get("provenance"),
                "calidad_evidencia": ctx.get("calidad_evidencia"),
                })
            finally:
                if _plock is not None:
                    _plock.release()
        self._prof_t1("publish", t_pub)
        # Re-adquirir para las mutaciones posteriores a la publicación.
        _dl, _held = self._acquire_decision(5.0)
        tls_pub = getattr(self, "_tls", None)
        if tls_pub is not None:
            tls_pub.publish_s = float(
                getattr(tls_pub, "publish_s", 0.0) or 0.0) + max(
                    0.0, time.perf_counter() - t_pub_mono)
        if status != "applied":
            if (not sin_rostro and decision.action == PROVISIONAL
                    and ctx.get("session_key")):
                try:
                    self.identity.revert_provisional(ctx["session_key"], person)
                except Exception:  # noqa: BLE001
                    pass
            self._release_decision(_dl, _held)
            return status

        # V4/S09: la evidencia aplicada actualiza la mejor calidad conocida de
        # la pista; si es retrospectiva y mejoró, se contabiliza la mejora.
        self._best_evidence_quality_set(
            ev_track_key, self._evidence_quality(ctx))
        # V4/S10: registra la evidencia publicada de la pista para poder
        # actualizarla de forma idempotente con la mejor fotografía F9.
        if ev_track_key and self.sink is not None:
            try:
                with getattr(self, "_best_photo_state_lock",
                             threading.RLock()):
                    _pub = getattr(self, "_published_evidence", None)
                    if _pub is None:
                        _pub = self._published_evidence = {}
                    _prev = _pub.get(ev_track_key) or {}
                    _pub[ev_track_key] = {
                        "foto_id": foto_id,
                        "person": None if sin_rostro else person,
                        "sin_rostro": bool(sin_rostro),
                        "event_id": ctx.get("event_id"),
                        "camera_id": ctx.get("camera_id"),
                        "local_id": ctx.get("local_id"),
                        "ts": ctx.get("ts"),
                        "frame_idx": ctx.get("frame_idx"),
                        "capture_ts": ctx.get("capture_ts", ctx.get("ts")),
                        "bbox": [float(v) for v in (ctx.get("bbox") or [])],
                        "frame": ctx.get("frame") or b"",
                        "frame_shape": ctx.get("frame_shape"),
                        "version": int(ctx.get("evidence_version") or 1),
                        "photo_score": ctx.get("photo_score"),
                        "evidence_state": ev_state,
                        "size_treatment": qg.size_treatment(
                            float(ctx.get("side") or 0.0)).treatment,
                        "decision_fields": {
                            "verdict": decision.action,
                            "reason": decision.reason,
                            "score": float(decision.score or 0.0),
                            "second": float(decision.second or 0.0),
                            "second_person": getattr(
                                decision, "second_person", None),
                            "det_score": float(ctx.get("det_score")
                                               if ctx.get("det_score") is not None
                                               else 1.0),
                        },
                        "ctx_fields": {
                            "pose": ctx.get("pose"),
                            "yaw": ctx.get("yaw"),
                            "pitch": ctx.get("pitch"),
                            "body_track_key": ctx.get("body_track_key"),
                            "body_bbox": ctx.get("body_bbox"),
                            "face_bbox": ctx.get("face_bbox"),
                            "sharpness": ctx.get("sharpness"),
                            "faceness": ctx.get("faceness"),
                            "calidad": ctx.get("calidad"),
                            "source": ctx.get("source"),
                            "p_fiable": ctx.get("p_fiable"),
                            "apariencia_persona": ctx.get("apariencia_persona"),
                            "apariencia_cos": ctx.get("apariencia_cos"),
                            "profile_only": ctx.get("profile_only"),
                            "enhancement": ctx.get("enhancement"),
                        },
                        "bump": int(_prev.get("bump", 0) or 0),
                    }
                    if len(_pub) > 256:
                        _pub.pop(next(iter(_pub)))
            except Exception:  # noqa: BLE001
                pass
        if retro_ev:
            self.retro_improved = int(
                getattr(self, "retro_improved", 0)) + 1
            self._notify_retro("mejorada", cam_pub, 1)
        # V4/S13: si F9 no está activo no hay reserva de pista; el único
        # original publicado se evalúa igualmente en C (nunca en B).
        if (self._ae_enabled() and not self._f9_enabled()
                and not sin_rostro and ctx.get("crop")
                and float(ctx.get("side") or 0.0) > 0.0):
            try:
                oid = str(ctx.get("candidate_id") or
                          f"{ctx.get('session_key')}:{ctx.get('frame_idx')}")
                self._enqueue_image_enhance(
                    [{"id": oid, "payload": bytes(ctx.get("crop") or b""),
                      "metadata": {
                          "camera_id": ctx.get("camera_id"),
                          "bbox": list(ctx.get("bbox") or ()),
                          "side": float(ctx.get("side") or 0.0),
                          "yaw": float(ctx.get("yaw") or 0.0),
                          "pitch": float(ctx.get("pitch") or 0.0),
                          "det_score": float(ctx.get("det_score") or 0.9),
                      }}],
                    session_key=str(ctx.get("session_key") or ""),
                    camera_id=str(ctx.get("camera_id") or ""),
                    local_id=int(ctx.get("local_id") or 0),
                    frame_idx=int(ctx.get("frame_idx") or 0),
                    ts=float(ctx.get("ts") or 0.0),
                    bbox=tuple(ctx.get("bbox") or ()),
                    event_id=str(ctx.get("event_id") or ""),
                    original_id=oid)
            except Exception:  # noqa: BLE001
                pass

        # Avistamiento sin identidad: la evidencia ya está publicada. No se
        # admite en galería, no se toca la sesión ni se cuentan matches.
        if sin_rostro:
            self._release_decision(_dl, _held)
            return status

        if cam_pub and ts_pub > 0.0:
            self._last_publish_ts[cam_pub] = max(
                self._last_publish_ts.get(cam_pub, 0.0), ts_pub)

        # Foto HQ diferible: el stream alimenta ahora al worker único rf-photo
        # (antes solo lo hacía el clasificador clásico y todas las fotos del
        # stream quedaban sin SR/GFPGAN).
        if decision.action in (MATCH, PROVISIONAL, REINFORCE) and person:
            self._queue_stream_hq(ctx, person, foto_id)

        # Admisión: candidatos con SUS metadatos (pose/tamaño/calidad propios),
        # no vectores sueltos que heredaban los de la representante.
        cands = list(getattr(decision, "candidates", []) or [])
        if not cands and ctx.get("embedding") is not None:
            cands = [AdmissionCandidate(
                embedding=ctx.get("embedding"),
                sharpness=float(ctx.get("sharpness") or 0.0),
                face_side=float(ctx.get("side") or 0.0),
                pose=ctx.get("pose"), yaw=float(ctx.get("yaw") or 0.0),
                pitch=float(ctx.get("pitch") or 0.0),
                key=str(ctx.get("rep_key") or ""))]
        # Evidencia de admisión: la del match por galería, o la de la
        # continuidad verificada (memoria de cámara / refuerzo de sesión).
        adm_score = float(getattr(decision, "admission_score", 0.0) or 0.0)
        if adm_score <= 0.0 and decision.action in (MATCH, REINFORCE):
            adm_score = float(decision.score or 0.0)
        verified = bool(getattr(decision, "admission_verified", False))
        secure_score = adm_score >= float(self.identity.secure_threshold())
        from motor.core.identity_service import POSE_FRONTAL, pose_class
        try:
            from motor.core.zones import silhouette_descriptor
            sil = silhouette_descriptor(ctx["face"]) if ctx.get("face") else None
            sil = sil if getattr(sil, "size", 0) else None
        except Exception:  # noqa: BLE001
            sil = None
        bootstrap = decision.action == PROVISIONAL and not ctx.get("profile_only")
        t_adm = self._prof_t0()
        for cand in cands:
            obs_c = Observation(
                embedding=cand.embedding, sharpness=float(cand.sharpness),
                face_side=float(cand.face_side), pose=cand.pose,
                yaw=float(cand.yaw), pitch=float(cand.pitch))
            frontal = pose_class(obs_c, self.cfg) == POSE_FRONTAL
            self._pose_cache[person] = str(cand.pose or "")
            self._admit(
                person, cand.embedding, float(cand.sharpness),
                float(cand.face_side or ctx.get("side") or 0.0),
                bootstrap=bootstrap, secure=secure_score,
                camera_id=str(ctx.get("camera_id") or ""),
                frame_idx=int(ctx.get("frame_idx") or 0),
                session_verified=(verified or decision.action in (MATCH, REINFORCE)),
                frontal=frontal, sil=sil,
                score=adm_score,
            )
        self._prof_t1("admit", t_adm)
        self._admit_torso(person, ctx.get("torso"),
                          frontal=(decision.action in (MATCH, REINFORCE)),
                          camera_id=str(ctx.get("camera_id") or ""),
                          score=adm_score)

        # Spec 36: evidencia del pase (solo si se aplicó de verdad). Marca el
        # nacimiento para que el cap nunca lo descarte; el resto son pases.
        self._record_evidence(decision, ctx, person)

        if decision.action == MATCH:
            self.matches += 1
        elif decision.action == PROVISIONAL:
            self.provisional += 1
            # V4/S07: el encolado de consolidación (fichero con lock) es
            # mantenimiento opcional; no bloquea la publicación inmediata.
            self._submit_optional(
                "maintenance", {"op": "consolidation", "person": person},
                priority=PRIORIDADES_OPCIONAL["maintenance"],
                mandatory=False, camera_id=str(ctx.get("camera_id") or ""),
                local_id=int(ctx.get("local_id") or 0))
        elif decision.action == REINFORCE:
            self.reinforced += 1
        self._release_decision(_dl, _held)
        return status

    # -- evidencia y continuidad (spec 36) -------------------------------

    def recent_passes(self) -> list[dict]:
        """Últimos pases publicados en memoria (máx. 200), copia segura.

        Es la guarda de nacimiento: no se leen ficheros en el camino caliente.
        Cada entrada: {ts, camera_id, person, bbox, face_side}.
        """
        try:
            with self._recent_lock:
                return [dict(p) for p in self._recent_passes]
        except Exception:  # noqa: BLE001
            return []

    def _record_evidence(self, decision, ctx: dict, person: str) -> None:
        """Añade el pase al deque y al ledger de evidencia. Nunca lanza."""
        try:
            ts = float(ctx.get("ts") or self.clock())
            camera_id = str(ctx.get("camera_id") or "")
            bbox = [float(v) for v in (ctx.get("bbox") or []) if v is not None]
            side = float(ctx.get("side") or 0.0)
            with self._recent_lock:
                self._recent_passes.append({
                    "ts": ts, "camera_id": camera_id, "person": str(person),
                    "bbox": bbox, "face_side": side})
            if self.evidence is None:
                return
            emb = ctx.get("embedding")
            if emb is None:
                rep = getattr(decision, "representative", None)
                emb = getattr(rep, "embedding", None) if rep is not None else None
            if emb is None:
                return
            self.evidence.add(
                person, ts=ts, camera_id=camera_id,
                event_id=str(ctx.get("event_id") or ""), bbox=bbox, side=side,
                pose=ctx.get("pose"), yaw=float(ctx.get("yaw") or 0.0),
                pitch=float(ctx.get("pitch") or 0.0),
                score=float(getattr(decision, "score", 0.0) or 0.0),
                second=float(getattr(decision, "second", 0.0) or 0.0),
                second_person=getattr(decision, "second_person", None),
                embedding=emb,
                # F2.2.5: apariencia de ESTE pase al ledger.
                torso=ctx.get("torso"),
                sil=getattr(getattr(decision, "representative", None), "sil", None),
                kind=("birth" if decision.action == PROVISIONAL else "pass"))
        except Exception:  # noqa: BLE001 — instrumentar nunca rompe el stream
            pass

    def _match_object(self, camera_id: str, bbox, frame_shape) -> dict | None:
        """Región de objeto confirmada que contiene esta detección (o None).

        El registro se relee como mucho cada 30 s: el camino caliente no puede
        abrir un JSON por cada cara, pero una revocación debe notarse pronto.
        """
        try:
            now = float(self.clock())
        except Exception:  # noqa: BLE001
            now = time.time()
        ttl = 30.0
        entries = self._object_cache.get(str(camera_id))
        if entries is None or (now - entries[0]) > ttl:
            try:
                from motor.core.object_registry import load
                loaded = load(self.review_root or PROYECTO, int(self.local_id))
            except Exception:  # noqa: BLE001
                loaded = []
            entries = (now, loaded)
            self._object_cache[str(camera_id)] = entries
        regions = [e for e in entries[1]
                   if str(e.get("camera_id") or "") == str(camera_id)]
        if not regions or frame_shape is None:
            # Sin tamaño de fotograma no se puede normalizar la caja: no se
            # suprime nada (mejor un duplicado visible que una pérdida silenciosa).
            return None
        try:
            from motor.core.object_registry import match_object
            return match_object(
                self.review_root or PROYECTO, int(self.local_id),
                camera_id=camera_id, bbox=bbox, frame_shape=frame_shape,
                margin=float(getattr(self.cfg, "object_registry_margin", 0.02)))
        except Exception:  # noqa: BLE001 — nunca rompe el stream
            return None

    def _suppress_object(self, decision, ctx: dict, obj: dict) -> None:
        """Un objeto confirmado no crea identidad: evidencia y contador.

        La observación NO se pierde: se escribe en `motor/object_evidence/` para
        poder auditar qué se descartó y demostrar que el objeto no se movió.
        """
        person = getattr(decision, "person", None)
        session_key = (ctx.get("session_key")
                       or getattr(decision, "session_key", None) or "")
        if person and session_key:
            try:
                self.identity.revert_provisional(str(session_key), person)
            except Exception:  # noqa: BLE001
                pass
        self.objects_suppressed += 1
        try:
            row = {
                "ts": float(ctx.get("ts") or time.time()),
                "camera_id": str(ctx.get("camera_id") or ""),
                "bbox": [float(v) for v in (ctx.get("bbox") or [])],
                "side": float(ctx.get("side") or 0.0),
                "pose": ctx.get("pose"),
                "sharpness": float(ctx.get("sharpness") or 0.0),
                "object_id": str(obj.get("id") or ""),
                "label": str(obj.get("label") or ""),
                "score": float(getattr(decision, "score", 0.0) or 0.0),
                "session_key": str(session_key),
                "late": bool(ctx.get("late")),
            }
            path = os.path.join(self.review_root or PROYECTO, "motor",
                                "object_evidence",
                                f"{int(self.local_id)}.jsonl")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _drain_pending(self) -> None:
        """Publica las decisiones tardías de sesiones caducadas/cerradas.

        El servicio las encola en `pending` con su observación representante
        (que lleva el JPEG del recorte). Es la garantía de que ninguna cara
        utilizable se pierde por no haber confirmado a tiempo.
        """
        try:
            self._hq_prune_pending()
        except Exception:  # noqa: BLE001
            pass
        try:
            pending = self.identity.take_pending()
        except Exception:  # noqa: BLE001
            return
        for d in pending:
            rep = d.representative
            if rep is None or not d.person:
                continue
            parts = (rep.key or "").split(":")
            event_id = parts[0] if parts else ""
            try:
                frame_idx = int(parts[1])
            except (IndexError, ValueError):
                frame_idx = 0
            frame = getattr(rep, "frame", None) or b""
            ctx = {
                "crop": rep.crop, "frame": frame,
                "event_id": event_id,
                "camera_id": rep.camera_id, "local_id": self.local_id,
                "ts": rep.ts, "bbox": list(getattr(rep, "bbox", None) or []),
                "frame_idx": frame_idx,
                "side": rep.face_side, "pose": rep.pose,
                "yaw": rep.yaw, "pitch": rep.pitch,
                # `det_score` se propagaba como 0.0 (el ledger lo guardaba así y
                # parecía "sin detección"); la representante SÍ lo trae.
                "det_score": float(getattr(rep, "det_score", 0.0) or 0.0),
                "profile_only": bool(d.profile_only),
                "session_key": d.session_key,
                # El embedding de la representante permite admitir la cara con
                # sus metadatos y reevaluar candidatos en la publicación tardía.
                "embedding": getattr(rep, "embedding", None),
                "sharpness": rep.sharpness,
                # Sin el tamaño del fotograma el filtro de objetos no puede
                # normalizar el bbox en una publicación tardía (spec 41).
                "frame_shape": ((float(getattr(rep, "frame_h", 0.0) or 0.0),
                                 float(getattr(rep, "frame_w", 0.0) or 0.0), 3)
                                if getattr(rep, "frame_w", 0.0)
                                and getattr(rep, "frame_h", 0.0) else None),
                "rep_key": rep.key, "late": True,
            }
            # Copia inmutable del mensaje: la decisión terminal y la
            # representante ya no dependen de la sesión viva. El nacimiento
            # tardío (escalera) y la publicación se ejecutan en C bajo los
            # candados de sesión/escritura.
            try:
                d_copy = dataclasses.replace(d)
            except Exception:  # noqa: BLE001
                d_copy = d
            try:
                rep_copy = copy.copy(rep)
            except Exception:  # noqa: BLE001
                rep_copy = rep
            try:
                geo = tuple(float(v) for v in
                            (getattr(rep, "bbox", None) or ()))
            except (TypeError, ValueError):
                geo = ()
            size = len(rep.crop or b"") + len(frame or b"")
            self._submit_optional(
                "late_publish", {"decision": d_copy, "ctx": ctx,
                                 "rep": rep_copy},
                priority=PRIORIDADES_OPCIONAL["late_publish"],
                mandatory=True,
                event_id=event_id,
                camera_id=str(getattr(rep, "camera_id", "") or ""),
                local_id=self.local_id, frame_idx=frame_idx,
                ts=float(getattr(rep, "ts", 0.0) or 0.0),
                geometry=geo, size_bytes=size)

    def _birth_cascade_late(self, decision, rep):
        """Escalera previa al nacimiento para una sesión resuelta tarde.

        Reproduce `_birth_cascade` sin frame (no hay imagen en este punto):
        reevalúa candidatos con la galería ACTUAL usando el embedding de la
        observación representante. En `shadow` solo registra qué habría hecho;
        en `active` asigna si exactamente un candidato es `match`.
        """
        mode = str(getattr(self.cfg, "stream_cascade_birth", "shadow"))
        if mode not in ("shadow", "active"):
            return decision
        try:
            scores = {}
            try:
                with self.identity.usar_camara(rep.camera_id):
                    scores = dict(self.identity._score(rep).scores or {})
            except Exception:  # noqa: BLE001
                scores = {}
            res = self.cascade.birth_check(
                scores=scores, pose_label=rep.pose,
                sharpness=float(rep.sharpness or 0.0),
                # F1.2.3: la publicación tardía transporta el torso y la
                # silueta REALES de la observación (antes None y la escalera
                # quedaba ciega justo en la vía que más duplicados creaba).
                torso_desc=getattr(rep, "torso", None),
                silueta=getattr(rep, "sil", None),
                session_size=int(decision.observations or 1),
                recent_passes=self.recent_passes(),
                current={"ts": float(getattr(rep, "ts", 0.0) or 0.0),
                         "camera_id": str(getattr(rep, "camera_id", "") or ""),
                         "bbox": list(getattr(rep, "bbox", None) or []),
                         "face_side": float(getattr(rep, "face_side", 0.0) or 0.0)})
        except Exception:  # noqa: BLE001 — nunca bloquea la publicación tardía
            return decision
        self.birth_checked += 1
        if res.get("ambiguous"):
            self.birth_ambiguous += 1
        target = res.get("person")
        if target:
            self.birth_would_assign += 1
        self._log_birth(rep.camera_id, decision, res, mode, late=True)
        if mode != "active" or not target:
            return decision
        try:
            self.identity.revert_provisional(decision.session_key, decision.person)
            self.identity.confirm_profile_session(decision.session_key, target)
        except Exception:  # noqa: BLE001
            return decision
        self.birth_assigned += 1
        return dataclasses.replace(
            decision, action=MATCH, reason="match_cascade_birth",
            person=target, score=float(res.get("score") or 0.0), candidates=[],
            admission_score=0.0, admission_source="", admission_verified=False)

    def _stash_media(self, session_key, obs_key, img, face, bbox) -> None:
        """Guarda recorte Y frame completo en la sesión (para publicar al caducar).

        Sin el frame, las fotos nacidas de sesiones diferidas/caducadas quedaban
        sin `photo_evidence/<local>/<cam>/<foto_id>.jpg` y el panel mostraba
        "Sin foto completa". `evidence_jpeg` respeta `save_original_frame`.
        """
        try:
            crop = self._encode_bytes(self._display_crop(img, face, bbox))
        except Exception:  # noqa: BLE001
            return
        frame = evidence_jpeg(img, self.cfg)
        try:
            self.identity.attach_media(session_key, obs_key, crop, frame)
        except Exception:  # noqa: BLE001
            pass

    def _stash_crop(self, session_key, obs_key, img, face, bbox) -> None:
        """Compatibilidad: guarda solo el recorte (misma ruta que `_stash_media`)."""
        self._stash_media(session_key, obs_key, img, face, bbox)

    def _resolve_profile(self, obs, decision, face, img, bbox, torso_desc=None):
        """Escalera para una observación de perfil: devuelve persona o None.

        Tolera que exista un candidato plausible (la sesión lo lista). Si la
        escalera confirma, fija la persona en la pista (`confirm_profile_session`)
        para que los siguientes frames se refuercen sin repetir VLM/OpenAI.
        """
        try:
            from motor.core.matching import scores_per_person
            from motor.core.zones import silhouette_descriptor
            scores = scores_per_person(
                np.asarray(obs.embedding, dtype=np.float32).reshape(-1), self.store)
            if not scores:
                return None
            torso = torso_desc
            try:
                sil = silhouette_descriptor(face)
            except Exception:  # noqa: BLE001
                sil = None
            res = self.cascade.resolve(
                face_scores=scores,
                pose_label=obs.pose,
                sharpness=obs.sharpness,
                torso_desc=torso,
                silueta=sil if getattr(sil, "size", 0) else None,
                face_crop=self._crop_for_cascade(img, face, bbox),
                session_size=int(decision.observations or 1),
                # OpenAI (último escalón): la escalera de perfil puede acabar
                # creando una identidad nueva, así que se considera
                # irreversible. El presupuesto y el "solo tras VLM" los aplica
                # StreamCascade (`openai_extreme_*`).
                irreversible=True,
            )
            if res.person and res.confident:
                self.identity.confirm_profile_session(decision.session_key, res.person)
                self.profile_resolved += 1
                return res.person
        except Exception:  # noqa: BLE001 — la escalera nunca rompe el stream
            pass
        return None

    def _crop_for_cascade(self, img, face, bbox):
        try:
            return self.crop(img, face)
        except Exception:  # noqa: BLE001
            return None

    def _enqueue_consolidation(self, person: str) -> None:
        """Encola la identidad provisional recién creada para consolidación.

        Sin esto la cola de `motor/consolidar_nacidos.py` queda vacía (solo la
        alimenta el clasificador clásico), el worker de consolidación no hace
        nada (`pending=0, ops=0`) y los duplicados solo se corrigen a mano.
        """
        if not bool(getattr(self.cfg, "consolidation_enqueue", True)):
            return
        try:
            from motor.consolidar_nacidos import enqueue

            enqueue(PROYECTO, str(self.local_id), person, pose=None)
        except Exception:  # noqa: BLE001 — la consolidación nunca rompe el flujo
            pass

    # -- bucle ----------------------------------------------------------

    def run(self, stop) -> None:
        self._ensure_runtime_attrs()
        # V4/S07: un único trabajador opcional por proceso (idempotente entre
        # los N hilos de inferencia) para el camino C.
        try:
            self._start_optional()
        except Exception:  # noqa: BLE001 — sin C se degrada a ejecución en línea
            pass
        self.heartbeat_ts = float(self.clock())
        # F3: latido periódico de la identidad. Sin esto, una sesión en una
        # cámara tranquila no caducaba nunca (solo `decide()` llamaba a
        # `_expire`) y su pase se quedaba sin publicar.
        tick_s = float(getattr(self.cfg, "identity_tick_s", 15.0) or 0.0)
        persist_s = float(getattr(self.cfg, "identity_candidates_persist_s", 60.0) or 0.0)
        last_tick = last_persist = time.time()
        while not stop.is_set():
            did_live = False
            did_deferred = False
            try:
                before_p = int(getattr(self, "processed", 0) or 0)
                n = self.process_once()
                did_live = int(getattr(self, "processed", 0) or 0) > before_p
            except Exception:  # noqa: BLE001 — un hilo nunca muere en silencio
                self.errors += 1
                n = 0
            # V4/S04: consumidor de la cola diferida (F3) con barrido TTL aun
            # sin candidatos nuevos, y despertador al encolar.
            try:
                sweep = getattr(self.broker, "sweep_deferred", None)
                if callable(sweep):
                    try:
                        sweep(ahora=self.clock())
                    except TypeError:
                        sweep()
            except Exception:  # noqa: BLE001
                pass
            _reserve_every = int(
                getattr(self, "deferred_reserve_every", 0) or 0)
            _reserve_due = (_reserve_every > 0 and int(
                getattr(self, "_live_since_deferred", 0) or 0)
                >= _reserve_every)
            if not did_live or _reserve_due:
                try:
                    before_d = int(getattr(self, "deferred_processed", 0) or 0)
                    self.process_deferred_once()
                    did_deferred = int(
                        getattr(self, "deferred_processed", 0) or 0) > before_d
                except Exception:  # noqa: BLE001
                    self.errors += 1
            self.loops += 1
            now = time.time()
            # V4/S14: reanudación de la cola de rescate aunque no entren
            # nuevas inferencias (governor vuelve a NORMAL, reintento due,
            # TTL vencido). Un único consumidor/pump por worker/proceso.
            try:
                if (self._rescue_enabled()
                        and getattr(self, "_rescue_queue", None) is not None):
                    self._rescue_pump()
            except Exception:  # noqa: BLE001
                pass
            if tick_s > 0 and (now - last_tick) >= tick_s:
                last_tick = now
                _lider = False
                try:
                    with self._tick_leader_lock:
                        if (now - float(self._tick_leader_last or 0.0)
                                >= tick_s):
                            self._tick_leader_last = now
                            _lider = True
                except Exception:  # noqa: BLE001
                    _lider = True
                if _lider:
                    try:
                        if self.identity.tick(local_id=self.local_id):
                            self._drain_pending()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    pol = getattr(self, "_evidence_policy", None)
                    if pol is not None:
                        pol.prune(now=time.time())
                        self._sync_evidence_policy_counters(pol)
                except Exception:  # noqa: BLE001
                    pass
            if persist_s > 0 and (now - last_persist) >= persist_s:
                last_persist = now
                self._persist_candidates()
            # V4/S07: renueva el TTL de las reservas globales de este proceso
            # (presupuesto compartido por flock entre los dos motores).
            mnow = time.monotonic()
            if (mnow - float(getattr(self, "_optional_budget_ts", 0.0) or 0.0)
                    >= 5.0):
                self._optional_budget_ts = mnow
                self._renew_resource_budget()
            # Latido también en reposo: distingue "sin trabajo" de "bloqueado".
            self.heartbeat_ts = float(self.clock())
            if n == 0 and not did_live and not did_deferred:
                wakeup = getattr(self.broker, "deferred_wakeup", None)
                if wakeup is not None:
                    try:
                        wakeup.wait(timeout=self.idle_sleep)
                        wakeup.clear()
                    except Exception:  # noqa: BLE001
                        time.sleep(self.idle_sleep)
                else:
                    time.sleep(self.idle_sleep)
        self.heartbeat_ts = float(self.clock())
        # Parada ordenada: nada acumulado se pierde.
        self.shutdown()

    def health(self) -> dict:
        """Estado del pool para el health: latido e inferencias recientes."""
        self._ensure_runtime_attrs()
        now = float(self.clock())
        return {
            "heartbeat_age_s": round(max(0.0, now - float(self.heartbeat_ts)), 1),
            "loops": int(self.loops),
            "stale_skipped": int(self.stale_skipped),
            "out_of_order": int(self.out_of_order),
            "publish_skipped_stale": int(self.publish_skipped_stale),
        }

    def release_temp_resources(self) -> dict:
        """F14B: libera referencias temporales, cachés, cola y presupuestos.

        Idempotente; se invoca SOLO en la parada ordenada (``shutdown``) y tras
        un cierre inesperado del runner. NO debe llamarse periódicamente: aquí
        se descarta la cola diferida (``deferred_interrupted``), se vacían
        ``_hq_frames``/``_best_photo_pending_update`` y se cancela el rescate;
        hacerlo cada 600 s destruía trabajo en vuelo (V4.1/R04).
        """
        out: dict = {}
        try:
            self._flush_stream_hq(force=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            st = getattr(self, "_native_store", None)
            out["native"] = st.release_all() if st is not None else {}
        except Exception:  # noqa: BLE001
            out["native"] = {}
        try:
            hq = getattr(self, "_hq_frames", None) or {}
            n_hq = len(hq)
            hq.clear()
            out["hq_frames"] = n_hq
        except Exception:  # noqa: BLE001
            pass
        try:
            bp = getattr(self, "_best_photo_pending_update", None)
            if bp is not None:
                n_bp = len(bp)
                bp.clear()
                out["best_photo_pending"] = n_bp
        except Exception:  # noqa: BLE001
            pass
        try:
            rm = getattr(self, "_rescue_material", None)
            n_rm = len(rm or {})
            if rm is not None:
                rm.clear()
            out["rescue_material"] = n_rm
        except Exception:  # noqa: BLE001
            pass
        try:
            q = getattr(self, "_rescue_queue", None)
            if q is not None:
                # V4/S14: cancelación ordenada con resultado terminal por job
                # pendiente (sin dejar cola colgada ni romper invariantes).
                try:
                    self._rescue_cancel_pending(cause="shutdown")
                except Exception:  # noqa: BLE001
                    pass
                q.clear()
                out["rescue_queue"] = q.stats()
        except Exception:  # noqa: BLE001
            pass
        # V4/S04: al cerrar/cambiar de generación, las referencias volátiles de
        # la cola diferida (F3) no se pueden recuperar en bytes: se descartan
        # liberando presupuesto y dejando un diario mínimo de estados.
        try:
            broker = getattr(self, "broker", None)
            fn = getattr(broker, "drop_all_deferred", None)
            if callable(fn):
                journal = os.path.join(
                    self.review_root or PROYECTO, "motor", "logs",
                    "deferred_interrupted.jsonl")
                out["deferred"] = fn(
                    cause="shutdown", journal_path=journal,
                    generation=str(getattr(self, "generation", "") or ""))
        except Exception:  # noqa: BLE001
            pass
        try:
            ex = getattr(self, "_rescue_executor", None)
            if ex is not None:
                ex.shutdown(wait=False)
                self._rescue_executor = None
        except Exception:  # noqa: BLE001
            pass
        try:
            ex = getattr(self, "_recovery_executor", None)
            if ex is not None:
                ex.shutdown(wait=False)
                self._recovery_executor = None
        except Exception:  # noqa: BLE001
            pass
        for attr in ("_tracks", "_pose_cache", "_sil_cache", "_torso_cache",
                     "_object_cache", "_negativas",
                     "_hq_media_pending", "_hq_identity_pending",
                     "_zones_models", "_zones_pending", "_zones_last_save"):
            d = getattr(self, attr, None)
            if isinstance(d, dict):
                try:
                    d.clear()
                except Exception:  # noqa: BLE001
                    pass
        return out

    def shutdown(self) -> None:
        """Vuelca sesiones abiertas y candidatos antes de terminar el proceso."""
        # V4.6 F08: la parada del motor cancela de forma TERMINAL las esperas
        # HQ vivas (nunca quedan colgadas sin resultado).
        try:
            self._hq_cancel_all("cancelled")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.identity.flush()
        except Exception:  # noqa: BLE001
            pass
        self._drain_pending()
        self._persist_candidates()
        # Spec 36: el ledger de evidencia se vuelca en el parado ordenado (el
        # camino caliente solo escribe cada pocos segundos).
        try:
            if self.evidence is not None:
                self.evidence.flush()
        except Exception:  # noqa: BLE001
            pass
        # F8.5: al parar el servicio se cierran los seguimientos abiertos y se
        # eliminan sus alternativas temporales.
        try:
            pol = getattr(self, "_evidence_policy", None)
            if pol is not None:
                for key in list(pol.active_tracks()):
                    pol.close(key)
                self._sync_evidence_policy_counters(pol)
        except Exception:  # noqa: BLE001
            pass
        # F9.4: cerrar reservas de mejor fotografía y liberar memoria.
        try:
            for key in list(getattr(self, "_best_photo_pools", {}) or {}):
                self._finalize_best_photo_track(key)
        except Exception:  # noqa: BLE001
            pass
        # V4/S07: drenar el camino opcional (publicación tardía obligatoria)
        # antes de liberar recursos temporales.
        try:
            self._stop_optional(drain=True)
        except Exception:  # noqa: BLE001
            pass
        # F14B: liberar referencias/cachés temporales, cola diferida y F2.
        try:
            self.release_temp_resources()
        except Exception:  # noqa: BLE001
            pass

    def _persist_candidates(self) -> None:
        """Guarda los candidatos en disco (sobreviven a un reinicio)."""
        path = getattr(self, "candidates_path", None)
        if not path:
            return
        try:
            import json
            import os

            data = self.identity.candidates_to_dict()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001 — la persistencia nunca rompe el flujo
            pass

    def load_candidates(self) -> int:
        """Carga los candidatos persistidos por una ejecución anterior."""
        path = getattr(self, "candidates_path", None)
        if not path:
            return 0
        try:
            import json
            import os

            if not os.path.isfile(path):
                return 0
            with open(path, encoding="utf-8") as fh:
                return int(self.identity.load_candidates(json.load(fh)))
        except Exception:  # noqa: BLE001
            return 0

    def stats(self) -> dict:
        self._ensure_runtime_attrs()
        return {
            "processed": self.processed,
            "latency_s": self._summary(self._latency),
            "queue_wait_s": self._summary(self._queue_wait),
            "frame_age_s": self._summary(self._frame_age),
            "end_to_end_s": self._summary(self._end_to_end),
            "stale_skipped": int(self.stale_skipped),
            "out_of_order": int(self.out_of_order),
            "publish_skipped_stale": int(self.publish_skipped_stale),
            "faces": self.faces,
            "matches": self.matches,
            "provisional": self.provisional,
            "reinforced": self.reinforced,
            "deferred": self.deferred,
            "discarded": self.discarded,
            # Invariante de no pérdida: toda cara detectada debe tener un
            # resultado (match/provisional/reinforced/defer/discard). Si es
            # distinto de 0 hay caras que salieron sin decisión publicada.
            "outcome_gap": int(self.faces) - (
                int(self.matches) + int(self.provisional)
                + int(self.reinforced) + int(self.deferred)
                + int(self.discarded)),
            "decision_lock_hold_ms": {
                "n": len(self._decision_hold_ms),
                "avg": round(sum(self._decision_hold_ms)
                             / max(1, len(self._decision_hold_ms)), 1),
                "max": round(max(self._decision_hold_ms or [0.0]), 1),
            },
            "errors": self.errors,
            "low_calls": self.low_calls,
            "high_calls": self.high_calls,
            "escalated": self.escalated,
            "crop_escalations": int(getattr(self, "crop_escalations", 0)),
            "low_negatives": self.low_negatives,
            # A3 (spec 34): medias por etapa; {} si RF_PROFILE está apagado.
            "profile_ms": self.profile_stats(),
            # V3/F1: por etapa con wall+CPU (media/P50/P95/máx/n); {} si off.
            "stage_profile": self.stage_profile_stats(),
            "native_resolution": {
                "enabled": bool(getattr(self, "preserve_native", False)),
                "store": (self._native_store.stats()
                          if getattr(self, "_native_store", None) is not None
                          else {}),
            },
            # F2: nº de detecciones en ROI y si la zona de cada cámara está lista.
            "detect_roi": int(self.detect_roi),
            # Spec 50: recuperación de caras descartadas (fases 1, 3 y 4).
            "body_redetected": int(getattr(self, "body_redetected", 0)),
            # V3/F10 / V4/S13: restauración adaptativa SOLO en C.
            "adaptive_enhancement": {
                "enabled": bool(self._ae_enabled()),
                "shadow": bool(self._ae_shadow()),
                "stage": "C_optional",
                "counters": dict(getattr(self, "ae_counters", {}) or {}),
                "last": dict(getattr(self, "ae_last", {}) or {}),
                "recent_n": len(getattr(self, "_ae_recent", []) or []),
            },
            # V3/F9: mejor fotografía del recorrido.
            "best_photo": {
                "enabled": bool(self._f9_enabled()),
                "offered": int(getattr(self, "best_photo_offered", 0)),
                "selected": int(getattr(self, "best_photo_selected", 0)),
                "alternatives": int(getattr(self, "best_photo_alternatives", 0)),
                "invalid_kept": int(getattr(self, "best_photo_invalid_kept", 0)),
                "released_bytes": int(getattr(
                    self, "best_photo_released_bytes", 0)),
                "active_pools": len(getattr(self, "_best_photo_pools", {}) or {}),
                "pools_bytes": sum(
                    int(p.memory_bytes())
                    for p in (getattr(self, "_best_photo_pools", {}) or {}).values()
                    if hasattr(p, "memory_bytes")),
                "persisted": int(getattr(self, "best_photo_persisted", 0)),
                "updates": int(getattr(self, "best_photo_updates", 0)),
                "up_to_date": int(getattr(self, "best_photo_up_to_date", 0)),
                "errors": int(getattr(self, "best_photo_errors", 0)),
                "pending_updates": len(getattr(
                    self, "_best_photo_pending_update", {}) or {}),
                "last": dict(getattr(self, "_best_photo_last", {}) or {}),
            },
            # V4/S10: codificaciones/decodificaciones contadas realmente.
            "io": {
                "decode_calls": int(getattr(self, "decode_calls", 0)),
                "encode_calls": int(getattr(self, "encode_calls", 0)),
            },
            # V3/F8: estados de evidencia y conservación por seguimiento.
            "evidence_states": dict(getattr(self, "evidence_state_counts", {})),
            "evidence_conservation": (
                self._evidence_policy.stats()
                if getattr(self, "_evidence_policy", None) is not None
                else {}),
            # V3/F7 + V4/S12: detección adicional de casos no resueltos.
            "multiscale": {
                "enabled": bool(getattr(
                    self._multiscale_cfg(), "enabled", False)),
                "detected": int(getattr(self, "multiscale_detected", 0)),
                "regions_searched": int(getattr(
                    self, "multiscale_regions", 0)),
                "tiles_used": int(getattr(self, "multiscale_tiles", 0)),
                "adaptive_calls": int(getattr(
                    self, "multiscale_adaptive", 0)),
                "duplicates_removed": int(getattr(
                    self, "multiscale_duplicates", 0)),
                "calls": int(getattr(self, "multiscale_calls", 0)),
                "unique_detections": int(getattr(
                    self, "multiscale_detected", 0)),
                # V4/S12: llamadas extra/denegadas, recorte nativo por evento,
                # repetidas evitadas, coste y distribución por tamaño (px
                # nativos y entrada efectiva al detector; no son permisos de
                # identidad).
                "denied": int(getattr(self, "multiscale_denied", 0)),
                "native_crops": int(getattr(
                    self, "multiscale_native_crops", 0)),
                "repeated_skipped": int(getattr(
                    self, "multiscale_repeated_skipped", 0)),
                "extra_jobs": int(getattr(self, "multiscale_extra_jobs", 0)),
                "extra_events": int(getattr(
                    self, "multiscale_extra_events", 0)),
                "extra_wall_s": round(float(getattr(
                    self, "multiscale_extra_wall_s", 0.0) or 0.0), 4),
                "extra_cpu_s": round(float(getattr(
                    self, "multiscale_extra_cpu_s", 0.0) or 0.0), 4),
                "face_sizes_native": dict(getattr(
                    self, "multiscale_face_sizes_native", {}) or {}),
                "face_sizes_effective": dict(getattr(
                    self, "multiscale_face_sizes_effective", {}) or {}),
            },
            "calidad_fiable_accepts": int(getattr(
                getattr(self, "identity", None), "calidad_fiable_accepts", 0)),
            "apariencia_hits": int(getattr(self, "apariencia_hits", 0)),
            "hq_faces": int(getattr(self, "hq_faces", 0)),
            "hq_assist": {
                "requests": int(getattr(self, "hq_assist_requests", 0)),
                "confirmed": int(getattr(self, "hq_assist_confirmed", 0)),
                "rejected": int(getattr(self, "hq_assist_rejected", 0)),
                "birth_deferred": int(getattr(self, "birth_deferred_hq", 0)),
                # V4.6 F03/F04/F10: contadores nuevos en stats().
                "shadow_proposed": int(getattr(
                    self, "hq_assist_shadow_proposed", 0)),
                "shadow_no_change": int(getattr(
                    self, "hq_assist_shadow_no_change", 0)),
                "shadow_rejected": int(getattr(
                    self, "hq_assist_shadow_rejected", 0)),
                "direct_confirmed": int(getattr(
                    self, "hq_assist_direct_confirmed", 0)),
                "duplicates": int(getattr(self, "hq_assist_duplicates", 0)),
                "no_change": int(getattr(self, "hq_assist_no_change", 0)),
                "temporal_rejected": int(getattr(
                    self, "hq_assist_temporal_rejected", 0)),
                "temporal_states": dict(getattr(
                    self, "_hq_temporal_counts", {}) or {}),
                "identity_wait_terminal": dict(getattr(
                    self, "_hq_identity_terminal", {}) or {}),
                "identity_wait_active": len(getattr(
                    self, "_hq_identity_pending", {}) or {}),
                # V4.8 C01: diagnostico de la asociacion HQ (sin datos biométricos)
                "select_ok": int(getattr(self, "hq_select_ok", 0)),
                "select_miss": int(getattr(self, "hq_select_miss", 0)),
                "select_unknown": int(getattr(self, "hq_select_unknown", 0)),
                "select_multi": int(getattr(self, "hq_select_multi", 0)),
                "not_allowed": int(getattr(self, "hq_assist_not_allowed", 0)),
                "trickle": int(getattr(self, "rescue_governor_trickle", 0)),
                # V4.9: embudo separado de la ruta histórica y motivos.
                "history_requests": int(getattr(
                    self, "hq_history_requests", 0)),
                "history_admitted": int(getattr(
                    self, "hq_history_admitted", 0)),
                "history_rejected": int(getattr(
                    self, "hq_history_rejected", 0)),
                "history_reject_reasons": dict(getattr(
                    self, "hq_history_reject_reasons", {}) or {}),
                "selection_failed": int(getattr(
                    self, "hq_selection_failed", 0)),
                "selection_reasons": dict(getattr(
                    self, "hq_selection_reasons", {}) or {}),
                "temporal_reasons": dict(getattr(
                    self, "hq_temporal_reasons", {}) or {}),
            },
            # V4.6 F09/F10: lectura de evidencia final (ok/fail observables).
            "evidence_readback": {
                "ok": int(getattr(self, "evidence_readback_ok", 0)),
                "fail": int(getattr(self, "evidence_readback_fail", 0)),
                "last_fail": dict(getattr(
                    self, "_last_evidence_readback_fail", {}) or {}),
            },
            "hq_e2e_receipts": list(
                getattr(self, "_hq_e2e_receipts", []) or []),
            "hq_hist_diag": {
                k: int(getattr(self, k, 0) or 0) for k in (
                    "hq_hist_fallback", "hq_hist_pub_ctx",
                    "hq_hist_pub_person", "hq_hist_pub_no_person",
                    "hq_hist_readback", "hq_hist_readback_ok",
                    "hq_receipt_skip_noconf", "hq_receipt_skip_norid",
                    "hq_receipts_emitted", "hq_receipts_upgraded_final")
            },
            # V4/S09: consumo/inferencia/comparación/mejora retro HQ real.
            "retro": {
                "consumed": int(getattr(self, "retro_consumed", 0)),
                "inferred": int(getattr(self, "retro_inferred", 0)),
                "faces": int(getattr(self, "retro_faces", 0)),
                "compared": int(getattr(self, "retro_compared", 0)),
                "improved": int(getattr(self, "retro_improved", 0)),
                "not_improved": int(getattr(self, "retro_not_improved", 0)),
                "stale": int(getattr(self, "retro_stale", 0)),
                "failed": int(getattr(self, "retro_failed", 0)),
            },
            # V3/F11B: embudo exacto del rescate multiframe + cola diferida.
            "rescue": self._rescue_stats(),
            "zones_ready": {
                str(cam): bool(getattr(m, "ready", False))
                for cam, m in list(self._zones_models.items())
            },
            "admitted": self.admitted,
            "admission_skipped": self.admission_skipped,
            "admission_reasons": dict(self.admission_reasons),
            "torso_admitted": self.torso_admitted,
            "symmetry_used": getattr(self, "symmetry_used", 0),
            "profile_resolved": self.profile_resolved,
            # Spec 41: detecciones de un objeto confirmado que no crearon
            # identidad (foto enmarcada). Debe ser > 0 en esa cámara y 0 en el
            # resto salvo que el objeto se mueva.
            "objects_suppressed": int(getattr(self, "objects_suppressed", 0)),
            "hq_queued": int(getattr(self, "hq_queued", 0)),
            "birth_cascade": {
                "mode": str(getattr(self.cfg, "stream_cascade_birth", "shadow")),
                "checked": self.birth_checked,
                "would_assign": self.birth_would_assign,
                "ambiguous": self.birth_ambiguous,
                "assigned": self.birth_assigned,
            },
            "lock_wait_s": round(float(self.lock_wait_s), 3),
            "cascade": self.cascade.stats() if self.cascade is not None else {},
            # Spec 36: tamaño del ledger de pases (si está apagado, {}).
            "evidence": (self.evidence.stats()
                         if getattr(self, "evidence", None) is not None else {}),
            "recent_passes": len(getattr(self, "_recent_passes", ()) or ()),
            "pending": self.broker.pending(),
            # Contadores del sink (incluye `evidence` si el publicador los
            # expone: frames escritos/fallidos).
            "publication": (
                self.sink.stats()
                if self.sink is not None
                and callable(getattr(self.sink, "stats", None)) else {}),
            # V4/S02: trazabilidad versionada de intentos (inferencia real M2).
            "metrics_version": 2,
            "attempts": self.attempt_metrics(),
            # V4/S07: camino opcional (C) separado del camino inmediato (B).
            "optional": self._optional_stats(),
            "identity": self.identity.stats(),
        }
