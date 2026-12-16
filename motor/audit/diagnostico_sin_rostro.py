#!/usr/bin/env python3
"""Diagnóstico de presencias sin identificar (spec 50, Fase 0).

Solo lectura. Responde «¿por qué se pierde cada cara?»:

- Lee los sidecars archivados `motor/avist_sidecar/<local>/*.json` (el
  `reason` fino de cada pase `sin_rostro` no cabe en `avistamientos.metodo`,
  que solo guarda el veredicto `discard`/`defer`) y reparte los pases por
  motivo, lado mediano de la cara y pose.
- Con `--db`, consulta además la BD por el CLI `mysql` (credenciales del
  `.env` en el entorno) para cruzar `avistamientos.estado` con los motivos.

Uso:
    python -m motor.audit.diagnostico_sin_rostro [--json] [--db] [--local 1]
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import subprocess
import sys


def _mediana(vals):
    if not vals:
        return 0.0
    v = sorted(vals)
    return float(v[len(v) // 2])


def leer_sidecars(ruta: str, local: str | None = None) -> list[dict]:
    """Lee los sidecars de avistamiento de uno o todos los locales."""
    base = os.path.join(ruta, "motor", "avist_sidecar")
    locales = [local] if local else sorted(
        d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))
    ) if os.path.isdir(base) else []
    out = []
    for loc in locales:
        for p in glob.glob(os.path.join(base, loc, "*.json")):
            try:
                with open(p, encoding="utf-8") as fh:
                    s = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(s, dict):
                continue
            s["_local"] = loc
            s["_id"] = os.path.splitext(os.path.basename(p))[0]
            out.append(s)
    return out


def resumir(registros: list[dict]) -> dict:
    """Agrupa por (verdict, reason) con estadísticas de la cara."""
    por_motivo: dict[tuple[str, str], dict] = {}
    for s in registros:
        if str(s.get("estado") or "") != "sin_rostro":
            continue
        verdict = str(s.get("verdict") or "?")
        reason = str(s.get("reason") or "?")
        d = por_motivo.setdefault((verdict, reason), {
            "n": 0, "lados": [], "poses": collections.Counter()})
        d["n"] += 1
        try:
            d["lados"].append(float(s.get("mejor_lado_px") or 0.0))
        except (TypeError, ValueError):
            d["lados"].append(0.0)
        d["poses"][str(s.get("pose_mejor") or "-")] += 1
    salida = []
    for (verdict, reason), d in sorted(
            por_motivo.items(), key=lambda kv: -kv[1]["n"]):
        salida.append({
            "verdict": verdict,
            "reason": reason,
            "n": d["n"],
            "lado_mediana": round(_mediana(d["lados"]), 1),
            "poses": dict(d["poses"].most_common(4)),
        })
    return {"total_sin_rostro": sum(x["n"] for x in salida), "motivos": salida}


def consulta_db(sql: str) -> list[dict]:
    """Ejecuta una consulta de solo lectura con el CLI `mysql` del entorno."""
    cmd = [
        "mysql", "-N", "-B",
        "-h", os.environ.get("RF_DB_HOST", "localhost"),
        "-u", os.environ.get("RF_DB_USER", ""),
        "-D", os.environ.get("RF_DB_NAME", ""),
        "-e", sql,
    ]
    env = dict(os.environ)
    if os.environ.get("RF_DB_PASS"):
        env["MYSQL_PWD"] = os.environ["RF_DB_PASS"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                           env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    filas = []
    for linea in r.stdout.splitlines():
        p = linea.split("\t")
        if len(p) >= 2:
            filas.append({"clave": p[0], "n": int(float(p[1] or 0))})
    return filas


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local", default=None)
    ap.add_argument("--db", action="store_true",
                    help="incluye conteo por estado desde la BD")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    resumen = resumir(leer_sidecars(args.ruta, args.local))
    if args.db:
        resumen["db_estado"] = consulta_db(
            "SELECT estado, COUNT(*) FROM avistamientos GROUP BY estado")
    if args.json:
        print(json.dumps(resumen, ensure_ascii=False, indent=2))
        return 0
    print(f"sin_rostro: {resumen['total_sin_rostro']} pases")
    for m in resumen["motivos"]:
        print(f"  {m['n']:6d}  {m['verdict']:<8} {m['reason']:<24} "
              f"lado_med={m['lado_mediana']:>5} pose={m['poses']}")
    for d in resumen.get("db_estado", []):
        print(f"  DB {d['clave']}: {d['n']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
