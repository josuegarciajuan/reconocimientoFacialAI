"""LAB05.1 · Referencia de coreografía como datos (sin tocar código al cambiarla).

Validador propio (solo biblioteca estándar) del esquema ``josvision.choreo/1``: lado
anatómico obligatorio (nada de «either»), articulaciones existentes, amplitud declarada y
ventanas en pulsos sin solapamiento.
"""
from __future__ import annotations

import json

from josvision import JOINTS

SIDES = ("left", "right", "both")


def validate_choreo(doc) -> list:
    """Devuelve lista de errores (vacía = coreografía válida)."""
    errs = []
    if not isinstance(doc, dict):
        return ["la coreografía debe ser un objeto"]
    if doc.get("schema") != "josvision.choreo/1":
        errs.append("schema debe ser 'josvision.choreo/1'")
    if not isinstance(doc.get("name"), str) or not doc.get("name"):
        errs.append("falta name")
    bpm = doc.get("bpm")
    if isinstance(bpm, bool) or not isinstance(bpm, (int, float)) or bpm <= 0:
        errs.append("bpm debe ser un número > 0")
    bpw = doc.get("beats_per_window")
    if isinstance(bpw, bool) or not isinstance(bpw, int) or bpw < 1:
        errs.append("beats_per_window debe ser entero >= 1")
    movs = doc.get("movements")
    if not isinstance(movs, list) or not movs:
        errs.append("movements debe ser una lista no vacía")
        return errs
    ids, windows = set(), []
    for i, m in enumerate(movs):
        if not isinstance(m, dict):
            errs.append(f"movements[{i}] no es objeto")
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            errs.append(f"movements[{i}] sin id")
        elif mid in ids:
            errs.append(f"id duplicado: {mid}")
        else:
            ids.add(mid)
        side = m.get("side")
        if side not in SIDES:
            errs.append(f"movements[{i}] lado inválido o ambiguo: {side!r} (usa left/right/both)")
        joints = m.get("joints")
        if not isinstance(joints, list) or not joints:
            errs.append(f"movements[{i}] joints debe ser lista no vacía")
        else:
            for j in joints:
                if j not in JOINTS:
                    errs.append(f"movements[{i}] articulación inexistente: {j!r}")
        amp = m.get("amplitude")
        if not isinstance(amp, dict):
            errs.append(f"movements[{i}] falta amplitude")
        else:
            lo, hi = amp.get("min_rel"), amp.get("max_rel")
            if (isinstance(lo, bool) or not isinstance(lo, (int, float)) or lo < 0 or
                    isinstance(hi, bool) or not isinstance(hi, (int, float)) or hi <= 0 or
                    hi <= lo):
                errs.append(f"movements[{i}] amplitude inválida (0 <= min_rel < max_rel)")
        w = m.get("window_pulses")
        if (not isinstance(w, list) or len(w) != 2 or
                any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in w) or
                w[0] < 0 or w[1] <= w[0]):
            errs.append(f"movements[{i}] window_pulses inválida")
        else:
            for (a, b) in windows:
                if w[0] < b and a < w[1]:
                    errs.append(f"movements[{i}] window_pulses solapa con otra ventana")
                    break
            windows.append((w[0], w[1]))
    return errs


def load_choreo(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    errs = validate_choreo(doc)
    if errs:
        raise ValueError("coreografía inválida: " + "; ".join(errs))
    return doc


def beat_period_us(bpm: float) -> float:
    return 60_000_000.0 / float(bpm)


def movement_window_us(choreo: dict, movement: dict) -> tuple:
    """Ventana [inicio, fin) en µs desde el inicio de la coreografía según pulsos y BPM."""
    period = beat_period_us(choreo["bpm"])
    a, b = movement["window_pulses"]
    return int(round(a * period)), int(round(b * period))
