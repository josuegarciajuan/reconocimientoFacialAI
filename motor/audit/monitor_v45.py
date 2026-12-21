#!/usr/bin/env python3
"""Monitorizacion automatica de metricas RF V4.5/V4.6 (F10).

Recolecta una muestra AGREGADA y de solo lectura cada 60 s (por timer systemd),
la persiste en JSONL con retencion acotada (72 h por defecto) y permite
obtener comparativas (15 min, 30 min, 1 h, 3 h, 6 h, 24 h, 72 h).

Reglas de seguridad:
  - No abre conexiones RTSP ni recorre galerias/directorios completos: reutiliza
    `motor.audit.capture_baseline` (metricas ya agregadas, solo lectura).
  - No guarda imagenes, vectores biometricos, datos identificativos ni
    credenciales.
  - Separa por generacion/instancia; nunca suma contadores absolutos de
    procesos distintos.
  - Escritura atomica con `flock` y rotacion por antiguedad.

V4.6 F10/A02/A03: mide AMBAS instancias (incluido el pipeline clasico de ojos
via `capture_metrics`), incluye el conjunto ampliado de campos (colas, diferidos,
duplicados, fusiones retenidas, fallos de persistencia, latencias, CPU, PSI,
memoria, disco, spool, gobernador, readback, contadores HQ) y calcula
comparativas por intervalos con tendencia de colas sin mezclar generaciones.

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
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

DEFAULT_OUT = "/var/lib/rf-v45-metrics/metricas.jsonl"
DEFAULT_RETENTION_H = 72.0
MAX_LINES = 6000
#: Ventanas comparables exigidas (horas).
VENTANAS_H = (0.25, 0.5, 1.0, 3.0, 6.0, 24.0, 72.0)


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


def _flags_config(ruta: str) -> dict:
    """Flags relevantes de la configuracion compartida (referencia, sin secretos)."""
    try:
        from motor.core.config import Config
        c = Config.from_env(str(ruta))
        out = {}
        for k in ("purity_quarantine_veto", "merge_impure_dst_guard",
                  "merge_side_moving", "merge_singleton_same_cam",
                  "hq_identity_assist", "hq_assist_require_hq_offer",
                  "hq_assist_require_same_track", "hq_assist_shadow"):
            out[k] = bool(getattr(c, k, False))
        return out
    except Exception:  # noqa: BLE001
        return {}


def _disk_stats(ruta: str) -> dict:
    try:
        du = shutil.disk_usage(os.path.abspath(ruta))
        return {
            "total_bytes": int(du.total),
            "used_bytes": int(du.used),
            "free_bytes": int(du.free),
            "used_pct": round(100.0 * du.used / du.total, 2) if du.total else None,
        }
    except Exception:  # noqa: BLE001
        return {}


def _fusiones_retenidas(ruta: str) -> dict:
    path = os.path.join(str(ruta), "motor", "logs", "merges_retenidas.jsonl")
    out = {"total": 0, "ultimo_ts": None}
    try:
        if not os.path.isfile(path):
            return out
        n = 0
        last = None
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                n += 1
                try:
                    rec = json.loads(raw)
                    ts = rec.get("ts")
                    if ts is not None:
                        last = float(ts) if last is None else max(last, float(ts))
                except Exception:  # noqa: BLE001
                    continue
        out["total"] = n
        out["ultimo_ts"] = last
    except OSError:
        pass
    return out


def construir_muestra(ruta: str = ".") -> dict:
    """Muestra agregada (sin datos sensibles) de una toma de solo lectura."""
    from motor.audit import capture_baseline as cb
    # permitir_php=True: necesario para descubrir establecimientos/camaras en
    # instancias de pipeline clasico (ojos no escribe stream_status*.json) y
    # para leer sus metricas reales de BD (solo lectura).
    inf = cb.ejecutar_captura(ruta=ruta, intervalo_s=1.0, iteraciones=1,
                              permitir_php=True)
    establecimientos: dict = {}
    for loc, est in (inf.get("establecimientos") or {}).items():
        if not isinstance(est, dict):
            continue
        camaras = {}
        for cid, cam in (est.get("camaras") or {}).items():
            if not isinstance(cam, dict):
                continue
            camaras[str(cid)] = {
                "presente": cam.get("presente"),
                "incrementos": cam.get("incrementos"),
                "medidores": cam.get("medidores") or {},
            }
        med = est.get("medidores") or {}
        establecimientos[str(loc)] = {
            "presente": est.get("presente"),
            "modo": est.get("modo"),
            "generacion": est.get("generacion"),
            "transcurrido_s": est.get("transcurrido_s"),
            "reinicio": est.get("reinicio"),
            "salud": est.get("salud"),
            "metricas": est.get("metricas"),
            "metricas_incremento": est.get("metricas_incremento"),
            "motivos_rechazo": est.get("motivos_rechazo"),
            "motivos_rechazo_incrementos": est.get(
                "motivos_rechazo_incrementos"),
            # V4.6 F10: campos ampliados exigidos por la auditoria.
            "pendientes": med.get("pendientes", med.get("cola_pendiente")),
            "edad_max_cola_s": med.get(
                "edad_max_cola_s", med.get("cola_edad_pendiente_s")),
            "diferidos": med.get("diferidos"),
            "caducados": med.get("caducados"),
            "duplicados": med.get("duplicados"),
            "fallos_persistencia": med.get("fallos_persistencia"),
            "evidencias_escritas": med.get("evidencias_escritas"),
            "evidencias_fallidas": med.get("evidencias_fallidas"),
            "mejor_foto_persistidas": med.get("mejor_foto_persistidas"),
            "latencias": med.get("latencias") or {},
            "consumo_etapas": est.get("consumo_etapas") or {},
            "spool": med.get("spool") or {},
            "gobernador": med.get("gobernador") or {},
            "memoria_estado": med.get("memoria") or {},
            "readback_ok": med.get("readback_ok"),
            "readback_fail": med.get("readback_fail"),
            "flags_efectivos": est.get("flags_efectivos") or {},
            "sha_proceso": est.get("sha_proceso") or "",
            "started_epoch": est.get("started_epoch"),
            "camaras": camaras,
            "camaras_configuradas": len(camaras),
            "camaras_presentes": sum(
                1 for c in camaras.values() if c.get("presente")),
        }
    proceso = inf.get("proceso") or {}
    rf = proceso.get("rf_stream") or {}
    return {
        "ts": inf.get("ts"),
        "ts_utc": _iso(inf.get("ts")),
        "instancia": socket.gethostname(),
        "sha": _git_sha(ruta),
        "version": inf.get("version"),
        "coste_colecta_s": inf.get("coste_colecta_s"),
        "resumen": inf.get("resumen"),
        "proceso": proceso,
        # V4.6 F10: recursos y gobernador agregados (solo lectura).
        "cpu": rf.get("cpu_pct_intervalo"),
        "memoria": {"rss_kb": rf.get("rss_kb"),
                    "procesos": rf.get("procesos"),
                    "pids": rf.get("pids")},
        "psi": proceso.get("psi") or {},
        "disco": _disk_stats(ruta),
        "gobernador": {
            str(loc): (est.get("gobernador") or {})
            for loc, est in establecimientos.items()
        },
        "spool": {
            str(loc): (est.get("spool") or {})
            for loc, est in establecimientos.items()
        },
        "fusiones_retenidas": _fusiones_retenidas(ruta),
        "flags_referencia": _flags_config(ruta),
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


def _por_generacion(ms: list[dict]) -> dict:
    por_gen: dict = {}
    for m in ms:
        for loc, est in (m.get("establecimientos") or {}).items():
            if not isinstance(est, dict):
                continue
            gen = str(est.get("generacion") or "")
            key = f"{loc}:{gen}"
            bucket = por_gen.setdefault(key, {
                "local": loc, "generacion": gen,
                "muestras": 0, "camaras_presentes": 0,
                "camaras_configuradas": 0,
                "primer_ts": m.get("ts"), "ultimo_ts": m.get("ts"),
                "pendientes_ult": None, "edad_max_ult": None,
                "metricas_ult": {}, "delta_metricas": {},
                "tendencia_cola": "desconocida",
                "muestras_cola": [],
            })
            bucket["muestras"] += 1
            bucket["ultimo_ts"] = m.get("ts")
            cams = est.get("camaras") or {}
            if isinstance(cams, dict):
                pres = sum(1 for c in cams.values()
                           if isinstance(c, dict) and c.get("presente"))
                bucket["camaras_presentes"] = pres
                bucket["camaras_configuradas"] = len(cams)
            met = est.get("metricas") or {}
            if isinstance(met, dict) and met:
                if not bucket["metricas_ult"]:
                    bucket["_metricas_primera"] = dict(met)
                bucket["metricas_ult"] = dict(met)
            pend = est.get("pendientes")
            if pend is None and isinstance(est.get("metricas"), dict):
                for k in ("pendientes", "deferred_pending", "pending"):
                    if k in est["metricas"]:
                        pend = est["metricas"].get(k)
                        break
            if pend is not None:
                try:
                    pend_i = int(pend)
                    bucket["pendientes_ult"] = pend_i
                    bucket["muestras_cola"].append(pend_i)
                except (TypeError, ValueError):
                    pass
            edad = est.get("edad_max_cola_s")
            if edad is None and isinstance(est.get("metricas"), dict):
                for k in ("edad_max_pendiente_s", "queue_max_age_s"):
                    if k in est["metricas"]:
                        edad = est["metricas"].get(k)
                        break
            if edad is not None:
                try:
                    bucket["edad_max_ult"] = float(edad)
                except (TypeError, ValueError):
                    pass
    for bucket in por_gen.values():
        prim = bucket.pop("_metricas_primera", None) or {}
        ult = bucket.get("metricas_ult") or {}
        if prim and ult:
            delta = {}
            for k, v in ult.items():
                try:
                    pv = prim.get(k, v)
                    delta[k] = int(v) - int(pv)
                except (TypeError, ValueError):
                    continue
            bucket["delta_metricas"] = delta
        serie = bucket.pop("muestras_cola", [])
        if len(serie) >= 2:
            if serie[-1] > serie[0]:
                bucket["tendencia_cola"] = "creciente"
            elif serie[-1] < serie[0]:
                bucket["tendencia_cola"] = "drenando"
            else:
                bucket["tendencia_cola"] = "estable"
        elif len(serie) == 1:
            bucket["tendencia_cola"] = "estable"
    return por_gen


def resumen(out: str, horas: float = 24.0, *, now: float | None = None) -> dict:
    """Comparativa reproducible por generacion (no mezcla contadores).

    V4.6 F10: ademas de la ventana principal, calcula comparativas para
    15 min, 30 min, 1 h, 3 h, 6 h, 24 h y 72 h y la tendencia de colas.
    """
    now = time.time() if now is None else float(now)
    ms = leer_muestras(out, horas=horas, now=now)
    por_gen = _por_generacion(ms)
    intervalos = {}
    for h in VENTANAS_H:
        msw = leer_muestras(out, horas=h, now=now)
        intervalos[str(h)] = {
            "ventana_h": h,
            "muestras": len(msw),
            "desde_utc": _iso(now - h * 3600.0),
            "hasta_utc": _iso(now),
            "por_generacion": _por_generacion(msw),
        }
    # Tendencia de colas (ultima ventana no vacia).
    tendencia = {k: v.get("tendencia_cola")
                 for k, v in por_gen.items()}
    return {"ventana_h": horas, "muestras": len(ms),
            "generado_en_utc": _iso(now),
            "por_generacion": por_gen,
            "intervalos": intervalos,
            "tendencia_colas": tendencia}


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
