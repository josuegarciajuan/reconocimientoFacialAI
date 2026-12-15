#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reconcilia el ledger de evidencia con las personas `fusionada` de la BD.

Contexto (2026-12-15): tras una unión manual desde el panel, el proceso
`rf-stream` seguía reinyectando en `motor/identity_evidence/<local>.json` las
filas de la persona absorbida (su `EvidenceStore._write` mezclaba toda la
memoria con el disco). El bug del escritor ya está corregido; esta herramienta
limpia los restos que dejaron las uniones anteriores (y sirve para cualquier
otra):

  - busca códigos presentes en la evidencia cuya fila en `personas` está
    `fusionada` y apunta (cadena `fusionada_en`) a una persona viva;
  - garantiza que sus pases estén en la canónica (respetando el tope `cap`,
    igual que `_apply_cap`: nacimientos + últimos `cap` pases);
  - elimina el código fusionado del ledger;
  - antes de escribir guarda copia del JSON en
    `motor/backups/<ts>_reconciliar_evidencia/`.

Sin `--apply` es un dry-run: solo informa. No toca BD, galería ni carpetas.

Uso:
    motor/venv/bin/python tools/reconciliar_evidencia_fusionadas.py --local 1
    motor/venv/bin/python tools/reconciliar_evidencia_fusionadas.py --local 1 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.backup import Journal, new_backup_dir, write_manifest  # noqa: E402
from motor.core.config import Config  # noqa: E402
from motor.core.identity_evidence import _apply_cap, _entry_key  # noqa: E402
from motor.core.manual_identity import _dicts  # noqa: E402

try:
    from filelock import FileLock
except Exception:  # noqa: BLE001
    FileLock = None  # type: ignore[assignment]


def _evidence_path(ruta: str, local_id: str) -> str:
    return os.path.join(str(ruta), "motor", "identity_evidence", f"{local_id}.json")


def _cap_por_defecto(ruta: str) -> int:
    try:
        cfg = Config.from_env(ruta)
        return int(getattr(cfg, "identity_evidence_cap", 80) or 80)
    except Exception:  # noqa: BLE001
        return 80


def _canonical(row: dict, by_id: dict[int, dict]) -> str | None:
    """Sigue `fusionada_en` hasta una persona viva; devuelve su cod_interno."""
    visto: set[int] = set()
    cur = row
    while cur and str(cur.get("estado") or "") == "fusionada":
        dst = cur.get("fusionada_en")
        try:
            dst_id = int(str(dst))
        except (TypeError, ValueError):
            return None
        if dst_id in visto:
            return None
        visto.add(dst_id)
        cur = by_id.get(dst_id)
    if not cur or str(cur.get("estado") or "") == "fusionada":
        return None
    cod = str(cur.get("cod_interno") or "").strip()
    return cod or None


def _planificar(persons: dict, personas: list[dict], cap: int):
    """Calcula los cambios sin mutar `persons`.

    Devuelve (cambios, resumen) donde cambios es
    `{cod_fusionado: (cod_canonico, filas_destino_nuevas)}`.
    """
    by_id = {}
    by_cod = {}
    for r in personas:
        try:
            by_id[int(r["id"])] = r
        except (KeyError, TypeError, ValueError):
            continue
        cod = str(r.get("cod_interno") or "").strip()
        if cod:
            by_cod[cod] = r

    cambios = {}
    for cod, rows in list(persons.items()):
        if not isinstance(rows, list) or not rows:
            continue
        row = by_cod.get(str(cod))
        if not row or str(row.get("estado") or "") != "fusionada":
            continue
        dst_cod = _canonical(row, by_id)
        if not dst_cod or dst_cod == cod:
            print(f"  SKIP {cod[:8]}: no se puede resolver su canónica viva")
            continue
        dst_rows = persons.get(dst_cod) or []
        keys_dst = {_entry_key(r) for r in dst_rows}
        faltan = []
        vistos = set(keys_dst)
        for r in rows:
            k = _entry_key(r)
            if k in vistos:
                continue
            vistos.add(k)
            faltan.append(r)
        merged = _apply_cap(list(dst_rows) + faltan, cap)
        keys_final = {_entry_key(r) for r in merged}
        anadidos = len(keys_final - keys_dst)
        fuera_por_tope = len(faltan) - anadidos
        print(f"  {cod[:8]} -> {dst_cod[:8]}: {len(rows)} pase(s) en la absorbida; "
              f"{len(rows) - len(faltan)} ya estaban en el destino; "
              f"se añaden {anadidos}; fuera por tope {fuera_por_tope}; "
              f"se elimina {cod[:8]} del ledger")
        cambios[cod] = (dst_cod, merged)
    return cambios


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reconcilia evidencia de personas fusionadas")
    ap.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..")))
    ap.add_argument("--local", default="1", help="id de local (fichero de evidencia)")
    ap.add_argument("--cap", type=int, default=None,
                    help="tope de pases por persona (default: el de la config, 80)")
    ap.add_argument("--apply", action="store_true",
                    help="aplica los cambios (sin esto es dry-run)")
    args = ap.parse_args(argv)

    ruta = args.ruta
    local = str(args.local)
    path = _evidence_path(ruta, local)
    if not os.path.isfile(path):
        print(f"sin ledger de evidencia: {path}")
        return 0

    cap = args.cap if args.cap is not None else _cap_por_defecto(ruta)
    personas_db = _dicts(
        ruta, "SELECT id, cod_interno, estado, fusionada_en FROM personas")

    lock = FileLock(path + ".lock", timeout=10) if FileLock else None
    if lock is not None:
        lock.acquire()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        persons = data.get("persons") if isinstance(data, dict) else None
        if not isinstance(persons, dict):
            print("ledger sin 'persons': nada que hacer")
            return 1
        print(f"ledger {path}: {len(persons)} identidades, cap={cap}, apply={args.apply}")
        cambios = _planificar(persons, personas_db, cap)

        if not cambios:
            print("nada que reconciliar")
            return 0
        if not args.apply:
            print(f"DRY-RUN: {len(cambios)} identidad(es) fusionada(s) se limpiarían "
                  f"(usa --apply)")
            return 0

        out_dir = new_backup_dir(ruta, "reconciliar_evidencia")
        backup_path = os.path.join(out_dir, f"{local}.json")
        shutil.copy2(path, backup_path)
        write_manifest(out_dir, op="reconciliar_evidencia", local_id=local,
                       cambios=sorted(cambios.keys()))
        journal = Journal(os.path.join(out_dir, "journal.jsonl"))

        for cod, (dst_cod, merged) in cambios.items():
            persons.pop(cod, None)
            if merged:
                persons[dst_cod] = merged
            journal.append({"op": "reconciliar_evidencia", "ts": time.time(),
                            "src": cod, "dst": dst_cod,
                            "backup": f"{local}.json"})

        payload = {"schema": data.get("schema", 1), "local_id": data.get("local_id", local),
                   "persons": persons}
        tmp = f"{path}.{os.getpid()}.reconciliar.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        try:
            import motor.consolidar_nacidos as cons
            cons._EVIDENCE_CACHE.clear()
        except Exception:  # noqa: BLE001
            pass
        print(f"OK: {len(cambios)} identidad(es) limpiada(s); copia en {out_dir}")
        return 0
    finally:
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
