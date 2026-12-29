"""Replay de pases sobre los clips de evidencia (SOLO LECTURA de producción).

Reprocesa los clips reales con el código del clasificador y una COPIA de la
galería en `/tmp`, para medir recall de pases sin esperar horas de captura.

Diseñado para ser rápido: pocos fotogramas por clip (2 por defecto), detección
1280 solo cuando 640 no ve cara, y límite de clips. La primera versión agotaba
el tiempo por muestrear 8 fotogramas a 1280 en 60 clips.

Uso:
    python -m motor.audit.replay_pases --ruta . --local-id 1 --max-clips 20
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import shutil
import sys

import numpy as np


def _copiar_store(ruta: str, local_id: str) -> str:
    dst_dir = "/tmp/rf_replay"
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, f"face_enc_v2_{local_id}")
    src = f"{ruta}/motor/bbdd_reconocimiento/{local_id}/face_enc_v2"
    if os.path.exists(dst):
        os.remove(dst)
    if os.path.exists(src):
        shutil.copy(src, dst)
    return dst


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--max-clips", type=int, default=20)
    ap.add_argument("--frames", type=int, default=2)
    args = ap.parse_args(argv)

    import cv2

    from motor.core.config import Config
    from motor.core.identity_service import AutonomousIdentityService
    from motor.core.model import analyze
    from motor.core.pipeline_contracts import FrameCandidate
    from motor.core.store import FaceStore
    from motor.stream_inference_worker import InferenceWorker

    cfg = Config.from_env(args.ruta)
    cfg.consolidation_enqueue = False
    store = FaceStore(_copiar_store(args.ruta, args.local_id))
    led_path = f"{args.ruta}/motor/stream_published/{args.local_id}.jsonl"
    publicado = set()
    try:
        with open(led_path, encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                if r.get("verdict") in ("match", "provisional", "reinforce"):
                    publicado.add(r.get("event_id"))
    except (OSError, json.JSONDecodeError):
        pass

    metadatos = []
    for j in glob.glob(f"{args.ruta}/motor/stream_clips/{args.local_id}/*/*.json"):
        try:
            m = json.load(open(j, encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if "face" in (m.get("reasons") or []):
            metadatos.append(m)
    metadatos.sort(key=lambda m: m.get("created") or 0, reverse=True)
    metadatos = metadatos[:args.max_clips]
    print(f"clips con cara: {len(metadatos)}")

    class _Broker:
        def __init__(self, items): self.items = list(items)
        def pop(self): return self.items.pop(0) if self.items else None
        def pending(self): return len(self.items)

    class _Sup:
        def complete_with(self, release, candidate): release(candidate)

    class _Sink:
        def __init__(self): self.calls = []; self.identified = False
        def apply(self, d):
            self.calls.append(d)
            if d.get("person"):
                self.identified = True
            return "applied"

    res = collections.Counter()
    perdidos = []
    for m in metadatos:
        path = f"{args.ruta}/motor/stream_clips/{args.local_id}/{m['camera_id']}/{m['clip_id']}.mp4"
        cap = cv2.VideoCapture(path)
        frames = []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(f)
        cap.release()
        if not frames:
            continue
        idxs = sorted(set(np.linspace(0, len(frames) - 1,
                                      min(args.frames, len(frames))).astype(int)))
        key = m["event_id"]
        broker = _Broker([
            FrameCandidate(candidate_id=f"{key}:{i}", event_id=key, local_id=1,
                           camera_id=m["camera_id"], frame_idx=int(i),
                           frame_ts=int(key.split("-")[1]) / 1000.0 + i / 12.0,
                           bucket_idx=0) for i in idxs])
        sink = _Sink()
        svc = AutonomousIdentityService(store, cfg)
        worker = InferenceWorker(
            broker=broker, supervisor=_Sup(),
            buffer_for=lambda c: type(
                "F", (), {"jpeg": str(int(c.frame_idx)).encode()})(),
            release=lambda c: None, store=store, cfg=cfg, sink=sink,
            identity=svc, generation="replay", local_id=1,
            review_root=args.ruta,
            analyze_fn=lambda img: analyze(img, det_size=(1280, 1280), min_score=0.3),
            # Cada candidato usa SU fotograma real (no siempre idxs[0]).
            decode_fn=lambda j: frames[int(j.decode())],
            crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c")
        while worker.process_once() or broker.pending():
            pass
        publicado_replay = bool(sink.identified)
        res["clips"] += 1
        res["publicados"] += int(publicado_replay)
        res["en_produccion"] += int(key in publicado)
        if publicado_replay and key not in publicado:
            res["recuperados"] += 1
        if not publicado_replay:
            perdidos.append((key, dict(svc.stats().get("defer_reasons") or {}),
                             dict(svc.stats().get("discard_reasons") or {})))
    print(json.dumps(dict(res), indent=1))
    if perdidos:
        print("clips que siguen sin publicar en el replay:")
        for k, d, x in perdidos[:15]:
            print(f"  {k} defer={d} discard={x}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
