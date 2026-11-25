"""Tests de F6 (backup/journal/rollback) y F7 (detección de persona sin cara)."""
import json
import os

import numpy as np
import pytest

from motor.core import backup as backup_mod
from motor.core.backup import (Journal, counts_match, expected_counts,
                               load_manifest, load_store_snapshot,
                               restore_store_snapshot,
                               validate_rollback_manifest, verify_restore,
                               write_manifest)
from motor.core.store import FaceStore
from motor.cruces import PersonDetector, bbox_iou, bbox_overlap
from motor.procesa_video import cuerpo_sin_cara, guardar_cuerpo_sin_cara


# ---------------------------------------------------------------------------
# F6: journal
# ---------------------------------------------------------------------------

def test_journal_append_and_read(tmp_path):
    j = Journal(str(tmp_path / "j.jsonl"))
    j.append({"op": "merge", "src": "A", "dst": "B", "n": 3})
    j.append({"op": "remove", "cod": "C"})
    entries = j.entries()
    assert len(entries) == 2
    assert entries[0]["op"] == "merge" and entries[1]["cod"] == "C"


def test_journal_append_concurrent(tmp_path):
    j = Journal(str(tmp_path / "j.jsonl"))
    import threading

    def w(i):
        for _ in range(10):
            j.append({"op": "t", "i": i})

    threads = [threading.Thread(target=w, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(j.entries()) == 50


def test_journal_empty_missing_file(tmp_path):
    assert Journal(str(tmp_path / "no.jsonl")).entries() == []


# ---------------------------------------------------------------------------
# F7: PersonDetector (personas sin cara)
# ---------------------------------------------------------------------------

def _synthetic_frame(person_bbox, bg=(60, 60, 60), fg=(200, 200, 200), size=(240, 320)):
    frame = np.full((size[0], size[1], 3), bg, dtype=np.uint8)
    x, y, w, h = person_bbox
    frame[y:y + h, x:x + w] = fg
    return frame


def test_person_detector_finds_moving_object():
    det = PersonDetector()
    # fondo estático durante 5 frames para entrenar MOG2
    for _ in range(5):
        det.process(_synthetic_frame((0, 0, 10, 10), fg=(60, 60, 60)))
    bboxes = det.process(_synthetic_frame((50, 60, 40, 120)))
    assert any(w >= 30 and h >= 80 for (x, y, w, h) in bboxes)


def test_person_detector_no_motion_no_boxes():
    det = PersonDetector()
    frame = _synthetic_frame((0, 0, 10, 10), fg=(60, 60, 60))
    for _ in range(5):
        det.process(frame)
    bboxes = det.process(frame)     # mismo frame -> sin movimiento nuevo
    assert len(bboxes) <= 1         # tolerancia: ruido residual del primer frame


def test_bbox_iou():
    assert bbox_iou((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)
    assert bbox_iou((0, 0, 10, 10), (100, 100, 10, 10)) == 0.0
    assert 0.0 < bbox_iou((0, 0, 20, 20), (10, 10, 20, 20)) < 1.0


def test_bbox_overlap():
    assert bbox_overlap((0, 0, 10, 10), (5, 5, 10, 10))
    assert not bbox_overlap((0, 0, 10, 10), (20, 20, 10, 10))


def test_cuerpo_sin_cara_excluye_persona_con_rostro():
    class _Face:
        bbox = (50, 60, 80, 95)

    assert not cuerpo_sin_cara((40, 40, 80, 160), [_Face()])
    assert cuerpo_sin_cara((200, 40, 60, 160), [_Face()])


def test_guardar_cuerpo_sin_cara_nombre_y_dedup(tmp_path):
    from motor.core.config import Config
    ruta = str(tmp_path)
    frame = _synthetic_frame((40, 40, 80, 160))
    buf = []
    assert guardar_cuerpo_sin_cara(ruta, "1", "cam1", "clip", frame,
                                   (40, 40, 80, 160), 1.25, Config(), buf)
    out = tmp_path / "motor/caras/sinclasificar/1/cam1_cuerpo/clip_1.250000_nocara.jpg"
    assert out.exists()
    # Mismo bbox (IoU alto) -> dedup, no crece la cola de cuerpos.
    assert not guardar_cuerpo_sin_cara(ruta, "1", "cam1", "clip", frame,
                                       (41, 41, 80, 160), 1.30, Config(), buf)


def test_person_detector_multiples_personas_no_mezcla(tmp_path):
    """Dos cuerpos en el mismo frame generan bboxes independientes; si uno
    solapa una cara, solo el otro es apto para `_nocara`."""
    det = PersonDetector()
    bg = _synthetic_frame((0, 0, 10, 10), fg=(60, 60, 60))
    for _ in range(5):
        det.process(bg)
    frame = bg.copy()
    frame[60:190, 30:90] = 200       # persona 1
    frame[60:190, 210:270] = 200     # persona 2
    boxes = det.process(frame)
    assert len(boxes) >= 2

    class _Face:
        bbox = (40, 70, 80, 110)     # cara dentro de la persona 1

    aptos = [bb for bb in boxes if cuerpo_sin_cara(bb, [_Face()])]
    assert aptos
    assert all(not bbox_overlap(bb, _Face().bbox) for bb in aptos)


# ---------------------------------------------------------------------------
# F6: merge_undoable + restore (integración con backup)
# ---------------------------------------------------------------------------

def _rnd(seed):
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(512)
    return (v / np.linalg.norm(v)).astype(np.float32)


def test_journal_with_merge_undoable_roundtrip(tmp_path):
    p = str(tmp_path / "face_enc_v2")
    s = FaceStore(p)
    s.add("A", [_rnd(1)], [80.0], ["f"])
    s.add("B", [_rnd(2), _rnd(3)], [70.0, 60.0], ["pi", "pd"])

    j = Journal(str(tmp_path / "backup" / "journal.jsonl"))
    s.save_snapshot_bytes(str(tmp_path / "backup" / "face_enc_v2.bak"))
    entry = s.merge_undoable("A", "B")
    j.append({"op": "merge", "src": entry["src"], "dst": entry["dst"],
              "encodings_moved": entry["encodings_moved"]})
    assert set(s.persons()) == {"A"}

    # rollback del store (la BD se restaura aparte con el dump)
    data = s.load_snapshot_bytes(str(tmp_path / "backup" / "face_enc_v2.bak"))
    with open(p, "wb") as fh:
        import pickle
        pickle.dump(data, fh)
    s2 = FaceStore(p)
    assert set(s2.persons()) == {"A", "B"}
    assert s2.count("B") == 2
    assert len(j.entries()) == 1


# ---------------------------------------------------------------------------
# F6: contrato de manifest y rollback multi-local
# ---------------------------------------------------------------------------

def _snapshot_store(tmp_path, name, seeds):
    p = str(tmp_path / f"{name}.pkl")
    s = FaceStore(p)
    s.add("A", [_rnd(i) for i in seeds], [80.0] * len(seeds), ["f"] * len(seeds))
    bak = str(tmp_path / f"{name}.bak")
    s.save_snapshot_bytes(bak)
    return p, bak


def test_expected_counts_contrato_y_alias_legado():
    counts = {"personas": 3, "estancias": 7, "store_persons": 2}
    assert expected_counts({"before_counts": counts}) == counts
    assert expected_counts({"antes": counts}) == counts
    assert expected_counts({}) is None
    assert expected_counts({"before_counts": {"personas": 3}}) is None


def test_validate_rollback_manifest_local_y_conteos():
    manifest = {"local_id": "2",
                "before_counts": {"personas": 3, "estancias": 7,
                                  "store_persons": 2}}
    assert validate_rollback_manifest(manifest, "2")["personas"] == 3
    with pytest.raises(RuntimeError, match="otro local"):
        validate_rollback_manifest(manifest, "1")
    with pytest.raises(RuntimeError, match="manifest inconsistente"):
        validate_rollback_manifest({"local_id": "2"}, "2")


def test_manifest_contrato_unico_y_legado(tmp_path):
    out = tmp_path / "backup"
    out.mkdir()
    write_manifest(str(out), op="test", local_id="2",
                   before_counts={"personas": 3, "estancias": 7,
                                  "store_persons": 2})
    m = load_manifest(str(out))
    assert m["local_id"] == "2"
    assert expected_counts(m)["store_persons"] == 2


def test_rollback_multi_local_no_toca_otro_store(tmp_path):
    p1, bak1 = _snapshot_store(tmp_path, "local1", [1, 2])
    p2, bak2 = _snapshot_store(tmp_path, "local2", [3, 4])

    # Cambios posteriores en ambos locales.
    FaceStore(p1).add("B", [_rnd(9)], [80.0], ["f"])
    FaceStore(p2).add("B", [_rnd(8)], [80.0], ["f"])

    restore_store_snapshot(p2, bak2)
    # local2 vuelve al snapshot; local1 conserva su cambio posterior.
    assert set(FaceStore(p2).persons()) == {"A"}
    assert set(FaceStore(p1).persons()) == {"A", "B"}


def test_restore_idempotente(tmp_path):
    p, bak = _snapshot_store(tmp_path, "local", [1, 2])
    FaceStore(p).add("B", [_rnd(9)], [80.0], ["f"])
    restore_store_snapshot(p, bak)
    restore_store_snapshot(p, bak)
    assert set(FaceStore(p).persons()) == {"A"}
    assert FaceStore(p).count("A") == 2


def test_snapshot_corrupto_no_sobrescribe_store(tmp_path):
    p, _ = _snapshot_store(tmp_path, "local", [1])
    before = open(p, "rb").read()
    bad = tmp_path / "bad.bak"
    bad.write_bytes(b"no-es-un-pickle")
    with pytest.raises(RuntimeError, match="pickle inválido"):
        load_store_snapshot(str(bad))
    with pytest.raises(RuntimeError, match="pickle inválido"):
        restore_store_snapshot(p, str(bad))
    assert open(p, "rb").read() == before


def test_restauracion_interrumpida_no_sobrescribe(tmp_path, monkeypatch):
    p, bak = _snapshot_store(tmp_path, "local", [1])
    FaceStore(p).add("B", [_rnd(9)], [80.0], ["f"])
    before = open(p, "rb").read()

    def boom(path, data):
        raise OSError("interrupción simulada")

    monkeypatch.setattr(backup_mod, "atomic_write_bytes", boom)
    with pytest.raises(OSError):
        restore_store_snapshot(p, bak)
    assert open(p, "rb").read() == before


def test_verify_restore_conteos_y_divergencia(tmp_path, monkeypatch):
    p, _ = _snapshot_store(tmp_path, "local", [1, 2])
    store = FaceStore(p)
    monkeypatch.setattr(backup_mod, "count_personas", lambda ruta: 3)
    monkeypatch.setattr(backup_mod, "count_estancias", lambda ruta: 7)
    expected = {"personas": 3, "estancias": 7, "store_persons": 1}
    assert counts_match({"personas": 3, "estancias": 7, "store_persons": 1},
                        expected)
    verify_restore("ruta", store, expected, 2)
    with pytest.raises(RuntimeError, match="no coinciden"):
        verify_restore("ruta", store, {**expected, "personas": 4}, 2)


def _rollback_fixture(tmp_path, op, local_id="2"):
    ruta = str(tmp_path)
    store_path = tmp_path / "motor/bbdd_reconocimiento" / local_id / "face_enc_v2"
    store_path.parent.mkdir(parents=True)
    s = FaceStore(str(store_path))
    s.add("A", [_rnd(1)], [80.0], ["f"])
    backup_dir = tmp_path / "motor/backups" / f"20260101_000000_{op}"
    backup_dir.mkdir(parents=True)
    s.save_snapshot_bytes(str(backup_dir / "face_enc_v2.bak"))
    (backup_dir / "db_snapshot.sql").write_text("-- fixture", encoding="utf-8")
    Journal(str(backup_dir / "journal.jsonl")).append({"op": "merge", "src": "B", "dst": "A"})
    write_manifest(str(backup_dir), op=op, local_id=local_id,
                   before_counts={"personas": 1, "estancias": 2,
                                  "store_persons": 1})
    # Estado actual distinto del snapshot (la operación que se deshace).
    s.add("B", [_rnd(9)], [80.0], ["f"])
    return ruta, str(store_path), backup_dir


def test_backfill_rollback_usa_local_real(tmp_path, monkeypatch):
    from motor import backfill_merge
    ruta, store_path, backup_dir = _rollback_fixture(tmp_path, "backfill")
    monkeypatch.setattr(backfill_merge, "restore_db", lambda ruta, sql: None)
    monkeypatch.setattr(backup_mod, "count_personas", lambda ruta: 1)
    monkeypatch.setattr(backup_mod, "count_estancias", lambda ruta: 2)
    assert backfill_merge._rollback(ruta, str(backup_dir), "2") == 0
    assert set(FaceStore(store_path).persons()) == {"A"}


def test_limpiar_catchall_rollback_usa_local_real(tmp_path, monkeypatch):
    from motor import limpiar_catchall
    ruta, store_path, backup_dir = _rollback_fixture(tmp_path, "catchall")
    monkeypatch.setattr(limpiar_catchall, "restore_db", lambda ruta, sql: None)
    monkeypatch.setattr(backup_mod, "count_personas", lambda ruta: 1)
    monkeypatch.setattr(backup_mod, "count_estancias", lambda ruta: 2)
    assert limpiar_catchall._rollback(ruta, str(backup_dir), "2") == 0
    assert set(FaceStore(store_path).persons()) == {"A"}


def test_rollback_aborta_si_manifest_es_de_otro_local(tmp_path, monkeypatch):
    from motor import backfill_merge
    ruta, store_path, backup_dir = _rollback_fixture(tmp_path, "backfill")
    called = {"db": 0}
    monkeypatch.setattr(backfill_merge, "restore_db",
                        lambda ruta, sql: called.__setitem__("db", called["db"] + 1))
    # El manifest dice local 2; pedimos local 1 -> no debe tocar nada.
    assert backfill_merge._rollback(ruta, str(backup_dir), "1") == 1
    assert called["db"] == 0
    assert set(FaceStore(store_path).persons()) == {"A", "B"}
