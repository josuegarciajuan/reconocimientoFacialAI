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
from dataclasses import dataclass

import cv2

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.cruces import CrossingConfig, CrossingEngine, Line  # noqa: E402
from motor.tests.synth_cruces import (  # noqa: E402
    Person,
    iter_sequence,
    person_crossing_line,
)

FPS_LIST = (1, 2, 2.5, 3, 8)
# Escenarios nuevos que reproducen el sitio real: se validan a 2,5 y 8 fps.
NEW_FPS = (2.5, 8)
PIXELS_PER_METER = 200.0
SPEED = 150.0            # 0.75 m/s (margen para fps bajos en frames de 750 px)
CROSS_T = 1.2

LINE = Line(375.0, 120.0, 375.0, 440.0, "L1")


@dataclass
class Case:
    name: str
    people: list[Person]
    expected: int | None                 # None = no se asserta en la suite base
    expected_dirs: dict[int, int] | None = None
    flash: tuple[float, float, float] | None = None
    duration_s: float = 3.0
    description: str = ""
    # Escenarios nuevos (detrás de flags): `expected` queda en None para no
    # romper el assert histórico de la suite base; `target` fija el objetivo y
    # `_evaluate` lo usa para reportar OK/FAIL en el informe.
    target: int | None = None
    line: Line | None = None
    fps: tuple[float, ...] | None = None
    frame_hook: object | None = None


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


def _sale_de_plano_tras_cruzar() -> list[Person]:
    """Cruza y desaparece justo tras la primera lectura al otro lado.

    A 2,5 fps y 8 fps la última lectura queda fuera de la banda de histéresis
    en el lado nuevo y no hay segunda lectura que confirme `stable_confirm=2`.
    """
    # x(t) = 87.5 + 200 t; cruza x=375 en t=1.4375 (entre frames a 8 fps).
    return [Person(
        87.5, 280.0, 200.0, 0.0, width=40.0, height=80.0,
        visible_until=1.61,
    )]


def _entra_se_para_y_sale_rapido() -> list[Person]:
    """Entra, se queda ~4 s dentro (desplazada a lo largo) y sale: 2 cruces."""
    kf = [
        (0.0, 200.0, 200.0),
        (1.0, 375.0, 200.0),   # entrada (lado + -> -) en y=200
        (1.4, 475.0, 200.0),
        (2.4, 475.0, 360.0),   # se desplaza por dentro a lo largo de la línea
        (6.2, 475.0, 360.0),   # ~3,8 s quieta (balanceo leve)
        (7.0, 375.0, 360.0),   # salida (lado - -> +) en y=360 (160 px)
        (7.4, 275.0, 360.0),
    ]
    return [Person(
        0.0, 0.0, 0.0, 0.0, width=40.0, height=80.0, keyframes=kf,
        # Ligero balanceo mientras espera agachada: mantiene el foreground vivo
        # (MOG2 absorbe un objeto totalmente estático) y el mismo track.
        osc_amp=8.0, osc_hz=0.75,
    )]


def _nace_en_la_linea() -> list[Person]:
    """El primer fotograma cae dentro de la banda; luego cruza al otro lado."""
    return [Person(
        380.0, 280.0, -150.0, 0.0, width=40.0, height=80.0,
    )]


def _linea_suelo_torso() -> list[Person]:
    """Persona alta: el centro (torso) cruza fuera del segmento, los pies no."""
    # Línea vertical y∈[120,440]; centro y=100 (fuera), pies y≈149 (dentro).
    return [person_crossing_line(
        LINE, lane_px=-180.0, cross_t=CROSS_T, speed=SPEED,
        width=40.0, height=140.0,
    )]


def _door_leaf_hook(t: float, frame) -> None:
    """Hoja de puerta/panel que barre la línea (ruido sin forma de persona)."""
    if t < 0.4 or t > 2.4:
        return
    # Barrido horizontal continuo de un panel ancho (aspecto dentro de filtros).
    cx = 150.0 + (t - 0.4) * 300.0
    x1 = int(round(cx - 70.0))
    x2 = int(round(cx + 70.0))
    cv2.rectangle(frame, (x1, 240), (x2, 280), (235, 235, 235), -1)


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
        # --- Escenarios nuevos (reproducen el sitio real; flags nuevos) ---
        Case(
            "sale_de_plano_tras_cruzar",
            _sale_de_plano_tras_cruzar(),
            expected=None,
            target=1,
            duration_s=6.0,
            fps=NEW_FPS,
            description="cruza y sale de plano sin 2ª lectura -> 1 (confirm_on_death o trajectory)",
        ),
        Case(
            "entra_se_para_y_sale_rapido",
            _entra_se_para_y_sale_rapido(),
            expected=None,
            target=2,
            expected_dirs={1: 1, 2: 1},
            duration_s=9.5,
            fps=NEW_FPS,
            description="entra, espera ~4 s dentro y sale -> 1 entrada + 1 salida (cooldown directional)",
        ),
        Case(
            "nace_en_la_linea",
            _nace_en_la_linea(),
            expected=None,
            target=1,
            duration_s=4.0,
            fps=NEW_FPS,
            description="primer fotograma dentro de la banda y cruza -> 1 (seed_side)",
        ),
        Case(
            "linea_suelo_torso",
            _linea_suelo_torso(),
            expected=None,
            target=1,
            duration_s=3.0,
            fps=NEW_FPS,
            description="torso cruza fuera del segmento, pies dentro -> 1 (point=feet)",
        ),
        Case(
            "hoja_puerta_ruido",
            [],
            expected=None,
            target=None,
            duration_s=3.0,
            fps=NEW_FPS,
            frame_hook=_door_leaf_hook,
            description="panel/hoja barriendo la línea sin forma de persona -> informativo",
        ),
    ]


def run_case(case: Case, fps: float, dedup_mode: str, **cfg_overrides) -> dict:
    line = getattr(case, "line", None) or LINE
    cfg = CrossingConfig(dedup_mode=dedup_mode, **cfg_overrides)
    engine = CrossingEngine([line], cfg)
    events = []
    for frame, ts in iter_sequence(
        line, case.people, fps=fps, duration_s=case.duration_s,
        warmup_s=2.0, noise=5.0, seed=17, flash=case.flash,
        frame_hook=getattr(case, "frame_hook", None),
    ):
        events.extend(engine.process(frame, ts))
    total = len(events)
    dirs = {1: 0, 2: 0}
    for ev in events:
        dirs[int(ev.direction)] = dirs.get(int(ev.direction), 0) + 1
    target = getattr(case, "target", None)
    return {
        "name": case.name,
        "fps": fps,
        "mode": dedup_mode,
        "detected": total,
        "expected": case.expected if case.expected is not None else target,
        "by_direction": dirs,
        "events": events,
        "stats": engine.stats(),
        "informative": (case.expected is None and target is None),
    }


def _evaluate(case: Case, result: dict) -> tuple[bool, int, int, int, str]:
    """Devuelve (ok, detectados, faltan, sobran, error_neto)."""
    total = result["detected"]
    dirs = result["by_direction"]
    target = getattr(case, "target", None)
    ref = case.expected if case.expected is not None else target
    if ref is None:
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
    faltan = max(0, ref - total)
    sobran = max(0, total - ref)
    return total == ref, total, faltan, sobran, total - ref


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
    ap.add_argument("--point", choices=("center", "feet"), default=None,
                    help="punto de decisión del cuerpo (RF_CRUCE_POINT)")
    ap.add_argument("--trajectory-confirm", action="store_true",
                    help="confirmar por trayectoria sin stable_confirm")
    ap.add_argument("--confirm-on-death", action="store_true",
                    help="confirmar pendiente al morir el track")
    ap.add_argument("--confirm-death-min-frames", type=int, default=None,
                    help="frames mínimos para confirmar al morir")
    ap.add_argument("--seed-side", action="store_true",
                    help="fijar lado al nacer dentro de la banda")
    ap.add_argument("--cooldown-mode", choices=("track", "directional"),
                    default=None, help="modo de cooldown por track")
    ap.add_argument("--cooldown-move-factor", type=float, default=None,
                    help="desplazamiento mínimo (× ancho) para sentido contrario")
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
    if args.point is not None:
        overrides["point_mode"] = args.point
    if args.trajectory_confirm:
        overrides["trajectory_confirm"] = True
    if args.confirm_on_death:
        overrides["confirm_on_death"] = True
    if args.confirm_death_min_frames is not None:
        overrides["confirm_on_death_min_frames"] = args.confirm_death_min_frames
    if args.seed_side:
        overrides["seed_side"] = True
    if args.cooldown_mode is not None:
        overrides["cooldown_mode"] = args.cooldown_mode
    if args.cooldown_move_factor is not None:
        overrides["cooldown_move_factor"] = args.cooldown_move_factor

    modes = ["time", "spatial"] if args.mode == "both" else [args.mode]
    cases = build_cases()
    any_fail = False

    for mode in modes:
        print(f"\n=== dedup_mode={mode} ===")
        print(f"{'caso':<26}{'fps':>4} {'det':>5} {'esp':>5} "
              f"{'falt':>5} {'sobr':>5} {'neto':>5}  estado  detalle")
        for case in cases:
            fps_values = case.fps if case.fps else FPS_LIST
            for fps in fps_values:
                res = run_case(case, fps, mode, **overrides)
                ok, det, faltan, sobran, neto = _evaluate(case, res)
                ref = case.expected if case.expected is not None else case.target
                if ref is None:
                    estado = "INFO"
                    detalle = f"dirs={res['by_direction']}"
                elif ok:
                    estado = "OK"
                    detalle = f"dirs={res['by_direction']}"
                else:
                    estado = "FAIL"
                    any_fail = True
                    detalle = f"dirs={res['by_direction']} stats={res['stats']}"
                esp = "-" if ref is None else str(ref)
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
