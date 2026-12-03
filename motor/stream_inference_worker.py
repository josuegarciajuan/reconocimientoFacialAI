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

import copy
import os
import time
import uuid

import numpy as np

from motor.core.identity_service import (
    DEFER,
    DISCARD,
    MATCH,
    PROVISIONAL,
    REINFORCE,
    AutonomousIdentityService,
    Observation,
)

# Antigüedad máxima (en frames) de una pista para seguir asociando caras.
TRACK_MAX_AGE = 30

# Raíz del proyecto (no se importa de `stream_runner` para evitar el ciclo).
PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# Listas paralelas por encoding que el store mantiene alineadas (store._FACE_KEYS).
_FACE_LIST_KEYS = ("encodings", "quality", "poses", "added_at", "sources", "sil")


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


def should_admit(store, person, embedding, sharpness, face_side, cfg, *,
                 bootstrap: bool = False, secure: bool = False) -> tuple[bool, str]:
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

    if encs is not None and len(encs) and not bootstrap:
        if best_this < float(cfg.admission_cosine):
            return False, "low_cos"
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


def _default_analyze(img, det_size, min_score):
    from motor.core.model import analyze

    return analyze(img, det_size=det_size, min_score=min_score)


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


def file_publisher(root: str):
    """Publicador que escribe la foto en el contrato de álbum del clasificador.

    `clasificadorV2.php` ingiere `motor/caras/<local>/<cam>/<persona>/` y crea
    persona/estancia/foto. No escribimos BD directamente.
    """

    def publish(d: dict) -> None:
        person = str(d.get("person") or "")
        cam = str(d.get("camera_id") or "")
        local = str(d.get("local_id") or 1)
        crop = d.get("crop") or b""
        if not person or not cam or not crop:
            raise RuntimeError("publicación incompleta (persona/cámara/foto)")
        out_dir = os.path.join(root, "motor", "caras", local, cam, person)
        os.makedirs(out_dir, exist_ok=True)
        foto_id = str(d.get("foto_id") or uuid.uuid4().hex[:10])
        name = album_filename(cam, float(d.get("ts") or time.time()), foto_id)
        tmp = os.path.join(out_dir, "." + name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(crop)
        os.replace(tmp, os.path.join(out_dir, name))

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
    ):
        self.broker = broker
        self.supervisor = supervisor
        self.buffer_for = buffer_for
        self.release = release
        self.store = store
        self.cfg = cfg
        self.sink = sink
        # `review_store`/`review_root` quedan por compatibilidad con llamadores
        # antiguos, pero el camino del stream YA NO escribe una bandeja manual.
        self.review_store = review_store
        self.identity = identity or AutonomousIdentityService(store, cfg)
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
        self.on_face_found = on_face_found

        self.processed = 0
        self.faces = 0
        self.matches = 0
        self.provisional = 0
        self.reinforced = 0
        self.deferred = 0
        self.discarded = 0
        self.errors = 0
        self.low_calls = 0
        self.high_calls = 0
        self.escalated = 0
        self.low_negatives = 0
        self._negativas: dict[str, int] = {}
        # Admisión a galería (medición).
        self.admitted = 0
        self.admission_skipped = 0
        self.admission_reasons: dict[str, int] = {}
        # Tracks por cámara: lista de (tid, bbox, last_frame_idx, last_ts).
        self._tracks: dict[str, list[tuple[int, tuple, int, float]]] = {}
        self._next_tid = 0

    # -- una unidad -----------------------------------------------------

    def process_once(self) -> int:
        candidate = self.broker.pop()
        if candidate is None:
            return 0
        faces = []
        try:
            frame = self.buffer_for(candidate)
            if frame is None:
                return 0
            img = self.decode(frame.jpeg)
            if img is None:
                return 0
            faces = self._detect(img, candidate.camera_id)
            if faces and self.on_face_found is not None:
                try:
                    self.on_face_found(candidate.camera_id, candidate.event_id)
                except Exception:  # noqa: BLE001
                    pass
            for idx, face in enumerate(faces):
                self._handle(candidate, img, face, idx)
        except Exception:  # noqa: BLE001
            self.errors += 1
        finally:
            self.supervisor.complete_with(self.release, candidate)
            self.processed += 1
        return len(faces)

    def _detect(self, img, camera_id: str) -> list:
        """Detección en dos etapas: 640 siempre; 1280 solo si hace falta."""
        low = list(self.analyze_low(img) or [])
        self.low_calls += 1

        if low:
            self._negativas[camera_id] = 0
            needs_high = False
            for f in low:
                bbox = getattr(f, "bbox", (0, 0, 0, 0))
                side = max(abs(bbox[2] - bbox[0]), abs(bbox[3] - bbox[1]))
                score = float(getattr(f, "det_score", 1.0) or 0.0)
                if side < self.escalate_face_side or score < self.escalate_score:
                    needs_high = True
                    break
            if needs_high:
                self.high_calls += 1
                self.escalated += 1
                high = list(self.analyze_high(img) or [])
                if high:
                    return high
            return low

        self.low_negatives += 1
        n = self._negativas.get(camera_id, 0) + 1
        if n >= self.escalate_every_negatives:
            self._negativas[camera_id] = 0
            self.high_calls += 1
            self.escalated += 1
            return list(self.analyze_high(img) or [])
        self._negativas[camera_id] = n
        return []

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

        tracks[:] = [t for t in tracks if _alive(t)]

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

    def _display_crop(self, img, face, bbox):
        """Recorte de display: busto nativo si aporta más píxeles que el tight."""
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
               secure, camera_id, frame_idx) -> None:
        """Aplica la admisión a galería y cuenta el resultado."""
        try:
            ok, reason = should_admit(
                self.store, person, embedding, sharpness, face_side, self.cfg,
                bootstrap=bootstrap, secure=secure)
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
                                       source=source)
            else:
                self.store.add(person, [embedding], [sharpness], [None],
                               sources=[source])
        except Exception:  # noqa: BLE001 — la galería se reintenta en la próxima
            pass

    def _handle(self, candidate, img, face, idx: int) -> None:
        embedding = getattr(face, "embedding", None)
        if embedding is None:
            return
        self.faces += 1
        from motor.core.quality import face_sharpness, face_sharpness_norm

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

        ts = float(candidate.frame_ts or self.clock())
        obs = Observation(
            embedding=embedding,
            sharpness=sharpness,
            det_score=float(getattr(face, "det_score", 1.0) or 0.0),
            face_side=float(side),
            pose=None,
            ts=ts,
            key=f"{candidate.event_id}:{candidate.frame_idx}:{idx}",
            camera_id=str(candidate.camera_id),
            sharpness_norm=sharpness_norm,
        )
        camera_id = str(candidate.camera_id)
        frame_idx = int(candidate.frame_idx)
        tid = self._track_for(camera_id, bbox, frame_idx, ts)
        decision = self.identity.decide(
            obs, local_id=int(candidate.local_id),
            camera_id=camera_id,
            session_key=f"{int(candidate.local_id)}:{camera_id}:{tid}",
        )

        if decision.action == DISCARD:
            self.discarded += 1
            return
        if decision.action == DEFER:
            self.deferred += 1
            return

        person = decision.person
        if not person:
            return

        # Publicar la evidencia (un único camino para match y provisional).
        key = f"{candidate.event_id}:{candidate.frame_idx}:{idx}"
        crop = self.encode(self._display_crop(img, face, bbox))
        status = "error"
        if self.sink is not None:
            status = self.sink.apply({
                "key": key,
                "generation": self.generation,
                "event_id": candidate.event_id,
                "camera_id": candidate.camera_id,
                "local_id": candidate.local_id,
                "verdict": decision.action,
                "person": person,
                "crop": crop,
                "bbox": list(bbox),
                "ts": candidate.frame_ts,
                "foto_id": uuid.uuid4().hex[:10],
            })
        if status != "applied":
            return

        # Refuerzo de la galería: el embedding con el que se decidió pasa a ser
        # plantilla de la identidad SOLO si supera las guardas de admisión
        # (tamaño/nitidez/duplicado/coseno/margen/tope). Antes cada decisión
        # reinyectaba el embedding idéntico hasta el tope de 500.
        try:
            secure_score = float(decision.score) >= float(
                self.identity.secure_threshold())
        except Exception:  # noqa: BLE001 — sin umbral no se relaja la admisión
            secure_score = False
        self._admit(
            person, embedding, sharpness, side,
            bootstrap=(decision.action == PROVISIONAL),
            secure=secure_score,
            camera_id=camera_id, frame_idx=frame_idx,
        )

        if decision.action == MATCH:
            self.matches += 1
        elif decision.action == PROVISIONAL:
            self.provisional += 1
            self._enqueue_consolidation(person)
        elif decision.action == REINFORCE:
            self.reinforced += 1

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
        while not stop.is_set():
            n = self.process_once()
            if n == 0:
                time.sleep(self.idle_sleep)

    def stats(self) -> dict:
        return {
            "processed": self.processed,
            "faces": self.faces,
            "matches": self.matches,
            "provisional": self.provisional,
            "reinforced": self.reinforced,
            "deferred": self.deferred,
            "discarded": self.discarded,
            "errors": self.errors,
            "low_calls": self.low_calls,
            "high_calls": self.high_calls,
            "escalated": self.escalated,
            "low_negatives": self.low_negatives,
            "admitted": self.admitted,
            "admission_skipped": self.admission_skipped,
            "admission_reasons": dict(self.admission_reasons),
            "pending": self.broker.pending(),
            "identity": self.identity.stats(),
        }
