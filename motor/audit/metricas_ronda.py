"""Métricas de una ronda de captura (SOLO LECTURA).

Responde a las cuatro preguntas que decidieron este rediseño:

  1. RECALL DE PASES: de los eventos en los que el detector vio una cara
     (`events.kept_evidence`), ¿cuántos acabaron publicando al menos una foto?
     Antes: 20 de 68 = 29%.
  2. INFILTRACIÓN: fotos que se parecen más a otra persona que a su anfitriona
     (delega en `auditar_fotos_vs_persona`).
  3. DUPLICADOS: personas por individuo, usando el banco etiquetado.
  4. GALERÍAS: encodings por persona (p50) y personas con una sola foto.

Uso:
    python -m motor.audit.metricas_ronda --ruta . --local-id 1
    ... --sin-infiltracion   (más rápido: omite el re-embedding de fotos)
"""
from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys


def _sql(q: str) -> list[list[str]]:
    out = subprocess.check_output(["mysql", "reconocimientofacial", "-N", "-e", q]).decode()
    return [l.split("\t") for l in out.strip().split("\n") if l]


def _status(ruta: str) -> dict:
    try:
        with open(f"{ruta}/motor/logs/stream_status.json", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def recall_pases(ruta: str, local_id: str) -> dict:
    """Recall exacto: clips de evidencia con cara vs eventos publicados.

    El contador `events.kept_evidence` del status y el ledger no comparten
    ventana temporal (el status se reinicia con el servicio), así que la razón
    podía salir >100%. La fuente exacta son los sidecars de `stream_clips`, que
    llevan `reasons=["face"]` y `created`, cruzados con el ledger por evento.
    """
    import glob
    st = _status(ruta)
    arranque = float(st.get("started_at") or 0.0)
    eventos_cara = set()
    for j in glob.glob(f"{ruta}/motor/stream_clips/{local_id}/*/*.json"):
        try:
            m = json.load(open(j, encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if "face" not in (m.get("reasons") or []):
            continue
        if arranque and float(m.get("created") or 0) < arranque:
            continue
        eventos_cara.add(m.get("event_id"))
    published = set()
    try:
        with open(f"{ruta}/motor/stream_published/{local_id}.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("verdict") in ("match", "provisional", "reinforce"):
                    published.add(r.get("event_id"))
    except OSError:
        pass
    if eventos_cara:
        ok = len(eventos_cara & published)
        return {"pases_con_cara": len(eventos_cara),
                "pases_publicados": ok,
                "recall": round(ok / len(eventos_cara), 3)}
    ev = st.get("events") or {}
    con_cara = int(ev.get("kept_evidence") or 0)
    return {"pases_con_cara": con_cara, "pases_publicados": len(published),
            "recall": round(len(published) / con_cara, 3) if con_cara else None}


def galerias(ruta: str, etiquetas: dict[int, str]) -> dict:
    from motor.core.store import FaceStore
    store = FaceStore(f"{ruta}/motor/bbdd_reconocimiento/1/face_enc_v2")
    rows = _sql("select p.id, p.cod_interno from personas p")
    cod2pid = {b: int(a) for a, b in rows}
    n_enc, fotos = {}, collections.Counter()
    for pid, n in _sql("select e.persona_id, count(*) from fotos f "
                       "join estancias e on e.id=f.estancia_id group by e.persona_id"):
        fotos[int(pid)] = int(n)
    for cod, pid in cod2pid.items():
        p = store.person(cod) or {}
        n_enc[pid] = len(p.get("encodings") or [])
    vals = sorted(n_enc.values())
    p50 = vals[len(vals) // 2] if vals else 0
    por_ind = collections.Counter(etiquetas[p] for p in etiquetas if p in n_enc) if etiquetas else {}
    return {
        "personas": len(n_enc),
        "encodings_p50": p50,
        "personas_1_encoding": sum(1 for v in vals if v == 1),
        "personas_0_encodings": sum(1 for v in vals if v == 0),
        "personas_1_foto": sum(1 for p in fotos if fotos[p] == 1),
        "individuos_etiquetados": len(por_ind),
        "personas_por_individuo": round(len([p for p in n_enc if etiquetas.get(p)]) /
                                        max(1, len(por_ind)), 2) if por_ind else None,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--sin-infiltracion", action="store_true")
    args = ap.parse_args(argv)

    from motor.audit.banco import load
    et = load(args.ruta)

    rep = {"recall": recall_pases(args.ruta, args.local_id),
           "galerias": galerias(args.ruta, et)}
    st = _status(args.ruta).get("inference") or {}
    ident = st.get("identity") or {}
    rep["decisiones"] = {
        "matched": ident.get("matched"), "provisional": ident.get("provisional_created"),
        "late_resolved": ident.get("late_resolved"),
        "deferred": ident.get("deferred"), "defer_reasons": ident.get("defer_reasons"),
        "discarded": ident.get("discarded"),
        "discard_reasons": ident.get("discard_reasons"),
        "dup_group": ident.get("dup_group_matches"),
        "small_matched": ident.get("small_face_matched"),
        "profile_created": ident.get("profile_created"),
    }
    if not args.sin_infiltracion:
        try:
            out = subprocess.run(
                [sys.executable, "-m", "motor.audit.auditar_fotos_vs_persona",
                 "--ruta", args.ruta, "--local-id", args.local_id],
                capture_output=True, text=True, timeout=1800).stdout
            rep["infiltracion"] = out.strip().split("\n")[:4]
        except Exception as exc:  # noqa: BLE001
            rep["infiltracion"] = [f"no medida: {exc}"]
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
