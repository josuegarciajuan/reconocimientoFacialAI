"""Contratos offline de preparación AR-018 (sin SSH, systemd ni producción)."""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_deploy_prod_no_expone_password_en_argv():
    script = _read("deploy/deploy_prod.sh")
    assert '"-p" "$PROD_PASS"' not in script
    assert 'sshpass" "-e"' in script
    assert "export SSHPASS=" in script


def test_deploy_prod_guarda_instancia_laboral():
    script = _read("deploy/deploy_prod.sh")
    assert "!= laboral" in script
    assert "exit 6" in script


def test_deploy_ojos_guarda_instancia_y_noop():
    script = _read("deploy/ojos/deploy_ojos.sh")
    assert '!= "ojos"' in script
    assert "exit 6" in script
    assert "sin cambios de código" in script


def test_deploy_all_real_existe():
    assert (ROOT / "deploy/ojos/deploy_all.sh").is_file()
    assert not (ROOT / "deploy/deploy_all.sh").exists()


def test_scripts_deploy_sintaxis_bash():
    for rel in ("deploy/deploy_prod.sh", "deploy/ojos/deploy_ojos.sh",
                "deploy/ojos/deploy_all.sh"):
        out = subprocess.run(["bash", "-n", str(ROOT / rel)],
                             capture_output=True, text=True)
        assert out.returncode == 0, f"{rel}: {out.stderr}"


def test_deploy_prod_gate_antes_de_sql():
    script = _read("deploy/deploy_prod.sh")
    gate = script.index("deploy/backup_gate.py")
    sql = script.index('echo "[deploy]   mysql <')
    assert gate < sql
    assert "exit 7" in script


def test_deploy_ojos_gate_antes_de_sql():
    script = _read("deploy/ojos/deploy_ojos.sh")
    gate = script.index("deploy/backup_gate.py")
    sql = script.index('echo "[ojos] aplicando migración')
    assert gate < sql
    assert "exit 7" in script


def test_backup_gate_existe_y_es_python():
    assert (ROOT / "deploy/backup_gate.py").is_file()
    out = subprocess.run(["python3", "-m", "py_compile",
                          str(ROOT / "deploy/backup_gate.py")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


def test_deploy_prod_dry_run_sale_antes_de_ssh():
    script = _read("deploy/deploy_prod.sh")
    dry = script.index('if [ "$DRY_RUN" = 1 ]')
    ssh = script.index('printf \'%s\' "$REMOTE_SCRIPT" | "${SSH[@]}"')
    assert dry < ssh


def test_deploy_ojos_noop_antes_de_gate_y_sql():
    script = _read("deploy/ojos/deploy_ojos.sh")
    noop = script.index("sin cambios de código")
    gate = script.index("deploy/backup_gate.py")
    sql = script.index('echo "[ojos] aplicando migración')
    assert noop < gate < sql
