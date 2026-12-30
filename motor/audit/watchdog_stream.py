#!/usr/bin/env python3
"""V4.12 — vigilante externo del motor de stream.

El 29-dic `rf-stream` quedó colgado 18 h con systemd en `active`: un servicio
vivo no es un servicio capturando. Este proceso comprueba la salud REAL de la
captura leyendo el fichero de estado que escribe el runner:

  - el fichero de estado se renueva (el hilo de estado sigue vivo);
  - el latido de inferencia es reciente (los consumidores no están bloqueados);
  - hay cámaras recibiendo fotogramas últimos;
  - no hay una parada anunciada (`lifecycle.stopping`).

Si algo falla, reinicia la unidad con `systemctl restart` (salvo que esté
deshabilitada: motor en standby deliberado). Registra cada actuación en un
JSONL para auditoría y sale con código 1 si hubo anomalía.

Uso:
  python3 -m motor.audit.watchdog_stream --status motor/logs/stream_status.json \
      --unit rf-stream --reiniciar --log motor/logs/watchdog.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time


def evaluar(path: str, *, ahora: float | None = None,
            max_estado_s: float = 180.0, max_latido_s: float = 120.0,
            min_camaras: int = 1, calentamiento_s: float = 120.0) -> dict:
    """Estado de salud de captura según el fichero de estado del runner."""
    ahora = float(time.time() if ahora is None else ahora)
    res = {"ok": False, "motivos": [], "status": str(path),
           "edad_estado_s": None, "latido_inferencia_s": None,
           "camaras_con_frames": None, "health": None, "stopping": None,
           "calentando": False}
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        res["motivos"].append("sin_estado")
        return res
    res["edad_estado_s"] = round(max(0.0, ahora - mtime), 1)
    if res["edad_estado_s"] > float(max_estado_s):
        res["motivos"].append(f"estado_obsoleto:{res['edad_estado_s']}s")
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        res["motivos"].append("estado_ilegible")
        return res
    if not isinstance(st, dict):
        res["motivos"].append("estado_invalido")
        return res
    try:
        ts = float(st.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    if ts > 0.0 and (ahora - ts) > float(max_estado_s):
        res["motivos"].append(f"ts_obsoleto:{round(ahora - ts, 1)}s")
    # Durante el arranque (modelos, apertura de cámaras, reparto inicial) es
    # normal tener 0 cámaras o latido joven: no se reinicia por eso. El 30-dic
    # el vigilante reinició rf-stream a los 13 s de un despliegue por esto.
    try:
        elapsed = float(st.get("elapsed_s") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    calentando = elapsed < float(calentamiento_s)
    res["calentando"] = bool(calentando)
    health = st.get("health") or {}
    res["health"] = health.get("state") if isinstance(health, dict) else None
    life = st.get("lifecycle") or {}
    stopping = bool(isinstance(life, dict) and life.get("stopping"))
    res["stopping"] = stopping
    hb = st.get("heartbeat") or {}
    if isinstance(hb, dict):
        age = hb.get("inference_heartbeat_age_s")
        try:
            age_f = float(age) if age is not None else None
        except (TypeError, ValueError):
            age_f = None
        res["latido_inferencia_s"] = age_f
        if age_f is None:
            if not calentando:
                res["motivos"].append("sin_latido_inferencia")
        elif age_f > float(max_latido_s) and not calentando:
            res["motivos"].append(f"inferencia_bloqueada:{age_f:.0f}s")
        cf = hb.get("cameras_con_frames_30s")
        try:
            cf_n = int(cf) if cf is not None else None
        except (TypeError, ValueError):
            cf_n = None
        res["camaras_con_frames"] = cf_n
        if cf_n is not None and cf_n < int(min_camaras) and not calentando:
            res["motivos"].append(f"sin_captura:{cf_n}_camaras")
        alive = hb.get("inference_alive")
        if alive is False:
            res["motivos"].append("inferencia_muerta")
    else:
        res["motivos"].append("sin_heartbeat")
    if stopping:
        # Parada en curso (reinicio del despliegue): no es una anomalía.
        res["motivos"] = [m for m in res["motivos"]
                          if not m.startswith(("estado_obsoleto", "ts_obsoleto"))]
        res["parada_en_curso"] = True
    res["ok"] = not res["motivos"]
    return res


def _unidad_habilitada(unit: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "is-enabled", "--quiet", unit],
                           timeout=10)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _reiniciar(unit: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "restart", unit], timeout=60)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _log(path: str | None, row: dict) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Vigilante del motor de stream")
    ap.add_argument("--status", required=True)
    ap.add_argument("--unit", default="")
    ap.add_argument("--reiniciar", action="store_true")
    ap.add_argument("--log", default="")
    ap.add_argument("--max-estado-s", type=float, default=180.0)
    ap.add_argument("--max-latido-s", type=float, default=120.0)
    ap.add_argument("--min-camaras", type=int, default=1)
    ap.add_argument("--silencio-ok", action="store_true",
                    help="no escribir nada cuando todo está bien")
    args = ap.parse_args(argv)
    res = evaluar(args.status, max_estado_s=args.max_estado_s,
                  max_latido_s=args.max_latido_s,
                  min_camaras=args.min_camaras)
    accion = "ninguna"
    if not res["ok"]:
        if args.reiniciar and args.unit:
            if res.get("parada_en_curso"):
                accion = "omitido_parada_en_curso"
            elif not _unidad_habilitada(args.unit):
                accion = "omitido_standby"
            else:
                ok = _reiniciar(args.unit)
                accion = "reiniciado" if ok else "reinicio_fallido"
        else:
            accion = "solo_aviso"
    res["accion"] = accion
    res["ts"] = time.time()
    res["unit"] = args.unit
    if not res["ok"] or not args.silencio_ok:
        print(json.dumps(res, ensure_ascii=False), flush=True)
    if not res["ok"] or accion.startswith("reinici"):
        _log(args.log or None, res)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
