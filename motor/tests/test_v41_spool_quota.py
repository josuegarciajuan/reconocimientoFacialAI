"""RF V4.1/R01 — cuota, estadísticas incrementales y ciclo de vida del spool.

Escenarios de almacenamiento aislado (tmp_path): nunca se llena el disco real.
"""
from __future__ import annotations

import threading

import pytest

from motor.core.evidence_spool import EvidenceSpool
from motor.core.pipeline_contracts import EvidencePacket, FrameCandidate, InstanceRef


def _packet(pid="pkt1", event_id="evt1", created_at=1010.0) -> EvidencePacket:
    c = FrameCandidate(
        candidate_id=f"{event_id}:c0", event_id=event_id, local_id=1,
        camera_id="17", frame_idx=10, frame_ts=1000.0, bucket_idx=0,
    )
    return EvidencePacket(
        packet_id=pid, event_id=event_id,
        instance=InstanceRef(instance="rf", run_generation="g1"),
        local_id=1, camera_id="17", generation="g1",
        started_at=1000.0, ended_at=1010.0, candidates=[c], files={},
        config_hash="h", reasons=("face",), created_at=created_at,
    )


def _jpeg(n: int) -> bytes:
    return b"\xff\xd8" + b"x" * max(0, n) + b"\xff\xd9"


def _jpegs(p) -> dict[str, bytes]:
    return {c.candidate_id: _jpeg(100) for c in p.candidates}


def test_cola_vacia(tmp_path):
    spool = EvidenceSpool(tmp_path)
    st = spool.stats()
    assert st.pending == 0 and st.over_quota is False and st.usage_pct == 0.0


def test_cuota_rechaza_sobre_100_y_no_crece(tmp_path):
    spool = EvidenceSpool(tmp_path, max_bytes=20_000)
    assert spool.write_packet(_packet("p0"), {"c": _jpeg(5000)}) is not None
    refused = False
    for i in range(1, 30):
        r = spool.write_packet(_packet(f"p{i}"), {"c": _jpeg(5000)})
        if r is None:
            refused = True
            break
    assert refused, "la cuota debe rechazar la escritura antes de superar 100%"
    st = spool.stats()
    assert st.usage_pct <= 100.0 + 1e-6
    # Rechazos visibles y sin crecimiento adicional.
    assert st.rejected >= 1
    before = st.pending
    assert spool.write_packet(_packet("extra"), {"c": _jpeg(5000)}) is None
    assert spool.stats().pending == before


def test_historico_145_preservado_y_nuevas_escrituras_rechazadas(tmp_path):
    """Simula un spool histórico por encima del 100% (caso real 145%)."""
    spool = EvidenceSpool(tmp_path)
    for i in range(5):
        spool.write_packet(_packet(f"h{i}"), {"c": _jpeg(4000)})
    before = spool.stats()
    assert before.pending == 5
    # Reduce la cuota para situar la ocupación actual por encima del 100%.
    spool.max_bytes = max(1024, int(before.bytes_total * 0.6))
    st = spool.stats()
    assert st.usage_pct > 100.0 and st.over_quota is True
    # Las escrituras nuevas se rechazan; el histórico permanece intacto.
    assert spool.write_packet(_packet("nueva"), {"c": _jpeg(4000)}) is None
    assert spool.stats().pending == 5
    assert len(spool._packet_dirs("pending")) == 5


def test_reserva_de_disco_rechaza(tmp_path):
    spool = EvidenceSpool(tmp_path, disk_reserve_gb=1_000_000.0)
    assert spool.write_packet(_packet("p"), {"c": _jpeg(100)}) is None
    assert spool.rejected >= 1
    assert spool.last_reject_reason in ("reserva_disco", "quota_llena")


def test_escritores_concurrentes_no_rompen_contabilidad(tmp_path):
    spool = EvidenceSpool(tmp_path, max_bytes=10 * 1024 * 1024)
    results = []
    errors = []

    def writer(k: int):
        try:
            for i in range(10):
                p = _packet(f"w{k}-{i}", event_id=f"e{k}-{i}")
                results.append(spool.write_packet(p, {"c": _jpeg(200)}))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    st = spool.stats()
    assert st.pending == 40
    assert st.usage_pct <= 100.0 + 1e-6


def test_stats_no_recorre_arbol_si_hay_contador(tmp_path):
    spool = EvidenceSpool(tmp_path)
    spool.write_packet(_packet("p"), {"c": _jpeg(100)})
    # Si stats() recorriera el árbol, esta función fallaría.
    def _boom(*_a, **_k):
        raise AssertionError("stats() no debe recorrer el árbol con contador")

    spool._scan_usage_unlocked = _boom
    st = spool.stats()
    assert st.pending == 1


def test_contador_corrupto_se_reconstruye(tmp_path):
    spool = EvidenceSpool(tmp_path)
    spool.write_packet(_packet("p"), {"c": _jpeg(100)})
    # Corrompe el fichero de uso: stats debe reconstruirlo desde el árbol
    # (spool pequeño -> recorrido acotado síncrono).
    with open(spool._usage_path, "w", encoding="utf-8") as fh:
        fh.write("{corrupto")
    st = spool.stats()
    assert st.pending == 1 and st.reconciled is True


def test_historico_grande_responde_conservador(tmp_path, monkeypatch):
    """Histórico > límite: no bloquea; responde conservador y construye fondo."""
    spool = EvidenceSpool(tmp_path)
    for i in range(4):
        p = _packet(f"p{i}", f"evt-{i}")
        spool.write_packet(p, {"c": _jpeg(100)})
    import os
    os.remove(spool._usage_path)  # simula primer arranque sobre histórico
    spool.usage_scan_limit = 2
    # Desactiva el constructor en segundo plano para observarlo determinista.
    spool._build_usage_bg = lambda: None
    st = spool.stats()
    assert st.reconciled is False
    assert st.over_quota is True
    # Sin índice, la escritura se rechaza rápido (no crece ni recorre árbol).
    assert spool.write_packet(_packet("nueva"), {"c": _jpeg(100)}) is None
    # La reconstrucción explícita (o la del hilo de fondo) deja el índice.
    st2 = spool.reconcile()
    assert st2.reconciled is True and st2.pending == 4


def test_duplicado_idempotente(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet("p")
    d1 = spool.write_packet(p, _jpegs(p))
    d2 = spool.write_packet(p, _jpegs(p))
    assert d1 == d2
    assert spool.stats().pending == 1


def test_paquete_corrupto_detectado(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet("p")
    d = spool.write_packet(p, _jpegs(p))
    jpg = next(d.glob("*.jpg"))
    jpg.write_bytes(b"corrupto")
    assert any("checksum" in x for x in spool.verify(d))


def test_reclamacion_huerfana_se_recupera(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet("p")
    spool.write_packet(p, _jpegs(p))
    dest = spool.claim("p", owner="worker-x")
    assert dest is not None
    assert (dest / "owner.txt").is_file()
    assert spool.stats().claimed == 1 and spool.stats().pending == 0
    moved = spool.recover_orphaned_claims(max_age_s=0.0)
    assert moved == 1
    st = spool.stats()
    assert st.pending == 1 and st.claimed == 0


def test_transiciones_actualizan_contador(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet("p")
    spool.write_packet(p, _jpegs(p))
    spool.claim("p", owner="w")
    spool.complete("p")
    st = spool.stats()
    assert (st.pending, st.claimed, st.applied, st.dead_letter) == (0, 0, 1, 0)
    # fail desde pending -> dead_letter
    spool.write_packet(_packet("q"), _jpegs(_packet("q")))
    spool.fail("q", "motivo")
    st2 = spool.stats()
    assert st2.dead_letter == 1 and st2.pending == 0


def test_cleanup_applied_descuenta_contador(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet("p")
    spool.write_packet(p, _jpegs(p))
    applied = spool.complete("p")
    import os
    os.utime(applied, (1_000_000.0, 1_000_000.0))
    removed = spool.cleanup_applied(max_age_s=3600, now=1_000_000.0 + 7200)
    assert removed == 1
    st = spool.stats()
    assert st.applied == 0 and st.bytes_total == 0
