"""Retención y limpieza de segmentos de captura (`.units/`).

Los segmentos publicados durante la grabación se conservan mientras algún
trabajo pendiente los necesite. Este módulo elimina los directorios de evento
completamente antiguos y sin referencias, y reporta el espacio liberado.

Reglas:
- Un evento se borra solo si TODOS sus ficheros superan ``max_age_s``.
- Si ``is_referenced(path)`` devuelve True para algún segmento, no se borra.
- ``dry_run`` permite auditar sin tocar disco.
"""
from __future__ import annotations

import dataclasses
import os
import shutil
import time
from typing import Callable, Iterable

ReferenceCheck = Callable[[str], bool]


@dataclasses.dataclass(frozen=True, slots=True)
class RetentionReport:
    removed_dirs: list[str]
    kept_dirs: list[str]
    bytes_freed: int
    dry_run: bool

    def to_dict(self) -> dict:
        return {
            "removed_dirs": self.removed_dirs,
            "kept_dirs": self.kept_dirs,
            "bytes_freed": self.bytes_freed,
            "removed_count": len(self.removed_dirs),
            "kept_count": len(self.kept_dirs),
            "dry_run": self.dry_run,
        }


def _dir_stats(path: str) -> tuple[float, int, list[str]]:
    """Devuelve (mtime más reciente, bytes totales, ficheros)."""
    newest = 0.0
    total = 0
    files: list[str] = []
    for root, _dirs, names in os.walk(path):
        for name in names:
            f = os.path.join(root, name)
            try:
                st = os.stat(f)
            except OSError:
                continue
            files.append(f)
            total += int(st.st_size)
            newest = max(newest, float(st.st_mtime))
    return newest, total, files


def candidate_event_dirs(root: str) -> list[str]:
    """Directorios de evento bajo un árbol `.units/` (o similar)."""
    out: list[str] = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if os.path.isdir(path):
            out.append(path)
    return out


def cleanup_units(
    root: str,
    *,
    max_age_s: float,
    is_referenced: ReferenceCheck | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> RetentionReport:
    """Elimina eventos antiguos y no referenciados.

    ``root`` puede ser un directorio de cámara (contiene `.units/`) o un
    directorio `.units/` directamente. Se detectan los subdirectorios de evento.
    """
    now = time.time() if now is None else float(now)
    units_root = root
    nested = os.path.join(root, ".units")
    if os.path.isdir(nested):
        units_root = nested

    removed: list[str] = []
    kept: list[str] = []
    freed = 0
    for event_dir in candidate_event_dirs(units_root):
        newest, size, files = _dir_stats(event_dir)
        if not files:
            # Directorio vacío: se puede limpiar sin más.
            kept.append(event_dir)
            continue
        age = now - newest
        referenced = False
        if is_referenced is not None:
            referenced = any(is_referenced(f) for f in files)
        if referenced or age < max_age_s:
            kept.append(event_dir)
            continue
        if dry_run:
            removed.append(event_dir)
            freed += size
        else:
            try:
                shutil.rmtree(event_dir)
                removed.append(event_dir)
                freed += size
            except OSError:
                kept.append(event_dir)

    return RetentionReport(
        removed_dirs=removed,
        kept_dirs=kept,
        bytes_freed=freed,
        dry_run=dry_run,
    )


def referenced_paths_from_jobs(job_rows: Iterable[dict]) -> set[str]:
    """Extrae las rutas de origen de las unidades de trabajos activos."""
    import json

    refs: set[str] = set()
    for row in job_rows:
        try:
            payload = json.loads(row.get("job_json") or "{}")
            unit = payload.get("unit") or {}
            for p in (unit.get("source_paths") or {}).values():
                if p:
                    refs.add(os.path.abspath(str(p)))
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
    return refs


def make_reference_check(paths: set[str]) -> ReferenceCheck:
    """Crea un comprobador de referencias a partir de un conjunto de rutas."""
    norm = {os.path.abspath(p) for p in paths}

    def _check(path: str) -> bool:
        return os.path.abspath(path) in norm

    return _check


def cleanup_files(
    root: str,
    *,
    max_age_s: float,
    is_referenced: ReferenceCheck | None = None,
    suffixes: tuple[str, ...] = (),
    dry_run: bool = False,
    now: float | None = None,
    max_files: int = 0,
    time_budget_s: float = 0.0,
) -> dict:
    """Elimina ficheros antiguos y no referenciados bajo ``root``.

    Pensado para clips de evidencia (`.mp4` + sidecars). No toca directorios ni
    ficheros más nuevos que ``max_age_s``; si ``is_referenced`` devuelve True, se
    conserva.

    ``max_files`` (>0) y ``time_budget_s`` (>0) acotan el coste de una pasada
    (los candidatos se borran del más antiguo al más nuevo). ``truncated`` indica
    que quedó trabajo para la siguiente pasada.
    """
    now = time.time() if now is None else float(now)
    removed: list[str] = []
    freed = 0
    if not os.path.isdir(root):
        return {"removed": removed, "bytes_freed": 0, "count": 0,
                "dry_run": dry_run, "truncated": False}
    candidates: list[tuple[float, str, int]] = []
    for base, _dirs, files in os.walk(root):
        for name in files:
            if suffixes and not name.endswith(tuple(suffixes)):
                continue
            p = os.path.join(base, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if now - st.st_mtime < max_age_s:
                continue
            candidates.append((float(st.st_mtime), p, int(st.st_size)))
    candidates.sort(key=lambda c: c[0])
    started = time.monotonic()
    truncated = False
    limit = int(max_files) if max_files and max_files > 0 else 0
    budget = float(time_budget_s) if time_budget_s and time_budget_s > 0 else 0.0
    for idx, (_mtime, p, size) in enumerate(candidates):
        if limit and len(removed) >= limit:
            truncated = idx < len(candidates)
            break
        if budget and (time.monotonic() - started) >= budget:
            truncated = idx < len(candidates)
            break
        if is_referenced is not None and is_referenced(p):
            continue
        if dry_run:
            removed.append(p)
            freed += size
            continue
        try:
            os.remove(p)
            removed.append(p)
            freed += size
        except OSError:
            continue
    return {"removed": removed, "bytes_freed": freed, "count": len(removed),
            "dry_run": dry_run, "truncated": truncated}


def disk_usage_pct(path: str) -> float:
    """Porcentaje de uso del sistema de ficheros que contiene ``path``."""
    try:
        st = shutil.disk_usage(path)
        if st.total <= 0:
            return 0.0
        return 100.0 * float(st.used) / float(st.total)
    except OSError:
        return 0.0
