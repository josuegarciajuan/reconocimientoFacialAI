"""Tests de cruces.py: detección de cruce con frames sintéticos."""
import cv2
import math

import numpy as np

from motor.cruces import (
    CrossingConfig,
    CrossingDetector,
    CrossingEngine,
    Line,
    point_to_canvas,
    scale_line_to_frame,
    segment_intersection,
    signed_distance,
)


def _frame(obj_x, w=640, h=480, y=200):
    f = np.zeros((h, w, 3), dtype=np.uint8)
    if obj_x is not None:
        cv2.rectangle(f, (obj_x, y), (obj_x + 40, y + 40), (255, 255, 255), -1)
    return f


def _run_sequence(det, xs, start_ts=0.0, step_ts=0.1):
    events = []
    ts = start_ts
    for x in xs:
        events.extend(det.process(_frame(x), ts))
        ts += step_ts
    return events


def test_signed_distance_sign():
    line = Line(320, 0, 320, 480)
    d_left = signed_distance(line, (100, 100))
    d_right = signed_distance(line, (500, 100))
    # signos opuestos a cada lado de la línea
    assert d_left * d_right < 0


def test_crossing_left_to_right():
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    # calentamiento del fondo
    for _ in range(20):
        det.process(_frame(None), 0.0)
    events = _run_sequence(det, range(100, 500, 8))
    assert len(events) == 1
    assert events[0].line_id == "L1"
    assert events[0].direction in (1, 2)


def test_crossing_right_to_left_opposite_direction():
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    events = _run_sequence(det, range(500, 100, -8))
    assert len(events) == 1


def test_no_crossing_when_object_stops_before_line():
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    # objeto se mueve solo hasta x=260 (no llega a la línea)
    events = _run_sequence(det, range(100, 260, 8))
    assert events == []


def test_dedup_single_event_for_slow_pass():
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    # paso lento con pasos pequeños -> no debe duplicar el cruce
    events = _run_sequence(det, range(100, 500, 2), step_ts=0.05)
    assert len(events) == 1


def test_crossing_outside_drawn_segment_is_rejected():
    # Segmento corto arriba; el objeto cruza la RECTA por debajo del extremo.
    line = Line(320, 0, 320, 100, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    events = _run_sequence(det, range(100, 500, 8))
    assert events == []
    assert det.engine.rejected_outside_segment >= 1


def test_jitter_within_hysteresis_does_not_cross():
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    # Centro entre x=320 y x=328: siempre dentro de ±10 px de la línea.
    events = []
    ts = 0.0
    for x in [300, 306, 300, 308, 300, 306, 300]:
        events.extend(det.process(_frame(x), ts))
        ts += 0.1
    assert events == []


def test_fast_object_without_iou_is_still_tracked():
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    # 2 fps: saltos de 160-200 px (sin solape entre cajas). Un frame fija el
    # lado estable y los siguientes confirman el cambio: una sola emisión.
    events = []
    for i, x in enumerate((100, 140, 300, 500, 560)):
        events.extend(det.process(_frame(x), i * 0.5))
    assert len(events) == 1


def test_trajectory_intersection_uses_crossing_point_not_later_centroid():
    # La persona acaba más allá del extremo (t=1.5) pero su trayectoria corta
    # la línea justo en el extremo (t=1.0): el cruce es válido.
    line = Line(100, 0, 100, 100, "L1")
    inter = segment_intersection((50, 50), (150, 150), line)
    assert inter is not None
    x, y, u, t = inter
    assert abs(x - 100) < 1e-6 and abs(y - 100) < 1e-6
    assert 0.0 <= u <= 1.0 and abs(t - 1.0) < 1e-6


def test_trajectory_intersection_outside_segment_has_t_beyond_one():
    line = Line(100, 0, 100, 100, "L1")
    inter = segment_intersection((50, 150), (150, 250), line)
    assert inter is not None
    assert inter[3] > 1.5          # corta la recta muy por debajo del segmento


def test_anisotropic_scaling_keeps_segment_in_canvas_space():
    # Línea corta en el lienzo (y 250..350); el objeto cruza la recta a la
    # altura y=500 del lienzo, fuera del segmento. Con el vídeo 1920×1080 el
    # escalado por eje (2.56, 1.92) no debe "meter" el punto en el segmento.
    line = Line(300, 250, 300, 350, "L1")
    cfg = CrossingConfig()
    engine = CrossingEngine([line], cfg, coord_scale=(2.56, 1.92))

    def frame(x, y_frame=960):
        f = np.zeros((1080, 1920, 3), dtype=np.uint8)
        cv2.rectangle(f, (x, y_frame), (x + 60, y_frame + 60), (255, 255, 255), -1)
        return f

    for _ in range(20):
        engine.process(np.zeros((1080, 1920, 3), np.uint8), 0.0)
    events = []
    ts = 0.0
    for x in range(600, 1000, 40):
        events.extend(engine.process(frame(x), ts))
        ts += 0.1
    assert events == []
    assert engine.rejected_outside_segment >= 1


def test_fragmented_track_crossing_same_spot_in_3s_counts_once():
    # El blob se rompe en varios tracks: cada fragmento vuelve a cruzar casi por
    # el mismo punto con ~1 s de diferencia. Solo cuenta un evento.
    cfg = CrossingConfig(dedup_seconds=2.0, dedup_radius_px=0.0,
                         track_cooldown_s=0.0)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    for _ in range(20):
        engine.process(_frame(None), 0.0)
    events = []
    for i, x in enumerate((240, 280, 320, 360)):
        events.extend(engine.process(_frame(x), 1.0 + i * 0.2))
    engine.tracks = []          # fragmentación: el objeto "renace" como track nuevo
    for i, x in enumerate((240, 280, 320, 360)):
        events.extend(engine.process(_frame(x), 2.0 + i * 0.2))
    assert len(events) == 1


def _walk_along_line(engine, line, along_px, ts0, step=1.0, size=40):
    """Mueve un objeto perpendicular a la línea, desplazado `along_px` a lo largo."""
    dx, dy = line.x2 - line.x1, line.y2 - line.y1
    ln = math.hypot(dx, dy) or 1.0
    ux, uy = dx / ln, dy / ln
    nx, ny = -uy, ux
    mx, my = (line.x1 + line.x2) / 2.0, (line.y1 + line.y2) / 2.0
    out = []
    for i, off in enumerate((-60, -25, 25, 60)):
        cx = mx + ux * along_px + nx * off
        cy = my + uy * along_px + ny * off
        f = np.zeros((480, 640, 3), np.uint8)
        cv2.rectangle(f, (int(cx - size / 2), int(cy - size / 2)),
                      (int(cx + size / 2), int(cy + size / 2)), (255, 255, 255), -1)
        out.extend(engine.process(f, ts0 + i * step))
    return out


def test_same_pass_walking_along_line_counts_once():
    # Con pocos fps el punto de cruce se desplaza a lo largo de la línea entre
    # fragmentos del mismo paso: el dedup debe seguir considerándolo uno solo.
    cfg = CrossingConfig(dedup_seconds=2.0, dedup_radius_px=0.0,
                         track_cooldown_s=0.0)
    line = Line(199, 171, 448, 427, "L2")     # diagonal "entrada puerta"
    engine = CrossingEngine([line], cfg)
    for _ in range(20):
        engine.process(_frame(None), 0.0)
    events = _walk_along_line(engine, line, 0.0, 1.0)
    engine.tracks = []                        # fragmentación: track nuevo
    events += _walk_along_line(engine, line, 150.0, 2.5)
    assert len(events) == 1


def test_positional_dedup_keeps_far_apart_crossings():
    # Con radio explícito, dos cruces separados por la línea no se fusionan.
    cfg = CrossingConfig(dedup_seconds=5.0, dedup_radius_px=60.0,
                         track_cooldown_s=0.0)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    for _ in range(20):
        engine.process(_frame(None), 0.0)
    events = []
    for i, x in enumerate((240, 280, 320, 360)):
        events.extend(engine.process(_frame(x, y=80), 1.0 + i * 0.2))
    engine.tracks = []
    for i, x in enumerate((240, 280, 320, 360)):
        events.extend(engine.process(_frame(x, y=380), 2.0 + i * 0.2))
    assert len(events) == 2


def test_default_config_merges_same_line_events_within_window():
    # Por defecto no hay límite de distancia: fragmentos y reflejos del mismo
    # paso proyectan en cualquier punto de la línea y cuentan una sola vez.
    cfg = CrossingConfig()
    assert cfg.dedup_radius_px == 0.0
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    for _ in range(20):
        engine.process(_frame(None), 0.0)
    events = []
    for i, x in enumerate((240, 280, 320, 360)):
        events.extend(engine.process(_frame(x, y=80), 1.0 + i * 0.2))
    engine.tracks = []
    for i, x in enumerate((240, 280, 320, 360)):
        events.extend(engine.process(_frame(x, y=380), 2.0 + i * 0.2))
    assert len(events) == 1


def test_same_track_does_not_recross_within_cooldown():
    # Persona parada junto a la línea: oscila y volvía a registrar cruces cada
    # minuto. Con el cooldown por track solo cuenta el primero.
    cfg = CrossingConfig(track_cooldown_s=60.0, dedup_seconds=0.0)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    for _ in range(20):
        engine.process(_frame(None), 0.0)
    events = []
    ts = 1.0
    # Oscila: 4 lecturas a la derecha, 4 a la izquierda, y repite el ciclo.
    for _ciclo in range(3):
        for x in (360, 360, 360, 360):
            events.extend(engine.process(_frame(x), ts)); ts += 1.0
        for x in (280, 280, 280, 280):
            events.extend(engine.process(_frame(x), ts)); ts += 1.0
    assert len(events) == 1


def test_canvas_frame_roundtrip():
    line = Line(199, 171, 448, 427, "L1")
    for fw, fh in ((1920, 1080), (1280, 720), (960, 540)):
        esc = scale_line_to_frame(line, fw, fh)
        cx1, cy1 = point_to_canvas(esc.x1, esc.y1, fw, fh)
        cx2, cy2 = point_to_canvas(esc.x2, esc.y2, fw, fh)
        assert abs(cx1 - line.x1) < 1 and abs(cy1 - line.y1) < 1
        assert abs(cx2 - line.x2) < 1 and abs(cy2 - line.y2) < 1


def test_evidence_uses_frame_closest_to_line_and_its_timestamp():
    # La confirmación exige dos lecturas: a 2 fps la persona ya puede estar
    # lejos. La evidencia debe ser el fotograma ANTERIOR, el más cercano a la
    # línea, con su timestamp (no el de la confirmación).
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], CrossingConfig())
    for _ in range(20):
        engine.process(_frame(None), 0.0)

    frames = {}

    def paso(x, ts):
        f = _frame(x)
        frames[x] = f
        return engine.process(f, ts)

    paso(240, 1.0)                      # crea el track a la izquierda
    paso(250, 1.2)                      # lado izquierdo estable (centro 270)
    paso(300, 1.4)                      # dentro de la franja: centro 320 (0 px)
    paso(360, 1.6)                      # primer aviso: centro 380 (60 px)
    events = paso(420, 1.9)             # confirma (centro 440)

    assert len(events) == 1
    ev = events[0]
    assert ev.frame_is_prev is True
    assert ev.frame is frames[300]
    assert ev.timestamp == 1.4


def test_evidence_uses_current_frame_when_it_is_closer():
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], CrossingConfig())
    for _ in range(20):
        engine.process(_frame(None), 0.0)

    frames = {}

    def paso(x, ts):
        f = _frame(x)
        frames[x] = f
        return engine.process(f, ts)

    paso(240, 1.0)                      # izquierda lejos (centro 260)
    paso(250, 1.2)                      # lado izquierdo estable
    paso(330, 1.4)                      # primer aviso: centro 350 (30 px)
    events = paso(420, 1.9)             # confirma

    assert len(events) == 1
    ev = events[0]
    assert ev.frame_is_prev is False
    assert ev.frame is frames[330]
    assert ev.timestamp == 1.4


def test_full_frame_flash_does_not_cross():
    # un cambio global (flash) no debe generar cruce: área > area_max se descarta
    line = Line(320, 0, 320, 480, "L1")
    det = CrossingDetector(line, CrossingConfig())
    for _ in range(20):
        det.process(_frame(None), 0.0)
    # frame totalmente iluminado (cambio global)
    events = []
    ts = 0.0
    for _ in range(5):
        f = np.full((480, 640, 3), 255, dtype=np.uint8)
        events.extend(det.process(f, ts))
        ts += 0.1
    assert events == []
