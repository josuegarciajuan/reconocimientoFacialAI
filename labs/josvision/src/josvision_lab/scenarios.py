"""Catálogo de escenarios sintéticos de LAB00 (T01–T14 y variantes). Los parámetros son los fijados
en el encargo; ver docs/josvision/fases/LAB00.md. Las etiquetas viven en ``reference.py``."""
from __future__ import annotations

from .synthetic import ScenarioSpec, Seg


def _s(**kw):
    return ScenarioSpec(**kw)


def t01_right():
    return _s(name="T01-derecha-30s", duration_ms=32000, segs=(Seg("right", 1000, 31000),))


def t02_left():
    return _s(name="T02-izquierda", duration_ms=32000, segs=(Seg("left", 1000, 31000),))


def t02_both():
    return _s(name="T02-bilateral", duration_ms=32000, segs=(Seg("left", 1000, 31000), Seg("right", 1000, 31000)))


def t02_both_staggered():
    return _s(name="T02-bilateral-escalonada", duration_ms=12000,
              segs=(Seg("left", 1000, 8000), Seg("right", 3000, 10000)))


def t03_below_shoulder():
    return _s(name="T03-bajo-hombro", duration_ms=6000,
              segs=(Seg("right", 1000, 5000, level=0.55, amp=0.10, period_ms=400),))


def t03_neutral_band():
    return _s(name="T03-banda-neutra", duration_ms=6000,
              segs=(Seg("right", 1000, 5000, level=0.40, amp=0.03, period_ms=300),))


def t04_blip():
    return _s(name="T04-elevacion-100ms", duration_ms=3000, segs=(Seg("right", 1000, 1100),))


def t05_hidden_wrist():
    return _s(name="T05-muneca-oculta", duration_ms=22000, segs=(Seg("right", 1000, 20000),),
              hidden=(("right_wrist", 5000, 8000),))


def t05_gap():
    return _s(name="T05-hueco-sin-muestras", duration_ms=22000, segs=(Seg("right", 1000, 20000),),
              gaps=((5000, 8000),))


def t06_already_up():
    return _s(name="T06-ya-alto", duration_ms=8000, segs=(Seg("right", 0, 5000),))


def t06_stream_ends_up():
    return _s(name="T06-final-con-brazo-alto", duration_ms=8000, segs=(Seg("right", 3000, 9000),))


def t06_subject_vanishes():
    return _s(name="T06-cuerpo-desaparece", duration_ms=9000, segs=(Seg("right", 1000, 8000),),
              no_subject=((4000, 6000),))


def t06_empty_scene():
    return _s(name="T06-escena-vacia", duration_ms=3000, no_subject=((0, 3100),))


def t08_rate(rate_hz, jitter_ms=0.0, seed=3):
    return _s(name=f"T08-{rate_hz:g}hz-j{jitter_ms:g}", duration_ms=12000, rate_hz=rate_hz, jitter_ms=jitter_ms,
              seed=seed, segs=(Seg("right", 2000, 9000),))


def t11_target():
    """Muñeca derecha dentro/fuera de la diana x∈[0.60,0.80], y∈[0.30,0.50] (50 ms, sin huecos)."""
    ins = dict(level=0.40, x=0.70)
    out = dict(level=0.40, x=0.90)
    return _s(name="T11-diana", duration_ms=2300, shoulder_dx=0.30, segs=(
        Seg("right", 0, 500, **ins), Seg("right", 500, 600, **out), Seg("right", 600, 1650, **ins),
        Seg("right", 1650, 1700, **out), Seg("right", 1700, 2350, **ins)))


def t11_target_hidden():
    base = t11_target()
    from dataclasses import replace
    return replace(base, name="T11-diana-ocultacion", hidden=(("right_wrist", 900, 1000),))


def t12_delayed(delay_ms=200.0):
    return _s(name=f"T12-retardo-{delay_ms:g}ms", duration_ms=32000, delay_ms=delay_ms,
              segs=(Seg("right", 1000, 31000),))


def t13_long(seconds=300):
    segs = tuple(Seg("right", a * 1000, (a + 10) * 1000) for a in range(5, seconds - 10, 20))
    return _s(name=f"T13-larga-{seconds}s", duration_ms=seconds * 1000, segs=segs)


def shoulder_lost():
    return _s(name="hombro-oculto", duration_ms=12000, segs=(Seg("right", 1000, 11000),),
              hidden=(("left_shoulder", 4000, 7000),))


def variant_rect_frame():
    """Fotograma 16:9, cuerpo desplazado y a otra escala (descarta constantes ajustadas)."""
    return _s(name="V-16x9-otra-escala", duration_ms=10000, frame_size=(1280, 720), shoulder_dx=0.15,
              center_x=0.30, shoulder_y=0.50, up_y=0.25, rest_y=0.85, segs=(Seg("left", 2000, 7000),))


def variant_irregular():
    return _s(name="V-irregular", duration_ms=10000, rate_hz=25.0, jitter_ms=9.0, seed=11, shoulder_y=0.35,
              shoulder_dx=0.22, center_x=0.62, rest_y=0.80, up_y=0.12,
              segs=(Seg("right", 1234, 5678), Seg("left", 3210, 8000)))


CATALOG = {
    "T01": t01_right, "T02-left": t02_left, "T02-both": t02_both, "T02-staggered": t02_both_staggered,
    "T03-below": t03_below_shoulder, "T03-neutral": t03_neutral_band, "T04": t04_blip,
    "T05-hidden": t05_hidden_wrist, "T05-gap": t05_gap, "T06-already-up": t06_already_up,
    "T06-stream-ends-up": t06_stream_ends_up, "T06-subject-vanishes": t06_subject_vanishes,
    "T06-empty": t06_empty_scene, "T11": t11_target, "T11-hidden": t11_target_hidden,
    "T12-200": lambda: t12_delayed(200.0), "T12-350": lambda: t12_delayed(350.0), "T13": t13_long,
    "shoulder-lost": shoulder_lost, "V-16x9": variant_rect_frame, "V-irregular": variant_irregular,
}
