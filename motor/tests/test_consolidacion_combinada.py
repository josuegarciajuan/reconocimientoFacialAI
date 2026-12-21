"""Tests de la fusión por EVIDENCIA COMBINADA y del guardián anti-fantasmas.

Tarea 3 (2026-12-10):
- dos fichas con silueta alta y coseno en banda débil se fusionan;
- una sola señal NO basta;
- un par bloqueado por coocurrencia no se fusiona ni con 3 señales;
- personas distintas con coseno 0,25 pero sin torso/silueta coherente no se unen;
- un código fantasma (bucle wDFw...) no se re-fusiona ni crea destinos vacíos.
"""
from __future__ import annotations

import base64
import json

import numpy as np
import pytest

import motor.consolidar_nacidos as cons
from motor.consolidar_nacidos import (
    _merge_pair,
    _read_queue,
    _write_queue,
    run_once,
    sweep_groups,
)
from motor.core.config import Config
from motor.core.store import FaceStore

DIM = 64


# ---------------------------------------------------------------------------
# utilidades
# ---------------------------------------------------------------------------

def _basis(i: int, dim: int = DIM) -> np.ndarray:
    v = np.zeros(dim, dtype=np.float32)
    v[i] = 1.0
    return v


def _face(cos: float) -> tuple[np.ndarray, np.ndarray]:
    """Par de embeddings con coseno de centroide exactamente `cos`."""
    a = _basis(0)
    b = cos * a + float(np.sqrt(max(0.0, 1.0 - cos * cos))) * _basis(1)
    return a / np.linalg.norm(a), b / np.linalg.norm(b)


def _sil(amount: float = 0.08) -> np.ndarray:
    """Silueta de 12 dims; `silhouette_sim(v, w) = 1 - amount`."""
    v = np.zeros(12, dtype=np.float32)
    v[0] = 1.0
    w = np.zeros(12, dtype=np.float32)
    w[0] = 1.0 - amount
    w[1] = amount
    return v, w


def _uniform_torso() -> np.ndarray:
    """Descriptor 144-d con histograma uniforme (auto-intersección ~1,0)."""
    d = np.zeros(144, dtype=np.float32)
    d[:96] = 1.0 / 96.0
    return d


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.identity_dup_group_cos = 0.50     # el grupo biométrico no interviene
    cfg.consolidate_runnerup = False      # runner-up no es señal por defecto
    cfg.combined_evidence = True
    cfg.purity_quarantine_veto = False
    cfg.merge_side_moving = False
    cfg.merge_impure_dst_guard = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _store(tmp_path, specs: dict) -> FaceStore:
    """specs[cod] = {"enc": [...], "sil": [...]|None, "app": ndarray|None}."""
    store = FaceStore(str(tmp_path / "face_enc_v2"), max_per_person=200)
    for cod, spec in specs.items():
        encs = spec.get("enc") or []
        if encs:
            sil = spec.get("sil")
            if sil is None:
                sil = [None] * len(encs)
            store.add(cod, encs, [80.0] * len(encs),
                      ["frontal"] * len(encs), sils=sil)
        if spec.get("app") is not None:
            store.add_appearance(cod, spec["app"], ts=7.0e9)  # fresco
    return store


def _write_ledger(tmp_path, rows, local="1"):
    path = tmp_path / "motor" / "stream_published" / f"{local}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _write_evidence(tmp_path, persons: dict, local="1"):
    path = tmp_path / "motor" / "identity_evidence" / f"{local}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "local_id": 1,
                                "persons": persons}), encoding="utf-8")


def _evidence_row(ts: float, emb: np.ndarray | None = None) -> dict:
    row = {"ts": ts, "camera_id": "19", "pose": "f"}
    if emb is not None:
        row["emb"] = base64.b64encode(
            np.asarray(emb, dtype=np.float16).tobytes()).decode("ascii")
    return row


def _pass(person, ts, bbox, *, camera="19", event=None, frame=None):
    return {"ts": ts, "camera_id": camera, "person": person, "bbox": bbox,
            "face_side": 60.0, "score": 0.5, "second": 0.0,
            "second_person": None, "event_id": event, "frame_idx": frame}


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
    monkeypatch.setattr(cons, "_merge_bd", lambda *a, **k: "ok")
    monkeypatch.setattr(cons, "_person_estados", lambda ruta: {})


# ---------------------------------------------------------------------------
# regla combinada
# ---------------------------------------------------------------------------

def test_silueta_y_cara_baja_ya_no_fusionan(tmp_path):
    """F1 (2026-12-10): la silueta no cuenta como señal independiente y la
    cara debe llegar al ancla `combined_face_min` (0,30). 0,22 no fusiona."""
    a, b = _face(0.22)
    va, vb = _sil(0.08)                    # sim = 0,92
    store = _store(tmp_path, {
        "A": {"enc": [a], "sil": [va]},
        "B": {"enc": [b], "sil": [vb]},
    })
    cfg = _cfg(combined_use_sil=True)
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert ops == 0
    assert store.person("A") is not None and store.person("B") is not None


def test_una_sola_senal_no_fusiona(tmp_path):
    """Solo coseno 0,22 (sin silueta ni torso): 1 señal -> NO se fusiona."""
    a, b = _face(0.22)
    store = _store(tmp_path, {"A": {"enc": [a]}, "B": {"enc": [b]}})
    cfg = _cfg()
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 0
    assert store.person("A") is not None and store.person("B") is not None


def test_par_bloqueado_por_coocurrencia_no_fusiona(tmp_path):
    """3 señales, pero los dos pases salen en el MISMO fotograma en sitios
    distintos: son dos cuerpos -> nunca se fusionan."""
    a, b = _face(0.35)
    va, vb = _sil(0.05)                    # sim = 0,95
    torso = _uniform_torso()
    store = _store(tmp_path, {
        "A": {"enc": [a], "sil": [va], "app": torso},
        "B": {"enc": [b], "sil": [vb], "app": torso},
    })
    _write_ledger(tmp_path, [
        _pass("A", 1000.0, [50, 50, 110, 110], event="ev1", frame=7),
        _pass("B", 1000.0, [600, 50, 660, 110], event="ev1", frame=7),
    ])
    cfg = _cfg()
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 0
    assert store.person("A") is not None and store.person("B") is not None


def test_personas_distintas_coseno_025_no_fusionan(tmp_path):
    """Personas distintas del mismo lote llegan a 0,25; sin silueta/torso
    coherentes no hay 2ª señal y no se fusionan."""
    a, b = _face(0.25)
    store = _store(tmp_path, {"A": {"enc": [a]}, "B": {"enc": [b]}})
    cfg = _cfg()
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 0
    assert store.person("B") is not None


def test_torso_histograma_corrobora(tmp_path):
    """Cara 0,20 + histograma de torso idéntico: 2 señales -> fusiona y el
    journal registra ambas."""
    a, b = _face(0.35)
    torso = _uniform_torso()
    store = _store(tmp_path, {
        "A": {"enc": [a], "app": torso},
        "B": {"enc": [b], "app": torso},
    })
    cfg = _cfg()
    # Fusión DIFERIDA: el primer barrido encola el candidato; el segundo
    # (mismas guardas) ejecuta la fusión.
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 0
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 1
    js = [j for j in _journals(tmp_path) if j.get("op") == "merge_combined"]
    assert js and "torso" in js[0]["details"]["signals"]


# ---------------------------------------------------------------------------
# guardián anti-fantasmas (bucle wDFwJzte...)
# ---------------------------------------------------------------------------

def test_merge_pair_origen_inexistente_no_crea_destino(tmp_path):
    """`src` sin persona, sin evidencia y sin galería: skip sin log de FUSIONADA
    y sin inventar el destino."""
    store = _store(tmp_path, {"DST": {"enc": [_basis(0)]}})
    logs = []
    assert _merge_pair(str(tmp_path), "1", store, "GHOST", "DST",
                       log=logs.append) is False
    assert store.person("GHOST") is None
    assert store.person("DST") is not None
    assert not any("FUSIONADA" in ln for ln in logs)
    assert any("skip" in ln for ln in logs)


def test_merge_pair_destino_inexistente_no_se_crea(tmp_path):
    store = _store(tmp_path, {"SRC": {"enc": [_basis(0)]}})
    logs = []
    assert _merge_pair(str(tmp_path), "1", store, "SRC", "NOPE",
                       log=logs.append) is False
    assert store.person("NOPE") is None
    assert not any("FUSIONADA" in ln for ln in logs)


def test_merge_pair_destino_fantasma_con_evidencia_no_se_crea(tmp_path):
    """Destino solo-evidencia y `fusionada` en BD: no se resucita como identidad."""
    store = _store(tmp_path, {"SRC": {"enc": [_basis(0)]}})
    _write_evidence(tmp_path, {"GHOSTDST": [_evidence_row(1.0, _basis(1))]})
    logs = []
    assert _merge_pair(str(tmp_path), "1", store, "SRC", "GHOSTDST",
                       log=logs.append,
                       estados={"GHOSTDST": "fusionada"}) is False
    assert store.person("GHOSTDST") is None
    assert not any("FUSIONADA" in ln for ln in logs)


def test_merge_pair_ficha_sin_galeria_pero_con_evidencia_si_fusiona(tmp_path):
    """Regresión (c): una ficha sin `face_enc_v2` pero con evidencia es real y
    debe poder fusionarse (no se descarta por el guardián)."""
    store = _store(tmp_path, {"DST": {"enc": [_basis(0)]}})
    _write_evidence(tmp_path, {"SRC": [_evidence_row(1.0, _basis(1))]})
    assert _merge_pair(str(tmp_path), "1", store, "SRC", "DST",
                       log=lambda *a: None) is True
    assert store.person("SRC") is None
    data = json.loads((tmp_path / "motor/identity_evidence/1.json").read_text())
    assert "SRC" not in data["persons"] and data["persons"].get("DST")


def test_run_once_descarta_fantasma_y_no_repite_fusion(tmp_path, monkeypatch):
    """Reproduce el bucle: un código fantasma en la cola + evidencia, sin fila
    viva en BD, se descarta sin loguear FUSIONADA y sin tocar el store."""
    store = _store(tmp_path, {"DST": {"enc": [_basis(0)]}})
    _write_evidence(tmp_path, {"GHOST": [_evidence_row(1.0, _basis(1))]})
    _write_queue(str(tmp_path), "1", [
        {"cod": "GHOST", "ts": 0.0, "attempts": 99,
         "last_gallery_n": 1, "last_evidence_n": "1+1", "escalated": True},
    ])
    monkeypatch.setattr(cons, "_person_estados",
                        lambda ruta: {"DST": "confirmada"})  # GHOST no está
    logs = []
    for _ in range(3):                       # varios barridos seguidos
        assert run_once(str(tmp_path), "1", _cfg(), store,
                        log=logs.append) == 0
    assert not any("FUSIONADA" in ln for ln in logs)
    assert _read_queue(str(tmp_path), "1") == []
    assert store.person("DST") is not None


def test_run_once_ghost_sin_bd_mueve_evidencia_y_no_repite(tmp_path):
    """Si la BD no está disponible (`estados` vacío) el fantasma no se filtra,
    pero la fusión SÍ mueve su evidencia: el segundo barrido ya no lo ve y no
    vuelve a fusionarlo (fin del churn de ~70 s)."""
    store = _store(tmp_path, {"DST": {"enc": [_basis(0)]}})
    _write_evidence(tmp_path, {"GHOST": [_evidence_row(1.0, _basis(0))]})
    _write_queue(str(tmp_path), "1", [
        {"cod": "GHOST", "ts": 0.0, "attempts": 99,
         "last_gallery_n": 0, "last_evidence_n": "0+0", "escalated": True},
    ])
    cfg = _cfg(pending_min_poses=0, pending_max_wait_s=0.0,
               pending_max_attempts=99, pending_hard_deadline_s=1e9)
    logs = []
    assert run_once(str(tmp_path), "1", cfg, store, log=logs.append) == 1
    assert sum("FUSIONADA" in ln for ln in logs) == 1
    # Segundo y tercer barrido: nada que fusionar.
    assert run_once(str(tmp_path), "1", cfg, store, log=logs.append) == 0
    assert run_once(str(tmp_path), "1", cfg, store, log=logs.append) == 0
    data = json.loads((tmp_path / "motor/identity_evidence/1.json").read_text())
    assert "GHOST" not in data["persons"]
    assert data["persons"].get("DST")


def test_sweep_no_propone_fantasma_como_miembro(tmp_path, monkeypatch):
    """Un fantasma solo-evidencia sin fila viva no entra en grupos combinados."""
    a, _b = _face(0.22)
    va, _vb = _sil(0.08)
    store = _store(tmp_path, {"A": {"enc": [a], "sil": [va]}})
    _write_evidence(tmp_path, {"GHOST": [_evidence_row(1.0, _basis(1))]})
    monkeypatch.setattr(cons, "_person_estados",
                        lambda ruta: {"A": "confirmada"})  # BD viva sin GHOST
    cfg = _cfg()
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 0
    assert store.person("A") is not None


def test_silueta_degenerada_no_fusiona_por_defecto(tmp_path):
    """Regresión 2026-12-10: la silueta real da ~0,99 entre personas distintas.
    Con el default (`combined_use_sil=False`) una cara en banda débil + silueta
    casi perfecta NO basta para fusionar: haría falta el torso u otra señal."""
    a, b = _face(0.18)                     # banda débil (antiguo umbral)
    va, vb = _sil(0.001)                   # silueta ~0,999, como en producción
    store = _store(tmp_path, {
        "A": {"enc": [a], "sil": [va]},
        "B": {"enc": [b], "sil": [vb]},
    })
    cfg = _cfg()                           # combined_use_sil = False
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                        log=lambda *a: None) == 0
    assert store.person("A") is not None and store.person("B") is not None
