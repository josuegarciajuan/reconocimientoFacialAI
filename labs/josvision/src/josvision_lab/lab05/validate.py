"""LAB05.4 · Validación de la secuencia contra anotaciones independientes por componente.

* Emparejamiento 1:1 por gesto (identificador estable en la anotación).
* Los gestos marcados como ambiguos NO se puntúan (se cuentan aparte).
* Se informa la proporción sin evaluar; un sistema que siempre se abstiene no aprueba.
"""
from __future__ import annotations

COMPONENTS = ("shape", "amplitude", "rhythm")


def evaluate_sequence(engine_results, annotations, *, components=COMPONENTS) -> dict:
    """``engine_results``: dict id -> ``{"shape_ok": bool|None, ...}`` o lista con ``id``.

    ``annotations``: dict id -> ``{"shape_ok": bool, ..., "ambiguous": bool}``.
    """
    if isinstance(engine_results, list):
        engine = {r["id"]: r for r in engine_results}
    else:
        engine = dict(engine_results or {})
    ann = dict(annotations or {})
    per = {c: {"evaluated": 0, "agreements": 0, "agreement": None} for c in components}
    ambiguous, missing_engine, extras = [], [], []
    gestures = 0
    for gid, a in sorted(ann.items()):
        gestures += 1
        if a.get("ambiguous"):
            ambiguous.append(gid)
            continue
        e = engine.get(gid)
        if e is None:
            missing_engine.append(gid)
            continue
        for c in components:
            truth = a.get(f"{c}_ok")
            got = e.get(f"{c}_ok")
            if truth is None or got is None:
                continue
            per[c]["evaluated"] += 1
            if bool(got) == bool(truth):
                per[c]["agreements"] += 1
    extras = sorted(set(engine) - set(ann))
    for c in components:
        ev = per[c]["evaluated"]
        per[c]["agreement"] = round(per[c]["agreements"] / ev, 4) if ev else None
    scored = gestures - len(ambiguous)
    unevaluated = len(ambiguous) + len(missing_engine)
    total_evaluated = sum(per[c]["evaluated"] for c in components)
    return {"gestures": gestures, "scored": scored, "ambiguous": ambiguous,
            "missing_engine": missing_engine, "extras": extras,
            "unevaluated_ratio": round(unevaluated / gestures, 4) if gestures else None,
            "per_component": per,
            "always_abstains": bool(gestures and total_evaluated == 0)}
