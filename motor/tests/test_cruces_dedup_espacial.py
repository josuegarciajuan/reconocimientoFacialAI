"""Tests del dedup espacial de eventos de cruce (Fase 1)."""
import cv2
import numpy as np

from motor.cruces import CrossingConfig, CrossingEngine, Line


def _frame_multi(rects, w=640, h=480):
    f = np.zeros((h, w, 3), dtype=np.uint8)
    for x, y in rects:
        cv2.rectangle(f, (x, y), (x + 40, y + 40), (255, 255, 255), -1)
    return f


def _warm(engine, n=20):
    for _ in range(n):
        engine.process(_frame_multi([]), 0.0)


def _cross_at(engine, y, ts0, step=0.2, xs=(240, 280, 320, 360)):
    out = []
    for i, x in enumerate(xs):
        out.extend(engine.process(_frame_multi([(x, y)]), ts0 + i * step))
    return out


def test_default_mode_is_time_and_collapses_far_events():
    cfg = CrossingConfig()
    assert cfg.dedup_mode == "time"
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    _warm(engine)
    events = _cross_at(engine, 80, 1.0)
    engine.tracks = []
    events += _cross_at(engine, 380, 2.0)
    # Comportamiento histórico: un solo evento por línea y ventana temporal.
    assert len(events) == 1
    stats = engine.stats()
    assert stats["rejected_dedup"] == 1
    assert stats["rejected_dedup_time"] == 1
    assert stats["rejected_dedup_space"] == 0


def test_spatial_mode_keeps_far_events_along_line():
    cfg = CrossingConfig(dedup_mode="spatial", track_cooldown_s=0.0)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    _warm(engine)
    events = _cross_at(engine, 80, 1.0)
    engine.tracks = []
    events += _cross_at(engine, 380, 2.0)
    assert len(events) == 2
    stats = engine.stats()
    assert stats["rejected_dedup"] == 0
    assert stats["rejected_dedup_space"] == 0


def test_spatial_mode_dedups_fragmented_pass_overlapping_bboxes():
    cfg = CrossingConfig(dedup_mode="spatial", track_cooldown_s=0.0)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    _warm(engine)
    events = _cross_at(engine, 200, 1.0)
    engine.tracks = []            # fragmento: track nuevo
    events += _cross_at(engine, 200, 1.2)
    assert len(events) == 1
    assert engine.stats()["rejected_dedup_space"] == 1


def test_spatial_mode_keeps_two_people_separated_laterally():
    cfg = CrossingConfig(dedup_mode="spatial", track_cooldown_s=0.0)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    _warm(engine)
    events = []
    xs = (240, 280, 320, 360)
    for i, x in enumerate(xs):
        # Dos personas simultáneas separadas 150 px a lo largo de la línea.
        f = _frame_multi([(x, 80), (x, 360)])
        events.extend(engine.process(f, 1.0 + i * 0.2))
    assert len(events) == 2


def test_spatial_mode_keeps_events_when_bboxes_disjoint_and_time_apart():
    # Mismo punto de cruce, ~0,5 s de diferencia: las cajas del primer pase ya
    # no están (se guardan en el instante del cruce) o la ventana adaptativa
    # impide fundirlos. En la práctica lo cubre la suite sintética; aquí se
    # comprueba que el modo espacial no colapsa eventos con cajas separadas.
    cfg = CrossingConfig(dedup_mode="spatial", track_cooldown_s=0.0,
                         dedup_seconds=2.0, person_width_px=60.0,
                         dedup_width_factor=0.6)
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)
    _warm(engine)
    events = _cross_at(engine, 200, 1.0)
    engine.tracks = []
    # Segundo evento en el mismo punto pero tras > ventana adaptativa.
    events += _cross_at(engine, 200, 3.5)
    assert len(events) == 2


def test_from_env_spatial_config(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_CRUCE_DEDUP_MODE=spatial\n"
        "RF_CRUCE_PERSON_WIDTH_PX=80\n"
        "RF_CRUCE_DEDUP_WIDTH_FACTOR=0.5\n",
        encoding="utf-8",
    )
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.dedup_mode == "spatial"
    assert cfg.person_width_px == 80.0
    assert cfg.dedup_width_factor == 0.5


def test_from_env_defaults_preserve_time_mode(tmp_path):
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.dedup_mode == "time"
    assert cfg.person_width_px == 60.0
    assert cfg.dedup_width_factor == 0.6
