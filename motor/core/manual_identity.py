"""Correcciones manuales de identidad desde el panel: unir y mover fotos.

Dos operaciones, una unidad cada una (snapshot + journal reversible):

  - `unir(ruta, local, dst_id, src_id)`: fusiona la persona `src` en `dst`.
    Orden: snapshot -> BD (IdentityDB.fusionar, NO borra: `src` queda
    `fusionada`) -> galería (merge_undoable + enriquecimiento desde evidencia)
    -> evidencia -> carpetas -> feedback. La persona `dst` es la que sobrevive
    (la elige el operador en el panel).

  - `mover_fotos(ruta, local, origen_id, destino_id, foto_ids)`: mueve una o
    varias fotos de `origen` a `destino` (o a una persona NUEVA si
    `destino_id=0`, creada UNA sola vez para todo el lote). En BD mueve la foto
    y su estancia (reutilizando la estancia del destino para el mismo pase si
    existe), reasigna el avistamiento, deja historial + evento de auditoría y
    crea la restricción `nunca_unir` entre origen y destino. En la galería usa
    `provenance.move_foto` (proveniencia exacta, respaldo coseno/re-embed).

  - `deshacer(ruta, local, backup)`: invierte la última operación manual de una
    copia de `motor/backups/<ts>_<op>/` usando su journal (galería, BD,
    evidencia y carpetas). Nada se borra de forma definitiva.

Los fallos a mitad de operación se compensan con la misma información del
journal (`_deshacer_*_entry`), de modo que el panel nunca deja BD y galería
desincronizadas sin avisar.
"""
from __future__ import annotations

import base64
import json
import os
import pickle
import re
import secrets
import shutil
import string
import subprocess
import sys
import time
import uuid

from motor.core.backup import Journal, _db_env, _mysql, new_backup_dir, snapshot_db, write_manifest
from motor.core.config import Config
from motor.core.identity_db import _q
from motor.core.store import FaceStore

_ALFABETO_COD = string.ascii_letters + string.digits
_BACKUP_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_OPS = ("unir_manual", "mover_manual")


# ---------------------------------------------------------------------------
# Helpers de BD (mysql CLI del proyecto, patrón de motor/core/backup.py)
# ---------------------------------------------------------------------------

def _dicts(ruta: str, sql: str) -> list[dict]:
    """SELECT con cabecera -> lista de dicts (valores str; NULL -> None)."""
    d = _db_env(ruta)
    cmd = ["mysql", "-u", d["user"], "-p" + d["pass"], "-h", d["host"], d["name"],
           "--batch", "--raw", "-e", sql]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"mysql error: {out.stderr.strip()}")
    lines = out.stdout.splitlines()
    if not lines:
        return []
    header = lines[0].split("\t")
    rows: list[dict] = []
    for ln in lines[1:]:
        vals = ln.split("\t")
        row = {}
        for i, col in enumerate(header):
            v = vals[i] if i < len(vals) else ""
            row[col] = None if v == "NULL" else v
        rows.append(row)
    return rows


def _script(ruta: str, sql: str) -> list[str]:
    """Ejecuta un script multi-sentencia en UNA conexión y devuelve sus líneas."""
    return _mysql(ruta, sql)


def _tabla_existe(ruta: str, tabla: str) -> bool:
    try:
        return bool(_dicts(ruta, f"SHOW TABLES LIKE '{tabla}'"))
    except Exception:  # noqa: BLE001
        return False


def _persona(ruta: str, pid: int) -> dict | None:
    try:
        rows = _dicts(
            ruta,
            "SELECT id, cod_interno, nombre, estado, fusionada_en, local_id "
            f"FROM personas WHERE id = {int(pid)} LIMIT 1")
    except Exception:  # noqa: BLE001
        return None
    return rows[0] if rows else None


def _mismo_local(row: dict, local_id) -> bool:
    val = str(row.get("local_id") or "").strip()
    return val == "" or val == str(local_id)


def _nuevo_codigo(ruta: str) -> str:
    while True:
        cod = "".join(secrets.choice(_ALFABETO_COD) for _ in range(25))
        rows = _dicts(ruta, f"SELECT id FROM personas WHERE cod_interno = {_q(cod)} LIMIT 1")
        if not rows:
            return cod


def _tiene_nunca_unir(ruta: str, local_id, a_id: int, b_id: int) -> bool:
    try:
        lo, hi = sorted((int(a_id), int(b_id)))
        rows = _dicts(
            ruta,
            "SELECT id FROM restricciones_identidad WHERE tipo = 'nunca_unir' "
            f"AND a_tipo = 'persona' AND b_tipo = 'persona' AND a_id = {lo} AND b_id = {hi} "
            "LIMIT 1")
        return bool(rows)
    except Exception:  # noqa: BLE001 — sin tabla de restricciones no hay veto
        return False


def _fila_tabla(ruta: str, tabla: str, row_id: int) -> dict | None:
    try:
        rows = _dicts(ruta, f"SELECT * FROM {tabla} WHERE id = {int(row_id)} LIMIT 1")
    except Exception:  # noqa: BLE001
        return None
    return rows[0] if rows else None


def _insert_row_sql(tabla: str, row: dict) -> str:
    cols = list(row.keys())
    vals = []
    for c in cols:
        v = row.get(c)
        vals.append("NULL" if v is None else _q(str(v)))
    return (f"INSERT IGNORE INTO {tabla} (" + ", ".join(cols) + ") VALUES ("
            + ", ".join(vals) + ");")


# ---------------------------------------------------------------------------
# Helpers de store / pickles
# ---------------------------------------------------------------------------

def _cfg(ruta: str) -> Config:
    try:
        return Config.from_env(ruta)
    except Exception:  # noqa: BLE001
        return Config()


def _make_store(ruta: str, local_id, cfg: Config) -> FaceStore:
    return FaceStore(
        os.path.join(ruta, "motor/bbdd_reconocimiento", str(local_id), "face_enc_v2"),
        max_per_person=cfg.max_encodings_per_person)


def _b64pickle(obj) -> str | None:
    if obj is None:
        return None
    return base64.b64encode(pickle.dumps(obj)).decode("ascii")


def _unb64pickle(text) -> object:
    if not text:
        return None
    if isinstance(text, str):
        return pickle.loads(base64.b64decode(text))
    return text


def _log_stderr(*args) -> None:
    print(*args, file=sys.stderr, flush=True)


def _ev_key(row: dict):
    try:
        from motor.core.identity_evidence import _entry_key
        return _entry_key(row)
    except Exception:  # noqa: BLE001
        return None


def _editar_evidencia(ruta: str, local_id, fn) -> bool:
    """Lee-modifica-escribe el ledger de evidencia con flock (atómico)."""
    from motor.consolidar_nacidos import _evidence_path
    path = _evidence_path(str(ruta), str(local_id))
    if not os.path.isfile(path):
        return False
    try:
        from filelock import FileLock
        lock = FileLock(path + ".lock", timeout=10)
    except Exception:  # noqa: BLE001
        lock = None
    try:
        if lock is not None:
            lock.acquire()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            persons = data.get("persons") if isinstance(data, dict) else None
            if not isinstance(persons, dict):
                return False
            fn(persons)
            tmp = f"{path}.{os.getpid()}.im.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        finally:
            if lock is not None:
                lock.release()
        try:
            import motor.consolidar_nacidos as _cons
            _cons._EVIDENCE_CACHE.clear()
        except Exception:  # noqa: BLE001
            pass
        return True
    except Exception:  # noqa: BLE001
        return False


def _quitar_evidencia(ruta: str, local_id, dst_cod: str, rows: list[dict]) -> int:
    """Quita de `dst` las filas copiadas desde `src` (respeta duplicados previos)."""
    if not rows:
        return 0
    from collections import Counter
    counts: Counter = Counter()
    for r in rows:
        k = _ev_key(r)
        if k is not None:
            counts[k] += 1
    if not counts:
        return 0
    removed = [0]

    def fn(persons: dict) -> None:
        target = persons.get(dst_cod)
        if not isinstance(target, list):
            return
        out = list(target)
        for key, n in counts.items():
            idx = [i for i, r in enumerate(out) if _ev_key(r) == key]
            # `_merge_evidence` añade al final: se quitan las últimas n.
            for i in reversed(idx[-n:]):
                if i < len(out):
                    out.pop(i)
                    removed[0] += 1
        persons[dst_cod] = out

    _editar_evidencia(ruta, local_id, fn)
    return removed[0]


def _restaurar_evidencia(ruta: str, local_id, src_cod: str, rows: list[dict]) -> int:
    if not rows:
        return 0
    try:
        from motor.consolidar_nacidos import _restore_evidence
        return int(_restore_evidence(ruta, str(local_id), src_cod, rows) or 0)
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------------------
# Carpetas de fotos de display / portraits (mismo criterio que _merge_folders)
# ---------------------------------------------------------------------------

def _mover_carpetas(ruta: str, local_id, src_cod: str, dst_cod: str) -> list[list[str]]:
    moved: list[list[str]] = []
    pares: list[tuple[str, str]] = []
    base = os.path.join(ruta, "motor/caras", str(local_id))
    if os.path.isdir(base):
        for cam in sorted(os.listdir(base)):
            sdir = os.path.join(base, cam, src_cod)
            if os.path.isdir(sdir):
                pares.append((sdir, os.path.join(base, cam, dst_cod)))
    portraits_src = os.path.join(ruta, "motor/portraits", str(local_id), src_cod)
    if os.path.isdir(portraits_src):
        pares.append((portraits_src, os.path.join(ruta, "motor/portraits", str(local_id), dst_cod)))
    for sdir, ddir in pares:
        try:
            os.makedirs(ddir, exist_ok=True)
        except OSError:
            continue
        for nombre in sorted(os.listdir(sdir)):
            sp = os.path.join(sdir, nombre)
            dp = os.path.join(ddir, nombre)
            if os.path.exists(dp):
                continue
            try:
                shutil.move(sp, dp)
                moved.append([os.path.relpath(sp, ruta), os.path.relpath(dp, ruta)])
            except OSError:
                continue
        try:
            os.rmdir(sdir)
        except OSError:
            pass
    return moved


def _devolver_carpetas(ruta: str, moved: list[list[str]]) -> int:
    restored = 0
    for src_rel, dst_rel in reversed(moved or []):
        sp = os.path.join(ruta, src_rel)
        dp = os.path.join(ruta, dst_rel)
        if os.path.exists(dp) and not os.path.exists(sp):
            try:
                os.makedirs(os.path.dirname(sp), exist_ok=True)
                shutil.move(dp, sp)
                restored += 1
            except OSError:
                continue
    return restored


# ---------------------------------------------------------------------------
# UNIR (la persona destino sobrevive; la origen queda `fusionada`)
# ---------------------------------------------------------------------------

def unir(ruta: str, local_id, dst_id: int, src_id: int, *,
         forzar: bool = False, actor: str = "humano") -> dict:
    dst_id, src_id = int(dst_id), int(src_id)
    dst = _persona(ruta, dst_id)
    src = _persona(ruta, src_id)
    if not dst:
        return {"ok": False, "error": "La persona que se queda no existe."}
    if not src:
        return {"ok": False, "error": "La persona que se une no existe."}
    if not _mismo_local(dst, local_id) or not _mismo_local(src, local_id):
        return {"ok": False, "error": "Las personas no pertenecen a este local."}
    if dst_id == src_id:
        return {"ok": False, "error": "Son la misma persona."}
    if str(dst.get("estado") or "") == "fusionada":
        return {"ok": False, "error": "La persona que se queda ya está fusionada."}
    if str(src.get("estado") or "") == "fusionada":
        return {"ok": False, "error": "La persona que se une ya está fusionada."}
    dst_cod = str(dst.get("cod_interno") or "").strip()
    src_cod = str(src.get("cod_interno") or "").strip()
    if not dst_cod or not src_cod:
        return {"ok": False, "error": "Alguna persona no tiene código interno."}
    if dst_cod == src_cod:
        return {"ok": False, "error": "Las dos personas comparten código interno."}

    restriccion_previa = _tiene_nunca_unir(ruta, local_id, dst_id, src_id)
    if restriccion_previa and not forzar:
        return {"ok": False, "codigo": "nunca_unir",
                "error": "Existe una restricción nunca_unir entre ambas personas. "
                         "Confirma para forzar la unión."}

    cfg = _cfg(ruta)
    store = _make_store(ruta, local_id, cfg)
    try:
        out_dir = new_backup_dir(ruta, "unir_manual")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo preparar la copia de seguridad: {exc}"}
    store.save_snapshot_bytes(os.path.join(out_dir, "face_enc_v2.bak"))
    try:
        snapshot_db(ruta, out_dir)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo guardar el snapshot de BD: {exc}"}

    dst_before = store.person(dst_cod)
    src_before = store.person(src_cod)

    try:
        avist_prev = [[int(r["id"]), str(r.get("estado") or "asignado")]
                      for r in _dicts(ruta, "SELECT id, estado FROM avistamientos "
                                            f"WHERE persona_id = {src_id}")]
        estancias_prev = [int(r["id"]) for r in _dicts(
            ruta, f"SELECT id FROM estancias WHERE persona_id = {src_id}")]
        try:
            restricciones_prev = _dicts(
                ruta,
                "SELECT id, local_id, tipo, a_tipo, a_id, b_tipo, b_id, origen, fuerza "
                "FROM restricciones_identidad WHERE "
                f"(a_tipo = 'persona' AND a_id = {src_id}) OR "
                f"(b_tipo = 'persona' AND b_id = {src_id})")
        except Exception:  # noqa: BLE001
            restricciones_prev = []
        try:
            cruces_prev = [int(r["id"]) for r in _dicts(
                ruta, f"SELECT id FROM cruces_lineas WHERE persona_id = {src_id}")]
        except Exception:  # noqa: BLE001
            cruces_prev = []
        fotos_src = int((_dicts(
            ruta,
            "SELECT COUNT(*) AS n FROM fotos f JOIN estancias e ON e.id = f.estancia_id "
            f"WHERE e.persona_id = {src_id}") or [{"n": "0"}])[0].get("n") or 0)
        try:
            _crows = _dicts(
                ruta, f"SELECT confirmada_en FROM personas WHERE id = {dst_id} LIMIT 1")
            dst_confirmada_en = _crows[0].get("confirmada_en") if _crows else None
        except Exception:  # noqa: BLE001
            dst_confirmada_en = None
        from motor.consolidar_nacidos import _evidence_rows
        src_evidence = [dict(r) for r in _evidence_rows(ruta, str(local_id), src_cod)]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo leer el estado previo: {exc}"}

    entry = {
        "op": "unir_manual", "ts": time.time(), "local_id": str(local_id),
        "actor": actor,
        "dst_id": dst_id, "src_id": src_id, "dst_cod": dst_cod, "src_cod": src_cod,
        "dst_estado": str(dst.get("estado") or "confirmada"),
        "src_estado": str(src.get("estado") or "confirmada"),
        "dst_confirmada_en": dst_confirmada_en,
        "src_person": _b64pickle(src_before), "dst_person": _b64pickle(dst_before),
        "avistamientos": avist_prev, "estancias": estancias_prev,
        "restricciones": restricciones_prev, "cruces": cruces_prev,
        "src_evidence": src_evidence, "folders": [],
        "forzado": bool(restriccion_previa and forzar),
        "restriccion_previa": bool(restriccion_previa),
        "encodings_moved": 0, "gallery_added": 0, "evidence_moved": 0,
        "encodings_dst_before": 0, "encodings_net": 0, "encodings_dropped": 0,
        "fotos": fotos_src,
        "snapshot": "face_enc_v2.bak", "db_snapshot": "db_snapshot.sql",
    }

    try:
        from motor.core.identity_db import IdentityDB, mysql_runner
        db = IdentityDB(mysql_runner(ruta))
        res_bd = db.fusionar(src_id, dst_id, fuente="humano")
        if cruces_prev:
            _script(ruta, "UPDATE cruces_lineas SET persona_id = "
                          f"{dst_id} WHERE persona_id = {src_id};")
        entry["bd"] = "ok"
        entry["bd_movidos"] = res_bd
    except Exception as exc:  # noqa: BLE001
        entry["bd"] = f"error: {exc}"
        try:
            _deshacer_bd_unir(ruta, entry)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": f"No se pudo fusionar en la BD: {exc}"}

    try:
        entry["encodings_dst_before"] = int(store.count(dst_cod))
        merged = store.merge_undoable(dst_cod, src_cod)
        entry["encodings_moved"] = int(merged.get("encodings_moved", 0) or 0)
        if src_evidence:
            from motor.consolidar_nacidos import _enrich_gallery_from_evidence
            entry["gallery_added"] = int(_enrich_gallery_from_evidence(
                cfg, store, src_evidence, dst_cod, log=_log_stderr) or 0)
        enc_after = int(store.count(dst_cod))
        entry["encodings_net"] = enc_after - entry["encodings_dst_before"]
        # Lo que `_prune` (outliers/cap) descarta tras mover: informar del neto
        entry["encodings_dropped"] = max(
            0, entry["encodings_moved"] + entry["gallery_added"] - entry["encodings_net"])
        from motor.consolidar_nacidos import _merge_evidence
        entry["evidence_moved"] = int(_merge_evidence(
            ruta, str(local_id), src_cod, dst_cod) or 0)
        entry["folders"] = _mover_carpetas(ruta, local_id, src_cod, dst_cod)
    except Exception as exc:  # noqa: BLE001
        # BD ya fusionada: se compensa todo con la información del journal.
        try:
            _deshacer_unir_entry(ruta, local_id, store, entry)
            journal = Journal(os.path.join(out_dir, "journal.jsonl"))
            journal.append({**entry, "compensado": True, "error": str(exc)})
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False,
                "error": f"Fusionada la BD pero falló la galería ({exc}); se ha revertido."}

    if cfg.feedback_enabled:
        try:
            from motor.core.feedback import FeedbackCollector
            FeedbackCollector(ruta, str(local_id), enabled=True).label_merge(dst_cod, src_cod)
        except Exception:  # noqa: BLE001 — el feedback no puede tumbar la operación
            pass

    journal = Journal(os.path.join(out_dir, "journal.jsonl"))
    write_manifest(out_dir, op="unir_manual", local_id=str(local_id),
                   dst=dst_cod, src=src_cod)
    journal.append(entry)

    return {
        "ok": True, "op": "unir_manual",
        "backup": os.path.basename(out_dir),
        "dst_id": dst_id, "src_id": src_id,
        "dst_cod": dst_cod, "src_cod": src_cod,
        "dst_label": str(dst.get("nombre") or dst_cod),
        "encodings_moved": entry["encodings_moved"],
        "gallery_added": entry["gallery_added"],
        "encodings_net": entry.get("encodings_net", 0),
        "encodings_dropped": entry.get("encodings_dropped", 0),
        "evidence_moved": entry["evidence_moved"],
        "fotos": entry["fotos"],
        "estancias": len(estancias_prev),
        "avistamientos": len(avist_prev),
    }


def _deshacer_bd_unir(ruta: str, entry: dict) -> None:
    """Restaura en BD el estado previo a la unión (usa el journal)."""
    src_id = int(entry["src_id"])
    dst_id = int(entry["dst_id"])
    stmts = ["START TRANSACTION;"]
    for av in entry.get("avistamientos") or []:
        try:
            aid, estado = int(av[0]), str(av[1] or "asignado")
        except Exception:  # noqa: BLE001
            continue
        stmts.append("UPDATE avistamientos SET persona_id = "
                     f"{src_id}, estado = {_q(estado)} WHERE id = {aid};")
    ests = [int(x) for x in (entry.get("estancias") or [])]
    if ests:
        stmts.append("UPDATE estancias SET persona_id = "
                     f"{src_id} WHERE id IN ({', '.join(str(x) for x in ests)});")
    stmts.append("UPDATE personas SET estado = "
                 f"{_q(entry.get('src_estado') or 'confirmada')}, fusionada_en = NULL "
                 f"WHERE id = {src_id};")
    extra_confirm = ""
    if "dst_confirmada_en" in entry:
        val = entry.get("dst_confirmada_en")
        extra_confirm = (f", confirmada_en = {_q(str(val))}" if val
                         else ", confirmada_en = NULL")
    stmts.append("UPDATE personas SET estado = "
                 f"{_q(entry.get('dst_estado') or 'confirmada')}, fusionada_en = NULL"
                 f"{extra_confirm} WHERE id = {dst_id};")
    cruces = [int(x) for x in (entry.get("cruces") or [])]
    if cruces:
        stmts.append("UPDATE cruces_lineas SET persona_id = "
                     f"{src_id} WHERE id IN ({', '.join(str(x) for x in cruces)});")
    restricciones = entry.get("restricciones") or []
    if restricciones:
        ids = [int(r["id"]) for r in restricciones if r.get("id") is not None]
        if ids:
            stmts.append("DELETE FROM restricciones_identidad WHERE id IN ("
                         + ", ".join(str(x) for x in ids) + ");")
        for r in restricciones:
            cols = ("id, local_id, tipo, a_tipo, a_id, b_tipo, b_id, origen, fuerza")
            vals = []
            for key in ("id", "local_id", "tipo", "a_tipo", "a_id",
                        "b_tipo", "b_id", "origen", "fuerza"):
                v = r.get(key)
                vals.append("NULL" if v is None else _q(str(v)))
            stmts.append("INSERT IGNORE INTO restricciones_identidad ("
                         + cols + ") VALUES (" + ", ".join(vals) + ");")
    stmts.append("COMMIT;")
    _script(ruta, "\n".join(stmts))


def _deshacer_unir_entry(ruta: str, local_id, store: FaceStore, entry: dict) -> dict:
    """Invierte una unión completa: BD, galería, evidencia y carpetas."""
    try:
        _deshacer_bd_unir(ruta, entry)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"no se pudo revertir la BD: {exc}"}
    try:
        store.restore_person(str(entry["src_cod"]), _unb64pickle(entry.get("src_person")))
        store.restore_person(str(entry["dst_cod"]), _unb64pickle(entry.get("dst_person")))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"BD revertida pero no la galería: {exc}"}
    rows = entry.get("src_evidence") or []
    _quitar_evidencia(ruta, local_id, str(entry["dst_cod"]), rows)
    _restaurar_evidencia(ruta, local_id, str(entry["src_cod"]), rows)
    _devolver_carpetas(ruta, entry.get("folders") or [])
    return {"ok": True, "tipo": "unir", "restaurado": True}


# ---------------------------------------------------------------------------
# MOVER FOTOS (origen -> destino o persona nueva creada una sola vez)
# ---------------------------------------------------------------------------

def _planificar_estancias(fotos: list[dict], dest_est: list[dict]) -> list[dict]:
    """Para cada foto decide la estancia destino (reutiliza o crea nueva).

    Las estancias nuevas se anotan como entradas virtuales en `dest_est`
    (`id=None`, `slot=k`) para que varias fotos del mismo pase/cámara-rango
    compartan UNA sola estancia nueva en vez de crear una por foto.
    """
    plan: list[dict] = []
    for r in fotos:
        fid = int(r["id"])
        av = str(r.get("avistamiento_id") or "").strip()
        if not av or av == "NULL":
            av = str(r.get("est_avist") or "").strip()
        avist = int(av) if av and av != "NULL" else 0
        cam = str(r["camara_id"])
        fi = str(r["fecha_ini"] or "")
        ff = str(r["fecha_fin"] or "")
        target = None
        if avist:
            for de in dest_est:
                if str(de.get("avistamiento_id") or "").strip() == str(avist):
                    target = de
                    break
        if target is None:
            for de in dest_est:
                if str(de.get("camara_id")) == cam and str(de.get("fecha_ini") or "") <= ff \
                        and str(de.get("fecha_fin") or "") >= fi:
                    target = de
                    break
        if target is not None:
            # actualizar el rango de la estancia destino para cubrir la foto
            if fi and (not target.get("fecha_ini") or fi < str(target["fecha_ini"])):
                target["fecha_ini"] = fi
            if ff and (not target.get("fecha_fin") or ff > str(target["fecha_fin"])):
                target["fecha_fin"] = ff
            if target.get("id") is not None:
                plan.append({"foto": fid, "estancia": int(target["id"]), "nueva": False,
                             "avist": avist, "cam": cam, "fi": fi, "ff": ff})
            else:
                plan.append({"foto": fid, "estancia": None, "nueva": True,
                             "slot": int(target.get("slot", 0)),
                             "avist": avist, "cam": cam, "fi": fi, "ff": ff})
        else:
            slot = len([de for de in dest_est if de.get("slot") is not None])
            dest_est.append({"id": None, "slot": slot, "camara_id": cam,
                             "fecha_ini": fi, "fecha_fin": ff,
                             "avistamiento_id": avist or None})
            notif = str(r.get("notificacion_vista") or "0").strip() or "0"
            plan.append({"foto": fid, "estancia": None, "nueva": True, "slot": slot,
                         "avist": avist, "cam": cam, "fi": fi, "ff": ff,
                         "notif": notif,
                         "avist_antes": (int(r["avistamiento_id"])
                                         if str(r.get("avistamiento_id") or "").strip()
                                         not in ("", "NULL") else None)})
    return plan


def mover_fotos(ruta: str, local_id, origen_id: int, destino_id: int,
                foto_ids, *, actor: str = "humano") -> dict:
    origen_id = int(origen_id)
    destino_id = int(destino_id)
    try:
        foto_ids = [int(x) for x in foto_ids if str(x).strip().isdigit() and int(x) > 0]
    except Exception:  # noqa: BLE001
        foto_ids = []
    if not foto_ids:
        return {"ok": False, "error": "Selecciona al menos una foto."}

    origen = _persona(ruta, origen_id)
    if not origen or not _mismo_local(origen, local_id):
        return {"ok": False, "error": "La persona de origen no existe en este local."}
    if str(origen.get("estado") or "") == "fusionada":
        return {"ok": False, "error": "La persona de origen ya está fusionada."}
    origen_cod = str(origen.get("cod_interno") or "").strip()
    if not origen_cod:
        return {"ok": False, "error": "La persona de origen no tiene código interno."}

    nueva = destino_id <= 0
    if not nueva:
        if destino_id == origen_id:
            return {"ok": False, "error": "El destino es la misma persona que el origen."}
        destino = _persona(ruta, destino_id)
        if not destino or not _mismo_local(destino, local_id):
            return {"ok": False, "error": "La persona de destino no existe en este local."}
        if str(destino.get("estado") or "") == "fusionada":
            return {"ok": False, "error": "La persona de destino ya está fusionada."}
        destino_cod = str(destino.get("cod_interno") or "").strip()
        if not destino_cod:
            return {"ok": False, "error": "La persona de destino no tiene código interno."}
    else:
        destino_cod = _nuevo_codigo(ruta)

    try:
        fotos = _dicts(
            ruta,
            "SELECT f.id, f.estancia_id, f.avistamiento_id, e.persona_id, e.camara_id, "
            "e.fecha_ini, e.fecha_fin, e.notificacion_vista, "
            "e.avistamiento_id AS est_avist "
            "FROM fotos f JOIN estancias e ON e.id = f.estancia_id "
            f"WHERE f.id IN ({', '.join(str(x) for x in foto_ids)})")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudieron leer las fotos: {exc}"}
    by_id = {int(r["id"]): r for r in fotos}
    faltan = [f for f in foto_ids if f not in by_id]
    ajenas = [f for f in foto_ids if f in by_id
              and int(by_id[f]["persona_id"]) != origen_id]
    if faltan or ajenas:
        return {"ok": False, "error": "Algunas fotos no pertenecen a esta persona o no existen."}

    cfg = _cfg(ruta)
    store = _make_store(ruta, local_id, cfg)
    try:
        out_dir = new_backup_dir(ruta, "mover_manual")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo preparar la copia de seguridad: {exc}"}
    store.save_snapshot_bytes(os.path.join(out_dir, "face_enc_v2.bak"))
    try:
        snapshot_db(ruta, out_dir)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo guardar el snapshot de BD: {exc}"}

    origen_before = store.person(origen_cod)
    destino_before = None if nueva else store.person(destino_cod)

    try:
        dest_est = [] if nueva else _dicts(
            ruta,
            "SELECT id, camara_id, fecha_ini, fecha_fin, avistamiento_id "
            f"FROM estancias WHERE persona_id = {destino_id}")
        estancias_src_ids = sorted({int(r["estancia_id"]) for r in fotos})
        estancias_src_rows = {}
        if estancias_src_ids:
            for r in _dicts(ruta, "SELECT * FROM estancias WHERE id IN ("
                                  + ", ".join(str(x) for x in estancias_src_ids) + ")"):
                estancias_src_rows[int(r["id"])] = r
        plan = _planificar_estancias([by_id[f] for f in foto_ids], dest_est)
        avistados = sorted({p["avist"] for p in plan if p["avist"]})
        avist_prev = []
        for av in avistados:
            rows = _dicts(ruta, f"SELECT id, persona_id, estado FROM avistamientos WHERE id = {av}")
            if rows:
                r0 = rows[0]
                pid_antes = r0.get("persona_id")
                avist_prev.append({
                    "id": av,
                    "persona_antes": int(pid_antes) if str(pid_antes or "").strip()
                    not in ("", "NULL") else None,
                    "estado_antes": str(r0.get("estado") or "asignado"),
                })
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo planificar el movimiento: {exc}"}

    hay_eventos = _tabla_existe(ruta, "foto_audit_events")
    hay_hist = _tabla_existe(ruta, "asignaciones_historial")
    hay_restr = _tabla_existe(ruta, "restricciones_identidad")
    restriccion_creada = False
    if hay_restr:
        if nueva:
            restriccion_creada = True
        elif not _tiene_nunca_unir(ruta, local_id, origen_id, destino_id):
            restriccion_creada = True

    # --- script transaccional de BD (una sola conexión) ---
    stmts = ["START TRANSACTION;"]
    if nueva:
        stmts.append(
            "INSERT INTO personas (local_id, cod_interno, estado, confirmada_en) VALUES ("
            f"{_q(str(local_id))}, {_q(destino_cod)}, 'confirmada', NOW());")
        stmts.append("SET @rf_dst := LAST_INSERT_ID();")
    else:
        stmts.append(f"SET @rf_dst := {destino_id};")
    for de in dest_est:
        if de.get("id") is None:
            continue
        fi = str(de.get("fecha_ini") or "")
        ff = str(de.get("fecha_fin") or "")
        if fi or ff:
            stmts.append("UPDATE estancias SET "
                         f"fecha_ini = LEAST(fecha_ini, {_q(fi)}), "
                         f"fecha_fin = GREATEST(fecha_fin, {_q(ff)}) "
                         f"WHERE id = {int(de['id'])};")
    slots: dict[int, str] = {}
    for p in plan:
        if p["nueva"]:
            slot = int(p.get("slot", 0))
            var = slots.get(slot)
            if var is None:
                var = f"@rf_est{slot}"
                slots[slot] = var
                avist_sql = str(p["avist"]) if p["avist"] else "NULL"
                stmts.append(
                    "INSERT INTO estancias (persona_id, camara_id, fecha_ini, fecha_fin, "
                    "notificacion_vista, avistamiento_id) VALUES ("
                    f"@rf_dst, {_q(p['cam'])}, {_q(p['fi'])}, {_q(p['ff'])}, "
                    f"{int(p.get('notif') or 0)}, {avist_sql});")
                stmts.append(f"SET {var} := LAST_INSERT_ID();")
                stmts.append(f"SELECT CONCAT('rf_est{slot}:', {var});")
            set_av = f", avistamiento_id = {p['avist']}" if p["avist"] else ""
            stmts.append(f"UPDATE fotos SET estancia_id = {var}{set_av} "
                         f"WHERE id = {int(p['foto'])};")
        else:
            set_av = f", avistamiento_id = {p['avist']}" if p["avist"] else ""
            stmts.append(f"UPDATE fotos SET estancia_id = {int(p['estancia'])}{set_av} "
                         f"WHERE id = {int(p['foto'])};")
    for av in avistados:
        stmts.append("UPDATE avistamientos SET persona_id = @rf_dst, "
                     f"estado = 'asignado' WHERE id = {av};")
        if hay_hist:
            detalle = json.dumps({
                "op": "mover_foto",
                "fotos": [p["foto"] for p in plan if p["avist"] == av],
                "origen": origen_id,
                "destino": (destino_id if not nueva else 0),
            }, ensure_ascii=False)
            stmts.append(
                "INSERT INTO asignaciones_historial (avistamiento_id, persona_antes, "
                "persona_despues, fuente, score, detalle) VALUES ("
                f"{av}, {origen_id}, @rf_dst, 'humano', NULL, {_q(detalle[:250])});")
    if hay_eventos:
        for fid in foto_ids:
            cam = str(by_id[fid]["camara_id"])
            key = f"move:{fid}:{uuid.uuid4().hex}"
            stmts.append(
                "INSERT IGNORE INTO foto_audit_events (foto_id, event_key, event_type, "
                "camera_id, from_person_code, to_person_code) VALUES ("
                f"{fid}, {_q(key)}, 'move', {_q(cam)}, {_q(origen_cod)}, "
                f"{_q(destino_cod)});")
    if restriccion_creada and hay_restr:
        stmts.append(
            "INSERT IGNORE INTO restricciones_identidad (local_id, tipo, a_tipo, a_id, "
            "b_tipo, b_id, origen, fuerza) VALUES ("
            f"{_q(str(local_id))}, 'nunca_unir', 'persona', "
            f"LEAST({origen_id}, @rf_dst), 'persona', GREATEST({origen_id}, @rf_dst), "
            "'humano', 'dura');")
    for eid in estancias_src_ids:
        stmts.append("DELETE FROM estancias WHERE id = "
                     f"{int(eid)} AND NOT EXISTS (SELECT 1 FROM fotos WHERE estancia_id = {int(eid)});")
    stmts.append("COMMIT;")
    stmts.append("SELECT CONCAT('rf_dst:', @rf_dst);")

    try:
        salida = _script(ruta, "\n".join(stmts))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"No se pudo mover en la BD: {exc}"}

    destino_id_final = destino_id
    ids_por_slot: dict[int, int] = {}
    for ln in salida:
        if ln.startswith("rf_dst:"):
            try:
                destino_id_final = int(ln.split(":", 1)[1])
            except ValueError:
                pass
            continue
        m = re.match(r"^rf_est(\d+):(\d+)$", str(ln).strip())
        if m:
            ids_por_slot[int(m.group(1))] = int(m.group(2))
    if nueva and destino_id_final <= 0:
        return {"ok": False, "error": "No se pudo crear la persona nueva."}
    # asignar los ids de las estancias creadas (por slot compartido)
    for p in plan:
        if p["nueva"]:
            slot = int(p.get("slot", 0))
            if slot in ids_por_slot:
                p["estancia"] = ids_por_slot[slot]
    try:
        presentes = {int(r["id"]) for r in _dicts(
            ruta, "SELECT id FROM estancias WHERE id IN ("
                  + ", ".join(str(x) for x in estancias_src_ids) + ")")} if estancias_src_ids else set()
    except Exception:  # noqa: BLE001
        presentes = set()
    estancias_eliminadas = [estancias_src_rows[i] for i in estancias_src_ids
                            if i not in presentes and i in estancias_src_rows]
    estancias_creadas = sorted({int(p["estancia"]) for p in plan
                                if p["nueva"] and p.get("estancia")})

    entry = {
        "op": "mover_manual", "ts": time.time(), "local_id": str(local_id),
        "actor": actor,
        "origen_id": origen_id, "origen_cod": origen_cod,
        "destino_id": int(destino_id_final), "destino_cod": destino_cod,
        "nueva_persona": bool(nueva),
        "origen_person": _b64pickle(origen_before),
        "destino_person": _b64pickle(destino_before),
        "fotos": [{
            "id": p["foto"],
            "estancia_antes": int(by_id[p["foto"]]["estancia_id"]),
            "estancia_despues": p.get("estancia"),
            "avist_antes": (int(by_id[p["foto"]]["avistamiento_id"])
                            if str(by_id[p["foto"]].get("avistamiento_id") or "").strip()
                            not in ("", "NULL") else None),
        } for p in plan],
        "estancias_creadas": estancias_creadas,
        "estancias_eliminadas": estancias_eliminadas,
        "avistamientos": avist_prev,
        "restriccion_creada": bool(restriccion_creada),
    }

    # --- galería: proveniencia exacta por foto ---
    moved_total = 0
    labels = []
    try:
        from motor.core.provenance import move_foto
        for fid in foto_ids:
            res = move_foto(store, ruta, cfg, fid, origen_cod, destino_cod)
            moved_total += int(res.get("moved") or 0)
            if res.get("label_emb") is not None:
                labels.append(res["label_emb"])
    except Exception as exc:  # noqa: BLE001
        try:
            _deshacer_mover_entry(ruta, local_id, store, entry)
            Journal(os.path.join(out_dir, "journal.jsonl")).append(
                {**entry, "compensado": True, "error": str(exc)})
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False,
                "error": f"Movida en BD pero falló la galería ({exc}); se ha revertido."}

    if cfg.feedback_enabled and labels:
        try:
            from motor.core.feedback import FeedbackCollector, embedding_hash
            fc = FeedbackCollector(ruta, str(local_id), enabled=True)
            for emb in labels:
                fc.label_move(embedding_hash(emb), origen_cod)
        except Exception:  # noqa: BLE001
            pass

    entry["encodings_moved"] = moved_total
    journal = Journal(os.path.join(out_dir, "journal.jsonl"))
    write_manifest(out_dir, op="mover_manual", local_id=str(local_id),
                   origen=origen_cod, destino=destino_cod, fotos=foto_ids)
    journal.append(entry)

    return {
        "ok": True, "op": "mover_manual",
        "backup": os.path.basename(out_dir),
        "origen_id": origen_id, "origen_cod": origen_cod,
        "destino_id": int(destino_id_final), "destino_cod": destino_cod,
        "nueva_persona": bool(nueva),
        "fotos_movidas": len(foto_ids),
        "encodings_moved": moved_total,
        "estancias_creadas": len(estancias_creadas),
        "estancias_eliminadas": len(estancias_eliminadas),
    }


def _deshacer_mover_entry(ruta: str, local_id, store: FaceStore, entry: dict) -> dict:
    origen_id = int(entry["origen_id"])
    destino_id = int(entry["destino_id"])
    stmts = ["START TRANSACTION;"]
    for f in entry.get("fotos") or []:
        av = f.get("avist_antes")
        av_sql = str(int(av)) if av else "NULL"
        stmts.append("UPDATE fotos SET estancia_id = "
                     f"{int(f['estancia_antes'])}, avistamiento_id = {av_sql} "
                     f"WHERE id = {int(f['id'])};")
    creadas = [int(x) for x in (entry.get("estancias_creadas") or []) if x]
    if creadas:
        stmts.append("DELETE FROM estancias WHERE id IN ("
                     + ", ".join(str(x) for x in creadas) + ");")
    for row in entry.get("estancias_eliminadas") or []:
        stmts.append(_insert_row_sql("estancias", row))
    for av in entry.get("avistamientos") or []:
        pid = av.get("persona_antes")
        pid_sql = str(int(pid)) if pid else "NULL"
        stmts.append("UPDATE avistamientos SET persona_id = "
                     f"{pid_sql}, estado = {_q(str(av.get('estado_antes') or 'asignado'))} "
                     f"WHERE id = {int(av['id'])};")
    if entry.get("restriccion_creada"):
        lo, hi = sorted((origen_id, destino_id))
        stmts.append("DELETE FROM restricciones_identidad WHERE "
                     f"local_id = {_q(str(local_id))} AND tipo = 'nunca_unir' AND "
                     f"a_tipo = 'persona' AND b_tipo = 'persona' AND a_id = {lo} AND "
                     f"b_id = {hi} AND origen = 'humano';")
    if entry.get("nueva_persona"):
        stmts.append("UPDATE personas SET estado = 'fusionada', fusionada_en = "
                     f"{origen_id} WHERE id = {destino_id};")
    stmts.append("COMMIT;")
    try:
        _script(ruta, "\n".join(stmts))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"no se pudo revertir la BD: {exc}"}
    try:
        store.restore_person(str(entry["origen_cod"]),
                             _unb64pickle(entry.get("origen_person")))
        store.restore_person(str(entry["destino_cod"]),
                             _unb64pickle(entry.get("destino_person")))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"BD revertida pero no la galería: {exc}"}
    return {"ok": True, "tipo": "mover", "restaurado": True}


# ---------------------------------------------------------------------------
# DESHACER (última operación manual de una copia de backup)
# ---------------------------------------------------------------------------

def deshacer(ruta: str, local_id, backup_name: str) -> dict:
    name = str(backup_name or "").strip()
    if not _BACKUP_RE.match(name) or name in (".", ".."):
        return {"ok": False, "error": "Copia de seguridad no válida."}
    backups_root = os.path.realpath(os.path.join(ruta, "motor/backups"))
    out_dir = os.path.realpath(os.path.join(backups_root, name))
    if not out_dir.startswith(backups_root + os.sep) or not os.path.isdir(out_dir):
        return {"ok": False, "error": "La copia de seguridad no existe."}
    journal = Journal(os.path.join(out_dir, "journal.jsonl"))
    entries = journal.entries()
    if not entries:
        return {"ok": False, "error": "La copia no tiene journal."}

    undone = set()
    for e in entries:
        if e.get("op") == "undo" and e.get("undo_de") is not None:
            undone.add(e.get("undo_de"))
    target = None
    for e in reversed(entries):
        if e.get("op") in _OPS and e.get("ts") not in undone:
            target = e
            break
    if target is None:
        return {"ok": False, "error": "No hay ninguna operación pendiente de deshacer."}
    if str(target.get("local_id") or local_id) != str(local_id):
        return {"ok": False, "error": "La operación pertenece a otro local."}

    cfg = _cfg(ruta)
    store = _make_store(ruta, local_id, cfg)
    if target.get("op") == "unir_manual":
        res = _deshacer_unir_entry(ruta, local_id, store, target)
    else:
        res = _deshacer_mover_entry(ruta, local_id, store, target)
    if not res.get("ok"):
        return res
    journal.append({"op": "undo", "ts": time.time(), "undo_de": target.get("ts"),
                    "tipo": target.get("op"), "local_id": str(local_id)})
    return {
        "ok": True, "op": "undo", "backup": name,
        "tipo": target.get("op"),
        "mensaje": ("Unión deshecha: la persona vuelve a estar separada."
                    if target.get("op") == "unir_manual"
                    else "Movimiento deshecho: las fotos vuelven a su persona original."),
    }


# ---------------------------------------------------------------------------
# Lecturas para la vista previa del panel
# ---------------------------------------------------------------------------

def contar_encodings(ruta: str, local_id, codes: list[str]) -> dict:
    cfg = _cfg(ruta)
    store = _make_store(ruta, local_id, cfg)
    out = {}
    for cod in codes:
        cod = str(cod or "").strip()
        if not cod:
            continue
        try:
            out[cod] = int(store.count(cod))
        except Exception:  # noqa: BLE001
            out[cod] = 0
    return out
