"""V4/S09 — integración REAL de la recuperación retrospectiva HQ.

Cubre: solicitud → recuperación → decodificación (fake/realista) → entrega
confirmada al almacén (búfer + pin + presupuesto) → consumo → inferencia real
(detector espía sobre el CONTENIDO HQ) → comparación y mejora de la evidencia
definitiva, sin doble entrega, con liberación de referencias tras el finally,
receptor ausente/error, cola llena/saturación 42, tramo posterior y política
global en todas las cámaras.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.compressed_ring_buffer import (CodecParams, CompressedPacket,
                                               CompressedRingBuffer)
from motor.core.config import Config
from motor.core.hq_frame_provider import RetroRecoveryService
from motor.core.identity_service import AutonomousIdentityService
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_inference_worker import InferenceWorker


# ---------------------------------------------------------------------------
# utilidades
# ---------------------------------------------------------------------------


def _pkt(ts, *, keyframe=False, codec="h264", size=64):
    return CompressedPacket(seq=0, ts=float(ts), data=b"x" * size,
                            keyframe=bool(keyframe), codec=codec)


def _params(codec="h264"):
    return CodecParams(codec, 640, 480,
                       b"\x00\x00\x00\x01\x67\xf4\x00\x1e"
                       b"\x00\x00\x00\x01\x68\xce\x0f" if codec == "h264"
                       else b"\x00\x00\x00\x01\x40\x01\x0c\x01")


def _feed(svc, cam, t0, t1, *, fps=4.0, kf_every=2.0, codec="h264"):
    t = float(t0)
    dt = 1.0 / fps
    sig = float(t0)
    first = True
    while t <= float(t1) + 1e-9:
        kf = t >= sig - 1e-9
        if kf:
            sig += float(kf_every)
        r = svc.registrar_paquete(
            cam, _pkt(t, keyframe=kf, codec=codec), codec=codec,
            codec_params=_params(codec) if first else None)
        assert r["ok"] is True, r
        first = False
        t += dt


def _imagen(seed=7, shape=(240, 320, 3)):
    """Imagen sintética con huella reconocible (marcador + degradado)."""
    h, w, _ = shape
    img = np.zeros(shape, dtype=np.uint8)
    yy, xx = np.mgrid[0:h, 0:w]
    img[..., 0] = (xx * 3 + seed) % 256
    img[..., 1] = (yy * 5 + seed * 2) % 256
    img[..., 2] = (xx + yy + 37) % 256
    # marca fija en la esquina para verificar conservación de bytes
    img[5:15, 5:15] = (12, 234, 87)
    return img


def _decoder_con_imagen(ts_list=None, img=None):
    img = _imagen() if img is None else img

    def _dec(pkg, t0, t1):
        salida = []
        for p in pkg.get("packets") or []:
            if ts_list is not None and round(float(p.ts), 3) not in ts_list:
                continue
            if t0 - 1e-6 <= float(p.ts) <= t1 + 1e-6:
                salida.append({"ts": float(p.ts), "frame": img.copy()})
        return salida
    return _dec


def _esperar(cond, timeout=4.0):
    lim = time.time() + timeout
    while time.time() < lim:
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


# ---------------------------------------------------------------------------
# 1) Huella sintética de origen a consumo tras el finally
# ---------------------------------------------------------------------------


def test_footprint_hq_origen_a_consumo_y_liberacion(monkeypatch, tmp_path):
    # Runner real (modo authority sin modelos) con UNA cámara y entrega real.
    from motor.stream_runner import CameraSpec, StreamRunner

    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", "14")
    monkeypatch.setenv("RF_F4_RETRO_ASYNC", "0")  # solicitud síncrona en test
    spec = CameraSpec(local_id=1, camera_id="14", url="file://dummy")
    r = StreamRunner([spec], mode="authority", inference=False, prewarm=False,
                     project_root=str(tmp_path), resource_governor=False,
                     storage_protection=False)
    svc = r.retro_service
    assert svc is not None and svc.deliver == r._retro_deliver
    img = _imagen(seed=11, shape=(480, 640, 3))
    svc.decoder = _decoder_con_imagen(img=img)
    base = time.time() - 10.0
    _feed(svc, "14", base, base + 6.0, fps=2.0, kf_every=2.0)
    rt = r._runtime_for("14")
    assert rt is not None

    res = svc.solicitar("14", base + 3.0, base + 3.0,
                        motion_ts=base + 3.0, trigger_ts=base + 3.0,
                        event_key="evt-14", frame_ref="cand-14",
                        ref_size=(640, 480), roi=(0.1, 0.1, 0.5, 0.5),
                        frame_idx=42)
    assert res["ok"] is True
    assert res["delivery_confirmed"] is True and res["delivered"] > 0
    # El finally libera referencias del servicio, pero los bytes HQ quedaron
    # conservados y accesibles en el almacén con pin transferido al broker.
    assert res["frames_refs_liberadas"] is True
    assert all(f["frame"] is None for f in res["frames"])
    assert res["delivery_ack"]["bytes_accessible"] is True
    assert res["delivery_ack"]["reserved"] is True
    cand = r.broker.pop()
    assert cand is not None and cand.source == "retro"
    assert cand.source_ref == "cand-14"
    assert tuple(cand.ref_size) == (640, 480)
    frame = r._buffer_for(cand)
    assert frame is not None and frame.pins >= 1 and len(frame.jpeg) > 100
    # El contenido HQ conserva la huella (marcador) tras codificar/guardar.
    import cv2
    dec = cv2.imdecode(np.frombuffer(frame.jpeg, np.uint8), cv2.IMREAD_COLOR)
    assert dec is not None
    assert int(dec[10, 10, 1]) > 180 and int(dec[10, 10, 0]) < 80
    # Cerrar el candidato inspeccionado para no bloquear la cámara en el
    # broker; el consumidor procesará el siguiente candidato pendiente.
    from motor.core.inference_broker import AttemptResult
    r.broker.complete(cand, result=AttemptResult.DETECTOR_OK_FACES)
    r._release(cand)
    assert frame.pins == 0

    # Consumidor real: decodifica el JPEG del almacén y el detector espía ve el
    # CONTENIDO HQ (no solo un contador).
    vistos = []

    class _Face:
        embedding = [1.0, 0.0, 0.0, 0.0]
        bbox = (100, 100, 160, 160)
        det_score = 0.95

    def _spy(img_in, *a, **k):
        vistos.append(np.asarray(img_in))
        return [_Face()]

    class _Store:
        def persons(self):
            return ["P1"]

        def person(self, cod):
            return {"encodings": [[1.0, 0.0, 0.0, 0.0]], "poses": [None]}

        def person_encodings(self, cod):
            return np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)

        def add(self, *a, **k):
            return None

    class _Sink:
        def __init__(self):
            self.calls = []

        def apply(self, d):
            self.calls.append(d)
            return "applied"

    sink = _Sink()
    cfg = Config()
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 1
    identity = AutonomousIdentityService(_Store(), cfg)
    w = InferenceWorker(
        broker=r.broker, supervisor=r.supervisor,
        buffer_for=r._buffer_for, release=r._release,
        store=_Store(), cfg=cfg, sink=sink, identity=identity,
        generation=r.generation, local_id=1, review_root=str(tmp_path),
        decode_fn=lambda j: cv2.imdecode(np.frombuffer(j, np.uint8),
                                         cv2.IMREAD_COLOR),
        crop_fn=lambda im, f: b"crop-hq", encode_fn=lambda im: b"crop-hq",
        analyze_fn=_spy, analyze_low_fn=_spy,
        on_retro_feedback=r._retro_feedback,
    )
    assert w.process_once() >= 1
    assert vistos and vistos[0].shape[:2] == img.shape[:2]
    # La huella del marcador llega al detector desde el contenido HQ real.
    assert int(vistos[0][10, 10, 1]) > 180 and int(vistos[0][10, 10, 0]) < 80
    assert w.retro_consumed == 1 and w.retro_inferred == 1
    assert w.retro_faces >= 1
    st = svc.stats()
    assert st["counters"]["consumed_frames"] >= 1
    assert st["counters"]["inferred_frames"] >= 1
    # Pin liberado una sola vez y presupuesto de candidatas sin fugas.
    assert frame.pins == 0
    assert rt.buffer.stats()["pinned"] == 0
    assert r._retro_cand_reserved == {}
    r.close_retro()


# ---------------------------------------------------------------------------
# 2) Receptor ausente, error, acuse incompleto y sin doble entrega
# ---------------------------------------------------------------------------


def _svc_con_paquetes(deliver=None, on_frames=None, broker=None, **kw):
    svc = RetroRecoveryService(
        camaras_activas={"14"}, decoder=_decoder_con_imagen(),
        deliver=deliver, on_frames=on_frames, broker=broker, **kw)
    _feed(svc, "14", 0.0, 6.0, fps=2.0, kf_every=2.0)
    return svc


def test_sin_receptor_delivered_cero_y_referencias_liberadas():
    svc = _svc_con_paquetes()
    res = svc.solicitar("14", 3.0, 3.0, trigger_ts=3.0)
    assert res["ok"] is True
    assert res["delivered"] == 0 and res["delivery_confirmed"] is False
    assert res["delivery_motivo"] == "sin_receptor"
    assert res["frames_refs_liberadas"] is True
    assert all(f["frame"] is None for f in res["frames"])
    assert svc.stats()["fallos_entrega"] >= 1
    assert svc.stats()["frames_entregados"] == 0


def test_deliver_con_error_o_acuse_incompleto_delivered_cero():
    def _boom(cid, frames, meta):
        raise RuntimeError("receptor caído")

    svc1 = _svc_con_paquetes(deliver=_boom)
    r1 = svc1.solicitar("14", 3.0, 3.0, trigger_ts=3.0)
    assert r1["ok"] is True and r1["delivered"] == 0
    assert r1["delivery_motivo"].startswith("deliver_error")
    assert all(f["frame"] is None for f in r1["frames"])

    for ack in (
        {"ok": True, "delivered": 2, "bytes": 10, "reserved": False,
         "bytes_accessible": True},
        {"ok": True, "delivered": 2, "bytes": 10, "reserved": True,
         "bytes_accessible": False},
    ):
        svc = _svc_con_paquetes(deliver=lambda cid, f, m, _a=ack: dict(_a))
        r = svc.solicitar("14", 3.0, 3.0, trigger_ts=3.0)
        assert r["delivered"] == 0 and r["delivery_confirmed"] is False


def test_sin_doble_entrega_callback_y_broker():
    called = {"deliver": 0, "on_frames": 0, "broker": 0}

    def deliver(cid, frames, meta):
        called["deliver"] += 1
        return {"ok": True, "delivered": len(frames), "bytes": 100,
                "bytes_accessible": True, "reserved": True}

    def on_frames(cid, frames, meta):
        called["on_frames"] += 1

    class _Broker:
        def submit(self, c):
            called["broker"] += 1
            return SimpleNamespace(value="accepted")

    svc = _svc_con_paquetes(deliver=deliver, on_frames=on_frames,
                            broker=_Broker(),
                            encoder=lambda f: b"jpeg")
    r = svc.solicitar("14", 3.0, 3.0, trigger_ts=3.0)
    assert r["delivered"] > 0
    assert called == {"deliver": 1, "on_frames": 0, "broker": 0}
    assert svc.stats()["doble_entrega"] == 0
    assert svc.stats()["delivery_mode"] == "deliver"


# ---------------------------------------------------------------------------
# 3) Cola llena, saturación 42, admisión justa y métricas por cámara
# ---------------------------------------------------------------------------


def test_saturacion_42_cola_acotada_y_metricas_por_camara_incluidos_ceros():
    liberar = threading.Event()
    llamadas = []

    def decoder_lento(pkg, t0, t1):
        llamadas.append(1)
        liberar.wait(2.0)
        return [{"ts": t0, "frame": _imagen()}]

    cams = {str(i) for i in range(1, 43)}
    svc = RetroRecoveryService(
        camaras_activas=cams, global_activo=True, decoder=decoder_lento,
        async_decode=True, max_pendientes=2, post_wait_s=0.0)
    for cam in ("1", "2"):
        _feed(svc, cam, 0.0, 4.0, fps=2.0, kf_every=2.0)
    r1 = svc.solicitar_async("1", 2.0, 2.0, trigger_ts=2.0)
    r2 = svc.solicitar_async("2", 2.0, 2.0, trigger_ts=2.0)
    _esperar(lambda: len(llamadas) >= 1)
    descartes = []
    for cam in cams - {"1", "2"}:
        descartes.append(svc.solicitar_async(cam, 2.0, 2.0, trigger_ts=2.0))
    assert r1["encolado"] is True and r2["encolado"] is True
    assert all(d["motivo"] == "cola_llena" for d in descartes)
    assert svc.stats()["pendientes"] <= svc.max_pendientes
    liberar.set()
    assert _esperar(lambda: svc.stats()["pendientes"] == 0)
    st = svc.stats()
    assert st["global"] is True
    # Todas las 42 cámaras aparecen (incluidas las que nunca recuperaron).
    assert len(st["por_camara"]) == 42
    assert st["por_camara"]["42"]["solicitudes"] == 0
    assert st["descartes_cola"] >= 40
    svc.close()


def test_cancela_solicitud_redundante_por_camara():
    liberar = threading.Event()
    svc = RetroRecoveryService(
        camaras_activas={"14"}, decoder=lambda p, a, b: (
            liberar.wait(2.0) or [{"ts": a, "frame": _imagen()}]),
        async_decode=True, max_pendientes=4, post_wait_s=0.0)
    _feed(svc, "14", 0.0, 5.0, fps=2.0, kf_every=2.0)
    a = svc.solicitar_async("14", 3.0, 3.0, trigger_ts=3.0,
                            event_key="evt-a")
    b = svc.solicitar_async("14", 3.0, 3.0, trigger_ts=3.0,
                            event_key="evt-a")
    assert a["encolado"] is True and b["encolado"] is False
    assert b["motivo"] == "redundante"
    assert svc.stats()["redundantes"] == 1
    liberar.set()
    svc.close()


# ---------------------------------------------------------------------------
# 4) Tramo posterior cuando el final es desconocido (no bloquea captura)
# ---------------------------------------------------------------------------


def test_event_end_desconocido_espera_tramo_posterior_sin_bloquear():
    entregas = []
    svc = RetroRecoveryService(
        camaras_activas={"14"}, decoder=_decoder_con_imagen(),
        async_decode=True, max_pendientes=2, post_wait_s=0.25,
        post_wait_max_s=1.0,
        on_frames=lambda cid, frames, meta: entregas.append(
            (cid, len(frames), dict(meta))))
    _feed(svc, "14", 0.0, 3.0, fps=4.0, kf_every=2.0)
    t0 = time.perf_counter()
    r = svc.solicitar_async("14", 3.0, None, motion_ts=3.0, trigger_ts=3.0,
                            event_key="evt-sin-fin")
    assert r["encolado"] is True
    assert time.perf_counter() - t0 < 0.2  # no bloquea la ruta caliente
    # Llega el tramo posterior mientras el worker espera.
    _feed(svc, "14", 3.05, 3.5, fps=4.0, kf_every=2.0)
    assert _esperar(lambda: bool(entregas), timeout=3.0)
    cid, n, meta = entregas[0]
    assert cid == "14" and n >= 1
    assert meta.get("event_end", 0.0) > 3.0
    assert meta.get("tramo_posterior") is not None
    svc.close()


# ---------------------------------------------------------------------------
# 5) Diagnóstico de keyframe posterior / GOP no retenido
# ---------------------------------------------------------------------------


def test_motivo_explicito_si_keyframe_es_posterior_al_evento():
    svc = _svc_con_paquetes()
    # Pedir un instante anterior al primer keyframe del búfer no puede
    # inventar imágenes ni contar éxito.
    r = svc.solicitar("14", -10.0, -10.0, trigger_ts=-10.0)
    # El búfer puede usar su primer keyframe si cubre el fin; con un fin
    # anterior al primer keyframe debe devolver motivo explícito.
    if not r["ok"]:
        assert r["motivo"] in ("keyframe_posterior_al_evento", "sin_keyframe",
                               "sin_keyframe_o_parametros")
        assert r["delivered"] == 0
    # Y las causas agregadas quedan contabilizadas.
    st = svc.stats()
    assert st["fallos"] >= 1
    assert st["fallos_por_causa"]


# ---------------------------------------------------------------------------
# 6) Comparación y mejora de la evidencia definitiva en el consumidor
# ---------------------------------------------------------------------------


class _Face:
    def __init__(self, side, embedding=None, det_score=0.95, bbox=None):
        self.embedding = embedding or [1.0, 0.0, 0.0, 0.0]
        if bbox is None:
            self.bbox = (100, 100, 100 + side, 100 + side)
        else:
            self.bbox = tuple(bbox)
        self.det_score = det_score


class _Store:
    def persons(self):
        return ["P1"]

    def person(self, cod):
        return {"encodings": [[1.0, 0.0, 0.0, 0.0]], "poses": [None]}

    def person_encodings(self, cod):
        return np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)

    def add(self, *a, **k):
        return None


class _Sink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"


class _Broker:
    def __init__(self, cands):
        self.cands = list(cands)

    def pop(self):
        return self.cands.pop(0) if self.cands else None

    def pending(self):
        return len(self.cands)


class _Sup:
    def __init__(self):
        self.done = []

    def complete_with(self, release, cand, **kw):
        self.done.append(cand.candidate_id)
        release(cand)


def test_consumidor_compara_y_mejora_evidencia_definitiva(tmp_path):
    now = time.time()
    imgs = {
        "orig": np.full((400, 400, 3), 90, np.uint8),
        "hq": np.full((1600, 1600, 3), 170, np.uint8),
        "hq_peor": np.full((800, 800, 3), 150, np.uint8),
    }
    def decode(j):
        return imgs[j.decode()]

    def analyze_low(img, *a, **k):
        # Misma caja en la geometría de referencia (400x400): la cara HQ mide
        # más píxeles reales (80 vs 20) pero ocupa la misma región.
        scale = int(round(float(img.shape[0]) / 400.0))
        side = 20 * scale
        return [_Face(side, bbox=(100 * scale, 100 * scale,
                                  (100 + 20) * scale, (100 + 20) * scale))]

    def buffer_for(c):
        return SimpleNamespace(jpeg=c.candidate_id.encode())

    c_orig = FrameCandidate(
        candidate_id="orig", event_id="evt-1", local_id=1, camera_id="14",
        frame_idx=10, frame_ts=now, bucket_idx=0, source="")
    c_hq = FrameCandidate(
        candidate_id="hq", event_id="evt-1", local_id=1, camera_id="14",
        frame_idx=2_000_001, frame_ts=now - 0.5, bucket_idx=0,
        source="retro", source_ref="orig", ref_size=(400, 400),
        track_frame_idx=10, roi=(0.25, 0.25, 0.3, 0.3))
    c_hq_peor = FrameCandidate(
        candidate_id="hq_peor", event_id="evt-1", local_id=1,
        camera_id="14", frame_idx=2_000_002, frame_ts=now - 0.7,
        bucket_idx=0, source="retro", source_ref="orig",
        ref_size=(400, 400), track_frame_idx=10)
    broker = _Broker([c_orig, c_hq, c_hq_peor])
    sink = _Sink()
    sup = _Sup()
    cfg = Config()
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 1
    identity = AutonomousIdentityService(_Store(), cfg)
    vistos = []

    def _analyze_low(img, *a, **k):
        vistos.append(np.asarray(img))
        return analyze_low(img)

    w = InferenceWorker(
        broker=broker, supervisor=sup, buffer_for=buffer_for,
        release=lambda c: None, store=_Store(), cfg=cfg, sink=sink,
        identity=identity, generation="g1", local_id=1,
        review_root=str(tmp_path),
        decode_fn=decode, crop_fn=lambda im, f: b"crop",
        encode_fn=lambda im: b"crop", escalate_face_side=0,
        analyze_low_fn=_analyze_low,
    )
    # 1) Evidencia original (20 px) queda como referente de la pista.
    w.process_once()
    assert len(sink.calls) == 1
    assert sink.calls[0]["source"] == ""
    q_base = w._best_evidence_quality_get(sink.calls[0]["session_key"])
    assert q_base is not None

    # 2) Retro HQ 80 px mapeada a la MISMA pista/geometría -> mejora.
    w.process_once()
    assert len(sink.calls) == 2
    assert sink.calls[-1]["source"] == "retro"
    # Publicación histérica (ts anterior) no fue bloqueada por orden: llegó al
    # sink y comparte la clave de sesión/pista con la evidencia original.
    assert sink.calls[-1]["ts"] < sink.calls[0]["ts"]
    assert sink.calls[-1]["session_key"] == sink.calls[0]["session_key"]
    assert w.retro_compared == 1 and w.retro_improved == 1
    assert w.retro_not_improved == 0
    assert vistos[-1].shape[:2] == (1600, 1600)

    # 3) Retro HQ posterior pero peor (40 px < 80 px) -> no se publica.
    w.process_once()
    assert len(sink.calls) == 2
    assert w.retro_compared == 2 and w.retro_not_improved == 1
    assert w.retro_improved == 1
    # La pista no se escapó: se mapeó a la geometría de referencia (IoU).
    assert len(w._tracks.get("14", [])) == 1


# ---------------------------------------------------------------------------
# 6b) Presupuesto F2 sincronizado en bloques (sin flock/fsync por paquete)
# ---------------------------------------------------------------------------


def test_presupuesto_f2_sincroniza_en_bloques_y_libera_al_cerrar(monkeypatch):
    import motor.core.compressed_ring_buffer as crb

    class _Pres:
        def __init__(self):
            self.limites = {"buffer": 10 * 1024 * 1024}
            self.used = 0
            self.calls = []

        def reservar(self, owner, cat, cantidad, **kw):
            self.calls.append(("reservar", int(cantidad)))
            self.used += int(cantidad)
            return {"ok": True}

        def liberar(self, owner, cat=None, cantidad=None):
            self.calls.append(("liberar", cantidad))
            self.used = max(0, self.used - (int(cantidad) if cantidad else self.used))

        def snapshot(self):
            return {"usado": {"buffer": self.used}}

    monkeypatch.setattr(crb, "F2_SYNC_BYTES", 500)
    pres = _Pres()
    ring = crb.CompressedRingBuffer(
        pre_s=4, post_s=3, window_s=1000, budget_bytes=100000,
        codec="h264", presupuesto=pres, owner_id="ring:bloques")
    ring.configurar_codec(CodecParams("h264", 640, 480, b"SPS"))
    n_pkts = 80
    for i in range(n_pkts):
        r = ring.append(_pkt(i * 0.1, keyframe=(i % 20 == 0), size=100))
        assert r["ok"] is True
    st = ring.stats()
    assert pres.used == st["reservado_f2"]
    # Muchas menos operaciones que paquetes (coalescencia).
    reservas = [c for c in pres.calls if c[0] == "reservar"]
    assert 0 < len(reservas) <= 20
    ring.clear()
    assert pres.used == 0
    assert ring.stats()["reservado_f2"] == 0
    assert ring.bytes == 0


# ---------------------------------------------------------------------------
# 7) Política global única (42) sin listas/pilotos
# ---------------------------------------------------------------------------


def test_runner_taps_globales_sin_lista_de_camaras(monkeypatch, tmp_path):
    import motor.core.hq_frame_provider as hfp
    from motor.stream_runner import CameraSpec, StreamRunner

    creados = []

    class _FakeTap:
        def __init__(self, url, on_packet, *, name="", **kw):
            creados.append(name)
            self.url = url
            self.stats = {"paquetes": 0}

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(hfp, "FFmpegPacketTap", _FakeTap)
    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    monkeypatch.delenv("RF_F4_RETRO_CAMERAS", raising=False)
    specs = [
        CameraSpec(local_id=1, camera_id=str(i),
                   url="rtsp://u:p@h/cam?channel=%d&subtype=0" % i)
        for i in (1, 2, 3)
    ]
    r = StreamRunner(specs, mode="shadow", inference=False, prewarm=False,
                     project_root=str(tmp_path), resource_governor=False,
                     storage_protection=False)
    try:
        st = r.status()["retro"]
        assert st["enabled"] is True and st["global"] is True
        # Misma política para todo el inventario (ninguna cámara excluida).
        assert set(r._retro_taps) == {"1", "2", "3"}
        assert sorted(st["activadas"]) == ["1", "2", "3"]
        assert len(creados) == 3
        assert r.retro_service.activa("30") is True
    finally:
        r.close_retro()

    # La lista explícita (compatibilidad) sigue restringiendo si se usa.
    monkeypatch.setenv("RF_F4_RETRO_CAMERAS", "2")
    creados.clear()
    r2 = StreamRunner(specs, mode="shadow", inference=False, prewarm=False,
                      project_root=str(tmp_path), resource_governor=False,
                      storage_protection=False)
    try:
        st2 = r2.status()["retro"]
        assert st2["global"] is False
        assert set(r2._retro_taps) == {"2"}
        assert r2.retro_service.activa("1") is False
    finally:
        r2.close_retro()
