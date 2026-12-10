#!/usr/bin/env python3
"""Evaluación OFFLINE (solo lectura) de la capa de torso/ropa (L1b).

Mide la separación de la similitud de apariencia entre pares de la MISMA
persona (intra) y de personas DISTINTAS (inter), y la desglosa en sus dos
componentes (intersección de histograma HSV y media L1 de la grilla 4x4).

No escribe NADA: solo lee el pickle `face_enc_v2` y, opcionalmente, un mapa de
etiquetas. No toca la BD, ni el store real, ni genera ficheros.

Uso:
    python tools/eval_torso.py RUTA_FACE_ENC_V2 [--labels MAPA]
                               [--max-pairs N] [--seed S]

MAPA (persona -> identidad de verdad) admite:
  - texto con una entrada por línea: ``cod:etiqueta``, ``cod=etiqueta`` o
    ``cod<TAB>etiqueta``;
  - JSON ``{"cod": "etiqueta", ...}``.
Sin mapa se agrupa por el propio código de persona (asume 1 persona = 1 id).
"""
from __future__ import annotations

import argparse
import json
import pickle
import sys
from pathlib import Path

import numpy as np

# Permite ejecutar el script desde la raíz del repo sin instalar el paquete.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from motor.core.appearance import _hist_intersection, appearance_similarity  # noqa: E402


def _load_labels(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    text = Path(path).read_text(encoding="utf-8")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        raw = json.loads(stripped)
        return {str(k): str(v) for k, v in raw.items()}
    labels: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for sep in (":", "=", "\t", " "):
            if sep in line:
                cod, _, etiqueta = line.partition(sep)
                labels[cod.strip()] = etiqueta.strip()
                break
    return labels


def _load_groups(store_path: str, labels: dict[str, str]) -> dict[str, list[np.ndarray]]:
    """Agrupa descriptores 144-d por etiqueta (o por código si no hay mapa)."""
    with open(store_path, "rb") as fh:   # solo lectura
        data = pickle.load(fh)
    persons = (data or {}).get("persons") or {}
    groups: dict[str, list[np.ndarray]] = {}
    for cod, person in persons.items():
        appearance = (person or {}).get("appearance") or {}
        descs = appearance.get("desc") or []
        group = labels.get(str(cod), str(cod))
        for d in descs:
            arr = np.asarray(d, dtype=np.float32).ravel()
            if arr.size != 144:
                continue
            if not np.any(arr):
                continue
            groups.setdefault(group, []).append(arr)
    return groups


def _intra_pairs(groups: dict[str, list[np.ndarray]], max_pairs: int,
                 rng: np.random.Generator) -> list[tuple[np.ndarray, np.ndarray]]:
    pairs: list[tuple[np.ndarray, np.ndarray]] = []
    for items in groups.values():
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                pairs.append((items[i], items[j]))
    if len(pairs) > max_pairs:
        idx = rng.choice(len(pairs), size=max_pairs, replace=False)
        pairs = [pairs[k] for k in idx]
    return pairs


def _inter_pairs(groups: dict[str, list[np.ndarray]], max_pairs: int,
                 rng: np.random.Generator) -> list[tuple[np.ndarray, np.ndarray]]:
    keys = [k for k, v in groups.items() if v]
    if len(keys) < 2:
        return []
    pairs: list[tuple[np.ndarray, np.ndarray]] = []
    seen: set[tuple[int, int, int, int]] = set()
    attempts = 0
    limit = max_pairs * 40 + 1000
    while len(pairs) < max_pairs and attempts < limit:
        attempts += 1
        a, b = rng.choice(len(keys), size=2, replace=False)
        ga, gb = groups[keys[a]], groups[keys[b]]
        ia = int(rng.integers(len(ga)))
        ib = int(rng.integers(len(gb)))
        # muestreo sin reemplazo exacto (evita duplicar el mismo par)
        key = (min(a, b), max(a, b), ia if a < b else ib, ib if a < b else ia)
        if key in seen:
            continue
        seen.add(key)
        pairs.append((ga[ia], gb[ib]))
    return pairs


def _components(pairs: list[tuple[np.ndarray, np.ndarray]]):
    combined, hist, grid = [], [], []
    for a, b in pairs:
        combined.append(appearance_similarity(a, b))
        hist.append(_hist_intersection(a[:96], b[:96]))
        grid.append(1.0 - float(np.abs(a[96:] - b[96:]).mean()))
    return (np.asarray(combined), np.asarray(hist), np.asarray(grid))


def _stats(name: str, vals: np.ndarray) -> str:
    if vals.size == 0:
        return f"  {name:<8} n=0"
    p10, p50, p90 = np.percentile(vals, [10, 50, 90])
    return (f"  {name:<8} n={vals.size:>7d}  media={vals.mean():.3f}  "
            f"mediana={p50:.3f}  p10={p10:.3f}  p90={p90:.3f}  "
            f"min={vals.min():.3f}  max={vals.max():.3f}")


def _histogram(name: str, vals: np.ndarray, bins: int = 10, width: int = 34) -> None:
    print(f"  -- {name} --")
    if vals.size == 0:
        print("     (sin pares)")
        return
    counts, edges = np.histogram(vals, bins=bins, range=(0.0, 1.0))
    peak = int(counts.max()) or 1
    total = int(counts.sum())
    for c, lo, hi in zip(counts, edges[:-1], edges[1:]):
        bar = "#" * int(round(width * c / peak))
        print(f"     [{lo:4.1f},{hi:4.1f}) {int(c):>7d} {100.0 * c / total:5.1f}% {bar}")


def _report(title: str, intra, inter) -> None:
    print(f"\n{title}")
    print(_stats("INTRA", intra))
    print(_stats("INTER", inter))
    if intra.size and inter.size:
        print(f"  separación (mediana intra - inter) = "
              f"{np.median(intra) - np.median(inter):+.3f}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("store", help="ruta al pickle face_enc_v2")
    ap.add_argument("--labels", help="mapa persona->etiqueta (texto o JSON)")
    ap.add_argument("--max-pairs", type=int, default=20000,
                    help="tope de pares por categoría (default 20000)")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args(argv)

    labels = _load_labels(args.labels)
    groups = _load_groups(args.store, labels)
    n_desc = sum(len(v) for v in groups.values())
    print("=" * 70)
    print(f"store      : {args.store}")
    print(f"grupos     : {len(groups)}  descriptores: {n_desc}  "
          f"(etiquetas: {'sí' if labels else 'por código de persona'})")
    print("=" * 70)
    if len(groups) < 2:
        print("Se necesitan al menos 2 grupos con descriptores de torso.")
        return 1

    rng = np.random.default_rng(args.seed)
    intra_pairs = _intra_pairs(groups, args.max_pairs, rng)
    inter_pairs = _inter_pairs(groups, args.max_pairs, rng)
    print(f"pares intra: {len(intra_pairs)}   pares inter: {len(inter_pairs)}")

    com_i, hist_i, grid_i = _components(intra_pairs)
    com_e, hist_e, grid_e = _components(inter_pairs)

    _report("MÉTRICA COMBINADA (appearance_similarity)", com_i, com_e)
    _histogram("intra", com_i)
    _histogram("inter", com_e)

    _report("COMPONENTE HISTOGRAMA (intersección HSV suavizada)", hist_i, hist_e)
    _report("COMPONENTE REJILLA (1 - media |Δ| de 48 dims)", grid_i, grid_e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
