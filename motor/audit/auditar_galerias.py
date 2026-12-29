"""Salud de galerías: informe y purga de outliers (SOLO LECTURA por defecto).

Detecta galerías "imán" (contaminadas) y encodings que no se parecen a su
propia persona. Con `--purgar-outliers` los retira de la galería (con snapshot
reversible en `motor/backups`). No mueve fotos ni divide identidades todavía:
eso requiere la procedencia `foto_id` por encoding.

Uso:
    python -m motor.audit.auditar_galerias --ruta . --local-id 1
    python -m motor.audit.auditar_galerias --ruta . --local-id 1 --purgar-outliers
"""
from __future__ import annotations

import argparse
import copy
import os
import sys
import time

from motor.core.store import FaceStore


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--min-coh", type=float, default=0.30)
    ap.add_argument("--purgar-outliers", action="store_true")
    ap.add_argument("--purgar-calidad", type=float, default=0.0,
                    help="retira de las fichas en cuarentena (purity_suspect) "
                         "los encodings con quality < N (snapshot reversible)")
    ap.add_argument("--detalle", action="store_true")
    args = ap.parse_args(argv)

    from motor.core import gallery_health

    store = FaceStore(
        f"{args.ruta}/motor/bbdd_reconocimiento/{args.local_id}/face_enc_v2")
    rep = gallery_health.report(store, min_coh=args.min_coh)
    rep.sort(key=lambda r: (r["coherence"], -r["n"]))
    sospechosas = [r for r in rep if r["suspect"]]
    con_outliers = [r for r in rep if r["outliers"]]
    print(f"galerías analizadas: {len(rep)}")
    print(f"  sospechosas (coherencia < {args.min_coh}): {len(sospechosas)}")
    for r in sospechosas:
        print(f"    {r['cod'][:10]} n={r['n']:3d} coh={r['coherence']:.2f} "
              f"outliers={r['outliers']} grupos={r['split']}")
    print(f"  con outliers: {len(con_outliers)} "
          f"({sum(len(r['outliers']) for r in con_outliers)} encodings)")
    if args.detalle:
        for r in rep:
            print(f"  {r['cod'][:10]} n={r['n']:3d} coh={r['coherence']:.2f} "
                  f"out={r['outliers']}")

    if args.purgar_calidad > 0:
        # Limpieza de plantillas de baja calidad en fichas en cuarentena
        # (`purity_suspect`): son borrosas/lejanas y hunden el p5 interno; la
        # ficha queda vetada para siempre y sus matches se difieren. Se retiran
        # con snapshot reversible (nunca se deja la ficha sin plantillas).
        from motor.core.backup import new_backup_dir
        from motor.core.gallery_health import purity, purity_suspect
        sospechosas2 = [c for c in store.persons()
                        if purity_suspect(store, c, 0.20)]
        if sospechosas2:
            out_dir = new_backup_dir(args.ruta, "galerias_calidad")
            store.save_snapshot_bytes(os.path.join(out_dir, "face_enc_v2.bak"))
            total = 0
            for cod in sospechosas2:
                p = store.person(cod)
                if not p:
                    continue
                q = list(p.get("quality") or [])
                idx = {i for i, v in enumerate(q)
                       if float(v or 0.0) < float(args.purgar_calidad)}
                if not idx or len(q) - len(idx) < 2:
                    continue
                newp = copy.deepcopy(p)
                for k in ("encodings", "quality", "poses", "added_at",
                          "sources", "sil"):
                    lst = newp.get(k)
                    if isinstance(lst, list) and len(lst) == len(q):
                        newp[k] = [v for i, v in enumerate(lst)
                                   if i not in idx]
                store.restore_person(cod, newp)
                total += len(idx)
                ahora = purity(store, cod)
                print(f"  {cod[:10]} purgados {len(idx)} encodings "
                      f"(quedan {len(newp.get('encodings') or [])}); "
                      f"p5={ahora['p5']} suspect={purity_suspect(store, cod, 0.20)}")
            with open(os.path.join(out_dir, "journal.jsonl"), "a",
                      encoding="utf-8") as fh:
                fh.write('{"ts": %f, "op": "purga_calidad", "encodings": %d, '
                         '"min_quality": %f}\n'
                         % (time.time(), total, float(args.purgar_calidad)))
            print(f"purgados {total} encodings de baja calidad "
                  f"(snapshot en {out_dir})")
        else:
            print("  sin fichas en cuarentena por pureza")
        return 0

    if not args.purgar_outliers:
        return 0

    # Purga reversible: snapshot del store y retirada de outliers por persona.
    from motor.core.backup import new_backup_dir
    out_dir = new_backup_dir(args.ruta, "galerias")
    store.save_snapshot_bytes(os.path.join(out_dir, "face_enc_v2.bak"))
    total = 0
    for r in con_outliers:
        p = store.person(r["cod"])
        if not p:
            continue
        newp = copy.deepcopy(p)
        idx = set(r["outliers"])
        for k in ("encodings", "quality", "poses", "added_at", "sources", "sil"):
            lst = newp.get(k)
            if isinstance(lst, list):
                newp[k] = [v for i, v in enumerate(lst) if i not in idx]
        if newp.get("encodings"):
            store.restore_person(r["cod"], newp)
            total += len(idx)
    with open(os.path.join(out_dir, "journal.jsonl"), "a", encoding="utf-8") as fh:
        fh.write('{"ts": %f, "op": "purga_outliers", "encodings": %d}\n'
                 % (time.time(), total))
    print(f"purgados {total} encodings outlier (snapshot en {out_dir})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
