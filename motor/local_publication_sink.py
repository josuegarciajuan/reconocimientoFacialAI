"""Sink de publicación local idempotente.

Es la **única** autoridad que aplica una decisión final a galería, fotos,
estancias y cruces. Garantiza:

- una sola aplicación por `key` (aunque el resultado se reintente),
- rechazo de resultados de otra `run_generation`,
- si el publicador falla, no se registra como aplicado (se reintenta).

El publicador real se inyecta; el sink no sabe escribir en BD ni en el panel.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable

try:
    from filelock import FileLock
except Exception:  # pragma: no cover
    FileLock = None  # type: ignore[assignment]


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class PublicationSink:
    STATUS_APPLIED = "applied"
    STATUS_DUPLICATE = "duplicate"
    STATUS_REJECTED = "rejected_generation"
    STATUS_ERROR = "error"

    def __init__(
        self,
        ledger_path: str,
        publisher: Callable[[dict], None],
        generation: str,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self.ledger_path = str(ledger_path)
        self.publisher = publisher
        self.generation = str(generation)
        self.clock = clock
        self._seen: set[str] = set()
        self._mutex = threading.Lock()
        self.applied = 0
        self.duplicates = 0
        self.rejected = 0
        self.errors = 0
        self._load()

    # -- ledger ---------------------------------------------------------

    def _lock(self):
        if FileLock is None:
            return _NullLock()
        return FileLock(self.ledger_path + ".lock", timeout=10)

    def _load(self) -> None:
        if not os.path.isfile(self.ledger_path):
            return
        try:
            with open(self.ledger_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    key = rec.get("key")
                    if key:
                        self._seen.add(str(key))
        except OSError:
            pass

    def _record(self, key: str, decision: dict) -> None:
        rec = {
            "key": key,
            # `ts` = momento de PUBLICACIÓN (latencia). `capture_ts` = momento
            # de captura del fotograma: es el único válido para continuidad y
            # simultaneidad (spec 41). Con publicaciones tardías, usar `ts`
            # como si fuera el instante del pase desplazaba la evidencia decenas
            # de segundos y hacía que dos capturas próximas pareciesen
            # simultáneas (o al revés).
            "ts": self.clock(),
            "capture_ts": decision.get("ts"),
            "event_id": decision.get("event_id", ""),
            "frame_idx": decision.get("frame_idx"),
            "session_key": decision.get("session_key"),
            "track_key": decision.get("track_key"),
            "camera_id": decision.get("camera_id", ""),
            "verdict": decision.get("verdict", ""),
            "person": decision.get("person"),
            # Auditoría foto<->decisión (2026-12-04): sin esto había que cruzar
            # por tiempo y no se podía distinguir un fallo de la ingesta de uno
            # del clasificador.
            "foto_id": decision.get("foto_id", ""),
            "reason": decision.get("reason", ""),
            "score": decision.get("score", 0.0),
            "second": decision.get("second", 0.0),
            # Spec 36: a quién apunta el segundo. Sin esto la consolidación no
            # puede medir el "parecido persistente" (ficha 4 -> 2; ficha 3 -> 5).
            "second_person": decision.get("second_person"),
            "det_score": decision.get("det_score", 0.0),
            "face_side": decision.get("face_side", 0.0),
            "pose": decision.get("pose"),
            "yaw": decision.get("yaw"),
            "pitch": decision.get("pitch"),
            "bbox": decision.get("bbox"),
            "profile_only": bool(decision.get("profile_only", False)),
        }
        os.makedirs(os.path.dirname(self.ledger_path) or ".", exist_ok=True)
        with self._lock():
            with open(self.ledger_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._seen.add(key)

    # -- aplicación -----------------------------------------------------

    def apply(self, decision: dict) -> str:
        key = str(decision.get("key") or "")
        if not key:
            self.errors += 1
            return self.STATUS_ERROR

        gen = str(decision.get("generation") or "")
        if gen != self.generation:
            self.rejected += 1
            return self.STATUS_REJECTED

        with self._mutex:
            if key in self._seen:
                self.duplicates += 1
                return self.STATUS_DUPLICATE
            try:
                self.publisher(decision)
            except Exception:
                self.errors += 1
                return self.STATUS_ERROR
            self._record(key, decision)
            self.applied += 1
            return self.STATUS_APPLIED

    def is_applied(self, key: str) -> bool:
        return str(key) in self._seen

    def stats(self) -> dict:
        out = {
            "generation": self.generation,
            "applied": self.applied,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "errors": self.errors,
            "keys": len(self._seen),
        }
        # Contadores del publicador (p. ej. evidencia escrita/fallida), si los
        # expone. No se inventan dependencias: el sink solo los reenvía.
        ev = getattr(self.publisher, "evidence_stats", None)
        if callable(ev):
            try:
                out["evidence"] = ev()
            except Exception:  # noqa: BLE001 — stats nunca rompe el sink
                pass
        return out
