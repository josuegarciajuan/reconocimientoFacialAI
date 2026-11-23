"""Reversibilidad de fusiones/backfill (F6): snapshot + journal + rollback.

Hoy las fusiones son irreversibles (`DELETE FROM personas`, `UPDATE estancias`,
`store.merge` con pop del source sin registro). Este módulo añade:

  - SNAPSHOT pre-op automático:
      * face_enc_v2.bak      (copia pickle del diccionario completo)
      * db_snapshot.sql      (mysqldump --add-drop-table de personas/estancias/fotos)
    en `motor/backups/<ts>_<op>/`.
  - JOURNAL JSONL por acción (auditoría y reversión documentada).
  - ROLLBACK (`--rollback <dir>`): restaura BD desde el dump + store desde el
    snapshot (estado completo previo) y verifica recuentos antes/después.

Regla de seguridad: los snapshots viven en motor/backups/ (gitignored);
git = código, no datos.
"""
from __future__ import annotations

import json
import os
import pickle
import subprocess
import time

from filelock import FileLock

from .env import load_env
from .diskguard import check as disk_check


# Contrato de manifest: los scripts escriben `before_counts`. Se acepta el
# alias legado `antes` SOLO al leer, para rollbacks de snapshots anteriores.
MANIFEST_BEFORE_KEY = "before_counts"
MANIFEST_LEGACY_BEFORE_KEY = "antes"
_COUNT_KEYS = ("personas", "estancias", "store_persons")


# ---------------------------------------------------------------------------
# BD vía CLI mysql/mysqldump (el venv no trae driver MySQL; patrón existente)
# ---------------------------------------------------------------------------

def _db_env(ruta: str) -> dict:
    env = load_env(ruta)
    return {
        "user": env.get("RF_DB_USER", "root"),
        "pass": env.get("RF_DB_PASS", ""),
        "host": env.get("RF_DB_HOST", "localhost"),
        "name": env.get("RF_DB_NAME", "reconocimientofacial"),
    }


def _mysql(ruta: str, sql: str) -> list[str]:
    d = _db_env(ruta)
    cmd = ["mysql", "-u", d["user"], "-p" + d["pass"], "-h", d["host"], d["name"],
           "-N", "-e", sql]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"mysql error: {out.stderr.strip()}")
    return [l for l in out.stdout.strip().splitlines() if l.strip()]


def snapshot_db(ruta: str, out_dir: str) -> str:
    """Dump restaurable (--add-drop-table) de las 3 tablas de identidad."""
    d = _db_env(ruta)
    path = os.path.join(out_dir, "db_snapshot.sql")
    tmp = path + ".tmp"
    cmd = ["mysqldump", "-u", d["user"], "-p" + d["pass"], "-h", d["host"],
           "--no-tablespaces", "--add-drop-table", "--single-transaction",
           d["name"], "personas", "estancias", "fotos"]
    # Escribir a temporal y publicar solo si mysqldump termina bien: una
    # interrupción no deja un db_snapshot.sql truncado como si fuera válido.
    with open(tmp, "w") as fh:
        subprocess.run(cmd, stdout=fh, check=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def restore_db(ruta: str, sql_path: str) -> None:
    """Restaura la BD desde el dump (DROP + CREATE + INSERT de las 3 tablas)."""
    d = _db_env(ruta)
    cmd = ["mysql", "-u", d["user"], "-p" + d["pass"], "-h", d["host"], d["name"]]
    with open(sql_path) as fh:
        subprocess.run(cmd, stdin=fh, check=True)


def count_personas(ruta: str) -> int:
    return int(_mysql(ruta, "SELECT COUNT(*) FROM personas")[0])


def count_estancias(ruta: str) -> int:
    return int(_mysql(ruta, "SELECT COUNT(*) FROM estancias")[0])


# ---------------------------------------------------------------------------
# Journal JSONL (append-only, con flock)
# ---------------------------------------------------------------------------

class Journal:
    def __init__(self, path: str):
        self.path = path

    def append(self, entry: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with FileLock(self.path + ".lock"):
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")

    def entries(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        out = []
        with FileLock(self.path + ".lock"):
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        return out


# ---------------------------------------------------------------------------
# Creación de directorios de backup
# ---------------------------------------------------------------------------

def new_backup_dir(ruta: str, op: str) -> str:
    # F20: fail-safe de disco. Si está por encima del umbral duro (95 %) NO se
    # crea el snapshot: una operación que no puede respaldarse no debe ejecutarse.
    g = disk_check(os.path.join(ruta, "motor/backups"))
    if g["level"] == "block":
        raise RuntimeError(
            f"disco lleno: {g['pct']:.1f}% usado ≥ {g['hard']:.0f}% "
            f"(libre {g['free'] / 1e9:.1f} GB); se cancela el snapshot '{op}'"
        )
    if g["level"] == "warn":
        print(f"[backup] aviso: disco al {g['pct']:.1f}% (umbral blando "
              f"{g['soft']:.0f}%)", flush=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.join(ruta, "motor/backups", f"{ts}_{op}")
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


def write_manifest(out_dir: str, **meta) -> None:
    raw = json.dumps({"ts": time.time(), **meta}, indent=2, default=str).encode("utf-8")
    atomic_write_bytes(os.path.join(out_dir, "manifest.json"), raw)


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Escritura durable y atómica (tmp + fsync + replace)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def expected_counts(manifest: dict) -> dict | None:
    """Conteos pre-operación del manifest (contrato nuevo o alias legado)."""
    if not isinstance(manifest, dict):
        return None
    for key in (MANIFEST_BEFORE_KEY, MANIFEST_LEGACY_BEFORE_KEY):
        val = manifest.get(key)
        if isinstance(val, dict):
            out = {k: val.get(k) for k in _COUNT_KEYS}
            if all(v is not None for v in out.values()):
                return out
    return None


def validate_rollback_manifest(manifest: dict, local_id: str | int) -> dict:
    """Valida el manifest antes de restaurar; devuelve los conteos esperados.

    - El `local_id` del manifest, si existe, DEBE coincidir con el argumento
      contractual. Así un rollback nunca restaura el store de otra instancia.
    - Sin conteos pre-op verificables se aborta ANTES de tocar datos: un
      rollback no verificable no se declara correcto.
    """
    expected = expected_counts(manifest)
    if expected is None:
        raise RuntimeError(
            f"manifest inconsistente: falta {MANIFEST_BEFORE_KEY} "
            f"(o legado {MANIFEST_LEGACY_BEFORE_KEY}) con "
            f"{', '.join(_COUNT_KEYS)}")
    manifest_local = manifest.get("local_id")
    if manifest_local is not None and str(manifest_local) != str(local_id):
        raise RuntimeError(
            f"manifest de otro local: backup local_id={manifest_local!r} "
            f"!= rollback local_id={local_id!r}")
    return expected


def counts_match(now: dict, expected: dict) -> bool:
    """¿Coinciden los recuentos observados con los esperados? (función pura)."""
    if not expected:
        return False
    return all(now.get(k) == expected.get(k) for k in _COUNT_KEYS)


def load_store_snapshot(backup_path: str) -> dict:
    """Lee y valida un snapshot de `face_enc_v2` sin escribir nada."""
    if not os.path.exists(backup_path):
        raise RuntimeError(f"snapshot no encontrado: {backup_path}")
    with open(backup_path, "rb") as fh:
        raw = fh.read()
    try:
        data = pickle.loads(raw)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"snapshot pickle inválido: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("persons"), dict):
        raise RuntimeError("snapshot inválido: falta el diccionario 'persons'")
    return data


def restore_store_snapshot(store_path: str, backup_path: str) -> dict:
    """Restaura `face_enc_v2` desde un snapshot, validando antes de escribir.

    La escritura es atómica: si el snapshot está corrupto o es inválido se lanza
    excepción SIN tocar el store actual. Repetir la restauración es idempotente.
    """
    data = load_store_snapshot(backup_path)
    atomic_write_bytes(store_path, pickle.dumps(data))
    return data


def verify_restore(ruta: str, store, expected: dict, journal_entries: int) -> None:
    """Verifica recuentos BD/diccionario tras el rollback contra `expected`.

    `expected` debe ser el estado PRE-op (`manifest['before_counts']`), no el
    estado actual en el momento del rollback. Un manifest sin conteos es un
    error, no un "rollback correcto".
    """
    if not expected or any(expected.get(k) is None for k in _COUNT_KEYS):
        raise RuntimeError("rollback no verificable: conteos pre-op incompletos")
    now = {"personas": count_personas(ruta),
           "estancias": count_estancias(ruta),
           "store_persons": len(store.persons())}
    ok = counts_match(now, expected)
    print(f"verificación rollback: {'OK' if ok else 'DIVERGENCIA'}")
    print(f"  esperado (pre-op): {expected}")
    print(f"  ahora            : {now}")
    print(f"  ops en journal   : {journal_entries}")
    if not ok:
        raise RuntimeError("rollback incompleto: los recuentos no coinciden")


def load_manifest(out_dir: str) -> dict:
    """Lee manifest.json del backup (metadatos + `before_counts`)."""
    p = os.path.join(out_dir, "manifest.json")
    if not os.path.exists(p):
        return {}
    try:
        with open(p) as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
