"""Tests V3/F4B: recuperación retrospectiva end-to-end y escalado gradual.

Usa paquetes comprimidos sintéticos y un decoder inyectable (simulado); sin
hardware, sin datos reales y sin decodificar vídeo real.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from motor.core.compressed_ring_buffer import (CodecParams,
                                               CompressedPacket)
from motor.core.hq_frame_provider import (CompressedRingProvider,
                                          NullHQFrameProvider,
                                          RetroRecoveryService,
                                          emparejar_temporal,
                                          priorizar_cercania)
from motor.core.hq_strategy import (PLAN_ESCALADO, HQStrategy,
                                    plan_escalado, retro_cameras_enabled)
from motor.core.resource_budget import PresupuestoGlobal

MB = 1024 * 1024


def _pkt(ts, *, keyframe=False, codec="h264", size=100):
    return CompressedPacket(seq=0, ts=float(ts), data=b"x" * size,
                            keyframe=bool(keyframe), codec=codec)


def _decoder_simulado(pkg, t0, t1):
    """Decoder falso: 'decodifica' un frame por paquete dentro de la ventana."""
    out = []
    for p in pkg.get("packets") or []:
        if t0 - 1e-6 <= p.ts <= t1 + 1e-6:
            out.append({"ts": p.ts, "frame": ("img", round(p.ts, 3))})
    return out


def _alimentar(svc, cam, t0, t1, *, fps=2.0, kf_every=2.0, codec="h264",
               size=100, params=None):
    if params is None:
        params = CodecParams(codec, 1920, 1080,
                             b"SPSPPS" if codec == "h264" else b"VPS")
    t = float(t0)
    dt = 1.0 / fps
    siguiente = float(t0)
    while t <= float(t1) + 1e-9:
        kf = t >= siguiente - 1e-9
        if kf:
            siguiente += float(kf_every)
        res = svc.registrar_paquete(
            cam, _pkt(t, keyframe=kf, codec=codec, size=size),
            codec=codec, codec_params=params if t == float(t0) else None)
        assert res["ok"] is True, res
        t += dt


def _svc(camaras=("14",), decoder=_decoder_simulado, **kw):
    entregas = []
    svc = RetroRecoveryService(
        camaras_activas=set(camaras), decoder=decoder,
        on_frames=lambda cid, frames, meta: entregas.append(
            (cid, [dict(f) for f in frames])),
        **kw)
    return svc, entregas


# ---------------------------------------------------------------------------
# Recuperación retrospectiva E2E
# ---------------------------------------------------------------------------


def test_recuperar_paso_1s_con_solicitud_hq_tardia():
    svc, entregas = _svc()
    _alimentar(svc, "14", 0.0, 12.0, fps=2.0, kf_every=2.0)
    # El búfer ya tiene hasta t=12 (2 s después de terminar el paso 9..10).
    res = svc.solicitar("14", 9.0, 10.0, motion_ts=9.5, trigger_ts=10.0)
    assert res["ok"] is True
    assert res["paquete"]["codec"] == "h264"
    assert res["paquete"]["keyframe_ts"] is not None
    assert res["paquete"]["decodable_independientemente"] is False
    assert res["frames_count"] > 0
    assert res["frames_count"] <= svc.max_frames
    assert any(abs(t - 9.0) < 0.01 for t in res["timestamps"])
    assert any(abs(t - 10.0) < 0.01 for t in res["timestamps"])
    assert res["anteriores_al_disparo"] >= 1
    assert res["pct_anteriores"] > 0.0
    # Entrega al consumidor y liberación inmediata de referencias.
    assert entregas and entregas[0][0] == "14"
    assert entregas[0][1][0]["frame"] is not None
    assert res["frames_refs_liberadas"] is True
    assert all(f["frame"] is None for f in res["frames"])
    assert res["recursos_liberados"] is True
    assert svc.stats()["recuperadas"] == 1
    assert res["wall_ms"] >= 0 and res["cpu_ms"] >= 0


def test_correspondencia_temporal_principal_substream():
    principal = [{"ts": 1.0, "frame": "p1"}, {"ts": 2.0, "frame": "p2"},
                 {"ts": 3.0, "frame": "p3"}]
    sub = [{"ts": 0.98, "frame": "s1"}, {"ts": 2.05, "frame": "s2"},
           {"ts": 2.95, "frame": "s3"}]
    emp = emparejar_temporal(principal, sub, max_delta_s=0.15)
    assert emp["emparejados"] == 3 and emp["cobertura"] == 1.0
    assert emp["desfase_max_s"] <= 0.05 + 1e-9
    deltas = [p["delta_s"] for p in emp["pares"]]
    assert deltas == pytest.approx([-0.02, 0.05, -0.05], abs=1e-4)
    # Sin correspondencia dentro de tolerancia.
    emp2 = emparejar_temporal(principal, [{"ts": 10.0, "frame": "x"}],
                              max_delta_s=0.1)
    assert emp2["emparejados"] == 0 and emp2["cobertura"] == 0.0
    # Prioridad por cercanía al movimiento útil.
    frames = [{"ts": 1.0}, {"ts": 2.0}, {"ts": 3.0}, {"ts": 4.0}]
    pri = priorizar_cercania(frames, 2.9, max_frames=2)
    assert [f["ts"] for f in pri] == [2.0, 3.0]


def test_recuperacion_tras_desconexion_y_reconexion():
    svc, _ = _svc()
    _alimentar(svc, "14", 0.0, 4.0)
    # Cámara desconectada: no llegan paquetes nuevos; el búfer retenido sirve.
    res = svc.solicitar("14", 3.0, 3.5, motion_ts=3.2, trigger_ts=3.5)
    assert res["ok"] is True and res["frames_count"] > 0
    # Reconexión con nuevo keyframe tras un hueco: se recupera de nuevo.
    _alimentar(svc, "14", 20.0, 22.0, params=CodecParams(
        "h264", 1920, 1080, b"SPSPPS"))
    res2 = svc.solicitar("14", 20.5, 21.0, motion_ts=20.8,
                         trigger_ts=21.0)
    assert res2["ok"] is True
    assert res2["paquete"]["keyframe_ts"] >= 20.0
    assert res2["frames_count"] > 0


def test_h264_y_h265_recuperables_por_camara():
    svc, _ = _svc(camaras=("14", "35"))
    _alimentar(svc, "14", 0.0, 6.0, codec="h264", kf_every=2.0)
    _alimentar(svc, "35", 0.0, 6.0, codec="h265", kf_every=2.0)
    r1 = svc.solicitar("14", 3.0, 4.0, motion_ts=3.5, trigger_ts=4.0)
    r2 = svc.solicitar("35", 3.0, 4.0, motion_ts=3.5, trigger_ts=4.0)
    assert r1["ok"] and r1["paquete"]["codec"] == "h264"
    assert r2["ok"] and r2["paquete"]["codec"] == "h265"
    assert r2["paquete"]["keyframe_ts"] is not None
    assert r1["frames_count"] > 0 and r2["frames_count"] > 0


# ---------------------------------------------------------------------------
# Presupuesto/memoria, fallos HQ seguros y >=99 % anteriores al disparo
# ---------------------------------------------------------------------------


def test_memoria_acotada_y_presupuesto_global_f2(tmp_path):
    pres = PresupuestoGlobal(str(tmp_path / "pres.json"),
                             limites={"buffer": 1200, "decoded": 0,
                                      "candidates": 0, "deferred": 0},
                             ttl_s=60)
    svc, _ = _svc(camaras=("14", "35"), presupuesto=pres,
                  owner_id="retro:test")
    for cam in ("14", "35"):
        for i in range(40):
            svc.registrar_paquete(
                cam, _pkt(i * 0.25, keyframe=(i % 4 == 0), size=100),
                codec="h264", codec_params=CodecParams(
                    "h264", 640, 480, b"SPS") if i == 0 else None)
    snap = pres.snapshot()
    assert snap["usado"]["buffer"] <= 1200
    total_ring = sum(r.bytes for r in svc.buffers.values())
    assert total_ring <= 1200
    for r in svc.buffers.values():
        assert r.stats()["sobre_presupuesto"] is False
        if len(r):
            assert r._packets[0].keyframe
    # Sin crecimiento ilimitado en bucle de ingesta.
    for i in range(200):
        svc.registrar_paquete(
            "14", _pkt(10 + i * 0.25, keyframe=(i % 4 == 0), size=100),
            codec="h264")
    assert sum(r.bytes for r in svc.buffers.values()) <= 1200
    svc.close()
    assert pres.snapshot()["usado"]["buffer"] == 0
    assert svc.stats()["buffers"] == 0


def test_hq_falla_sin_tumbar_captura_y_degradacion_segura():
    def decoder_roto(pkg, t0, t1):
        raise RuntimeError("decoder caído")

    svc, _ = _svc(decoder=decoder_roto)
    _alimentar(svc, "14", 0.0, 6.0)
    res = svc.solicitar("14", 3.0, 4.0, trigger_ts=4.0)
    assert res["ok"] is False
    assert res["degradado"] is True
    assert res["motivo"].startswith("error:RuntimeError")
    assert svc.fallos >= 1
    # El servicio sigue vivo y responde a la siguiente solicitud.
    res_sin = svc.solicitar("99", 1.0, 2.0)
    assert res_sin["ok"] is False and res_sin["motivo"] == "camara_no_activa"
    # Sin decoder también degrada de forma segura (no lanza).
    svc2, _ = _svc(decoder=None)
    _alimentar(svc2, "14", 0.0, 6.0)
    r2 = svc2.solicitar("14", 3.0, 4.0)
    assert r2["ok"] is False and r2["motivo"] == "decoder_no_disponible"
    # Sin buffer/configuración: no disponible, sin excepción.
    svc3, _ = _svc(camaras=("15",), decoder=_decoder_simulado)
    r3 = svc3.solicitar("14", 1.0, 2.0)
    assert r3["ok"] is False and r3["motivo"] == "camara_no_activa"


def test_porcentaje_anteriores_al_disparo_ge_99_en_eventos_evaluables():
    svc, _ = _svc(max_frames=8)
    eventos = 100
    con_anteriores = 0
    t_feed = 0.0
    for i in range(eventos):
        trigger = 10.0 + i * 0.5
        # Alimentar hasta trigger+1 s (cubre el evento y el post).
        while t_feed <= trigger + 1.0 + 1e-9:
            kf = int(round(t_feed * 2)) % 4 == 0  # keyframe cada 2 s (2 fps)
            svc.registrar_paquete(
                "14", _pkt(t_feed, keyframe=kf),
                codec="h264",
                codec_params=CodecParams("h264", 1920, 1080, b"SPSPPS")
                if t_feed == 0.0 else None)
            t_feed += 0.25
        res = svc.solicitar("14", trigger, trigger, motion_ts=trigger,
                            trigger_ts=trigger)
        if res["ok"] and res["anteriores_al_disparo"] >= 1:
            con_anteriores += 1
    pct = con_anteriores / eventos
    assert pct >= 0.99
    assert svc.stats()["solicitudes"] == eventos


# ---------------------------------------------------------------------------
# Activación gradual y proveedor
# ---------------------------------------------------------------------------


def test_activacion_por_lista_de_camaras_y_plan_escalado(monkeypatch):
    for k in ("RF_F4_RETRO_BUFFER", "RF_F4_RETRO_CAMERAS",
              "RF_F4_RETRO_CAMERAS_FORZAR"):
        monkeypatch.delenv(k, raising=False)
    assert retro_cameras_enabled() == set()
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", "14,35")
    # Sin flag global no se activa.
    assert retro_cameras_enabled() == set()
    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    assert retro_cameras_enabled() == {"14", "35"}
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", '["40", "41"]')
    assert retro_cameras_enabled() == {"40", "41"}

    plan = plan_escalado([str(i) for i in range(1, 43)])
    assert [e["grupo"] for e in PLAN_ESCALADO] == [3, 4, 8, None]
    assert len(plan["etapas"][0]["camaras"]) == 3
    assert len(plan["etapas"][1]["camaras"]) == 4
    assert len(plan["etapas"][2]["camaras"]) == 8
    assert len(plan["orden_sugerido"]) == 42
    assert len(set(plan["orden_sugerido"])) == 42
    assert "por lotes" in plan["nota"]


def test_provider_basico_y_servicio_en_runner(monkeypatch, tmp_path):
    # Proveedor sobre búfer comprimido (F4A) sigue funcionando.
    prov = CompressedRingProvider()
    assert prov.capabilities()["provider"] == "compressed_ring"
    assert prov.request_frame("14", 1.0) is None
    assert isinstance(NullHQFrameProvider(), object)
    assert NullHQFrameProvider().request_frame("14", 1.0) is None

    # Runner: flag off por defecto → sin servicio; con flag+lista → activo y
    # un fallo de HQ no rompe el estado/captura.
    from motor.stream_runner import StreamRunner
    monkeypatch.delenv("RF_F4_RETRO_BUFFER", raising=False)
    monkeypatch.delenv("RF_F4_RETRO_CAMERAS", raising=False)
    r_off = StreamRunner([], mode="shadow", inference=False, prewarm=False,
                         project_root=str(tmp_path),
                         resource_governor=False, storage_protection=False)
    assert r_off.status()["retro"]["enabled"] is False
    assert r_off.retro_registrar_paquete("14", _pkt(0.0, keyframe=True))[
        "motivo"] == "retro_desactivado"

    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", "14")
    r_on = StreamRunner([], mode="shadow", inference=False, prewarm=False,
                        project_root=str(tmp_path),
                        resource_governor=False, storage_protection=False)
    st = r_on.status()
    assert st["retro"]["enabled"] is True
    assert "14" in st["retro"]["activadas"]
    # Paquete en cámara activa se acepta; en no activa se rechaza.
    res = r_on.retro_registrar_paquete("14", _pkt(0.0, keyframe=True))
    assert res["ok"] is True
    res_no = r_on.retro_registrar_paquete("99", _pkt(0.0, keyframe=True))
    assert res_no["ok"] is False and res_no["motivo"] == "camara_no_activa"
    # Disparo de evento con decoder ausente: degrada seguro sin excepción.
    cand = SimpleNamespace(camera_id="14", frame_ts=1.0, local_id=1,
                           priority=1)
    r_on._retro_on_event(cand)
    # El runner sigue respondiendo (captura principal intacta).
    st2 = r_on.status()
    assert st2["retro"]["enabled"] is True and st2["retro"]["fallos"] >= 1
