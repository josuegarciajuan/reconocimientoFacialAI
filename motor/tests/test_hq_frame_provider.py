"""Tests V3/F4B: recuperación retrospectiva end-to-end y escalado gradual.

Usa paquetes comprimidos sintéticos y un decoder inyectable (simulado); sin
hardware, sin datos reales y sin decodificar vídeo real.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from motor.core.compressed_ring_buffer import (CodecParams,
                                               CompressedPacket,
                                               CompressedRingBuffer)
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
    # Con F3/V2 la primera evidencia tiene prioridad 0 (no NEW_EVENT=1):
    # el trigger debe reconocerla igualmente.
    assert r_on._es_primer_candidato(SimpleNamespace(priority=0)) is True
    assert r_on._es_primer_candidato(SimpleNamespace(priority=1)) is True
    assert r_on._es_primer_candidato(SimpleNamespace(priority=4)) is False
    r_on._retro_on_event(SimpleNamespace(camera_id="14", frame_ts=2.0,
                                         local_id=1, priority=0))
    # F4B-FIX5: el decode es asíncrono (fuera de `_on_candidate`); se espera a
    # que el worker procese la solicitud sin bloquear la captura.
    import time as _time
    limite = _time.time() + 3.0
    while _time.time() < limite:
        if r_on.status()["retro"]["fallos"] >= 1:
            break
        _time.sleep(0.05)
    # El runner sigue respondiendo (captura principal intacta).
    st2 = r_on.status()
    assert st2["retro"]["enabled"] is True and st2["retro"]["fallos"] >= 1
    assert st2["retro"]["async_decode"] is True
    r_on.close_retro()


# ---------------------------------------------------------------------------
# FIX F4B: fuente REAL de paquetes (ffmpeg demux) y decoder real
# ---------------------------------------------------------------------------

import shutil
import subprocess as _sub


def _generar_ts(path, codec):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "1.2"]
    if codec == "h264":
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "5"]
    else:
        cmd += ["-c:v", "libx265", "-pix_fmt", "yuv420p", "-x265-params",
                "keyint=5:min-keyint=5:scenecut=0"]
    cmd += ["-f", "mpegts", str(path)]
    r = _sub.run(cmd, capture_output=True, text=True, timeout=30)
    return r.returncode == 0 and path.exists() and path.stat().st_size > 0


need_ffmpeg = pytest.mark.skipif(
    not shutil.which("ffmpeg"), reason="ffmpeg no disponible")


@need_ffmpeg
@pytest.mark.parametrize("codec", ["h264", "h265"])
def test_demux_ts_real_keyframe_params_y_decoder_ffmpeg(tmp_path, codec):
    from motor.core.compressed_ring_buffer import CompressedPacket
    from motor.core.hq_frame_provider import (TSDemuxer,
                                              decodificar_ventana_ffmpeg)
    ts = tmp_path / f"{codec}.ts"
    if not _generar_ts(ts, codec):
        pytest.skip(f"ffmpeg no puede codificar {codec}")
    raw = ts.read_bytes()
    d = TSDemuxer()
    salida = []
    for i in range(0, len(raw), 4096):
        salida.extend(d.feed(raw[i:i + 4096]))
    salida.extend(d.flush())
    from motor.core.hq_frame_provider import (_payload_pes,
                                              inspeccionar_annexb)
    packets = []
    params = None
    kfs = 0
    for item in salida:
        if item.get("codec") != codec or not item.get("data"):
            continue
        payload = item["data"]
        if payload[:3] == b"\x00\x00\x01":
            payload = _payload_pes(payload)
        if not payload:
            continue
        info = inspeccionar_annexb(payload, codec)
        if info["keyframe"]:
            kfs += 1
        if params is None and info["parametros"]:
            params = CodecParams(codec, 320, 240, b"".join(info["parametros"]))
        packets.append((item.get("pts"), payload, bool(info["keyframe"])))
    assert d.codec == codec
    assert len(packets) >= 8
    assert kfs >= 1
    assert params is not None and len(params.extradata) > 0
    # Alimentar el búfer con los paquetes reales (timestamps normalizados).
    ring = CompressedRingBuffer(codec=codec, pre_s=4, post_s=3, window_s=7,
                                budget_bytes=10 * MB)
    ring.configurar_codec(params)
    base = 1000.0
    t0_pts = packets[0][0] or 0.0
    for pts, payload, kf in packets:
        res = ring.append(CompressedPacket(
            0, base + ((pts or t0_pts) - t0_pts), payload, kf, codec))
        assert res["ok"] is True
    rec = ring.recover(base + 0.2, base + 0.7)
    assert rec is not None and rec["packet_count"] >= 1
    # Decoder REAL con ffmpeg: decodifica la ventana desde el keyframe.
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"],
                                        rec["last_ts"])
    assert len(frames) >= 1
    assert all(f["frame"] is not None for f in frames)
    assert all(hasattr(f["frame"], "shape") for f in frames)
    # Servicio E2E con decoder real integrado (frames anteriores al disparo).
    svc, entregas = _svc(camaras=("14",), decoder=decodificar_ventana_ffmpeg)
    for pts, payload, kf in packets:
        rr = svc.registrar_paquete(
            "14", CompressedPacket(
                0, base + ((pts or t0_pts) - t0_pts), payload, kf, codec),
            codec=codec,
            codec_params=params if pts == packets[0][0] else None)
        assert rr["ok"] is True
    res = svc.solicitar("14", base + 0.2, base + 0.7,
                        motion_ts=base + 0.5, trigger_ts=base + 0.7)
    assert res["ok"] is True and res["frames_count"] >= 1
    assert res["paquete"]["codec"] == codec
    assert res["anteriores_al_disparo"] >= 1
    assert res["frames_refs_liberadas"] is True
    assert entregas and entregas[0][1]


@need_ffmpeg
def test_ffmpeg_packet_tap_archivo_real_y_parada_limpia(tmp_path):
    from motor.core.hq_frame_provider import FFmpegPacketTap
    ts = tmp_path / "tap_h264.ts"
    if not _generar_ts(ts, "h264"):
        pytest.skip("ffmpeg no puede codificar h264")
    recibidos = []

    def on_packet(pkt, codec, params):
        recibidos.append((pkt.ts, pkt.keyframe, codec,
                          bool(params and params.extradata)))

    tap = FFmpegPacketTap(str(ts), on_packet, reconnect_s=0.1,
                          name="tap-test")
    tap.start()
    import time as _time
    limite = _time.time() + 8.0
    while _time.time() < limite and not recibidos:
        _time.sleep(0.05)
    tap.stop()
    assert recibidos
    assert any(kf for _ts, kf, _c, _p in recibidos)
    assert all(c == "h264" for _ts, _kf, c, _p in recibidos)
    assert any(p for _ts, _kf, _c, p in recibidos)
    assert tap._proc is None
    assert tap._thread is None or not tap._thread.is_alive()
    assert tap.stats["paquetes"] >= 1 and tap.stats["keyframes"] >= 1


def test_ffmpeg_tap_fallo_aislado_no_rompe_y_stop_limpio():
    from motor.core.hq_frame_provider import FFmpegPacketTap
    tap = FFmpegPacketTap("rtsp://127.0.0.1:1/nope", lambda *a: None,
                          ffmpeg_bin="/no/existe/ffmpeg",
                          reconnect_s=0.1, name="tap-fallo")
    tap.start()
    import time as _time
    _time.sleep(0.3)
    assert tap.stats["errores"] >= 1 or tap.stats["reinicios"] >= 1
    tap.stop()
    assert tap._proc is None
    assert tap._thread is None or not tap._thread.is_alive()


def test_runner_taps_solo_camaras_piloto(monkeypatch, tmp_path):
    import motor.core.hq_frame_provider as hfp
    from motor.stream_runner import CameraSpec, StreamRunner

    creados = []

    class _FakeTap:
        def __init__(self, url, on_packet, *, name="", **kw):
            creados.append({"url": url, "name": name})
            self.url = url
            self.stats = {"paquetes": 0}
            self.started = False
            self.stopped = False

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(hfp, "FFmpegPacketTap", _FakeTap)
    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", "14")
    specs = [
        CameraSpec(local_id=1, camera_id="14",
                   url="rtsp://u:p@h/cam?channel=1&subtype=0"),
        CameraSpec(local_id=1, camera_id="15",
                   url="rtsp://u:p@h/cam?channel=2&subtype=0"),
    ]
    r = StreamRunner(specs, mode="shadow", inference=False, prewarm=False,
                     project_root=str(tmp_path), resource_governor=False,
                     storage_protection=False)
    assert set(r._retro_taps) == {"14"}
    assert creados and "14" in creados[0]["name"]
    assert all("15" not in c["name"] for c in creados)
    assert r.status()["retro"]["taps"].get("14") is not None
    r.close_retro()
    assert r._retro_taps == {}


# ---------------------------------------------------------------------------
# FIX F4B (intento 4): decoder robusto + diagnóstico de stderr
# ---------------------------------------------------------------------------


def test_codec_desde_nal_no_confunde_slice_h264_con_h265():
    """Un slice H.264 (p. ej. 0x41) no debe detectarse como H.265 VPS."""
    from motor.core.hq_frame_provider import AnnexBParser, _codec_desde_nal
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x41\x9a\x00\x00") == "h264"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x01\x9a\x00\x00") == "h264"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x67\xf4\x00\x1e") == "h264"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x68\xce\x0f\x19") == "h264"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x48\xce\x0f\x19") == "h264"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x65\x88\x84\x00") == "h264"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x40\x01\x0c\x01") == "h265"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x42\x01\x01\x01") == "h265"
    assert _codec_desde_nal(b"\x00\x00\x00\x01\x26\x01\xaf\x06") == "h265"
    # Flujo que arranca en mitad de GOP (primer NAL un slice 0x41):
    # antes se detectaba h265 y se perdían todos los keyframes.
    raw = (b"\x00\x00\x00\x01\x41\x9a\x01\x02"
           b"\x00\x00\x00\x01\x41\x9a\x03\x04"
           b"\x00\x00\x00\x01\x65\x88\x84\x21\xa0"
           b"\x00\x00\x00\x01\x41\x9a\x05\x06")
    p = AnnexBParser()
    aus = p.feed(raw) + p.flush()
    assert p.codec == "h264"
    assert any(a["keyframe"] for a in aus)
    assert all(a["codec"] == "h264" for a in aus)


def test_annexb_parser_params_son_nals_reales_no_ceros():
    """Regresión FIX4: ``params`` debe llevar los NALs SPS/PPS reales."""
    from motor.core.hq_frame_provider import AnnexBParser
    sps = b"\x00\x00\x00\x01\x67\xf4\x00\x1e"
    pps = b"\x00\x00\x00\x01\x68\xce\x0f\x19"
    idr = b"\x00\x00\x00\x01\x65\x88\x84\x21\xa0\x11\x22"
    pnal = b"\x00\x00\x00\x01\x41\x9a\x01\x02\x03\x04"
    p = AnnexBParser()
    aus = p.feed(sps + pps + idr + pnal) + p.flush()
    assert p.codec == "h264"
    assert len(aus) >= 2
    assert aus[0]["keyframe"] is True and aus[1]["keyframe"] is False
    for au in aus:
        assert au["params"] == [sps, pps]
        assert all(x.startswith(b"\x00\x00\x00\x01") for x in au["params"])
    # El AU del keyframe conserva SPS/PPS in-band.
    assert aus[0]["data"].startswith(sps + pps)


def test_detectar_codec_annexb_y_parametros_validos():
    from motor.core.hq_frame_provider import (_detectar_codec_annexb,
                                              _parametros_validos)
    h264 = b"\x00\x00\x00\x01\x67\xf4\x00\x1e\x00\x00\x00\x01\x68\xce\x0f" \
           b"\x00\x00\x00\x01\x65\x88\x84\x21"
    h265 = b"\x00\x00\x00\x01\x40\x01\x0c\x01\xff\xff\x00\x00\x00\x01" \
           b"\x42\x01\x01\x01\x60\x00\x00\x00\x01\x44\x01\xc1" \
           b"\x00\x00\x00\x01\x26\x01\xaf\x06"
    assert _detectar_codec_annexb(h264) == "h264"
    assert _detectar_codec_annexb(h265) == "h265"
    assert _parametros_validos(b"\x00\x00\x00\x01\x67\xf4\x00\x1e"
                               b"\x00\x00\x00\x01\x68\xce\x0f", "h264")
    assert not _parametros_validos(b"\x00" * 40, "h264")
    assert not _parametros_validos(b"", "h264")
    assert not _parametros_validos(b"\x00\x00\x00\x01\x67\xf4\x00\x1e",
                                   "hevc")


def test_sanitizar_stderr_sin_urls_ni_credenciales():
    from motor.core.hq_frame_provider import _sanitizar_stderr
    txt = (b"[rtsp @ 0x1] Error abriendo rtsp://user:secreta@10.0.0.5:554/"
           b"cam?token=abc123: Connection refused\n"
           b"Invalid data found when processing input")
    limpio = _sanitizar_stderr(txt)
    assert "rtsp://***" in limpio
    assert "secreta" not in limpio and "abc123" not in limpio
    assert "10.0.0.5" not in limpio
    assert "Invalid data" in limpio


def test_decodificar_rechaza_ventana_sin_keyframe_y_diagnostica():
    from motor.core.hq_frame_provider import decodificar_ventana_ffmpeg
    params = CodecParams("h264", 320, 240, b"\x00\x00\x00\x01\x67\xf4\x00"
                         b"\x00\x00\x00\x01\x68\xce\x0f")
    sin_kf = {"codec": "h264", "codec_params": params,
              "packets": [CompressedPacket(0, 1.0, b"\x00\x00\x00\x01\x41"
                                           b"\x9a\x01\x02", False, "h264")]}
    with pytest.raises(RuntimeError, match="ventana_sin_keyframe"):
        decodificar_ventana_ffmpeg(sin_kf, 1.0, 2.0)


@need_ffmpeg
def test_decodificar_diagnostica_stderr_real_sin_urls():
    from motor.core.hq_frame_provider import decodificar_ventana_ffmpeg
    params = CodecParams("h264", 320, 240, b"\x00\x00\x00\x01\x67\xf4\x00"
                         b"\x00\x00\x00\x01\x68\xce\x0f")
    basura = {"codec": "h264", "codec_params": params,
              "packets": [CompressedPacket(0, 1.0, b"\x12\x34\x56\x78" * 40,
                                           True, "h264")]}
    with pytest.raises(RuntimeError) as exc:
        decodificar_ventana_ffmpeg(basura, 1.0, 2.0)
    msg = str(exc.value)
    assert msg.startswith("ffmpeg_decode_failed:")
    assert "sin_detalle" not in msg
    assert "Cannot determine format" in msg or "Invalid data" in msg


@need_ffmpeg
def test_decodificar_ventana_sin_sps_inband_usa_extradata_real(tmp_path):
    """Regresión del fallo en producción: ventana cuyo keyframe no repite
    SPS/PPS in-band (cámara que solo los envía al inicio). Antes el extradata
    del tap eran ceros y ffmpeg fallaba con ``Cannot determine format``."""
    from motor.core.hq_frame_provider import (AnnexBParser,
                                              decodificar_ventana_ffmpeg)
    ruta = tmp_path / "cam.264"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10", "-t", "3",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-bf", "2", "-g", "10", "-f", "h264", str(ruta)]
    r = _sub.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not ruta.exists():
        pytest.skip("ffmpeg no puede codificar h264")
    raw = ruta.read_bytes()
    parser = AnnexBParser()
    aus = parser.feed(raw) + parser.flush()
    assert parser.codec == "h264" and len(aus) >= 8
    kfs = [i for i, a in enumerate(aus) if a["keyframe"]]
    assert len(kfs) >= 2
    extradata = b"".join(aus[0]["params"])
    assert extradata.startswith(b"\x00\x00\x00\x01\x67") or \
        extradata.startswith(b"\x00\x00\x01\x67")
    params = CodecParams("h264", 160, 120, extradata)
    # Quitar SPS/PPS in-band de los AUs posteriores al primero.
    from motor.core.hq_frame_provider import _cabecera_nal, _iter_start_codes
    limpios = []
    for i, a in enumerate(aus):
        data = a["data"]
        if i > 0:
            out = bytearray()
            for _pos, _c, nal in _iter_start_codes(data):
                hdr = _cabecera_nal(nal)
                if hdr is not None and (hdr[0] & 0x1F) in (7, 8):
                    continue
                out.extend(nal)
            data = bytes(out)
        limpios.append(CompressedPacket(0, 1000.0 + i * 0.1, data,
                                        bool(a["keyframe"]), "h264"))
    ring = CompressedRingBuffer(codec="h264", pre_s=0.5, post_s=0.5,
                                window_s=7, budget_bytes=10 * MB)
    ring.configurar_codec(params)
    for pkt in limpios:
        assert ring.append(pkt)["ok"] is True
    kf_ts = 1000.0 + kfs[1] * 0.1
    # Evento posterior al keyframe sin cabeceras para que recover() elija ese
    # keyframe (si no, el fallback usaría el primer keyframe del búfer).
    rec = ring.recover(kf_ts + 0.6, kf_ts + 0.7)
    assert rec is not None and rec["packets"][0].keyframe is True
    assert abs(rec["packets"][0].ts - kf_ts) < 1e-6
    # El keyframe posterior NO lleva SPS/PPS in-band: el decoder debe usar
    # el extradata real del búfer.
    assert b"\x00\x00\x00\x01\x67" not in rec["packets"][0].data[:8]
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"])
    assert len(frames) >= 1
    assert all(f["frame"] is not None for f in frames)


@need_ffmpeg
def test_decodificar_h265_con_bframes_real(tmp_path):
    from motor.core.hq_frame_provider import (AnnexBParser,
                                              decodificar_ventana_ffmpeg)
    ruta = tmp_path / "cam.265"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10", "-t", "2",
           "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-bf", "2", "-x265-params", "keyint=10:min-keyint=10:scenecut=0:"
           "log-level=error", "-f", "hevc", str(ruta)]
    r = _sub.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not ruta.exists():
        pytest.skip("ffmpeg no puede codificar h265")
    parser = AnnexBParser()
    aus = parser.feed(ruta.read_bytes()) + parser.flush()
    if parser.codec != "h265":
        pytest.skip("libx265 no disponible")
    assert len(aus) >= 5 and any(a["keyframe"] for a in aus)
    extradata = b"".join(aus[0]["params"])
    params = CodecParams("h265", 160, 120, extradata)
    ring = CompressedRingBuffer(codec="h265", pre_s=4, post_s=3, window_s=7,
                                budget_bytes=10 * MB)
    ring.configurar_codec(params)
    for i, a in enumerate(aus):
        assert ring.append(CompressedPacket(
            0, 2000.0 + i * 0.1, a["data"], bool(a["keyframe"]),
            "h265"))["ok"] is True
    rec = ring.recover(2000.2, 2000.5)
    assert rec is not None
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"])
    assert len(frames) >= 1
    # Con B-frames los timestamps de presentación son monótonos.
    tss = [f["ts"] for f in frames]
    assert tss == sorted(tss)


def test_tap_extradata_real_y_no_ceros_tras_parcial():
    """El tap acumula parámetros reales (no ceros) y los acota."""
    from motor.core.hq_frame_provider import FFmpegPacketTap
    tap = FFmpegPacketTap("rtsp://127.0.0.1:1/x", lambda *a: None)
    class _P:
        def __init__(self, d):
            self.data = d
    sps = b"\x00\x00\x00\x01\x67\xf4\x00\x1e"
    pps = b"\x00\x00\x00\x01\x68\xce\x0f\x19"
    visto = []
    tap.on_packet = lambda pkt, codec, params: visto.append(
        (pkt, codec, params))
    item = {"data": b"\x00\x00\x00\x01\x65\x88\x84\x21", "codec": "h264",
            "keyframe": True, "params": [sps, pps]}
    tap._procesar(None, [item])
    assert visto and visto[0][1] == "h264"
    assert visto[0][0].keyframe is True
    assert visto[0][2] is not None
    assert visto[0][2].extradata == sps + pps
    assert not visto[0][2].extradata.startswith(b"\x00\x00\x00\x00")
    # Repetir el mismo paquete no duplica el extradata.
    tap._procesar(None, [item])
    assert visitado_extradata(tap) == sps + pps


def visitado_extradata(tap):
    return tap._params.get("h264", b"")


def test_servicio_registra_fallo_explicito_sin_frames():
    """Ventana que no decodifica nada → fallo con motivo, no 'recuperada'."""
    def decoder_vacio(pkg, t0, t1):
        return []
    svc, _ = _svc(decoder=decoder_vacio)
    _alimentar(svc, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    res = svc.solicitar("14", 3.0, 3.5, motion_ts=3.2, trigger_ts=3.5)
    assert res["ok"] is False
    assert res["motivo"] == "sin_frames_decodificados"
    st = svc.stats()
    assert st["recuperadas"] == 0 and st["fallos"] >= 1
    assert st["ultimos_motivos"]["14"] == "sin_frames_decodificados"


def test_servicio_expone_detalle_de_error_del_decoder():
    def decoder_roto_detallado(pkg, t0, t1):
        raise RuntimeError("ffmpeg_decode_failed:Cannot determine format")
    svc, _ = _svc(decoder=decoder_roto_detallado)
    _alimentar(svc, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    res = svc.solicitar("14", 3.0, 3.5, motion_ts=3.2, trigger_ts=3.5)
    assert res["ok"] is False
    assert res["motivo"].startswith("error:RuntimeError:ffmpeg_decode_failed")
    assert "Cannot determine format" in res["motivo"]


def test_registrar_paquete_actualiza_extradata_superconjunto():
    """Si los SPS/PPS llegan en dos pasos, el búfer conserva los completos."""
    svc, _ = _svc()
    sps = b"\x00\x00\x00\x01\x67\xf4\x00\x1e"
    pps = b"\x00\x00\x00\x01\x68\xce\x0f\x19"
    svc.registrar_paquete(
        "14", _pkt(0.0, keyframe=True), codec="h264",
        codec_params=CodecParams("h264", 1920, 1080, sps))
    svc.registrar_paquete(
        "14", _pkt(0.5, keyframe=False), codec="h264",
        codec_params=CodecParams("h264", 1920, 1080, sps + pps))
    ring = svc.buffers["14"]
    assert ring.codec_params.extradata == sps + pps
    # Un extradata peor (subconjunto o ceros) no degrada el existente.
    svc.registrar_paquete(
        "14", _pkt(1.0, keyframe=False), codec="h264",
        codec_params=CodecParams("h264", 1920, 1080, b"\x00" * 16))
    assert ring.codec_params.extradata == sps + pps


# ---------------------------------------------------------------------------
# FIX F4B (intento 5): ventana GOP-aware + decode asíncrono acotado
# ---------------------------------------------------------------------------


def _svc_async(camaras=("14",), decoder=_decoder_simulado, **kw):
    kw.setdefault("async_decode", True)
    kw.setdefault("max_pendientes", 2)
    entregas = []
    svc = RetroRecoveryService(
        camaras_activas=set(camaras), decoder=decoder,
        on_frames=lambda cid, frames, meta: entregas.append(
            (cid, [dict(f) for f in frames])),
        **kw)
    return svc, entregas


def _esperar(cond, timeout=3.0):
    import time as _time
    limite = _time.time() + timeout
    while _time.time() < limite:
        if cond():
            return True
        _time.sleep(0.02)
    return bool(cond())


def test_recuperacion_gop_largo_que_supera_la_ventana_base():
    """Regresión: GOP de 20 s con ventana base 7 s ya no queda sin keyframe."""
    svc, _ = _svc()
    svc.registrar_paquete("14", _pkt(0.0, keyframe=True), codec="h264",
                          codec_params=CodecParams("h264", 1920, 1080,
                                                   b"\x00\x00\x00\x01\x67\xf4"
                                                   b"\x00\x00\x00\x00\x01\x68"))
    t = 0.5
    while t <= 18.0:
        svc.registrar_paquete("14", _pkt(t), codec="h264")
        t += 0.5
    res = svc.solicitar("14", 17.5, 17.5, motion_ts=17.0, trigger_ts=17.5)
    assert res["ok"] is True and res["frames_count"] >= 1
    assert res["anteriores_al_disparo"] >= 1
    ring = svc.buffers["14"]
    assert ring.stats()["gop_estimado_s"] >= 0.0


def test_solicitar_recorta_ventana_posterior_al_disparo():
    """No se decodifica post-evento innecesario cuando el disparo es el final."""
    svc, _ = _svc()
    _alimentar(svc, "14", 0.0, 12.0, fps=4.0, kf_every=2.0)
    res = svc.solicitar("14", 10.0, 10.0, motion_ts=9.0, trigger_ts=10.0)
    assert res["ok"] is True
    assert res["ventana"]["end"] <= 10.5 + 1e-6
    # Sin regresión: la ventana anterior sigue cubierta (pre).
    assert res["anteriores_al_disparo"] >= 1


def test_solicitar_async_procesa_sin_bloquear_llamador():
    svc, entregas = _svc_async()
    _alimentar(svc, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    r = svc.solicitar_async("14", 3.0, 3.0, motion_ts=3.0, trigger_ts=3.0)
    assert r["encolado"] is True
    assert _esperar(lambda: svc.stats()["recuperadas"] >= 1)
    st = svc.stats()
    assert st["async_decode"] is True and st["procesadas"] >= 1
    assert st["pendientes"] == 0
    svc.close()


def test_solicitar_async_cola_acotada_descarta_sin_crecer():
    import threading
    liberar = threading.Event()
    llamadas = []

    def decoder_lento(pkg, t0, t1):
        llamadas.append(1)
        liberar.wait(2.0)
        return [{"ts": t0, "frame": "img"}]

    svc, _ = _svc_async(decoder=decoder_lento, max_pendientes=1)
    _alimentar(svc, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    r1 = svc.solicitar_async("14", 3.0, 3.0, motion_ts=3.0, trigger_ts=3.0)
    assert r1["encolado"] is True
    assert _esperar(lambda: len(llamadas) >= 1)
    # Worker ocupado y cola llena → descarte explícito, sin bloquear.
    r2 = svc.solicitar_async("14", 3.0, 3.0, motion_ts=3.0, trigger_ts=3.0)
    r3 = svc.solicitar_async("14", 3.0, 3.0, motion_ts=3.0, trigger_ts=3.0)
    assert r2["encolado"] is False and r2["motivo"] == "cola_llena"
    assert r3["encolado"] is False and r3["motivo"] == "cola_llena"
    assert svc.stats()["pendientes"] == 1
    assert svc.stats()["descartes_cola"] == 2
    assert svc.stats()["ultimo_descarte"] == "cola_llena"
    liberar.set()
    _esperar(lambda: svc.stats()["pendientes"] == 0)
    svc.close()


def test_solicitar_async_respeta_governor():
    class _Gov:
        def __init__(self, estado):
            self.estado = estado

        def permite_prioridad(self, p):
            return int(p) <= {"NORMAL": 8, "ALTO": 4, "CRITICO": 2}[self.estado]

    # Prioridad 4 (primera_recuperacion_sin_rostro): pausada en CRITICO.
    svc, _ = _svc_async(governor=_Gov("CRITICO"), prioridad_governor=4)
    _alimentar(svc, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    r = svc.solicitar_async("14", 3.0, 3.0, motion_ts=3.0, trigger_ts=3.0)
    assert r["encolado"] is False and r["motivo"] == "governor_CRITICO"
    assert svc.stats()["pausas_governor"] == 1
    svc.close()
    # Prioridad 2 (evidencia mínima, por defecto): permitida en CRITICO.
    svc2, _ = _svc_async(governor=_Gov("CRITICO"), prioridad_governor=2)
    _alimentar(svc2, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    r2 = svc2.solicitar_async("14", 3.0, 3.0, motion_ts=3.0,
                              trigger_ts=3.0)
    assert r2["encolado"] is True
    assert _esperar(lambda: svc2.stats()["recuperadas"] >= 1)
    svc2.close()
    # En CAMARA inactiva no se encola nada.
    assert svc2.solicitar_async("99", 1.0)["motivo"] == "camara_no_activa"


def test_flags_async_y_prioridad_por_defecto(monkeypatch):
    from motor.core.hq_frame_provider import (retro_async_enabled,
                                              retro_prioridad_governor)
    monkeypatch.delenv("RF_F4_RETRO_ASYNC", raising=False)
    monkeypatch.delenv("RF_F4_RETRO_PRIORIDAD", raising=False)
    assert retro_async_enabled() is True
    assert retro_prioridad_governor() == 2
    monkeypatch.setenv("RF_F4_RETRO_ASYNC", "0")
    monkeypatch.setenv("RF_F4_RETRO_PRIORIDAD", "4")
    assert retro_async_enabled() is False
    assert retro_prioridad_governor() == 4


def test_runner_retro_on_event_usa_async_sin_bloquear(monkeypatch, tmp_path):
    from motor.stream_runner import StreamRunner
    import threading
    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", "14")
    monkeypatch.setenv("RF_F4_RETRO_ASYNC", "1")
    r = StreamRunner([], mode="shadow", inference=False, prewarm=False,
                     project_root=str(tmp_path), resource_governor=False,
                     storage_protection=False)
    svc = r.retro_service
    assert svc is not None and svc.async_decode is True
    r.retro_registrar_paquete("14", _pkt(0.0, keyframe=True))
    bloqueo = threading.Event()

    def decoder_bloqueante(pkg, t0, t1):
        bloqueo.wait(3.0)
        return [{"ts": t0, "frame": "img"}]

    svc.decoder = decoder_bloqueante
    import time as _time
    t0 = _time.perf_counter()
    r._retro_on_event(SimpleNamespace(camera_id="14", frame_ts=0.2,
                                      local_id=1, priority=0))
    # No bloquea la ruta caliente aunque el decoder tarde.
    assert _time.perf_counter() - t0 < 0.5
    assert svc.stats()["pendientes"] == 1
    bloqueo.set()
    assert _esperar(lambda: svc.stats()["pendientes"] == 0)
    r.close_retro()
