"""Comparador de ejecuciones y contra referencia.

Partes deterministas comparadas: samples.jsonl, events.jsonl y consumers/*.json.
Campos volátiles EXCLUIDOS (y por qué):
  manifest.run_id / mode / replay_of / diagnostic   identifican la ejecución, no el resultado
  metrics.json                                       tiempos de pared y consumo (diagnóstico)
  diagnostics.json: stage_time_ns                    tiempos de CPU
Nunca se excluyen: tiempos de evento, calidad, procedencia, pista, motivo de cierre, resultado.
"""
from __future__ import annotations

import json
import os
from typing import Iterable

from josvision import RunReader

from .reference import reference_for
from .synthetic import ScenarioSpec

VOLATILE_DIAG = {"stage_time_ns"}


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _lines(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def _walk(a, b, path, out):
    if type(a) != type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        out.append(f"{path}: tipo {type(a).__name__} != {type(b).__name__}")
    elif isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: presente solo en {'A' if k in a else 'B'}")
            else:
                _walk(a[k], b[k], f"{path}.{k}", out)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}: longitud {len(a)} != {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            _walk(x, y, f"{path}[{i}]", out)
    elif a != b:
        out.append(f"{path}: {a!r} != {b!r}")


def compare_runs(dir_a: str, dir_b: str, *, check_provenance_origin: bool = True) -> list:
    """Devuelve la lista de discrepancias (vacía = equivalentes)."""
    RunReader(dir_a)
    RunReader(dir_b)
    diffs: list = []
    for name in ("samples.jsonl", "events.jsonl"):
        _walk(_lines(os.path.join(dir_a, name)), _lines(os.path.join(dir_b, name)), name, diffs)
    ca, cb = os.path.join(dir_a, "consumers"), os.path.join(dir_b, "consumers")
    na = set(os.listdir(ca)) if os.path.isdir(ca) else set()
    nb = set(os.listdir(cb)) if os.path.isdir(cb) else set()
    if na != nb:
        diffs.append(f"consumers: {sorted(na ^ nb)} solo en uno")
    for n in sorted(na & nb):
        _walk(_load(os.path.join(ca, n)), _load(os.path.join(cb, n)), f"consumers/{n}", diffs)
    da = _load(os.path.join(dir_a, "diagnostics.json"))
    db = _load(os.path.join(dir_b, "diagnostics.json"))
    for k in VOLATILE_DIAG:
        da.pop(k, None), db.pop(k, None)
    for k in ("stage_time_ns",):
        da.get("stage_time_ns"), db.get("stage_time_ns")
    _walk(da, db, "diagnostics", diffs)
    ma, mb = _load(os.path.join(dir_a, "manifest.json")), _load(os.path.join(dir_b, "manifest.json"))
    if check_provenance_origin:
        _walk(ma["source"], mb["source"], "manifest.source", diffs)
    _walk(ma["config"], mb["config"], "manifest.config", diffs)
    return diffs


def compare_to_reference(run_dir: str, spec: ScenarioSpec, tol_us: int = 0) -> list:
    """Compara los episodios de la ejecución con el oráculo independiente del escenario."""
    expected = reference_for(spec)
    eps: dict = {}
    for e in RunReader(run_dir).iter_events():
        d = eps.setdefault(e.event_id, {"type": e.type, "side": e.attrs.get("side")})
        if e.phase == "confirmed":
            d.update(start_ms=e.start_us / 1000, confirmed_at_ms=e.at_us / 1000, start_observed=e.start_observed)
        else:
            d.update(end_ms=None if e.end_us is None else e.end_us / 1000, closed_at_ms=e.at_us / 1000,
                     end_observed=e.end_observed)
    got = sorted(eps.values(), key=lambda e: (e["start_ms"], e["type"], e["side"]))
    out = []
    if len(got) != len(expected):
        out.append(f"nº de episodios {len(got)} != esperado {len(expected)}")
    for i, (g, x) in enumerate(zip(got, expected)):
        for k in ("type", "side", "start_ms", "confirmed_at_ms", "end_ms", "closed_at_ms", "start_observed", "end_observed"):
            gv, xv = g.get(k), x.get(k)
            if isinstance(gv, float) and isinstance(xv, (int, float)):
                bad = abs(gv - xv) * 1000 > tol_us
            else:
                bad = gv != xv
            if bad:
                out.append(f"episodio {i} {x['type']}/{x['side']}: {k} obtenido={gv!r} esperado={xv!r}")
    return out
