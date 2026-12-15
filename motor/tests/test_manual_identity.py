"""Tests de las correcciones manuales de identidad — motor/tests/test_manual_identity.py

Sin MySQL: se usan fakes para `_persona`/`_dicts`/`_script` y un FaceStore real
en `tmp_path`. Se comprueba la semántica de `unir` (destino sobrevive, origen
queda fuera de la galería, journal reversible), `mover_fotos` (persona nueva una
sola vez para todo el lote, estancias reutilizadas, restricción nunca_unir) y
`deshacer` (restaura galería y estado de BD desde el journal).
"""
from __future__ import annotations

import json
import re

import numpy as np
import pytest

from motor.core import manual_identity as mi
from motor.core import identity_db as idb
from motor.core.store import FaceStore


def _enc(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.normal(size=512).astype(np.float32)
    return v / np.linalg.norm(v)


def _persona(pid, cod, estado="confirmada", nombre="", local="1"):
    return {"id": str(pid), "cod_interno": cod, "nombre": nombre,
            "estado": estado, "fusionada_en": None, "local_id": local}


@pytest.fixture(autouse=True)
def _backup_en_tmp(tmp_path, monkeypatch):
    """Snapshots y journals en tmp_path (nunca en el repo real)."""
    monkeypatch.setattr(mi, "snapshot_db", lambda ruta, out_dir: None)
    monkeypatch.setattr(mi, "new_backup_dir", lambda ruta, op: _mkdir(tmp_path, op))


def _mkdir(tmp_path, op):
    n = 0
    while True:
        d = tmp_path / "motor" / "backups" / f"20261215_000000_{op}{'' if n == 0 else f'_{n}'}"
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            return str(d)
        n += 1


def _store(tmp_path, persons: dict[str, list[np.ndarray]]) -> FaceStore:
    path = tmp_path / "face_enc_v2"
    s = FaceStore(str(path))
    for cod, encs in persons.items():
        s.add(cod, list(encs), [10.0] * len(encs), ["f"] * len(encs),
              sources=[f"src-{cod}-{i}" for i in range(len(encs))])
    return s


def _journal_entries(tmp_path):
    out = []
    base = tmp_path / "motor" / "backups"
    if not base.exists():
        return out
    for d in sorted(base.iterdir()):
        j = d / "journal.jsonl"
        if j.is_file():
            for ln in j.read_text().splitlines():
                if ln.strip():
                    out.append(json.loads(ln))
    return out


# ---------------------------------------------------------------------------
# UNIR
# ---------------------------------------------------------------------------

class _FakeIdentityDB:
    calls = []

    def __init__(self, runner=None):
        pass

    def fusionar(self, src, dst, *, fuente="consolidacion", score=None):
        _FakeIdentityDB.calls.append((src, dst, fuente))
        return {"avistamientos": 1, "estancias": 1, "historial_ids": [9],
                "avistamiento_ids": [5], "estancia_ids": [7],
                "avistamientos_prev": [[5, "asignado"]]}


def _preparar_unir(tmp_path, monkeypatch, *, restriccion=False):
    _FakeIdentityDB.calls = []
    monkeypatch.setattr(idb, "IdentityDB", _FakeIdentityDB)
    monkeypatch.setattr(idb, "mysql_runner", lambda ruta: (lambda *a, **k: []))
    monkeypatch.setattr(mi, "_persona", lambda ruta, pid: {
        1: _persona(1, "DST", nombre="Destino"),
        2: _persona(2, "SRC", nombre="Origen"),
    }.get(int(pid)))
    monkeypatch.setattr(mi, "_tiene_nunca_unir", lambda *a, **k: restriccion)

    def fake_dicts(ruta, sql):
        if "FROM avistamientos" in sql:
            return [{"id": "5", "estado": "asignado"}]
        if "SELECT id FROM estancias" in sql:
            return [{"id": "7"}]
        if "restricciones_identidad" in sql:
            return []
        if "cruces_lineas" in sql:
            return []
        if "COUNT(*) AS n FROM fotos" in sql:
            return [{"n": "3"}]
        return []

    monkeypatch.setattr(mi, "_dicts", fake_dicts)
    _script_calls = []
    monkeypatch.setattr(mi, "_script", lambda ruta, sql: _script_calls.append(sql) or [])
    monkeypatch.setattr(mi, "_mover_carpetas", lambda *a, **k: [])
    monkeypatch.setattr(mi, "_evidence_rows", lambda *a, **k: [], raising=False)
    import motor.consolidar_nacidos as cons
    monkeypatch.setattr(cons, "_evidence_rows", lambda *a, **k: [])
    monkeypatch.setattr(cons, "_merge_evidence", lambda *a, **k: 0)

    store = _store(tmp_path, {"DST": [_enc(1)], "SRC": [_enc(2), _enc(3)]})
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: store)
    return store, _script_calls


def test_unir_mueve_galeria_y_conserva_destino(tmp_path, monkeypatch):
    store, _ = _preparar_unir(tmp_path, monkeypatch)
    res = mi.unir(str(tmp_path), "1", 1, 2)
    assert res["ok"] is True
    assert res["dst_cod"] == "DST" and res["src_cod"] == "SRC"
    assert store.person("SRC") is None
    assert store.count("DST") == 3
    assert _FakeIdentityDB.calls == [(2, 1, "humano")]
    # journal de la operación con lo necesario para deshacer
    js = _journal_entries(tmp_path)
    assert len(js) == 1 and js[0]["op"] == "unir_manual"
    e = js[0]
    assert e["src_id"] == 2 and e["dst_id"] == 1
    assert e["avistamientos"] == [[5, "asignado"]]
    assert e["estancias"] == [7]
    assert e["src_person"] and e["dst_person"]
    assert res["fotos"] == 3
    assert res["encodings_moved"] == 2
    assert res["encodings_net"] == 2
    assert res["encodings_dropped"] == 0
    assert e["encodings_dst_before"] == 1
    assert "dst_confirmada_en" in e


def test_unir_informa_de_encodings_descartados_por_outliers(tmp_path, monkeypatch):
    """La galería poda outliers al fusionar: el resultado debe dar el neto."""
    _preparar_unir(tmp_path, monkeypatch)
    (tmp_path / "face_enc_v2").unlink()
    v0 = _enc(42)
    dst_encs = []
    for i in range(10):
        rng = np.random.default_rng(1000 + i)
        v = v0 + 0.02 * rng.standard_normal(512).astype(np.float32)
        dst_encs.append(v / np.linalg.norm(v))
    src_enc = _enc(999)
    # ortogonalizarestricto respecto a v0
    src_enc = src_enc - float(src_enc @ v0) * v0
    src_enc = src_enc / np.linalg.norm(src_enc)
    store = _store(tmp_path, {"DST": dst_encs, "SRC": [src_enc]})
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: store)
    res = mi.unir(str(tmp_path), "1", 1, 2)
    assert res["ok"] is True
    assert res["encodings_moved"] == 1
    assert res["encodings_net"] == 0
    assert res["encodings_dropped"] == 1
    assert store.count("DST") == 10


def test_unir_respeta_restriccion_nunca_unir(tmp_path, monkeypatch):
    store, _ = _preparar_unir(tmp_path, monkeypatch, restriccion=True)
    res = mi.unir(str(tmp_path), "1", 1, 2)
    assert res["ok"] is False and res["codigo"] == "nunca_unir"
    assert _FakeIdentityDB.calls == []
    assert store.count("SRC") == 2  # intacto

    res2 = mi.unir(str(tmp_path), "1", 1, 2, forzar=True)
    assert res2["ok"] is True
    assert store.person("SRC") is None


def test_unir_ficha_sin_galeria_no_falla(tmp_path, monkeypatch):
    _preparar_unir(tmp_path, monkeypatch)
    (tmp_path / "face_enc_v2").unlink()
    store = _store(tmp_path, {"DST": [_enc(1)]})
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: store)
    res = mi.unir(str(tmp_path), "1", 1, 2)
    assert res["ok"] is True
    assert store.count("DST") == 1


def test_unir_rechaza_ya_fusionada(tmp_path, monkeypatch):
    _preparar_unir(tmp_path, monkeypatch)
    monkeypatch.setattr(mi, "_persona", lambda ruta, pid: _persona(int(pid), f"C{pid}", estado="fusionada"))
    res = mi.unir(str(tmp_path), "1", 1, 2)
    assert res["ok"] is False


def test_deshacer_unir_restaura_galeria_y_bd(tmp_path, monkeypatch):
    store, scripts = _preparar_unir(tmp_path, monkeypatch)
    res = mi.unir(str(tmp_path), "1", 1, 2)
    backup = res["backup"]
    assert store.person("SRC") is None
    # simular que se deshace en una sesión nueva (store en disco)
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: FaceStore(str(tmp_path / "face_enc_v2")))
    out = mi.deshacer(str(tmp_path), "1", backup)
    assert out["ok"] is True and out["tipo"] == "unir_manual"
    s2 = FaceStore(str(tmp_path / "face_enc_v2"))
    assert s2.count("SRC") == 2
    assert s2.count("DST") == 1
    undo_sql = "\n".join(scripts)
    assert "fusionada_en = NULL" in undo_sql
    assert "confirmada_en = NULL" in undo_sql
    assert "UPDATE estancias SET persona_id = 2 WHERE id IN (7)" in undo_sql
    assert "UPDATE avistamientos SET persona_id = 2, estado = 'asignado' WHERE id = 5" in undo_sql
    # no se puede deshacer dos veces la misma operación
    out2 = mi.deshacer(str(tmp_path), "1", backup)
    assert out2["ok"] is False


# ---------------------------------------------------------------------------
# MOVER FOTOS: planificación de estancias
# ---------------------------------------------------------------------------

def test_plan_reutiliza_estancia_por_avistamiento():
    foto = {"id": "10", "avistamiento_id": "55", "est_avist": None,
            "camara_id": "3", "fecha_ini": "2026-12-15 10:00:00",
            "fecha_fin": "2026-12-15 10:00:05", "notificacion_vista": "0"}
    dest = [{"id": "200", "camara_id": "3", "fecha_ini": "2026-12-15 09:00:00",
             "fecha_fin": "2026-12-15 09:10:00", "avistamiento_id": "55"}]
    plan = mi._planificar_estancias([foto], dest)
    assert plan[0]["nueva"] is False and plan[0]["estancia"] == 200
    assert plan[0]["avist"] == 55


def test_plan_reutiliza_estancia_por_camara_y_solape_temporal():
    foto = {"id": "11", "avistamiento_id": None, "est_avist": None,
            "camara_id": "3", "fecha_ini": "2026-12-15 10:00:00",
            "fecha_fin": "2026-12-15 10:00:05", "notificacion_vista": "0"}
    dest = [{"id": "200", "camara_id": "3", "fecha_ini": "2026-12-15 09:59:00",
             "fecha_fin": "2026-12-15 10:05:00", "avistamiento_id": None}]
    plan = mi._planificar_estancias([foto], dest)
    assert plan[0]["nueva"] is False and plan[0]["estancia"] == 200
    assert dest[0]["fecha_fin"] == "2026-12-15 10:05:00"


def test_plan_crea_estancia_nueva_si_no_hay_match():
    foto = {"id": "12", "avistamiento_id": None, "est_avist": "77",
            "camara_id": "9", "fecha_ini": "2026-12-15 10:00:00",
            "fecha_fin": "2026-12-15 10:00:05", "notificacion_vista": "1"}
    plan = mi._planificar_estancias([foto], [])
    assert plan[0]["nueva"] is True and plan[0]["avist"] == 77
    assert plan[0]["notif"] == "1"


# ---------------------------------------------------------------------------
# MOVER FOTOS: operación completa
# ---------------------------------------------------------------------------

def _preparar_mover(tmp_path, monkeypatch):
    monkeypatch.setattr(mi, "_persona", lambda ruta, pid: {
        1: _persona(1, "ORIGEN"),
        2: _persona(2, "DESTINO"),
    }.get(int(pid)))
    monkeypatch.setattr(mi, "_nuevo_codigo", lambda ruta: "NUEVACOD1234567890123456")
    monkeypatch.setattr(mi, "_tabla_existe", lambda ruta, tabla: True)
    monkeypatch.setattr(mi, "_tiene_nunca_unir", lambda *a, **k: False)
    monkeypatch.setattr(mi, "move_foto_override", None, raising=False)

    fotos_db = {
        10: {"id": "10", "estancia_id": "100", "avistamiento_id": "55",
             "persona_id": "1", "camara_id": "3", "fecha_ini": "2026-12-15 10:00:00",
             "fecha_fin": "2026-12-15 10:00:05", "notificacion_vista": "0",
             "est_avist": "55"},
        11: {"id": "11", "estancia_id": "100", "avistamiento_id": "55",
             "persona_id": "1", "camara_id": "3", "fecha_ini": "2026-12-15 10:00:10",
             "fecha_fin": "2026-12-15 10:00:15", "notificacion_vista": "0",
             "est_avist": "55"},
    }

    def fake_dicts(ruta, sql):
        if "FROM fotos f JOIN estancias e" in sql:
            ids = [int(x) for x in re.findall(r"\d+", sql.split("IN (", 1)[1])]
            return [fotos_db[i] for i in ids if i in fotos_db]
        if "FROM estancias WHERE persona_id = 2" in sql:
            return []
        if "SELECT * FROM estancias WHERE id IN" in sql:
            return [{"id": "100", "persona_id": "1", "camara_id": "3",
                     "fecha_ini": "2026-12-15 10:00:00",
                     "fecha_fin": "2026-12-15 10:00:15",
                     "notificacion_vista": "0", "avistamiento_id": "55"}]
        if "FROM avistamientos WHERE id = 55" in sql:
            return [{"id": "55", "persona_id": "1", "estado": "asignado"}]
        if "SELECT id FROM estancias WHERE id IN" in sql:
            return []  # la estancia 100 quedó vacía y se eliminó
        return []

    monkeypatch.setattr(mi, "_dicts", fake_dicts)
    scripts = []

    def fake_script(ruta, sql):
        scripts.append(sql)
        out = []
        for m in re.finditer(r"SELECT CONCAT\('rf_est(\d+):'", sql):
            out.append(f"rf_est{m.group(1)}:{900 + int(m.group(1))}")
        m = re.search(r"SET @rf_dst := (\d+);", sql)
        out.append("rf_dst:" + (m.group(1) if m else "77"))
        return out

    monkeypatch.setattr(mi, "_script", fake_script)

    moved = []
    import motor.core.provenance as prov
    def fake_move(store, ruta, cfg, fid, origen_cod, destino_cod, min_cosine=0.45):
        moved.append((int(fid), origen_cod, destino_cod))
        return {"moved": 2, "via": "source", "label_emb": _enc(int(fid))}
    monkeypatch.setattr(prov, "move_foto", fake_move)
    import motor.consolidar_nacidos as cons
    monkeypatch.setattr(cons, "_evidence_rows", lambda *a, **k: [])

    store = _store(tmp_path, {"ORIGEN": [_enc(1), _enc(2), _enc(3)]})
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: store)
    return store, scripts, moved


def test_mover_a_persona_nueva_crea_una_sola_y_mueve_todo(tmp_path, monkeypatch):
    store, scripts, moved = _preparar_mover(tmp_path, monkeypatch)
    res = mi.mover_fotos(str(tmp_path), "1", 1, 0, [10, 11])
    assert res["ok"] is True
    assert res["destino_id"] == 77 and res["destino_cod"] == "NUEVACOD1234567890123456"
    assert res["nueva_persona"] is True
    assert res["fotos_movidas"] == 2
    sql = scripts[0]
    # UNA sola persona nueva para todo el lote
    assert sql.count("INSERT INTO personas") == 1
    assert sql.count("SELECT CONCAT('rf_est0:'") == 1  # ambas fotos comparten pase 55
    assert sql.count("INSERT INTO estancias") == 1
    assert "UPDATE avistamientos SET persona_id = @rf_dst, estado = 'asignado' WHERE id = 55;" in sql
    assert "INSERT IGNORE INTO restricciones_identidad" in sql
    assert "DELETE FROM estancias WHERE id = 100 AND NOT EXISTS" in sql
    assert all(c[1] == "ORIGEN" and c[2] == "NUEVACOD1234567890123456" for c in moved)
    js = _journal_entries(tmp_path)
    assert len(js) == 1 and js[0]["op"] == "mover_manual"
    e = js[0]
    assert e["nueva_persona"] is True and e["destino_id"] == 77
    assert e["estancias_creadas"] == [900]
    assert len(e["estancias_eliminadas"]) == 1
    assert e["restriccion_creada"] is True
    assert e["fotos"][0]["estancia_antes"] == 100


def test_mover_a_persona_existente_usa_su_id(tmp_path, monkeypatch):
    store, scripts, _ = _preparar_mover(tmp_path, monkeypatch)
    res = mi.mover_fotos(str(tmp_path), "1", 1, 2, [10, 11])
    assert res["ok"] is True
    assert res["destino_id"] == 2 and res["nueva_persona"] is False
    sql = scripts[0]
    assert "INSERT INTO personas" not in sql
    assert "SET @rf_dst := 2;" in sql


def test_mover_rechaza_fotos_de_otra_persona(tmp_path, monkeypatch):
    _preparar_mover(tmp_path, monkeypatch)
    monkeypatch.setattr(mi, "_dicts", lambda ruta, sql: [])
    res = mi.mover_fotos(str(tmp_path), "1", 1, 2, [10])
    assert res["ok"] is False
    assert "no pertenecen" in res["error"]


def test_mover_rechaza_mismo_origen_y_destino(tmp_path, monkeypatch):
    _preparar_mover(tmp_path, monkeypatch)
    res = mi.mover_fotos(str(tmp_path), "1", 1, 1, [10])
    assert res["ok"] is False


def test_deshacer_mover_restaura_fotos_estancias_y_persona(tmp_path, monkeypatch):
    store, scripts, _ = _preparar_mover(tmp_path, monkeypatch)
    res = mi.mover_fotos(str(tmp_path), "1", 1, 0, [10, 11])
    backup = res["backup"]
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: FaceStore(str(tmp_path / "face_enc_v2")))
    out = mi.deshacer(str(tmp_path), "1", backup)
    assert out["ok"] is True and out["tipo"] == "mover_manual"
    sql = scripts[-1]
    assert "UPDATE fotos SET estancia_id = 100, avistamiento_id = 55 WHERE id = 10;" in sql
    assert "DELETE FROM estancias WHERE id IN (900);" in sql
    assert "INSERT IGNORE INTO estancias" in sql
    assert "UPDATE personas SET estado = 'fusionada', fusionada_en = 1 WHERE id = 77;" in sql
    assert "DELETE FROM restricciones_identidad WHERE" in sql
    assert "UPDATE avistamientos SET persona_id = 1, estado = 'asignado' WHERE id = 55;" in sql


# ---------------------------------------------------------------------------
# Deshacer: validación de la copia
# ---------------------------------------------------------------------------

def test_deshacer_rechaza_backup_invalido(tmp_path, monkeypatch):
    assert mi.deshacer(str(tmp_path), "1", "../etc")["ok"] is False
    assert mi.deshacer(str(tmp_path), "1", "no-existe")["ok"] is False


def test_contar_encodings(tmp_path, monkeypatch):
    store = _store(tmp_path, {"A": [_enc(1), _enc(2)], "B": [_enc(3)]})
    monkeypatch.setattr(mi, "_make_store", lambda ruta, local, cfg: store)
    out = mi.contar_encodings(str(tmp_path), "1", ["A", "B", "NOPE"])
    assert out == {"A": 2, "B": 1, "NOPE": 0}
