"""Listado de fusiones RETENIDAS para revision (V4.4 U04-A, solo lectura).

Lee el JSONL runtime `motor/logs/merges_retenidas.jsonl` generado por
`consolidar_nacidos._retener_fusion` y lo resume/filtra por motivo, local y
fecha. No modifica nada (la revision humana decide).
"""
from __future__ import annotations

import json
import os
import sys
import time


def cargar(path: str, *, since: float | None = None,
           until: float | None = None, motivo: str | None = None) -> list[dict]:
    out = []
    if not path or not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = float(rec.get("ts") or 0.0)
            if since is not None and ts < since:
                continue
            if until is not None and ts > until:
                continue
            if motivo and str(rec.get("motivo")) != motivo:
                continue
            out.append(rec)
    return out


def resumir(registros: list[dict]) -> dict:
    por_motivo: dict[str, int] = {}
    por_op: dict[str, int] = {}
    for r in registros:
        m = str(r.get("motivo") or "")
        o = str(r.get("op") or "")
        por_motivo[m] = por_motivo.get(m, 0) + 1
        por_op[o] = por_op.get(o, 0) + 1
    return {"total": len(registros), "por_motivo": por_motivo, "por_op": por_op}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Listado de fusiones retenidas")
    ap.add_argument("--ruta", required=True, help="raiz del proyecto")
    ap.add_argument("--motivo", default=None)
    ap.add_argument("--since", type=float, default=None)
    ap.add_argument("--until", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    path = os.path.join(args.ruta, "motor", "logs", "merges_retenidas.jsonl")
    regs = cargar(path, since=args.since, until=args.until, motivo=args.motivo)
    res = {"archivo": path, **resumir(regs), "registros": regs}
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(f"retenidas: {res['total']} por_motivo={res['por_motivo']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
