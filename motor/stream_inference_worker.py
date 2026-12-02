"""Consumidor de inferencia del pipeline de stream.

Cierra el circuito: toma candidatos del broker, decodifica el fotograma del
búfer, detecta caras, decide identidad con `ClassificationEngine` y:

- si es un `match` confirmado → publica la foto con `PublicationSink`
  (idempotente por candidato/cara);
- si no → registra/actualiza una tarjeta de revisión deduplicada;
- en ambos casos, libera el fotograma del búfer.

Todo lo pesado (modelo, OpenCV) se inyecta o se importa perezosamente para poder
testear sin RTSP ni modelos.
"""
from __future__ import annotations

import os
import time
import uuid

from motor.core.classification_engine import ClassificationEngine, DecisionInput
from motor.core.matching import top_scores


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
        name = f"{d.get('event_id', 'evt')}_{uuid.uuid4().hex[:10]}.jpg"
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
        self.review_store = review_store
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
        self.reviews = 0
        self.errors = 0
        self.low_calls = 0
        self.high_calls = 0
        self.escalated = 0
        self.low_negatives = 0
        self._negativas: dict[str, int] = {}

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

    def _handle(self, candidate, img, face, idx: int) -> None:
        embedding = getattr(face, "embedding", None)
        if embedding is None:
            return
        self.faces += 1
        decision = ClassificationEngine(self.store, self.cfg).decide(
            DecisionInput(embeddings=[embedding])
        )
        result = decision.result
        key = f"{candidate.event_id}:{candidate.frame_idx}:{idx}"
        crop = self.encode(self.crop(img, face))

        if result.verdict == "match" and result.person and self.sink is not None:
            status = self.sink.apply({
                "key": key,
                "generation": self.generation,
                "event_id": candidate.event_id,
                "camera_id": candidate.camera_id,
                "local_id": candidate.local_id,
                "verdict": result.verdict,
                "person": result.person,
                "crop": crop,
                "bbox": list(face.bbox),
                "ts": candidate.frame_ts,
            })
            if status == "applied":
                self.matches += 1
            return

        if self.review_store is not None:
            name = self._write_review(candidate, idx, crop)
            self.review_store.upsert({
                "local_id": candidate.local_id,
                "camera_id": candidate.camera_id,
                "file": name,
                "ts": candidate.frame_ts,
                "quality": float(getattr(face, "det_score", 0.0) or 0.0),
                "embedding": [float(v) for v in embedding],
                "reason": result.verdict,
                "candidates": top_scores(decision.face_scores, n=5),
            })
            self.reviews += 1

    def _write_review(self, candidate, idx: int, crop: bytes) -> str:
        out_dir = os.path.join(self.review_root, "motor", "revision",
                               str(candidate.local_id), str(candidate.camera_id))
        os.makedirs(out_dir, exist_ok=True)
        name = f"{candidate.event_id}_{candidate.frame_idx}_{idx}_{uuid.uuid4().hex[:8]}.jpg"
        with open(os.path.join(out_dir, name), "wb") as fh:
            fh.write(crop)
        return name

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
            "reviews": self.reviews,
            "errors": self.errors,
            "low_calls": self.low_calls,
            "high_calls": self.high_calls,
            "escalated": self.escalated,
            "low_negatives": self.low_negatives,
            "pending": self.broker.pending(),
        }
