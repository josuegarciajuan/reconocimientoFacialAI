"""Reloj del tap HQ: sin PTS se usa recepción, nunca una cadencia inventada."""
from __future__ import annotations

from motor.core.hq_frame_provider import FFmpegPacketTap


def _tap(reloj):
    tap = FFmpegPacketTap("rtsp://127.0.0.1:1/x", lambda *a: None,
                          recv_clock=reloj)
    vistos = []
    tap.on_packet = lambda pkt, codec, params: vistos.append(pkt)
    return tap, vistos


def _item(pts=None):
    return {"data": b"\x00\x00\x00\x01\x65\x88\x84\x21", "codec": "h264",
            "keyframe": True, "params": [], "pts": pts}


def test_sin_pts_no_deriva_a_25fps():
    # Llegadas reales cada 1 s: no deben convertirse en pasos de 0.04 s.
    reloj = iter([1000.0, 1001.0, 1002.0])
    tap, vistos = _tap(lambda: next(reloj))
    for _ in range(3):
        tap._procesar(None, [_item(None)])
    assert [round(p.ts, 3) for p in vistos] == [1000.0, 1001.0, 1002.0]
    assert all(p.clock_domain == "receipt" and p.pts_synthetic for p in vistos)
    assert tap.stats["pts_sinteticos"] == 3
    assert tap.stats["pts_reales"] == 0


def test_sin_pts_misma_lectura_es_monotona_sin_inventar_captura():
    reloj = iter([1000.0, 1000.0])
    tap, vistos = _tap(lambda: next(reloj))
    for _ in range(2):
        tap._procesar(None, [_item(None)])
    assert vistos[1].ts > vistos[0].ts
    assert vistos[1].ts - vistos[0].ts <= 0.002
    assert vistos[1].clock_domain == "receipt"


def test_pts_real_conserva_diferencia():
    reloj = iter([500.0, 500.0])
    tap, vistos = _tap(lambda: next(reloj))
    tap._procesar(None, [_item(10.0), _item(10.10)])
    assert abs((vistos[1].ts - vistos[0].ts) - 0.10) < 1e-6
    assert all(p.clock_domain == "pts" and not p.pts_synthetic
               for p in vistos)
