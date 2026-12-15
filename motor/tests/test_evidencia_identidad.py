"""Ledger de evidencia de pases (spec 36).

Cubre la API mínima: codificación compacta, cap que respeta el nacimiento,
atomicidad del JSON con dos escritores y degradación sin excepciones.
"""
from __future__ import annotations

import json
import threading

import numpy as np

from motor.core.identity_evidence import (
    EvidenceStore,
    decode_emb,
    encode_emb,
)


def _vec(seed: int = 0, dim: int = 32) -> np.ndarray:
    v = np.random.default_rng(seed).standard_normal(dim).astype(np.float32)
    return v / np.linalg.norm(v)


def _add(store, person, i, *, kind="pass"):
    return store.add(
        person, ts=1000.0 + i, camera_id="cam1", event_id=f"e{i}",
        bbox=[100, 100, 160, 160], side=60.0, pose="frontal", yaw=5.0,
        pitch=2.0, score=0.5, second=0.2, second_person="X",
        embedding=_vec(seed=i), kind=kind)


# -- codificación ------------------------------------------------------------

def test_encode_decode_roundtrip_normaliza_float32():
    v = _vec(seed=7)
    text = encode_emb(v)
    assert isinstance(text, str) and text
    out = decode_emb(text)
    assert out.dtype == np.float32
    assert abs(float(np.linalg.norm(out)) - 1.0) < 1e-5
    assert float(out @ v) > 0.999       # float16 pierde < 1e-3


def test_decode_tolera_vacio_y_corrupto():
    assert decode_emb("").size == 0
    assert decode_emb("no-es-base64").size == 0
    assert decode_emb(None, dim=8).shape == (8,)


def test_encode_tolera_none_y_cero():
    assert encode_emb(None) == ""
    assert encode_emb(np.zeros(8, dtype=np.float32)) == ""


# -- API ---------------------------------------------------------------------

def test_add_entries_persons_stats(tmp_path):
    store = EvidenceStore(str(tmp_path), 1)
    assert _add(store, "P1", 0)
    assert _add(store, "P1", 1)
    assert _add(store, "P2", 2)
    entries = store.entries("P1")
    assert len(entries) == 2
    assert entries[0]["embedding"].dtype == np.float32
    assert entries[0]["camera_id"] == "cam1"
    assert set(store.persons()) == {"P1", "P2"}
    store.flush()
    assert store.stats()["passes"] == 3
    with open(store.path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["schema"] == 1 and set(data["persons"]) == {"P1", "P2"}


def test_cap_conserva_el_pase_de_nacimiento(tmp_path):
    store = EvidenceStore(str(tmp_path), 1, cap=5)
    _add(store, "P1", 0, kind="birth")
    for i in range(1, 16):
        _add(store, "P1", i)
    entries = store.entries("P1")
    kinds = [e["kind"] for e in entries]
    assert "birth" in kinds
    # 5 pases recientes + el nacimiento (puede quedar en 5+1).
    assert len(entries) <= 6
    events = {e["event_id"] for e in entries}
    assert "e15" in events and "e11" in events
    assert "e1" not in events


def test_add_nunca_lanza_con_datos_basura(tmp_path):
    store = EvidenceStore(str(tmp_path), 1)
    assert store.add("", ts=None, camera_id=None) is False
    assert store.add("P1", ts="x", camera_id=3, bbox="malo",
                     embedding="no-vector") is True
    assert store.entries("P1")[0]["bbox"] == []


def test_dos_procesos_no_corrompen_el_json(tmp_path):
    """Dos instancias con el MISMO fichero y escrituras concurrentes."""
    a = EvidenceStore(str(tmp_path), 1)
    b = EvidenceStore(str(tmp_path), 1)

    def work(store, tag):
        for i in range(20):
            _add(store, tag, i)
            if i % 5 == 0:
                store.flush()

    threads = [threading.Thread(target=work, args=(a, "A")),
               threading.Thread(target=work, args=(b, "B"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    a.flush()
    b.flush()
    with open(a.path, encoding="utf-8") as fh:
        data = json.load(fh)          # JSON válido, nunca a medias
    assert data["schema"] == 1 and isinstance(data["persons"], dict)
    # La mezcla multi-proceso no pierde a ninguno de los dos escritores.
    assert {"A", "B"}.issubset(set(data["persons"]))


def test_fichero_corrupto_se_ignora(tmp_path):
    path = tmp_path / "motor" / "identity_evidence" / "1.json"
    path.parent.mkdir(parents=True)
    path.write_text("{esto no es json", encoding="utf-8")
    store = EvidenceStore(str(tmp_path), 1)
    assert store.entries("P1") == []
    assert _add(store, "P1", 0)
    store.flush()
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh)["schema"] == 1


def test_flush_no_resucita_personas_eliminadas_por_otro_proceso(tmp_path):
    """Regresión 2026-12-15: rf-stream con memoria vieja reinyectaba en el
    ledger personas movidas por una unión manual (`_merge_evidence` las quita).

    Un flush con solo altas pendientes debe respetar lo que hay en disco.
    """
    a = EvidenceStore(str(tmp_path), 1)
    _add(a, "P1", 0)
    a.flush()
    b = EvidenceStore(str(tmp_path), 1)          # carga P1 en memoria
    assert "P1" in b.persons()
    # Otro proceso (unión manual) quita P1 del disco
    path = tmp_path / "motor" / "identity_evidence" / "1.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["persons"].pop("P1", None)
    path.write_text(json.dumps(data), encoding="utf-8")
    # b añade un pase de P2 y vuelca: P1 NO debe volver
    _add(b, "P2", 1)
    b.flush()
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert "P1" not in disk["persons"]
    assert "P2" in disk["persons"]
    assert "P1" not in b.persons()


def test_flush_sin_altas_recarga_memoria_desde_disco(tmp_path):
    a = EvidenceStore(str(tmp_path), 1)
    _add(a, "P1", 0)
    a.flush()
    b = EvidenceStore(str(tmp_path), 1)
    assert set(b.persons()) == {"P1"}
    # Otro proceso mueve P1 -> P9
    path = tmp_path / "motor" / "identity_evidence" / "1.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["persons"]["P9"] = data["persons"].pop("P1")
    path.write_text(json.dumps(data), encoding="utf-8")
    b.flush()                                     # sin altas: solo refresca memoria
    assert set(b.persons()) == {"P9"}
    assert b.entries("P1") == []


def test_multiples_hilos_mismo_store(tmp_path):
    store = EvidenceStore(str(tmp_path), 1, cap=1000)

    def work(tag):
        for i in range(25):
            _add(store, tag, i)

    threads = [threading.Thread(target=work, args=(f"P{t}",)) for t in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert store.stats()["passes"] == 150
    assert len(store.persons()) == 6
