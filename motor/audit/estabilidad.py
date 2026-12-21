"""Series temporales de estabilidad de colas/pendientes (V4.4 U00.04).

Construye series a intervalos regulares y distingue un PICO que se DRENA de una
ACUMULACION sostenida. CPU y PSI son diagnostico, no criterios de rechazo; un
P95 alto no es un fallo por si mismo.

Entrada: lista de muestras ordenadas por `ts` (epoch), cada una con:
  ts (epoch), pendientes (int), edad_max (s), entrada (int), salida (int),
  recuperados (int, opcional), perdidos (int, opcional),
  terminal_s (lista de tiempos hasta resultado terminal, opcional).
"""
from __future__ import annotations

import json
import sys


def _f(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def construir_series(muestras: list[dict]) -> dict:
    """Calcula series derivadas y clasifica la dinamica de la cola."""
    ms = sorted([m for m in (muestras or []) if isinstance(m, dict)],
                key=lambda m: _f(m.get("ts")))
    serie = []
    for i, m in enumerate(ms):
        dt = 0.0
        if i > 0:
            dt = max(0.0, _f(m.get("ts")) - _f(ms[i - 1].get("ts")))
        mins = (dt / 60.0) if dt > 0 else 0.0
        entrada = _f(m.get("entrada"))
        salida = _f(m.get("salida"))
        serie.append({
            "ts": _f(m.get("ts")),
            "dt_s": round(dt, 3),
            "pendientes": int(_f(m.get("pendientes"))),
            "edad_max_s": _f(m.get("edad_max")),
            "entrada_por_min": round(entrada / mins, 2) if mins > 0 else None,
            "salida_por_min": round(salida / mins, 2) if mins > 0 else None,
            "recuperados": int(_f(m.get("recuperados"))),
            "perdidos": int(_f(m.get("perdidos"))),
        })
    pend = [s["pendientes"] for s in serie]
    dinamica = "sin_datos"
    pico_idx = None
    drenado = None
    if pend:
        pico = max(pend)
        pico_idx = pend.index(pico)
        base_inicial = sum(pend[:max(1, pico_idx)]) / max(1, pico_idx) if pico_idx else pend[0]
        final = pend[-1]
        tol = max(1.0, 0.1 * max(1.0, base_inicial))
        if pico <= base_inicial + tol:
            dinamica = "estable"
            drenado = True
        elif final <= base_inicial + tol:
            dinamica = "pico_drenado"
            drenado = True
        else:
            dinamica = "acumulacion_sostenida"
            drenado = False
    terminal = []
    for m in ms:
        for v in (m.get("terminal_s") or []):
            terminal.append(_f(v))
    terminal_sorted = sorted(terminal)
    p50 = p95 = p99 = None
    if terminal_sorted:
        def _p(pct):
            k = min(len(terminal_sorted) - 1,
                    int(round(pct * (len(terminal_sorted) - 1))))
            return terminal_sorted[k]
        p50, p95, p99 = _p(0.50), _p(0.95), _p(0.99)
    return {
        "n_muestras": len(serie),
        "serie": serie,
        "pico_pendientes": (max(pend) if pend else 0),
        "pico_indice": pico_idx,
        "pendientes_final": (pend[-1] if pend else 0),
        "dinamica": dinamica,
        "drenado_tras_pico": drenado,
        "terminal_p50_s": p50, "terminal_p95_s": p95, "terminal_p99_s": p99,
        "recuperados_total": sum(s["recuperados"] for s in serie),
        "perdidos_total": sum(s["perdidos"] for s in serie),
    }


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Series de estabilidad (solo lectura)")
    ap.add_argument("--muestras", required=True,
                    help="JSON con lista de muestras o {'muestras': [...]}")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    with open(args.muestras, encoding="utf-8") as fh:
        data = json.load(fh)
    ms = data.get("muestras") if isinstance(data, dict) else data
    res = construir_series(ms or [])
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"dinamica={res['dinamica']} pico={res['pico_pendientes']} "
              f"final={res['pendientes_final']} p50/p95/p99="
              f"{res['terminal_p50_s']}/{res['terminal_p95_s']}/{res['terminal_p99_s']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
