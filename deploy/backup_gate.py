#!/usr/bin/env python3
"""Gate fail-closed de backup de BD antes de migraciones de despliegue.

Crea un dump completo de la base de la instancia, verifica que mysqldump
terminó, que el dump no está vacío/truncado y que su SHA-256 coincide con el
manifiesto. Solo entonces publica el directorio final en `motor/backups/`.

La contraseña se pasa por `MYSQL_PWD` (entorno), nunca por argv. El gate es
deliberadamente estricto: si algo falla, el llamador debe abortar ANTES de
ejecutar SQL productivo.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from motor.core.backup import atomic_write_bytes, load_manifest, write_manifest  # noqa: E402
from motor.core.env import load_env  # noqa: E402

INSTANCE_DB = {
    "laboral": "reconocimientofacial",
    "ojos": "reconocimientofacial_ojos",
}
DUMP_NAME = "db_snapshot.sql"
CHECKSUM_NAME = "db_snapshot.sql.sha256"
DUMP_COMPLETE_MARKER = b"Dump completed"


class BackupGateError(RuntimeError):
    """Error contractual del gate: el despliegue no debe aplicar SQL."""


def _setting(env: dict, file_env: dict, key: str, default: str) -> str:
    return env.get(key) or file_env.get(key) or default


def _dump_complete(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    with open(path, "rb") as fh:
        fh.seek(max(0, path.stat().st_size - 8192))
        return DUMP_COMPLETE_MARKER in fh.read()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_backup_dir(path: str | Path, instance: str, db_name: str) -> dict:
    """Valida un directorio de backup contra instancia/BD y su manifiesto."""
    p = Path(path)
    manifest = load_manifest(str(p))
    if not isinstance(manifest, dict) or not manifest:
        raise BackupGateError("manifest ausente/corrupto")
    if manifest.get("op") != "deploy_backup" or manifest.get("status") != "ok":
        raise BackupGateError("manifest no acredita un backup completado")
    if manifest.get("instance") != instance:
        raise BackupGateError("backup de otra instancia")
    if manifest.get("db_name") != db_name:
        raise BackupGateError("backup de otra base de datos")
    name = manifest.get("dump_file")
    if not name or Path(name).name != name:
        raise BackupGateError("manifest con dump_file inválido")
    dump = p / name
    if not _dump_complete(dump):
        raise BackupGateError("dump vacío o incompleto")
    size = dump.stat().st_size
    try:
        manifest_bytes = int(manifest.get("bytes", -1))
    except (TypeError, ValueError):
        raise BackupGateError("manifest con bytes inválido")
    if manifest_bytes != size:
        raise BackupGateError("tamaño del dump no coincide con manifest")
    sha = _sha256(dump)
    if manifest.get("sha256") != sha:
        raise BackupGateError("checksum del dump no coincide")
    checksum_file = p / CHECKSUM_NAME
    try:
        checksum = checksum_file.read_text(encoding="utf-8").split()[0]
    except (OSError, IndexError, UnicodeDecodeError):
        raise BackupGateError("fichero de checksum ausente/inválido")
    if checksum != sha:
        raise BackupGateError("checksum externo no coincide")
    return manifest


def create_backup(instance: str, db_name: str, out_root: str | Path,
                  git_head: str = "", ruta: str | Path = ROOT,
                  env: dict | None = None, runner=None) -> Path:
    """Crea y verifica un backup; publica el directorio solo tras validarlo."""
    expected = INSTANCE_DB.get(instance)
    if expected is None:
        raise BackupGateError(f"instancia desconocida: {instance}")
    if db_name != expected:
        raise BackupGateError(
            f"BD '{db_name}' no corresponde a instancia '{instance}' "
            f"(esperado '{expected}')")

    run_env = dict(os.environ if env is None else env)
    file_env = load_env(str(ruta))
    user = _setting(run_env, file_env, "RF_DB_USER", "root")
    host = _setting(run_env, file_env, "RF_DB_HOST", "localhost")
    password = _setting(run_env, file_env, "RF_DB_PASS", "")
    if password:
        run_env["MYSQL_PWD"] = password
    else:
        run_env.pop("MYSQL_PWD", None)

    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".deploy_backup_{instance}.",
                                dir=str(out_root)))
    try:
        dump = tmp / DUMP_NAME
        cmd = [
            "mysqldump", "-u", user, "-h", host,
            "--single-transaction", "--quick", "--no-tablespaces",
            "--add-drop-table", db_name,
        ]
        run = runner or subprocess.run
        try:
            with open(dump, "wb") as fh:
                proc = run(cmd, stdout=fh, stderr=subprocess.PIPE,
                           env=run_env, check=False)
        except FileNotFoundError as e:
            raise BackupGateError("mysqldump no disponible") from e
        if getattr(proc, "returncode", 1) != 0:
            raise BackupGateError(
                f"mysqldump falló (exit {getattr(proc, 'returncode', '?')})")
        if not _dump_complete(dump):
            raise BackupGateError("dump vacío o incompleto (sin marca de fin)")
        size = dump.stat().st_size
        sha = _sha256(dump)
        manifest = {
            "op": "deploy_backup",
            "instance": instance,
            "db_name": db_name,
            "db_host": host,
            "dump_file": DUMP_NAME,
            "bytes": size,
            "sha256": sha,
            "git_head": git_head,
            "tool": "mysqldump",
            "status": "ok",
        }
        write_manifest(str(tmp), **manifest)
        atomic_write_bytes(
            str(tmp / CHECKSUM_NAME), f"{sha}  {DUMP_NAME}\n".encode("utf-8"))
        verify_backup_dir(tmp, instance, db_name)

        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        final = out_root / f"{ts}_deploy_backup_{instance}_{os.getpid()}"
        os.replace(tmp, final)
        return final
    except BaseException:
        # Un backup incompleto nunca se publica; el directorio temporal es
        # nuestro y no contiene backups anteriores.
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backup gate de despliegue")
    ap.add_argument("--instance", required=True, choices=sorted(INSTANCE_DB))
    ap.add_argument("--db-name", required=True)
    ap.add_argument("--out-root", default=str(ROOT / "motor/backups"))
    ap.add_argument("--git-head", default="")
    ap.add_argument("--ruta", default=str(ROOT))
    ap.add_argument("--verify-only", default="",
                    help="valida un directorio ya creado y no crea otro")
    args = ap.parse_args(argv)
    try:
        if args.verify_only:
            m = verify_backup_dir(args.verify_only, args.instance, args.db_name)
            print(f"[backup-gate] OK verify instance={args.instance} "
                  f"db={args.db_name} sha256={m['sha256']}")
            return 0
        final = create_backup(
            args.instance, args.db_name, args.out_root,
            git_head=args.git_head, ruta=args.ruta)
        m = load_manifest(str(final))
        print(f"[backup-gate] OK instance={args.instance} db={args.db_name} "
              f"path={final} sha256={m.get('sha256', '')}")
        return 0
    except BackupGateError as e:
        print(f"[backup-gate] ABORTADO: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        # Permisos/espacio/interrupción de E/S: fail-closed sin traza sensible.
        print(f"[backup-gate] ABORTADO: error de E/S: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
