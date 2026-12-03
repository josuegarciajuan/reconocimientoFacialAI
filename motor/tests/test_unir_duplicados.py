"""Tests de motor/unir_duplicados.py (sin BD ni fotos reales)."""
from __future__ import annotations

import os

import numpy as np

from motor.core.store import FaceStore
from motor.unir_duplicados import main

DIM = 512


def _unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return (v / n).astype(np.float32)


def _pair(cos: float, seed: int = 1234) -> tuple[np.ndarray, np.ndarray]:
    """Dos vectores unitarios con coseno exacto `cos`."""
    rng = np.random.default_rng(seed)
    a = _unit(rng.standard_normal(DIM))
    o = rng.standard_normal(DIM)
    o = o - float(np.dot(o, a)) * a
    o = _unit(o)
    b = _unit(cos * a + np.sqrt(max(0.0, 1.0 - cos * cos)) * o)
    return a, b


def _store(tmp_path) -> tuple[FaceStore, str]:
    path = str(tmp_path / "motor/bbdd_reconocimiento/1/face_enc_v2")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return FaceStore(path, max_per_person=500), path


def _photos_dir(tmp_path) -> str:
    d = tmp_path / "admin/caras_procesadas"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def _touch_photo(tmp_path, foto_id: str, ts: float) -> None:
    p = os.path.join(_photos_dir(tmp_path), f"{foto_id}.jpg")
    with open(p, "wb") as fh:
        fh.write(b"x")
    os.utime(p, (ts, ts))


def _run(tmp_path, *extra: str) -> int:
    return main(["--ruta", str(tmp_path), "--local", "1", *extra])


def _total(store: FaceStore) -> int:
    return sum(store.count(c) for c in store.persons())


# 1 -----------------------------------------------------------------------
def test_dos_identicas_cos_09_se_fusionan_y_conservan_encodings(tmp_path):
    store, path = _store(tmp_path)
    a, b = _pair(0.90)
    store.add("A", [a], [80.0], ["f"], sources=["cam2_a"])
    store.add("B", [b], [70.0], ["f"], sources=["cam3_b"])

    assert _run(tmp_path, "--apply", "--cos", "0.55", "--margin", "0.03") == 0

    s2 = FaceStore(path)
    assert len(s2.persons()) == 1
    assert _total(s2) == 2  # ni un encoding perdido


# 2 -----------------------------------------------------------------------
def test_cos_05_no_se_propone_con_umbral_055(tmp_path):
    store, path = _store(tmp_path)
    a, b = _pair(0.50)
    store.add("A", [a], [80.0], ["f"])
    store.add("B", [b], [80.0], ["f"])

    assert _run(tmp_path, "--apply", "--cos", "0.55") == 0

    s2 = FaceStore(path)
    assert set(s2.persons()) == {"A", "B"}


# 3 -----------------------------------------------------------------------
def test_coocurrencia_misma_camara_no_se_propone(tmp_path):
    store, path = _store(tmp_path)
    a, b = _pair(0.90)
    store.add("A", [a], [80.0], ["f"], sources=["cam1_aaa"])
    store.add("B", [b], [80.0], ["f"], sources=["cam1_bbb"])
    _touch_photo(tmp_path, "cam1_aaa", 1_700_000_000.0)
    _touch_photo(tmp_path, "cam1_bbb", 1_700_000_002.0)  # dentro de la ventana

    assert _run(tmp_path, "--apply", "--cos", "0.55", "--cooccur-window", "6.0") == 0

    s2 = FaceStore(path)
    assert set(s2.persons()) == {"A", "B"}
    assert _total(s2) == 2


# 4 -----------------------------------------------------------------------
def test_prune_colapsa_duplicados_y_respeta_max_enc(tmp_path):
    store, path = _store(tmp_path)
    rng = np.random.default_rng(7)
    v = _unit(rng.standard_normal(DIM))
    u1 = _unit(rng.standard_normal(DIM))
    u2 = _unit(rng.standard_normal(DIM))
    # 4 copias idénticas de `v` (la mejor calidad) + 2 vectores distintos.
    # n=6 evita el prune de outliers interno de FaceStore (solo actúa con n>=8).
    encs = [v.copy() for _ in range(4)] + [u1, u2]
    quals = [10.0, 20.0, 30.0, 60.0, 5.0, 6.0]
    store.add("A", encs, quals, ["f"] * len(encs))

    assert _run(tmp_path, "--apply", "--prune-encodings", "--max-enc", "3") == 0

    s2 = FaceStore(path)
    assert s2.count("A") == 3
    kept = s2.person_encodings("A")
    # como mucho una copia del vector duplicado
    sims = np.asarray(kept) @ v
    assert int(np.sum(sims > 0.999)) == 1


# 5 -----------------------------------------------------------------------
def test_dry_run_no_modifica_la_galeria(tmp_path):
    store, path = _store(tmp_path)
    a, b = _pair(0.95)
    store.add("A", [a], [80.0], ["f"])
    store.add("B", [b], [80.0], ["f"])

    assert _run(tmp_path) == 0  # sin --apply

    s2 = FaceStore(path)
    assert set(s2.persons()) == {"A", "B"}
    assert _total(s2) == 2
    assert not os.path.exists(str(tmp_path / "motor/backups"))


# 6 -----------------------------------------------------------------------
def test_guard_real_bloquea_lo_que_el_heurístico_no_ve(tmp_path, monkeypatch, capsys):
    """cooccurring_pairs (decisions.jsonl) manda: bloquea sin fotos en disco."""
    import motor.unir_duplicados as ud

    store, path = _store(tmp_path)
    a, b = _pair(0.90)
    # Sin ficheros de foto: el heurístico mtime no puede evaluar nada.
    store.add("A", [a], [80.0], ["f"], sources=["foto_a"])
    store.add("B", [b], [80.0], ["f"], sources=["foto_b"])

    monkeypatch.setattr(ud, "_cooccurring_pairs",
                        lambda ruta, local, w: {frozenset(("A", "B"))})
    monkeypatch.setattr(ud, "collect_db_counts", lambda *a, **k: {})

    assert _run(tmp_path, "--cos", "0.55") == 0

    out = capsys.readouterr().out
    assert "guard real (decisions.jsonl): 1" in out
    assert "heurístico mtime: 0" in out
    s2 = FaceStore(path)
    assert set(s2.persons()) == {"A", "B"}


# 7 -----------------------------------------------------------------------
def test_sin_apply_bd_no_llama_a_merge_bd(tmp_path, monkeypatch, capsys):
    import motor.consolidar_nacidos as cn
    import motor.unir_duplicados as ud

    store, path = _store(tmp_path)
    a, b = _pair(0.90)
    store.add("A", [a], [80.0], ["f"])
    store.add("B", [b], [80.0], ["f"])

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(cn, "_merge_bd",
                        lambda ruta, src, dst: calls.append((src, dst)))
    monkeypatch.setattr(ud, "collect_db_counts", lambda *a, **k: {})

    assert _run(tmp_path, "--apply", "--cos", "0.55") == 0

    assert calls == []  # la BD no se toca sin --apply-bd
    out = capsys.readouterr().out
    assert "--apply-bd OMITIDO" in out
    assert len(FaceStore(path).persons()) == 1  # la galería sí se fusionó


# 8 -----------------------------------------------------------------------
def test_apply_bd_llama_al_helper_de_reconciliacion(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    import motor.unir_duplicados as ud

    store, path = _store(tmp_path)
    a, b = _pair(0.90)
    store.add("A", [a], [80.0], ["f"])
    store.add("B", [b], [80.0], ["f"])

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(cn, "_merge_bd",
                        lambda ruta, src, dst: calls.append((src, dst)))
    monkeypatch.setattr(ud, "collect_db_counts", lambda *a, **k: {})

    assert _run(tmp_path, "--apply", "--apply-bd", "--cos", "0.55") == 0

    s2 = FaceStore(path)
    assert len(s2.persons()) == 1
    assert len(calls) == 1
    assert calls[0][1] == s2.persons()[0]  # dst = persona que sobrevive


