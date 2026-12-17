"""Tests V3/F4A: búfer circular comprimido + estrategia HQ por cámara.

Sin hardware ni datos reales: paquetes sintéticos H.264/H.265 y capacidades
inyectadas.
"""
from __future__ import annotations

import json

import pytest

from motor.core import compressed_ring_buffer as crb
from motor.core import hq_strategy as hs
from motor.core.compressed_ring_buffer import (CodecParams,
                                               CompressedPacket,
                                               CompressedRingBuffer)
from motor.core.hq_frame_provider import (CompressedRingProvider,
                                          NullHQFrameProvider)
from motor.core.resource_budget import PresupuestoGlobal

MB = 1024 * 1024


def _paquete(ts, *, keyframe=False, codec="h264", size=100):
    return CompressedPacket(seq=0, ts=float(ts), data=b"x" * int(size),
                            keyframe=bool(keyframe), codec=codec)


def _ring(**kw):
    base = dict(pre_s=4.0, post_s=3.0, window_s=7.0,
                budget_bytes=10 * MB, codec="h264")
    base.update(kw)
    r = CompressedRingBuffer(**base)
    r.configurar_codec(CodecParams(r.codec, 1920, 1080,
                                   b"SPSPPS" if r.codec == "h264" else b"VPS"))
    return r


def _llenar_gops(ring, t0, t1, *, fps=4.0, keyframe_every_s=2.0,
                 codigo="h264", size=100):
    """Añade paquetes de t0 a t1 con keyframes periódicos."""
    t = float(t0)
    k = 0
    dt = 1.0 / fps
    siguiente_kf = float(t0)
    while t <= float(t1) + 1e-9:
        kf = t >= siguiente_kf - 1e-9
        if kf:
            siguiente_kf += float(keyframe_every_s)
        ring.append(_paquete(t, keyframe=kf, codec=codigo, size=size))
        t += dt
        k += 1


# ---------------------------------------------------------------------------
# Flags, ventana y estimación
# ---------------------------------------------------------------------------


def test_flag_y_ventana_por_defecto_configurable(monkeypatch):
    monkeypatch.delenv("RF_F4_RETRO_BUFFER", raising=False)
    assert crb.retro_buffer_enabled() is False
    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    assert crb.retro_buffer_enabled() is True
    for k in ("RF_F4_RETRO_PRE_S", "RF_F4_RETRO_POST_S",
              "RF_F4_RETRO_WINDOW_S", "RF_F4_RETRO_BUDGET_MB"):
        monkeypatch.delenv(k, raising=False)
    v = crb.ventana_por_defecto()
    assert v["pre_s"] == 4.0 and v["post_s"] == 3.0 and v["window_s"] == 7.0
    assert v["budget_mb"] == 512 and v["budget_bytes"] == 512 * MB
    monkeypatch.setenv("RF_F4_RETRO_PRE_S", "2")
    monkeypatch.setenv("RF_F4_RETRO_POST_S", "1")
    monkeypatch.setenv("RF_F4_RETRO_WINDOW_S", "5")
    monkeypatch.setenv("RF_F4_RETRO_BUDGET_MB", "4096")
    v2 = crb.ventana_por_defecto()
    assert v2["pre_s"] == 2.0 and v2["post_s"] == 1.0 and v2["window_s"] == 5.0
    assert v2["budget_mb"] == 2048  # ampliable pero acotado a 2 GB
    est = crb.estimar_memoria_camara(4.0, 7.0)
    assert est["bytes"] == 3_500_000
    assert est["mb"] == pytest.approx(3.5, abs=0.01)
    total = hs.estimar_total(42, perfil="DUAL_COMPRESSED")
    assert total["total_bytes"] == 147_000_000
    assert total["total_mb"] == pytest.approx(147.0, abs=0.1)


# ---------------------------------------------------------------------------
# Paquetes, ventana pre/post, keyframe anterior y parámetros de códec
# ---------------------------------------------------------------------------


def test_recuperacion_keyframe_anterior_parametros_y_paso_tardio():
    r = _ring(codec="h264")
    assert r.codec_params is not None
    _llenar_gops(r, 0.0, 12.0, fps=2.0, keyframe_every_s=2.0)
    st = r.stats()
    assert st["indice"]["packets"] > 0
    assert st["indice"]["keyframes"] >= 2
    assert st["codec"] == "h264"
    assert st["codec_params"]["codec"] == "h264"
    # Paso de 1 s (t=9..10) con solicitud tardía (el búfer ya tiene hasta 12 s,
    # 2 s después de terminar el paso; la ventana post es 3 s).
    rec = r.recover(9.0, 10.0)
    assert rec is not None
    assert rec["cubre_evento"] is True
    assert rec["decodable_independientemente"] is False
    assert rec["requiere_keyframe"] is True
    assert rec["incluye_keyframe_y_parametros"] is True
    assert rec["codec_params"].codec == "h264"
    assert rec["codec_params"].extradata == b"SPSPPS"
    # El primer paquete del paquete recuperado SIEMPRE es un keyframe.
    assert rec["packets"][0].keyframe is True
    assert rec["keyframe_ts"] == rec["packets"][0].ts <= 9.0
    # Incluye los paquetes del paso (t=9..10).
    tss = [p.ts for p in rec["packets"]]
    assert any(abs(t - 9.0) < 1e-6 for t in tss)
    assert any(abs(t - 10.0) < 1e-6 for t in tss)
    assert rec["first_ts"] <= 9.0 and rec["last_ts"] >= 10.0
    # Los paquetes anteriores al keyframe no se incluyen.
    assert all(p.ts >= rec["keyframe_ts"] for p in rec["packets"])


def test_h265_y_rechazos_de_codec_y_paquetes_aislados():
    r = _ring(codec="h265")
    r.configurar_codec(CodecParams("h265", 2560, 1440, b"VPS_SPS_PPS"))
    _llenar_gops(r, 0.0, 4.0, fps=2.0, keyframe_every_s=2.0, codigo="h265")
    rec = r.recover(1.0, 2.0)
    assert rec is not None and rec["codec"] == "h265"
    assert rec["codec_params"].extradata == b"VPS_SPS_PPS"
    assert rec["packets"][0].keyframe
    # Códec distinto en el mismo búfer → rechazado.
    res = r.append(_paquete(5.0, keyframe=True, codec="h264"))
    assert res["ok"] is False and res["motivo"] == "codec_distinto"
    # Paquete aislado no-key antes del primer keyframe → rechazado.
    r2 = _ring(codec="h264")
    res2 = r2.append(_paquete(0.0, keyframe=False))
    assert res2["ok"] is False and res2["motivo"] == "sin_keyframe_previo"
    assert r2.stats()["desplazados_sin_keyframe"] == 1
    # Sin parámetros de códec no se considera recuperable.
    r3 = CompressedRingBuffer(codec="h264", pre_s=4, post_s=3, window_s=7,
                              budget_bytes=10 * MB)
    r3.append(_paquete(0.0, keyframe=True))
    r3.append(_paquete(0.5))
    assert r3.recover(0.2, 0.4) is None
    # Evento completamente anterior al primer keyframe → None.
    r4 = _ring()
    _llenar_gops(r4, 5.0, 8.0, fps=2.0, keyframe_every_s=2.0)
    assert r4.recover(-10.0, -9.0) is None


# ---------------------------------------------------------------------------
# Presupuesto, evicción por GOP y liberación
# ---------------------------------------------------------------------------


def test_presupuesto_respetado_sin_crecimiento_ilimitado_y_recuperable():
    r = _ring(window_s=100.0, pre_s=4.0, post_s=3.0,
              budget_bytes=1000)
    max_bytes = 0
    for i in range(80):
        ts = i * 0.25
        kf = (i % 4 == 0)  # keyframe cada 1 s
        res = r.append(_paquete(ts, keyframe=kf, size=100))
        assert res["ok"] is True
        max_bytes = max(max_bytes, r.bytes)
        assert r.bytes <= 1000
    st = r.stats()
    assert st["bytes"] <= 1000 and max_bytes <= 1000
    assert st["evicted_packets"] > 0 and st["evicted_gops"] > 0
    assert st["sobre_presupuesto"] is False
    assert len(r) <= 10
    # Invariante: el búfer empieza en keyframe y la recuperación funciona.
    assert r._packets[0].keyframe is True
    rec = r.recover(15.0, 16.0)
    assert rec is not None and rec["packets"][0].keyframe
    # Paquete mayor que todo el presupuesto → rechazado (no rompe el límite).
    res_grande = r.append(_paquete(30.0, keyframe=True, size=2000))
    assert res_grande["ok"] is False
    assert res_grande["motivo"] == "paquete_sobre_presupuesto"
    assert r.bytes <= 1000


def test_liberacion_determinista_y_presupuesto_global_f2(tmp_path):
    r = _ring(budget_bytes=10000)
    _llenar_gops(r, 0.0, 2.0, fps=2.0, keyframe_every_s=1.0)
    assert r.bytes > 0
    lib = r.clear()
    assert lib["bytes_liberados"] > 0 and lib["paquetes_liberados"] > 0
    assert r.bytes == 0 and len(r) == 0
    assert r.clear()["bytes_liberados"] == 0
    assert r.stats()["indice"]["keyframes"] == 0

    # Presupuesto global F2: las reservas se sincronizan con los paquetes.
    pres = PresupuestoGlobal(str(tmp_path / "pres.json"),
                             limites={"buffer": 500, "decoded": 0,
                                      "candidates": 0, "deferred": 0},
                             ttl_s=60)
    r2 = CompressedRingBuffer(pre_s=4, post_s=3, window_s=100.0,
                              budget_bytes=10000, codec="h264",
                              presupuesto=pres, owner_id="ring:test")
    r2.configurar_codec(CodecParams("h264", 640, 480, b"SPS"))
    for i in range(20):
        r2.append(_paquete(i * 0.25, keyframe=(i % 4 == 0), size=100))
    snap = pres.snapshot()
    assert snap["usado"]["buffer"] <= 500
    assert snap["usado"]["buffer"] == r2.stats()["reservado_f2"]
    assert r2.bytes <= 500
    assert len(r2) >= 1 and r2._packets[0].keyframe
    r2.release()
    assert pres.snapshot()["usado"]["buffer"] == 0


# ---------------------------------------------------------------------------
# Estrategia HQ por cámara (hq_strategy)
# ---------------------------------------------------------------------------


def test_estrategia_defaults_seguros_y_config_por_camara(monkeypatch):
    for k in ("RF_F4_HQ_STRATEGY", "RF_F4_DEFAULT_PROFILE", "RF_F4_PROFILE",
              "RF_F4_CAMERA_PROFILES"):
        monkeypatch.delenv(k, raising=False)
    assert hs.strategy_enabled() is False
    strat = hs.HQStrategy()
    assert strat.default_profile == "MAIN_WARM"  # nunca DUAL_COMPRESSED
    assert strat.perfil("14") == "MAIN_WARM"
    # DUAL_COMPRESSED sin configuración explícita por cámara → bloqueado.
    d = strat.asignar("14", "DUAL_COMPRESSED", explicito=False)
    assert d.perfil == "MAIN_WARM" and d.degradado is True
    assert "explícita" in d.motivo
    assert strat.bloqueados_globales == 1
    # Con configuración explícita por cámara sí se acepta.
    d2 = strat.asignar("14", "DUAL_COMPRESSED", explicito=True)
    assert d2.perfil == "DUAL_COMPRESSED" and d2.degradado is False
    # Capacidades: sin main → SUB_ONLY; NVR sin NVR → SUB_ONLY.
    d3 = strat.asignar("15", "MAIN_WARM", soporta_main=False, explicito=True)
    assert d3.perfil == "SUB_ONLY" and d3.degradado
    d4 = strat.asignar("16", "NVR_REPLAY", soporta_nvr=False, explicito=True)
    assert d4.perfil == "SUB_ONLY"
    d5 = strat.asignar("17", "NVR_REPLAY", soporta_nvr=True, explicito=True)
    assert d5.perfil == "NVR_REPLAY"
    # Perfil inválido → default seguro.
    d6 = strat.asignar("18", "INVENTADO", explicito=True)
    assert d6.perfil == "MAIN_WARM" and d6.degradado


def test_estrategia_env_global_dual_no_se_expande_ni_por_camara(monkeypatch):
    monkeypatch.setenv("RF_F4_HQ_STRATEGY", "1")
    monkeypatch.setenv("RF_F4_PROFILE", "DUAL_COMPRESSED")
    monkeypatch.delenv("RF_F4_CAMERA_PROFILES", raising=False)
    monkeypatch.setenv("RF_F4_DEFAULT_PROFILE", "DUAL_COMPRESSED")
    strat = hs.HQStrategy.desde_entorno()
    # Un perfil "explícito" global no se expande a todas las cámaras.
    assert strat.default_profile == "MAIN_WARM"
    assert strat.bloqueados_globales == 1
    plan = strat.plan([str(i) for i in range(14, 56)])
    assert all(p != "DUAL_COMPRESSED" for p in plan["por_camara"].values())
    assert plan["distribucion"]["DUAL_COMPRESSED"] == 0
    # Configuración por cámara explícita sí lo permite.
    monkeypatch.delenv("RF_F4_PROFILE", raising=False)
    monkeypatch.setenv("RF_F4_DEFAULT_PROFILE", "MAIN_WARM")
    monkeypatch.setenv("RF_F4_CAMERA_PROFILES",
                       json.dumps({"14": "DUAL_COMPRESSED",
                                   "35": "DUAL_COMPRESSED"}))
    strat2 = hs.HQStrategy.desde_entorno()
    assert strat2.perfil("14") == "DUAL_COMPRESSED"
    assert strat2.perfil("15") == "MAIN_WARM"
    plan2 = strat2.plan(["14", "15", "35"])
    assert plan2["por_camara"]["14"] == "DUAL_COMPRESSED"
    assert plan2["por_camara"]["35"] == "DUAL_COMPRESSED"
    assert plan2["por_camara"]["15"] == "MAIN_WARM"
    assert plan2["buffer_bytes_estimado"] == 2 * 3_500_000


def test_estrategia_presupuesto_red_y_emergencia():
    strat = hs.HQStrategy(perfiles_camara={"14": "DUAL_COMPRESSED",
                                           "35": "DUAL_COMPRESSED"},
                          perfiles_explicitos={"14", "35"},
                          budget_bytes=4 * MB, bitrate_mbps=4.0,
                          window_s=7.0)
    plan = strat.plan(["14", "35"])
    # 2 × 3.5 MB > 4 MiB → se degrada una cámara (determinista).
    assert sum(1 for p in plan["por_camara"].values()
               if p == "DUAL_COMPRESSED") == 1
    assert plan["buffer_bytes_estimado"] <= 4 * MB
    degradadas = [d for d in plan["decisiones"] if d["degradado"]]
    assert degradadas and degradadas[0]["motivo"] == "presupuesto_buffer_excedido"

    # Red insuficiente: 3 cámaras DUAL (24 Mbps estimados) con 10 Mbps → degrada.
    strat2 = hs.HQStrategy(
        perfiles_camara={"1": "DUAL_COMPRESSED", "2": "DUAL_COMPRESSED",
                         "3": "DUAL_COMPRESSED"},
        perfiles_explicitos={"1", "2", "3"}, budget_bytes=100 * MB)
    plan2 = strat2.plan(["1", "2", "3"], red_disponible_mbps=10.0)
    assert plan2["red_excedida"] is True
    demanda = sum(hs.COSTES[p]["red_mbps"]
                  for p in plan2["por_camara"].values())
    assert demanda <= 10.0

    # Emergencia: gobernador CRÍTICO o recursos no disponibles → SUB_ONLY.
    strat3 = hs.HQStrategy(perfiles_camara={"14": "DUAL_COMPRESSED"},
                           perfiles_explicitos={"14"})
    for kwargs in ({"governor_state": "CRITICO"},
                   {"memoria_ok": False}, {"red_ok": False},
                   {"governor_state": "ALTO"}):
        p = strat3.plan(["14", "15"], **kwargs)
        assert p["emergencia"] is True
        assert all(x == "SUB_ONLY" for x in p["por_camara"].values())
        assert all(d["motivo"].startswith("emergencia")
                   for d in p["decisiones"])


def test_hq_frame_provider_esqueleto_y_basico():
    null = NullHQFrameProvider()
    assert isinstance(null, __import__(
        "motor.core.hq_frame_provider", fromlist=["HQFrameProvider"]
    ).HQFrameProvider)
    assert null.capabilities()["provider"] == "null"
    assert null.available("14") is False
    assert null.request_frame("14", 1.0) is None
    null.close()

    r = _ring()
    _llenar_gops(r, 0.0, 4.0, fps=2.0, keyframe_every_s=2.0)
    prov = CompressedRingProvider({"14": r})
    assert prov.available("14") and not prov.available("15")
    rec = prov.request_frame("14", 2.0)
    assert rec is not None
    assert rec["decodable_independientemente"] is False
    assert rec["packets"][0].keyframe is True
    assert prov.stats()["recuperadas"] == 1
    prov.close()
    assert prov.stats()["buffers"] == 0
    assert r.bytes == 0
