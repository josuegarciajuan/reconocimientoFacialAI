"""Trae a desarrollo la evidencia de producción y mantiene el anillo.

Se ejecuta en `liveyourdre2` (dev). No lee cámaras: copia por SSH los segmentos
que el grabador deja en producción y los va rotando.

- `pull_once`: respeta el guard de disco, rota el anillo y hace `rsync` de los
  segmentos completos borrándolos del spool de producción (`--remove-source-files`),
  de modo que `mail` (64 GB libres) nunca acumula.
- `export_db`: pide a producción un snapshot JSON de identidad/avistamientos/
  cruces con epochs (sin credenciales en la salida).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

from .config import CampaniaConfig
from .segments import dir_size_bytes, prune_older_than


def _read_env(root: str) -> dict[str, str]:
    data: dict[str, str] = {}
    path = os.path.join(root, ".env")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    for k in list(data):
        os.environ.setdefault(k, data[k])
    return data


def _prod_params(root: str) -> dict:
    env = _read_env(root)
    host = os.environ.get("RF_PROD_HOST") or env.get("RF_PROD_HOST") or ""
    return {
        "host": host,
        "user": (os.environ.get("RF_PROD_SSH_USER") or env.get("RF_PROD_SSH_USER") or "root"),
        "pass": (os.environ.get("RF_PROD_SSH_PASS") or env.get("RF_PROD_SSH_PASS") or ""),
        "port": (os.environ.get("RF_PROD_SSH_PORT") or env.get("RF_PROD_SSH_PORT") or "22"),
        "path": (os.environ.get("RF_PROD_PATH") or env.get("RF_PROD_PATH")
                 or "/root/reconocimientoFacial"),
    }


def _ssh_cmd(p: dict) -> list[str]:
    base = ["ssh", "-p", str(p["port"]), "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=20", f"{p['user']}@{p['host']}"]
    if p["pass"]:
        return ["sshpass", "-e"] + base
    return base


def _rsync_rsh(p: dict) -> str:
    rsh = f"ssh -p {p['port']} -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20"
    if p["pass"]:
        return f"sshpass -e {rsh}"
    return rsh


def ring_dir(cfg: CampaniaConfig) -> str:
    return os.path.join(cfg.data_dir, "ring")


def dev_state_file(cfg: CampaniaConfig) -> str:
    return os.path.join(cfg.data_dir, "pull_state.json")


def free_gb(path: str) -> float:
    objetivo = path
    while objetivo and not os.path.exists(objetivo):
        objetivo = os.path.dirname(objetivo)
    try:
        return shutil.disk_usage(objetivo or ".").free / (1024 ** 3)
    except OSError:
        return 0.0


def _write_state(cfg: CampaniaConfig, **kw) -> None:
    from .segments import write_json_atomic
    path = dev_state_file(cfg)
    try:
        prev = {}
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                prev = json.load(fh) or {}
    except (OSError, json.JSONDecodeError):
        prev = {}
    prev.update(kw)
    try:
        os.makedirs(cfg.data_dir, exist_ok=True)
        write_json_atomic(path, prev)
    except OSError:
        pass


def rsync_args(p: dict, src: str, dst: str, *, rsh: str | None = None) -> list[str]:
    """Argumentos de rsync que copian SOLO segmentos completos.

    `.part.avi` es el segmento en escritura: si se copia con
    `--remove-source-files`, rsync falla (rc 23) y puede borrar un fichero que
    el grabador está escribiendo. Se excluye explícitamente antes de incluirlo.
    """
    return [
        "rsync", "-a", "--remove-source-files",
        "--exclude=state.json", "--exclude=STOP",
        "--exclude=*.part.avi",
        "--include=*/",
        "--include=*.avi", "--include=*.json",
        "--exclude=*",
        "-e", rsh if rsh is not None else _rsync_rsh(p),
        src, dst,
    ]


def pull_once(cfg: CampaniaConfig, *, db: bool = True) -> dict:
    """Un ciclo de traída. Devuelve un dict con lo que ha pasado.

    Serializa con `flock`: el timer y una ejecución manual no pueden correr a la
    vez (dos rsync con --remove-source-files se pelearían por los mismos ficheros
    y devolverían rc 24 "file has vanished").
    """
    data = ring_dir(cfg)
    os.makedirs(data, exist_ok=True)
    lock_path = os.path.join(cfg.data_dir, "pull.lock")
    try:
        import fcntl
        lock = open(lock_path, "a+")
    except OSError:
        lock = None
    if lock is not None:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            return {"ok": True, "skipped": "locked"}
    p = _prod_params(cfg.root)
    if not p["host"]:
        return {"ok": False, "error": "RF_PROD_HOST no configurado"}

    libre = free_gb(data)
    if libre < float(cfg.min_free_gb):
        _write_state(cfg, ok=False, error="low_disk", free_gb=round(libre, 1))
        return {"ok": False, "error": "low_disk", "free_gb": round(libre, 1)}

    borrados = prune_older_than(data, cfg.retention_h)
    env = dict(os.environ)
    if p["pass"]:
        env["SSHPASS"] = p["pass"]
    src = f"{p['user']}@{p['host']}:{p['path'].rstrip('/')}/motor/campania/spool/"
    cmd = rsync_args(p, src, data.rstrip("/") + "/")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
    except (subprocess.SubprocessError, OSError) as exc:
        _write_state(cfg, ok=False, error=f"rsync:{exc}"[:160])
        return {"ok": False, "error": f"rsync:{exc}"[:160]}

    # Borrar en producción los directorios de cámara que hayan quedado vacíos.
    try:
        subprocess.run(
            _ssh_cmd(p) + [f"find {p['path'].rstrip('/')}/motor/campania/spool "
                           f"-type d -empty -delete 2>/dev/null || true"],
            capture_output=True, text=True, timeout=60, env=env)
    except (subprocess.SubprocessError, OSError):
        pass

    if lock is not None:
        try:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        except OSError:
            pass
    out = {
        "ok": r.returncode in (0, 24),
        "rc": r.returncode,
        "pruned_segments": len(borrados) // 2,
        "free_gb": round(free_gb(data), 1),
        "bytes": dir_size_bytes(data),
        "stderr": (r.stderr or "")[-400:],
    }
    if db:
        out["db"] = export_db(cfg, p=p)
    _write_state(cfg, **out)
    return out


def export_db(cfg: CampaniaConfig, *, p: dict | None = None) -> dict:
    """Snapshot JSON de producción (epochs, sin secretos)."""
    p = p or _prod_params(cfg.root)
    if not p["host"]:
        return {"ok": False, "error": "RF_PROD_HOST no configurado"}
    env = dict(os.environ)
    if p["pass"]:
        env["SSHPASS"] = p["pass"]
    remote = (f"cd {p['path']} && php tools/campania/export_db.php")
    try:
        r = subprocess.run(_ssh_cmd(p) + [remote], capture_output=True,
                           text=True, timeout=120, env=env)
    except (subprocess.SubprocessError, OSError) as exc:
        return {"ok": False, "error": f"ssh:{exc}"[:160]}
    if r.returncode != 0:
        return {"ok": False, "error": "export_db_failed", "stderr": (r.stderr or "")[-300:]}
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": "export_db_json", "stdout": (r.stdout or "")[:200]}
    out = os.path.join(cfg.data_dir, "db_snapshot.json")
    try:
        os.makedirs(cfg.data_dir, exist_ok=True)
        from .segments import write_json_atomic
        write_json_atomic(out, data)
    except OSError:
        pass
    return {"ok": True, "path": out, "counts": {
        "avistamientos": len(data.get("avistamientos") or []),
        "cruces": len(data.get("cruces") or []),
        "lineas": len(data.get("lineas") or []),
        "personas": len(data.get("personas") or []),
    }}
