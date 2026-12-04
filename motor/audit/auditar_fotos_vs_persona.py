"""Auditoría de fotos publicadas vs. la persona que las aloja (SOLO LECTURA).

Re-embebe cada foto publicada (`admin/caras_procesadas/<foto_id>.jpg`) y la
compara con el centroide de la persona dueña de su estancia. Detecta:

  - fotos INFILTRADAS: se parecen mucho a OTRA persona y poco a la anfitriona;
  - tasa de infiltración global y por pose / verdict / escena (si el ledger
    guarda `foto_id` desde 2026-12-04).

Sirve de verificación tras cada captura y de banco de etiquetas para calibrar.

Uso:
    python -m motor.audit.auditar_fotos_vs_persona --ruta . --local-id 1
    ... --detalle --max 400
"""
from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys

import numpy as np

from motor.core.store import FaceStore


def _sql(q: str) -> list[list[str]]:
    out = subprocess.check_output(["mysql", "reconocimientofacial", "-N", "-e", q]).decode()
    return [l.split("\t") for l in out.strip().split("\n") if l]


def _unit(v):
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def _centroids(store: FaceStore) -> dict[int, tuple[np.ndarray, int]]:
    cod2pid = {b: int(a) for a, b in _sql("select id, cod_interno from personas")}
    out = {}
    for cod, pid in cod2pid.items():
        p = store.person(cod)
        if not p or not p.get("encodings"):
            continue
        c = np.mean([_unit(e) for e in p["encodings"]], axis=0)
        out[pid] = (_unit(c), len(p["encodings"]))
    return out


def _ledger_by_foto(path: str) -> dict[str, dict]:
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                fid = str(rec.get("foto_id") or "")
                if fid:
                    out[fid] = rec
    except OSError:
        pass
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--max", type=int, default=0, help="máximo de fotos a analizar (0=todas)")
    ap.add_argument("--detalle", action="store_true")
    args = ap.parse_args(argv)

    import cv2
    from motor.core.model import analyze

    store = FaceStore(f"{args.ruta}/motor/bbdd_reconocimiento/{args.local_id}/face_enc_v2")
    cents = _centroids(store)
    rows = _sql(
        "select f.id, e.persona_id, f.nombre_real_antesconversion, f.identificador_unico "
        "from fotos f join estancias e on e.id = f.estancia_id order by f.id")
    if args.max:
        rows = rows[-args.max:]
    ledger = _ledger_by_foto(
        f"{args.ruta}/motor/stream_published/{args.local_id}.jsonl")

    stat = collections.Counter()
    infiltradas = []
    for fid, pid, nom, uid in rows:
        fid, pid = int(fid), int(pid)
        img = cv2.imread(f"{args.ruta}/admin/caras_procesadas/{fid}.jpg")
        if img is None or pid not in cents:
            continue
        faces = analyze(img, det_size=(640, 640), min_score=0.3)
        if len(faces) != 1:
            stat["sin_cara_unica"] += 1
            continue
        e = faces[0].embedding
        own = float(cents[pid][0] @ e)
        otro = max(((float(c @ e), q) for q, (c, n) in cents.items()
                    if q != pid and n >= 3), default=(0.0, None))
        rec = ledger.get(uid) or {}
        stat["total"] += 1
        stat[f"verdict:{rec.get('verdict', '?')}"] += 1
        yaw = abs(float(rec.get("yaw") or faces[0].pose[0]))
        stat["frontal" if yaw <= 35 else ("oblicua" if yaw <= 60 else "perfil")] += 1
        if own < 0.30 and otro[0] >= 0.45:
            stat["infiltradas"] += 1
            stat[f"infiltradas_verdict:{rec.get('verdict', '?')}"] += 1
            infiltradas.append((fid, pid, own, otro, yaw, rec.get("verdict")))

    total = max(1, stat["total"])
    print(f"fotos analizadas: {stat['total']}  (sin cara única: {stat['sin_cara_unica']})")
    print(f"INFILTRADAS: {stat['infiltradas']} = {100 * stat['infiltradas'] / total:.1f} %")
    for k in sorted(stat):
        if k.startswith(("verdict:", "frontal", "oblicua", "perfil", "infiltradas_")):
            print(f"  {k:32s} {stat[k]}")
    if args.detalle:
        for fid, pid, own, otro, yaw, verdict in infiltradas:
            print(f"  foto {fid:5d} persona={pid} propio={own:.2f} "
                  f"otra({otro[1]})={otro[0]:.2f} yaw={yaw:.0f} verdict={verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
