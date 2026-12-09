"""Tests de la detección de cruces sobre el stream en directo."""
from __future__ import annotations

import subprocess

import cv2
import numpy as np

from motor.core.stream_crossings import (
    CameraCrossingTracker,
    StreamCrossing,
    persist_crossing,
)
from motor.cruces import CANVAS_HEIGHT, CANVAS_WIDTH, Line


def _canvas_x(frame_x, frame_w=640):
    """x del fotograma -> x del lienzo del panel (750×562)."""
    return frame_x * CANVAS_WIDTH / frame_w


def _blank(w=640, h=480):
    return np.zeros((h, w, 3), dtype=np.uint8)


def _frame(obj_x, w=640, h=480, size=40, y=200):
    f = _blank(w, h)
    cv2.rectangle(f, (obj_x, y), (obj_x + size, y + size), (255, 255, 255), -1)
    return f


def _warm(tracker, n=20, ts=0.0, w=640, h=480):
    for _ in range(n):
        tracker.process(_blank(w, h), ts)
        ts += 0.1
    return ts


def test_crossing_full_resolution_returns_event():
    # La línea se guarda en coordenadas del lienzo: x=375 -> x=320 en 640 px.
    line = Line(_canvas_x(320), 0, _canvas_x(320), CANVAS_HEIGHT, "L1")
    tracker = CameraCrossingTracker("17", [line])
    ts = _warm(tracker)
    events = []
    for x in range(100, 500, 8):
        events.extend(tracker.process(_frame(x), ts))
        ts += 0.1
    assert len(events) == 1
    ev = events[0]
    assert ev.camera_id == "17"
    assert ev.line.line_id == "L1"
    assert ev.direction in (1, 2)
    # El evento vuelve en coordenadas del lienzo (x≈375).
    assert 330 <= ev.x <= 420


def test_crossing_on_reduced_frame_scales_lines_and_area():
    # La línea está en coordenadas del fotograma COMPLETO (x=320), pero el
    # stream procesa una copia a la mitad. El área del objeto también cae 4x:
    # sin escalar `area_min` (800) no habría cruce.
    line = Line(_canvas_x(320), 0, _canvas_x(320), CANVAS_HEIGHT, "L1")
    tracker = CameraCrossingTracker("17", [line])
    ts = _warm(tracker, w=320, h=240)
    events = []
    for x in range(50, 250, 4):          # x*2 = 100..500 en original
        small = _frame(x, w=320, h=240, size=20, y=100)
        events.extend(tracker.process(
            small, ts, original_size=(640, 480)))
        ts += 0.1
    assert len(events) == 1
    ev = events[0]
    # x se devuelve en el lienzo del panel (la línea está en ~375).
    assert 330 <= ev.x <= 420


def test_no_crossing_when_object_stops_before_line():
    line = Line(_canvas_x(320), 0, _canvas_x(320), CANVAS_HEIGHT, "L1")
    tracker = CameraCrossingTracker("17", [line])
    ts = _warm(tracker)
    events = []
    for x in range(100, 260, 8):
        events.extend(tracker.process(_frame(x), ts))
        ts += 0.1
    assert events == []


def test_refresh_picks_up_new_lines_without_restart():
    reloj = [1000.0]

    def clock():
        return reloj[0]

    lineas = [Line(_canvas_x(320), 0, _canvas_x(320), CANVAS_HEIGHT, "L1")]
    tracker = CameraCrossingTracker(
        "17", lineas, lines_provider=lambda cam: list(lineas),
        refresh_s=10.0, clock=clock,
    )
    ts = _warm(tracker, 5)
    assert len(tracker.lineas) == 1
    lineas.append(Line(_canvas_x(500), 0, _canvas_x(500), CANVAS_HEIGHT, "L2"))
    reloj[0] += 11.0                     # vence el refresco
    tracker.process(_blank(), ts)
    assert [l.line_id for l in tracker.lineas] == ["L1", "L2"]
    # El mismo fotograma reconstruye el motor con la línea nueva.
    assert len(tracker._engine.lines) == 2


def test_stream_evidence_uses_previous_original_frame():
    # El motor elige el fotograma más cercano a la línea; el tracker lo traduce
    # al ORIGINAL (resolución completa), no al reducido de movimiento.
    line = Line(_canvas_x(320), 0, _canvas_x(320), CANVAS_HEIGHT, "L1")
    tracker = CameraCrossingTracker("17", [line])
    ts = _warm(tracker)

    originales = {}

    def paso(x, ts):
        f = _frame(x)
        originales[x] = f
        return tracker.process(f, ts, original_frame=f)

    paso(240, 10.0)                    # crea el track a la izquierda
    paso(250, 10.2)                    # lado izquierdo estable
    paso(300, 10.4)                    # dentro de la franja (centro sobre línea)
    paso(360, 10.6)                    # primer aviso: el anterior gana
    events = paso(420, 10.9)           # confirma

    assert len(events) == 1
    ev = events[0]
    assert ev.frame is originales[300]
    assert ev.ts == 10.4


def test_persist_saves_photo_and_registers_crossing(tmp_path, monkeypatch):
    llamadas = []

    class Proc:
        returncode = 0
        stdout = ""

    def fake_run(cmd, **kwargs):
        llamadas.append(cmd)
        return Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    line = Line(10, 0, 10, 100, "L7")
    sc = StreamCrossing("17", line, 1, 42.0, 55.0, 1700000000.0)
    frame = np.full((20, 20, 3), 255, dtype=np.uint8)

    assert persist_crossing(str(tmp_path), sc, frame) is True
    fotos = list((tmp_path / "motor/fotos_lineas/L7").glob("*.jpg"))
    assert len(fotos) == 1
    cmd = llamadas[0]
    # Contrato enriquecido con la pista/caja corporal (asociación cruce↔persona).
    assert "guarda_cruce_v2" in cmd
    assert "L7" in cmd and "1" in cmd
    assert "42" in cmd and "55" in cmd
    assert fotos[0].stem in cmd          # el uid de la foto es el identificador


def test_persist_usa_uid_del_evento_y_metadatos_corporales(tmp_path, monkeypatch):
    llamadas = []

    class Proc:
        returncode = 0
        stdout = ""

    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: llamadas.append(cmd) or Proc())
    line = Line(10, 0, 10, 100, "L7")
    sc = StreamCrossing(
        "17", line, 1, 42.0, 55.0, 1700000000.0,
        uid="UIDX", body_track_key="17:abc:3",
        body_bbox_norm=(0.1, 0.2, 0.4, 0.9), frame_idx=7,
    )
    frame = np.full((20, 20, 3), 255, dtype=np.uint8)
    assert persist_crossing(str(tmp_path), sc, frame) is True
    cmd = llamadas[0]
    assert "UIDX" in cmd
    assert "17:abc:3" in cmd
    assert "7" in cmd


def test_writer_persists_asynchronously_and_drains(tmp_path):
    from motor.core.stream_crossings import CrossingWriter

    escritos = []
    writer = CrossingWriter(
        str(tmp_path),
        persist=lambda ruta, sc, frame: escritos.append(sc.line.line_id) or True,
        max_queue=4,
    )
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    for lid in ("L1", "L2", "L3"):
        sc = StreamCrossing("17", Line(1, 0, 1, 10, lid), 1, 2.0, 3.0, 1000.0)
        assert writer.submit(sc, frame) is True
    writer.stop()
    stats = writer.stats()
    assert sorted(escritos) == ["L1", "L2", "L3"]
    assert stats["saved"] == 3 and stats["pending"] == 0 and stats["errors"] == 0


def test_persist_removes_photo_when_insert_fails(tmp_path, monkeypatch):
    class Proc:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: Proc())
    line = Line(10, 0, 10, 100, "L7")
    sc = StreamCrossing("17", line, 2, 42.0, 55.0, 1700000000.0)
    frame = np.full((20, 20, 3), 255, dtype=np.uint8)

    assert persist_crossing(str(tmp_path), sc, frame) is False
    assert list((tmp_path / "motor/fotos_lineas/L7").glob("*.jpg")) == []
