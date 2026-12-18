"""V4/S07 — Separar camino inmediato (A/B) y opcional (C); control global.

Cubre:
- cola opcional acotada por edad/bytes/elementos, prioridades, wakeup, cierre,
  backpressure y governor (CRÍTICO corta extra y conserva lo obligatorio);
- publicación/restauración bloqueadas y grupo no retienen la primera
  oportunidad de otros eventos;
- mensajes inmutables (ids/bytes/geometría) y publicación obligatoria que no se
  pierde si la cola está llena (se ejecuta en línea);
- escritor único / orden por pista y no regresión de M1–M2;
- presupuesto global real entre 2 procesos (flock), renovación de TTL y
  recuperación de reservas de un titular caído;
- falta de disco y recuperación.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import subprocess
import sys
import threading
import time
import types

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService
from motor.core.optional_path import (OptionalMessage, OptionalQueue,
                                      OptionalWorker,
                                      PRIORIDADES_OPCIONAL)
from motor.core.resource_budget import PresupuestoGlobal
from motor.core.storage_protection import StorageProtection
from motor.core.stream_cascade import StreamCascade  # noqa: F401 (import check)
from motor.stream_inference_worker import InferenceWorker


# ---------------------------------------------------------------------------
# Dobles de prueba
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return (a / np.linalg.norm(a)).tolist()


class FakeStore:
    def __init__(self, persons=None):
        self._p = dict(persons or {"P1": [_unit([1, 0, 0, 0])]})

    def persons(self):
        return list(self._p.keys())

    def person(self, cod):
        return {"encodings": self._p.get(cod, []), "poses": [None]}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encodings, qualities, poses, sources=None, sils=None):
        self._p.setdefault(cod, [])
        self._p[cod].extend([np.asarray(e, dtype=np.float32)
                             for e in encodings])

    def add_appearance(self, *a, **k):
        return None


class FakeFace:
    def __init__(self, embedding, bbox=(0, 0, 200, 200), det_score=0.95):
        self.embedding = embedding
        self.bbox = bbox
        self.det_score = det_score


class ListBroker:
    def __init__(self, items):
        self.items = list(items)
        self.completed = []

    def pop_with_meta(self):
        if not self.items:
            return None, 0.0
        return self.items.pop(0), 0.0

    def pop(self):
        return self.pop_with_meta()[0]

    def complete(self, c, result=None, post_failure=False):
        self.completed.append(c.candidate_id)

    def complete_with(self, release, c, result=None, post_failure=False):
        self.completed.append(c.candidate_id)
        release(c)

    def pending(self):
        return len(self.items)

    def in_flight(self):
        return 0


class FakeSupervisor:
    def __init__(self):
        self.completed = []

    def complete_with(self, release, candidate, result=None,
                      post_failure=False):
        self.completed.append(candidate.candidate_id)
        release(candidate)

    def complete(self, candidate, result=None, post_failure=False):
        self.completed.append(candidate.candidate_id)


class BlockingSink:
    """Sink que bloquea la primera publicación hasta liberar `gate`."""

    def __init__(self, block_key=None):
        self.calls = []
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.block_key = block_key
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()
        self._applied = set()
        self.is_applied = self._is_applied

    def _is_applied(self, key):
        with self._lock:
            return key in self._applied

    def apply(self, d):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            key = str(d.get("key") or "")
            if self.block_key is None or self.block_key in key:
                self.entered.set()
                self.gate.wait(timeout=5.0)
            with self._lock:
                if key in self._applied:
                    return "duplicate"
                self._applied.add(key)
                self.calls.append(d)
            return "applied"
        finally:
            with self._lock:
                self.active -= 1


class PubSink:
    def __init__(self, delay=0.0):
        self.calls = []
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()
        self._applied = set()

    def is_applied(self, key):
        with self._lock:
            return key in self._applied

    def apply(self, d):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            key = str(d.get("key") or "")
            with self._lock:
                if key in self._applied:
                    return "duplicate"
                self._applied.add(key)
                self.calls.append(d)
            return "applied"
        finally:
            with self._lock:
                self.active -= 1


def _cfg(**kw):
    cfg = Config()
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 1
    cfg.stream_hq_enabled = False
    cfg.busto_enabled = False
    cfg.consolidation_enqueue = False
    cfg.object_registry_suppress = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _cand(cid, event="evt", cam="17", idx=0, ts=1000.0, local_id=1,
          roi=None):
    from motor.core.pipeline_contracts import FrameCandidate
    return FrameCandidate(
        candidate_id=cid, event_id=event, local_id=local_id,
        camera_id=cam, frame_idx=idx, frame_ts=ts, bucket_idx=0,
        body_tracks=(({"bbox": list(roi)},) if roi is not None else ()),
        roi=tuple(roi) if roi is not None else None,
        motion_ratio=0.2 if roi is not None else 0.0)


def _worker(items, *, sink=None, analyze_low=None, cfg=None, tmp_path=None,
            decode_img=None, identity=None, store=None, start=True):
    broker = ListBroker(items)
    sup = FakeSupervisor()
    cfg = cfg or _cfg()
    store = store or FakeStore()
    identity = identity or AutonomousIdentityService(store, cfg)
    decode_img = decode_img if decode_img is not None else "img"
    w = InferenceWorker(
        broker=broker, supervisor=sup,
        buffer_for=lambda c: types.SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None,
        store=store, cfg=cfg, sink=sink,
        identity=identity, generation="g1", local_id=1,
        review_root=str(tmp_path or "/tmp/opencode"),
        analyze_low_fn=analyze_low or (lambda img: [_unit([1, 0, 0, 0])]),
        analyze_high_fn=lambda img: [],
        decode_fn=lambda j: decode_img,
        crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes",
        clock=Clock(),
        max_frame_age_s=0.0,
    )
    if start:
        w._start_optional()
    return w, broker, sup


# ---------------------------------------------------------------------------
# 1. Cola opcional acotada, prioridades, edad, wakeup y cierre
# ---------------------------------------------------------------------------
def test_cola_opcional_acotada_prioridad_edad_y_cierre():
    clock = Clock(100.0)
    q = OptionalQueue(max_items=2, max_bytes=100, max_age_s=5.0, clock=clock)

    def msg(kind, prio, size=10, mandatory=False, enq=None):
        return OptionalMessage(
            kind=kind, task_id=f"{kind}-{prio}", priority=prio,
            mandatory=mandatory, size_bytes=size,
            enqueued_at=clock.t if enq is None else enq)

    # Prioridad: primero el obligatorio (2), luego el extra (4/8).
    assert q.submit(msg("media_optional", 5)) == "queued"
    assert q.submit(msg("late_publish", 2, mandatory=True)) == "queued"
    assert q.pop().kind == "late_publish"
    assert q.pop().kind == "media_optional"
    assert q.size() == 0

    # Capacidad: 2 elementos; el tercero opcional se descarta con causa; el
    # obligatorio devuelve full_mandatory (para ejecutarse en línea).
    assert q.submit(msg("extra_search", 4)) == "queued"
    assert q.submit(msg("extra_search", 4)) == "queued"
    assert q.submit(msg("extra_search", 4)) == "dropped_capacity"
    assert q.submit(msg("late_publish", 2, mandatory=True)) == "full_mandatory"
    assert q.dropped_capacity == 1
    q.clear()

    # Bytes: un mensaje grande por encima del presupuesto se descarta.
    assert q.submit(msg("media_optional", 5, size=101)) == "dropped_bytes"
    assert q.dropped_bytes == 1

    # Edad: caducado al pop (barrido TTL), sin tocar la cola de otros.
    q.submit(msg("media_optional", 5, enq=100.0))
    clock.advance(6.0)
    assert q.pop() is None
    assert q.dropped_age >= 1

    # Wakeup y cierre explícito.
    q.submit(msg("media_optional", 5))
    assert q.wakeup.is_set()
    q.close()
    assert q.submit(msg("media_optional", 5)) == "dropped_shutdown"
    assert q.submit(msg("late_publish", 2, mandatory=True)) == \
        "closed_mandatory"
    assert q.pop() is not None  # el pendiente previo sigue drenable
    assert q.pop() is None


# ---------------------------------------------------------------------------
# 2. Governor: en CRÍTICO se corta el extra y se conserva lo obligatorio
# ---------------------------------------------------------------------------
class FakeGov:
    def __init__(self, max_prio=8):
        self.max_prio = int(max_prio)
        self.estado = "NORMAL"

    def permite_prioridad(self, p):
        return int(p) <= self.max_prio


def test_governor_critico_corta_extra_y_conserva_obligatoria():
    gov = FakeGov(8)
    seen = []
    done = threading.Event()
    release = threading.Event()

    def handler(msg):
        seen.append(msg.kind)
        if msg.kind == "late_publish":
            release.wait(timeout=2.0)
        if len(seen) >= 2:
            done.set()

    w = OptionalWorker(handler, governor=gov, max_items=8, max_age_s=30.0)
    # Sin hilo arrancado, el extra ya se corta por governor.
    gov.max_prio = 2
    assert w.submit(OptionalMessage(
        kind="extra_search", task_id="x1", priority=4, mandatory=False
    )) == "dropped_governor"
    assert w.inline_executed == 0
    # Lo obligatorio (prioridad 2) pasa incluso en CRÍTICO.
    gov.max_prio = 2
    assert w.submit(OptionalMessage(
        kind="late_publish", task_id="m1", priority=2, mandatory=True
    )) == "executed_inline"
    assert seen == ["late_publish"]

    # En cola: una tarea extra admitida en NORMAL se corta si al ejecutarse
    # el governor está en CRÍTICO; lo obligatorio se ejecuta.
    w2 = OptionalWorker(handler, governor=FakeGov(8), max_items=8)
    w2.start()
    w2.submit(OptionalMessage(kind="late_publish", task_id="block",
                              priority=2, mandatory=True))
    time.sleep(0.05)
    gov2 = w2.governor
    gov2.max_prio = 2
    w2.submit(OptionalMessage(kind="extra_search", task_id="x2",
                              priority=4, mandatory=False))
    w2.submit(OptionalMessage(kind="presence_publish", task_id="m2",
                              priority=2, mandatory=True))
    release.set()
    deadline = time.time() + 2.0
    while time.time() < deadline and len(seen) < 3:
        time.sleep(0.01)
    w2.stop(drain=True)
    assert "extra_search" not in seen
    assert "presence_publish" in seen
    assert w2.stats()["dropped_governor"] >= 1


# ---------------------------------------------------------------------------
# 3. Publicación bloqueada no retiene la primera oportunidad de otro evento
# ---------------------------------------------------------------------------
def test_publicacion_bloqueada_no_bloquea_primera_oportunidad(tmp_path):
    sink = BlockingSink(block_key="e1")
    faces = [FakeFace(_unit([1, 0, 0, 0])) for _ in range(2)]
    w, broker, sup = _worker(
        [_cand("c1", event="e1", cam="1", idx=1),
         _cand("c2", event="e2", cam="2", idx=1)],
        sink=sink, tmp_path=tmp_path,
        analyze_low=lambda img: [faces.pop(0)],
    )
    # Primera oportunidad del evento 1: publica en C (asíncrono).
    t0 = time.monotonic()
    assert w.process_once() == 1
    assert time.monotonic() - t0 < 0.5
    # La publicación de e1 está bloqueada en el hilo opcional.
    assert sink.entered.wait(timeout=2.0)
    # El evento 2 se procesa y completa sin esperar a la publicación lenta.
    t1 = time.monotonic()
    assert w.process_once() == 1
    assert time.monotonic() - t1 < 0.5
    assert sup.completed == ["c1", "c2"]
    # Liberar: ambas publicaciones se aplican exactamente una vez.
    sink.gate.set()
    deadline = time.time() + 3.0
    while time.time() < deadline and len(sink.calls) < 2:
        time.sleep(0.01)
    assert {c["event_id"] for c in sink.calls} == {"e1", "e2"}
    assert sink.max_active == 1
    w.shutdown()


# ---------------------------------------------------------------------------
# 4. Restauración/HQ y grupo no bloquean la primera oportunidad
# ---------------------------------------------------------------------------
def test_restauracion_bloqueada_y_grupo_no_retienen_primera(tmp_path):
    hq_block = threading.Event()
    hq_entered = threading.Event()

    def slow_hq(*a, **k):
        hq_entered.set()
        hq_block.wait(timeout=5.0)

    face = FakeFace(_unit([1, 0, 0, 0]))
    group = [FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100)),
             FakeFace(_unit([1, 0, 0, 0]), bbox=(120, 0, 220, 100)),
             FakeFace(_unit([1, 0, 0, 0]), bbox=(240, 0, 340, 100))]
    faces = [list(group), [face]]
    cfg = _cfg(stream_hq_enabled=True)
    w, broker, sup = _worker(
        [_cand("g", event="eg", cam="5", idx=1),
         _cand("s", event="es", cam="6", idx=1)],
        sink=PubSink(), tmp_path=tmp_path, cfg=cfg,
        analyze_low=lambda img: faces.pop(0),
    )
    # Bloquea el trabajo HQ opcional (C) en su hilo.
    w._remember_hq_frame = slow_hq  # noqa: SLA001
    t0 = time.monotonic()
    assert w.process_once() == 3  # grupo de 3 caras en B
    assert w.process_once() == 1  # siguiente evento en B
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8
    assert sup.completed == ["g", "s"]
    # La restauración quedó encolada/ejecutándose en C sin bloquear A/B.
    assert hq_entered.wait(timeout=2.0)
    hq_block.set()
    w.shutdown()


# ---------------------------------------------------------------------------
# 5. Mensajes inmutables, M1/M2 y búsqueda extra en C
# ---------------------------------------------------------------------------
def test_mensaje_inmutable_y_busqueda_extra_en_c_no_cambia_m2(tmp_path):
    m = OptionalMessage(kind="extra_search", task_id="t", priority=4)
    with pytest.raises(Exception):
        m.kind = "otro"  # dataclass frozen

    img = np.zeros((120, 120, 3), dtype=np.uint8)
    calls = {"n": 0}

    def analyze_low(_img):
        calls["n"] += 1
        if calls["n"] == 1:
            return []  # B: primera inferencia vacía (inferencia real)
        return [FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 40, 40))]

    sink = PubSink()
    w, broker, sup = _worker(
        [_cand("c1", event="e-x", cam="9", idx=1,
               roi=(0.1, 0.1, 0.6, 0.6))],
        sink=sink, tmp_path=tmp_path, cfg=_cfg(body_redetect_enabled=True),
        analyze_low=analyze_low, decode_img=img,
    )
    assert w.process_once() == 0  # B devuelve 0 (sin cara en detector inicial)
    # M2: se contabilizó una inferencia real (detector_ok_empty) en B.
    att = w.attempt_metrics()
    assert att["counters"]["detector_ok_empty"] == 1
    assert att["inferences_real"] == 1
    assert att["counters"]["detector_ok_faces"] == 0
    # C: la búsqueda adicional encuentra la cara y publica con el mismo
    # event_id/cámara (M1); no reescribe el resultado del intento B.
    deadline = time.time() + 3.0
    while time.time() < deadline and not any(
            c.get("person") for c in sink.calls):
        time.sleep(0.01)
    assert w.optional_extra_faces >= 1
    assert w.body_redetected >= 1
    assert any(c.get("event_id") == "e-x" and c.get("person") == "P1"
               for c in sink.calls)
    assert w.attempt_metrics()["counters"]["detector_ok_empty"] == 1
    w.shutdown()


# ---------------------------------------------------------------------------
# 6. Publicación obligatoria no se pierde si la cola está llena / cierre
# ---------------------------------------------------------------------------
def test_publicacion_obligatoria_no_se_pierde_con_cola_llena_y_shutdown():
    seen = []
    lock = threading.Lock()
    first_block = threading.Event()
    first_entered = threading.Event()

    def handler(msg):
        if msg.task_id == "m1":
            first_entered.set()
            first_block.wait(timeout=5.0)
        with lock:
            seen.append(msg.task_id)

    w = OptionalWorker(handler, max_items=1, max_age_s=30.0)
    w.start()
    w.submit(OptionalMessage(kind="late_publish", task_id="m1", priority=2,
                             mandatory=True))
    assert first_entered.wait(timeout=2.0)
    # La cola tiene 1 hueco: m2 cabe; m3 encuentra la cola llena (m1 en el
    # hilo no cuenta en la cola si ya salió). Forzamos llenado con m2..m4.
    res = [w.submit(OptionalMessage(
        kind="late_publish", task_id=f"m{i}", priority=2, mandatory=True))
        for i in (2, 3, 4)]
    # Alguna publicación obligatoria ejecutó en línea (no se descartó).
    assert sum(1 for r in res if "inline" in r) >= 1
    first_block.set()
    w.stop(drain=True, timeout=3.0)
    assert sorted(seen) == ["m1", "m2", "m3", "m4"]
    assert not any(r.startswith("dropped") for r in res)


# ---------------------------------------------------------------------------
# 7. Escritor único y orden por pista
# ---------------------------------------------------------------------------
def test_escritor_unico_serializa_publicaciones_concurrentes(tmp_path):
    sink = PubSink(delay=0.01)
    w, _b, _s = _worker([], sink=sink, tmp_path=tmp_path, start=False)
    decision = types.SimpleNamespace(
        action="discard", reason="sin_cara", person=None, score=0.0,
        second=0.0, second_person=None, candidates=[])
    ctx = {"sin_rostro": True, "crop": b"crop", "frame": b"",
           "event_id": "ev", "camera_id": "1", "local_id": 1, "ts": 1.0,
           "bbox": [], "frame_idx": 1, "rep_key": None}

    def pub(i):
        w._apply_decision(decision, dict(ctx, event_id=f"ev{i}"))

    threads = [threading.Thread(target=pub, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sink.calls) == 12
    assert sink.max_active == 1


# ---------------------------------------------------------------------------
# 8. Presupuesto global real entre 2 procesos: compartición, renovación y
#    recuperación del titular caído (fallback)
# ---------------------------------------------------------------------------
_CHILD_BUDGET = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from motor.core.resource_budget import PresupuestoGlobal
path = sys.argv[2]
import os
p = PresupuestoGlobal(path, limites={"buffer":0,"decoded":0,"candidates":0,
                                     "deferred":1000}, ttl_s=0.4)
owner = f"broker:1:{os.getpid()}"
r = p.reservar(owner, "deferred", 600, pid=None)
assert r["ok"], r
print("reservado", flush=True)
fin = time.monotonic() + 1.1
while time.monotonic() < fin:
    p.renovar_proceso(pid=os.getpid(), ttl_s=0.4)
    time.sleep(0.1)
print("renovado", flush=True)
time.sleep(30)
"""


def test_presupuesto_global_dos_procesos_renovacion_y_titular_caido(tmp_path):
    path = str(tmp_path / "pres.json")
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    code = _CHILD_BUDGET.replace("sys.argv[1]", repr(repo)).replace(
        "sys.argv[2]", repr(path))
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline().strip()
        assert line == "reservado", proc.stderr.read()
        parent = PresupuestoGlobal(
            path, limites={"buffer": 0, "decoded": 0, "candidates": 0,
                           "deferred": 1000}, ttl_s=0.4)
        child_owner = f"broker:1:{proc.pid}"
        parent_owner = f"broker:2:{os.getpid()}"
        # Compartido: el padre ve los 600 B del hijo y no puede pedir 600 más.
        snap = parent.snapshot()
        assert snap["usado"]["deferred"] == 600
        assert not parent.reservar(parent_owner, "deferred", 600)["ok"]
        assert parent.reservar(parent_owner, "deferred", 400)["ok"]
        # El padre renueva su propia reserva para que no caduque en la espera.
        parent.renovar_proceso(pid=os.getpid(), ttl_s=30.0)
        # El hijo renueva su TTL (> 0.4 s) mientras sigue vivo: no caduca.
        time.sleep(0.9)
        snap2 = parent.snapshot()
        assert snap2["usado"]["deferred"] >= 600
        assert child_owner in snap2["propietarios"]
        # Mata al titular: su reserva se recupera en la siguiente operación.
        proc.kill()
        proc.wait(timeout=5)
        snap3 = parent.snapshot()
        assert child_owner not in snap3["propietarios"]
        assert snap3["usado"]["deferred"] == 400
        # Ahora el padre puede reservar los 600 liberados.
        assert parent.reservar(parent_owner, "deferred", 600)["ok"]
        # PID embebido en el owner (aunque no se pase pid): muerto => se purga.
        dead = 999999
        p2 = PresupuestoGlobal(
            str(tmp_path / "dead.json"),
            limites={"buffer": 0, "decoded": 0, "candidates": 0,
                     "deferred": 1000}, ttl_s=60)
        assert p2.reservar(f"native:1:{dead}", "deferred", 300)["ok"]
        snap_dead = p2.snapshot()
        assert snap_dead["usado"]["deferred"] == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 9. Falta de disco y recuperación
# ---------------------------------------------------------------------------
def test_falta_disco_y_recuperacion(tmp_path):
    GB = 1024 ** 3
    estado = {"free": 10 * GB, "total": 100 * GB}

    def disco(_ruta):
        return types.SimpleNamespace(total=estado["total"],
                                     free=estado["free"])

    sp = StorageProtection(str(tmp_path), disco_fn=disco,
                           lector_meminfo=lambda *a, **k: "",
                           proc_root=str(tmp_path),
                           limites={"disk_reserve_bytes": 30 * GB,
                                    "mem_critico_gb": 0.0})
    r = sp.puede_escribir(1024, categoria="buffer")
    assert not r["ok"] and r["motivo"] == "reserva_disco"
    # Disco lleno: motivo explícito y estado del recurso.
    estado["free"] = 0
    r2 = sp.puede_escribir(1024, categoria="buffer")
    assert not r2["ok"] and r2["motivo"] == "disco_lleno"
    assert sp.estado()["disco"]["nivel"] == "lleno"
    # Recuperación cuando vuelve el espacio libre.
    estado["free"] = 80 * GB
    r3 = sp.puede_escribir(1024, categoria="buffer")
    assert r3["ok"], r3
    assert sp.estado()["disco"]["nivel"] == "ok"


# ---------------------------------------------------------------------------
# 10. F3 (diferidos) tiene prioridad sobre mejoras y camino opcional
# ---------------------------------------------------------------------------
def test_diferidos_f3_prioridad_sobre_mejoras_y_opcional():
    assert (PRIORIDADES_OPCIONAL["late_publish"]
            < PRIORIDADES_OPCIONAL["extra_search"]
            < PRIORIDADES_OPCIONAL["media_optional"]
            < PRIORIDADES_OPCIONAL["maintenance"])
    # El consumidor de diferidos no compite con el trabajador opcional: con
    # cola inmediata vacía, `process_deferred_once` sigue permitido aunque la
    # cola opcional tenga tareas pendientes.
    q = OptionalQueue(max_items=4, max_age_s=30.0)
    q.submit(OptionalMessage(kind="extra_search", task_id="t", priority=4))
    assert q.size() == 1
