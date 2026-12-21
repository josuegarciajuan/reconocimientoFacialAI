#!/usr/bin/env python3
"""Monitorizacion automatica de metricas RF V4.5 (F10).

Recolecta una muestra AGREGADA y de solo lectura cada 60 s (por timer systemd),
la persiste en JSONL con retencion acotada (72 h por defecto) y permite
obtener comparativas (15 min, 30 min, 1 h, 3 h, 6 h, 24 h, 72 h).

Reglas de seguridad:
  - No abre conexiones RTSP ni recorre galerias/directorios completos: reutiliza
    `motor.audit.capture_baseline` (metricas ya agregadas, solo lectura).
  - No guarda imagenes, vectores biometricos, datos identificativos ni
    credenciales.
  - Separa por generacion/instancia; nunca suma contadores absolutos de
    procesos distintos (guarda deltas agregados por `capture_baseline`).
  - Escritura atomica con `flock` y rotacion por antiguedad.

Uso:
  python3 -m motor.audit.monitor_v45 --ruta . --json
  python3 -m motor.audit.monitor_v45 --ruta . --out /var/lib/rf-v45-metrics/m.jsonl
  python3 -m motor.audit.monitor_v45 --resumen --horas 6 --out ...
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

DEFAULT_OUT = "/var/lib/rf-v45-metrics/metricas.jsonl"
DEFAULT_RETENTION_H = 72.0
MAX_LINES = 6000


def _iso(ts: float | None = None) -> str:
    t = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _git_sha(ruta: str) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(ruta), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL, timeout=5)
        return out.decode("ascii", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def construir_muestra(ruta: str = ".") -> dict:
    """Muestra agregada (sin datos sensibles) de una toma de solo lectura."""
    from motor.audit import capture_baseline as cb
    # permitir_php=True: necesario para descubrir establecimientos/cámaras en
    # instancias de pipeline clásico (ojos no escribe stream_status*.json).
    # Coste medido ~0.2 s/muestra (cada 60 s -> <0.4 % de una CPU).
    inf = cb.ejecutar_captura(ruta=ruta, intervalo_s=1.0, iteraciones=1,
                              permitir_php=True)
    establecimientos: dict = {}
    for loc, est in (inf.get("establecimientos") or {}).items():
        camaras = {}
        for cid, cam in (est.get("camaras") or {}).items():
            if not isinstance(cam, dict):
                continue
            camaras[str(cid)] = {
                "presente": cam.get("presente"),
                "incrementos": cam.get("incrementos"),
            }
        establecimientos[str(loc)] = {
            "presente": est.get("presente"),
            "modo": est.get("modo"),
            "generacion": est.get("generacion"),
            "transcurrido_s": est.get("transcurrido_s"),
            "reinicio": est.get("reinicio"),
            "salud": est.get("salud"),
            "metricas": est.get("metricas"),
            "metricas_incremento": est.get("metricas_incremento"),
            "camaras": camaras,
        }
    return {
        "ts": inf.get("ts"),
        "ts_utc": _iso(inf.get("ts")),
        "instancia": socket.gethostname(),
        "sha": _git_sha(ruta),
        "version": inf.get("version"),
        "coste_colecta_s": inf.get("coste_colecta_s"),
        "resumen": inf.get("resumen"),
        "proceso": inf.get("proceso"),
        "establecimientos": establecimientos,
    }


def _parse_ts(line_ts) -> float:
    try:
        return float(line_ts)
    except (TypeError, ValueError):
        return 0.0


def persistir_muestra(out: str, muestra: dict, *,
                       retention_h: float = DEFAULT_RETENTION_H,
                       now: float | None = None) -> dict:
    """Añade la muestra al JSONL y aplica retencion/rotacion acotada."""
    now = time.time() if now is None else float(now)
    cutoff = now - float(retention_h) * 3600.0
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    lock_path = os.path.join(os.path.dirname(os.path.abspath(out)),
                             ".monitor_v45.lock")
    res = {"escrito": False, "lineas": 0, "podadas": 0}
    with open(lock_path, "a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            lineas: list[dict] = []
            if os.path.isfile(out):
                try:
                    with open(out, encoding="utf-8") as fh:
                        for raw in fh:
                            raw = raw.strip()
                            if not raw:
                                continue
                            try:
                                lineas.append(json.loads(raw))
                            except ValueError:
                                continue
                except OSError:
                    lineas = []
            before = len(lineas)
            lineas = [m for m in lineas
                      if _parse_ts(m.get("ts")) >= cutoff]
            if len(lineas) > MAX_LINES:
                lineas = lineas[-MAX_LINES:]
            res["podadas"] = before - len(lineas)
            lineas.append(muestra)
            tmp = out + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                for m in lineas:
                    fh.write(json.dumps(m, ensure_ascii=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, out)
            res["escrito"] = True
            res["lineas"] = len(lineas)
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    return res


def leer_muestras(out: str, horas: float = 24.0, *,
                  now: float | None = None) -> list[dict]:
    now = time.time() if now is None else float(now)
    cutoff = now - float(horas) * 3600.0
    out_l: list[dict] = []
    if not os.path.isfile(out):
        return out_l
    try:
        with open(out, encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                if _parse_ts(m.get("ts")) >= cutoff:
                    out_l.append(m)
    except OSError:
        return out_l
    return out_l


def resumen(out: str, horas: float = 24.0, *, now: float | None = None) -> dict:
    """Comparativa reproducible por generacion (no mezcla contadores)."""
    ms = leer_muestras(out, horas=horas, now=now)
    por_gen: dict = {}
    for m in ms:
        for loc, est in (m.get("establecimientos") or {}).items():
            gen = str(est.get("generacion") or "")
            key = f"{loc}:{gen}"
            bucket = por_gen.setdefault(key, {
                "local": loc, "generacion": gen,
                "muestras": 0, "camaras_presentes": 0,
                "primer_ts": m.get("ts"), "ultimo_ts": m.get("ts"),
                "pendientes_ult": None, "edad_max_ult": None,
            })
            bucket["muestras"] += 1
            bucket["ultimo_ts"] = m.get("ts")
            met = est.get("metricas") or {}
            if isinstance(met, dict):
                for k in ("pendientes", "deferred_pending", "pending"):
                    if k in met:
                        bucket["pendientes_ult"] = met.get(k)
                        break
                for k in ("edad_max_pendiente_s", "queue_max_age_s"):
                    if k in met:
                        bucket["edad_max_ult"] = met.get(k)
                        break
    return {"ventana_h": horas, "muestras": len(ms),
            "por_generacion": por_gen}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--retencion-h", type=float, default=DEFAULT_RETENTION_H)
    ap.add_argument("--bucle", type=int, default=1,
                    help="numero de muestras (con --intervalo)")
    ap.add_argument("--intervalo", type=float, default=60.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--resumen", action="store_true",
                    help="no muestrea: imprime comparativa de la ventana")
    ap.add_argument("--horas", type=float, default=24.0)
    args = ap.parse_args(argv)

    if args.resumen:
        rep = resumen(args.out, horas=args.horas)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0

    last = None
    for i in range(max(1, int(args.bucle))):
        muestra = construir_muestra(args.ruta)
        res = persistir_muestra(args.out, muestra,
                                retention_h=args.retencion_h)
        last = {"muestra": muestra, "persistencia": res}
        if args.json:
            print(json.dumps(last, ensure_ascii=False))
        if i + 1 < int(args.bucle) and args.intervalo > 0:
            time.sleep(float(args.intervalo))
    return 0


if __name__ == "__main__":
    sys.exit(main())
