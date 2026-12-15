"""Ledger de evidencia de pases por identidad (spec 36, 2026-12-07).

Por qué existe
--------------
La consolidación `motor/consolidar_nacidos.py` solo miraba la galería
(`face_enc_v2`) y el ledger de publicación. Para recuperar un **corte de
pista** hace falta la posición de cada pase (bbox), su segundo candidato y el
embedding del pase: con eso se puede enlazar "misma persona, misma cámara, 10 s
después, misma posición". El ledger de publicación (`stream_published/*.jsonl`)
guarda score/segundo/bbox, pero no el embedding; este almacén lo añade.

Diseño (runtime, nunca en git)
------------------------------
- Fichero `motor/identity_evidence/<local>.json` (gitignored). Se escribe con
  tmp + `os.replace` bajo `FileLock`, de modo que un lector o un segundo proceso
  nunca ve un JSON a medias.
- El embedding se guarda como float16 → base64 (~4x más compacto que JSON de
  floats) y se devuelve L2-normalizado en float32. La precisión float16 es
  suficiente para una similitud coseno de enlace (el error medido es < 1e-3).
- Cap por persona (`cap=80`): se conservan los últimos pases, PERO el pase de
  nacimiento (`kind="birth"`) no se descarta nunca. Es el ancla de la ficha.
- Escrituras periódicas "perezosas" (cada `_FLUSH_EVERY_S`): el camino caliente
  no puede reescribir un JSON de miles de entradas por cada cara. `flush()`
  fuerza el volcado en el parado ordenado del worker.

Contrato de errores
-------------------
NINGUNA excepción sale hacia el worker: cualquier fallo (disco, JSON corrupto,
embedding raro) se registra y se degrada. Instrumentar no puede tumbar el
stream (misma regla que el resto de capas best-effort del proyecto).
"""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import threading
import time
from typing import Any

import numpy as np

try:
    from filelock import FileLock
except Exception:  # pragma: no cover — sin filelock se degrada a solo hilos
    FileLock = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

SCHEMA = 1
DEFAULT_CAP = 80
# El camino caliente solo vuelca cada N segundos; `flush()` fuerza. Un reinicio
# duro pierde como máximo esta ventana de pases (aceptable para instrumentar).
# 60 s mantiene el coste de disco (~1 MB/min con 8-9 identidades) fuera del
# presupuesto de latencia del stream; el parado ordenado hace flush final.
_FLUSH_EVERY_S = 60.0


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# codificación compacta del embedding
# ---------------------------------------------------------------------------

def encode_emb(embedding: Any) -> str:
    """float32 L2-normalizado -> base64(float16). Cadena vacía si no hay vector.

    Se normaliza ANTES de bajar a float16 para que la lectura no dependa de la
    norma que traía el pase (los embeddings llegan ya normalizados, pero una
    capa externa podría no hacerlo). El redondeo float16 es despreciable para
    decidir un enlace con umbrales de 0,18 (medido: |Δcos| < 1e-3).
    """
    if embedding is None:
        return ""
    try:
        arr = np.asarray(embedding, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return ""
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return ""
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        return ""
    arr = arr / norm
    raw = arr.astype(np.float16).tobytes()
    return base64.b64encode(raw).decode("ascii")


def decode_emb(text: str | None, dim: int | None = None) -> np.ndarray:
    """base64(float16) -> np.ndarray float32 L2-normalizado.

    Devuelve un vector vacío (o de `dim` ceros si se pide una dimensión) si el
    dato falta o está corrupto. Nunca lanza.
    """
    if not text:
        return np.zeros(int(dim or 0), dtype=np.float32)
    try:
        raw = base64.b64decode(str(text), validate=False)
        arr = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
    except Exception:  # noqa: BLE001 — dato corrupto => sin embedding
        return np.zeros(int(dim or 0), dtype=np.float32)
    if dim is not None and arr.size != int(dim):
        return np.zeros(int(dim), dtype=np.float32)
    norm = float(np.linalg.norm(arr)) if arr.size else 0.0
    if norm <= 1e-12:
        return np.zeros(int(dim or arr.size), dtype=np.float32)
    return (arr / norm).astype(np.float32)


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

class EvidenceStore:
    """Ledger append-only de pases por identidad, thread-safe y multi-proceso.

    Uso típico (worker del stream):

        ev = EvidenceStore(ruta_proyecto, local_id=1, cap=80)
        ev.add(person, ts=..., camera_id=..., bbox=..., embedding=emb, ...)
        ev.flush()          # en el parado ordenado

    `ruta` es la RAÍZ del proyecto (igual que `run_once(ruta, ...)`); el fichero
    se deriva como `motor/identity_evidence/<local>.json`. Si `ruta` ya apunta a
    un `.json`, se usa tal cual (facilita tests y herramientas).
    """

    def __init__(self, ruta: str, local_id: int, cap: int = DEFAULT_CAP):
        self.local_id = int(local_id)
        self.cap = max(0, int(cap))
        self._lock = threading.RLock()
        self._dirty = False
        self._last_flush = 0.0
        self._data: dict[str, list[dict]] = {}
        # Altas desde el último volcado. `_write` solo mezcla ESTO con el disco
        # (y luego recarga el disco en `_data`): así un proceso con memoria vieja
        # (p. ej. rf-stream tras una unión manual) no resucita personas/pases que
        # otra herramienta movió o eliminó del ledger.
        self._pending: dict[str, list[dict]] = {}
        try:
            self.path = self._resolve_path(ruta)
        except Exception:  # noqa: BLE001
            self.path = os.path.join(
                str(ruta or "."), "motor", "identity_evidence",
                f"{self.local_id}.json")
        self._load()

    # -- rutas / I/O -----------------------------------------------------

    def _resolve_path(self, ruta: str) -> str:
        ruta = str(ruta or ".")
        if ruta.endswith(".json"):
            return ruta
        return os.path.join(ruta, "motor", "identity_evidence",
                            f"{self.local_id}.json")

    def _file_lock(self):
        if FileLock is None:
            return _NullLock()
        try:
            return FileLock(self.path + ".lock", timeout=10)
        except Exception:  # noqa: BLE001
            return _NullLock()

    def _load(self) -> None:
        """Carga el fichero si existe; un JSON corrupto se ignora (no rompe)."""
        try:
            if not os.path.isfile(self.path):
                return
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict) or int(data.get("schema", 0)) != SCHEMA:
                return
            persons = data.get("persons")
            if not isinstance(persons, dict):
                return
            clean: dict[str, list[dict]] = {}
            for person, entries in persons.items():
                if isinstance(entries, list):
                    clean[str(person)] = [e for e in entries if isinstance(e, dict)]
            self._data = clean
        except Exception as exc:  # noqa: BLE001 — ledger ilegible => empezar vacío
            logger.warning("[evidencia] no se pudo leer %s: %s", self.path, exc)
            self._data = {}

    def _write(self) -> None:
        """Volcado atómico (tmp + os.replace) bajo FileLock.

        Se mezclan SOLO las altas pendientes (`_pending`) con lo que haya en
        disco (dedup por `(ts, event_id, camera_id, kind)`), y después `_data`
        se recarga desde el disco. Así dos procesos que abren el mismo ledger
        no se pisan (cada uno aporta sus pases), pero la memoria vieja de un
        proceso largo (rf-stream) NO reinyecta personas/pases que otra
        herramienta movió o eliminó del fichero (unión manual, deshacer).
        """
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with self._file_lock():
            disk = _read_file(self.path)
            pend = self._pending or {}
            if pend:
                for person, entries in pend.items():
                    cur = disk.setdefault(person, [])
                    seen = {_entry_key(e) for e in cur}
                    for entry in entries:
                        key = _entry_key(entry)
                        if key not in seen:
                            cur.append(entry)
                            seen.add(key)
                    disk[person] = _apply_cap(cur, self.cap)
            self._data = {k: v for k, v in disk.items() if v}
            self._pending = {}
            if pend or not os.path.exists(self.path):
                payload = {"schema": SCHEMA, "local_id": self.local_id,
                           "persons": self._data}
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, self.path)
        self._dirty = False
        self._last_flush = time.monotonic()

    def _maybe_flush(self) -> None:
        now = time.monotonic()
        if self._dirty and (now - self._last_flush) >= _FLUSH_EVERY_S:
            self._write()

    # -- API -------------------------------------------------------------

    def add(self, person: str, *, ts: float, camera_id: str, event_id: str = "",
            bbox: Any = None, side: float = 0.0, pose: str | None = None,
            yaw: float = 0.0, pitch: float = 0.0, score: float = 0.0,
            second: float = 0.0, second_person: str | None = None,
            embedding: Any = None, kind: str = "pass",
            torso: Any = None, sil: Any = None) -> bool:
        """Añade un pase. Devuelve True si se guardó (False si se degradó)."""
        person = str(person or "").strip()
        if not person:
            return False
        try:
            entry = {
                "ts": _finite(ts, time.time()),
                "camera_id": str(camera_id or ""),
                "event_id": str(event_id or ""),
                "bbox": _bbox_list(bbox),
                "side": _finite(side, 0.0),
                "pose": (str(pose) if pose is not None else None),
                "yaw": _finite(yaw, 0.0),
                "pitch": _finite(pitch, 0.0),
                "score": _finite(score, 0.0),
                "second": _finite(second, 0.0),
                "second_person": (str(second_person)
                                  if second_person else None),
                "emb": encode_emb(embedding),
                "kind": ("birth" if str(kind) == "birth" else "pass"),
            }
            # F2.2.5: torso y silueta también al ledger (no solo a la galería),
            # para que la evidencia combinada sobreviva a reinicios.
            if torso is not None:
                text = encode_emb(torso)
                if text:
                    entry["torso"] = text
            if sil is not None:
                text = encode_emb(sil)
                if text:
                    entry["sil"] = text
            with self._lock:
                entries = self._data.setdefault(person, [])
                entries.append(entry)
                self._data[person] = _apply_cap(entries, self.cap)
                self._pending.setdefault(person, []).append(entry)
                self._dirty = True
                self._maybe_flush()
            return True
        except Exception as exc:  # noqa: BLE001 — instrumentar nunca rompe
            logger.warning("[evidencia] add(%s) degradado: %s", person, exc)
            return False

    def entries(self, person: str) -> list[dict]:
        """Pases de una persona (copias) con `embedding` float32 normalizado."""
        try:
            with self._lock:
                rows = list(self._data.get(str(person), []))
            return [_decode_entry(r) for r in rows]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[evidencia] entries(%s) degradado: %s", person, exc)
            return []

    def persons(self) -> dict[str, list[dict]]:
        """Todos los pases, por persona (copias decodificadas)."""
        try:
            with self._lock:
                keys = list(self._data.keys())
            return {k: self.entries(k) for k in keys}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[evidencia] persons() degradado: %s", exc)
            return {}

    def flush(self) -> None:
        """Fuerza el volcado atómico del estado actual."""
        try:
            with self._lock:
                self._write()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[evidencia] flush degradado: %s", exc)

    def stats(self) -> dict:
        try:
            with self._lock:
                persons = len(self._data)
                passes = sum(len(v) for v in self._data.values())
            size = os.path.getsize(self.path) if os.path.isfile(self.path) else 0
            return {"persons": persons, "passes": int(passes),
                    "cap": int(self.cap), "file": self.path, "bytes": int(size)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[evidencia] stats degradado: %s", exc)
            return {"persons": 0, "passes": 0, "cap": int(self.cap),
                    "file": getattr(self, "path", ""), "bytes": 0}


# ---------------------------------------------------------------------------
# helpers puros
# ---------------------------------------------------------------------------

def _finite(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return out if math.isfinite(out) else float(default)


def _bbox_list(bbox: Any) -> list[float]:
    if bbox is None:
        return []
    try:
        vals = list(bbox)
    except TypeError:
        return []
    if len(vals) < 4:
        return []
    out = []
    for v in vals[:4]:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return []
        if not math.isfinite(f):
            return []
        out.append(f)
    return out


def _apply_cap(entries: list[dict], cap: int) -> list[dict]:
    """Últimos `cap` pases conservando SIEMPRE los de nacimiento.

    El total puede ser `cap + nº_nacimientos` (normalmente 80 + 1). Es deliberado:
    un corte de pista posterior no debe borrar el ancla de la ficha.
    """
    if cap <= 0:
        births = [e for e in entries if e.get("kind") == "birth"]
        return births[-1:] if births else []
    births = [e for e in entries if e.get("kind") == "birth"]
    rest = [e for e in entries if e.get("kind") != "birth"]
    kept = list(rest[-cap:])
    if births:
        kept = births + kept
    kept.sort(key=lambda e: _finite(e.get("ts"), 0.0))
    return kept


def _entry_key(entry: dict) -> tuple:
    """Clave de deduplicación multi-proceso de un pase."""
    ts = entry.get("ts")
    try:
        ts_key = round(float(ts), 3)
    except (TypeError, ValueError):
        ts_key = 0.0
    return (ts_key, str(entry.get("event_id") or ""),
            str(entry.get("camera_id") or ""), str(entry.get("kind") or "pass"))


def _read_file(path: str) -> dict[str, list[dict]]:
    """Lee el ledger de disco; {} si no existe o está corrupto. Nunca lanza."""
    try:
        if not os.path.isfile(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or int(data.get("schema", 0)) != SCHEMA:
            return {}
        persons = data.get("persons")
        if not isinstance(persons, dict):
            return {}
        out: dict[str, list[dict]] = {}
        for person, entries in persons.items():
            if isinstance(entries, list):
                out[str(person)] = [e for e in entries if isinstance(e, dict)]
        return out
    except Exception:  # noqa: BLE001 — un ledger ilegible se ignora
        return {}


def _decode_entry(entry: dict) -> dict:
    out = dict(entry)
    out["embedding"] = decode_emb(out.pop("emb", ""))
    for name in ("torso", "sil"):
        if name in out:
            out[name] = decode_emb(out.pop(name, ""))
    return out
