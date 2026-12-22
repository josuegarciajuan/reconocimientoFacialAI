#!/usr/bin/env python3
"""RF V4.10 — D04: motivos de snapshot que distinguen espera de cola de pérdida.

V4.9 clasificaba una cola retrasada (`_packets[-1].ts < t1 - tol`) como
"ventana_evictada", descartando pases recuperables. Ahora:
  - cola aún no alcanza t1          -> waiting_tail
  - hueco interno hasta t1          -> capture_gap
  - inicio pedido desalojado        -> head_evicted (o sin_keyframe_previo)
"""
from motor.core.compressed_ring_buffer import CodecParams, CompressedPacket, CompressedRingBuffer


def _ring():
    r = CompressedRingBuffer(window_s=60.0, max_window_s=60.0, pre_s=1.0,
                             post_s=2.5, budget_bytes=64 * 1024 * 1024,
                             auto_gop=True, codec="h264",
                             codec_params=CodecParams("h264", 64, 48, b""))
    return r


def _feed(ring, t0, t1, step=1.0, gop=5.0, seq0=0):
    t = t0
    n = 0
    while t <= t1 + 1e-9:
        kf = (abs((t - t0) % gop) < 1e-9) or n == 0
        ring.append(CompressedPacket(seq0 + n, round(t, 3), b"x" * 16,
                                     keyframe=bool(kf), codec="h264"))
        n += 1
        t += step


def test_tail_lag_es_waiting_tail_no_ventana_evictada():
    ring = _ring()
    _feed(ring, 100.0, 102.0, step=1.0, gop=5.0)
    det = ring.snapshot_decodificable_detalle(100.0, 110.0)
    assert det["ok"] is False
    assert det["motivo"] == "waiting_tail"
    assert det["tail_ts"] <= 103.0


def test_hueco_interno_es_capture_gap():
    ring = CompressedRingBuffer(
        window_s=300.0, max_window_s=300.0, pre_s=1.0, post_s=2.5,
        budget_bytes=256 * 1024 * 1024, auto_gop=True, codec="h264",
        codec_params=CodecParams("h264", 64, 48, b""))
    ring.append(CompressedPacket(0, 100.0, b"x" * 16, keyframe=True))
    ring.append(CompressedPacket(1, 101.0, b"x" * 16, keyframe=False))
    # salto grande: no hay paquetes hasta t1, pero la cola SÍ está más allá.
    ring.append(CompressedPacket(2, 200.0, b"x" * 16, keyframe=True))
    det = ring.snapshot_decodificable_detalle(100.0, 115.0)
    assert det["ok"] is False
    assert det["motivo"] == "capture_gap"


def test_head_desalojada_queda_sin_keyframe_previo():
    ring = _ring()
    _feed(ring, 100.0, 160.0, step=1.0, gop=5.0)
    # El primer keyframe retenido está muy por delante de 101 -> sin_keyframe_previo
    ring_evict = CompressedRingBuffer(
        window_s=20.0, max_window_s=20.0, pre_s=1.0, post_s=2.5,
        budget_bytes=256 * 1024 * 1024, auto_gop=True, codec="h264",
        codec_params=CodecParams("h264", 64, 48, b""))
    _feed(ring_evict, 100.0, 160.0, step=1.0, gop=5.0)
    det = ring_evict.snapshot_decodificable_detalle(101.0, 104.0)
    assert det["ok"] is False
    assert det["motivo"] in ("sin_keyframe_previo", "keyframe_no_retenido",
                             "head_evicted")
    assert det["motivo"] != "waiting_tail"
