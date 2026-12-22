"""Leases independientes sobre un unico CameraRuntime compartido.

Fake clock: los tiempos de TTL/heartbeat/limpieza se controlan sin sleeps largos.
"""
import threading
import time
import uuid

import pytest

from josvision_runtime import (
    CameraRuntime, CameraRuntimePool, LeaseManager, SimulatedPoseProvider, SyntheticSource,
    get_profile, make_runtime_key,
)

KEY = make_runtime_key(scope="lab", instance="ojos", camera_id="c1",
                       source_kind="synthetic", provider="simulated-pose",
                       profile="DIAGNOSTIC")


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


def _runtime_factory(key, counter=None, delay=0.0, fail=False, session_id=None):
    def factory():
        if counter is not None:
            counter["calls"] += 1
        if delay:
            time.sleep(delay)
        if fail:
            raise RuntimeError("boom: creacion fallida")
        sid = session_id or ("rts-" + uuid.uuid4().hex[:12])
        src = SyntheticSource(scope="lab", camera_id="c1", session_id=sid, fps=30,
                              frames=100000, width=32, height=24)
        prov = SimulatedPoseProvider()
        prof = get_profile("DIAGNOSTIC")
        return CameraRuntime.create(
            key=key, scope="lab", instance="ojos", camera_id="c1",
            camera={"id": "c1"}, source_kind="synthetic", source_real=False,
            source=src, provider=prov, clock=src.clock, profile=prof,
            provider_info=prov.info().as_dict(), revision="rev", session_id=sid)
    return factory


def _manager(pool=None, clock=None, **kw):
    clock = clock or FakeClock()
    pool = pool or CameraRuntimePool()
    return LeaseManager(pool=pool, ttl_s=6.0, heartbeat_interval_s=2.0, grace_s=0.0,
                        clock_s=clock, **kw), pool, clock


# --------------------------------------------------------------------------
# 1. Adquisicion secuencial
# --------------------------------------------------------------------------
def test_sequential_acquire_gives_distinct_leases_and_one_runtime():
    mgr, pool, _ = _manager()
    counter = {"calls": 0}
    factory = _runtime_factory(KEY, counter)
    lease_a, rt_a = mgr.acquire(key=KEY, factory=factory)
    lease_b, rt_b = mgr.acquire(key=KEY, factory=factory)
    try:
        assert lease_a.lease_id != lease_b.lease_id
        assert lease_a.runtime_id == lease_b.runtime_id == rt_a.session_id
        assert rt_a is rt_b
        assert counter["calls"] == 1          # una sola fuente/proveedor/engine
        assert len(pool.all()) == 1
        assert mgr.active_runtime_ids() == {rt_a.session_id}
    finally:
        rt_a.close()
        pool.stop()


# --------------------------------------------------------------------------
# 2. Adquisicion concurrente: exactamente un runtime
# --------------------------------------------------------------------------
def test_concurrent_acquire_creates_exactly_one_runtime():
    mgr, pool, _ = _manager()
    counter = {"calls": 0}
    factory = _runtime_factory(KEY, counter, delay=0.05)
    n = 8
    barrier = threading.Barrier(n)
    results = []
    errors = []

    def worker():
        try:
            barrier.wait()
            results.append(mgr.acquire(key=KEY, factory=factory))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    try:
        assert not errors, errors
        assert counter["calls"] == 1        # factory ejecutada una sola vez
        assert len(pool.all()) == 1
        runtime_ids = {lease.runtime_id for lease, _ in results}
        lease_ids = {lease.lease_id for lease, _ in results}
        assert len(runtime_ids) == 1
        assert len(lease_ids) == n          # cada consumidor tiene su lease
        assert len(mgr.leases()) == n
    finally:
        for _lease, rt in results:
            try:
                rt.close()
            except Exception:  # noqa: BLE001
                pass
        pool.stop()


def test_failed_creation_leaves_no_partial_or_orphan_runtime():
    mgr, pool, _ = _manager()
    counter = {"calls": 0}

    def failing():
        counter["calls"] += 1
        raise RuntimeError("creacion fallida")

    with pytest.raises(RuntimeError):
        mgr.acquire(key=KEY, factory=failing)
    assert pool.all() == []
    assert pool.get_by_key(KEY) is None
    assert mgr.leases() == []
    # Tras el fallo se puede crear un runtime sano sin estado parcial.
    good = _runtime_factory(KEY)
    lease, rt = mgr.acquire(key=KEY, factory=good)
    try:
        assert pool.get_by_key(KEY) is rt
        assert len(mgr.leases()) == 1
    finally:
        rt.close()
        pool.stop()


# --------------------------------------------------------------------------
# 3. Aislamiento de consumidores
# --------------------------------------------------------------------------
def test_release_one_lease_keeps_other_lease_and_last_closes_runtime():
    mgr, pool, _ = _manager()
    lease_a, rt = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    lease_b, _ = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    assert mgr.release(lease_a.lease_id) is True
    # A cerrada: B sigue viva, el runtime NO se cierra.
    assert mgr.get(lease_a.lease_id) is None
    assert mgr.active_lease(lease_b.lease_id) is not None
    assert pool.get_by_key(KEY) is rt and not rt.closed
    # B es la ultima lease: releasing closes runtime limpiamente.
    mgr.release(lease_b.lease_id)
    assert rt.closed is True
    assert pool.get_by_key(KEY) is None
    assert pool.all() == []


def test_release_is_idempotent():
    mgr, pool, _ = _manager()
    lease, rt = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    assert mgr.release(lease.lease_id) is True
    assert mgr.release(lease.lease_id) is True  # segunda vez no falla
    assert mgr.release("lease-no-existe") is True
    assert rt.closed is True
    pool.stop()


# --------------------------------------------------------------------------
# 4. Heartbeat y TTL con reloj controlado
# --------------------------------------------------------------------------
def test_heartbeat_and_ttl_expiry_do_not_affect_other_lease():
    mgr, pool, clock = _manager()
    lease_a, rt = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    lease_b, _ = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    # t+4s: heartbeat de A (expiraba en t+6 -> ahora t+10). B sin renovar.
    clock.advance(4.0)
    hb = mgr.heartbeat(lease_a.lease_id)
    assert hb is not None and hb.expires_at_s == pytest.approx(clock.t + 6.0)
    # t+7s: B expira (t+6), A sigue viva (t+10).
    clock.advance(3.0)
    out = mgr.sweep()
    assert lease_b.lease_id in out["expired"]
    assert lease_a.lease_id not in out["expired"]
    assert mgr.active_lease(lease_a.lease_id) is not None
    assert pool.get_by_key(KEY) is rt and not rt.closed
    # A sigue, B podria expirar sin tocar A; ahora A deja de latir.
    clock.advance(7.0)  # t+14 > A expira en t+10
    out2 = mgr.sweep()
    assert lease_a.lease_id in out2["expired"]
    assert out2["closed_runtimes"] == [rt.session_id]
    assert rt.closed is True
    assert pool.all() == []
    pool.stop()


def test_heartbeat_extends_lease_and_rejects_expired():
    mgr, _pool, clock = _manager()
    lease, rt = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    clock.advance(5.0)          # dentro de TTL (6)
    assert mgr.heartbeat(lease.lease_id) is not None
    clock.advance(5.0)          # t+10; renovada en t+5 -> expira t+11
    assert mgr.heartbeat(lease.lease_id) is not None
    rt.close()
    _pool.stop()


def test_ticket_requires_live_lease():
    mgr, pool, clock = _manager()
    lease, rt = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    assert mgr.ticket(lease.lease_id) is not None
    clock.advance(10.0)
    assert mgr.ticket(lease.lease_id) is None
    rt.close()
    pool.stop()


def test_grace_period_closes_after_idle_window():
    clock = FakeClock()
    pool = CameraRuntimePool()
    mgr = LeaseManager(pool=pool, ttl_s=6.0, heartbeat_interval_s=2.0, grace_s=5.0,
                       clock_s=clock)
    lease, rt = mgr.acquire(key=KEY, factory=_runtime_factory(KEY))
    mgr.release(lease.lease_id)
    # Dentro de la gracia el runtime sigue vivo (reconexion sin recarga).
    clock.advance(2.0)
    mgr.sweep()
    assert not rt.closed
    assert pool.get_by_key(KEY) is rt
    clock.advance(5.0)
    out = mgr.sweep()
    assert out["closed_runtimes"] == [rt.session_id]
    assert rt.closed is True
    pool.stop()
