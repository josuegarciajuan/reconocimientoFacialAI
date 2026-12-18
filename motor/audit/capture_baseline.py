#!/usr/bin/env python3
"""Línea base de métricas de captura facial V3 (F0) — solo lectura.

Arranca la captura periódica de ``motor.core.capture_metrics`` y escribe el
informe inicial (JSON + resumen legible) **separado por establecimiento y
cámara**. No decodifica vídeo ni modifica el estado de los motores: se puede
ejecutar contra ficheros/estado en solo lectura (o con ``--status-file``).

Ejemplos:
    python3 -m motor.audit.capture_baseline --ruta .
    python3 -m motor.audit.capture_baseline --ruta . --intervalo 10 \\
        --iteraciones 6 --salida-json /tmp/opencode/base.json \\
        --salida-md /tmp/opencode/base.md
    python3 -m motor.audit.capture_baseline --ruta . --duracion-s 60 \\
        --camaras-config /ruta/camaras.json --json
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from motor.core import capture_metrics as cm

DEFAULT_INTERVAL_S = cm.DEFAULT_INTERVAL_S
#: Tope de iteraciones guardadas en el historial agregado (acotado en memoria
#: y en el JSON; 720 × 10 s = 2 h). Los contadores del motor son acumulados y
#: los deltas por generación ya se calculan en `AcumuladorIntervalos`.
MAX_HISTORIAL = 720


def _escribir_texto(path: str, texto: str) -> str:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(texto)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def formatear_markdown(informe: dict) -> str:
    """Resumen legible en Markdown (cabecera + establecimientos y cámaras)."""
    lineas = [
        f"# Línea base de captura — {informe.get('generado_en')}",
        "",
        f"- intervalo de captura: {informe.get('intervalo_s')} s",
        f"- coste por toma: {informe.get('coste_colecta_s')} s "
        f"(amortizado {informe.get('coste_amortizado_s')} s; "
        f"≈ {informe.get('coste_cpu_pct_estimado')} % de una CPU; "
        f"barrido /proc cada {informe.get('proc_refresh_s')} s)",
    ]
    res = informe.get("resumen") or {}
    lineas.append(
        f"- cámaras configuradas: {res.get('camaras_configuradas')} "
        f"(presentes {res.get('camaras_presentes')}, "
        f"ausentes {res.get('camaras_ausentes')})")
    proc = informe.get("proceso") or {}
    rf = proc.get("rf_stream") or {}
    lineas.append(
        f"- procesos rf-stream: {rf.get('procesos')} · "
        f"RSS {round((rf.get('rss_kb') or 0) / 1024, 1)} MB · "
        f"CPU intervalo {rf.get('cpu_pct_intervalo')} %")
    psi = (proc.get("psi") or {}).get("cpu") or {}
    if psi.get("some"):
        lineas.append(f"- PSI cpu avg10: {psi['some'].get('avg10')} %")
    for local in sorted(informe.get("establecimientos") or {},
                        key=lambda x: (len(x), x)):
        est = informe["establecimientos"][local]
        lineas += ["", f"## Establecimiento {local} — {est.get('nombre')}", ""]
        lineas.append(
            f"- presente: {est.get('presente')} · modo: {est.get('modo')} · "
            f"generación: `{est.get('generacion')}` · "
            f"transcurrido: {est.get('transcurrido_s')} s · "
            f"salud: {(est.get('salud') or {}).get('state')}")
        m = est.get("metricas") or {}
        if m:
            lineas.append(
                "- métricas: " + ", ".join(f"{k}={v}" for k, v in m.items()
                                           if k in (
                                               "eventos_abiertos",
                                               "candidatos_generados",
                                               "candidatos_reemplazados",
                                               "candidatos_caducados",
                                               "inferencias",
                                               "inferencias_reales",
                                               "intentos_detector_ok_faces",
                                               "intentos_detector_ok_empty",
                                               "intentos_detector_error",
                                               "intentos_post_failure",
                                               "eventos_con_inferencia_real",
                                               "eventos_sin_inferencia",
                                               "caras_detectadas",
                                               "caras_conservadas",
                                               "fotografias_clasificables",
                                               "hq_queued", "rescue_queued")))
        motivos = est.get("motivos_rechazo") or {}
        for nombre in ("discard", "defer", "admission"):
            if motivos.get(nombre):
                lineas.append(f"- motivos {nombre}: {motivos[nombre]}")
        cams = est.get("camaras") or {}
        if cams:
            lineas += [
                "",
                "| Cámara | Presente | Estado | fps60 | edad_s | recon | frames | eventos | cruces |",
                "|---|---|---|---:|---:|---:|---:|---:|---:|",
            ]
            for cid in sorted(cams, key=lambda c: (len(c), c)):
                c = cams[cid]
                md = c.get("medidores") or {}
                cc = c.get("contadores") or {}
                lineas.append(
                    "| {cid} | {pres} | {est} | {fps} | {edad} | {rec} | "
                    "{fr} | {ev} | {cr} |".format(
                        cid=cid, pres=c.get("presente"),
                        est=c.get("estado"),
                        fps=md.get("fps_procesado_60s"),
                        edad=md.get("edad_frame_s"),
                        rec=cc.get("reconnects"),
                        fr=cc.get("frames"), ev=cc.get("events"),
                        cr=cc.get("crossings")))
    return "\n".join(lineas) + "\n"


def ejecutar_captura(*, ruta: str = ".", intervalo_s: float = DEFAULT_INTERVAL_S,
                     iteraciones: int = 1, duracion_s: float | None = None,
                     proc_refresh_s: float | None = None,
                     locales: list[str] | None = None,
                     status_files: dict[str, str] | None = None,
                     camaras_config=None, archivo_camaras: str | None = None,
                     permitir_php: bool = True, proc_root: str = "/proc",
                     dormir=time.sleep, reloj=None) -> dict:
    """Ejecuta la captura periódica y devuelve el informe con historial."""
    rec = cm.RecolectorCaptura(
        ruta, interval_s=intervalo_s, proc_refresh_s=proc_refresh_s,
        locales=locales, status_files=status_files,
        camaras_config=camaras_config, archivo_camaras=archivo_camaras,
        permitir_php=permitir_php, proc_root=proc_root, reloj=reloj)
    intentos = max(1, int(iteraciones or 1))
    inicio = time.monotonic()
    informes: list[dict] = []
    i = 0
    while True:
        i += 1
        informe = rec.recolectar()
        informes.append(informe)
        if i >= intentos:
            if duracion_s is None or (time.monotonic() - inicio) >= float(duracion_s):
                break
        if duracion_s is not None and (time.monotonic() - inicio) >= float(duracion_s):
            break
        pausa = rec.interval_s
        if duracion_s is not None:
            pausa = min(pausa, max(0.0, float(duracion_s) - (time.monotonic() - inicio)))
        if pausa > 0:
            dormir(pausa)
    final = dict(informes[-1])
    if len(informes) > 1:
        final["muestreo"] = {
            "iteraciones": len(informes),
            "intervalo_s": rec.interval_s,
            "inicio_en": informes[0].get("generado_en"),
            "fin_en": informes[-1].get("generado_en"),
            "historial_limitado": len(informes) > MAX_HISTORIAL,
            "historial": [
                {
                    "ts": inf.get("ts"),
                    "generado_en": inf.get("generado_en"),
                    "coste_colecta_s": inf.get("coste_colecta_s"),
                    "incrementos": {
                        local: est.get("metricas_incremento")
                        for local, est in (
                            inf.get("resumen", {}).get("establecimientos") or {}
                        ).items()
                    },
                    "reinicios": {
                        local: bool((inf.get("establecimientos") or {})
                                    .get(local, {}).get("reinicio"))
                        for local in (inf.get("establecimientos") or {})
                    },
                    "camaras_incrementos": {
                        local: {
                            cid: cam.get("incrementos")
                            for cid, cam in (est.get("camaras") or {}).items()
                        }
                        for local, est in (inf.get("establecimientos") or {}).items()
                    },
                }
                for inf in informes[-MAX_HISTORIAL:]
            ],
        }
    return final


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto")
    ap.add_argument("--intervalo", type=float,
                    default=float(os.environ.get(cm.ENV_INTERVALO,
                                                DEFAULT_INTERVAL_S)),
                    help="segundos entre tomas (default 10)")
    ap.add_argument("--iteraciones", type=int, default=1,
                    help="número de tomas (default 1; >1 = captura periódica)")
    ap.add_argument("--duracion-s", type=float, default=None,
                    help="captura periódica hasta cubrir esta duración")
    ap.add_argument("--locales", default=None,
                    help="locales separados por coma (default: todos)")
    ap.add_argument("--status-file", action="append", default=[],
                    help="LOCAL=RUTA del estado (repetible)")
    ap.add_argument("--camaras-config", default=None,
                    help="JSON con cámaras configuradas")
    ap.add_argument("--no-php", action="store_true",
                    help="no consultar cámaras configuradas vía ws.php")
    ap.add_argument("--proc-root", default="/proc",
                    help="raíz de /proc (default /proc)")
    ap.add_argument("--proc-refresh-s", type=float, default=None,
                    help="cada cuántos segundos reinyectar el barrido de /proc (default 60)")
    ap.add_argument("--salida-json", default=None,
                    help="escribe el informe JSON en esta ruta")
    ap.add_argument("--salida-md", default=None,
                    help="escribe el resumen legible en esta ruta")
    ap.add_argument("--json", action="store_true", help="salida JSON por stdout")
    args = ap.parse_args(argv)

    locales = [x.strip() for x in args.locales.split(",") if x.strip()] \
        if args.locales else None
    status_files: dict[str, str] = {}
    for item in args.status_file:
        if "=" in item:
            local, path = item.split("=", 1)
            status_files[local.strip()] = path.strip()

    informe = ejecutar_captura(
        ruta=args.ruta, intervalo_s=args.intervalo,
        iteraciones=args.iteraciones, duracion_s=args.duracion_s,
        proc_refresh_s=args.proc_refresh_s,
        locales=locales, status_files=status_files or None,
        archivo_camaras=args.camaras_config,
        permitir_php=not args.no_php, proc_root=args.proc_root)
    if args.salida_json:
        cm.escribir_json(args.salida_json, informe)
    if args.salida_md:
        _escribir_texto(args.salida_md, formatear_markdown(informe))
    if args.json:
        import json
        print(json.dumps(informe, ensure_ascii=False, indent=1))
    else:
        print(cm.formatear_resumen(informe))
    return 0


if __name__ == "__main__":
    sys.exit(main())
