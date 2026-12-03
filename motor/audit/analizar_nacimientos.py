"""Auditoría read-only de los nacimientos de identidad del pipeline de stream.

Motivo (2026-12-03): el clasificador creaba una identidad nueva por cada
aparición de la misma persona. La medición demostró que la mayoría de esos
nacimientos ya tenían un `match` claro contra una identidad existente y se
descartaban solo porque la cara medía menos de `identity_match_min_side`.

Qué mide este script, sin escribir nada:

- Reconstruye la galería en orden de alta y calcula, para cada persona, el
  mejor (`s1`) y el segundo (`s2`) score contra la galería que existía en el
  momento de nacer (proxy: centroide de sus encodings, umbrales `centroid_*`).
- Clasifica cada nacimiento:
    `bootstrap`      primera persona de la galería;
    `match_seguro`   debió ser match (s1 >= secure);
    `match_margen`   debió ser match por margen (s1-s2 >= margin);
    `uncertain`      s1 en banda de match pero sin margen;
    `new`            s1 por debajo del umbral de match.
- Mide la distribución de nitidez almacenada (la varianza del Laplaciano, que
  en producción resultó estar en otra escala que los umbrales 25/60).

Uso::

    python -m motor.audit.analizar_nacimientos --ruta /root/reconocimientoFacial \\
        --local-id 1 [--ledger motor/stream_published/1.jsonl] [--json salida.json]

Solo lectura: abre el pickle directamente y nunca crea el `.lock` del store.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pickle
from dataclasses import dataclass, field

import numpy as np

MATCH_SECURE = "match_seguro"
MATCH_MARGIN = "match_margen"
UNCERTAIN = "uncertain"
NEW = "new"
BOOTSTRAP = "bootstrap"


def _unit(mat) -> np.ndarray:
    a = np.asarray(mat, dtype=np.float32)
    if a.ndim == 1:
        a = a[None, :]
    return a / np.linalg.norm(a, axis=-1, keepdims=True)


def _centroid(encodings, qualities=None) -> np.ndarray | None:
    if encodings is None or len(encodings) == 0:
        return None
    g = _unit(encodings)
    if qualities is not None:
        q = np.clip(np.asarray(qualities, dtype=np.float32).reshape(-1), 0.0, None)
        if q.shape[0] == g.shape[0] and float(q.sum()) > 0:
            c = (g * (q / q.sum())[:, None]).sum(axis=0)
            n = float(np.linalg.norm(c))
            return c / n if n > 1e-12 else None
    c = g.mean(axis=0)
    n = float(np.linalg.norm(c))
    return c / n if n > 1e-12 else None


def load_store(path: str) -> dict:
    """Carga el pickle de galería sin tocar el `.lock` ni escribir nada."""
    with open(path, "rb") as fh:
        data = pickle.load(fh)
    return data.get("persons", data)


def birth_order(persons: dict) -> list[str]:
    def key(cod: str) -> tuple:
        p = persons[cod] or {}
        added = p.get("added_at") or [0.0]
        return (float(added[0] or 0.0), cod)

    return sorted(persons, key=key)


def classify(s1: float, s2: float, *, match: float, secure: float,
             margin: float) -> str:
    if s1 >= secure:
        return MATCH_SECURE
    if s1 >= match and (s1 - s2) >= margin:
        return MATCH_MARGIN
    if s1 >= match:
        return UNCERTAIN
    return NEW


@dataclass
class BirthRow:
    person: str
    s1: float = 0.0
    s2: float = 0.0
    verdict: str = BOOTSTRAP
    best: str | None = None
    encodings: int = 0
    sharpness: float = 0.0


@dataclass
class Report:
    persons: int = 0
    encodings: int = 0
    verdicts: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    sharpness: dict = field(default_factory=dict)
    one_encoding_persons: int = 0

    def as_dict(self) -> dict:
        return {
            "persons": self.persons,
            "encodings": self.encodings,
            "verdicts": dict(self.verdicts),
            "one_encoding_persons": self.one_encoding_persons,
            "sharpness": dict(self.sharpness),
            "rows": [r.__dict__ for r in self.rows],
        }


def analyze(persons: dict, *, match: float = 0.40, secure: float = 0.52,
            margin: float = 0.05) -> Report:
    """Recorre la galería en orden de alta y clasifica cada nacimiento."""
    rep = Report(persons=len(persons))
    cents: dict[str, np.ndarray] = {}
    n_enc = 0
    sharp: list[float] = []
    for cod in birth_order(persons):
        p = persons[cod] or {}
        encs = p.get("encodings") or []
        n_enc += len(encs)
        sharp += [float(q) for q in (p.get("quality") or [])]
        row = BirthRow(person=cod, encodings=len(encs))
        if encs:
            q = _unit(encs[0])[0]
            scored = sorted(((float(q @ c), o) for o, c in cents.items()),
                            reverse=True)
            if scored:
                row.s1 = scored[0][0]
                row.best = scored[0][1]
                row.s2 = scored[1][0] if len(scored) > 1 else 0.0
                row.verdict = classify(row.s1, row.s2, match=match,
                                       secure=secure, margin=margin)
            else:
                row.verdict = BOOTSTRAP
        rep.verdicts[row.verdict] = rep.verdicts.get(row.verdict, 0) + 1
        if p.get("quality"):
            row.sharpness = float(p["quality"][0])
        c = _centroid(encs, p.get("quality"))
        if c is not None:
            cents[cod] = c
        rep.rows.append(row)
    rep.encodings = n_enc
    rep.one_encoding_persons = sum(1 for r in rep.rows if r.encodings == 1)
    if sharp:
        arr = np.asarray(sharp, dtype=np.float32)
        rep.sharpness = {
            "n": int(arr.size),
            "min": float(arr.min()),
            "p10": float(np.percentile(arr, 10)),
            "p50": float(np.percentile(arr, 50)),
            "p90": float(np.percentile(arr, 90)),
        }
    return rep


def ledger_summary(path: str) -> dict:
    """Veredictos publicados (match/provisional/reinforce) del ledger."""
    out: dict = {"rows": 0, "verdicts": {}, "persons_once": 0}
    if not os.path.exists(path):
        return out
    per_person: collections.Counter = collections.Counter()
    verdicts: collections.Counter = collections.Counter()
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            out["rows"] += 1
            verdicts[rec.get("verdict", "?")] += 1
            per_person[rec.get("person") or "?"] += 1
    out["verdicts"] = dict(verdicts)
    out["persons_once"] = sum(1 for v in per_person.values() if v == 1)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..")))
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--store", default=None,
                    help="face_enc_v2 (por defecto bajo --ruta/motor/bbdd_reconocimiento)")
    ap.add_argument("--ledger", default=None,
                    help="stream_published/<local>.jsonl (opcional)")
    ap.add_argument("--json", default=None, help="escribir el informe completo aquí")
    ap.add_argument("--match", type=float, default=0.40)
    ap.add_argument("--secure", type=float, default=0.52)
    ap.add_argument("--margin", type=float, default=0.05)
    args = ap.parse_args(argv)

    store_path = args.store or os.path.join(
        args.ruta, "motor", "bbdd_reconocimiento", str(args.local_id), "face_enc_v2")
    ledger = args.ledger or os.path.join(
        args.ruta, "motor", "stream_published", f"{args.local_id}.jsonl")
    if not os.path.exists(store_path):
        print(f"ERROR: no existe la galería {store_path}")
        return 2

    persons = load_store(store_path)
    rep = analyze(persons, match=args.match, secure=args.secure, margin=args.margin)
    led = ledger_summary(ledger)
    doc = {"store": store_path, "gallery": rep.as_dict(), "ledger": led}

    print(f"galería: {rep.persons} personas, {rep.encodings} encodings, "
          f"{rep.one_encoding_persons} con un único encoding")
    print("nacimientos:", rep.verdicts)
    total = sum(rep.verdicts.values()) - rep.verdicts.get(BOOTSTRAP, 0)
    dup = rep.verdicts.get(MATCH_SECURE, 0) + rep.verdicts.get(MATCH_MARGIN, 0)
    if total > 0:
        print(f"nacimientos que debieron ser match: {dup}/{total} "
              f"({100.0 * dup / total:.1f} %)")
    if rep.sharpness:
        print("nitidez almacenada:", rep.sharpness)
    if led["rows"]:
        print("ledger:", led["verdicts"], "| personas con una sola publicación:",
              led["persons_once"])
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
        print("informe:", args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
