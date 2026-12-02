"""Tests de la purga acotada del backlog (sin BD real)."""
from __future__ import annotations

import os

from motor.purge_backlog import apply, scan


def _mk(root, rel, data=b"x"):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)
    return p


def _arbol(root):
    _mk(root, "motor/videos/1/17/a.mp4", b"v" * 100)
    _mk(root, "aux/a.mp4.txt", b"m")
    _mk(root, "motor/caras/sinclasificar/1/17/x.jpg")
    _mk(root, "motor/revision/1/17/y.jpg")
    _mk(root, "motor/revision_cuerpos/1/17/z.jpg")
    _mk(root, "motor/revision_index/1.json", b"{}")
    _mk(root, "motor/stream_spool/pending/1/e/j.jpg")
    # conservado
    _mk(root, "motor/caras/1/17/keep/keep.jpg")
    _mk(root, "motor/bbdd_reconocimiento/1/face_enc_v2/data.bin")


def test_scan_counts_and_manifest(tmp_path):
    root = str(tmp_path)
    _arbol(root)
    res = scan(root, "1", db_ids=lambda l: [7, 8])
    cats = res["categorias"]
    assert cats["videos"]["count"] == 1
    assert cats["aux_markers"]["count"] == 1
    assert cats["sinclasificar"]["count"] == 1
    assert cats["revision"]["count"] == 1
    assert cats["revision_cuerpos"]["count"] == 1
    assert cats["revision_index"]["count"] == 1
    assert cats["stream_spool"]["count"] == 1
    assert res["payload"]["db_videos"] == [7, 8]
    assert res["conserva"]["caras_album"] is True
    assert res["conserva"]["face_enc_v2"] is True


def test_manifest_is_stable_and_changes_with_state(tmp_path):
    root = str(tmp_path)
    _arbol(root)
    a = scan(root, "1", db_ids=lambda l: [])["manifest_id"]
    b = scan(root, "1", db_ids=lambda l: [])["manifest_id"]
    assert a == b
    _mk(root, "motor/videos/1/17/new.mp4")
    c = scan(root, "1", db_ids=lambda l: [])["manifest_id"]
    assert c != a


def test_apply_wrong_confirm_does_nothing(tmp_path):
    root = str(tmp_path)
    _arbol(root)
    res = apply(root, "1", "WRONG", db_ids=lambda l: [], db_delete=lambda r, ids: len(ids),
                writers_running=lambda: False)
    assert res["ok"] is False
    assert os.path.isfile(os.path.join(root, "motor/videos/1/17/a.mp4"))


def test_apply_deletes_only_backlog(tmp_path):
    root = str(tmp_path)
    _arbol(root)
    mid = scan(root, "1", db_ids=lambda l: [7])["manifest_id"]
    called = {}

    def deleter(r, ids):
        called["ids"] = ids
        return len(ids)

    res = apply(root, "1", mid, db_ids=lambda l: [7], db_delete=deleter,
                writers_running=lambda: False)
    assert res["ok"] is True
    assert called["ids"] == [7]
    assert res["borrado"]["videos_bd"] == 1
    assert not os.path.exists(os.path.join(root, "motor/videos/1/17/a.mp4"))
    assert not os.path.exists(os.path.join(root, "aux/a.mp4.txt"))
    assert not os.path.isdir(os.path.join(root, "motor/revision/1"))
    assert not os.path.exists(os.path.join(root, "motor/revision_index/1.json"))
    # conservado
    assert os.path.exists(os.path.join(root, "motor/caras/1/17/keep/keep.jpg"))
    assert os.path.exists(os.path.join(root, "motor/bbdd_reconocimiento/1/face_enc_v2/data.bin"))


def test_apply_refuses_with_writers(tmp_path):
    root = str(tmp_path)
    _arbol(root)
    mid = scan(root, "1", db_ids=lambda l: [])["manifest_id"]
    res = apply(root, "1", mid, db_ids=lambda l: [], db_delete=lambda r, i: 0,
                writers_running=lambda: True)
    assert res["ok"] is False
    assert os.path.isfile(os.path.join(root, "motor/videos/1/17/a.mp4"))


def test_apply_refuses_if_state_changed(tmp_path):
    root = str(tmp_path)
    _arbol(root)
    mid = scan(root, "1", db_ids=lambda l: [])["manifest_id"]
    _mk(root, "motor/videos/1/17/b.mp4")
    res = apply(root, "1", mid, db_ids=lambda l: [], db_delete=lambda r, i: 0,
                writers_running=lambda: False)
    assert res["ok"] is False
