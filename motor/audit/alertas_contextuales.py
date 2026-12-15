"""Alertas contextuales por cámara (spec 34, solo lectura + baseline).

No todas las cámaras tienen el mismo tráfico: Archivo (20) puede pasar horas
sin actividad de forma normal. Por eso NO se alerta por volumen absoluto: se
alerta por SÍNTOMAS anómalos comparados con el perfil de cada cámara:

  - `camara_sin_frames`: el runner reporta error o frames caducados.
  - `errores_reconexion`: la captura acumula demasiadas reconexiones.
  - `sin_publicaciones`: cámara normalmente activa (según baseline) que en la
    ventana no publicó nada aunque tuvo eventos de movimiento.
  - `descartes_masivos`: muchas decisiones descartadas/diferidas seguidas.
  - `cara_pequena`: predomina `small_face*` (encuadre/ROI a revisar).
  - `cabecera_backpressure`: el broker reemplazó/descartó muchos candidatos
    (global, sin cámara).

Salida: `motor/logs/alertas_contextuales.json` (lo puede leer el panel) y, si
se pide, texto por consola. Reutiliza los cargadores de `embudo_pases`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from motor.audit import embudo_pases as _ep
from motor.audit import ventana as _v

DEF_BASE = os.path.join("motor", "logs", "alertas_contextuales_base.json")
DEF_SALIDA = os.path.join("motor", "logs", "alertas_contextuales.json")

VERDICTOS_PUBLICADOS = {"match", "provisional", "reinforce", "late_new_tentative"}
RAZONES_CARA_PEQUENA = {"small_face", "small_face_existing"}


def _ema(anterior: float | None, nuevo: float, alpha: float = 0.3) -> float:
    if anterior is None:
        return float(nuevo)
    return float(anterior) * (1.0 - alpha) + float(nuevo) * alpha


def evaluar(status: dict, ledger: list[dict], base: dict, *,
            ventana_s: float, stale_s: float = 120.0,
            min_eventos: int = 5, min_decisiones: int = 10,
            reconexiones_max: int = 5,
            backpressure_max: int = 50) -> dict:
    """Calcula alertas y un resumen por cámara a partir de las fuentes.

    Puro (sin ficheros): `base` es el dict cargado previamente.
    """
    alertas: list[dict] = []
    por_cam: dict[str, dict] = {}

    def cam(cid: str) -> dict:
        return por_cam.setdefault(str(cid), {
            "camera_id": str(cid), "eventos": 0, "frames": 0,
            "publicados": 0, "sin_rostro": 0, "decisiones": 0,
            "descartes": 0, "cara_pequena": 0, "reconexiones": 0,
            "frame_age_s": None, "error": "",
        })

    for c in status.get("cameras") or []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("camera_id") or c.get("id") or "")
        if not cid:
            continue
        d = cam(cid)
        d["eventos"] = int(c.get("events") or 0)
        d["frames"] = int(c.get("frames") or 0)
        d["reconexiones"] = int(c.get("reconnects") or 0)
        d["frame_age_s"] = c.get("frame_age_s")
        d["error"] = str(c.get("error") or c.get("last_error") or "")
        edad = d["frame_age_s"]
        if d["error"] and (edad is None or float(edad) > stale_s):
            alertas.append({
                "camera_id": cid, "codigo": "camara_sin_frames",
                "severidad": "alta",
                "mensaje": f"cam_{cid} sin frames utilizables: {d['error'][:120]}",
                "datos": {"frame_age_s": edad, "error": d["error"][:200]},
            })
        elif edad is not None and float(edad) > stale_s:
            alertas.append({
                "camera_id": cid, "codigo": "camara_sin_frames",
                "severidad": "alta",
                "mensaje": f"cam_{cid} lleva {float(edad):.0f}s sin frames",
                "datos": {"frame_age_s": edad},
            })
        if d["reconexiones"] >= reconexiones_max:
            alertas.append({
                "camera_id": cid, "codigo": "errores_reconexion",
                "severidad": "media",
                "mensaje": f"cam_{cid}: {d['reconexiones']} reconexiones RTSP",
                "datos": {"reconecta": d["reconexiones"]},
            })

    for rec in ledger or []:
        if not isinstance(rec, dict):
            continue
        cid = str(rec.get("camera_id") or "")
        if not cid:
            continue
        d = cam(cid)
        d["decisiones"] += 1
        verdict = str(rec.get("verdict") or "")
        reason = str(rec.get("reason") or "")
        if rec.get("sin_rostro") or not rec.get("person"):
            d["sin_rostro"] += 1
        elif verdict in VERDICTOS_PUBLICADOS:
            d["publicados"] += 1
        if verdict in ("discard", "defer"):
            d["descartes"] += 1
        if reason in RAZONES_CARA_PEQUENA:
            d["cara_pequena"] += 1

    horas = max(ventana_s / 3600.0, 1e-6)
    for cid, d in sorted(por_cam.items()):
        perfil = (base.get("camaras") or {}).get(cid) or {}
        pub_hora = float(perfil.get("pub_por_hora") or 0.0)
        # Solo alertamos por "no publica" si la propia cámara suele publicar.
        if d["publicados"] == 0 and pub_hora >= 1.0 and d["eventos"] >= min_eventos:
            alertas.append({
                "camera_id": cid, "codigo": "sin_publicaciones",
                "severidad": "media",
                "mensaje": (f"cam_{cid} no publicó en la ventana pese a "
                            f"{d['eventos']} eventos (habitual {pub_hora:.1f}/h)"),
                "datos": {"eventos": d["eventos"], "pub_por_hora": pub_hora},
            })
        if d["decisiones"] >= min_decisiones:
            ratio = d["descartes"] / d["decisiones"]
            if ratio >= 0.7:
                alertas.append({
                    "camera_id": cid, "codigo": "descartes_masivos",
                    "severidad": "media",
                    "mensaje": (f"cam_{cid}: {d['descartes']}/{d['decisiones']} "
                                "decisiones descartadas o diferidas"),
                    "datos": {"ratio": round(ratio, 3), "descartes": d["descartes"]},
                })
            ratio_peq = d["cara_pequena"] / d["decisiones"]
            if ratio_peq >= 0.5:
                alertas.append({
                    "camera_id": cid, "codigo": "cara_pequena",
                    "severidad": "baja",
                    "mensaje": (f"cam_{cid}: predominan caras pequeñas "
                                f"({d['cara_pequena']}/{d['decisiones']}): "
                                "revisar encuadre/ROI"),
                    "datos": {"ratio": round(ratio_peq, 3)},
                })
        d["pub_por_hora"] = round(d["publicados"] / horas, 2)

    # Global: backpressure del broker (si el status lo trae).
    broker = (status or {}).get("broker") or {}
    sustituidos = int(broker.get("dropped_replaced") or 0)
    protegidos = int(broker.get("dropped_protected") or 0)
    if sustituidos >= backpressure_max:
        alertas.append({
            "camera_id": None, "codigo": "cabecera_backpressure",
            "severidad": "media",
            "mensaje": (f"broker: {sustituidos} candidatos reemplazados "
                        f"({protegidos} protegidos)"),
            "datos": {"dropped_replaced": sustituidos,
                      "dropped_protected": protegidos},
        })

    return {
        "generado_en": time.time(),
        "ventana_s": round(ventana_s, 1),
        "alertas": alertas,
        "camaras": list(por_cam.values()),
    }


def actualizar_base(base: dict, reporte: dict, ventana_s: float) -> dict:
    """Actualiza la EMA de publicaciones/hora por cámara (solo si hay muestra)."""
    if ventana_s < 1800:
        return base
    salida = {"camaras": dict(base.get("camaras") or {})}
    for d in reporte.get("camaras") or []:
        cid = str(d["camera_id"])
        if not d.get("decisiones") and not d.get("eventos"):
            continue
        prev = float((salida["camaras"].get(cid) or {}).get("pub_por_hora") or 0.0)
        nueva = _ema(prev if cid in salida["camaras"] else None,
                     float(d.get("pub_por_hora") or 0.0))
        salida["camaras"][cid] = {
            "pub_por_hora": round(nueva, 3),
            "actualizado_en": time.time(),
        }
    return salida


def cargar_base(ruta: str, base_path: str) -> dict:
    path = base_path if os.path.isabs(base_path) else os.path.join(ruta, base_path)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"camaras": {}}


def guardar_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def construir(ruta: str, local_id: str, *, since="-2h", base_path=DEF_BASE,
              stale_s: float = 120.0, ahora: float | None = None) -> dict:
    t0 = _v.parse_instante(since, ahora=ahora)
    ahora = time.time() if ahora is None else float(ahora)
    ventana_s = max(1.0, ahora - (t0 if t0 is not None else ahora - 7200.0))
    status = _ep.cargar_status(ruta)
    ledger = _ep.cargar_ledger(ruta, local_id, since=t0)
    base = cargar_base(ruta, base_path)
    return evaluar(status, ledger, base, ventana_s=ventana_s, stale_s=stale_s)


def imprimir_texto(reporte: dict) -> None:
    print("== Alertas contextuales ==")
    alertas = reporte.get("alertas") or []
    if not alertas:
        print("  sin alertas")
    for a in alertas:
        cam = a.get("camera_id") or "global"
        print(f"  [{a['severidad']}] {a['codigo']} ({cam}): {a['mensaje']}")
    print("\nCámaras:")
    print("cam  eventos  pub  sin_rostro  decisiones  descartes  cara_peq  recon")
    for d in reporte.get("camaras") or []:
        print(f"{d['camera_id']:>3}  {d['eventos']:>7}  {d['publicados']:>3}  "
              f"{d['sin_rostro']:>10}  {d['decisiones']:>10}  "
              f"{d['descartes']:>9}  {d['cara_pequena']:>8}  {d['reconexiones']:>5}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--since", default="-2h",
                    help="ventana (ISO, epoch, -2h, hoy)")
    ap.add_argument("--stale-s", type=float, default=120.0)
    ap.add_argument("--base", default=DEF_BASE)
    ap.add_argument("--salida", default=DEF_SALIDA)
    ap.add_argument("--no-guardar", action="store_true")
    ap.add_argument("--actualizar-base", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(_normalizar_since(argv))

    rep = construir(args.ruta, args.local_id, since=args.since,
                    base_path=args.base, stale_s=args.stale_s)
    if not args.no_guardar:
        out = args.salida if os.path.isabs(args.salida) else os.path.join(args.ruta, args.salida)
        guardar_json(out, rep)
    if args.actualizar_base:
        base = cargar_base(args.ruta, args.base)
        nueva = actualizar_base(base, rep, rep.get("ventana_s") or 0.0)
        bp = args.base if os.path.isabs(args.base) else os.path.join(args.ruta, args.base)
        guardar_json(bp, nueva)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        imprimir_texto(rep)
    return 0


def _normalizar_since(argv: list[str] | None) -> list[str]:
    """Convierte `--since -2h` en `--since=-2h`."""
    args = list(sys.argv[1:] if argv is None else argv)
    for i, arg in enumerate(args[:-1]):
        if arg == "--since" and args[i + 1].startswith("-"):
            try:
                float(args[i + 1])
                continue
            except ValueError:
                pass
            args[i] = arg + "=" + args[i + 1]
            del args[i + 1]
            break
    return args


if __name__ == "__main__":
    sys.exit(main())
