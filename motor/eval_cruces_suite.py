#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Suite sintética de evaluación del detector de cruces — motor/eval_cruces_suite.py

Ejecuta `CrossingEngine` sobre secuencias sintéticas (`motor/tests/synth_cruces.py`)
y compara los cruces detectados con los esperados. Sirve como línea base y para
validar el dedup espacial (`RF_CRUCE_DEDUP_MODE=spatial`).

Uso:
    python3 motor/eval_cruces_suite.py --mode time --baseline
    python3 motor/eval_cruces_suite.py --mode spatial
    python3 motor/eval_cruces_suite.py --mode both --baseline

- `--mode time`    : configuración histórica (falla los casos de 2 personas).
- `--mode spatial` : dedup espacial + ventana adaptativa (debe pasar los casos
                     separados; el caso "pegados" es solo informativo).
- `--baseline`     : imprime el informe pero devuelve siempre exit code 0
                     (útil para documentar la línea base actual).

Escala sintética: 200 px del lienzo = 1 m. Resolución de trabajo 750×562
(espacio canónico del lienzo). Siluetas 40×80 px, velocidad 0,75 m/s.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.cruces import CrossingConfig, CrossingEngine, Line  # noqa: E402
from motor.tests.synth_cruces import (  # noqa: E402
    Person,
    iter_sequence,
    person_crossing_line,
)

FPS_LIST = (1, 2, 3, 8)
PIXELS_PER_METER = 200.0
SPEED = 150.0            # 0.75 m/s (margen para fps bajos en frames de 750 px)
CROSS_T = 1.2

LINE = Line(375.0, 120.0, 375.0, 440.0, "L1")


@dataclass
class Case:
    name: str
    people: list[Person]
    expected: int | None                 # None = informativo (no asserta)
    expected_dirs: dict[int, int] | None = None
    flash: tuple[float, float, float] | None = None
    duration_s: float = 3.0
    description: str = ""


def _fragmented_body() -> list[Person]:
    """Un cuerpo partido en 2 blobs cercanos (apilados, gap ~5 px)."""
    return [
        person_crossing_line(LINE, lane_px=-17.0, cross_t=CROSS_T, speed=SPEED,
                             direction=1, width=40.0, height=29.0),
        person_crossing_line(LINE, lane_px=+17.0, cross_t=CROSS_T, speed=SPEED,
                             direction=1, width=40.0, height=29.0),
    ]


def _static_oscillating() -> list[Person]:
    """Persona parada junto a la línea oscilando ±12 px sin cruzar."""
    return [Person(
        LINE.x1 + 40.0, (LINE.y1 + LINE.y2) / 2.0, 0.0, 0.0,
        width=40.0, height=80.0, osc_amp=12.0, osc_hz=1.0,
    )]


def build_cases() -> list[Case]:
    half_len = ((LINE.x2 - LINE.x1) ** 2 + (LINE.y2 - LINE.y1) ** 2) ** 0.5 / 2.0
    return [
        Case(
            "1_persona",
            [person_crossing_line(LINE, lane_px=0.0, cross_t=CROSS_T, speed=SPEED)],
            expected=1,
            description="1 persona -> 1 cruce",
        ),
        Case(
            "2_1m_simultaneas",
            [person_crossing_line(LINE, lane_px=-0.5 * PIXELS_PER_METER,
                                  cross_t=CROSS_T, speed=SPEED),
             person_crossing_line(LINE, lane_px=+0.5 * PIXELS_PER_METER,
                                  cross_t=CROSS_T, speed=SPEED)],
            expected=2,
            description="2 personas separadas lateralmente 1 m, simultáneas -> 2",
        ),
        Case(
            "2_0.5m_simultaneas",
            [person_crossing_line(LINE, lane_px=-0.25 * PIXELS_PER_METER,
                                  cross_t=CROSS_T, speed=SPEED),
             person_crossing_line(LINE, lane_px=+0.25 * PIXELS_PER_METER,
                                  cross_t=CROSS_T, speed=SPEED)],
            expected=2,
            description="2 personas separadas lateralmente 0,5 m, simultáneas -> 2",
        ),
        Case(
            "2_0.5s_mismo_carril",
            [person_crossing_line(LINE, lane_px=0.0, cross_t=CROSS_T, speed=SPEED),
             person_crossing_line(LINE, lane_px=0.0, cross_t=CROSS_T + 0.5,
                                  speed=SPEED, value=190)],
            expected=2,
            description="2 personas separadas ~0,5 s en el tiempo, mismo carril -> 2",
        ),
        Case(
            "2_sentidos_opuestos",
            [person_crossing_line(LINE, lane_px=-0.5 * PIXELS_PER_METER,
                                  cross_t=CROSS_T, speed=SPEED, direction=1),
             person_crossing_line(LINE, lane_px=+0.5 * PIXELS_PER_METER,
                                  cross_t=CROSS_T, speed=SPEED, direction=-1)],
            expected=2,
            expected_dirs={1: 1, 2: 1},
            description="2 personas en sentidos opuestos simultáneas -> 1 por dirección",
        ),
        Case(
            "parada_oscilando",
            _static_oscillating(),
            expected=0,
            description="persona parada junto a la línea oscilando -> 0",
        ),
        Case(
            "fragmento_2_blobs",
            _fragmented_body(),
            expected=1,
            description="silueta fragmentada (2 blobs cercanos) -> 1",
        ),
        Case(
            "flash_global",
            [],
            expected=0,
            flash=(0.4, 0.8, 110.0),
            description="flash de luz global -> 0",
        ),
        Case(
            "fuera_segmento",
            [person_crossing_line(LINE, lane_px=half_len + 80.0,
                                  cross_t=CROSS_T, speed=SPEED)],
            expected=0,
            description="paso fuera del segmento dibujado -> 0",
        ),
        Case(
            "pegados_hombro_hombro",
            [person_crossing_line(LINE, lane_px=-30.0, cross_t=CROSS_T, speed=SPEED,
                                  shape="ellipse"),
             person_crossing_line(LINE, lane_px=+30.0, cross_t=CROSS_T, speed=SPEED,
                                  shape="ellipse", value=200)],
            expected=None,
            description="caso pegado (se fusionan en un blob) -> informativo / split 2",
        ),
        Case(
            "persona_ancha_sola",
            [person_crossing_line(LINE, lane_px=0.0, cross_t=CROSS_T, speed=SPEED,
                                  width=50.0, height=140.0, shape="ellipse")],
            expected=None,
            description="persona ancha sola -> informativo (1 con split; n con group)",
        ),
    ]


def run_case(case: Case, fps: float, dedup_mode: str, **cfg_overrides) -> dict:
    cfg = CrossingConfig(dedup_mode=dedup_mode, **cfg_overrides)
    engine = CrossingEngine([LINE], cfg)
    events = []
    for frame, ts in iter_sequence(
        LINE, case.people, fps=fps, duration_s=case.duration_s,
        warmup_s=2.0, noise=5.0, seed=17, flash=case.flash,
    ):
        events.extend(engine.process(frame, ts))
    total = len(events)
    dirs = {1: 0, 2: 0}
    for ev in events:
        dirs[int(ev.direction)] = dirs.get(int(ev.direction), 0) + 1
    return {
        "name": case.name,
        "fps": fps,
        "mode": dedup_mode,
        "detected": total,
        "expected": case.expected,
        "by_direction": dirs,
        "events": events,
        "stats": engine.stats(),
        "informative": case.expected is None,
    }


def _evaluate(case: Case, result: dict) -> tuple[bool, int, int, int, str]:
    """Devuelve (ok, detectados, faltan, sobran, error_neto)."""
    total = result["detected"]
    dirs = result["by_direction"]
    if case.expected is None:
        return True, total, 0, 0, total
    if case.expected_dirs is not None:
        esperados = sum(case.expected_dirs.values())
        faltan = sum(max(0, case.expected_dirs.get(d, 0) - dirs.get(d, 0))
                     for d in set(case.expected_dirs) | set(dirs))
        sobran = sum(max(0, dirs.get(d, 0) - case.expected_dirs.get(d, 0))
                     for d in set(case.expected_dirs) | set(dirs))
        ok = faltan == 0 and sobran == 0
        error = total - esperados
        return ok, total, faltan, sobran, error
    faltan = max(0, case.expected - total)
    sobran = max(0, total - case.expected)
    return total == case.expected, total, faltan, sobran, total - case.expected


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Suite sintética de cruces de línea")
    ap.add_argument("--mode", choices=("time", "spatial", "both"), default="spatial")
    ap.add_argument("--baseline", action="store_true",
                    help="solo informa; exit code 0 aunque haya fallos")
    ap.add_argument("--dilate", type=int, default=None,
                    help="CrossingConfig.dilate_iterations (Fase 2.1)")
    ap.add_argument("--close-vertical", action="store_true",
                    help="cierre morfológico vertical (Fase 2.1)")
    ap.add_argument("--split", action="store_true",
                    help="partir blobs anchos (Fase 2.3)")
    ap.add_argument("--split-max", type=int, default=None,
                    help="máximo de partes por blob partido")
    ap.add_argument("--group-count", action="store_true",
                    help="estimar n cruces en blob ancho (Fase 2.4)")
    ap.add_argument("--group-max", type=int, default=None,
                    help="tope de n estimado")
    args = ap.parse_args(argv)

    overrides: dict = {}
    if args.dilate is not None:
        overrides["dilate_iterations"] = args.dilate
    if args.close_vertical:
        overrides["vertical_close"] = True
    if args.split:
        overrides["split_blobs"] = True
    if args.split_max is not None:
        overrides["split_max_parts"] = args.split_max
    if args.group_count:
        overrides["group_count"] = True
    if args.group_max is not None:
        overrides["group_max"] = args.group_max

    modes = ["time", "spatial"] if args.mode == "both" else [args.mode]
    cases = build_cases()
    any_fail = False

    for mode in modes:
        print(f"\n=== dedup_mode={mode} ===")
        print(f"{'caso':<26}{'fps':>4} {'det':>5} {'esp':>5} "
              f"{'falt':>5} {'sobr':>5} {'neto':>5}  estado  detalle")
        for case in cases:
            for fps in FPS_LIST:
                res = run_case(case, fps, mode, **overrides)
                ok, det, faltan, sobran, neto = _evaluate(case, res)
                if case.expected is None:
                    estado = "INFO"
                    detalle = f"dirs={res['by_direction']}"
                elif ok:
                    estado = "OK"
                    detalle = f"dirs={res['by_direction']}"
                else:
                    estado = "FAIL"
                    any_fail = True
                    detalle = f"dirs={res['by_direction']} stats={res['stats']}"
                esp = "-" if case.expected is None else str(case.expected)
                print(f"{case.name:<26}{fps:>4} {det:>5} {esp:>5} "
                      f"{faltan:>5} {sobran:>5} {neto:>5}  {estado:<6}  {detalle}")

    if args.baseline:
        print("\n[baseline] informe completado; exit code 0 forzado")
        return 0
    if any_fail:
        print("\nRESULTADO: HAY FALLOS")
        return 1
    print("\nRESULTADO: TODO OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
