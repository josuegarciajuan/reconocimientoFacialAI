"""Tests de los segmentos/cobertura de la campaña de recall (puros)."""
from __future__ import annotations

import os

from tools.campania.segments import (
    build_manifest,
    dir_size_bytes,
    gaps_in,
    list_segments,
    parse_stamp,
    prune_older_than,
    segment_paths,
    utc_stamp,
)


def _segment(root, cam, ts, frames=(100.0, 101.0), end=None):
    avi, js = segment_paths(root, cam, ts)
    os.makedirs(os.path.dirname(avi), exist_ok=True)
    with open(avi, "wb") as fh:
        fh.write(b"\x00" * 10)
    meta = build_manifest(camera_id=cam, start_ts=ts,
                          end_ts=(frames[-1] if end is None else end),
                          fps_target=3.0, width=704, height=576,
                          source="substream", frames=list(frames))
    import json
    with open(js, "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    return avi, js


def test_stamp_roundtrip():
    ts = 1796655155.0
    stamp = utc_stamp(ts)
    assert stamp.endswith("Z")
    assert abs(parse_stamp(stamp) - int(ts)) <= 1.0


def test_list_segments_solo_completos(tmp_path):
    root = str(tmp_path)
    _segment(root, "15", 1000.0)
    # AVI sin manifiesto: no debe contar (se está escribiendo).
    avi = os.path.join(root, "16", utc_stamp(2000.0) + ".avi")
    os.makedirs(os.path.dirname(avi), exist_ok=True)
    with open(avi, "wb") as fh:
        fh.write(b"x")
    segs = list_segments(root)
    assert [(s["camera_id"]) for s in segs] == ["15"]
    # .part.avi nunca es segmento (escritura en curso)
    part = os.path.join(root, "15", utc_stamp(3000.0) + ".avi.part.avi")
    with open(part, "wb") as fh:
        fh.write(b"x")
    assert len(list_segments(root)) == 1


def test_gaps_in_detecta_hueco_y_extremos():
    intervals = [(100.0, 160.0), (170.0, 230.0)]
    huecos = gaps_in(intervals, 90.0, 250.0, min_gap_s=2.0)
    assert huecos == [(90.0, 100.0), (160.0, 170.0), (230.0, 250.0)]


def test_prune_older_than(tmp_path):
    root = str(tmp_path)
    _segment(root, "15", 1000.0)
    _segment(root, "15", 90000.0)
    borrados = prune_older_than(root, retention_h=1.0, now=90000.0 + 10)
    # El de 1000 s queda fuera de 1 h respecto a now=90010 salvo… comparamos.
    quedan = [s["start_ts"] for s in list_segments(root)]
    assert 90000.0 in quedan
    assert 1000.0 not in quedan
    assert len(borrados) == 2


def test_dir_size(tmp_path):
    root = str(tmp_path)
    _segment(root, "15", 1000.0)
    assert dir_size_bytes(root) >= 10


def test_analyzed_coverage_ignora_segmentos_pendientes(tmp_path):
    """Un segmento grabado sin caché de detecciones NO es cobertura analizada.

    Si se contara, el informe marcaría como "no registradas" caras que nunca
    se miraron; el gate no puede declarar éxito por falta de evidencia.
    """
    from tools.campania.segments import analyzed_coverage
    root = str(tmp_path)
    avi1, _ = _segment(root, "15", 1000.0, frames=(1000.0, 1060.0))
    _segment(root, "15", 2000.0, frames=(2000.0, 2060.0))

    def cache_for(seg):
        return seg["avi"][:-4] + ".dets.json"

    # Solo el primero tiene caché válida.
    with open(avi1[:-4] + ".dets.json", "w", encoding="utf-8") as fh:
        fh.write('{"v":1,"frames":2,"detecciones":[]}')
    cov = analyzed_coverage(list_segments(root), cache_for)
    assert cov["15"] == [(1000.0, 1060.0)]

    # Caché vacía (0 bytes) tampoco cuenta.
    with open(avi1[:-4] + ".dets.json", "w", encoding="utf-8") as fh:
        fh.write("")
    assert analyzed_coverage(list_segments(root), cache_for) == {}
