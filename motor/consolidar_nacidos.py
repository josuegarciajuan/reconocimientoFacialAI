#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Consolidación al nacer (Fase 5 / M6) — motor/consolidar_nacidos.py

Cuando el clasificador crea una persona NUEVA (verdict new/uncertain/review),
la deja en una cola "pendiente de consolidación". Un disparador (primero que
ocurra) la compara contra las personas existentes usando la galería YA multi-
pose:

  - si el parecido es SÓLIDO (max coseno mutuo >= consolidate_min_cos y margen
    top1-top2 >= consolidate_min_margin) -> FUSIONA con snapshot reversible;
  - si tras `pending_max_attempts` intentos (o plazo duro) NO hay coincidencia
    sólida -> CONFIRMA la persona como nueva definitiva (nunca queda colgando).

Por qué acierta aquí y no en vivo: en vivo la persona recién nacida tenía 1-2
plantillas de una sola pose (el coseno con una vista en pose espejo era ~0.34);
con varias poses acumuladas la misma persona da >=0.50, claramente por encima
del peor impostor limpio (0.456) y de pares reales distintos (0.43).

Uso:
    motor/venv/bin/python motor/consolidar_nacidos.py <local> [--ruta .] [--once]
    # o integrado en el bucle del clasificador (llamada periódica a run_once)
"""
from __future__ import annotations

import argparse
import base64
import itertools
import json
import os
import pickle
import shutil
import sys
import time

import numpy as np
from filelock import FileLock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config                    # noqa: E402
from motor.core.store import FaceStore                  # noqa: E402
from motor.core.matching import best_cosine_robust      # noqa: E402
from motor.core import combined_evidence as ce          # noqa: E402


# ---------------------------------------------------------------------------
# cola pendiente (append-only bajo lock)
# ---------------------------------------------------------------------------

def _queue_path(ruta: str, local_id: str) -> str:
    return os.path.join(ruta, "motor/pending", str(local_id), "pending.jsonl")


def _read_raw(ruta: str, local_id: str) -> list[dict]:
    p = _queue_path(ruta, local_id)
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines() if ln.strip()]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except json.JSONDecodeError:
            continue
        out.append(e)
    return out


def _read_queue(ruta: str, local_id: str) -> list[dict]:
    p = _queue_path(ruta, local_id)
    with FileLock(p + ".lock"):
        return _read_raw(ruta, local_id)


def _write_queue(ruta: str, local_id: str, entries: list[dict]) -> None:
    p = _queue_path(ruta, local_id)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with FileLock(p + ".lock"):
        with open(p, "w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")


def requeue_active(ruta: str, local_id: str) -> list[str]:
    """Devuelve a la cola de consolidación TODA identidad activa.

    La cola solo procesa pendientes: una ficha que salió de ella al
    `confirmada` nunca se vuelve a comparar. Si varias copias del mismo
    individuo llegaron a `confirmada` mientras la fusión estaba retenida,
    quedan duplicadas para siempre. Este barrido explícito las re-encola para
    que `run_once` las evalúe con la lógica normal (umbrales, grupos, guardas).
    Excluye `fusionada` y no duplica entradas ya presentes.
    """
    estados = _person_estados(ruta)
    out: list[str] = []
    for cod, estado in (estados or {}).items():
        if not cod or str(estado) == "fusionada":
            continue
        enqueue(ruta, local_id, cod)
        out.append(cod)
    return out


def enqueue(ruta: str, local_id: str, cod: str, pose: str | None = None) -> None:
    """Marca una persona recién creada como pendiente de consolidación."""
    p = _queue_path(ruta, local_id)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    now = time.time()
    with FileLock(p + ".lock"):
        entries = _read_raw(ruta, local_id)
        if any(e.get("cod") == cod for e in entries):
            return
        entries.append({"cod": cod, "ts": now, "attempts": 0,
                        "pose": pose, "created": now})
        with open(p, "w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")


# ---------------------------------------------------------------------------
# ledger de pases (fuente de la evidencia de continuidad, spec 36)
# ---------------------------------------------------------------------------

def _ledger_path(ruta: str, local_id: str) -> str:
    return os.path.join(ruta, "motor/stream_published", f"{local_id}.jsonl")


def _read_passes(ruta: str, local_id: str, max_rows: int = 5000) -> list[dict]:
    """Filas publicadas normalizadas a `{ts, camera_id, person, bbox, ...}`.

    Es la fuente de evidencia para la continuidad: el ledger ya se escribe en
    `PublicationSink` y ahora incluye `second_person` (spec 36). Tolera líneas
    a medias (un append concurrente) y filas sin persona.

    `max_rows`: el ledger crece sin límite (append-only). La continuidad solo
    necesita pases recientes, así que se lee la COLA del fichero (~`max_rows`
    líneas) en vez de todo: el coste de cada barrido queda acotado aunque el
    servicio lleve semanas en marcha.
    """
    path = _ledger_path(ruta, local_id)
    if not os.path.exists(path):
        return []
    lines: list[str] = []
    try:
        size = os.path.getsize(path)
        # ~1 KB por línea de sobra para bbox + metadatos; se recorta a la cola.
        start = max(0, size - max(1, int(max_rows)) * 1024)
        with open(path, "rb") as fh:
            if start > 0:
                fh.seek(start)
                fh.readline()            # descarta la línea parcial del corte
            raw = fh.read()
        lines = raw.decode("utf-8", errors="replace").splitlines()[-max_rows:]
    except OSError:
        return []
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        person = rec.get("person")
        if not person:
            continue
        # Spec 41: la evidencia física necesita el instante de CAPTURA. Las
        # filas antiguas no lo traen; se usa `ts` (publicación) como último
        # recurso, pero queda marcado para no tratarlo como certeza temporal.
        raw_ts = rec.get("capture_ts")
        has_capture = raw_ts is not None
        if not has_capture:
            raw_ts = rec.get("ts")
        try:
            ts = float(raw_ts or 0.0)
        except (TypeError, ValueError):
            continue
        out.append({
            "ts": ts,
            "ts_is_capture": has_capture,
            "event_id": str(rec.get("event_id") or ""),
            "frame_idx": rec.get("frame_idx"),
            "session_key": rec.get("session_key"),
            "track_key": rec.get("track_key"),
            "camera_id": str(rec.get("camera_id") or ""),
            "person": str(person),
            "bbox": rec.get("bbox") or [],
            "face_side": _safe_float(rec.get("face_side"), 0.0),
            "score": _safe_float(rec.get("score"), 0.0),
            "second": _safe_float(rec.get("second"), 0.0),
            "second_person": (str(rec.get("second_person"))
                              if rec.get("second_person") else None),
        })
    return out


def _safe_float(value, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return out if np.isfinite(out) else float(default)


def _gallery_scorer(store: FaceStore, cfg: Config | None = None,
                    ruta: str | None = None, local_id: str | None = None):
    """Coseno de CENTROIDES entre dos personas, cacheado por par (spec 36).

    Es el coseno que usa `continuity.continuity_links` cuando corre dentro del
    servicio: el ledger histórico no trae `second_person` y el coseno de una
    sola foto de nacimiento (0,20-0,25) no distingue de un impostor. El centroide
    sí: medido en producción, el duplicado 3↔5 da 0,33 y un impostor limpio
    (1↔6) 0,16.

    Si se pasa `cfg`/`ruta`, las personas sin galería se puntúan con su
    evidencia (`identity_evidence`), igual que en `choose_merge_candidate`.
    """
    from motor.core.matching import person_centroid  # noqa: E402

    cache: dict[frozenset, float] = {}

    def _centroid(cod: str):
        c = person_centroid(store, cod)
        if c is not None or cfg is None:
            return c
        enc = _evidence_encodings(ruta, local_id, cod)
        if enc is None or not len(enc):
            return None
        z = enc.mean(axis=0)
        n = float(np.linalg.norm(z))
        return z / n if n > 1e-12 else None

    def _score(a: str, b: str) -> float:
        key = frozenset((a, b))
        if key in cache:
            return cache[key]
        ca = _centroid(a)
        cb = _centroid(b)
        val = float(np.dot(ca, cb)) if ca is not None and cb is not None else 0.0
        cache[key] = val
        return val

    return _score


def _gallery_count(store: FaceStore) -> int:
    """Nº total de encodings: firma barata de "la galería cambió"."""
    try:
        return int(sum(store.count(p) for p in store.persons()))
    except Exception:  # noqa: BLE001
        return 0


# Ledger de evidencia (spec 36): embeddings de CADA pase, aunque la ficha no
# tenga galería (p. ej. nació con una pose extrema que no se admitió).
#
# Spec 41 (2026-12-09): la evidencia ya NO es solo un plan B para fichas sin
# galería. Medido en la muestra nueva: Jack 6↔25 da 0,646 por evidencia y 0,142
# con la galería actual, y varios fragmentos (18, 25, 27) existían SOLO en el
# ledger. Por eso:
#   - la enumeración de identidades une galería y evidencia;
#   - la comparación usa ambas fuentes con topes por fuente;
#   - una ficha solo desaparece de la cola si no existe en NINGUNA de las dos.
def _evidence_path(ruta: str, local_id: str) -> str:
    return os.path.join(ruta, "motor", "identity_evidence", f"{local_id}.json")


# Caché de una entrada: el barrido compara N identidades y leer el JSON por par
# era O(N) aperturas de un fichero de cientos de KB. Se invalida por
# (mtime, tamaño); si no cambia, se reutiliza el diccionario ya parseado.
_EVIDENCE_CACHE: dict[tuple[str, float, int], dict] = {}


def _evidence_persons(ruta: str | None, local_id: str | None) -> dict:
    """Diccionario `{cod: [filas]}` del ledger de identidad (cacheado)."""
    if not ruta or not local_id:
        return {}
    path = _evidence_path(str(ruta), str(local_id))
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, round(float(st.st_mtime), 6), int(st.st_size))
    cached = _EVIDENCE_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    persons = data.get("persons") if isinstance(data, dict) else None
    if not isinstance(persons, dict):
        return {}
    _EVIDENCE_CACHE.clear()          # solo interesa la versión vigente
    _EVIDENCE_CACHE[key] = persons
    return persons


def _evidence_rows(ruta: str | None, local_id: str | None,
                   cod: str) -> list[dict]:
    rows = _evidence_persons(ruta, local_id).get(str(cod)) or []
    return [r for r in rows if isinstance(r, dict)]


def _max_evidence_side(ruta: str | None, local_id: str | None,
                       cod: str) -> float | None:
    """Mayor lado de cara (px) en la evidencia de `cod`, o None si no consta.

    El tamaño no está en la galería; sí en el ledger (`side`). Se usa para no
    fusionar dos personas a partir exclusivamente de caras pequeñas (30-55 px):
    en ese rango dos identidades distintas superan el umbral de coseno y fueron
    el origen de las mezclas 30/43/70.
    """
    sides = []
    for r in _evidence_rows(ruta, local_id, cod):
        try:
            v = float(r.get("side") or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            sides.append(v)
    return max(sides) if sides else None


def _has_evidence_ledger(ruta: str | None, local_id: str | None) -> bool:
    """¿La instancia escribe el ledger de evidencia (`identity_evidence`)?

    Solo el pipeline de stream lo alimenta (`stream_inference_worker`). El
    pipeline clásico de clips no lo escribe: en esas instancias el lado de la
    observación que "se mueve" (V4.4 U04.03) no puede determinarse NUNCA, y
    retener por ello bloqueaba el 100 % de las fusiones (duplicados sin
    consolidar). Sin ledger se vuelve al criterio histórico del máximo del par.
    """
    if not ruta or not local_id:
        return False
    return os.path.isfile(_evidence_path(str(ruta), str(local_id)))


def _moving_evidence_side(ruta: str | None, local_id: str | None,
                          cod: str) -> float | None:
    """Lado de la evidencia MÁS RECIENTE de `cod` (el pase que se mueve).

    V4.4 U04.03: el máximo histórico (`_max_evidence_side`) no equivale a la
    observación concreta que motiva la fusión. Se toma la fila más reciente
    con `ts` y `side` válidos; si no puede determinarse, devuelve None y la
    operación debe RETENERSE (no asumir calidad).
    """
    best_ts = None
    best_side = None
    for r in _evidence_rows(ruta, local_id, cod):
        try:
            ts = float(r.get("ts") or 0.0)
            side = float(r.get("side") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts <= 0.0 or side <= 0.0:
            continue
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_side = side
    return best_side


def _retener_fusion(ruta: str | None, op: str, src: str, dst: str,
                    motivo: str, *, log=None, extra: dict | None = None) -> None:
    """Registra una operación de fusión RETENIDA para revisión.

    V4.4 U04: toda retención (destino impuro, evidencia no determinable,
    historial no disponible) queda en un JSONL runtime fuera de git para poder
    listarla y revisarla. Nunca lanza.
    """
    try:
        if log is not None:
            try:
                log(f"[consolidar] RETENIDA fusión {src}->{dst}: {motivo}")
            except Exception:  # noqa: BLE001
                pass
        if not ruta:
            return
        ruta_log = os.path.join(str(ruta), "motor", "logs",
                                "merges_retenidas.jsonl")
        os.makedirs(os.path.dirname(ruta_log), exist_ok=True)
        rec = {"ts": time.time(), "op": op, "src": src, "dst": dst,
               "motivo": motivo}
        if extra:
            rec.update(extra)
        with open(ruta_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:  # noqa: BLE001 — la auditoría de retención nunca rompe
        pass


def _centroid_pair_cos(store, a: str, b: str) -> float | None:
    """Coseno entre centroides de dos galerías (None si no se puede medir)."""
    try:
        import numpy as np
        ea = store.person_encodings(a)
        eb = store.person_encodings(b)
        if ea is None or eb is None or len(ea) == 0 or len(eb) == 0:
            return None
        ca = ea.mean(axis=0)
        cb = eb.mean(axis=0)
        na = float(np.linalg.norm(ca))
        nb = float(np.linalg.norm(cb))
        if na <= 1e-9 or nb <= 1e-9:
            return None
        return float((ca / na) @ (cb / nb))
    except Exception:  # noqa: BLE001
        return None


def _merge_face_quality_ok(ruta: str | None, local_id: str | None,
                           a: str, b: str, cfg: Config, *,
                           store=None) -> bool:
    """¿Hay al menos una cara de calidad suficiente en el par que se fusiona?

    Excepción: si el parecido de centroides del par es fuerte
    (`consolidate_small_face_cos`, 0,35), se permite fusionar aunque las caras
    que motivan el enlace sean pequeñas (<40 px). Medido 28-dic: misma persona
    con caras pequeñas 0,37-0,42; distintas <=0,12.
    """
    min_side = float(getattr(cfg, "consolidate_min_face_side", 0.0) or 0.0)
    if min_side <= 0:
        return True

    def _strong() -> bool:
        if store is None:
            return False
        thr = float(getattr(cfg, "consolidate_small_face_cos", 0.35) or 0.0)
        if thr <= 0.0:
            return False
        cos = _centroid_pair_cos(store, a, b)
        return bool(cos is not None and cos >= thr)
    if (bool(getattr(cfg, "merge_side_moving", False))
            and _has_evidence_ledger(ruta, local_id)):
        # V4.4 U04.03: evaluar el lado de la observación que MOTIVA la fusión
        # (la evidencia más reciente del origen `a`), no el máximo histórico
        # del par.
        sm = _moving_evidence_side(ruta, local_id, a)
        if sm is not None:
            if float(sm) >= min_side:
                return True
            return _strong()
        # `a` tiene filas pero ninguna con ts usable: no se puede determinar la
        # observación que motiva -> RETENER (no asumir calidad).
        if _evidence_rows(ruta, local_id, a):
            _retener_fusion(ruta, "merge_quality", str(a), str(b),
                            "evidencia_no_determinable")
            return False
        # 2026-12-21: `a` NO tiene ninguna fila (identidad antigua anterior al
        # ledger, o pipeline que acaba de empezar a escribirlo). Antes se
        # retenía SIEMPRE (`evidencia_no_determinable`): al activar el ledger
        # en el pipeline clásico eso bloquearía la fusión de todos los
        # duplicados ya existentes. Se cae al criterio histórico del par; solo
        # se retiene si tampoco hay ningún tamaño conocido.
        sa = _max_evidence_side(ruta, local_id, a)
        sb = _max_evidence_side(ruta, local_id, b)
        if sa is None and sb is None:
            _retener_fusion(ruta, "merge_quality", str(a), str(b),
                            "evidencia_no_determinable")
            return False
        return (max(sa or 0.0, sb or 0.0) >= min_side) or _strong()
    sa = _max_evidence_side(ruta, local_id, a)
    sb = _max_evidence_side(ruta, local_id, b)
    # Sin datos de tamaño (instalaciones antiguas/tests) no se bloquea: se
    # conserva el comportamiento previo. Si hay datos y NINGUNA cara del par
    # llega al mínimo, se fusiona solo con parecido de centroides fuerte.
    if sa is None and sb is None:
        return True
    return (max(sa or 0.0, sb or 0.0) >= min_side) or _strong()


def _strong_vecs_from_rows(rows: list[dict], cfg: Config) -> list[np.ndarray]:
    """Embeddings normalizados de filas de evidencia con cara FUERTE y frontal.

    V4.4 U04.04: se exige tamaño (>= identity_gallery_min_side) y orientación
    frontal comprobadas. Una fila sin `side` o sin `pose` reconocible NO se
    considera evidencia fuerte (antes `side=0` y `pose=None` pasaban).
    """
    import base64

    min_side = float(getattr(cfg, "identity_gallery_min_side", 56.0))
    out: list[np.ndarray] = []
    for r in rows or []:
        try:
            side = float(r.get("side") or 0.0)
            if side <= 0.0 or side < min_side:
                continue
            pose = str(r.get("pose") or "").strip().lower()
            if pose not in ("f", "frontal"):
                continue
            raw = base64.b64decode(str(r.get("emb") or ""))
            if not raw:
                continue
            v = np.frombuffer(raw, dtype=np.float32)
            n = float(np.linalg.norm(v))
            if n > 1e-9 and v.size:
                out.append(v / n)
        except Exception:  # noqa: BLE001
            continue
    return out


def _independent_support_vecs(vecs, cos_dup: float = 0.999) -> list:
    """V4.5 F05/D05: deduplica vectores casi identicos (apoyos repetidos).

    Dos filas con el mismo embedding (coseno >= cos_dup) cuentan como UNA
    observacion independiente; no pueden sumar dos coincidencias.
    """
    out: list = []
    try:
        for v in vecs or []:
            dup = False
            for u in out:
                try:
                    if float(np.dot(v, u)) >= float(cos_dup):
                        dup = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not dup:
                out.append(v)
    except Exception:  # noqa: BLE001
        return list(vecs or [])
    return out


def _store_person_centroid(store, cod: str):
    """Centroide L2-normalizado de las plantillas de `cod` en la galería."""
    try:
        encs = store.person_encodings(cod) if store is not None else None
        if encs is None or len(encs) == 0:
            return None
        m = np.asarray(encs, dtype=np.float32).mean(axis=0)
        n = float(np.linalg.norm(m))
        return m / n if n > 1e-9 else None
    except Exception:  # noqa: BLE001
        return None


def _strong_neighbor_evidence(store: FaceStore, ruta: str, local_id: str,
                              src: str, dst: str, cfg: Config) -> bool:
    """¿Hay evidencia de vecino fuerte entre src y dst (para destinos impuros)?

    V4.4 U04.04: solo filas de ledger fuertes y frontales (NO todas las
    plantillas del destino sospechoso), y se exige evidencia de >=2 plantillas
    fuertes y >=2 coincidencias (una coincidencia aislada no basta).
    V4.4 U04-B: además, "sin contradicción": si un vector fuerte del origen se
    parece claramente MÁS a otra persona de la galería que al destino, no se
    acepta como vecino fuerte.
    """
    try:
        src_rows = _evidence_rows(ruta, local_id, src)
        dst_rows = _evidence_rows(ruta, local_id, dst)
        src_v = _strong_vecs_from_rows(src_rows, cfg)
        dst_v = _strong_vecs_from_rows(dst_rows, cfg)
        # V4.5 F05/D05 + V4.6 F07/A08: apoyos INDEPENDIENTES en origen Y
        # destino. Se deduplican ambos lados (dos combinaciones contra la
        # MISMA observacion de destino no son dos apoyos).
        src_v = _independent_support_vecs(src_v)
        dst_v = _independent_support_vecs(dst_v)
        if len(src_v) < 2 or len(dst_v) < 2:
            return False
        thr = float(getattr(cfg, "merge_impure_neighbor_cos", 0.55))
        # Matriz de compatibilidad.
        src_best = []
        for a in src_v:
            src_best.append(max(float(np.dot(a, b)) for b in dst_v))
        dst_best = []
        for b in dst_v:
            dst_best.append(max(float(np.dot(a, b)) for a in src_v))
        best = max(src_best) if src_best else 0.0
        # Contradiccion: una observacion fuerte del origen que NO coincide con
        # el destino, o una fila fuerte del destino que NO coincide con el
        # origen (contradiccion interna del destino, aunque no exista otra
        # identidad en la galeria).
        if any(x < thr for x in src_best):
            return False
        if any(x < thr for x in dst_best):
            return False
        matched_src = sum(1 for x in src_best if x >= thr)
        matched_dst = sum(1 for x in dst_best if x >= thr)
        if best < thr or matched_src < 2 or matched_dst < 2:
            return False
        # Coherencia interna del destino: dos filas fuertes que no son
        # coherentes entre si evidencian una ficha interna contradictoria.
        try:
            floor = max(0.0, thr - 0.25)
            for i in range(len(dst_v)):
                for j in range(i + 1, len(dst_v)):
                    if float(np.dot(dst_v[i], dst_v[j])) < floor:
                        return False
        except Exception:  # noqa: BLE001
            return False
        # Comprobación de contradicción contra otras identidades de la galería.
        try:
            others = []
            persons = store.persons() if store is not None else []
            for cod in persons:
                if str(cod) == str(dst):
                    continue
                oc = _store_person_centroid(store, str(cod))
                if oc is not None:
                    others.append(oc)
            if others:
                margin = float(getattr(
                    cfg, "merge_impure_contradiction_margin", 0.05))
                for a in src_v:
                    other_best = max(float(np.dot(a, oc)) for oc in others)
                    dst_best_a = max(float(np.dot(a, b)) for b in dst_v)
                    if other_best >= thr and other_best > dst_best_a + margin:
                        return False
        except Exception:  # noqa: BLE001 — no verificable -> no vecino fuerte
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


def _singleton_same_camera_pairs(store: FaceStore, cfg: Config,
                                 ruta: str, local_id: str,
                                 known_codes: set[str],
                                 never_blocked: set,
                                 rows: list[dict] | None = None) -> list[list[str]]:
    """Pares de singletons puros de la misma cámara con evidencia de vecino.

    V4.4 U04.05:
    - Sin historial de pases no se pueden verificar contradicciones -> se
      RETIENE (no se generan pares).
    - Los bloqueos por coocurrencia se recalculan aquí a partir de `rows`
      (no dependen de que otros flags hayan cargado el historial).
    - Un fallo en la comprobación de pureza NO se interpreta como "puro": se
      retiene esa ficha.
    """
    if not rows:
        _retener_fusion(ruta, "merge_singleton", "", "",
                        "historial_no_disponible")
        return []
    try:
        from motor.core import continuity
        local_blocked = (continuity.blocking_pairs(rows, cfg)
                         | continuity.hard_blocking_pairs(rows, cfg))
    except Exception:  # noqa: BLE001 — no se puede verificar -> retener
        _retener_fusion(ruta, "merge_singleton", "", "",
                        "historial_no_verificable")
        return []
    never_blocked = set(never_blocked or set()) | local_blocked
    try:
        from motor.core.gallery_health import purity_suspect
    except Exception:  # noqa: BLE001
        purity_suspect = None
    min_cos = float(getattr(cfg, "merge_singleton_cos", 0.60))
    cand = []
    for cod in sorted(known_codes):
        try:
            if store is not None and store.person(cod) is not None:
                if store.count(cod) > 1:
                    continue
            ev = _evidence_rows(ruta, local_id, cod)
            if len(ev) != 1:
                continue
            cam = str(ev[0].get("camera_id") or "")
            if not cam:
                continue
            if purity_suspect is not None:
                try:
                    if store is not None and purity_suspect(
                            store, cod, float(getattr(cfg, "purity_p5", 0.20))):
                        continue
                except Exception:  # noqa: BLE001 — pureza no verificable
                    continue
            vec = _face_centroid(store, cfg, ruta, local_id, cod)
            if vec is None:
                continue
            cand.append((cod, cam, vec))
        except Exception:  # noqa: BLE001
            continue
    out = []
    for i, (a, ca, va) in enumerate(cand):
        for b, cb, vb in cand[i + 1:]:
            if ca != cb:
                continue
            pair = frozenset((a, b))
            if pair in never_blocked:
                continue
            cos = float(np.dot(va, vb))
            if cos >= min_cos:
                out.append([a, b])
    return out


def _decode_evidence_rows(rows: list[dict]) -> list[np.ndarray]:
    """Embeddings normalizados de filas del ledger (ignora corruptas/objetos)."""
    import base64

    out: list[np.ndarray] = []
    for r in rows:
        if str(r.get("kind") or "") == "object":
            continue
        text = r.get("emb")
        if not text:
            continue
        try:
            a = np.frombuffer(base64.b64decode(text),
                              dtype=np.float16).astype(np.float32)
        except Exception:  # noqa: BLE001 — entrada corrupta se ignora
            continue
        n = float(np.linalg.norm(a))
        if a.size and n > 1e-9:
            out.append(a / n)
    return out


def _evidence_encodings(ruta: str | None, local_id: str | None, cod: str,
                        max_n: int = 8) -> np.ndarray | None:
    """Embeddings normalizados de la ficha desde el ledger de identidad."""
    embs = _decode_evidence_rows(_evidence_rows(ruta, local_id, cod))
    if not embs:
        return None
    return np.stack(embs[-max(1, int(max_n)):])


def _dedupe_encodings(mat: np.ndarray, cos: float = 0.995) -> np.ndarray:
    """Quita copias casi idénticas (muchos fotogramas de la misma toma).

    Sin esto, 80 pases de una foto fija dominan la media y la comparación deja
    de representar a la persona. Se conserva el primero de cada grupo.
    """
    a = np.asarray(mat, dtype=np.float32)
    if len(a) <= 1:
        return a
    keep: list[np.ndarray] = []
    for row in a:
        if not keep:
            keep.append(row)
            continue
        if float(np.max(np.stack(keep) @ row)) < cos:
            keep.append(row)
    return np.stack(keep)


def _encodings_for(store: FaceStore, cfg: Config,
                   ruta: str | None, local_id: str | None,
                   cod: str) -> np.ndarray | None:
    """Vectores de `cod`: galería + evidencia, con topes y sin duplicados.

    Spec 41: la galería ya no oculta la evidencia. Antes se usaba la evidencia
    solo si `person_encodings` estaba vacío; una plantilla antigua bastaba para
    ignorar pases recientes mucho más representativos (Jack 6/25).
    """
    parts: list[np.ndarray] = []
    enc = store.person_encodings(cod)
    if enc is not None and len(enc):
        a = np.asarray(enc, dtype=np.float32)
        n = np.linalg.norm(a, axis=-1, keepdims=True)
        n[n == 0] = 1.0
        gallery = a / n
        limit = int(getattr(cfg, "consolidation_gallery_max", 0) or 0)
        parts.append(gallery[-limit:] if limit > 0 else gallery)
    if bool(getattr(cfg, "consolidation_use_evidence", True)):
        ev = _evidence_encodings(
            ruta, local_id, cod,
            max_n=int(getattr(cfg, "consolidation_evidence_max", 8) or 8))
        if ev is not None and len(ev):
            parts.append(ev)
    if not parts:
        return None
    merged = parts[0] if len(parts) == 1 else np.vstack(parts)
    return _dedupe_encodings(merged)


def _identity_codes(store: FaceStore, ruta: str | None = None,
                    local_id: str | None = None) -> list[str]:
    """Identidades conocidas: galería ∪ ledger de evidencia (orden estable).

    Spec 41: una ficha con foto y evidencia pero sin `face_enc_v2` existe para
    la consolidación; antes era invisible y además se descartaba de la cola.
    """
    codes: list[str] = []
    seen: set[str] = set()
    try:
        for cod in store.persons():
            cod = str(cod)
            if cod and cod not in seen:
                seen.add(cod)
                codes.append(cod)
    except Exception:  # noqa: BLE001
        pass
    for cod in _evidence_persons(ruta, local_id):
        cod = str(cod)
        if cod and cod not in seen:
            seen.add(cod)
            codes.append(cod)
    return codes


def _person_estados(ruta: str | None) -> dict[str, str]:
    """Estado de BD por `cod_interno` (`tentativa`/`confirmada`/`fusionada`).

    Best-effort: si la BD no responde devuelve un dict vacío y el llamador no
    filtra nada (comportamiento previo). Se usa para NO volver a fusionar una
    identidad ya absorbida en la misma pasada: ese reingreso es lo que produce
    los ciclos A->B->A que dejan dos fichas marcadas como `fusionada` entre sí.
    """
    try:
        from motor.core.backup import _mysql  # noqa: E402
        filas = _mysql(ruta or ".", "SELECT cod_interno, estado FROM personas")
    except Exception:  # noqa: BLE001 — sin estado no se rompe la pasada
        return {}
    estado: dict[str, str] = {}
    for fila in filas:
        partes = fila.split("\t")
        if len(partes) >= 2 and partes[0]:
            estado[partes[0]] = partes[1]
    return estado


def _solo_vivas(members, estados: dict[str, str], absorbed: set[str]
                ) -> list[str]:
    """Miembros fusionables: ni absorbidos en esta pasada ni `fusionada` en BD."""
    out: list[str] = []
    for cod in members:
        if cod in absorbed:
            continue
        if estados and estados.get(cod) == "fusionada":
            continue
        out.append(cod)
    return out


def _is_real_identity(store: FaceStore, ruta: str | None,
                      local_id: str | None, cod: str,
                      estados: dict[str, str]) -> bool:
    """¿`cod` es una identidad REAL o un fantasma de la evidencia/cola?

    Un código fantasma (p. ej. `wDFwJzte...`) aparece en el ledger de evidencia
    o en la cola de pendientes pero NO tiene galería ni fila viva en BD: es un
    código que ya se fusionó (o que nunca existió) y que, al re-proponerse,
    producía un bucle de "FUSIONADA (0 encodings)" cada barrido.

    Regla:
      - con ficha en el store (aunque no tenga encodings: provisional de cuerpo
        con apariencia) -> real;
      - ficha sin galería ni ficha en store pero con EVIDENCIA -> real solo si
        existe fila viva en BD (`tentativa`/`confirmada`/...); sin BD disponible
        (`estados` vacío) se mantiene el comportamiento histórico y se acepta
        (degradación segura);
      - sin ficha, sin evidencia y sin fila viva -> fantasma.
    """
    if store.person(cod) is not None:
        return True
    if estados:
        estado = estados.get(cod)
        return bool(estado) and estado != "fusionada"
    return bool(_evidence_rows(ruta, local_id, cod))


def _face_centroid(store: FaceStore, cfg: Config, ruta: str | None,
                   local_id: str | None, cod: str) -> np.ndarray | None:
    """Centroide L2-normalizado de galería ∪ evidencia (o None)."""
    enc = _encodings_for(store, cfg, ruta, local_id, cod)
    if enc is None or not len(enc):
        return None
    c = np.asarray(enc, dtype=np.float32).mean(axis=0)
    n = float(np.linalg.norm(c))
    return c / n if n > 1e-12 else None


def _silhouette_best(store: FaceStore, a: str, b: str,
                     obs_max: int = 4) -> float | None:
    """Mejor similitud de silueta entre las observaciones de `a` y `b`.

    `None` si alguna ficha no tiene silueta. Es una señal CRUDA (no calibrada):
    entre personas distintas alcanza 0,97, así que el umbral es alto y solo
    corrobora; nunca decide sola. `obs_max` acota el coste (4x4 comparaciones
    por par) en galerías con decenas de observaciones.
    """
    sa = store.person_sils(a) or []
    sb = store.person_sils(b) or []
    sa = [np.asarray(s, dtype=np.float32) for s in sa if s is not None]
    sb = [np.asarray(s, dtype=np.float32) for s in sb if s is not None]
    if not sa or not sb:
        return None
    from motor.core.zones import silhouette_sim  # noqa: E402
    best = 0.0
    for x in sa[-max(1, obs_max):]:
        for y in sb[-max(1, obs_max):]:
            best = max(best, float(silhouette_sim(x, y)))
    return best


def _torso_hist_best(store: FaceStore, a: str, b: str,
                     fresh_min: float = 0.5,
                     now: float | None = None,
                     ttl_days: float = 30.0,
                     obs_max: int = 4) -> float | None:
    """Mejor intersección de histograma HSV del torso entre `a` y `b`.

    Solo considera observaciones con frescura >= `fresh_min` (una prenda
    caducada no debe corroborar). `None` si no hay descriptores válidos.
    `obs_max` acota el coste (la historieta de una ficha puede tener decenas de
    descriptores; comparar todos contra todos no aporta y encarece el barrido).
    """
    from motor.core.appearance import _hist_intersection, freshness  # noqa: E402

    def _descs(cod: str):
        gal = store.person_appearance(cod) or {}
        out = []
        for d, ts in zip(gal.get("desc") or [], gal.get("ts") or []):
            arr = np.asarray(d, dtype=np.float32).ravel()
            if arr.size != 144 or not np.any(arr):
                continue
            if freshness(float(ts or 0.0), now, ttl_days) < fresh_min:
                continue
            out.append(arr)
        return out[-max(1, obs_max):]

    da, db = _descs(a), _descs(b)
    if not da or not db:
        return None
    best = 0.0
    for x in da:
        for y in db:
            best = max(best, float(_hist_intersection(x[:96], y[:96])))
    return best


def _combined_pair_signals(store: FaceStore, cfg: Config, ruta: str | None,
                           local_id: str | None, a: str, b: str,
                           runner_pairs: set[frozenset],
                           cents: dict[str, np.ndarray | None]) -> dict:
    """Señales independientes que corroboran que (a, b) son la misma persona.

    Devuelve `{nombre: valor}` solo con las señales que superan su umbral. El
    llamador exige `combined_min_signals` (2 por defecto). Un par con UNA sola
    señal NUNCA se fusiona: es la diferencia entre "parecido" y "evidencia".

    ANCLA DE CARA (`combined_require_face`, por defecto SÍ): medido en
    producción, silueta+torso solos fusionan personas distintas (p4↔p45:
    sil 0,96 + torso 0,78 sin ser la misma persona). La apariencia y la forma
    NO son identidad; solo corroboran una cara en banda débil. Por eso, si no
    hay señal de cara, el par no es candidato combinado (las fichas sin cara
    siguen teniendo las vías de continuidad/runner-up).
    """
    signals: dict[str, float] = {}

    face = None
    ca, cb = cents.get(a), cents.get(b)
    if ca is not None and cb is not None:
        face = float(ca @ cb)

    # Ancla de cara: sin señal de cara el par no es candidato combinado. Se
    # comprueba ANTES de calcular silueta/torso para no encarecer el barrido.
    if not ce.qualify_signals({ce.FACE: face}, cfg):
        return {}

    raw: dict[str, float | None] = {ce.FACE: face}
    # Silueta desactivada por defecto (degenerada en producción: todos los
    # pares distintos >= 0,975). Solo si se reemplaza por un descriptor que
    # discrimine y se valida con tools/eval_merge.py.
    if bool(getattr(cfg, "combined_use_sil", False)):
        raw[ce.SIL] = _silhouette_best(store, a, b)
    raw[ce.TORSO] = _torso_hist_best(
        store, a, b,
        fresh_min=float(getattr(cfg, "combined_torso_fresh_min", 0.50)),
        ttl_days=float(getattr(cfg, "torso_ttl_days", 30.0)))
    signals = ce.qualify_signals(raw, cfg)

    # "Tercero persistente": solo si el flag existente está activo. Medido en
    # producción: p25↔p45 (personas DISTINTAS) es un runner-up persistente, así
    # que por defecto NO es señal independiente.
    if bool(getattr(cfg, "consolidate_runnerup", False)) \
            and frozenset((a, b)) in runner_pairs:
        signals["runnerup"] = 1.0

    return signals


def _complete_link_groups(cands: dict[frozenset, dict]) -> list[list[str]]:
    """Agrupa pares candidatos exigiendo ENLACE COMPLETO.

    Un grupo solo se forma si TODOS los pares internos están en `cands` (la
    regla combinada se cumple par a par). Así no se arrastran personas
    distintas por transitividad (a~b, b~c, a!~c). Devuelve grupos únicos.
    """
    groups: list[set[str]] = []
    for pair in cands:
        members = set(pair)
        placed = False
        for g in groups:
            new = g | members
            if all(frozenset((x, y)) in cands
                   for x, y in itertools.combinations(new, 2)):
                g.update(members)
                placed = True
                break
        if not placed:
            groups.append(set(members))
    unique: list[list[str]] = []
    seen: set[frozenset] = set()
    for g in groups:
        key = frozenset(g)
        if len(g) < 2 or key in seen:
            continue
        seen.add(key)
        unique.append(sorted(g))
    unique.sort(key=len, reverse=True)
    return unique


def _evidence_passes(ruta: str | None, local_id: str | None, cod: str) -> int:
    """Nº de pases registrados para la ficha en el ledger de identidad."""
    return len(_evidence_rows(ruta, local_id, cod))


def _evidence_total(ruta: str | None, local_id: str | None) -> int:
    """Nº total de pases del ledger de identidad (firma de "hay evidencia nueva")."""
    persons = _evidence_persons(ruta, local_id)
    return sum(len(v) for v in persons.values() if isinstance(v, list))


def _evidence_signature(ruta: str | None, local_id: str | None) -> str:
    """Firma de contenido del ledger (mtime+tamaño), no solo nº de filas.

    Spec 41: `evidence_n` contaba filas; al alcanzar el tope de retención el
    total se queda quieto aunque el contenido cambie y la ficha no se
    reevaluaba. Ahora un cambio real de contenido cambia la firma.
    """
    if not ruta or not local_id:
        return ""
    path = _evidence_path(str(ruta), str(local_id))
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return f"{int(st.st_size)}:{int(st.st_mtime_ns)}"


def _groups_from_pairs(pairs, store: FaceStore,
                       ruta: str | None = None,
                       local_id: str | None = None) -> list[list[str]]:
    """Une pares (frozenset) en grupos conexos de personas EXISTENTES.

    Spec 41: "existente" = aparece en la galería **o** en el ledger de
    evidencia. Antes solo se miraba la galería y una ficha con foto pero sin
    `face_enc_v2` se descartaba del grupo aunque tuviera evidencia.
    """
    known = set(_identity_codes(store, ruta, local_id))
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    for pair in pairs:
        members = [str(m) for m in pair]
        if len(members) < 2:
            continue
        if any(m not in known for m in members):
            continue
        base = find(members[0])
        for m in members[1:]:
            other = find(m)
            if other != base:
                parent[other] = base
    buckets: dict[str, list[str]] = {}
    for node in parent:
        buckets.setdefault(find(node), []).append(node)
    return [sorted(v) for v in buckets.values() if len(v) >= 2]


def _dup_groups_all(store: FaceStore, cfg: Config,
                    ruta: str | None, local_id: str | None,
                    cos: float) -> list[list[str]]:
    """Grupos de duplicados por centroide sobre galería ∪ evidencia.

    Spec 41: `matching.dup_groups` solo recorre `store.persons()`, así que las
    fichas sin galería nunca entraban a un grupo aunque su evidencia fuera
    concluyente (Jack 18/25/27). Enlace COMPLETO (todos los pares del grupo
    cumplen `cos`) para no arrastrar personas distintas por transitividad.
    """
    cents: dict[str, np.ndarray] = {}
    for cod in _identity_codes(store, ruta, local_id):
        enc = _encodings_for(store, cfg, ruta, local_id, cod)
        if enc is None or not len(enc):
            continue
        c = enc.mean(axis=0)
        n = float(np.linalg.norm(c))
        if n > 1e-12:
            cents[cod] = c / n
    keys = list(cents)
    n = len(keys)
    if n < 2:
        return []
    mat = np.stack([cents[k] for k in keys]) @ np.stack(
        [cents[k] for k in keys]).T
    seen: set[int] = set()
    groups: list[list[str]] = []
    for i in range(n):
        if i in seen:
            continue
        cand = [j for j in range(n)
                if j != i and mat[i, j] >= cos and j not in seen]
        if not cand:
            seen.add(i)
            continue
        g = [i]
        for j in cand:
            if all(mat[j, k] >= cos for k in g):
                g.append(j)
        if len(g) >= 2:
            for j in g:
                seen.add(j)
            groups.append([keys[j] for j in g])
        else:
            seen.add(i)
    groups.sort(key=len, reverse=True)
    return groups


def _runnerup_pairs(rows: list[dict], cfg: Config) -> set[frozenset]:
    """Pares con "segundo persistente" (spec 36).

    Para `a` cuenta los pases cuyo `second_person == b` y `second >=
    dup_runnerup_min_cos`. Exige `dup_runnerup_min_obs` (3). Además, si `b`
    tiene pases propios, su segundo NO debe apuntar de forma persistente a una
    TERCERA persona: eso evita encadenar a→b→c por un puente. La simetría
    estricta (a→b y b→a) no vale: en un corte de pista el pase que vuelve suele
    ser el único que "ve" al anterior, y la medida real es unilateral.
    """
    need = max(1, int(getattr(cfg, "dup_runnerup_min_obs", 3)))
    min_cos = float(getattr(cfg, "dup_runnerup_min_cos", 0.17))
    counts: dict[tuple[str, str], int] = {}
    for r in rows:
        a = str(r.get("person") or "")
        b = str(r.get("second_person") or "")
        if not a or not b or a == b:
            continue
        if _safe_float(r.get("second"), 0.0) < min_cos:
            continue
        counts[(a, b)] = counts.get((a, b), 0) + 1
    pairs: set[frozenset] = set()
    for (a, b), n in counts.items():
        if n < need:
            continue
        # Puente: si `b` apunta persistentemente a otra persona, no fusionar.
        bridge = any(cnt >= need for (src, _dst), cnt in counts.items()
                     if src == b and _dst != a)
        if bridge:
            continue
        pairs.add(frozenset((a, b)))
    return pairs


# ---------------------------------------------------------------------------
# decisión pura (testeable sin BD)
# ---------------------------------------------------------------------------

def choose_merge_candidate(store: FaceStore, cfg: Config, cod: str,
                           exclude: set[str] | None = None,
                           k: int = 5,
                           blocked: set | None = None,
                           ruta: str | None = None,
                           local_id: str | None = None) -> str | None:
    """Mejor persona con la que fusionar `cod` (o None).

    Criterio (galerías ricas, Fase 5):
      - mejor coseno mutuo >= cfg.consolidate_min_cos
      - el 2º mejor candidato queda a >= cfg.consolidate_min_margin del 1º
      - además la media robusta top-k del par supera consolidate_min_cos - 0.05
        (evita depender de un único encoding puente).
    Excluye a otras personas también pendientes salvo cuando no quede otra
    opción: el nacido más antiguo es el destino natural de un nacido gemelo.
    `blocked` (Fase 3): pares de personas co-ocurrentes (misma cámara a la vez)
    que son DISTINTAS y NUNCA deben fusionarse.
    """
    enc = _encodings_for(store, cfg, ruta, local_id, cod)
    blocked = blocked or set()
    if enc is None or len(enc) == 0:
        # F7: persona PROVISIONAL (solo cuerpo/apariencia, sin cara todavía):
        # se intenta reconciliar por apariencia con una identidad ya con cara.
        return _choose_by_appearance(store, cfg, cod, exclude, blocked)
    exclude = exclude or set()
    ranked: list[tuple[float, str]] = []
    for other in _identity_codes(store, ruta, local_id):
        if other == cod or other in exclude:
            continue
        if frozenset((cod, other)) in blocked:
            continue
        g = _encodings_for(store, cfg, ruta, local_id, other)
        if g is None or len(g) == 0:
            continue
        sims = enc @ g.T
        mx = float(np.max(sims))
        # Media robusta top-k de la MEJOR fila del par. Usar solo `enc[0]`
        # (spec 41) dejaba fuera la evidencia cuando la primera plantilla de la
        # galería era antigua o de otra pose: Jack 6 tenía 0,646 por evidencia
        # y la comprobación de robustez miraba una fila de 0,14 -> None.
        kk = max(1, min(int(k), sims.shape[1]))
        top = np.sort(sims, axis=1)[:, -kk:]
        r = float(top.mean(axis=1).max())
        # 2026-12-04: con fragmentos en poses distintas el `max` par puede ser
        # bajo (0,13-0,30) aunque sea la misma persona. Se combina con el
        # centroide y la media top-k, que son más estables con galerías ricas.
        c1 = enc.mean(axis=0); c1 /= max(1e-9, float(np.linalg.norm(c1)))
        c2 = g.mean(axis=0); c2 /= max(1e-9, float(np.linalg.norm(c2)))
        cent = float(c1 @ c2)
        tk = float(np.sort(enc @ g.T, axis=None)[-3:].mean())
        score = max(mx, r, cent, tk)
        ranked.append((score, r, other))
    if not ranked:
        return None
    ranked.sort(key=lambda t: -t[0])
    best_max, best_rob, best_cod = ranked[0]
    if best_max < cfg.consolidate_min_cos:
        return None
    if len(ranked) > 1 and (best_max - ranked[1][0]) < cfg.consolidate_min_margin:
        # A2 (2026-12-04): con 3+ copias del MISMO individuo el margen nunca se
        # cumple y la consolidación no reparaba nada. Si el 2º candidato es otra
        # copia (centroides >= identity_dup_group_cos), el destino es el canónico
        # del grupo y SÍ se fusiona. Si es una persona DISTINTA, se mantiene el
        # `uncertain` (precisión sobre recall).
        if not bool(getattr(cfg, "consolidation_groups", True)):
            return None
        cands = [best_cod] + [t[2] for t in ranked[1:]
                              if best_max - t[0] < cfg.consolidate_min_margin]
        cos = float(getattr(cfg, "identity_dup_group_cos", 0.50))
        try:
            from motor.core.matching import canonical_member, same_individual
            if not all(same_individual(store, best_cod, other, cos=cos)
                       for other in cands[1:]):
                return None
            canon = canonical_member(store, cands)
        except Exception:  # noqa: BLE001
            return None
        if not _merge_face_quality_ok(ruta, local_id, cod, canon or best_cod, cfg):
            return None
        return canon or best_cod
    if best_rob < cfg.consolidate_min_cos - 0.05:
        return None
    if not _merge_face_quality_ok(ruta, local_id, cod, best_cod, cfg):
        return None
    return best_cod


def _choose_by_appearance(store: FaceStore, cfg: Config, cod: str,
                          exclude: set[str] | None, blocked: set) -> str | None:
    """Reconcilia una persona provisional (sin cara) por galería de APARIENCIA.

    Compara su descriptor de torso más reciente contra la galería de apariencia
    de cada persona con cara; exige `provisional_min_cos` sobre score*confianza.
    Conservador: la apariencia sola nunca debe fusionar a dos personas distintas.
    """
    from motor.core.appearance import Appearance, layer_score  # noqa: E402
    gal = store.person_appearance(cod)
    if not gal or not gal.get("desc"):
        return None
    q = np.asarray(gal["desc"][-1], dtype=np.float32)
    exclude = exclude or set()
    best, best_sc = None, 0.0
    for other in store.persons():
        if other == cod or other in exclude:
            continue
        if frozenset((cod, other)) in blocked:
            continue
        og = store.person_appearance(other)
        if not og or not og.get("desc"):
            continue
        gallery = [Appearance(d, ts, s) for d, ts, s in
                   zip(og["desc"], og["ts"], og.get("src", [""] * len(og["desc"])))]
        # Similitud corregida (media L1 de la grilla). `provisional_min_cos`
        # se calibró sobre la fórmula antigua (caía a 0): NO se ajusta a ciegas;
        # validar la separación intra/inter con tools/eval_torso.py.
        s, c, avail = layer_score(q, gallery, ttl_days=cfg.torso_ttl_days)
        if avail and c > 0 and s * c > best_sc:
            best_sc = s * c
            best = other
    if best is not None and best_sc >= cfg.provisional_min_cos:
        return best
    return None


def _distinct_poses(store: FaceStore, cod: str,
                    ruta: str | None = None,
                    local_id: str | None = None) -> int:
    """Poses distintas de la ficha (galería + ledger de evidencia)."""
    poses: set = set()
    p = store.person(cod)
    if p:
        poses.update(po for po in (p.get("poses") or []) if po)
    if ruta and local_id:
        poses.update(r.get("pose")
                     for r in _evidence_rows(ruta, local_id, cod)
                     if r.get("pose"))
    return len(poses)


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------

def _row_embedding(row: dict) -> np.ndarray | None:
    """Embedding normalizado de una fila de evidencia (o None si no la tiene)."""
    import base64
    text = row.get("emb")
    if not text:
        return None
    try:
        a = np.frombuffer(base64.b64decode(text),
                          dtype=np.float16).astype(np.float32)
    except Exception:  # noqa: BLE001 — fila corrupta se ignora
        return None
    n = float(np.linalg.norm(a))
    if not a.size or n <= 1e-9:
        return None
    return a / n


def _enrich_gallery_from_evidence(cfg: Config, store: FaceStore,
                                  rows: list[dict], dst: str,
                                  log=print) -> int:
    """Migra a la galería `dst` los encodings de EVIDENCIA que la admisión admite.

    Antes, fusionar dos personas movía la galería y las filas de evidencia, pero
    los encodings que solo vivían en la evidencia NO entraban en la galería: una
    ficha sin galería (Josué 33/34, Kenia 37) fusionaba y no aportaba ni un
    rasgo facial, así que el centroide no aprendía poses nuevas.

    Reglas de admisión (paridad con `stream_inference_worker.should_admit`, con lo
    que la evidencia guarda): lado mínimo (el de match si el pase fue un match
    seguro), frontalidad (|yaw|/|pitch| dentro de los límites de match) y
    deduplicación (coseno > `identity_dup_cosine` contra lo ya guardado o contra
    lo aceptado). La nitidez NO se puede reevaluar (la evidencia no guarda el
    Laplaciano); se documenta como diferencia consciente. Tope
    `identity_max_encodings`: la galería nunca supera ese tamaño por esta vía.

    Devuelve cuántos encodings se añadieron.
    """
    cap = int(getattr(cfg, "identity_max_encodings", 60))
    dest = store.person_encodings(dst)
    mat: np.ndarray | None = None
    if dest is not None and len(dest):
        mat = np.asarray(dest, dtype=np.float32)
        n = np.linalg.norm(mat, axis=1, keepdims=True)
        n[n == 0] = 1.0
        mat = mat / n
    have = 0 if mat is None else len(mat)
    if have >= cap:
        return 0

    max_yaw = float(getattr(cfg, "identity_match_max_yaw", 60.0))
    max_pitch = float(getattr(cfg, "identity_max_pitch", 45.0))
    dup = float(getattr(cfg, "identity_dup_cosine", 0.97))
    min_side_secure = float(getattr(cfg, "identity_match_min_side", 40.0))
    min_side = float(getattr(cfg, "identity_gallery_min_side", 56.0))
    secure_thr = float(getattr(cfg, "centroid_secure_threshold", 0.45))

    cands: list[tuple[float, float, np.ndarray, str, str]] = []
    for r in rows:
        if not isinstance(r, dict) or str(r.get("kind") or "") == "object":
            continue
        emb = _row_embedding(r)
        if emb is None:
            continue
        side = _safe_float(r.get("side"), 0.0)
        if side <= 0:
            continue
        if (abs(_safe_float(r.get("yaw"), 0.0)) > max_yaw
                or abs(_safe_float(r.get("pitch"), 0.0)) > max_pitch):
            continue
        score = _safe_float(r.get("score"), 0.0)
        need = min_side_secure if score >= secure_thr else min_side
        if side < need:
            continue
        cands.append((score, side, emb,
                      str(r.get("pose") or ""), str(r.get("camera_id") or "")))

    # Mejor score/lado primero: si se llega al tope, entra lo más fiable.
    cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
    embs: list[np.ndarray] = []
    quals: list[float] = []
    poses: list[str] = []
    srcs: list[str] = []
    for _score, side, emb, pose, cam in cands:
        if have + len(embs) >= cap:
            break
        if mat is not None and len(mat):
            if float(np.max(mat @ emb)) > dup:
                continue
        embs.append(emb)
        quals.append(float(side))
        poses.append(pose)
        srcs.append(f"merge_evidence:{cam}")
        mat = emb[None, :] if mat is None else np.vstack([mat, emb[None, :]])
    if embs:
        store.add(dst, embs, quals, poses, sources=srcs, sils=None)
        log(f"[consolidar] {dst}: +{len(embs)} encodings desde evidencia")
    return len(embs)


def _merge_pair(ruta: str, local_id: str, store: FaceStore, src: str, dst: str,
                log=print, op: str = "merge",
                details: dict | None = None,
                estados: dict[str, str] | None = None,
                cfg: Config | None = None) -> bool:
    """Fusiona `src` en `dst` con snapshot reversible + journal (una unidad).

    Orden (spec 41): snapshot -> BD -> galería -> evidencia -> carpetas.
    La BD va ANTES de tocar la galería para que un `fusionar` imposible (destino
    inexistente, error de permisos) no deje el store cambiado y la BD sin
    actualizar. Si algo falla después del snapshot, `restore_person` devuelve la
    fuente a la galería y el journal conserva la copia exacta.

    Guarda defensiva (Tarea 3): si `src` no existe (sin persona en el store y
    sin filas de evidencia) NO se fusiona, no se crea un destino fantasma y no
    se registra "FUSIONADA" (era el log engañoso del bucle wDFw...). Igual si el
    destino no existe ni tiene evidencia: no se inventa una identidad.
    `details` se anexa al journal (p. ej. las señales de `merge_combined`).
    """
    src_person = store.person(src)
    if src_person is None and not _evidence_rows(ruta, local_id, src):
        log(f"[consolidar] skip {src}->{dst}: origen inexistente "
            f"(sin galería, sin evidencia y sin fila en el store)")
        return False
    if store.person(dst) is None and not _evidence_rows(ruta, local_id, dst):
        log(f"[consolidar] skip {src}->{dst}: destino inexistente "
            f"(no se crea una identidad vacía)")
        return False
    if cfg is not None and bool(getattr(cfg, "merge_impure_dst_guard", False)):
        # V4.3 corrección (3): destino con galería impura solo fusiona con
        # evidencia de vecino fuerte; si no, la fusión se RETIENE y registra.
        impuro = False
        try:
            from motor.core.gallery_health import purity_suspect, coherence
            if purity_suspect(store, dst, float(getattr(cfg, "purity_p5", 0.20))):
                impuro = True
            else:
                min_coh = float(getattr(cfg, "identity_gallery_min_coherence", 0.0))
                if min_coh > 0 and store.count(dst) >= 4:
                    if coherence(store, dst) < min_coh:
                        impuro = True
        except Exception:  # noqa: BLE001
            # V4.4 U04.04: si la verificación de pureza NO puede completarse,
            # se trata como sospechosa (impuro=True) y se exige vecino fuerte;
            # antes una excepción se interpretaba como "no impuro" y fusionaba.
            impuro = True
        if impuro and not _strong_neighbor_evidence(
                store, ruta, local_id, src, dst, cfg):
            _retener_fusion(ruta, op, src, dst,
                            "destino_impuro_sin_vecino_fuerte", log=log)
            return False
    if store.person(dst) is None and estados:
        estado_dst = estados.get(dst)
        if not estado_dst or estado_dst == "fusionada":
            log(f"[consolidar] skip {src}->{dst}: destino sin galería y sin "
                f"fila viva en BD (fantasma)")
            return False
    try:
        from motor.core.backup import new_backup_dir  # noqa: E402
        out_dir = new_backup_dir(ruta, "consolidar")
        store.save_snapshot_bytes(os.path.join(out_dir, "face_enc_v2.bak"))
        # 1) BD primero con semántica de identidad (`fusionar` NO borra; el
        #    origen queda 'fusionada'). Si la BD no responde se sigue con la
        #    galería y se anota el estado en el journal: no se pierde nada y el
        #    siguiente barrido puede reconciliar.
        bd_status = _merge_bd(ruta, src, dst)
        if bd_status == "error":
            log(f"[consolidar] BD no disponible al fusionar {src}->{dst}; "
                f"se fusiona la galería y se anota para revisión")
        # 2) Galería, 3) evidencia, 4) carpetas. Un fallo posterior deja una
        #    duplicación recuperable (nunca una pérdida): el journal conserva la
        #    copia de la persona fuente y el snapshot del store.
        merged = store.merge_undoable(dst, src)
        # Enriquecimiento: los encodings que solo vivían en la evidencia de la
        # fuente se evalúan con la admisión y, si pasan, entran en la galería
        # del destino (antes solo cambiaban de dueño en el ledger y el matcher
        # no los veía). Debe ir ANTES de `_merge_evidence`, que borra las filas
        # de `src`.
        _cfg = cfg if cfg is not None else Config()
        gallery_added = _enrich_gallery_from_evidence(
            _cfg, store, _evidence_rows(ruta, local_id, src), dst, log=log)
        # F1.2.2: la fusión debe poder deshacer TAMBIÉN la evidencia copiada.
        # Se guarda la copia exacta de las filas de evidencia de `src` en el
        # journal (además de `src_person` de `merge_undoable`).
        src_evidence = [dict(r) for r in _evidence_rows(ruta, local_id, src)]
        moved_ev = _merge_evidence(ruta, local_id, src, dst)
        _merge_folders(ruta, local_id, src, dst)
        entry = {"ts": time.time(), "op": op, "src": src, "dst": dst,
                 "encodings_moved": merged.get("encodings_moved", 0),
                 "gallery_added": gallery_added,
                 "evidence_moved": moved_ev,
                 # pickled+base64 para que el journal siga siendo JSON y el
                 # rollback pueda re-inyectar la persona exacta.
                 "src_person": (base64.b64encode(pickle.dumps(
                     merged.get("src_person"))).decode("ascii")
                     if merged.get("src_person") is not None else None),
                 "src_evidence": src_evidence,
                 "bd": bd_status,
                 "snapshot": "face_enc_v2.bak"}
        if details:
            entry["details"] = details
        with open(os.path.join(out_dir, "journal.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        log(f"[consolidar] {src} FUSIONADA en {dst} "
            f"({merged.get('encodings_moved', 0)} encodings, "
            f"+{gallery_added} a galería desde evidencia, "
            f"{moved_ev} pases de evidencia)")
        return True
    except Exception as exc:  # noqa: BLE001 — una fusión fallida no rompe el barrido
        log(f"[consolidar] fallo fusionando {src}->{dst}: {exc}")
        return False


def _pair_sil_score(store: FaceStore, a: str, b: str) -> float | None:
    """Mejor similitud de silueta entre dos fichas (o None si no hay)."""
    try:
        sa = store.person_sils(a) or []
        sb = store.person_sils(b) or []
        if not sa or not sb:
            return None
        return ce._best_sil(sa, sb)
    except Exception:  # noqa: BLE001 — sin silueta no hay veto
        return None


def undo_merge_entry(ruta: str, local_id: str, store: FaceStore,
                     entry: dict, log=print) -> bool:
    """Deshace una fusión desde su entrada de journal (galería + evidencia).

    Restaura la persona fuente (`src_person`) en la galería y re-etiqueta/
    devuelve sus pases de evidencia (`src_evidence`). No borra los encodings
    que `_enrich_gallery_from_evidence` pudo copiar al destino: para eso está
    el snapshot completo `face_enc_v2.bak` del mismo directorio de backup.
    """
    try:
        src = str(entry.get("src") or "")
        if not src:
            return False
        person = entry.get("src_person")
        if isinstance(person, str) and person:
            person = pickle.loads(base64.b64decode(person))
        if person is not None:
            store.restore_person(src, person)
        rows = entry.get("src_evidence") or []
        if rows:
            _restore_evidence(ruta, local_id, src, rows)
        log(f"[consolidar] undo {src}: galería={person is not None} "
            f"evidencia={len(rows)}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[consolidar] fallo deshaciendo {entry.get('src')}: {exc}")
        return False


def _restore_evidence(ruta: str, local_id: str, src: str,
                      rows: list[dict]) -> int:
    """Reinserta filas de evidencia de `src` (dedup por `_entry_key`)."""
    path = _evidence_path(str(ruta), str(local_id))
    if not os.path.isfile(path):
        return 0
    try:
        from filelock import FileLock  # noqa: E402
    except Exception:  # noqa: BLE001
        FileLock = None  # type: ignore[assignment]
    try:
        ctx = (FileLock(path + ".lock", timeout=10) if FileLock
               else _null_context())
        with ctx:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            persons = data.get("persons") if isinstance(data, dict) else None
            if not isinstance(persons, dict):
                return 0
            target = persons.setdefault(src, [])
            try:
                from motor.core.identity_evidence import _entry_key  # noqa
                seen = {_entry_key(r) for r in target}
            except Exception:  # noqa: BLE001
                seen = set()
            added = 0
            for row in rows:
                try:
                    key = _entry_key(row)
                except Exception:  # noqa: BLE001
                    key = None
                if key is not None and key in seen:
                    continue
                target.append(row)
                if key is not None:
                    seen.add(key)
                added += 1
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
            return added
    except Exception:  # noqa: BLE001
        return 0


def sweep_groups(ruta: str, local_id: str, cfg: Config, store: FaceStore,
                 log=print, apply: bool = True) -> int:
    """Barrido de grupos de duplicados ya existentes en la galería (A2/spec 36).

    CUATRO fuentes de evidencia, todas reversibles por flag:

    1. `dup_groups` (coseno de centroides >= `identity_dup_group_cos`): copias
       que la consolidación por nacimiento no ve porque con 3+ copias el margen
       top1-top2 nunca se cumple.
    2. `continuity.continuity_links` sobre el ledger de pases
       (`stream_published/<local>.jsonl`): corte de pista = mismo cuerpo, misma
       cámara, <= 20 s, misma posición y coseno >= 0,18. Es el patrón medido en
       producción (3↔5: 9,9 s, 0,02 lados, IoU 0,64) y el que `dup_groups` NO
       ve (centroides 0,19-0,33 < 0,35). `RF_CONSOLIDATE_CONTINUITY`.
    3. "Segundo persistente" (apagado por defecto): >= 3 pases de `a` cuyo
       `second_person == b` con `second >= 0,17`. `RF_CONSOLIDATE_RUNNERUP`.
    4. EVIDENCIA COMBINADA (Tarea 3, `RF_COMBINED_EVIDENCE`): pares que la cara
       no separa (0,14-0,27) pero que suman >= `combined_min_signals` señales
       independientes (cara en banda débil, silueta, torso, runner-up) y NO están
       bloqueados. Enlace COMPLETO y destino `canonical_member`.

    La guarda de bloqueo pasa a `continuity.blocking_pairs`: solo bloquea pares
    en la MISMA cámara, <= ventana y en posiciones DISTINTAS (dos cuerpos a la
    vez). Un corte de pista nunca se bloquea. El destino es `canonical_member`.
    Para `merge_combined` el bloqueo NO se levanta por continuidad: un par que
    co-ocurre NUNCA se fusiona (la evidencia combinada es más débil que la
    contradicción física).
    Devuelve el nº de fusiones (o propuestas si `apply=False`).
    """
    from motor.core import continuity  # noqa: E402
    from motor.core.matching import canonical_member  # noqa: E402

    do_groups = bool(getattr(cfg, "consolidation_groups", True))
    do_cont = bool(getattr(cfg, "consolidate_continuity", True))
    do_runner = bool(getattr(cfg, "consolidate_runnerup", False))
    do_combined = bool(getattr(cfg, "combined_evidence", True))
    # F1.2.2/F3.2.2: `RF_COMBINED_MODE=off` desactiva la fusión combinada;
    # `deferred` (default) la mantiene SOLO en el barrido periódico (ya es
    # diferida), nunca en el camino caliente.
    if str(getattr(cfg, "combined_mode", "deferred") or "deferred").lower() == "off":
        do_combined = False
    do_singleton = bool(getattr(cfg, "merge_singleton_same_cam", False))
    if not (do_groups or do_cont or do_runner or do_combined or do_singleton):
        return 0

    estados = _person_estados(ruta)
    # Identidades válidas para fusionar: galería ∪ evidencia (spec 41), SIN
    # fantasmas (códigos sin galería, sin fila viva en BD y solo evidencia ya
    # movida). Esos códigos realimentaban el bucle de "FUSIONADA (0 encodings)".
    known_codes = {
        c for c in _identity_codes(store, ruta, local_id)
        if _is_real_identity(store, ruta, local_id, c, estados)
    }

    rows: list[dict] = []
    # V4.4 U04.05: si los singletons están activos también hace falta el
    # historial de pases para verificar coocurrencias/contradicciones; una
    # combinación de flags no puede impedir cargar ese historial.
    if do_cont or do_runner or do_combined or do_singleton:
        try:
            rows = _read_passes(ruta, local_id)
        except Exception:  # noqa: BLE001 — sin ledger no hay continuidad
            rows = []
    try:
        blocked = continuity.blocking_pairs(rows, cfg) if rows else set()
    except Exception:  # noqa: BLE001
        blocked = set()
    try:
        hard_blocked = continuity.hard_blocking_pairs(rows, cfg) if rows else set()
    except Exception:  # noqa: BLE001
        hard_blocked = set()
    # Bloqueo que NINGUNA fuente levanta (coocurrencia demostrable). La
    # evidencia combinada exige además cero bloqueo blando.
    never_blocked = blocked | hard_blocked

    # (miembros, operación). Si un grupo llega por varias vías se fusiona una
    # sola vez, conservando la etiqueta más específica para el journal.
    jobs: list[tuple[list[str], str]] = []
    combined_details: dict[frozenset, dict] = {}
    cont_pairs: set[frozenset] = set()
    if do_groups:
        try:
            for group in _dup_groups_all(
                    store, cfg, ruta, local_id,
                    cos=float(getattr(cfg, "identity_dup_group_cos", 0.50))):
                jobs.append((list(group), "merge_group"))
        except Exception as exc:  # noqa: BLE001
            log(f"[consolidar] grupos no evaluados: {exc}")
    if do_cont and rows:
        try:
            links = continuity.continuity_links(
                rows, cfg, score_fn=_gallery_scorer(store, cfg, ruta, local_id))
            cont_pairs = {frozenset((l["a"], l["b"])) for l in links}
            for group in _groups_from_pairs(cont_pairs, store, ruta, local_id):
                jobs.append((group, "merge_continuity"))
        except Exception as exc:  # noqa: BLE001
            log(f"[consolidar] continuidad no evaluada: {exc}")
    if do_runner and rows:
        try:
            for group in _groups_from_pairs(_runnerup_pairs(rows, cfg), store,
                                            ruta, local_id):
                jobs.append((group, "merge_runnerup"))
        except Exception as exc:  # noqa: BLE001
            log(f"[consolidar] runner-up no evaluado: {exc}")
    if do_combined and len(known_codes) >= 2:
        try:
            min_signals = max(2, int(getattr(cfg, "combined_min_signals", 2)))
            runner_pairs = (_runnerup_pairs(rows, cfg)
                            if bool(getattr(cfg, "consolidate_runnerup", False))
                            else set())
            codes = sorted(known_codes)
            cents = {c: _face_centroid(store, cfg, ruta, local_id, c)
                     for c in codes}
            deferred = (str(getattr(cfg, "combined_mode", "deferred")
                            or "deferred").lower() != "auto")
            queue = None
            if deferred:
                from motor.core.merge_queue import MergeQueue
                queue = MergeQueue(
                    cfg, path=os.path.join(ruta, "motor", "merge_candidates",
                                           f"{local_id}.json"))
                queue.prune()
            cands: dict[frozenset, dict] = {}
            for i, a in enumerate(codes):
                for b in codes[i + 1:]:
                    pair = frozenset((a, b))
                    if pair in never_blocked:
                        continue
                    signals = _combined_pair_signals(
                        store, cfg, ruta, local_id, a, b, runner_pairs, cents)
                    # F1.2.2: guardas de la fusión diferida.
                    face = float(signals.get(ce.FACE, 0.0))
                    if face < float(getattr(cfg, "combined_face_min", 0.30)):
                        continue
                    if ce.SIL in signals and not bool(getattr(
                            cfg, "combined_use_sil", False)):
                        signals = {k: v for k, v in signals.items() if k != ce.SIL}
                    independent = [k for k in signals
                                   if k in (ce.TORSO, ce.RUNNERUP)]
                    if not independent:
                        continue
                    if len(signals) < min_signals:
                        continue
                    try:
                        from motor.core.merge_queue import incompatibility
                        if incompatibility(store, a, b, cfg):
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                    if queue is not None:
                        sil = _pair_sil_score(store, a, b)
                        merge_now = queue.see(
                            a, b, signals=signals, face=face, sil_score=sil)
                        if not merge_now:
                            continue
                    cands[pair] = signals
            for group in _complete_link_groups(cands):
                jobs.append((list(group), "merge_combined"))
                for i, a in enumerate(group):
                    for b in group[i + 1:]:
                        sig = cands.get(frozenset((a, b)))
                        if sig:
                            combined_details.setdefault(
                                frozenset((a, b)), {"signals": sig})
        except Exception as exc:  # noqa: BLE001
            log(f"[consolidar] evidencia combinada no evaluada: {exc}")

    if bool(getattr(cfg, "merge_singleton_same_cam", False)):
        try:
            for group in _singleton_same_camera_pairs(
                    store, cfg, ruta, local_id, known_codes, never_blocked,
                    rows):
                jobs.append((list(group), "merge_singleton"))
        except Exception as exc:  # noqa: BLE001
            log(f"[consolidar] singletons no evaluados: {exc}")

    # Spec 41: la continuidad levanta bloqueos BLANDOS, nunca el duro de
    # "dos caras en el mismo fotograma".
    blocked = (blocked - hard_blocked) - cont_pairs
    blocked |= hard_blocked

    # Prioridad: continuidad/runner-up por delante del grupo genérico; la
    # evidencia combinada (más débil) va después de las fuentes biométricas.
    priority = {"merge_continuity": 0, "merge_runnerup": 1,
                "merge_combined": 2, "merge_group": 3,
                "merge_singleton": 4}
    jobs.sort(key=lambda j: priority.get(j[1], 9))
    absorbed: set[str] = set()
    seen: set[frozenset] = set()
    ops = 0
    for group, op in jobs:
        members = _solo_vivas([c for c in group if c in known_codes],
                              estados, absorbed)
        if len(members) < 2:
            continue
        key = frozenset(members)
        if key in seen:
            continue
        seen.add(key)
        canon = canonical_member(store, members)
        if canon is None:
            continue
        for other in members:
            if other == canon:
                continue
            if other in absorbed:
                continue
            pair = frozenset((canon, other))
            # La evidencia combinada NO levanta bloqueos: si el par co-ocurre
            # (blando o duro) no se fusiona jamás.
            pair_blocked = pair in (
                never_blocked if op in ("merge_combined", "merge_singleton")
                else blocked)
            if pair_blocked:
                log(f"[consolidar] {op}: {other} co-ocurre con {canon} "
                    f"(personas distintas), no se fusiona")
                continue
            if not _merge_face_quality_ok(ruta, local_id, other, canon, cfg,
                                          store=store):
                log(f"[consolidar] {op}: {other} -> {canon} solo tiene caras "
                    f"pequeñas (<{getattr(cfg, 'consolidate_min_face_side', 40)} px); "
                    "no se fusiona")
                continue
            if not apply:
                log(f"[consolidar] {op}: se fusionaría {other} -> {canon}")
                ops += 1
                continue
            details = combined_details.get(pair) if op == "merge_combined" else None
            if _merge_pair(ruta, local_id, store, other, canon, log=log,
                           op=op, details=details, estados=estados, cfg=cfg):
                ops += 1
                absorbed.add(other)
                if estados:
                    estados[other] = "fusionada"
    return ops


def pending_count(ruta: str, local_id: str) -> int:
    """Nº de identidades provisionales esperando consolidación."""
    try:
        return len(_read_queue(ruta, local_id))
    except Exception:  # noqa: BLE001 — el estado nunca debe romper el health
        return 0


def run_once(ruta: str, local_id: str, cfg: Config, store: FaceStore,
             log=print, confirm_after_s: float | None = None) -> int:
    """Procesa la cola de pendientes: fusiona o confirma/descarta candidatos.

    Devuelve el nº de operaciones (merges + confirmaciones). No bloquea: si
    una entrada no está lista aún, se deja para la siguiente pasada.

    Spec 36:
      - La guarda de bloqueo ya no es "misma cámara a la vez" sin más, sino
        `continuity.blocking_pairs` (posiciones DISTINTAS); un corte de pista
        nunca se bloquea.
      - Una provisional con `poses < pending_min_poses` NO se confirma como
        nueva antes de `pending_tentative_s` (30 min): antes, 4 intentos a 60 s
        la daban por definitiva con poses=1 y el corte de pista ya no se podía
        fusionar. Se mantienen los plazos duros (`pending_hard_deadline_s`,
        `confirm_after_s`) pero respetando ese mínimo.
      - Un intento solo cuenta si la galería (`last_gallery_n`) o la evidencia
        (`last_evidence_n`, filas del ledger) cambiaron desde el último: así una
        cola quieta no "quema" intentos ni confirma por agotamiento.
    """
    entries = _read_queue(ruta, local_id)
    if not entries:
        return 0
    now = time.time()
    estados = _person_estados(ruta)
    # Tarea 3: un código fantasma (solo evidencia ya movida / sin galería y sin
    # fila viva en BD) no es una identidad. Se descarta de la cola para cortar el
    # bucle de "FUSIONADA (0 encodings)" que re-proponía el mismo código cada
    # barrido. Una ficha real SIN galería pero CON evidencia y fila viva en BD
    # (o con la BD no disponible) se conserva.
    real_entries = []
    for e in entries:
        cod = str(e.get("cod") or "")
        if cod and _is_real_identity(store, ruta, local_id, cod, estados):
            real_entries.append(e)
        else:
            log(f"[consolidar] descartada de la cola: {cod} no es una "
                f"identidad real (sin galería, sin fila viva)")
    entries = real_entries
    if not entries:
        _write_queue(ruta, local_id, [])
        return 0
    pending_cods = {e["cod"] for e in entries}
    from motor.core import continuity  # noqa: E402
    try:
        rows = _read_passes(ruta, local_id)
    except Exception:  # noqa: BLE001
        rows = []
    try:
        blocked = continuity.blocking_pairs(rows, cfg)
    except Exception:  # noqa: BLE001
        blocked = set()
    # Una continuidad levanta SOLO bloqueos blandos (spec 41). El bloqueo duro
    # (dos caras distintas en el MISMO fotograma) es una contradicción física y
    # ninguna similitud posterior lo anula.
    if rows:
        try:
            hard = continuity.hard_blocking_pairs(rows, cfg)
            blocked = (blocked - hard) - {frozenset((l["a"], l["b"]))
                        for l in continuity.continuity_links(
                            rows, cfg, score_fn=_gallery_scorer(store, cfg, ruta, local_id))}
            blocked |= hard
        except Exception:  # noqa: BLE001
            pass
    gallery_n = _gallery_count(store)
    # Firma de contenido (no solo nº de filas): al tocar el tope de retención
    # el total no cambia y la ficha no se reevaluaba (spec 41).
    evidence_n = f"{len(rows)}+{_evidence_signature(ruta, local_id)}"
    done = 0
    absorbed: set[str] = set()
    for e in entries:
        cod = e["cod"]
        # Una identidad ya absorbida (en esta pasada o antes, según BD) no debe
        # volver a fusionarse: es la fuente del ciclo A->B->A que deja dos
        # fichas marcadas como `fusionada` la una en la otra.
        if cod in absorbed or (estados and estados.get(cod) == "fusionada"):
            continue
        age = now - float(e.get("ts", now))
        attempts = int(e.get("attempts", 0))
        poses = _distinct_poses(store, cod, ruta, local_id)
        try:
            last_gallery = int(e.get("last_gallery_n", -1))
        except (TypeError, ValueError):
            last_gallery = -1
        last_evidence = str(e.get("last_evidence_n", ""))
        changed = (last_gallery != gallery_n or last_evidence != evidence_n)
        ready = (poses >= cfg.pending_min_poses
                 or age >= cfg.pending_max_wait_s
                 or (attempts >= cfg.pending_max_attempts and changed)
                 or age >= cfg.pending_hard_deadline_s)
        if not ready:
            continue
        others = [p for p in _identity_codes(store, ruta, local_id)
                  if p != cod]
        if not others:
            # Sin nadie con quien comparar no se consume un intento ni se
            # confirma: una provisional aislada debe esperar a que exista
            # galería/evidencia. Antes, 4 ejecuciones la "confirmaban" sin
            # haberla comparado con nadie.
            continue
        # intento de fusión (solo contra personas NO pendientes; si no queda
        # otra, se compara también con las pendientes: dos copias recién
        # nacidas del mismo individuo DEBEN poder fusionarse).
        other_pending = {c for c in pending_cods if c != cod}
        cand = choose_merge_candidate(store, cfg, cod, exclude=other_pending,
                                      blocked=blocked, ruta=ruta,
                                      local_id=local_id)
        cand_pending = False
        if cand is None and other_pending:
            cand = choose_merge_candidate(store, cfg, cod, exclude=set(),
                                          blocked=blocked, ruta=ruta,
                                          local_id=local_id)
            cand_pending = cand is not None
        if cand is None:
            # El intento solo se cuenta si hay evidencia nueva (spec 36): una
            # cola quieta no agota `pending_max_attempts` artificialmente.
            if changed:
                e["attempts"] = attempts + 1
                e["last_gallery_n"] = gallery_n
                e["last_evidence_n"] = evidence_n
            # Confirmación por TIEMPO: una provisional sin pareja segura no debe
            # quedar pendiente para siempre (identidad autónoma = nada colgando).
            por_tiempo = (confirm_after_s is not None
                          and age >= float(confirm_after_s))
            por_intentos = (changed and (attempts + 1) > cfg.pending_max_attempts)
            por_plazo = age >= cfg.pending_hard_deadline_s
            # Spec 41: el plazo duro NO fabrica certeza. Una ficha de una sola
            # observación no se confirma porque pase el reloj (así llegaban a
            # `confirmada` duplicados de una foto, antes de poder fusionarse).
            # Se exige poses suficientes o pases independientes.
            tentative_ok = (poses >= cfg.pending_min_poses
                            or _evidence_passes(ruta, local_id, cod)
                            >= int(getattr(cfg, "pending_confirm_min_obs", 2)))
            if (por_intentos or por_plazo or por_tiempo) and tentative_ok:
                e["confirmed"] = True
                log(f"[consolidar] {cod} confirmada como persona NUEVA definitiva "
                    f"(intentos={int(e.get('attempts', 0))}, poses={poses}"
                    f"{', por tiempo' if por_tiempo else ''})")
                done += 1
            elif por_plazo and not e.get("escalated"):
                # Plazo duro sin evidencia suficiente: se marca para revisión
                # y SIGUE en la cola (spec 41). Antes se confirmaba "por
                # tiempo" con una sola observación y salía de la consolidación,
                # justo cuando las fichas de una foto se duplicaban.
                e["escalated"] = True
                log(f"[consolidar] {cod} sin evidencia suficiente tras el "
                    f"plazo duro; queda TENTATIVA para revisión "
                    f"(poses={poses}, pases={_evidence_passes(ruta, local_id, cod)})")
            continue
        # --- fusión (con snapshot del store para reversibilidad) ---
        dst = cand
        if cand_pending:
            # Pendiente↔pendiente: el destino es el canónico (más encodings,
            # luego más antiguo). Si `cod` es el canónico, se absorbe la otra
            # copia y `cod` sigue en la cola; si no, `cod` desaparece.
            from motor.core.matching import canonical_member  # noqa: E402
            canon = canonical_member(store, [cod, cand]) or cand
            if canon != cod:
                dst = canon
        # Nunca fusionar HACIA una identidad ya absorbida en esta pasada.
        if dst == cod or dst in absorbed or (estados and estados.get(dst) == "fusionada"):
            continue
        # Una única vía de fusión (Tarea 3): `_merge_pair` mueve galería,
        # EVIDENCIA, carpetas y BD, con snapshot + journal. Antes esta rama NO
        # movía la evidencia: el código seguía en el ledger, volvía a entrar en
        # `_identity_codes` y la cola lo re-proponía cada barrido (bucle wDFw).
        if _merge_pair(ruta, local_id, store, cod, dst, log=log,
                       op="merge_nacido", estados=estados, cfg=cfg):
            absorbed.add(cod)
            if estados:
                estados[cod] = "fusionada"
            done += 1
        else:
            # La fusión se RETUVO o falló. Antes no se contabilizaba el intento
            # (el contador solo subía cuando NO había candidato), así que estas
            # fichas quedaban en la cola para siempre: en producción 12 con
            # 196-2.918 intentos. Tras `pending_merge_review_attempts` sin poder
            # fusionar, se saca de la cola y queda para revisión humana (la
            # retención ya está en merges_retenidas.jsonl).
            e["attempts"] = attempts + 1
            e["last_gallery_n"] = gallery_n
            e["last_evidence_n"] = evidence_n
            tope = int(getattr(cfg, "pending_merge_review_attempts", 30) or 30)
            if int(e["attempts"]) >= tope and not e.get("merge_review"):
                e["merge_review"] = True
                log(f"[consolidar] {cod}->{dst}: fusión retenida "
                    f"{int(e['attempts'])} veces; queda TENTATIVA para "
                    f"revisión (no se reintenta)")
    # guardar cola (entradas listas ya procesadas se eliminan en la escritura)
    remaining = []
    known = {c for c in _identity_codes(store, ruta, local_id)
             if _is_real_identity(store, ruta, local_id, c, estados)}
    for e in entries:
        cod = e["cod"]
        # Una ficha solo desaparece de la cola si NO existe en la galería ni en
        # la evidencia (fue fusionada o borrada), o si ya se confirmó. Spec 41:
        # antes `store.person(cod) is None` expulsaba fichas con foto y
        # evidencia pero sin `face_enc_v2`, que es justo el caso a consolidar.
        exists = cod in known
        attempts = int(e.get("attempts", 0))
        poses = _distinct_poses(store, cod, ruta, local_id)
        tentative_ok = (poses >= cfg.pending_min_poses
                        or _evidence_passes(ruta, local_id, cod)
                        >= int(getattr(cfg, "pending_confirm_min_obs", 2)))
        if (not exists or e.get("confirmed")
                or e.get("merge_review")
                or (attempts > cfg.pending_max_attempts and tentative_ok)):
            continue
        remaining.append(e)
    _write_queue(ruta, local_id, remaining)
    return done


def _merge_folders(ruta: str, local_id: str, src_cod: str, dst_cod: str) -> None:
    """Mueve fotos de display y retratos de src a dst."""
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
    portraits_src = os.path.join(ruta, "motor/portraits", str(local_id), src_cod)
    portraits_dst = os.path.join(ruta, "motor/portraits", str(local_id), dst_cod)
    if os.path.isdir(portraits_src):
        os.makedirs(portraits_dst, exist_ok=True)
        for f in os.listdir(portraits_src):
            try:
                shutil.move(os.path.join(portraits_src, f), os.path.join(portraits_dst, f))
            except OSError:
                pass
        try:
            os.rmdir(portraits_src)
        except OSError:
            pass


def _mysql(ruta: str, sql: str) -> list[str]:
    from motor.core.photos import _mysql as _m  # noqa: E402
    return _m(ruta, sql)


def _merge_evidence(ruta: str, local_id: str, src: str, dst: str,
                    cap: int = 80) -> int:
    """Re-etiqueta en el ledger de evidencia las filas de `src` como `dst`.

    Spec 41: la fusión del store movía la galería pero dejaba la evidencia
    apuntando a un código que ya no existe; esa evidencia se volvía invisible
    para la siguiente consolidación. Aquí se traslada, sin borrar pases.
    """
    path = _evidence_path(str(ruta), str(local_id))
    if not os.path.isfile(path):
        return 0
    try:
        from filelock import FileLock  # noqa: E402
    except Exception:  # noqa: BLE001
        FileLock = None  # type: ignore[assignment]
    try:
        ctx = (FileLock(path + ".lock", timeout=10) if FileLock
               else _null_context())
        with ctx:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            persons = data.get("persons") if isinstance(data, dict) else None
            if not isinstance(persons, dict):
                return 0
            rows = persons.pop(src, None) or []
            if not rows:
                return 0
            target = persons.setdefault(dst, [])
            try:
                from motor.core.identity_evidence import _entry_key  # noqa
                seen = {_entry_key(r) for r in target}
            except Exception:  # noqa: BLE001
                seen = set()
            moved = 0
            for row in rows:
                key = None
                try:
                    key = _entry_key(row)
                except Exception:  # noqa: BLE001
                    pass
                if key is not None and key in seen:
                    continue
                target.append(row)
                if key is not None:
                    seen.add(key)
                moved += 1
            try:
                from motor.core.identity_evidence import _apply_cap  # noqa
                persons[dst] = _apply_cap(target, max(0, int(cap)))
            except Exception:  # noqa: BLE001
                persons[dst] = target[-max(1, int(cap)):] if cap else target
            data["persons"] = persons
            tmp = f"{path}.{os.getpid()}.merge.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
            _EVIDENCE_CACHE.clear()
            return moved
    except Exception as exc:  # noqa: BLE001
        print(f"[consolidar] aviso evidencia al fusionar {src}->{dst}: {exc}",
              flush=True)
        return 0


class _null_context:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _merge_bd(ruta: str, src_cod: str, dst_cod: str) -> str:
    """Fusiona la fila de BD de `src` en `dst` con la semántica de identidad.

    Spec 41: la versión anterior hacía `DELETE FROM personas` del origen. Eso
    rompía la regla del proyecto (nada se borra) y dejaba las estancias con un
    `persona_id` reciclado. Ahora se usa `IdentityDB.fusionar`: el origen queda
    `estado='fusionada'` con `fusionada_en=dst`, y se mueven avistamientos,
    estancias y restricciones dejando historial.

    Casos:
      - ambas filas existen -> `fusionar(src_id, dst_id)`;
      - solo existe origen -> se renombra `cod_interno` a `dst` (no se borra);
      - solo existe destino / ninguna -> nada que hacer (`"sin_filas"`).

    Devuelve `"ok"` (BD fusionada), `"renombrada"`, `"sin_filas"` (no hay nada
    que mover) o `"error"` (no se pudo consultar/escribir: se sigue con la
    galería y queda anotado en el journal para reconciliar).
    """
    from motor.core.identity_db import IdentityDB, mysql_runner
    try:
        pid = {}
        for cod in (src_cod, dst_cod):
            rows = _mysql(ruta, "SELECT id FROM personas WHERE cod_interno='"
                          + str(cod).replace("'", "") + "' LIMIT 1")
            pid[cod] = int(rows[0]) if rows else None
        src_id, dst_id = pid[src_cod], pid[dst_cod]
        if src_id is None:
            return "sin_filas"
        db = IdentityDB(mysql_runner(ruta))
        if dst_id is None:
            return "renombrada" if db.renombrar_cod(src_id, dst_cod) else "error"
        db.fusionar(src_id, dst_id, fuente="consolidacion")
        return "ok"
    except Exception as e:  # noqa: BLE001 — se registra y se sigue
        print(f"[consolidar] aviso BD al fusionar {src_cod}->{dst_cod}: {e}",
              flush=True)
        return "error"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("local_id")
    ap.add_argument("--ruta", default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    ap.add_argument("--confirm-after-s", type=float, default=None,
                    help="confirma como nueva una provisional sin pareja tras N s")
    ap.add_argument("--requeue-active", action="store_true",
                    help="re-encola las identidades activas (incluidas las "
                         "confirmadas) antes de ejecutar la consolidación")
    args = ap.parse_args()
    cfg = Config.from_env(args.ruta)
    if args.requeue_active:
        cods = requeue_active(args.ruta, args.local_id)
        print(f"[consolidar] {len(cods)} identidad(es) activa(s) re-encolada(s)")
    store = FaceStore(os.path.join(args.ruta, "motor/bbdd_reconocimiento",
                                   args.local_id, "face_enc_v2"),
                      max_per_person=cfg.max_encodings_per_person)
    n = run_once(args.ruta, args.local_id, cfg, store,
                 confirm_after_s=args.confirm_after_s)
    print(f"[consolidar] {n} operacion(es)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
