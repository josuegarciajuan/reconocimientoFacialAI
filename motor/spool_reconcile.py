#!/usr/bin/env python3
"""Reconciliación NO destructiva del spool de evidencia (RF V4.1/R01.6).

Objetivo: clasificar el histórico de paquetes (≈27 000 en producción) sin
borrar nada ni reproducir eventos masivamente sobre el sistema vivo.

Modos (todos seguros; ``--apply`` NO borra):
- Por defecto **dry-run**: solo informa.
- ``--local N``      filtra por local (1/3).
- ``--since/--until`` filtran por ``created_at`` (epoch o ISO-8601).
- ``--limit N`` / ``--offset N`` para trabajo incremental y reanudable.
- ``--max-work-s S`` acota el tiempo de inspección por ejecución.
- ``--states`` elige estados (por defecto ``pending``).
- ``--rebuild-usage`` reconstruye el contador incremental (``.usage.json``).
- ``--recover-claims S`` devuelve a ``pending`` reclamaciones abandonadas.

Categorías de cada paquete:
- ``corrupto``: falla la verificación de integridad.
- ``incompleto``: manifiesto OK pero sin JPEG o con fichero ausente.
- ``duplicado``: misma evidencia lógica que otro paquete del lote.
- ``ya_publicado``: su ``event_id`` aparece en el ledger de publicación.
- ``pendiente_recuperable``: íntegro y no publicado (candidato a revisión).
- ``desconocido``: sin ``event_id`` / manifiesto incompleto.

Nunca borra paquetes: eliminar/purgar requiere autorización del propietario.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

from motor.core.evidence_spool import STATES, EvidenceSpool


def _parse_ts(valor: str | None) -> float | None:
    if valor is None:
        return None
    try:
        return float(valor)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(valor).timestamp()
    except ValueError:
        return None


def _load_published_events(project_root: str, local: int | None) -> set[str]:
    base = os.path.join(project_root, "motor", "stream_published")
    events: set[str] = set()
    if not os.path.isdir(base):
        return events
    for name in os.listdir(base):
        if not name.endswith(".jsonl"):
            continue
        if local is not None and not name.startswith(f"{local}."):
            continue
        try:
            with open(os.path.join(base, name), encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ev = rec.get("event_id")
                    if ev:
                        events.add(str(ev))
        except OSError:
            continue
    return events


def _packet_dirs(spool: EvidenceSpool, states: tuple[str, ...]):
    for state in states:
        if state not in STATES:
            continue
        for d in spool._packet_dirs(state):
            yield state, d


def classify_packet(spool: EvidenceSpool, path, published: set[str],
                    seen_logical: set[str]) -> dict:
    problems = spool.verify(path)
    try:
        manifest_path = path / "manifest.json"
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"categoria": "corrupto", "motivo": "; ".join(problems) or "manifiesto",
                "event_id": None, "packet_id": path.name}
    event_id = raw.get("event_id") or None
    files = raw.get("files") or {}
    base = {"event_id": event_id, "packet_id": raw.get("packet_id") or path.name,
            "local_id": raw.get("local_id"), "camera_id": raw.get("camera_id")}
    if problems:
        # Solo faltan ficheros -> incompleto; cualquier otro problema -> corrupto.
        if all(p.startswith("falta ") for p in problems):
            return {**base, "categoria": "incompleto",
                    "motivo": "; ".join(problems)}
        return {**base, "categoria": "corrupto", "motivo": "; ".join(problems)}
    if not files or any(not (path / f).is_file() for f in files.values()):
        return {**base, "categoria": "incompleto", "motivo": "sin jpeg o fichero ausente"}
    if not event_id:
        return {**base, "categoria": "desconocido", "motivo": "sin event_id"}
    cands = raw.get("candidates") or []
    frames = sorted(str(c.get("frame_idx")) for c in cands if isinstance(c, dict))
    logical = f"{event_id}|{raw.get('camera_id')}|{','.join(frames)}"
    if logical in seen_logical:
        return {**base, "categoria": "duplicado", "motivo": logical}
    seen_logical.add(logical)
    if event_id in published:
        return {**base, "categoria": "ya_publicado", "motivo": logical}
    return {**base, "categoria": "pendiente_recuperable", "motivo": logical}


def reconcile_history(spool: EvidenceSpool, *, project_root: str,
                      local: int | None = None, since: float | None = None,
                      until: float | None = None, states: tuple[str, ...] = ("pending",),
                      limit: int | None = None, offset: int = 0,
                      max_work_s: float | None = None,
                      clock=time.monotonic) -> dict:
    published = _load_published_events(project_root, local)
    seen_logical: set[str] = set()
    counts: dict[str, int] = {}
    samples: dict[str, list[dict]] = {}
    total_bytes = 0
    inspected = 0
    matched = 0
    t0 = clock()
    stopped_reason = "completo"
    for state, d in _packet_dirs(spool, states):
        try:
            raw = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        loc = raw.get("local_id")
        if local is not None and loc is not None and str(loc) != str(local):
            continue
        created = raw.get("created_at")
        if since is not None and created is not None and float(created) < since:
            continue
        if until is not None and created is not None and float(created) > until:
            continue
        matched += 1
        if matched <= offset:
            continue
        if limit is not None and inspected >= limit:
            stopped_reason = "limit"
            break
        if max_work_s is not None and (clock() - t0) >= max_work_s:
            stopped_reason = "tiempo"
            break
        info = classify_packet(spool, d, published, seen_logical)
        cat = info.pop("categoria")
        counts[cat] = counts.get(cat, 0) + 1
        if len(samples.setdefault(cat, [])) < 5:
            samples[cat].append(info)
        try:
            total_bytes += int(spool._packet_size_mtime(str(d))[0])
        except OSError:
            pass
        inspected += 1
    return {
        "estado": "dry-run",
        "inspeccionados": inspected,
        "coinciden_filtro": matched,
        "siguiente_offset": offset + inspected,
        "motivo_parada": stopped_reason,
        "duracion_s": round(clock() - t0, 3),
        "bytes_inspeccionados": total_bytes,
        "categorias": counts,
        "muestras": samples,
        "ledger_eventos_cargados": len(published),
        "nota": ("No se ha borrado ni movido ningún paquete. Eliminar/purgar "
                 "requiere autorización del propietario."),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=os.environ.get("RF_PROJECT_ROOT", "."),
                    help="Raíz del proyecto (con motor/stream_spool)")
    ap.add_argument("--spool", default=None, help="Ruta explícita del spool")
    ap.add_argument("--local", type=int, default=None)
    ap.add_argument("--since", default=None)
    ap.add_argument("--until", default=None)
    ap.add_argument("--states", default="pending")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--max-work-s", type=float, default=None)
    ap.add_argument("--rebuild-usage", action="store_true",
                    help="Reconstruye el contador incremental (no borra paquetes)")
    ap.add_argument("--recover-claims", type=float, default=None,
                    metavar="EDAD_S",
                    help="Devuelve a pending reclamaciones abandonadas > EDAD_S")
    ap.add_argument("--json", action="store_true", help="Salida JSON")
    args = ap.parse_args(argv)

    project_root = os.path.abspath(args.ruta)
    spool_root = args.spool or os.path.join(project_root, "motor", "stream_spool")
    spool = EvidenceSpool(spool_root)
    out: dict = {"spool": spool_root}

    if args.rebuild_usage:
        st = spool.reconcile()
        out["rebuild_usage"] = {"pending": st.pending, "bytes": st.bytes_total,
                                "usage_pct": st.usage_pct}
    if args.recover_claims is not None:
        out["recover_claims"] = spool.recover_orphaned_claims(args.recover_claims)

    states = tuple(s.strip() for s in (args.states or "pending").split(",") if s.strip())
    out["reconciliacion"] = reconcile_history(
        spool, project_root=project_root, local=args.local,
        since=_parse_ts(args.since), until=_parse_ts(args.until),
        states=states, limit=args.limit, offset=args.offset,
        max_work_s=args.max_work_s)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        rec = out["reconciliacion"]
        print(f"Spool: {spool_root}")
        if "rebuild_usage" in out:
            print(f"Contador reconstruido: {out['rebuild_usage']}")
        if "recover_claims" in out:
            print(f"Reclamaciones recuperadas: {out['recover_claims']}")
        print(f"Inspeccionados: {rec['inspeccionados']} "
              f"(coinciden filtro {rec['coinciden_filtro']}, "
              f"parada: {rec['motivo_parada']})")
        print(f"Categorías: {json.dumps(rec['categorias'], ensure_ascii=False)}")
        print(rec["nota"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
