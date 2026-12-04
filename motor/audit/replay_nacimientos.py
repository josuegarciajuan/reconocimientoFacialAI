"""Replay offline (SOLO LECTURA) de los nacimientos de identidad.

Reconstruye, para cada persona de la galería, el momento en que nació (el
encoding más antiguo) y puntúa ese primer embedding contra la galería que
existía ANTES (solo encodings con `added_at` menor). Aplica la política de
decisión vigente (`identity_service` + `matching`) y clasifica cada nacimiento:

  - `secure` / `match` : debió asignarse a una identidad existente.
  - `dup_group`        : el 2º candidato era otra copia del mismo individuo.
  - `uncertain`        : sin margen entre individuos distintos.
  - `new`              : sin candidato (nacimiento legítimo).

No escribe nada: pensado para validar un cambio antes de desplegarlo y para el
análisis posterior a una nueva captura.

Uso:
    python -m motor.audit.replay_nacimientos --ruta . --local-id 1
    python -m motor.audit.replay_nacimientos --ruta . --bank 58:PACO,54:PACO,...
"""
from __future__ import annotations

import argparse
import dataclasses
import sys

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService, Observation, pose_class
from motor.core.store import FaceStore


def _unit(v):
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


@dataclasses.dataclass
class Birth:
    cod: str
    ts: float
    verdict: str
    best: float
    second: float
    best_cod: str | None
    second_cod: str | None
    dup_group: bool


def _centroid(encs):
    c = np.mean(np.stack([_unit(e) for e in encs]), axis=0)
    return _unit(c)


def replay(store: FaceStore, cfg: Config, bank: dict | None = None) -> dict:
    """Reaplica la decisión a cada nacimiento. Devuelve el informe."""
    persons = {}
    for cod in store.persons():
        p = store.person(cod)
        if not p or not p.get("encodings"):
            continue
        encs = [_unit(e) for e in p["encodings"]]
        added = p.get("added_at") or [0.0] * len(encs)
        persons[cod] = (encs, [float(t) for t in added])

    order = sorted(((min(t), cod) for cod, (_, t) in persons.items()))
    births: list[Birth] = []
    for ts, cod in order:
        encs, added = persons[cod]
        k = int(np.argmin(added))
        q = encs[k]
        scores = {}
        for other, (oencs, oadded) in persons.items():
            if other == cod:
                continue
            prior = [e for e, t in zip(oencs, oadded) if t < ts]
            if not prior:
                continue
            scores[other] = float(np.dot(_centroid(prior), q))
        if not scores:
            births.append(Birth(cod, ts, "new", 0.0, 0.0, None, None, False))
            continue
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        best_cod, s1 = ranked[0]
        second_cod, s2 = ranked[1] if len(ranked) > 1 else (None, 0.0)

        mode = str(getattr(cfg, "identity_score_mode", "centroid")).lower()
        if mode == "max":
            th, secure, margin = cfg.match_threshold, cfg.secure_threshold, cfg.margin
        else:
            th = cfg.centroid_match_threshold
            secure = max(cfg.centroid_secure_threshold, th + 0.03)
            margin = cfg.centroid_margin

        verdict = "new"
        if s1 >= secure:
            verdict = "secure"
        elif s1 >= th and (s1 - s2) >= margin:
            verdict = "match"
        elif s1 >= th:
            verdict = "uncertain"
        dup = False
        if verdict == "uncertain" and bool(getattr(cfg, "identity_dup_group", True)):
            from motor.core.matching import same_individual
            if same_individual(store, best_cod, second_cod,
                               cos=cfg.identity_dup_group_cos):
                verdict, dup = "dup_group", True
        births.append(Birth(cod, ts, verdict, s1, s2, best_cod, second_cod, dup))

    counts: dict[str, int] = {}
    for b in births:
        counts[b.verdict] = counts.get(b.verdict, 0) + 1
    report = {"births": len(births), "counts": counts, "details": births}

    if bank:
        # Con un banco etiquetado (id_persona:INDIVIDUO) evalúa aciertos y
        # fusiones de individuos DISTINTOS (lo que nunca debe pasar).
        rows = []
        for b in births:
            g_best = bank.get(b.best_cod)
            g_me = bank.get(b.cod)
            if g_me is None:
                continue
            rows.append({
                "cod": b.cod, "verdict": b.verdict, "same": g_best == g_me,
                "best": b.best_cod, "cross": (b.verdict in ("secure", "match",
                                                            "dup_group")
                                              and g_best is not None
                                              and g_best != g_me),
            })
        report["bank"] = {
            "evaluated": len(rows),
            "same_individual_matched": sum(1 for r in rows if r["same"] and r["verdict"] in
                                           ("secure", "match", "dup_group")),
            "cross_individual_merges": sum(1 for r in rows if r["cross"]),
            "rows": rows,
        }
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--bank", default="",
                    help="id_persona:GRUPO,... (etiquetas para evaluar aciertos)")
    ap.add_argument("--details", action="store_true")
    args = ap.parse_args(argv)

    store = FaceStore(f"{args.ruta}/motor/bbdd_reconocimiento/{args.local_id}/face_enc_v2")
    cfg = Config.from_env(args.ruta)
    bank = {}
    if args.bank:
        import subprocess
        out = subprocess.check_output(
            ["mysql", "reconocimientofacial", "-N", "-e",
             "select id, cod_interno from personas"]).decode()
        id2cod = {str(a): b for a, b in (l.split("\t") for l in out.strip().split("\n") if l)}
        for item in args.bank.split(","):
            pid, group = item.split(":")
            bank[id2cod.get(pid.strip())] = group.strip()

    rep = replay(store, cfg, bank or None)
    print(f"Nacimientos analizados: {rep['births']}")
    for k, v in sorted(rep["counts"].items(), key=lambda kv: -kv[1]):
        print(f"  {k:10s} {v}")
    if "bank" in rep:
        b = rep["bank"]
        print(f"\nBanco etiquetado: {b['evaluated']} nacimientos")
        print(f"  mismo individuo resuelto como match: {b['same_individual_matched']}")
        print(f"  fusiones de individuos DISTINTOS (debe ser 0): {b['cross_individual_merges']}")
        if args.details:
            for r in b["rows"]:
                print("   ", r)
    if args.details:
        for d in rep["details"]:
            print(f"  {d.cod} {d.verdict:10s} s1={d.best:.2f} s2={d.second:.2f} "
                  f"best={d.best_cod} second={d.second_cod} dup={d.dup_group}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
