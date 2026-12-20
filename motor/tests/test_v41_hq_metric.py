"""RF V4.1/R05.6 — métricas de recuperación HQ con conjuntos compatibles.

Antes: ``pct_anteriores_global = frames_anteriores / frames_entregados`` mezclaba
seleccionados (numerador) con entregados (denominador) → podía superar 1.0
(p. ej. 15/8 = 1.875). Ahora el numerador son los anteriores REALMENTE
entregados (delivered_ts del acuse), compatibles con frames_entregados, y sin
denominador se devuelve ``None`` (sin datos) en lugar de 0/éxito.
"""
from __future__ import annotations

from motor.core.compressed_ring_buffer import CodecParams, CompressedPacket
from motor.core.hq_frame_provider import RetroRecoveryService


def _pkt(ts, *, keyframe=False, codec="h264", size=100):
    return CompressedPacket(seq=0, ts=float(ts), data=b"x" * size,
                            keyframe=bool(keyframe), codec=codec)


def _decoder(pkg, t0, t1):
    return [{"ts": p.ts, "frame": ("img", round(p.ts, 3))}
            for p in pkg.get("packets") or []
            if t0 - 1e-6 <= p.ts <= t1 + 1e-6]


def _alimentar(svc, cam, t0, t1, fps=2.0, kf_every=2.0):
    params = CodecParams("h264", 1920, 1080, b"SPSPPS")
    t = float(t0)
    dt = 1.0 / fps
    siguiente = float(t0)
    while t <= float(t1) + 1e-9:
        kf = t >= siguiente - 1e-9
        if kf:
            siguiente += float(kf_every)
        res = svc.registrar_paquete(
            cam, _pkt(t, keyframe=kf), codec="h264",
            codec_params=params if t == float(t0) else None)
        assert res["ok"] is True
        t += dt


def test_metrica_anteriores_no_supera_100_con_entrega_parcial():
    # Entrega SOLO el primer fotograma de la selección (parcial). Antes daba
    # seleccionados/entregados > 1; ahora anteriores_entregados/frames_entregados.
    def deliver(cid, frames, meta):
        if not frames:
            return {"ok": False, "delivered": 0, "bytes": 0,
                    "bytes_accessible": False, "reserved": False,
                    "motivo": "vacio", "delivered_ts": []}
        f0 = frames[0]
        return {"ok": True, "delivered": 1, "bytes": 10,
                "bytes_accessible": True, "reserved": True, "motivo": "",
                "delivered_ts": [float(f0["ts"])]}

    svc = RetroRecoveryService(camaras_activas={"14"}, decoder=_decoder,
                               deliver=deliver)
    _alimentar(svc, "14", 0.0, 12.0)
    res = svc.solicitar("14", 5.0, 10.0, motion_ts=9.5, trigger_ts=10.0)
    st = svc.stats()
    # La selección tiene varios anteriores pero solo se entregó uno.
    assert st["frames_entregados"] == 1
    assert st["frames_anteriores"] >= 2          # seleccionados (puede ser >1)
    assert st["frames_anteriores_entregados"] == 1
    pct = st["pct_anteriores_global"]
    assert pct is not None and 0.0 <= pct <= 1.0
    assert pct == 1.0
    assert res["anteriores_entregados"] == 1
    assert st["eventos_con_anterior_disponible"] == 1
    assert st["eventos_con_anterior_entregada"] == 1


def test_metrica_sin_entrega_deja_cero_anteriores_entregados():
    def deliver(cid, frames, meta):
        return {"ok": False, "delivered": 0, "bytes": 0,
                "bytes_accessible": False, "reserved": False,
                "motivo": "rechazado", "delivered_ts": []}

    svc = RetroRecoveryService(camaras_activas={"14"}, decoder=_decoder,
                               deliver=deliver)
    _alimentar(svc, "14", 0.0, 12.0)
    res = svc.solicitar("14", 5.0, 10.0, motion_ts=9.5, trigger_ts=10.0)
    st = svc.stats()
    assert st["frames_entregados"] == 0
    assert st["frames_anteriores_entregados"] == 0
    # Sin denominador -> sin datos (None), no 0/éxito.
    assert st["pct_anteriores_global"] is None
    assert res["anteriores_entregados"] == 0


def test_metrica_sin_solicitudes_devuelve_sin_datos():
    svc = RetroRecoveryService(camaras_activas={"14"}, decoder=_decoder,
                               deliver=lambda cid, frames, meta: {"ok": True,
                                                                 "delivered": 0})
    st = svc.stats()
    assert st["pct_anteriores_global"] is None
    assert st["pct_eventos_con_anterior"] is None
