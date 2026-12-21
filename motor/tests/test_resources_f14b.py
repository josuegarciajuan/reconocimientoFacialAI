"""Tests V3/F14B: cierre de protección de almacenamiento y memoria.

Cubre presupuestos efectivos, liberación ordenada con evidencias definitivas
protegidas, protecciones (no swap, referencias, memoria por proceso, trazas
rotadas), integración F4/F11 con el presupuesto global F2, recuperación de
temporales, cierre inesperado y soak acotado sin crecimiento monotónico.
Sin datos reales, hardware ni disco real: proveedores inyectados.
"""
from __future__ import annotations

import gc
import os
import tracemalloc

import numpy as np
import pytest

from motor.core import storage_protection as spm
from motor.core.compressed_ring_buffer import (CodecParams, CompressedPacket,
                                               CompressedRingBuffer)
from motor.core.hq_capture import HQCaptureManager
from motor.core.rescue_policy import RescueRequest
from motor.core.rescue_queue import RescueQueue
from motor.core.resource_budget import PresupuestoGlobal
from motor.core.storage_protection import (ReferenciasTemporales,
                                           StorageProtection,
                                           comprobar_memoria_proceso,
                                           controlar_memoria_procesos,
                                           memoria_global,
                                           presupuestos_efectivos)
from motor.core.stream_buffer import ResolutionReferenceStore

MB = 1024 * 1024
GB = 1024 ** 3


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


def _disco_fn(libre_gb=100.0, total_gb=500.0):
    return lambda ruta: {
        "total": int(total_gb * GB),
        "free": int(libre_gb * GB),
        "used": int((total_gb - libre_gb) * GB),
    }


def _meminfo_fn(mem_gb=16.0, swap_total_gb=8.0, swap_usado_gb=2.0):
    mem_kb = int(mem_gb * 1024 * 1024)
    st = int(swap_total_gb * 1024 * 1024)
    su = int(swap_usado_gb * 1024 * 1024)
    txt = (
        f"MemTotal: {16 * 1024 * 1024} kB\n"
        f"MemAvailable: {mem_kb} kB\n"
        f"SwapTotal: {st} kB\n"
        f"SwapFree: {st - su} kB\n"
    )
    return lambda path: txt if str(path).endswith("meminfo") else None


def _sp(tmp_path, *, libre_gb=100.0, mem_gb=16.0, limites=None,
        clock=None, presupuesto=None, owner_id="storage:test"):
    return StorageProtection(
        str(tmp_path), limites=limites,
        disco_fn=_disco_fn(libre_gb), lector_meminfo=_meminfo_fn(mem_gb),
        reloj=clock or Clock(), presupuesto=presupuesto,
        owner_id=owner_id, pid=os.getpid())


def _pres(tmp_path, *, buffer=10 * MB, decoded=10 * MB,
          candidates=10 * MB, deferred=10 * MB, ttl_s=60.0, reloj=None,
          comprobador_pid=None, nombre="budget.json"):
    kw = {"limites": {"buffer": buffer, "decoded": decoded,
                      "candidates": candidates, "deferred": deferred},
          "ttl_s": ttl_s}
    if reloj is not None:
        kw["reloj"] = reloj
    if comprobador_pid is not None:
        kw["comprobador_pid"] = comprobador_pid
    return PresupuestoGlobal(str(tmp_path / nombre), **kw)


class FakeCrop:
    """Recorte temporal con tamaño lógico (sin reservar memoria real)."""

    def __init__(self, nbytes=100):
        self.nbytes = int(nbytes)


class FakeImg:
    def __init__(self, nbytes=100):
        self.nbytes = int(nbytes)
        self.released = False

    def release(self):
        self.released = True


class FakeFrame:
    def __init__(self, nbytes=100):
        self.original = FakeImg(nbytes)
        self.analysis = None
        self.released = False

    def release(self):
        self.released = True
        self.original.release()


def _req(session="1:17:0", *, gen="g1", ts=1000.0, material=None):
    return RescueRequest(
        generation=gen, session_key=session, event_id="evt",
        camera_id="17", local_id=1, frame_idx=0, ts=ts,
        reason="small_face", obs=None,
        material=material if material is not None else [(FakeCrop(100), None, ts)],
        meta={"camera_id": "17"})


def _paquete(ts, *, keyframe=False, size=100):
    return CompressedPacket(seq=0, ts=float(ts), data=b"x" * int(size),
                            keyframe=bool(keyframe), codec="h264")


def _ring(presupuesto=None, budget_bytes=None, **kw):
    if budget_bytes is not None:
        kw["budget_bytes"] = budget_bytes
    base = dict(pre_s=4.0, post_s=3.0, window_s=7.0, codec="h264",
                presupuesto=presupuesto)
    base.update(kw)
    r = CompressedRingBuffer(**base)
    r.configurar_codec(CodecParams("h264", 1920, 1080, b"SPSPPS"))
    return r


# ---------------------------------------------------------------------------
# 1. Presupuestos efectivos y configuración
# ---------------------------------------------------------------------------


def test_presupuestos_efectivos_defaults_y_topes(monkeypatch):
    for k in ("RF_RESOURCE_BUFFER_MB", "RF_RESOURCE_DECODED_MB",
              "RF_RESOURCE_CANDIDATES_MB", "RF_RESOURCE_DEFERRED_GB",
              "RF_DISK_RESERVE_GB", "RF_RESOURCE_MEM_ALTO_GB",
              "RF_RESOURCE_MEM_CRITICO_GB"):
        monkeypatch.delenv(k, raising=False)
    p = presupuestos_efectivos(None)
    assert p["buffer_bytes"] == 512 * MB
    assert p["decoded_bytes"] == 2048 * MB
    assert p["candidates_bytes"] == 512 * MB
    assert p["deferred_bytes"] == int(5.0 * GB)
    assert p["disk_reserve_gb"] == pytest.approx(30.0)

    monkeypatch.setenv("RF_RESOURCE_BUFFER_MB", "9999")
    assert presupuestos_efectivos(None)["buffer_mb"] == 2048  # tope 2 GB
    monkeypatch.setenv("RF_RESOURCE_BUFFER_MB", "1024")
    assert presupuestos_efectivos(None)["buffer_bytes"] == 1024 * MB


def test_presupuesto_global_acota_presupuestos_locales(tmp_path):
    pres = _pres(tmp_path, buffer=300, decoded=500, candidates=120,
                 deferred=900)
    eff = presupuestos_efectivos(pres)
    assert eff["buffer_bytes"] == 300
    assert eff["decoded_bytes"] == 500
    assert eff["candidates_bytes"] == 120
    assert eff["deferred_bytes"] == 900
    assert eff["buffer_global_bytes"] == 300
    assert pres.limite_efectivo("buffer", 1024) == 300
    assert pres.limite_efectivo("buffer", 100) == 100
    assert pres.limite_efectivo("buffer", None) == 300

    sp = _sp(tmp_path, presupuesto=pres)
    assert sp.limites["buffer_bytes"] == 300
    assert sp.limites["decoded_bytes"] == 500
    assert sp.limites["candidates_bytes"] == 120
    assert sp.limites["deferred_bytes"] == 900
    est = sp.estado()
    assert est["presupuestos"]["buffer_bytes"] == 300
    assert est["global"]["limites"]["buffer"] == 300

    # F4 búfer comprimido: el techo global acota también el presupuesto local
    # explícito o el default (512 MB).
    r_local = _ring(presupuesto=pres, budget_bytes=10 * MB)
    assert r_local.budget_bytes == 300
    assert r_local.stats()["presupuesto_f2"] is True
    r_def = _ring(presupuesto=pres)
    assert r_def.budget_bytes == 300

    # F5 referencias decodificadas: max_bytes local acotado por F2 decoded.
    store = ResolutionReferenceStore(max_bytes=10 * MB, presupuesto=pres,
                                     owner_id="refs:cap")
    assert store.max_bytes == 500


# ---------------------------------------------------------------------------
# 2. Disco lleno, memoria insuficiente, cola bloqueada, no swap, trazas
# ---------------------------------------------------------------------------


def test_disco_lleno_memoria_y_protecciones(tmp_path):
    # Disco lleno y reserva mínima.
    lleno = _sp(tmp_path, libre_gb=0.0)
    assert lleno.estado()["disco"]["nivel"] == "lleno"
    assert lleno.estado()["ok"] is False
    assert lleno.puede_escribir(1024, categoria="buffer")["motivo"] == "disco_lleno"
    reserva = _sp(tmp_path, libre_gb=10.0)
    assert reserva.puede_escribir(1024, categoria="buffer")["motivo"] == "reserva_disco"

    # Memoria crítica: bloquea decodificados y candidatas temporales.
    sin_mem = _sp(tmp_path, mem_gb=3.0)
    est = sin_mem.estado()
    assert est["memoria"]["nivel"] == "critico"
    assert sin_mem.puede_escribir(1024, categoria="decoded")["motivo"] == "memoria_critica"
    assert sin_mem.puede_escribir(1024, categoria="candidates")["motivo"] == "memoria_critica"

    # No swap como almacén.
    assert sin_mem.estado()["memoria"]["swap_permitido_como_almacen"] is False
    assert sin_mem.puede_escribir(1024, categoria="swap")["motivo"] == "swap_no_permitido"
    assert memoria_global(lector=_meminfo_fn(16.0))["swap_permitido_como_almacen"] is False

    # Control de memoria por proceso (proc root sintético).
    proot = tmp_path / "proc"
    (proot / "1234").mkdir(parents=True)
    (proot / "1234" / "status").write_text("Name:\tx\nVmRSS:\t 2048 kB\n",
                                           encoding="utf-8")
    assert comprobar_memoria_proceso(1234, 4096, proc_root=str(proot))["ok"] is True
    assert comprobar_memoria_proceso(1234, 1024, proc_root=str(proot))["ok"] is False
    ctl = controlar_memoria_procesos({"1234": 4096}, proc_root=str(proot))
    assert ctl["ok"] is True and ctl["procesos"]["1234"]["rss_kb"] == 2048
    ctl2 = controlar_memoria_procesos({"1234": 1000}, proc_root=str(proot))
    assert ctl2["ok"] is False

    # Trazas de diagnóstico acotadas y con rotación.
    sp = _sp(tmp_path, limites={"diag_max_bytes": 200, "diag_max_archivos": 2})
    ruta = tmp_path / "diag" / "traza.jsonl"
    ruta.parent.mkdir(parents=True)
    for i in range(12):
        r = sp.escribir_diagnostico(str(ruta), f"linea-{i:02d} " + "x" * 60)
        assert r["ok"] is True
    actual = ruta.stat().st_size
    assert actual <= 200
    assert (tmp_path / "diag" / "traza.jsonl.1").exists()
    assert not (tmp_path / "diag" / "traza.jsonl.3").exists()
    assert (ruta.stat().st_size <= 200)
    rot = sp.rotar_trazas([str(ruta)], max_bytes=10)
    assert rot["rotadas"] == 1
    assert sp.escribir_diagnostico(str(ruta), "nueva linea")["ok"] is True
    assert sp.rotar_diagnostico(str(ruta), forzar=True)["rotado"] is True


def test_reserva_f2_en_storage_y_liberacion(tmp_path):
    pres = _pres(tmp_path, buffer=250)
    sp = _sp(tmp_path, presupuesto=pres)
    r = sp.reservar_escritura(150, categoria="buffer")
    assert r["ok"] is True and r["reservado"] == 150
    assert pres.snapshot()["usado"]["buffer"] == 150
    r2 = sp.reservar_escritura(150, categoria="buffer")
    assert r2["ok"] is False and r2["motivo"] == "presupuesto_f2"
    assert r2["reservado"] == 0
    assert pres.snapshot()["usado"]["buffer"] == 150
    assert sp.liberar_escritura(150, categoria="buffer")["liberado"] == 150
    assert pres.snapshot()["usado"]["buffer"] == 0
    # Disco lleno: no reserva nada en F2.
    lleno = _sp(tmp_path, libre_gb=0.0, presupuesto=pres)
    r3 = lleno.reservar_escritura(100, categoria="buffer")
    assert r3["ok"] is False and r3["motivo"] == "disco_lleno"
    assert pres.snapshot()["usado"]["buffer"] == 0


# ---------------------------------------------------------------------------
# 3. Política de liberación, evidencias definitivas y recuperación
# ---------------------------------------------------------------------------


def test_liberacion_orden_evidencias_definitivas_y_recuperacion(tmp_path):
    items = [
        {"id": "c5", "categoria": "cache_reconstruible", "bytes": 100, "ts": 5},
        {"id": "c1", "categoria": "derivado_temporal", "bytes": 100, "ts": 1},
        {"id": "c4", "categoria": "trabajo_diferido_caducado", "bytes": 100,
         "ts": 4, "caducado": True},
        {"id": "c3", "categoria": "candidata_alternativa_cerrada", "bytes": 100,
         "ts": 3, "evento_cerrado": True},
        {"id": "c2", "categoria": "fotograma_redundante", "bytes": 100, "ts": 2},
        {"id": "foto1", "tipo": "foto", "bytes": 9000, "ts": 0},
        {"id": "def1", "evidencia_definitiva": True, "bytes": 8000, "ts": 0},
        {"id": "def2", "retencion": "definitiva", "bytes": 7000, "ts": 0},
    ]
    sp = _sp(tmp_path, limites={"max_items_liberacion": 2,
                                "disk_reserve_bytes": 30 * GB})
    borrados = []
    bloqueo = sp.liberar(items, borrar_fn=lambda it: borrados.append(it["id"]))
    assert bloqueo["ok"] is False
    assert bloqueo["motivo"] == "borrado_masivo_bloqueado"
    assert borrados == []

    rep = sp.liberar(items, confirmar_masivo=True,
                     borrar_fn=lambda it: borrados.append(it["id"]))
    assert rep["ok"] is True
    assert borrados == ["c1", "c2", "c3", "c4", "c5"]
    assert all(x not in borrados for x in ("foto1", "def1", "def2"))
    assert rep["evidencias_protegidas"] == 3
    assert rep["items_liberados"] == 5 and rep["bytes_liberados"] == 500

    # Recuperación de recursos temporales tras disco lleno.
    libre = {"gb": 0.0}

    def disco_dinamico(_ruta):
        return {"total": int(500 * GB), "free": int(libre["gb"] * GB),
                "used": int((500 - libre["gb"]) * GB)}

    sp2 = StorageProtection(
        str(tmp_path), disco_fn=disco_dinamico,
        lector_meminfo=_meminfo_fn(16.0), reloj=Clock(),
        limites={"disk_reserve_bytes": 30 * GB, "max_items_liberacion": 500})
    assert sp2.puede_escribir(1024, categoria="buffer")["motivo"] == "disco_lleno"
    borrados2 = []
    rep2 = sp2.liberar(
        [{"id": "t1", "categoria": "derivado_temporal", "bytes": 1024}],
        borrar_fn=lambda it: borrados2.append(it["id"]))
    assert rep2["ok"] is True and borrados2 == ["t1"]
    libre["gb"] = 100.0
    assert sp2.puede_escribir(1024, categoria="buffer")["ok"] is True


def test_referencias_temporales_se_liberan_al_cerrar_pista(tmp_path):
    refs = ReferenciasTemporales()
    refs.abrir_pista("p1")
    refs.abrir_pista("p2")
    refs.registrar("p1", "img1", 100)
    refs.registrar("p2", "img2", 200)
    assert refs.snapshot()["referencias"] == 2
    assert refs.bytes_en_uso() == 300
    cierre = refs.cerrar_pista("p1")
    assert cierre["liberadas"] == 1 and cierre["bytes_liberados"] == 100
    assert refs.activas() == ["p2"]
    refs.cerrar_todas()
    assert refs.snapshot()["pistas"] == 0 and refs.bytes_en_uso() == 0


# ---------------------------------------------------------------------------
# 4. Integración F4 (búfer comprimido) y F5 (referencias) con F2
# ---------------------------------------------------------------------------


def test_f4_respeta_f2_libera_y_recupera_tras_cierre(tmp_path):
    pres = _pres(tmp_path, buffer=500, ttl_s=60.0)
    r = _ring(presupuesto=pres, budget_bytes=10000, owner_id="ring:f4")
    assert r.budget_bytes == 500
    for i in range(30):
        r.append(_paquete(i * 0.25, keyframe=(i % 4 == 0), size=100))
    snap = pres.snapshot()
    assert snap["usado"]["buffer"] <= 500
    assert r.bytes <= 500
    assert r.stats()["reservado_f2"] == snap["usado"]["buffer"]
    r.clear()
    assert r.bytes == 0
    assert pres.snapshot()["usado"]["buffer"] == 0

    # Cierre inesperado: reserva huérfana de un pid muerto se recupera.
    vivo = {"ok": True}
    pres2 = _pres(tmp_path, buffer=500, nombre="b2.json",
                  comprobador_pid=lambda pid: bool(vivo["ok"]))
    assert pres2.reservar("ring:muerto", "buffer", 300, pid=424242)["ok"]
    assert pres2.snapshot()["usado"]["buffer"] == 300
    vivo["ok"] = False  # el proceso murió sin liberar
    snap2 = pres2.snapshot()
    assert snap2["usado"]["buffer"] == 0
    assert snap2["stats"]["recuperados"] >= 1
    assert snap2["stats"]["bytes_recuperados"] >= 300

    # Cierre inesperado: TTL vencido sin liberar se recupera.
    clk = Clock(1000.0)
    pres3 = _pres(tmp_path, buffer=500, nombre="b3.json", reloj=clk,
                  ttl_s=0.2)
    assert pres3.reservar("ring:ttl", "buffer", 250, pid=os.getpid())["ok"]
    clk.advance(1.0)
    assert pres3.snapshot()["usado"]["buffer"] == 0


def test_f5_referencias_respetan_f2_y_liberan_por_pista(tmp_path):
    pres = _pres(tmp_path, decoded=300)
    store = ResolutionReferenceStore(max_bytes=10 * MB, presupuesto=pres,
                                     owner_id="refs:f5")
    assert store.max_bytes == 300
    f1, f2, f3 = FakeFrame(100), FakeFrame(100), FakeFrame(150)
    assert store.add("a", f1, track_id="t1", event_id="e1") is True
    assert store.add("b", f2, track_id="t1", event_id="e1") is True
    assert pres.snapshot()["usado"]["decoded"] == 200
    assert store.add("c", f3, track_id="t2", event_id="e2") is False
    assert store.rechazos == 1
    # Cerrar la pista libera referencias y presupuesto F2.
    res = store.release_track("t1")
    assert res["liberadas"] == 2 and res["bytes_liberados"] == 200
    assert pres.snapshot()["usado"]["decoded"] == 0
    assert f1.released is True and f2.released is True
    assert store.add("c", f3, track_id="t2", event_id="e2") is True
    assert pres.snapshot()["usado"]["decoded"] == 150
    assert store.release_all()["liberadas"] == 1
    assert pres.snapshot()["usado"]["decoded"] == 0
    assert store.stats()["frames"] == 0


# ---------------------------------------------------------------------------
# 5. Integración F11 (cola diferida) con F2, cola bloqueada y disco
# ---------------------------------------------------------------------------


def test_f11_cola_diferida_respeta_f2_libera_y_rechaza_explicito(tmp_path):
    clk = Clock(1000.0)
    pres = _pres(tmp_path, deferred=250)
    sp = _sp(tmp_path, presupuesto=pres, clock=clk)
    q = RescueQueue(max_queue=10, max_age_s=60.0, clock=clk, storage=sp,
                    presupuesto=pres, owner_id="rescue:f11", pid=os.getpid())
    r1 = q.enqueue(_req("1:17:0"), now=1000.0)
    assert r1.ok is True and r1.job.bytes_estimado == 100
    assert pres.snapshot()["usado"]["deferred"] == 100
    r2 = q.enqueue(_req("1:17:1"), now=1000.0)
    assert r2.ok is True
    assert pres.snapshot()["usado"]["deferred"] == 200
    # Tercer trabajo excede el presupuesto global F2: rechazo explícito.
    r3 = q.enqueue(_req("1:17:2"), now=1000.0)
    assert r3.ok is False and r3.cause == "presupuesto_f2"
    assert q.pending_count() == 2
    assert pres.snapshot()["usado"]["deferred"] == 200
    assert q.stats()["enqueue_rejected_causes"]["presupuesto_f2"] == 1
    assert q.stats()["rejected_storage"] == 1

    # Completar libera la reserva y permite encolar de nuevo.
    j = q.pop(now=1000.0)
    assert j is not None
    q.complete(j, "matched", now=1000.0)
    assert pres.snapshot()["usado"]["deferred"] == 100
    r4 = q.enqueue(_req("1:17:3"), now=1000.0)
    assert r4.ok is True
    assert pres.snapshot()["usado"]["deferred"] == 200
    # Caducidad en cola libera reservas.
    clk.advance(120.0)
    expired = q.drain_expired()
    assert len(expired) == 2
    assert pres.snapshot()["usado"]["deferred"] == 0
    assert q.stats()["reservado_f2"] == 0

    # Disco lleno: rechazo sin reservar en F2.
    pres_sin = _pres(tmp_path, deferred=10 * MB, nombre="b_lleno.json")
    sp_lleno = _sp(tmp_path, libre_gb=0.0, presupuesto=pres_sin, clock=clk)
    q_lleno = RescueQueue(max_queue=4, max_age_s=0.0, clock=clk,
                          storage=sp_lleno, presupuesto=pres_sin,
                          owner_id="rescue:lleno")
    rl = q_lleno.enqueue(_req("1:17:9"), now=clk())
    assert rl.ok is False and rl.cause == "disco_lleno"
    assert q_lleno.pending_count() == 0
    assert pres_sin.snapshot()["usado"]["deferred"] == 0


def test_f11_cola_bloqueada_no_escribe_indefinidamente(tmp_path):
    clk = Clock(1000.0)
    pres = _pres(tmp_path, deferred=10 * MB)
    sp = _sp(tmp_path, presupuesto=pres, clock=clk,
             limites={"queue_stall_s": 10.0})
    q = RescueQueue(max_queue=8, max_age_s=0.0, clock=clk, storage=sp,
                    presupuesto=pres, owner_id="rescue:stall")
    assert q.enqueue(_req("1:17:0"), now=1000.0).ok is True
    # Sin progreso durante más del umbral: la cola se marca bloqueada y no
    # se admiten más escrituras (sin crecimiento indefinido).
    clk.advance(11.0)
    r2 = q.enqueue(_req("1:17:1"), now=clk())
    assert r2.ok is False and r2.cause == "cola_bloqueada"
    assert q.pending_count() == 1
    assert sp.cola_estado()["bloqueada"] is True
    assert sp.puede_escribir(100, categoria="deferred")["motivo"] == "cola_bloqueada"
    assert pres.snapshot()["usado"]["deferred"] == 100
    # Sacar un trabajo es progreso: se despeja el bloqueo y libera al cerrar.
    job = q.pop(now=clk())
    assert job is not None
    assert sp.cola_estado()["bloqueada"] is False
    q.complete(job, "matched", now=clk())
    assert pres.snapshot()["usado"]["deferred"] == 0
    assert q.enqueue(_req("1:17:2"), now=clk()).ok is True


# ---------------------------------------------------------------------------
# 6. Cierre inesperado del worker: limpia refs, cachés, cola y F2
# ---------------------------------------------------------------------------


def test_worker_release_temp_resources_libera_todo(tmp_path):
    from motor.stream_inference_worker import InferenceWorker

    pres = _pres(tmp_path, decoded=1000, deferred=1000)
    sp = _sp(tmp_path, presupuesto=pres)
    clk = Clock(1000.0)
    store = ResolutionReferenceStore(max_bytes=1000, presupuesto=pres,
                                     owner_id="worker:store")
    frame = FakeFrame(120)
    assert store.add("f1", frame, track_id="1:17:0", event_id="e1") is True
    q = RescueQueue(max_queue=4, max_age_s=0.0, clock=clk, storage=sp,
                    presupuesto=pres, owner_id="worker:queue")
    assert q.enqueue(_req("1:17:0"), now=clk()).ok is True
    assert pres.snapshot()["usado"]["decoded"] == 120
    assert pres.snapshot()["usado"]["deferred"] == 100

    w = InferenceWorker.__new__(InferenceWorker)
    w._native_store = store
    w._hq_frames = {"1:17:0": [(1.0, FakeImg(50), [0.0, 0.0, 1.0, 1.0])]}
    w._hq_media_pending = {}
    w._rescue_material = {"1:17:0": [(FakeCrop(100), None, 1000.0)]}
    w._rescue_queue = q
    w._rescue_executor = None
    w._tracks = {"17": []}
    out = w.release_temp_resources()
    assert out["native"]["liberadas"] == 1
    assert frame.released is True
    assert w._hq_frames == {} and w._rescue_material == {}
    assert w._rescue_queue.pending_count() == 0
    assert pres.snapshot()["usado"]["decoded"] == 0
    assert pres.snapshot()["usado"]["deferred"] == 0

    # Cierre de pista: limpia cachés y referencias de esa pista.
    store2 = ResolutionReferenceStore(max_bytes=1000, presupuesto=pres,
                                      owner_id="worker:store2")
    f2 = FakeFrame(80)
    assert store2.add("g1", f2, track_id="1:18:0", event_id="e2") is True
    w2 = InferenceWorker.__new__(InferenceWorker)
    w2._native_store = store2
    w2._hq_frames = {"1:18:0": [1]}
    w2._rescue_material = {"1:18:0": [1]}
    res = w2._release_track_refs("1:18:0")
    assert res["hq"] == 1 and res["rescue_material"] == 1
    assert res["native"]["liberadas"] == 1
    assert f2.released is True
    assert w2._hq_frames == {} and w2._rescue_material == {}
    assert pres.snapshot()["usado"]["decoded"] == 0


def test_runner_solo_storage_comparte_presupuesto_global(tmp_path, monkeypatch):
    from motor.core.resource_governor import MuestreadorSistema
    from motor.stream_runner import StreamRunner

    monkeypatch.setattr(MuestreadorSistema, "leer", lambda self, **kw: {
        "cpu_pct": 5.0, "psi_cpu_pct": 0.5, "latency_p95_s": 0.1,
        "broker_ratio": 0.0, "mem_available_gb": 16.0,
        "disk_free_gb": 100.0, "disk_reserve_gb": 30.0})
    r = StreamRunner([], mode="shadow", inference=False, prewarm=False,
                     project_root=str(tmp_path), resource_governor=False,
                     storage_protection=True)
    assert r.resource_budget is not None
    assert r.storage_protection is not None
    assert r.storage_protection.presupuesto is r.resource_budget
    st = r.status()
    assert st["resources"]["storage"]["enabled"] is True
    assert st["resources"]["storage"]["global"] is not None
    assert st["resources"]["budget"]["limites"]["buffer"] > 0


def test_hq_capture_respeta_storage_cuando_no_cabe(tmp_path):
    sp = _sp(tmp_path, libre_gb=0.0)
    mgr = HQCaptureManager(on_frame=lambda *a: None, storage=sp)
    assert mgr.request("14", 1, "rtsp://u:p@h/s") == "storage"
    assert mgr.stats["storage_limited"] == 1


# ---------------------------------------------------------------------------
# 7. Soak acotado: ciclos sin crecimiento monotónico de memoria/referencias
# ---------------------------------------------------------------------------


def test_soak_acotado_sin_crecimiento_monotonico(tmp_path):
    clk = Clock(1000.0)
    pres_path = str(tmp_path / "soak_budget.json")
    pres = PresupuestoGlobal(
        pres_path, limites={"buffer": 600, "decoded": 400,
                            "candidates": 400, "deferred": 400},
        ttl_s=60.0)
    sp = _sp(tmp_path, presupuesto=pres, clock=clk)
    ring = _ring(presupuesto=pres, budget_bytes=10 * 1000,
                 owner_id="soak:ring")
    store = ResolutionReferenceStore(max_bytes=10 * 1000, presupuesto=pres,
                                     owner_id="soak:refs")
    q = RescueQueue(max_queue=8, max_age_s=0.0, clock=clk, storage=sp,
                    presupuesto=pres, owner_id="soak:queue", max_terminal=16)
    refs = ReferenciasTemporales()

    def ciclo(i):
        # F4: ingesta y evicción acotada (se conserva el búfer entre ciclos).
        ts = 100.0 + i * 0.5
        ring.append(_paquete(ts, keyframe=(i % 3 == 0), size=90))
        # F5: referencia temporal que se libera al terminar el fotograma.
        f = FakeFrame(60)
        assert store.add(f"f{i}", f, track_id=f"t{i % 4}") is True
        store.release(f"f{i}")
        # F11: trabajo diferido encolado y cerrado.
        r = q.enqueue(_req(f"1:17:{i}", ts=1000.0, gen=f"g{i}",
                           material=[(FakeCrop(50), None, 1000.0)]), now=clk())
        assert r.ok is True
        j = q.pop(now=clk())
        assert j is not None
        q.complete(j, "matched", now=clk())
        # Referencias por pista abierta/cerrada en cada ciclo.
        refs.abrir_pista(f"p{i}")
        refs.registrar(f"p{i}", "tmp", 32)
        refs.cerrar_pista(f"p{i}")
        sp.registrar_cola(len(q.pending_jobs()), q.stats()["bytes"],
                          ahora=clk())

    tracemalloc.start()
    try:
        base_mem = None
        for i in range(20):  # calentamiento (satura registro terminal acotado)
            ciclo(i)
        gc.collect()
        base_mem = tracemalloc.get_traced_memory()[0]
        muestras = []
        for i in range(20, 52):
            ciclo(i)
            if (i - 19) % 8 == 0:
                gc.collect()
                snap = pres.snapshot()
                usado = sum(int(v) for v in snap["usado"].values())
                assert usado <= 600 + 400 + 400 + 400
                assert ring.bytes <= ring.budget_bytes <= 600
                assert snap["usado"]["buffer"] <= 600
                assert snap["usado"]["buffer"] == ring.stats()["reservado_f2"]
                assert snap["usado"]["decoded"] == 0
                assert snap["usado"]["candidates"] == 0
                assert snap["usado"]["deferred"] == 0
                assert store.bytes_en_uso() == 0
                assert q.pending_count() == 0 and q.running_count() == 0
                assert len(q._terminal) <= 16
                assert refs.snapshot()["pistas"] == 0
                muestras.append(tracemalloc.get_traced_memory()[0])
        # Memoria acotada: sin crecimiento sostenido (la variación entre
        # muestras es ruido de asignador, no una fuga; los contadores
        # estructurales de arriba quedan en 0/tope en cada checkpoint).
        assert len(muestras) == 4
        assert max(muestras) - min(muestras) < 512 * 1024
        assert muestras[-1] - muestras[0] < 256 * 1024
        assert muestras[-1] <= base_mem + 256 * 1024
    finally:
        ring.clear()
        store.release_all()
        q.clear()
        refs.cerrar_todas()
        assert pres.snapshot()["usado"] == {"buffer": 0, "decoded": 0,
                                            "candidates": 0, "deferred": 0}
        tracemalloc.stop()
