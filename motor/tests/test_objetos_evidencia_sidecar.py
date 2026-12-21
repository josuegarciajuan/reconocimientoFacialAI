"""Spec 41: objetos confirmados, evidencia combinada y sidecar de publicación.

Cubre los fallos medidos en la muestra del 2026-12-09:

- una fotografía enmarcada creó varias identidades de la misma imagen inmóvil;
- Jack 6↔25 daba 0,646 por evidencia y 0,142 con la galería (la evidencia solo
  se usaba si la galería estaba VACÍA);
- fichas con foto y evidencia pero sin `face_enc_v2` se expulsaban de la cola;
- el sink del stream escribía el JPEG pero no el sidecar de avistamiento.
"""
from __future__ import annotations

import json

import numpy as np
import pytest

import motor.consolidar_nacidos as cons
from motor.core import continuity
from motor.core.config import Config
from motor.core.object_registry import add, load, match_object, revoke
from motor.core.store import FaceStore

DIM = 64


def _basis(i: int) -> np.ndarray:
    v = np.zeros(DIM, dtype=np.float32)
    v[i] = 1.0
    return v


def _mix(a: np.ndarray, b: np.ndarray, cos: float) -> np.ndarray:
    v = cos * a + float(np.sqrt(max(0.0, 1.0 - cos * cos))) * b
    return (v / np.linalg.norm(v)).astype(np.float32)


def _store(tmp_path, persons: dict) -> FaceStore:
    store = FaceStore(str(tmp_path / "motor" / "bbdd_reconocimiento" / "1"
                            / "face_enc_v2"))
    for cod, encs in persons.items():
        store.add(cod, list(encs), [80.0] * len(encs),
                  ["frontal"] * len(encs))
    return store


def _evidence(tmp_path, persons: dict, local="1") -> None:
    import base64
    path = tmp_path / "motor" / "identity_evidence" / f"{local}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    for cod, vecs in persons.items():
        data[cod] = [{
            "ts": float(i), "camera_id": "17", "pose": "arr", "kind": "pass",
            "emb": base64.b64encode(
                np.asarray(v, dtype=np.float16).tobytes()).decode("ascii"),
        } for i, v in enumerate(vecs)]
    path.write_text(json.dumps({"schema": 1, "local_id": 1, "persons": data}),
                    encoding="utf-8")


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.consolidate_min_cos = 0.35
    cfg.consolidate_min_margin = 0.05
    cfg.consolidate_runnerup = False
    cfg.consolidate_continuity = False
    cfg.consolidation_groups = False
    cfg.consolidation_use_evidence = True
    cfg.purity_quarantine_veto = False
    cfg.merge_side_moving = False
    cfg.merge_impure_dst_guard = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# ---------------------------------------------------------------------------
# evidencia combinada con galería
# ---------------------------------------------------------------------------

def test_evidencia_se_usa_aunque_haya_galeria(tmp_path):
    """Jack 6↔25: galería 0,142, evidencia 0,646. Debe ganar la evidencia."""
    store = _store(tmp_path, {"BASE": [_basis(0)]})
    # La ficha nueva tiene UNA plantilla de galería casi ortogonal...
    store.add("NUEVA", [_basis(2)], [80.0], ["frontal"])
    # ...pero su evidencia reciente se parece a BASE.
    _evidence(tmp_path, {"NUEVA": [_mix(_basis(0), _basis(1), 0.62)]})
    cfg = _cfg()
    cand = cons.choose_merge_candidate(store, cfg, "NUEVA", ruta=str(tmp_path),
                                       local_id="1")
    assert cand == "BASE"


def test_sin_evidencia_la_galeria_ortogonal_no_fusiona(tmp_path):
    store = _store(tmp_path, {"BASE": [_basis(0)]})
    store.add("NUEVA", [_basis(2)], [80.0], ["frontal"])
    cfg = _cfg(consolidation_use_evidence=False)
    assert cons.choose_merge_candidate(store, cfg, "NUEVA",
                                       ruta=str(tmp_path),
                                       local_id="1") is None


def test_identity_codes_une_galeria_y_evidencia(tmp_path):
    store = _store(tmp_path, {"A": [_basis(0)]})
    _evidence(tmp_path, {"B": [_basis(1)]})
    codes = set(cons._identity_codes(store, str(tmp_path), "1"))
    assert {"A", "B"} <= codes


def test_grupo_de_duplicados_incluye_ficha_solo_evidencia(tmp_path):
    """Jack 18/25/27 existían solo en el ledger: deben formar grupo."""
    store = _store(tmp_path, {"A": [_basis(0)]})
    _evidence(tmp_path, {
        "B": [_mix(_basis(0), _basis(3), 0.70)],
        "C": [_mix(_basis(0), _basis(4), 0.72)],
    })
    cfg = _cfg(identity_dup_group_cos=0.50)
    groups = cons._dup_groups_all(store, cfg, str(tmp_path), "1", 0.50)
    flat = {frozenset(g) for g in groups}
    assert any({"A", "B", "C"} <= set(g) for g in flat)


def test_la_cola_conserva_fichas_sin_galeria(tmp_path):
    store = _store(tmp_path, {"OTRA": [_basis(1)]})
    _evidence(tmp_path, {"NUEVA": [_basis(2)]})
    cons._write_queue(str(tmp_path), "1", [
        {"cod": "NUEVA", "ts": 1.0, "attempts": 0, "pose": "f"}])
    cfg = _cfg(pending_min_poses=3, pending_max_attempts=3,
               pending_hard_deadline_s=1.0, pending_confirm_min_obs=2)
    cons.run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
                  confirm_after_s=None)
    entries = cons._read_queue(str(tmp_path), "1")
    # Sigue en la cola (existe por evidencia) y NO se confirma por el reloj.
    assert [e["cod"] for e in entries] == ["NUEVA"]
    assert not entries[0].get("confirmed")


# ---------------------------------------------------------------------------
# simultaneidad: solo lo demostrable
# ---------------------------------------------------------------------------

def _row(person, ts, bbox, *, event="e1", frame=0, capture=True):
    r = {"person": person, "ts": float(ts), "camera_id": "17",
         "bbox": bbox, "event_id": event, "frame_idx": frame,
         "ts_is_capture": capture}
    return r


def test_dos_caras_en_el_mismo_fotograma_bloquean():
    a = _row("1", 1000.0, [100, 100, 160, 160])
    b = _row("2", 1000.0, [400, 300, 460, 360])
    assert continuity.blocking_pairs([a, b], Config()) == {frozenset(("1", "2"))}


def test_desplazamiento_de_16s_no_bloquea():
    """Davi 12↔13: misma cámara, 16 s, posiciones distintas -> desconocido."""
    a = _row("1", 1000.0, [1171, 176, 1217, 221], event="19-1", frame=2357)
    b = _row("2", 1016.0, [1073, 182, 1112, 222], event="19-1", frame=2374)
    assert continuity.blocking_pairs([a, b], Config()) == set()


def test_continuidad_no_levanta_el_bloqueo_duro():
    """Un par del mismo fotograma no puede fusionarse aunque haya pases juntos."""
    import motor.consolidar_nacidos as cons_mod
    rows = [
        _row("1", 1000.0, [100, 100, 160, 160], event="e1", frame=0),
        _row("2", 1000.0, [400, 300, 460, 360], event="e1", frame=0),
        _row("1", 1010.0, [100, 100, 160, 160], event="e2", frame=0),
        _row("2", 1012.0, [101, 101, 161, 161], event="e3", frame=0),
    ]
    hard = continuity.hard_blocking_pairs(rows, Config())
    assert frozenset(("1", "2")) in hard
    assert cons_mod  # el import no debe romperse


# ---------------------------------------------------------------------------
# registro de objetos confirmados
# ---------------------------------------------------------------------------

def test_registro_objeto_detecta_centro_dentro(tmp_path):
    shape = (1080, 1920, 3)
    add(str(tmp_path), 1, camera_id="24",
        bbox_norm=[0.35, 0.30, 0.45, 0.45], label="foto_enmarcada")
    hit = match_object(str(tmp_path), 1, camera_id="24",
                       bbox=[700, 340, 800, 450], frame_shape=shape)
    assert hit is not None and hit["label"] == "foto_enmarcada"


def test_registro_objeto_no_bloquea_fuera_de_region(tmp_path):
    shape = (1080, 1920, 3)
    add(str(tmp_path), 1, camera_id="24", bbox_norm=[0.35, 0.30, 0.45, 0.45])
    assert match_object(str(tmp_path), 1, camera_id="24",
                        bbox=[1500, 800, 1600, 900],
                        frame_shape=shape) is None


def test_registro_objeto_otra_camara_no_aplica(tmp_path):
    shape = (1080, 1920, 3)
    add(str(tmp_path), 1, camera_id="24", bbox_norm=[0.35, 0.30, 0.45, 0.45])
    assert match_object(str(tmp_path), 1, camera_id="17",
                        bbox=[700, 340, 800, 450],
                        frame_shape=shape) is None


def test_registro_objeto_revocado_no_aplica(tmp_path):
    shape = (1080, 1920, 3)
    entry = add(str(tmp_path), 1, camera_id="24",
                bbox_norm=[0.35, 0.30, 0.45, 0.45])
    assert revoke(str(tmp_path), 1, entry["id"]) is True
    assert match_object(str(tmp_path), 1, camera_id="24",
                        bbox=[700, 340, 800, 450],
                        frame_shape=shape) is None
    assert load(str(tmp_path), 1)[0]["enabled"] is False


def test_registro_objeto_valida_bbox(tmp_path):
    with pytest.raises(ValueError):
        add(str(tmp_path), 1, camera_id="24", bbox_norm=[0.6, 0.2, 0.4, 0.5])


# ---------------------------------------------------------------------------
# sidecar de publicación
# ---------------------------------------------------------------------------

def test_build_sidecar_marca_tentativa_y_clave():
    from motor.stream_inference_worker import build_sidecar
    side = build_sidecar({
        "person": "COD1", "verdict": "provisional", "generation": "gen1",
        "session_key": "1:24:7", "event_id": "24-1", "local_id": 1,
        "camera_id": "24", "ts": 1733580000.5, "face_side": 42.0,
        "pose": "arr", "score": 0.1, "second": 0.05, "foto_id": "abc",
    })
    assert side["clave"] == "gen1:1:24:7"
    assert side["estado"] == "tentativo"
    assert side["tentativa"] is True
    assert side["ts_ini"] == 1733580000.5


def test_build_sidecar_match_es_asignado():
    from motor.stream_inference_worker import build_sidecar
    side = build_sidecar({
        "person": "COD1", "verdict": "match", "generation": "g",
        "session_key": "1:24:7", "camera_id": "24", "ts": 1.0,
    })
    assert side["estado"] == "asignado" and side["tentativa"] is False


def test_publicador_escribe_sidecar_antes_del_jpeg(tmp_path):
    from motor.stream_inference_worker import file_publisher
    publish = file_publisher(str(tmp_path))
    publish({
        "person": "COD1", "camera_id": "24", "local_id": 1,
        "crop": b"jpeg", "ts": 1733580000.0, "foto_id": "f1",
        "generation": "g", "session_key": "1:24:7",
        "verdict": "match", "key": "k",
    })
    folder = tmp_path / "motor" / "caras" / "1" / "24" / "COD1"
    jpgs = list(folder.glob("*.jpg"))
    assert len(jpgs) == 1
    side = jpgs[0].with_suffix(".jpg.json")
    assert side.is_file()
    data = json.loads(side.read_text(encoding="utf-8"))
    assert data["person"] == "COD1" and data["clave"].startswith("g:")


# ---------------------------------------------------------------------------
# el filtro de objetos también cubre la publicación TARDÍA
# ---------------------------------------------------------------------------

class _Sink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"


class _Store:
    def persons(self):
        return []

    def person(self, cod):
        return None

    def person_encodings(self, cod):
        return None

    def count(self, cod):
        return 0


def _late_worker(tmp_path, region=True):
    from motor.core.config import Config
    from motor.stream_inference_worker import InferenceWorker

    cfg = Config()
    cfg.object_registry_suppress = True
    cfg.object_registry_margin = 0.02
    if region:
        add(str(tmp_path), 1, camera_id="24",
            bbox_norm=[0.30, 0.10, 0.50, 0.40], label="foto_enmarcada")
    sink = _Sink()
    w = InferenceWorker.__new__(InferenceWorker)
    w.store, w.cfg, w.sink = _Store(), cfg, sink
    w.generation, w.local_id, w.review_root = "g", 1, str(tmp_path)
    w.admission_reasons, w._pose_cache, w._sil_cache = {}, {}, {}
    w.admission_skipped = w.admitted = w.torso_admitted = 0
    w.matches = w.provisional = w.reinforced = w.late_published = 0
    w.evidence = None
    reverted = []
    w.identity = type("I", (), {
        "revert_provisional": staticmethod(
            lambda sk, p: reverted.append((sk, p))),
        "secure_threshold": staticmethod(lambda: 0.52),
    })()
    w._enqueue_consolidation = lambda p: None
    return w, sink, reverted


def _decision(action, person="NUEVA"):
    import dataclasses
    from motor.core.identity_service import IdentityDecision
    return IdentityDecision(action=action, person=person, reason="late_new",
                            score=0.1)


def test_publicacion_tardia_de_objeto_no_crea_identidad(tmp_path):
    """El caso real: la foto inmóvil se resuelve al caducar la sesión.

    Comprobar el objeto solo en el camino inmediato dejaba pasar justo esta vía.
    """
    w, sink, reverted = _late_worker(tmp_path)
    from motor.core.identity_service import PROVISIONAL
    out = w._apply_decision(_decision(PROVISIONAL), {
        "crop": b"jpeg", "event_id": "24-1", "camera_id": "24", "local_id": 1,
        "ts": 1000.0, "bbox": [700.0, 200.0, 780.0, 300.0], "frame_idx": 5,
        "side": 80.0, "pose": "m45d", "yaw": 0.0, "pitch": 0.0,
        "profile_only": False, "session_key": "1:24:9",
        "frame_shape": (1080, 1920, 3), "late": True, "rep_key": "24-1:5:0",
    })
    assert out == "object"
    assert sink.calls == []
    assert reverted == [("1:24:9", "NUEVA")]
    assert w.objects_suppressed == 1
    filas = (tmp_path / "motor" / "object_evidence" / "1.jsonl").read_text(
        encoding="utf-8").strip().splitlines()
    assert len(filas) == 1 and json.loads(filas[0])["label"] == "foto_enmarcada"


def test_match_dentro_de_region_se_publica_igual(tmp_path):
    """Una persona real delante del marco NO se pierde: un match se publica."""
    w, sink, reverted = _late_worker(tmp_path)
    from motor.core.identity_service import MATCH
    out = w._apply_decision(_decision(MATCH, person="PERSONA"), {
        "crop": b"jpeg", "event_id": "24-1", "camera_id": "24", "local_id": 1,
        "ts": 1000.0, "bbox": [700.0, 200.0, 780.0, 300.0], "frame_idx": 5,
        "side": 80.0, "pose": "m45d", "yaw": 0.0, "pitch": 0.0,
        "profile_only": False, "session_key": "1:24:9",
        "frame_shape": (1080, 1920, 3), "late": True, "rep_key": "24-1:5:0",
    })
    assert out == "applied"
    assert sink.calls and sink.calls[0]["person"] == "PERSONA"
    assert reverted == [] and w.objects_suppressed == 0


def test_sin_region_registrada_la_tardia_se_publica(tmp_path):
    w, sink, _ = _late_worker(tmp_path, region=False)
    from motor.core.identity_service import PROVISIONAL
    out = w._apply_decision(_decision(PROVISIONAL), {
        "crop": b"jpeg", "event_id": "24-1", "camera_id": "24", "local_id": 1,
        "ts": 1000.0, "bbox": [700.0, 200.0, 780.0, 300.0], "frame_idx": 5,
        "side": 80.0, "pose": "m45d", "yaw": 0.0, "pitch": 0.0,
        "profile_only": False, "session_key": "1:24:9",
        "frame_shape": (1080, 1920, 3), "late": True, "rep_key": "24-1:5:0",
    })
    assert out == "applied" and len(sink.calls) == 1


# ---------------------------------------------------------------------------
# renombrar código sin borrar la persona
# ---------------------------------------------------------------------------

def test_identity_db_renombrar_cod_no_borra():
    from motor.core.identity_db import IdentityDB
    calls = []

    def runner(sql, params=None):
        calls.append((sql, list(params or [])))
        if "SELECT id FROM personas WHERE id" in sql:
            return [["5"]]
        if "SELECT id FROM personas WHERE cod_interno" in sql:
            return []
        return []

    db = IdentityDB(runner)
    assert db.renombrar_cod(5, "NUEVOCOD") is True
    assert any("UPDATE personas SET cod_interno" in s for s, _ in calls)
    assert not any("DELETE FROM personas" in s for s, _ in calls)
