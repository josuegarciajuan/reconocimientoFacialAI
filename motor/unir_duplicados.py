#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unión offline de identidades duplicadas en `face_enc_v2`.

Contexto: la galería de producción acumula identidades duplicadas (misma persona
real varias veces) y reinyecciones idénticas del mismo embedding (cientos de
encodings por persona). Esta herramienta **solo** opera sobre la galería
`motor/bbdd_reconocimiento/<local>/face_enc_v2`; no borra fotos ni toca la BD.

Qué hace
--------
1. Calcula el centroide L2-normalizado de cada persona.
2. Puntúa todos los pares por coseno de centroide y los ordena de mayor a menor.
3. Guarda de COOCURRENCIA (dos niveles):
   a) REAL: `motor.core.feedback.cooccurring_pairs(ruta, local, ventana)` sobre
      `motor/feedback/<local>/decisions.jsonl`; devuelve pares de `cod_interno`
      vistos en la misma cámara a la vez -> NUNCA se fusionan.
   b) RESPALDO heurístico (solo pares que (a) no cubre): mtime de
      `admin/caras_procesadas/<foto_id>.jpg` + cámara deducida del nombre. Si
      falta la foto o la cámara, la guarda se omite y se reporta.
4. Guarda de MARGEN: el mejor candidato de cada persona debe superar al segundo
   en `--margin`; los empates/ambiguos no se fusionan.
5. Union-find sobre los pares aceptados; en cada grupo el DESTINO es la persona
   con más encodings (desempate: `added_at` más antiguo).
6. `--apply`: backup obligatorio (snapshot + journal en `motor/backups/`),
   `store.merge_undoable(dst, src)` y consolidación de carpetas de fotos con
   `motor.consolidar_nacidos._merge_folders` (o un fallback equivalente).
   `--apply-bd` (solo junto con `--apply`): además reasigna `estancias` y borra
   la fila de persona origen vía `motor.consolidar_nacidos._merge_bd`. Sin
   `--apply-bd` la BD no se toca y el informe avisa de las identidades
   huérfanas que quedarán en el panel.
7. `--prune-encodings`: colapsa encodings intra-persona con coseno > 0.995 y
   recorta a `--max-enc`, conservando los de mayor `quality` y manteniendo
   alineadas `quality`, `poses`, `added_at`, `sources` y `sil`.

Sin `--apply` es un dry-run: solo lee y reporta (nunca escribe la galería).

Uso
---
    motor/venv/bin/python motor/unir_duplicados.py --ruta . --local 1
    motor/venv/bin/python motor/unir_duplicados.py --ruta . --local 1 \
        --cos 0.55 --margin 0.03 --report /tmp/uniones.txt
    motor/venv/bin/python motor/unir_duplicados.py --ruta . --local 1 \
        --apply --prune-encodings --max-enc 60
    motor/venv/bin/python motor/unir_duplicados.py --ruta . --local 1 \
        --apply --apply-bd   # además reconcilia estancias/personas en la BD

Complejidad
-----------
Con P personas y E encodings totales: centroides O(E·d); matriz de pares
O(P²·d); coocurrencia O(fotos candidatas · log t) con caché de stat por fichero.
P≈606 → la matriz es trivial (≈0.18 M pares). Memoria O(P²) para el triángulo.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config      # noqa: E402
from motor.core.store import FaceStore    # noqa: E402

# Guard REAL de coocurrencia: pares de cod_interno vistos en la misma cámara a
# la vez según `motor/feedback/<local>/decisions.jsonl`. Es la fuente primaria;
# el heurístico por mtime de fotos queda como respaldo. Se importa aquí para
# poder sustituirlo en tests (monkeypatch).
try:
    from motor.core.feedback import cooccurring_pairs as _cooccurring_pairs  # noqa: E402
except Exception:  # pragma: no cover - entorno sin dependencias de feedback
    _cooccurring_pairs = None

# Coseno para considerar DOS encodings de la misma persona como duplicados
# exactos (reinyección del mismo crop/embedding). Conservador a propósito.
INTRA_DUP_COS = 0.995

_FACE_KEYS = ("encodings", "quality", "poses", "added_at", "sources", "sil")

# Tokens de cámara reconocidos en el nombre de la foto: `cam1_x`, `camera_2`,
# `camara-3`, `C4_x`. Si no hay token reconocible, la cámara es desconocida y la
# guarda de coocurrencia se OMITE para ese par (se reporta).
_CAM_RE = re.compile(
    r"(?:^|[_\-.])cam(?:ara)?[_\-=]?([a-z0-9]+)(?=$|[_\-.])"
    r"|(?:^|[_\-.])c([0-9]{1,3})(?=$|[_\-.])",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# utilidades numéricas
# ---------------------------------------------------------------------------

def _l2(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-12 else v


def _unit_rows(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    n = np.linalg.norm(x, axis=1, keepdims=True)
    return x / np.maximum(n, 1e-12)


def centroid(encodings) -> np.ndarray | None:
    """Centroide L2-normalizado de una persona (media de encodings normalizados)."""
    if encodings is None or len(encodings) == 0:
        return None
    return _l2(_unit_rows(np.asarray(encodings, dtype=np.float32)).mean(axis=0))


# ---------------------------------------------------------------------------
# evidencia temporal / cámara
# ---------------------------------------------------------------------------

def camera_from_filename(stem: str) -> str | None:
    """Deduce la cámara del nombre de foto (`cam1_abc` -> `cam1`), o None."""
    m = _CAM_RE.search(str(stem))
    if not m:
        return None
    raw = (m.group(1) or m.group(2) or "").strip().lower()
    if not raw:
        return None
    return f"cam{raw}" if m.group(2) else f"cam{raw}"


class _Evidence:
    """Caché de evidencia (cam, ts) por foto_id, con contadores de datos faltantes."""

    def __init__(self, ruta: str):
        self.fotos_dir = os.path.join(ruta, "admin/caras_procesadas")
        self._cache: dict[str, tuple[str | None, float | None]] = {}
        self.missing_files = 0
        self.unknown_camera = 0

    def photo(self, foto_id: str) -> tuple[str | None, float | None]:
        if foto_id in self._cache:
            return self._cache[foto_id]
        # saneo: `sources` viene de un pickle de datos; nunca debe escapar del dir
        foto_id = os.path.basename(str(foto_id))
        path = os.path.join(self.fotos_dir, f"{foto_id}.jpg")
        try:
            st = os.stat(path)
        except OSError:
            self.missing_files += 1
            self._cache[foto_id] = (None, None)
            return self._cache[foto_id]
        cam = camera_from_filename(str(foto_id))
        if cam is None:
            self.unknown_camera += 1
        self._cache[foto_id] = (cam, float(st.st_mtime))
        return self._cache[foto_id]

    def by_person(self, store: FaceStore, cod: str) -> dict[str, list[float]]:
        """{cámara: [timestamps]} de las fotos que aportaron encodings."""
        srcs = store.person_sources(cod) or []
        out: dict[str, list[float]] = {}
        seen: set[str] = set()
        for s in srcs:
            if not s or str(s).startswith("enroll:"):
                continue
            s = str(s)
            if s in seen:
                continue
            seen.add(s)
            cam, ts = self.photo(s)
            if cam is None or ts is None:
                continue
            out.setdefault(cam, []).append(ts)
        for ts_list in out.values():
            ts_list.sort()
        return out


def _cooccur(ev_a: dict, ev_b: dict, window_s: float) -> tuple[bool, bool]:
    """(bloquea, evaluado). Si no hay evidencia comparable, evaluado=False."""
    common = set(ev_a) & set(ev_b)
    if not common:
        return False, False
    for cam in common:
        a, b = ev_a[cam], ev_b[cam]
        i = j = 0
        while i < len(a) and j < len(b):
            if abs(a[i] - b[j]) <= window_s:
                return True, True
            if a[i] < b[j]:
                i += 1
            else:
                j += 1
    return False, True


# ---------------------------------------------------------------------------
# planificación (pura, testeable)
# ---------------------------------------------------------------------------

def _oldest_added_at(person: dict) -> float:
    vals = []
    for t in (person.get("added_at") or []):
        try:
            ft = float(t)
        except (TypeError, ValueError):
            continue
        if ft > 0:
            vals.append(ft)
    return min(vals) if vals else float("inf")


def _choose_dst(store: FaceStore, members: list[str]) -> str:
    """Destino: más encodings; desempate por added_at más antiguo y cod."""
    def key(cod: str):
        p = store.person(cod) or {}
        return (-store.count(cod), _oldest_added_at(p), cod)
    return sorted(members, key=key)[0]


class _DSU:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _real_cooccurring(ruta: str, local_id, window_s: float) -> tuple[set, str | None]:
    """Pares bloqueados por el guard real (`cooccurring_pairs`).

    Devuelve (pares_normalizados, error). Normaliza a `frozenset({cod_a,cod_b})`
    porque la función puede devolver `frozenset`, tuplas desordenadas, etc.
    """
    if _cooccurring_pairs is None:
        return set(), "cooccurring_pairs no disponible"
    try:
        raw = _cooccurring_pairs(ruta, str(local_id), float(window_s))
    except Exception as exc:  # noqa: BLE001 - el guard real no debe tumbar la tool
        return set(), repr(exc)
    out: set = set()
    for item in raw or ():
        try:
            a, b = tuple(item)[:2]
        except (TypeError, ValueError):
            continue
        a, b = str(a), str(b)
        if a and b and a != b:
            out.add(frozenset((a, b)))
    return out, None


def plan_unions(store: FaceStore, ruta: str, local_id, *, cos: float = 0.55,
                margin: float = 0.03, min_enc: int = 1,
                cooccur_window: float = 6.0) -> dict:
    cods = [c for c in store.persons() if store.count(c) >= max(1, min_enc)]
    ignored = len(store.persons()) - len(cods)
    cents, used = {}, []
    for c in cods:
        ct = centroid(store.person_encodings(c))
        if ct is not None:
            cents[c] = ct
            used.append(c)

    # 1) todos los pares candidatos por coseno de centroide
    cand: list[tuple[float, str, str]] = []
    for i in range(len(used)):
        a = used[i]
        for j in range(i + 1, len(used)):
            b = used[j]
            s = float(np.dot(cents[a], cents[b]))
            if s >= cos:
                cand.append((s, a, b))
    cand.sort(key=lambda t: (-t[0], t[1], t[2]))

    # 2) guardas de coocurrencia (solo pares que ya superan el umbral).
    #    Real primero (decisions.jsonl); heurístico mtime SOLO como respaldo.
    real_blocked, real_error = _real_cooccurring(ruta, local_id, cooccur_window)
    ev = _Evidence(ruta)
    ev_cache: dict[str, dict] = {}
    rejected_cooc_real: list[dict] = []
    rejected_cooc_heur: list[dict] = []
    survivors: list[tuple[float, str, str]] = []
    guard_omitted = 0
    for s, a, b in cand:
        if frozenset((a, b)) in real_blocked:
            rejected_cooc_real.append({"a": a, "b": b, "cos": s})
            continue
        if a not in ev_cache:
            ev_cache[a] = ev.by_person(store, a)
        if b not in ev_cache:
            ev_cache[b] = ev.by_person(store, b)
        blocked, evaluated = _cooccur(ev_cache[a], ev_cache[b], cooccur_window)
        if blocked:
            rejected_cooc_heur.append({"a": a, "b": b, "cos": s})
        else:
            if not evaluated:
                guard_omitted += 1
            survivors.append((s, a, b))

    # 3) guarda de margen: cada extremo debe ver al otro como mejor y con margen
    ranked: dict[str, list[tuple[float, str]]] = {}
    for s, a, b in survivors:
        ranked.setdefault(a, []).append((s, b))
        ranked.setdefault(b, []).append((s, a))
    for lst in ranked.values():
        lst.sort(key=lambda t: (-t[0], t[1]))

    def _unique_best(cod: str, other: str) -> bool:
        lst = ranked.get(cod) or []
        if not lst or lst[0][1] != other:
            return False
        second = lst[1][0] if len(lst) > 1 else -1.0
        return (lst[0][0] - second) >= margin

    accepted, rejected_margin = [], []
    for s, a, b in survivors:
        if _unique_best(a, b) and _unique_best(b, a):
            accepted.append({"a": a, "b": b, "cos": s})
        else:
            rejected_margin.append({"a": a, "b": b, "cos": s})

    # 4) union-find y destino por grupo
    dsu = _DSU(used)
    for e in accepted:
        dsu.union(e["a"], e["b"])
    groups_map: dict[str, list[str]] = {}
    for c in used:
        groups_map.setdefault(dsu.find(c), []).append(c)

    groups = []
    for members in groups_map.values():
        if len(members) < 2:
            continue
        dst = _choose_dst(store, members)
        srcs = [c for c in members if c != dst]
        srcs.sort(key=lambda c: (_oldest_added_at(store.person(c) or {}), c))
        pair_cos = [e["cos"] for e in accepted
                    if e["a"] in members and e["b"] in members]
        groups.append({
            "members": sorted(members),
            "dst": dst,
            "srcs": srcs,
            "cos_min": min(pair_cos) if pair_cos else 0.0,
            "cos_max": max(pair_cos) if pair_cos else 0.0,
        })
    groups.sort(key=lambda g: -g["cos_max"])

    return {
        "groups": groups,
        "accepted": accepted,
        "rejected_cooc_real": rejected_cooc_real,
        "rejected_cooc_heur": rejected_cooc_heur,
        "rejected_margin": rejected_margin,
        "guard_omitted": guard_omitted,
        "real_guard_error": real_error,
        "real_guard_pairs": len(real_blocked),
        "missing_photo_files": ev.missing_files,
        "unknown_camera_photos": ev.unknown_camera,
        "ignored_persons": ignored,
        "candidate_pairs": len(cand),
    }


# ---------------------------------------------------------------------------
# prune intra-persona
# ---------------------------------------------------------------------------

def select_keep(encodings, quality, max_enc: int,
                dup_cos: float = INTRA_DUP_COS) -> list[int]:
    """Índices a conservar (orden original): sin duplicados y con tope `max_enc`.

    Selecciona por `quality` descendente; descarta un encoding si su coseno con
    cualquier ya conservado supera `dup_cos`. Nunca devuelve [] si había datos.
    """
    n = len(encodings)
    if n == 0:
        return []
    X = _unit_rows(np.asarray(encodings, dtype=np.float32))
    order = sorted(range(n), key=lambda i: (-float(quality[i] or 0.0), i))
    kept: list[int] = []
    kept_rows: list[np.ndarray] = []
    for i in order:
        if kept_rows:
            sims = np.stack(kept_rows) @ X[i]
            if float(np.max(sims)) > dup_cos:
                continue
        kept.append(i)
        kept_rows.append(X[i])
        if len(kept) >= max(1, int(max_enc)):
            break
    return sorted(kept)


def _person_view(store: FaceStore, cod: str) -> dict | None:
    p = store.person(cod)
    if not p or not p.get("encodings"):
        return None
    n = len(p["encodings"])
    view = {"encodings": list(p["encodings"])}
    for k, filler in (("quality", 0.0), ("poses", ""), ("added_at", 0.0),
                      ("sources", None), ("sil", None)):
        vals = p.get(k)
        if not isinstance(vals, list):
            vals = [filler] * n
        elif len(vals) < n:
            vals = vals + [filler] * (n - len(vals))
        view[k] = list(vals[:n])
    return view


def _apply_keep(store: FaceStore, cod: str, keep: list[int], total: int) -> None:
    def _fn(data: dict) -> None:
        p = data["persons"].get(cod)
        if not p:
            return
        for k in _FACE_KEYS:
            vals = p.get(k)
            if isinstance(vals, list) and len(vals) == total:
                p[k] = [vals[i] for i in keep]
        # capas opcionales alineadas por índice (si su longitud coincide)
        for layer, keys in (("appearance", ("desc", "ts", "src")),
                            ("attributes", ("values", "ts", "src"))):
            lay = p.get(layer)
            if isinstance(lay, dict):
                for lk in keys:
                    vals = lay.get(lk)
                    if isinstance(vals, list) and len(vals) == total:
                        lay[lk] = [vals[i] for i in keep]
    store._transaction(_fn)


def prune_plan(store: FaceStore, cod: str, max_enc: int,
               dup_cos: float = INTRA_DUP_COS) -> tuple[list[int], int]:
    view = _person_view(store, cod)
    if view is None:
        return [], 0
    n = len(view["encodings"])
    keep = select_keep(view["encodings"], view["quality"], max_enc, dup_cos)
    return keep, n


# ---------------------------------------------------------------------------
# aplicación
# ---------------------------------------------------------------------------

def _merge_folders_fallback(ruta: str, local_id, src_cod: str, dst_cod: str) -> None:
    """Copia mínima de consolidar_nacidos._merge_folders (si no se puede importar)."""
    base = os.path.join(ruta, "motor/caras", str(local_id))
    if os.path.isdir(base):
        for cam in os.listdir(base):
            sdir = os.path.join(base, cam, src_cod)
            ddir = os.path.join(base, cam, dst_cod)
            if os.path.isdir(sdir):
                os.makedirs(ddir, exist_ok=True)
                for f in os.listdir(sdir):
                    try:
                        shutil.move(os.path.join(sdir, f), os.path.join(ddir, f))
                    except OSError:
                        pass
                try:
                    os.rmdir(sdir)
                except OSError:
                    pass
    psrc = os.path.join(ruta, "motor/portraits", str(local_id), src_cod)
    pdst = os.path.join(ruta, "motor/portraits", str(local_id), dst_cod)
    if os.path.isdir(psrc):
        os.makedirs(pdst, exist_ok=True)
        for f in os.listdir(psrc):
            try:
                shutil.move(os.path.join(psrc, f), os.path.join(pdst, f))
            except OSError:
                pass
        try:
            os.rmdir(psrc)
        except OSError:
            pass


def _load_folder_helper():
    try:
        import inspect
        from motor.consolidar_nacidos import _merge_folders  # noqa: E402
        params = inspect.signature(_merge_folders).parameters
        if len(params) >= 4:
            return _merge_folders
    except Exception:
        pass
    return None


def _load_bd_helper():
    """`_merge_bd(ruta, src, dst)` de consolidar_nacidos (única vía de mutar BD)."""
    try:
        import inspect
        from motor.consolidar_nacidos import _merge_bd  # noqa: E402
        params = inspect.signature(_merge_bd).parameters
        if len(params) >= 3:
            return _merge_bd
    except Exception:
        pass
    return None


def _db_counts(ruta: str, local_id, cod: str) -> dict:
    """Preflight READ-ONLY: estancias y fotos que cuelgan de `cod` en la BD.

    Usa `motor.core.photos._mysql` (el mismo helper que respalda `_merge_bd`).
    Aquí SOLO se hacen SELECT de recuento; toda mutación pasa por `_merge_bd`.
    """
    from motor.core.photos import _mysql  # noqa: E402
    safe = str(cod).replace("'", "''")
    where = (f"WHERE p.local_id={int(local_id)} "
             f"AND p.cod_interno='{safe}'")
    est = _mysql(
        ruta,
        "SELECT COUNT(e.id) FROM personas p "
        "LEFT JOIN estancias e ON e.persona_id=p.id " + where)
    fot = _mysql(
        ruta,
        "SELECT COUNT(f.id) FROM personas p "
        "LEFT JOIN estancias e ON e.persona_id=p.id "
        "LEFT JOIN fotos f ON f.estancia_id=e.id " + where)
    return {"estancias": int(est[0]) if est else 0,
            "fotos": int(fot[0]) if fot else 0}


def collect_db_counts(ruta: str, local_id, plan: dict) -> dict:
    """{src_cod: {estancias, fotos} | {error}} para cada origen del plan."""
    out: dict[str, dict] = {}
    for g in plan["groups"]:
        for src in g["srcs"]:
            if src in out:
                continue
            try:
                out[src] = _db_counts(ruta, local_id, src)
            except Exception as exc:  # noqa: BLE001 - solo informativo
                out[src] = {"error": str(exc)}
    return out


def _make_backup(store: FaceStore, ruta: str) -> str:
    """Snapshot + journal dir; lanza si no se puede respaldar."""
    from motor.core.backup import new_backup_dir  # noqa: E402
    out_dir = new_backup_dir(ruta, "unir_duplicados")
    store.save_snapshot_bytes(os.path.join(out_dir, "face_enc_v2.bak"))
    if not os.path.exists(os.path.join(out_dir, "face_enc_v2.bak")):
        raise RuntimeError("no se pudo escribir el snapshot de la galería")
    return out_dir


def apply_plan(store: FaceStore, plan: dict, ruta: str, local_id,
               *, do_prune: bool, max_enc: int, do_bd: bool = False) -> dict:
    """Ejecuta el plan. Devuelve contadores de la operación."""
    _, n_before = _enc_count(store)
    folder_helper = _load_folder_helper()
    merge_folders = folder_helper or _merge_folders_fallback
    bd_helper = _load_bd_helper() if do_bd else None
    if do_bd and bd_helper is None:
        raise RuntimeError("--apply-bd: no está disponible "
                           "motor.consolidar_nacidos._merge_bd")
    out_dir = _make_backup(store, ruta)
    journal_path = os.path.join(out_dir, "journal.jsonl")

    def _journal(entry: dict) -> None:
        with open(journal_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")

    applied = 0
    bd_applied = 0
    bd_errors: list[dict] = []
    for g in plan["groups"]:
        dst = g["dst"]
        for src in g["srcs"]:
            try:
                merged = store.merge_undoable(dst, src)
            except Exception as exc:  # pragma: no cover - defensivo
                _journal({"ts": time.time(), "op": "merge_error",
                          "src": src, "dst": dst, "error": repr(exc)})
                raise
            try:
                merge_folders(ruta, local_id, src, dst)
            except TypeError:
                # firma distinta del helper: replicar lo mínimo
                _merge_folders_fallback(ruta, local_id, src, dst)
            except Exception as exc:  # las fotos no deben abortar la galería
                _journal({"ts": time.time(), "op": "folders_error",
                          "src": src, "dst": dst, "error": repr(exc)})
            if do_bd and bd_helper is not None:
                try:
                    bd_helper(ruta, src, dst)  # reasigna estancias + borra persona
                    bd_applied += 1
                    _journal({"ts": time.time(), "op": "merge_bd",
                              "src": src, "dst": dst})
                except Exception as exc:  # noqa: BLE001
                    bd_errors.append({"src": src, "dst": dst, "error": repr(exc)})
                    _journal({"ts": time.time(), "op": "merge_bd_error",
                              "src": src, "dst": dst, "error": repr(exc)})
            _journal({"ts": time.time(), "op": "merge", "src": src, "dst": dst,
                      "cos": g["cos_max"],
                      "encodings_moved": merged.get("encodings_moved", 0)})
            applied += 1

    pruned = 0
    pruned_persons = 0
    if do_prune:
        for cod in store.persons():
            keep, n = prune_plan(store, cod, max_enc)
            if not n or len(keep) == n:
                continue
            _apply_keep(store, cod, keep, n)
            pruned += n - len(keep)
            pruned_persons += 1
            _journal({"ts": time.time(), "op": "prune", "cod": cod,
                      "before": n, "after": len(keep)})

    _journal({"ts": time.time(), "op": "summary", "merges": applied,
              "pruned": pruned, "encodings_before": n_before,
              "bd_applied": bd_applied})
    return {"applied": applied, "pruned": pruned,
            "pruned_persons": pruned_persons, "backup_dir": out_dir,
            "bd_applied": bd_applied, "bd_errors": bd_errors}


def _enc_count(store: FaceStore) -> tuple[int, int]:
    n_persons = len(store.persons())
    n_enc = sum(store.count(c) for c in store.persons())
    return n_persons, n_enc


def _project_after(store: FaceStore, plan: dict, do_prune: bool,
                   max_enc: int) -> tuple[int, int]:
    """(personas, encodings) estimados tras aplicar el plan (para dry-run)."""
    n_persons = len(store.persons())
    merged_away = sum(len(g["srcs"]) for g in plan["groups"])
    persons_after = n_persons - merged_away
    if not do_prune:
        return persons_after, sum(store.count(c) for c in store.persons())

    groups_by_member = {}
    for g in plan["groups"]:
        for m in g["members"]:
            groups_by_member[m] = g
    total_after = 0
    seen_groups = set()
    for cod in store.persons():
        g = groups_by_member.get(cod)
        if g is not None:
            key = id(g)
            if key in seen_groups:
                continue
            seen_groups.add(key)
            encs, quals = [], []
            for m in [g["dst"]] + g["srcs"]:
                view = _person_view(store, m)
                if view:
                    encs.extend(view["encodings"])
                    quals.extend(view["quality"])
            if encs:
                total_after += len(select_keep(encs, quals, max_enc))
            continue
        view = _person_view(store, cod)
        if view:
            total_after += len(select_keep(view["encodings"], view["quality"], max_enc))
    return persons_after, total_after


# ---------------------------------------------------------------------------
# informe
# ---------------------------------------------------------------------------

def render_report(args, plan: dict, before: tuple[int, int],
                  after: tuple[int, int], applied: bool,
                  stats: dict | None, db_counts: dict | None = None,
                  cooccur_window: float | None = None) -> str:
    n_p, n_e = before
    a_p, a_e = after
    window = args.cooccur_window if cooccur_window is None else cooccur_window
    lines: list[str] = []
    lines.append("=== unir_duplicados — informe ===")
    lines.append(f"modo: {'APPLY' if applied else 'DRY-RUN'}")
    lines.append(f"galería: {_store_path(args.ruta, args.local)}")
    lines.append(f"umbrales: cos>={args.cos} margin={args.margin} "
                 f"min_enc={args.min_enc} cooccur_window={window}s")
    lines.append(f"personas: {n_p} -> {a_p}   (ignoradas por --min-enc: {plan['ignored_persons']})")
    suffix = "" if applied else " (estimado)"
    lines.append(f"encodings: {n_e} -> {a_e}{suffix}")
    lines.append(f"pares con cos>=umbral: {plan['candidate_pairs']}")
    lines.append("descartados por coocurrencia — guard real "
                 f"(decisions.jsonl): {len(plan['rejected_cooc_real'])}")
    lines.append("descartados por coocurrencia — heurístico mtime: "
                 f"{len(plan['rejected_cooc_heur'])}")
    if plan.get("real_guard_error"):
        lines.append(f"AVISO: guard real no disponible ({plan['real_guard_error']}); "
                     "solo se aplicó el heurístico")
    else:
        lines.append(f"pares devueltos por el guard real: {plan.get('real_guard_pairs', 0)}")
    lines.append(f"descartados por margen: {len(plan['rejected_margin'])}")
    lines.append(f"pares con guarda omitida (sin evidencia): {plan['guard_omitted']}")
    lines.append(f"fotos sin fichero (evidencia ignorada): {plan['missing_photo_files']}")
    lines.append(f"fotos sin cámara deducible: {plan['unknown_camera_photos']}")
    if applied and stats:
        lines.append(f"uniones aplicadas: {stats['applied']}")
        if args.prune_encodings:
            lines.append(f"encodings podados: {stats['pruned']} "
                         f"({stats['pruned_persons']} personas)")
        if args.apply_bd:
            lines.append(f"reconciliaciones BD aplicadas: {stats.get('bd_applied', 0)}")
            if stats.get("bd_errors"):
                lines.append(f"errores BD: {len(stats['bd_errors'])} "
                             f"(ver journal del backup)")
        else:
            lines.append("BD: NO modificada (--apply-bd omitido)")
        lines.append(f"backup: {stats['backup_dir']}")
    else:
        lines.append(f"uniones propuestas: {len(plan['groups'])} "
                     f"({sum(len(g['srcs']) for g in plan['groups'])} fusiones)")
    if plan["groups"]:
        lines.append("")
        lines.append("uniones (destino <- origen, cos):")
        for g in plan["groups"]:
            lines.append(f"  {g['dst']} <- {', '.join(g['srcs'])} "
                         f"[cos {g['cos_min']:.4f}..{g['cos_max']:.4f}]")

    # --- reconciliación de BD -------------------------------------------------
    total_srcs = sum(len(g["srcs"]) for g in plan["groups"])
    if plan["groups"]:
        lines.append("")
        lines.append("BD por identidad ORIGEN (estancias/fotos que cuelgan de ella):")
        for g in plan["groups"]:
            for src in g["srcs"]:
                dc = (db_counts or {}).get(src)
                if dc is None:
                    lines.append(f"  {src}: (sin consultar)")
                elif "error" in dc:
                    lines.append(f"  {src}: BD no consultable ({dc['error']})")
                else:
                    lines.append(f"  {src}: estancias={dc['estancias']} "
                                 f"fotos={dc['fotos']}")
        if not args.apply_bd:
            lines.append(f"AVISO: --apply-bd OMITIDO. La BD no se toca, pero "
                         f"{total_srcs} identidad(es) origen desaparecerán de la "
                         "galería y quedarán HUÉRFANAS en el panel "
                         "(personas/estancias/fotos intactas).")
        elif not args.apply:
            lines.append("AVISO: --apply-bd sin --apply no tiene efecto: "
                         "la BD no se modifica.")

    if plan["rejected_cooc_real"]:
        lines.append("")
        lines.append("pares descartados por el guard real (coocurrencia):")
        for e in plan["rejected_cooc_real"][:50]:
            lines.append(f"  {e['a']} / {e['b']} cos={e['cos']:.4f}")
        if len(plan["rejected_cooc_real"]) > 50:
            lines.append(f"  ... ({len(plan['rejected_cooc_real']) - 50} más)")
    if plan["rejected_cooc_heur"]:
        lines.append("")
        lines.append("pares descartados por el heurístico mtime:")
        for e in plan["rejected_cooc_heur"][:50]:
            lines.append(f"  {e['a']} / {e['b']} cos={e['cos']:.4f}")
        if len(plan["rejected_cooc_heur"]) > 50:
            lines.append(f"  ... ({len(plan['rejected_cooc_heur']) - 50} más)")
    if plan["rejected_margin"]:
        lines.append("")
        lines.append("pares descartados por margen ambiguo:")
        for e in plan["rejected_margin"][:50]:
            lines.append(f"  {e['a']} / {e['b']} cos={e['cos']:.4f}")
        if len(plan["rejected_margin"]) > 50:
            lines.append(f"  ... ({len(plan['rejected_margin']) - 50} más)")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _store_path(ruta: str, local_id) -> str:
    return os.path.join(ruta, "motor/bbdd_reconocimiento", str(local_id), "face_enc_v2")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Une identidades duplicadas de face_enc_v2 (offline, reversible).")
    ap.add_argument("--ruta", default=".", help="raíz del proyecto (default: .)")
    ap.add_argument("--local", type=int, default=1, help="id de local/instancia")
    ap.add_argument("--cos", type=float, default=0.55,
                    help="coseno mínimo entre centroides para proponer unión")
    ap.add_argument("--margin", type=float, default=0.03,
                    help="ventaja mínima del mejor candidato sobre el segundo")
    ap.add_argument("--min-enc", type=int, default=1, dest="min_enc",
                    help="ignora personas con menos encodings que esto")
    ap.add_argument("--prune-encodings", action="store_true",
                    help="deduplica intra-persona y recorta a --max-enc")
    ap.add_argument("--max-enc", type=int, default=60, dest="max_enc")
    ap.add_argument("--cooccur-window", type=float, default=None,
                    dest="cooccur_window",
                    help="ventana (s) de coocurrencia en la misma cámara "
                         "(default: RF_COOCCUR_WINDOW_S, 6.0)")
    ap.add_argument("--apply", action="store_true",
                    help="aplica el plan (sin esto es dry-run)")
    ap.add_argument("--apply-bd", action="store_true", dest="apply_bd",
                    help="con --apply: reasigna estancias y borra las personas "
                         "origen vía consolidar_nacidos._merge_bd")
    ap.add_argument("--report", default=None, help="escribe el informe en PATH")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ruta = os.path.abspath(args.ruta)
    path = _store_path(ruta, args.local)
    if not os.path.exists(path):
        print(f"ERROR: no existe la galería {path}", file=sys.stderr)
        return 2
    try:
        cfg = Config.from_env(ruta)
    except Exception:
        cfg = Config()

    # max_per_person enorme: las fusiones NO deben podar de forma implícita; el
    # recorte explícito lo decide --prune-encodings/--max-enc.
    store = FaceStore(path, max_per_person=max(1_000_000,
                                               int(cfg.max_encodings_per_person)))
    window = (float(args.cooccur_window) if args.cooccur_window is not None
              else float(cfg.cooccur_window_s))
    before = _enc_count(store)
    plan = plan_unions(store, ruta, args.local, cos=args.cos,
                       margin=args.margin, min_enc=args.min_enc,
                       cooccur_window=window)

    has_mutations = bool(plan["groups"])
    if args.prune_encodings:
        for c in store.persons():
            keep, n = prune_plan(store, c, args.max_enc)
            if n and len(keep) < n:
                has_mutations = True
                break

    # Preflight BD (solo SELECT de recuento; nunca muta) para reportar qué
    # estancias/fotos cuelgan de cada origen antes de decidir.
    db_counts = collect_db_counts(ruta, args.local, plan) if plan["groups"] else {}

    if args.apply and args.apply_bd and _load_bd_helper() is None:
        print("ERROR: --apply-bd solicitado pero consolidar_nacidos._merge_bd "
              "no está disponible; no se aplica nada.", file=sys.stderr)
        return 4

    stats = None
    if args.apply and has_mutations:
        try:
            stats = apply_plan(store, plan, ruta, args.local,
                               do_prune=args.prune_encodings,
                               max_enc=args.max_enc,
                               do_bd=bool(args.apply_bd))
        except Exception as exc:
            print(f"ERROR: --apply abortado (no se pudo completar el backup o la "
                  f"fusión): {exc}", file=sys.stderr)
            return 3
        after = _enc_count(store)
    else:
        after = _project_after(store, plan, args.prune_encodings, args.max_enc)

    text = render_report(args, plan, before, after, bool(args.apply and stats),
                         stats, db_counts=db_counts, cooccur_window=window)
    print(text, end="")
    if args.report:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
            with open(args.report, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:
            print(f"AVISO: no se pudo escribir el informe: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
