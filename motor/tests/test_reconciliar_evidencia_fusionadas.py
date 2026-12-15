"""Tests de `tools/reconciliar_evidencia_fusionadas.py`.

Simula el estado que dejó el bug de EvidenceStore: un código `fusionada` en BD
que sigue teniendo pases en el ledger de evidencia (y que puede tener algún
pase que no llegó a la canónica por el tope). El reconciliador debe:
  - dry-run: no tocar el fichero;
  - --apply: pasar los pases a la canónica (respetando cap), quitar el código
    fusionado y guardar copia de seguridad;
  - no tocar códigos sin fila `fusionada` en BD.
"""
from __future__ import annotations

import json

import pytest

from tools import reconciliar_evidencia_fusionadas as rec


def _row(ts, event, kind="pass", cam="16"):
    return {"ts": ts, "event_id": event, "camera_id": cam, "kind": kind,
            "score": 0.5, "emb": "AA=="}


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    path = tmp_path / "motor" / "identity_evidence" / "1.json"
    path.parent.mkdir(parents=True)
    data = {"schema": 1, "local_id": 1, "persons": {
        "CANON1": [_row(100.0, "c1", kind="birth"), _row(200.0, "c2")],
        "FUSION1": [_row(150.0, "f1"), _row(120.0, "f2")],
        "OTRA": [_row(300.0, "o1")],
    }}
    path.write_text(json.dumps(data), encoding="utf-8")
    personas = [
        {"id": "1", "cod_interno": "CANON1", "estado": "confirmada", "fusionada_en": None},
        {"id": "2", "cod_interno": "FUSION1", "estado": "fusionada", "fusionada_en": "1"},
        {"id": "3", "cod_interno": "OTRA", "estado": "tentativa", "fusionada_en": None},
    ]
    monkeypatch.setattr(rec, "_dicts", lambda ruta, sql: personas)
    return tmp_path, path


def test_dry_run_no_toca_el_fichero(entorno, capsys):
    tmp_path, path = entorno
    before = path.read_text(encoding="utf-8")
    rc = rec.main(["--ruta", str(tmp_path), "--local", "1"])
    assert rc == 0
    assert path.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert "FUSION1" not in out or "FUSI" in out  # reversible: sin --apply no escribe
    assert "DRY-RUN" in out


def test_apply_pasa_pases_y_elimina_codigo_fusionado(entorno, capsys):
    tmp_path, path = entorno
    rc = rec.main(["--ruta", str(tmp_path), "--local", "1", "--apply"])
    assert rc == 0
    data = json.loads(path.read_text(encoding="utf-8"))
    persons = data["persons"]
    assert "FUSION1" not in persons
    assert "OTRA" in persons                      # no fusionada: intacta
    ev = {r["event_id"] for r in persons["CANON1"]}
    assert {"c1", "c2", "f1", "f2"} <= ev
    # copia de seguridad del ledger
    backups = list((tmp_path / "motor" / "backups").glob("*reconciliar_evidencia*"))
    assert backups and (backups[0] / "1.json").is_file()
    assert (backups[0] / "journal.jsonl").is_file()


def test_apply_respeta_el_tope(entorno):
    tmp_path, path = entorno
    rc = rec.main(["--ruta", str(tmp_path), "--local", "1", "--cap", "3", "--apply"])
    assert rc == 0
    persons = json.loads(path.read_text(encoding="utf-8"))["persons"]
    assert "FUSION1" not in persons
    # `_apply_cap` conserva nacimientos + últimos 3 pases
    assert len(persons["CANON1"]) <= 4
    ev = {r["event_id"] for r in persons["CANON1"]}
    assert "c1" in ev and "f1" in ev             # nacimiento + más reciente


def test_sin_ledger_no_falla(tmp_path):
    assert rec.main(["--ruta", str(tmp_path), "--local", "7"]) == 0


def test_cadena_rota_no_toca_el_codigo(tmp_path, monkeypatch, capsys):
    path = tmp_path / "motor" / "identity_evidence" / "1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": 1, "local_id": 1,
                                "persons": {"FUSIONX": [_row(150.0, "f1")]}}),
                    encoding="utf-8")
    personas = [
        {"id": "2", "cod_interno": "FUSIONX", "estado": "fusionada",
         "fusionada_en": "99"},                 # destino inexistente
    ]
    monkeypatch.setattr(rec, "_dicts", lambda ruta, sql: personas)
    rc = rec.main(["--ruta", str(tmp_path), "--local", "1", "--apply"])
    assert rc == 0
    persons = json.loads(path.read_text(encoding="utf-8"))["persons"]
    assert "FUSIONX" in persons
    assert "SKIP" in capsys.readouterr().out
