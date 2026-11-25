"""Tests offline del gate de backup previo a migraciones (AR-018)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "deploy_backup_gate", ROOT / "deploy/backup_gate.py")
gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gate)

VALID_DUMP = b"-- MySQL dump\nCREATE TABLE t (id INT);\n-- Dump completed on 2026-01-01\n"


def _runner(payload=VALID_DUMP, code=0, raise_exc=None):
    captured = {}

    def run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs.get("env") or {})
        if raise_exc is not None:
            raise raise_exc
        if payload:
            kwargs["stdout"].write(payload)
        return SimpleNamespace(returncode=code)

    return run, captured


def _env(secret="super-secreto-no-log"):
    return {"RF_DB_USER": "rf_test", "RF_DB_HOST": "db-test",
            "RF_DB_PASS": secret}


@pytest.mark.parametrize("instance,db_name", [
    ("laboral", "reconocimientofacial"),
    ("ojos", "reconocimientofacial_ojos"),
])
def test_backup_valido_por_instancia(tmp_path, instance, db_name):
    runner, captured = _runner()
    final = gate.create_backup(
        instance, db_name, tmp_path / "backups", git_head="abc123",
        ruta=tmp_path, env=_env(), runner=runner)
    manifest = gate.verify_backup_dir(final, instance, db_name)
    assert manifest["instance"] == instance
    assert manifest["db_name"] == db_name
    assert manifest["git_head"] == "abc123"
    assert manifest["status"] == "ok"
    assert (final / "db_snapshot.sql").is_file()
    assert (final / "db_snapshot.sql.sha256").is_file()
    assert "super-secreto-no-log" not in " ".join(captured["cmd"])
    assert captured["env"]["MYSQL_PWD"] == "super-secreto-no-log"


def test_ausencia_de_backup_falla(tmp_path):
    with pytest.raises(gate.BackupGateError, match="manifest"):
        gate.verify_backup_dir(tmp_path / "no-existe", "laboral",
                               "reconocimientofacial")


def test_backup_vacio_falla(tmp_path):
    runner, _ = _runner(payload=b"")
    with pytest.raises(gate.BackupGateError, match="vacío"):
        gate.create_backup("laboral", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)
    assert not list((tmp_path / "backups").glob("*_deploy_backup_*"))


def test_backup_incompleto_falla(tmp_path):
    runner, _ = _runner(payload=b"CREATE TABLE t (id INT);\n")
    with pytest.raises(gate.BackupGateError, match="incompleto"):
        gate.create_backup("laboral", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)


def test_instancia_o_bd_incorrecta_falla_sin_ejecutar(tmp_path):
    runner, captured = _runner()
    with pytest.raises(gate.BackupGateError, match="instancia"):
        gate.create_backup("otra", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)
    assert "cmd" not in captured
    with pytest.raises(gate.BackupGateError, match="no corresponde"):
        gate.create_backup("ojos", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)
    assert "cmd" not in captured


def test_fallo_generacion_falla(tmp_path):
    runner, _ = _runner(code=2)
    with pytest.raises(gate.BackupGateError, match="mysqldump falló"):
        gate.create_backup("laboral", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)


def test_mysqldump_ausente_falla(tmp_path):
    runner, _ = _runner(raise_exc=FileNotFoundError("mysqldump"))
    with pytest.raises(gate.BackupGateError, match="no disponible"):
        gate.create_backup("laboral", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)


def test_integridad_checksum_falla(tmp_path):
    runner, _ = _runner()
    final = gate.create_backup(
        "laboral", "reconocimientofacial", tmp_path / "backups",
        env=_env(), runner=runner)
    dump = final / "db_snapshot.sql"
    data = dump.read_bytes().replace(b"CREATE", b"CRAPTE")
    dump.write_bytes(data)          # mismo tamaño, contenido distinto
    with pytest.raises(gate.BackupGateError, match="checksum"):
        gate.verify_backup_dir(final, "laboral", "reconocimientofacial")


def test_manifest_corrupto_falla(tmp_path):
    runner, _ = _runner()
    final = gate.create_backup(
        "laboral", "reconocimientofacial", tmp_path / "backups",
        env=_env(), runner=runner)
    with open(final / "manifest.json", "w", encoding="utf-8") as fh:
        fh.write("{no-es-json")
    with pytest.raises(gate.BackupGateError, match="manifest"):
        gate.verify_backup_dir(final, "laboral", "reconocimientofacial")


def test_manifest_no_es_objeto_falla(tmp_path):
    runner, _ = _runner()
    final = gate.create_backup(
        "laboral", "reconocimientofacial", tmp_path / "backups",
        env=_env(), runner=runner)
    with open(final / "manifest.json", "w", encoding="utf-8") as fh:
        fh.write("[]")
    with pytest.raises(gate.BackupGateError, match="manifest"):
        gate.verify_backup_dir(final, "laboral", "reconocimientofacial")


def test_manifest_bytes_invalido_falla(tmp_path):
    runner, _ = _runner()
    final = gate.create_backup(
        "laboral", "reconocimientofacial", tmp_path / "backups",
        env=_env(), runner=runner)
    manifest_path = final / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bytes"] = "no-es-numero"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(gate.BackupGateError, match="bytes inválido"):
        gate.verify_backup_dir(final, "laboral", "reconocimientofacial")


def test_interrupcion_no_publica_backup(tmp_path):
    runner, _ = _runner(raise_exc=RuntimeError("corte"))
    with pytest.raises(RuntimeError):
        gate.create_backup("laboral", "reconocimientofacial",
                           tmp_path / "backups", env=_env(), runner=runner)
    assert not list((tmp_path / "backups").glob("*_deploy_backup_*"))


def test_error_permisos_no_deja_traza_y_sale_2(tmp_path, monkeypatch, capsys):
    def deny(*args, **kwargs):
        raise PermissionError("sin permisos")

    monkeypatch.setattr(gate.tempfile, "mkdtemp", deny)
    monkeypatch.setenv("RF_DB_USER", "rf_test")
    monkeypatch.setenv("RF_DB_HOST", "db-test")
    rc = gate.main([
        "--instance", "laboral", "--db-name", "reconocimientofacial",
        "--out-root", str(tmp_path / "backups"), "--ruta", str(tmp_path),
    ])
    out = capsys.readouterr()
    assert rc == 2
    assert "ABORTADO" in out.err
    assert "Traceback" not in out.err


def test_cli_verify_only_valido(tmp_path, capsys):
    runner, _ = _runner()
    final = gate.create_backup(
        "ojos", "reconocimientofacial_ojos", tmp_path / "backups",
        env=_env(), runner=runner)
    rc = gate.main(["--instance", "ojos", "--db-name",
                    "reconocimientofacial_ojos", "--verify-only", str(final)])
    out = capsys.readouterr()
    assert rc == 0
    assert "OK verify" in out.out
    assert "super-secreto-no-log" not in out.out + out.err


def test_cli_create_backup_sin_filtrar_password(tmp_path, monkeypatch, capsys):
    runner, captured = _runner()
    monkeypatch.setattr(gate.subprocess, "run", runner)
    monkeypatch.setenv("RF_DB_USER", "rf_test")
    monkeypatch.setenv("RF_DB_HOST", "db-test")
    monkeypatch.setenv("RF_DB_PASS", "otro-secreto-cli")
    rc = gate.main([
        "--instance", "laboral", "--db-name", "reconocimientofacial",
        "--git-head", "abc", "--out-root", str(tmp_path / "backups"),
        "--ruta", str(tmp_path),
    ])
    out = capsys.readouterr()
    assert rc == 0
    assert "OK instance=laboral" in out.out
    assert "otro-secreto-cli" not in out.out + out.err
    assert "otro-secreto-cli" not in " ".join(captured["cmd"])
