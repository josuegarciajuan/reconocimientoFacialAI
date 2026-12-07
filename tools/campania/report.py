"""Informe legible de la campaña (texto) a partir de `informe.json`."""
from __future__ import annotations

import json
import os

from .config import CampaniaConfig


def _fmt(v) -> str:
    return "—" if v is None else (f"{v*100:.1f}%" if isinstance(v, float) and v <= 1 else str(v))


def render(informe: dict) -> str:
    if not informe.get("ok"):
        return f"[campania] sin datos: {informe.get('error', '?')}"
    L = []
    L.append("================ CAMPAÑA DE RECALL ================")
    L.append(f"commit={informe.get('commit') or '?'}  "
             f"generado={informe.get('generated_at')}")
    tot = informe.get("total", {})
    L.append(f"pases exigibles={tot.get('pases_exigibles')}  "
             f"PASS={tot.get('pass')}  FAIL={tot.get('fail')}  "
             f"NO_EVALUABLE={tot.get('no_evaluable')}  "
             f"PENDIENTE={tot.get('pendiente')}  SIN_CARA={tot.get('sin_cara')}")
    L.append(f"recall global={_fmt(tot.get('recall'))}  "
             f"cruces perdidos={tot.get('cruces_perdidos')}  "
             f"cruces espurios={tot.get('cruces_espurios')}")
    gates = informe.get("gates", {})
    for k, v in gates.items():
        L.append(f"  gate {k}: {'OK' if v else 'FALLO'}")
    L.append("")
    L.append(f"{'cam':>4} {'exig':>5} {'PASS':>5} {'FAIL':>5} {'N/E':>4} {'PEND':>4} "
             f"{'recall':>7} {'cruces':>7}")
    for cam in sorted(informe.get("cameras", {})):
        c = informe["cameras"][cam]
        r = c["recall"]
        cr = c.get("cruces", {})
        L.append(f"{cam:>4} {r.get('pases_exigibles', 0):>5} {r.get('pass', 0):>5} "
                 f"{r.get('fail', 0):>5} {r.get('no_evaluable', 0):>4} "
                 f"{r.get('pendiente', 0):>4} "
                 f"{_fmt(r.get('recall')):>7} "
                 f"{cr.get('perdidos', 0)}P/{cr.get('espurios', 0)}E")
    fallos = []
    for cam in sorted(informe.get("cameras", {})):
        for p in informe["cameras"][cam]["pases"]["pases"]:
            if p.get("status") == "FAIL":
                fallos.append((cam, p["ts_ini"], p["ts_fin"]))
    if fallos:
        L.append("")
        L.append("PASES PERDIDOS (FAIL):")
        for cam, ini, fin in fallos[:50]:
            L.append(f"  cam {cam}  {ini:.3f}–{fin:.3f}")
        if len(fallos) > 50:
            L.append(f"  … y {len(fallos)-50} más")
    L.append("===================================================")
    return "\n".join(L)


def load_informe(cfg: CampaniaConfig) -> dict:
    path = os.path.join(cfg.data_dir, "informe.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "error": "falta informe.json"}
