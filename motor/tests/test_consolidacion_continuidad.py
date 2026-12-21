"""Fusión por continuidad de pista y segundo persistente (spec 36).

Cubre los dos patrones medidos en producción:
- corte de pista (3↔5, Δt 9,9 s, misma posición) -> se fusiona;
- dos personas a la vez en sitios distintos -> NUNCA se fusionan;
- parecido persistente (runner-up) con guarda anti-encadenamiento;
- una provisional de 1 pose no se confirma antes de `pending_tentative_s`
  y un intento no cuenta si no hay evidencia nueva.
"""
from __future__ import annotations

import json
import time

import numpy as np
import pytest

import motor.consolidar_nacidos as cons
from motor.consolidar_nacidos import (
    _read_queue,
    _write_queue,
    run_once,
    sweep_groups,
)
from motor.core.config import Config
from motor.core.store import FaceStore

DIM = 64


def _basis(i: int) -> np.ndarray:
    v = np.zeros(DIM, dtype=np.float32)
    v[i] = 1.0
    return v


def _mix(a: np.ndarray, b: np.ndarray, cos: float) -> np.ndarray:
    v = cos * a + float(np.sqrt(max(0.0, 1.0 - cos * cos))) * b
    return (v / np.linalg.norm(v)).astype(np.float32)


def _cfg(**kw):
    cfg = Config()
    # La vía de continuidad se prueba aislada del grupo de centroides.
    cfg.identity_dup_group_cos = 0.50
    cfg.consolidate_runnerup = False
    cfg.purity_quarantine_veto = False
    cfg.merge_side_moving = False
    cfg.merge_impure_dst_guard = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _store(tmp_path, groups: dict[str, list[np.ndarray]]) -> FaceStore:
    store = FaceStore(str(tmp_path / "face_enc_v2"), max_per_person=200)
    for cod, encs in groups.items():
        store.add(cod, encs, [80.0] * len(encs), ["frontal"] * len(encs))
    return store


def _write_ledger(tmp_path, rows, local="1"):
    path = tmp_path / "motor" / "stream_published" / f"{local}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _write_evidence(tmp_path, cod, n, local="1"):
    path = tmp_path / "motor" / "identity_evidence" / f"{local}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"ts": float(i), "camera_id": "19", "pose": "f", "emb": ""}
            for i in range(n)]
    path.write_text(json.dumps({"schema": 1, "local_id": 1,
                                "persons": {cod: rows}}), encoding="utf-8")


def _write_evidence_emb(tmp_path, cod, vectors, local="1"):
    import base64
    path = tmp_path / "motor" / "identity_evidence" / f"{local}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"ts": float(i), "camera_id": "19", "pose": "f",
             "emb": base64.b64encode(
                 np.asarray(v, dtype=np.float16).tobytes()).decode("ascii")}
            for i, v in enumerate(vectors)]
    path.write_text(json.dumps({"schema": 1, "local_id": 1,
                                "persons": {cod: rows}}), encoding="utf-8")


def test_consolida_ficha_sin_galeria_usando_evidencia(tmp_path):
    """Una provisional SIN `face_enc_v2` debe poder fusionarse por su evidencia.

    Es el caso José 7/8: al nacer daba 0,31 (bajo el umbral) y, con la galería
    actual, su embedding de evidencia da 0,52-0,54. Antes era invisible.
    """
    store = _store(tmp_path, {"BASE": [_basis(0)]})
    _write_evidence_emb(tmp_path, "NUEVA",
                        [_mix(_basis(0), _basis(1), 0.60)])
    cfg = _cfg(consolidate_min_cos=0.35, consolidate_min_margin=0.05,
               consolidation_use_evidence=True)
    cand = cons.choose_merge_candidate(store, cfg, "NUEVA", ruta=str(tmp_path),
                                       local_id="1")
    assert cand == "BASE"


def test_sin_flag_de_evidencia_la_ficha_sin_galeria_no_se_compara(tmp_path):
    store = _store(tmp_path, {"BASE": [_basis(0)]})
    _write_evidence_emb(tmp_path, "NUEVA",
                        [_mix(_basis(0), _basis(1), 0.60)])
    cfg = _cfg(consolidate_min_cos=0.35, consolidate_min_margin=0.05,
               consolidation_use_evidence=False)
    assert cons.choose_merge_candidate(store, cfg, "NUEVA",
                                       ruta=str(tmp_path),
                                       local_id="1") is None


def _pass(person, ts, bbox, *, second_person=None, second=0.0,
          camera="19", side=60.0):
    return {"ts": ts, "camera_id": camera, "person": person, "bbox": bbox,
            "face_side": side, "score": 0.5, "second": second,
            "second_person": second_person}


def _journals(tmp_path):
    base = tmp_path / "motor" / "backups"
    out = []
    if base.is_dir():
        for p in base.glob("*/journal.jsonl"):
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    out.append(json.loads(line))
    return out


@pytest.fixture(autouse=True)
def _sin_bd(monkeypatch):
    # La fusión toca MySQL (`_merge_bd`); en test se aísla (nunca hay BD).
    monkeypatch.setattr(cons, "_merge_bd", lambda *a, **k: None)


# -- fusión por corte de pista ----------------------------------------------

def test_sweep_fusiona_corte_de_pista_con_snapshot_y_journal(tmp_path):
    store = _store(tmp_path, {"3": [_basis(0)], "5": [_mix(_basis(0), _basis(1), 0.33)]})
    _write_ledger(tmp_path, [
        _pass("3", 1000.0, [100, 100, 160, 160], second_person="5", second=0.33),
        _pass("5", 1009.9, [101, 101, 161, 161], second_person="3", second=0.33),
    ])
    cfg = _cfg(consolidate_continuity=True, consolidation_groups=True)

    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 1
    assert store.person("5") is None           # se fusionó en el canónico
    assert store.person("3") is not None
    journals = _journals(tmp_path)
    assert any(j.get("op") == "merge_continuity"
               and j.get("src") == "5" and j.get("dst") == "3" for j in journals)
    snapshots = list((tmp_path / "motor" / "backups").glob("*/face_enc_v2.bak"))
    assert snapshots                        # snapshot reversible antes del merge


def test_sweep_no_fusiona_si_el_coseno_de_galeria_es_bajo(tmp_path):
    """Manda el coseno de CENTROIDES (galería), no el `second` del ledger.

    El ledger histórico no trae `second_person`; con un coseno de galería bajo
    (impostor) el enlace de posición no fusiona aunque el `second` del pase sea
    alto: la evidencia física sola NUNCA fusiona.
    """
    store = _store(tmp_path, {"3": [_basis(0)], "5": [_mix(_basis(0), _basis(1), 0.10)]})
    _write_ledger(tmp_path, [
        _pass("3", 1000.0, [100, 100, 160, 160], second_person="5", second=0.33),
        _pass("5", 1009.9, [101, 101, 161, 161], second_person="3", second=0.33),
    ])
    cfg = _cfg(consolidate_continuity=True, consolidation_groups=True)
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 0
    assert store.person("3") is not None and store.person("5") is not None


def test_sweep_no_fusiona_dos_personas_en_sitios_distintos(tmp_path):
    """Aunque el coseno sea alto, el bloqueo por posición distinta manda."""
    store = _store(tmp_path, {"1": [_basis(0)], "2": [_mix(_basis(0), _basis(1), 0.40)]})
    _write_ledger(tmp_path, [
        _pass("1", 1000.0, [100, 100, 160, 160], second_person="2", second=0.40),
        _pass("2", 1002.0, [400, 300, 460, 360], second_person="1", second=0.40),
    ])
    cfg = _cfg(consolidate_continuity=True, consolidation_groups=True)
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 0
    assert store.person("1") is not None and store.person("2") is not None


def test_un_par_con_continuidad_nunca_se_bloquea(tmp_path):
    """Si OTRO par de los mismos cuerpos está lejos, la continuidad gana."""
    store = _store(tmp_path, {"3": [_basis(0)], "5": [_mix(_basis(0), _basis(1), 0.33)]})
    _write_ledger(tmp_path, [
        _pass("3", 1000.0, [100, 100, 160, 160], second_person="5", second=0.33),
        _pass("5", 1009.9, [101, 101, 161, 161], second_person="3", second=0.33),
        # Pases "lejos" de las mismas personas: sin la resta de continuidad
        # bloquearían el par y no se fusionaría.
        _pass("3", 1010.0, [400, 300, 460, 360], second_person="5", second=0.33),
        _pass("5", 1012.0, [100, 100, 160, 160], second_person="3", second=0.33),
    ])
    cfg = _cfg(consolidate_continuity=True, consolidation_groups=True)
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 1
    assert store.person("5") is None


# -- fusión por segundo persistente (runner-up) -----------------------------

def test_runnerup_fusiona_con_3_pases_al_mismo_segundo(tmp_path):
    store = _store(tmp_path, {"A": [_basis(0)], "B": [_basis(1)]})
    _write_ledger(tmp_path, [
        _pass("A", 1000.0 + i, [100, 100, 160, 160],
              second_person="B", second=0.25) for i in range(3)
    ])
    cfg = _cfg(consolidation_groups=False, consolidate_continuity=False,
               consolidate_runnerup=True, dup_runnerup_min_obs=3,
               dup_runnerup_min_cos=0.17)
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 1
    assert store.person("B") is None and store.person("A") is not None
    assert any(j.get("op") == "merge_runnerup" for j in _journals(tmp_path))


def test_runnerup_no_fusiona_si_los_pases_apuntan_a_personas_distintas(tmp_path):
    store = _store(tmp_path, {"A": [_basis(0)], "B": [_basis(1)], "C": [_basis(2)]})
    _write_ledger(tmp_path, [
        _pass("A", 1000.0, [100, 100, 160, 160], second_person="B", second=0.25),
        _pass("A", 1001.0, [100, 100, 160, 160], second_person="C", second=0.25),
        _pass("A", 1002.0, [100, 100, 160, 160], second_person="B", second=0.25),
    ])
    cfg = _cfg(consolidation_groups=False, consolidate_continuity=False,
               consolidate_runnerup=True, dup_runnerup_min_obs=3,
               dup_runnerup_min_cos=0.17)
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 0
    assert all(store.person(c) is not None for c in ("A", "B", "C"))


def test_runnerup_no_encadena_a_b_c(tmp_path):
    """A->B persistente y B->C persistente: no se funde A con B (puente)."""
    store = _store(tmp_path, {"A": [_basis(0)], "B": [_basis(1)], "C": [_basis(2)]})
    rows = []
    for i in range(3):
        rows.append(_pass("A", 1000.0 + i, [100, 100, 160, 160],
                          second_person="B", second=0.25))
        rows.append(_pass("B", 2000.0 + i, [300, 300, 360, 360],
                          second_person="C", second=0.25))
    _write_ledger(tmp_path, rows)
    cfg = _cfg(consolidation_groups=False, consolidate_continuity=False,
               consolidate_runnerup=True, dup_runnerup_min_obs=3,
               dup_runnerup_min_cos=0.17)
    sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert store.person("A") is not None       # A no se arrastró por el puente B


# -- run_once: mínimo de poses e intentos con evidencia nueva ---------------

def _provisional_store(tmp_path):
    store = _store(tmp_path, {"NUEVA": [_basis(0)], "OTRA": [_basis(1)]})
    return store


def _queue(tmp_path, ts):
    _write_queue(str(tmp_path), "1", [
        {"cod": "NUEVA", "ts": ts, "attempts": 0, "pose": "frontal"}])
    return _read_queue(str(tmp_path), "1")


def test_provisional_de_una_pose_no_se_confirma_antes_de_tentative(tmp_path):
    store = _provisional_store(tmp_path)
    _queue(tmp_path, time.time() - 100.0)
    cfg = _cfg(pending_min_poses=3, pending_max_wait_s=0.0,
               pending_max_attempts=0, pending_hard_deadline_s=3600.0,
               pending_tentative_s=1800.0)

    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
             confirm_after_s=1.0)
    entries = _read_queue(str(tmp_path), "1")
    assert len(entries) == 1 and not entries[0].get("confirmed")
    assert entries[0]["attempts"] == 1


def test_intento_no_cuenta_sin_evidencia_nueva(tmp_path):
    store = _provisional_store(tmp_path)
    _queue(tmp_path, time.time() - 100.0)
    cfg = _cfg(pending_min_poses=3, pending_max_wait_s=0.0,
               pending_max_attempts=9, pending_hard_deadline_s=3600.0,
               pending_tentative_s=1800.0)

    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
             confirm_after_s=None)
    first = _read_queue(str(tmp_path), "1")[0]["attempts"]
    # Segunda pasada con la MISMA galería y el MISMO ledger (vacío): no cuenta.
    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
             confirm_after_s=None)
    second = _read_queue(str(tmp_path), "1")[0]["attempts"]
    assert first == 1 and second == 1


def test_provisional_de_una_foto_no_se_confirma_solo_por_tiempo(tmp_path):
    """Una ficha de UNA observación no se vuelve definitiva por el reloj.

    Es el patrón que dejaba como `confirmada` perfiles duplicados de una foto:
    la consolidación ya no podía fusionarlos porque habían dejado la cola.
    """
    store = _provisional_store(tmp_path)
    _queue(tmp_path, time.time() - 100.0)
    cfg = _cfg(pending_min_poses=3, pending_max_wait_s=0.0,
               pending_max_attempts=9, pending_hard_deadline_s=7200.0,
               pending_tentative_s=1800.0, pending_confirm_min_obs=2)
    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
             confirm_after_s=None)
    entries = _read_queue(str(tmp_path), "1")
    entries[0]["ts"] = time.time() - 2000.0
    _write_queue(str(tmp_path), "1", entries)
    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
             confirm_after_s=1.0)
    # Sigue en la cola: sin segunda observación en el ledger no hay certeza.
    assert len(_read_queue(str(tmp_path), "1")) == 1


def test_provisional_con_evidencia_suficiente_se_confirma(tmp_path):
    store = _provisional_store(tmp_path)
    _queue(tmp_path, time.time() - 100.0)
    _write_evidence(tmp_path, "NUEVA", 2)
    cfg = _cfg(pending_min_poses=3, pending_max_wait_s=0.0,
               pending_max_attempts=9, pending_hard_deadline_s=7200.0,
               pending_tentative_s=1800.0, pending_confirm_min_obs=2)
    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
             confirm_after_s=1.0)
    assert _read_queue(str(tmp_path), "1") == []
