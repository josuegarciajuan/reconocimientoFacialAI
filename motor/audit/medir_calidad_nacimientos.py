#!/usr/bin/env python3
"""Calidad de los nacimientos con UNA sola observación (SOLO LECTURA).

Mide, para cada persona de la captura actual, la energía de gradiente de su
foto de nacimiento con la MISMA función que usa el motor
(`motor.core.quality.face_gradient_energy`), de modo que el valor se pueda
comparar directamente con `RF_BIRTH_MIN_QUALITY_GRAD`.

Sirve para dos cosas:

1. **Verificar que la regla no castiga nacimientos correctos**: con el umbral
   configurado, ¿cuántos nacimientos vigentes quedarían diferidos?
2. **Recalibrar** el umbral cuando haya más datos, sin volver a escribir el
   análisis a mano.

Fuentes (todas de lectura):

- `motor/stream_published/birth_gate_audit_<local>.jsonl`: nacimientos y sus
  checks (`grad` ya medido en el stream cuando la versión lo audita).
- `motor/stream_published/<local>.jsonl`: primer pase de cada persona (pose,
  bbox, cámara).
- BD (`fotos`, `estancias`, `personas`): qué foto es la de nacimiento.
- `admin/fotos_originales/<id>.jpg`: fotograma de evidencia (1280 de lado
  mayor), sobre el que se mide si la auditoría no trae `grad`.

No escribe nada. Uso:

    python3 -m motor.audit.medir_calidad_nacimientos --ruta . --local-id 1
    python3 -m motor.audit.medir_calidad_nacimientos --ruta . --since "2026-12-10"
    python3 -m motor.audit.medir_calidad_nacimientos --ruta . --json
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys


def _leer_jsonl(path: str) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for linea in fh:
                linea = linea.strip()
                if not linea:
                    continue
                try:
                    out.append(json.loads(linea))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _env(ruta: str) -> dict:
    env: dict[str, str] = {}
    try:
        with open(os.path.join(ruta, ".env"), encoding="utf-8") as fh:
            for linea in fh:
                linea = linea.strip()
                if not linea or linea.startswith("#") or "=" not in linea:
                    continue
                k, v = linea.split("=", 1)
                env[k.strip()] = v.strip()
    except OSError:
        pass
    return env


def _mysql(ruta: str, sql: str) -> list[list[str]]:
    env = _env(ruta)
    usuario = env.get("RF_DB_USER", "")
    nombre = env.get("RF_DB_NAME", "")
    if not usuario or not nombre:
        return []
    entorno = dict(os.environ)
    if env.get("RF_DB_PASS"):
        entorno["MYSQL_PWD"] = env["RF_DB_PASS"]
    try:
        res = subprocess.run(
            ["mysql", "-u" + usuario, nombre, "-N", "-B", "-e", sql],
            capture_output=True, text=True, env=entorno, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return [l.split("\t") for l in res.stdout.strip().split("\n") if l]


def _foto_id_por_codigo(fotos: dict[str, int], nombre: str | None) -> int | None:
    if not nombre:
        return None
    stem = os.path.basename(str(nombre)).rsplit(".", 1)[0]
    cola = stem.rsplit("_", 1)[-1]
    return fotos.get(cola)


def medir(ruta: str, local_id: int = 1, since: str | None = None,
          umbral: float | None = None) -> dict:
    """Devuelve el informe (dict) sin escribir nada."""
    pub = os.path.join(ruta, "motor", "stream_published")
    audit = [d for d in _leer_jsonl(os.path.join(
        pub, f"birth_gate_audit_{local_id}.jsonl")) if d.get("person")]
    ledger = _leer_jsonl(os.path.join(pub, f"{local_id}.jsonl"))

    # Primer pase por persona = observación de nacimiento.
    desde = _parse_since(since)
    primero: dict[str, dict] = {}
    for row in ledger:
        cod = row.get("person")
        if not cod or cod in primero:
            continue
        if desde is not None and float(row.get("capture_ts") or 0.0) < desde:
            continue
        primero[cod] = row
    grad_audit: dict[str, float] = {}
    obs_audit: dict[str, int] = {}
    for d in audit:
        checks = d.get("checks") or {}
        cod = str(d.get("person"))
        if checks.get("grad") is not None:
            grad_audit[cod] = float(checks["grad"])
        if checks.get("obs") is not None:
            obs_audit[cod] = int(checks["obs"])

    personas = {r[1]: int(r[0]) for r in _mysql(
        ruta, "select id, cod_interno from personas") if len(r) >= 2}
    fotos: dict[str, int] = {}
    for r in _mysql(ruta, "select id, identificador_unico from fotos "
                          "where identificador_unico is not null"):
        if len(r) >= 2:
            fotos[r[1].rsplit("_", 1)[-1].split(".")[0]] = int(r[0])

    if umbral is None:
        umbral = float(_env(ruta).get("RF_BIRTH_MIN_QUALITY_GRAD", 44.0) or 44.0)
    anchos = _anchos_nativos(ruta)

    filas: list[dict] = []
    for cod, row in primero.items():
        cam = str(row.get("camera_id") or "")
        fid = row.get("foto_id")
        obs = obs_audit.get(cod)
        grad = grad_audit.get(cod)
        origen = "auditoria" if grad is not None else ""
        if grad is None and fid:
            foto_id = fotos.get(str(fid))
            if foto_id:
                grad = _medir_frame(ruta, foto_id, row, anchos.get(cam, 0.0))
                origen = "evidencia" if grad is not None else ""
        # La regla solo aplica con UNA observación (evidencia aislada).
        unica = obs is None or obs <= 1
        filas.append({
            "cod": cod,
            "persona_id": personas.get(cod),
            "camara": cam,
            "pose": row.get("pose"),
            "lado": row.get("face_side"),
            "obs": obs,
            "det_score": row.get("det_score"),
            "grad": None if grad is None else round(float(grad), 1),
            "grad_origen": origen,
            "una_obs": unica,
            "difiere": None if grad is None else bool(unica and float(grad) < umbral),
            "ts": row.get("capture_ts"),
        })

    medidos = [f for f in filas if f["grad"] is not None]
    valores = sorted(f["grad"] for f in medidos)
    aislados = [f for f in medidos if f["una_obs"]]
    resumen = {
        "local_id": local_id,
        "umbral": umbral,
        "nacimientos": len(filas),
        "medidos": len(medidos),
        "una_obs": len(aislados),
        "diferirian": sum(1 for f in medidos if f["difiere"]),
        "p10": _pct(valores, 10),
        "p50": _pct(valores, 50),
        "p90": _pct(valores, 90),
        "min_una_obs_ok": min(
            (f["grad"] for f in aislados if not f["difiere"]), default=None),
        "max_una_obs_difiere": max(
            (f["grad"] for f in aislados if f["difiere"]), default=None),
        "filas": sorted(medidos, key=lambda f: f["grad"]),
    }
    if since:
        resumen["since"] = since
    return resumen


def _pct(valores: list[float], p: float) -> float | None:
    if not valores:
        return None
    k = (len(valores) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(valores) - 1)
    return round(valores[lo] + (valores[hi] - valores[lo]) * (k - lo), 1)


def _parse_since(valor: str | None) -> float | None:
    """Convierte 'YYYY-MM-DD[ HH:MM]' a epoch local (o None si no aplica)."""
    if not valor:
        return None
    import time as _time
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return _time.mktime(_time.strptime(valor, fmt))
        except ValueError:
            continue
    return None


def _anchos_nativos(ruta: str) -> dict[str, float]:
    """Ancho nativo por cámara desde el estado del runner (read-only)."""
    path = os.path.join(ruta, "motor", "logs", "stream_status.json")
    try:
        with open(path, encoding="utf-8") as fh:
            estado = json.load(fh)
    except (OSError, ValueError):
        return {}
    out: dict[str, float] = {}
    for cam in estado.get("cameras") or []:
        try:
            ancho = float((cam.get("capture") or {}).get("width") or 0.0)
        except (TypeError, ValueError):
            ancho = 0.0
        if ancho > 0:
            out[str(cam.get("camera_id"))] = ancho
    return out


def _medir_frame(ruta: str, foto_id: int, row: dict,
                 ancho_nativo: float = 0.0) -> float | None:
    """Mide la cara sobre el fotograma de evidencia (1280), read-only."""
    try:
        import cv2
        import numpy as np

        from motor.core.quality import face_gradient_energy
    except Exception:  # noqa: BLE001
        return None
    path = os.path.join(ruta, "admin", "fotos_originales", f"{foto_id}.jpg")
    if not os.path.exists(path):
        return None
    img = cv2.imread(path)
    if img is None:
        return None
    bbox = row.get("bbox") or []
    if len(bbox) != 4:
        return None
    # El bbox del ledger está en coordenadas NATIVAS; la evidencia guardada se
    # acota a 1280 de lado mayor (misma densidad que usa la métrica).
    alto, ancho = img.shape[:2]
    lado_evidencia = float(max(ancho, alto))
    if ancho_nativo <= 0:
        ancho_nativo = float(row.get("frame_w") or 0.0)
    lado_nativo = max(ancho_nativo, lado_evidencia)
    scale = lado_evidencia / lado_nativo if lado_nativo else 1.0
    caja = [float(v) * scale for v in bbox]

    class _Face:
        pass

    cara = _Face()
    cara.bbox = caja
    try:
        return float(face_gradient_energy(
            np.asarray(img), cara, density_side=max(ancho, alto)))
    except Exception:  # noqa: BLE001
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", type=int, default=1)
    ap.add_argument("--since", default=None)
    ap.add_argument("--umbral", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    informe = medir(args.ruta, local_id=args.local_id, since=args.since,
                    umbral=args.umbral)
    if args.json:
        print(json.dumps(informe, ensure_ascii=False, indent=2))
        return 0
    print(f"Local {informe['local_id']} · umbral RF_BIRTH_MIN_QUALITY_GRAD="
          f"{informe['umbral']} · nacimientos={informe['nacimientos']} "
          f"medidos={informe['medidos']} una_obs={informe['una_obs']} "
          f"diferirian={informe['diferirian']}")
    print(f"gradiente p10/p50/p90 = {informe['p10']} / {informe['p50']} / "
          f"{informe['p90']} · una_obs ok_min={informe['min_una_obs_ok']} "
          f"difiere_max={informe['max_una_obs_difiere']}")
    for f in informe["filas"]:
        marca = "DIFIERE" if f["difiere"] else "ok"
        print(f"  {marca:8} grad={f['grad']:>6} cam={f['camara']:>2} "
              f"pose={f['pose']!s:>4} lado={f['lado']!s:>5} obs={f['obs']} "
              f"persona={f['persona_id']} ({f['grad_origen']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
