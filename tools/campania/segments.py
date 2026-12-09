"""Segmentos de evidencia: nombres, manifiestos y utilidades puras.

Formato en disco (spool de producción y anillo de desarrollo):

    <root>/<cam>/<YYYYmmddTHHMMSSZ>.avi     segmento MJPG
    <root>/<cam>/<YYYYmmddTHHMMSSZ>.json    manifiesto (tiempos reales)

El manifiesto es la fuente de verdad temporal: el AVI se escribe con un `fps`
nominal constante, pero cada fotograma guarda su `recv_ts` (epoch) porque la
cámara puede entregar a ritmo irregular. El oráculo usa `recv_ts`, nunca el
índice/fps implícito.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

MANIFEST_VERSION = 1


def utc_stamp(ts: float) -> str:
    """`20261207T153000Z` a partir de un epoch."""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_stamp(stamp: str) -> float | None:
    """Epoch a partir de `20261207T153000Z` (o el nombre de un segmento)."""
    base = os.path.basename(str(stamp))
    if base.endswith(".json"):
        base = base[:-5]
    if base.endswith(".avi"):
        base = base[:-4]
    if base.endswith(".part"):
        base = base[:-5]
    try:
        return datetime.strptime(base, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def segment_paths(root: str, camera_id: str, start_ts: float) -> tuple[str, str]:
    """Rutas (avi, json) de un segmento."""
    name = utc_stamp(start_ts)
    base = os.path.join(root, str(camera_id), name)
    return base + ".avi", base + ".json"


def build_manifest(*, camera_id: str, start_ts: float, end_ts: float,
                   fps_target: float, width: int, height: int,
                   source: str, frames: list[float],
                   dropped_drain: int = 0,
                   failures: list[dict] | None = None) -> dict:
    return {
        "v": MANIFEST_VERSION,
        "camera_id": str(camera_id),
        "start_ts": round(float(start_ts), 3),
        "end_ts": round(float(end_ts), 3),
        "fps_target": float(fps_target),
        "width": int(width),
        "height": int(height),
        "source": str(source),
        "n_frames": len(frames),
        "recv_ts": [round(float(t), 3) for t in frames],
        "dropped_drain": int(dropped_drain),
        "failures": failures or [],
        "created": round(time.time(), 3),
    }


def write_json_atomic(path: str, obj: dict) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_manifest(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def segment_dirs(root: str) -> list[str]:
    """Subdirectorios de cámara existentes (ordenados)."""
    if not os.path.isdir(root):
        return []
    return sorted(
        os.path.join(root, d) for d in os.listdir(root)
        if d.isdigit() and os.path.isdir(os.path.join(root, d))
    )


def list_segments(root: str, camera_id: str | None = None) -> list[dict]:
    """Segmentos completos (avi + json) con su epoch de inicio.

    Un segmento es completo solo si existen `.avi` y `.json` y el AVI no está
    vacío: el recorder renombra al terminar, así que `.part.avi` nunca cuenta.
    """
    dirs = ([os.path.join(root, str(camera_id))] if camera_id else segment_dirs(root))
    out: list[dict] = []
    for d in dirs:
        if not os.path.isdir(d):
            continue
        cam = os.path.basename(d)
        for name in sorted(os.listdir(d)):
            if not name.endswith(".avi") or ".part.avi" in name:
                continue
            base = os.path.join(d, name[:-4])
            avi = base + ".avi"
            meta = base + ".json"
            if not os.path.isfile(meta):
                continue
            try:
                if os.path.getsize(avi) <= 0:
                    continue
            except OSError:
                continue
            ts = parse_stamp(name)
            if ts is None:
                continue
            out.append({"camera_id": cam, "avi": avi, "json": meta, "start_ts": ts})
    out.sort(key=lambda s: (s["camera_id"], s["start_ts"]))
    return out


def segment_coverage(segments: list[dict]) -> dict[str, list[tuple[float, float]]]:
    """Intervalos [inicio, fin] cubiertos por cámara (según manifiesto).

    OJO: es cobertura de lo que EXISTE en el anillo. Para el informe de la
    campaña se debe usar `analyzed_coverage()`: un segmento grabado pero no
    analizado no demuestra que se hayan observado sus caras.
    """
    cov: dict[str, list[tuple[float, float]]] = {}
    for s in segments:
        meta = read_manifest(s["json"]) or {}
        ini = float(meta.get("start_ts") or s["start_ts"])
        fin = float(meta.get("end_ts") or ini)
        if fin < ini:
            ini, fin = fin, ini
        cov.setdefault(str(s["camera_id"]), []).append((ini, fin))
    for cam in cov:
        cov[cam].sort()
    return cov


def analyzed_coverage(segments: list[dict], cache_for) -> dict[str, list[tuple[float, float]]]:
    """Cobertura efectivamente ANALIZADA por cámara.

    Solo cuenta el segmento si `cache_for(segmento)` devuelve una ruta de caché
    existente y no vacía. Un segmento grabado pero pendiente de análisis no
    puede declararse como cobertura: la correlación marcaría sus caras como
    "no registradas" sin haberlas mirado. Este es el dato que debe usar el
    informe (no `segment_coverage`).

    `cache_for` es un callable para no acoplar `segments` al oráculo.
    """
    listos: list[dict] = []
    for s in segments:
        try:
            path = cache_for(s)
        except Exception:  # noqa: BLE001 — una caché rara degrada a no analizada
            continue
        try:
            if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                listos.append(s)
        except OSError:
            continue
    return segment_coverage(listos)


def gaps_in(intervals: list[tuple[float, float]], start: float,
            end: float, min_gap_s: float = 2.0) -> list[tuple[float, float]]:
    """Huecos de evidencia dentro de [start, end].

    Un intervalo sin segmentos se considera NO EVALUABLE, nunca "sin actividad".
    """
    huecos: list[tuple[float, float]] = []
    cur = float(start)
    for ini, fin in sorted(intervals):
        if fin <= start or ini >= end:
            continue
        ini = max(ini, start)
        fin = min(fin, end)
        if ini - cur > min_gap_s:
            huecos.append((cur, ini))
        cur = max(cur, fin)
    if end - cur > min_gap_s:
        huecos.append((cur, end))
    return huecos


def prune_older_than(root: str, retention_h: float, now: float | None = None) -> list[str]:
    """Borra segmentos más antiguos que `retention_h`. Devuelve rutas borradas."""
    now = time.time() if now is None else float(now)
    limite = now - float(retention_h) * 3600.0
    borrados: list[str] = []
    for s in list_segments(root):
        if s["start_ts"] >= limite:
            continue
        for p in (s["avi"], s["json"]):
            try:
                os.remove(p)
                borrados.append(p)
            except OSError:
                pass
    return borrados


def dir_size_bytes(path: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return total


def oldest_segments(root: str, limit: int = 1) -> list[dict]:
    if limit <= 0:
        return []
    return list_segments(root)[:limit]
