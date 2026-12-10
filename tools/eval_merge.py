#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Evaluación OFFLINE (solo lectura) de la fusión por EVIDENCIA COMBINADA.

No escribe NADA: lee el pickle `face_enc_v2`, el ledger de pases y (opcional)
el ledger de evidencia y un mapa de etiquetas, y lista qué fusiones propondría
la regla de `sweep_groups` (`RF_COMBINED_EVIDENCE`). Sirve para ajustar los
umbrales con el criterio DURO de 0 falsas fusiones entre etiquetas distintas.

Señales por par (cada una cuenta como máximo una vez):
  - cara : coseno de centroide (galería ∪ evidencia) >= --face-band
  - sil  : mejor similitud de silueta >= --sil-min
  - torso: histograma HSV del torso >= --torso-min con confianza fresca
  - run  : "tercero persistente" del ledger (solo con --runnerup)
Un par se propone si suma >= --min-signals y NO está bloqueado por
coocurrencia (`continuity.blocking_pairs`/`hard_blocking_pairs`). Los grupos se
forman con enlace COMPLETO.

Uso:
    python tools/eval_merge.py --store /tmp/opencode/prod_face_enc_v2 \
        --ledger /tmp/opencode/prod_ledger_1.jsonl \
        --labels /tmp/labels.tsv [--evidence /tmp/opencode/prod_evidence_1.json]

Etiquetas (una por línea): ``cod<TAB>etiqueta``, ``cod:etiqueta`` o JSON.
"""
from __future__ import annotations

import argparse
import base64
import itertools
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from motor.consolidar_nacidos import (  # noqa: E402
    _combined_pair_signals,
    _complete_link_groups,
    _decode_evidence_rows,
    _dedupe_encodings,
    _runnerup_pairs,
)
from motor.core.config import Config  # noqa: E402
from motor.core.continuity import (  # noqa: E402
    blocking_pairs,
    hard_blocking_pairs,
)
from motor.core.matching import canonical_member  # noqa: E402
from motor.core.store import FaceStore  # noqa: E402


def _load_labels(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    text = Path(path).read_text(encoding="utf-8")
    if text.lstrip().startswith("{"):
        return {str(k): str(v) for k, v in json.loads(text).items()}
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for sep in (":", "=", "\t", " "):
            if sep in line:
                cod, _, etiqueta = line.partition(sep)
                out[cod.strip()] = etiqueta.strip()
                break
    return out


def _load_evidence(path: str | None) -> dict[str, list[dict]]:
    if not path or not Path(path).is_file():
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    persons = data.get("persons") if isinstance(data, dict) else None
    return persons if isinstance(persons, dict) else {}


def _read_ledger(path: str | None) -> list[dict]:
    if not path or not Path(path).is_file():
        return []
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _centroids(store: FaceStore, evidence: dict[str, list[dict]],
               codes: list[str], cfg: Config) -> dict[str, np.ndarray | None]:
    """Centroide por identidad: galería + evidencia (topes y dedupe, igual que
    `_encodings_for`) — misma vista que usa la fusión real."""
    out: dict[str, np.ndarray | None] = {}
    ev_max = int(getattr(cfg, "consolidation_evidence_max", 8) or 8)
    gal_max = int(getattr(cfg, "consolidation_gallery_max", 0) or 0)
    for cod in codes:
        parts: list[np.ndarray] = []
        enc = store.person_encodings(cod)
        if enc is not None and len(enc):
            a = np.asarray(enc, dtype=np.float32)
            n = np.linalg.norm(a, axis=-1, keepdims=True)
            n[n == 0] = 1.0
            gal = a / n
            parts.append(gal[-gal_max:] if gal_max > 0 else gal)
        if evidence:
            embs = _decode_evidence_rows(evidence.get(cod) or [])
            if embs:
                parts.append(np.stack(embs[-ev_max:]))
        if not parts:
            out[cod] = None
            continue
        merged = parts[0] if len(parts) == 1 else np.vstack(parts)
        merged = _dedupe_encodings(merged)
        c = merged.mean(axis=0)
        n = float(np.linalg.norm(c))
        out[cod] = c / n if n > 1e-12 else None
    return out


def _signals(store, cfg, a, b, runner, cents) -> dict:
    return _combined_pair_signals(store, cfg, None, None, a, b, runner, cents)


def _fmt_signals(sig: dict) -> str:
    if not sig:
        return "(ninguna)"
    return ",".join(f"{k}={v}" for k, v in sorted(sig.items()))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", required=True)
    ap.add_argument("--ledger")
    ap.add_argument("--labels")
    ap.add_argument("--evidence")
    ap.add_argument("--face-band", type=float, default=None)
    ap.add_argument("--sil-min", type=float, default=None)
    ap.add_argument("--torso-min", type=float, default=None)
    ap.add_argument("--min-signals", type=int, default=None)
    ap.add_argument("--runnerup", action="store_true",
                    help="cuenta el 'tercero persistente' como señal")
    ap.add_argument("--no-require-face", action="store_true",
                    help="permite silueta+torso sin cara (medido inseguro)")
    ap.add_argument("--show-all-pairs", action="store_true",
                    help="imprime las señales de todos los pares etiquetados")
    args = ap.parse_args(argv)

    cfg = Config()
    cfg.combined_evidence = True
    if args.face_band is not None:
        cfg.combined_face_band_min = args.face_band
    if args.sil_min is not None:
        cfg.combined_sil_min = args.sil_min
    if args.torso_min is not None:
        cfg.combined_torso_min = args.torso_min
    if args.min_signals is not None:
        cfg.combined_min_signals = max(2, args.min_signals)
    if args.runnerup:
        cfg.consolidate_runnerup = True
    if args.no_require_face:
        cfg.combined_require_face = False

    store = FaceStore(args.store, max_per_person=100000)
    labels = _load_labels(args.labels)
    evidence = _load_evidence(args.evidence)
    rows = _read_ledger(args.ledger)

    codes = sorted({str(c) for c in store.persons()} | set(evidence))
    cents = _centroids(store, evidence, codes, cfg)
    # Solo identidades con algo de señal (encodings); una ficha vacía no se
    # puede comparar.
    codes = [c for c in codes if cents.get(c) is not None or store.person(c)]
    runner = _runnerup_pairs(rows, cfg) if rows else set()
    blocked = (blocking_pairs(rows, cfg) | hard_blocking_pairs(rows, cfg)
               if rows else set())

    print("=" * 74)
    print(f"store       : {args.store}")
    print(f"ledger      : {args.ledger or '(sin ledger)'}  filas={len(rows)}")
    print(f"evidence    : {args.evidence or '(sin evidencia)'}")
    print(f"etiquetas   : {len(labels)}")
    print(f"identidades : {len(codes)}  pares bloqueados={len(blocked)}")
    print(f"umbrales    : face_band>={cfg.combined_face_band_min}  "
          f"sil>={cfg.combined_sil_min}  torso>={cfg.combined_torso_min}  "
          f"min_señales={cfg.combined_min_signals}  "
          f"ancla_cara={'sí' if cfg.combined_require_face else 'no'}  "
          f"runnerup={'sí' if cfg.consolidate_runnerup else 'no'}")
    print("=" * 74)

    cands: dict[frozenset, dict] = {}
    pair_sig: dict[frozenset, dict] = {}
    for a, b in itertools.combinations(codes, 2):
        pair = frozenset((a, b))
        if pair in blocked:
            pair_sig[pair] = {"_bloqueado": 1}
            continue
        sig = _signals(store, cfg, a, b, runner, cents)
        pair_sig[pair] = sig
        if len(sig) >= cfg.combined_min_signals:
            cands[pair] = sig

    groups = _complete_link_groups(cands)
    proposed_pairs: set[frozenset] = set()
    for g in groups:
        proposed_pairs |= {frozenset(p) for p in itertools.combinations(g, 2)}

    same_total = [p for p in itertools.combinations(codes, 2)
                  if p[0] in labels and p[1] in labels
                  and labels[p[0]] == labels[p[1]]]
    same_hit = [p for p in same_total if frozenset(p) in proposed_pairs]
    false_pairs = []
    for p in proposed_pairs:
        members = list(p)
        if len(members) == 2 and all(c in labels for c in members) \
                and labels[members[0]] != labels[members[1]]:
            false_pairs.append((members[0], members[1]))

    print("\n== FUSIONES PROPUESTAS ==")
    if not groups:
        print("  (ninguna)")
    for g in groups:
        canon = canonical_member(store, g)
        labels_g = "/".join(sorted({labels.get(c, c[:8]) for c in g}))
        print(f"  grupo [{labels_g}] canónico={canon[:10] if canon else '?'}")
        for c in g:
            if c == canon:
                continue
            pair = frozenset((canon, c))
            print(f"    propondría {c[:10]} -> {canon[:10]}  "
                  f"señales({_fmt_signals(pair_sig.get(pair, {}))})")

    print("\n== RECALL (pares intra-etiqueta) ==")
    print(f"  {len(same_hit)}/{len(same_total)}")
    by_label: dict[str, list[bool]] = defaultdict(list)
    for p in same_total:
        by_label[labels[p[0]]].append(frozenset(p) in proposed_pairs)
    for lab in sorted(by_label):
        hits, total = sum(by_label[lab]), len(by_label[lab])
        print(f"    {lab:10s} {hits}/{total}")

    print("\n== PUREZA (pares de etiquetas DISTINTAS propuestos) ==")
    print(f"  {len(false_pairs)}  {'OK' if not false_pairs else 'FALLO'}")
    for p in false_pairs:
        a, b = sorted(p)
        print(f"    FALSO {labels.get(a)}/{labels.get(b)} "
              f"{a[:10]}..{b[:10]} señales({_fmt_signals(pair_sig.get(p, {}))})")

    print("\n== SEÑALES DE LOS PARES INTRA-ETIQUETA ==")
    for p in same_total:
        a, b = p
        if not args.show_all_pairs:
            # Por defecto se muestran todos (son pocos y es lo que se audita).
            pass
        print(f"  {labels[a]:10s} {a[:8]}..{b[:8]} "
              f"señales({_fmt_signals(pair_sig.get(frozenset(p), {}))})")

    return 0 if not false_pairs else 2


if __name__ == "__main__":
    raise SystemExit(main())
