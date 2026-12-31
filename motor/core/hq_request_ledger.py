"""RF V4.10 — FSM durable de peticiones históricas HQ (AC08/AC09).

Estados y transiciones permitidas:

    QUEUED -> WAITING_TAIL -> SNAPSHOT_RESERVED -> DECODING -> ANALYZED
           -> DELIVERING -> ACKED
    DELIVERING --NACK--> QUEUED (reintento acotado)
    cualquier estado -> terminales (NO_FACE, AMBIGUOUS, UNKNOWN, EXPIRED,
                       ERROR, DELIVERY_FAILED)

Reglas duras:
- ``ACKED`` solo se alcanza desde ``DELIVERING``. Nunca se marca entregado
  antes del ACK real del consumidor.
- Un terminal es único: no se sale de él salvo una EXTENSIÓN explícita, que
  crea una revisión nueva e inmutable (la revisión anterior no se modifica).
- Un ACK repetido (reinicio, reintento) es idempotente: no produce una
  segunda publicación.
- El estado se persiste de forma atómica tras cada transición; tras reiniciar
  el proceso ``ACKED`` sigue siendo terminal y no se vuelve a entregar.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import threading
import time

QUEUED = "QUEUED"
WAITING_TAIL = "WAITING_TAIL"
SNAPSHOT_RESERVED = "SNAPSHOT_RESERVED"
DECODING = "DECODING"
ANALYZED = "ANALYZED"
DELIVERING = "DELIVERING"
ACKED = "ACKED"
REJECTED_NO_FACE = "REJECTED_NO_FACE"
REJECTED_AMBIGUOUS = "REJECTED_AMBIGUOUS"
REJECTED_UNKNOWN = "REJECTED_UNKNOWN"
EXPIRED = "EXPIRED"
ERROR = "ERROR"
DELIVERY_FAILED = "DELIVERY_FAILED"

TERMINALS = frozenset({
    ACKED, REJECTED_NO_FACE, REJECTED_AMBIGUOUS, REJECTED_UNKNOWN,
    EXPIRED, ERROR, DELIVERY_FAILED,
})

# V4.12: tope de hashes de revisión por petición (solo traza; ver `admit`).
_MAX_REVISION_HASHES = 8

TRANSITIONS: dict[str, frozenset[str]] = {
    QUEUED: frozenset({WAITING_TAIL, SNAPSHOT_RESERVED, DECODING, ANALYZED,
                       DELIVERING, EXPIRED, ERROR, REJECTED_NO_FACE,
                       REJECTED_AMBIGUOUS, REJECTED_UNKNOWN}),
    WAITING_TAIL: frozenset({WAITING_TAIL, SNAPSHOT_RESERVED, DECODING,
                             EXPIRED, ERROR}),
    SNAPSHOT_RESERVED: frozenset({DECODING, EXPIRED, ERROR}),
    DECODING: frozenset({ANALYZED, EXPIRED, ERROR, REJECTED_NO_FACE}),
    ANALYZED: frozenset({DELIVERING, REJECTED_NO_FACE, REJECTED_AMBIGUOUS,
                         REJECTED_UNKNOWN}),
    DELIVERING: frozenset({ACKED, QUEUED, DELIVERY_FAILED, ERROR}),
    ACKED: frozenset(),
    REJECTED_NO_FACE: frozenset(),
    REJECTED_AMBIGUOUS: frozenset(),
    REJECTED_UNKNOWN: frozenset(),
    EXPIRED: frozenset(),
    ERROR: frozenset(),
    DELIVERY_FAILED: frozenset(),
}


class InvalidTransition(ValueError):
    """Transición de estado no permitida por la FSM."""


def _revision_hash(entry: dict) -> str:
    payload = json.dumps(
        {k: entry.get(k) for k in (
            "request_id", "revision", "window_start", "window_end",
            "camera_id", "session_key", "created_at")},
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclasses.dataclass
class RequestState:
    request_id: str
    revision: int
    state: str
    window_start: float | None = None
    window_end: float | None = None
    camera_id: str = ""
    session_key: str = ""
    reason: str = ""
    attempts: int = 0
    ack_count: int = 0
    published: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0
    revision_hashes: tuple = ()

    def to_dict(self) -> dict:
        # V4.12: dict explícito en vez de `dataclasses.asdict` (recursivo y con
        # genexpr sobre las tuplas). El ledger se serializa entero en cada
        # guardado (hasta 1 vez/s): con ~2000 filas era el 9 % del GIL del
        # runner (perfilado 31-dic).
        return {
            "request_id": self.request_id,
            "revision": self.revision,
            "state": self.state,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "camera_id": self.camera_id,
            "session_key": self.session_key,
            "reason": self.reason,
            "attempts": self.attempts,
            "ack_count": self.ack_count,
            "published": self.published,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revision_hashes": list(self.revision_hashes),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RequestState":
        return cls(
            request_id=str(d.get("request_id") or ""),
            revision=int(d.get("revision") or 1),
            state=str(d.get("state") or QUEUED),
            window_start=d.get("window_start"),
            window_end=d.get("window_end"),
            camera_id=str(d.get("camera_id") or ""),
            session_key=str(d.get("session_key") or ""),
            reason=str(d.get("reason") or ""),
            attempts=int(d.get("attempts") or 0),
            ack_count=int(d.get("ack_count") or 0),
            published=bool(d.get("published")),
            created_at=float(d.get("created_at") or 0.0),
            updated_at=float(d.get("updated_at") or 0.0),
            revision_hashes=tuple(d.get("revision_hashes") or ()),
        )


class HQRequestLedger:
    """Estado durable de las peticiones históricas (por ``request_id``)."""

    def __init__(self, path: str | None = None, *, clock=None,
                 max_retries: int = 2, max_terminal: int = 2048,
                 async_save: bool = False, save_interval_s: float = 1.0) -> None:
        self.path = str(path) if path else None
        self.clock = clock or time.time
        self.max_retries = max(0, int(max_retries))
        self.max_terminal = max(16, int(max_terminal))
        self._lock = threading.RLock()
        self._reqs: dict[str, RequestState] = {}
        self._terminal_order: list[str] = []
        self.transitions = 0
        self.duplicates = 0
        self.nacks = 0
        # Escritura diferida (producción): agrupa guardados a <= 1/s para no
        # serializar el JSON completo + fsync dentro del hilo de captura. La
        # reentrega es idempotente (clave estable): perder <=1 s en una caída
        # solo provoca reprocesar, nunca duplicar.
        self.async_save = bool(async_save and self.path)
        self.save_interval_s = max(0.1, float(save_interval_s))
        self._io_lock = threading.Lock()
        self._dirty = False
        self._first_dirty_at = 0.0
        self._wakeup = threading.Event()
        self._writer: threading.Thread | None = None
        self.saves = 0
        self.saves_coalesced = 0
        if self.path:
            self._load()

    # -- persistencia ----------------------------------------------------
    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        rows = data.get("requests") if isinstance(data, dict) else None
        if not isinstance(rows, dict):
            return
        for rid, raw in rows.items():
            if isinstance(raw, dict):
                self._reqs[str(rid)] = RequestState.from_dict(raw)
        order = data.get("terminal_order") if isinstance(data, dict) else None
        if isinstance(order, list):
            self._terminal_order = [str(x) for x in order
                                    if str(x) in self._reqs]

    def _snapshot_locked(self) -> dict:
        return {
            "version": 1,
            "saved_at": float(self.clock()),
            "requests": {rid: st.to_dict()
                         for rid, st in self._reqs.items()},
            "terminal_order": list(self._terminal_order),
        }

    def _write_snapshot(self, payload: dict) -> None:
        with self._io_lock:
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            tmp = f"{self.path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False,
                          separators=(",", ":"))
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp, self.path)
            self.saves += 1

    def _writer_loop(self) -> None:
        while True:
            self._wakeup.wait(self.save_interval_s)
            self._wakeup.clear()
            with self._lock:
                if not self._dirty:
                    continue
                wait_left = (self._first_dirty_at + self.save_interval_s
                             - self.clock())
                if wait_left > 0.0:
                    # Vuelve a despertar cuando venza el intervalo; mientras
                    # tanto siguen agrupándose transiciones.
                    self._wakeup.set()
                    continue
                payload = self._snapshot_locked()
                self._dirty = False
                self._first_dirty_at = 0.0
            try:
                self._write_snapshot(payload)
            except Exception:  # noqa: BLE001 — el ledger nunca rompe el motor
                with self._lock:
                    if not self._dirty:
                        self._dirty = True
                        self._first_dirty_at = self.clock()

    def flush(self) -> None:
        """Guarda ahora (síncrono). Usado al parar y en pruebas."""
        if not self.path:
            return
        with self._lock:
            payload = self._snapshot_locked()
            self._dirty = False
            self._first_dirty_at = 0.0
        self._write_snapshot(payload)

    def _save_locked(self) -> None:
        if not self.path:
            return
        if not self.async_save:
            self._write_snapshot(self._snapshot_locked())
            return
        if self._dirty:
            self.saves_coalesced += 1
        else:
            self._first_dirty_at = float(self.clock())
            self._dirty = True
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(
                    target=self._writer_loop, name="hq-ledger-writer",
                    daemon=True)
                self._writer.start()
        self._wakeup.set()

    # -- consulta --------------------------------------------------------
    def get(self, request_id: str) -> RequestState | None:
        with self._lock:
            st = self._reqs.get(str(request_id))
            return dataclasses.replace(st) if st is not None else None

    def is_terminal(self, request_id: str) -> bool:
        st = self.get(request_id)
        return bool(st is not None and st.state in TERMINALS)

    def stats(self) -> dict:
        with self._lock:
            by_state: dict[str, int] = {}
            for st in self._reqs.values():
                by_state[st.state] = by_state.get(st.state, 0) + 1
            return {
                "requests": len(self._reqs),
                "by_state": by_state,
                "transitions": int(self.transitions),
                "duplicates": int(self.duplicates),
                "nacks": int(self.nacks),
                "terminals": sum(1 for st in self._reqs.values()
                                 if st.state in TERMINALS),
            }

    def accounting(self) -> dict:
        with self._lock:
            terminal = sum(1 for st in self._reqs.values()
                           if st.state in TERMINALS)
            pending = len(self._reqs) - terminal
            return {"admitted": len(self._reqs), "terminal": terminal,
                    "pending": pending,
                    "balanced": len(self._reqs) == terminal + pending}

    # -- mutaciones ------------------------------------------------------
    def admit(self, request_id: str, *, window_start=None, window_end=None,
              camera_id: str = "", session_key: str = "") -> dict:
        """Admite una petición o crea una REVISIÓN nueva si se extiende."""
        rid = str(request_id)
        now = float(self.clock())
        with self._lock:
            st = self._reqs.get(rid)
            if st is not None:
                old_end = (float(st.window_end) if st.window_end is not None
                           else None)
                new_end = (float(window_end) if window_end is not None
                           else old_end)
                extended = (new_end is not None and old_end is not None
                            and new_end > old_end + 1e-6)
                if not extended and st.state not in TERMINALS:
                    return {"admitted": True, "status": "deduplicated",
                            "revision": st.revision, "request_id": rid}
                if not extended and st.state in TERMINALS:
                    return {"admitted": True, "status": "deduplicated",
                            "revision": st.revision, "request_id": rid,
                            "terminal": True}
                # Extensión: revisión nueva, la anterior queda inmutable.
                entry = {"request_id": rid, "revision": st.revision + 1,
                         "window_start": (float(window_start)
                                          if window_start is not None
                                          else st.window_start),
                         "window_end": new_end,
                         "camera_id": camera_id or st.camera_id,
                         "session_key": session_key or st.session_key,
                         "created_at": now}
                st.revision = int(entry["revision"])
                st.window_start = entry["window_start"]
                st.window_end = entry["window_end"]
                st.state = QUEUED
                st.reason = "extension"
                st.updated_at = now
                # V4.12: solo las últimas `_MAX_REVISION_HASHES` revisiones.
                # Las peticiones de presencia se extienden sin parar (revisión
                # 2804 en `mail`, 191 KB de hashes en una fila) y el ledger se
                # serializa entero: el fichero llegó a 2,2 MB. El contador
                # `revision` sigue siendo el total.
                st.revision_hashes = (st.revision_hashes + (
                    _revision_hash(entry),))[-_MAX_REVISION_HASHES:]
                if rid in self._terminal_order:
                    self._terminal_order.remove(rid)
                self.transitions += 1
                self._save_locked()
                return {"admitted": True, "status": "extended",
                        "revision": st.revision, "request_id": rid}
            entry = {"request_id": rid, "revision": 1,
                     "window_start": (float(window_start)
                                      if window_start is not None else None),
                     "window_end": (float(window_end)
                                    if window_end is not None else None),
                     "camera_id": str(camera_id or ""),
                     "session_key": str(session_key or ""),
                     "created_at": now}
            st = RequestState(
                request_id=rid, revision=1, state=QUEUED,
                window_start=entry["window_start"],
                window_end=entry["window_end"],
                camera_id=entry["camera_id"],
                session_key=entry["session_key"],
                created_at=now, updated_at=now,
                revision_hashes=(_revision_hash(entry),))
            self._reqs[rid] = st
            self.transitions += 1
            self._save_locked()
            return {"admitted": True, "status": "queued", "revision": 1,
                    "request_id": rid}

    def transition(self, request_id: str, new_state: str, *,
                   reason: str = "", revision: int | None = None) -> dict:
        """Aplica una transición validada; persiste el nuevo estado."""
        rid = str(request_id)
        ns = str(new_state)
        with self._lock:
            st = self._reqs.get(rid)
            if st is None:
                raise InvalidTransition(f"petición desconocida: {rid}")
            if revision is not None and int(revision) != st.revision:
                raise InvalidTransition(
                    f"revisión obsoleta: {revision}!={st.revision}")
            if ns not in TRANSITIONS.get(st.state, frozenset()):
                raise InvalidTransition(
                    f"{st.state}->{ns} no permitida ({rid})")
            st.state = ns
            st.reason = str(reason or "")
            st.updated_at = float(self.clock())
            if ns == SNAPSHOT_RESERVED:
                st.attempts += 0
            if ns in TERMINALS:
                if rid not in self._terminal_order:
                    self._terminal_order.append(rid)
                self._trim_terminal_locked()
            self.transitions += 1
            self._save_locked()
            return st.to_dict()

    def expire_stale(self, *, reason: str = "reinicio") -> int:
        """Marca EXPIRED las peticiones no terminales de una ejecución previa.

        Tras un reinicio no existen los ``PassRequest`` en memoria necesarios
        para resolverlas; dejarlas ``QUEUED`` para siempre rompería la
        contabilidad y la idempotencia. Es un terminal único y durable.
        """
        changed = 0
        now = float(self.clock())
        with self._lock:
            for rid, st in self._reqs.items():
                if st.state in TERMINALS:
                    continue
                st.state = EXPIRED
                st.reason = str(reason or "reinicio")
                st.updated_at = now
                if rid not in self._terminal_order:
                    self._terminal_order.append(rid)
                changed += 1
            if changed:
                self.transitions += changed
                self._trim_terminal_locked()
                self._save_locked()
        return changed

    def _trim_terminal_locked(self) -> None:
        while len(self._terminal_order) > self.max_terminal:
            old = self._terminal_order.pop(0)
            st = self._reqs.get(old)
            if st is not None and st.state in TERMINALS:
                self._reqs.pop(old, None)

    def nack(self, request_id: str, *, reason: str = "",
             revision: int | None = None) -> dict:
        """NACK del consumidor: vuelve a QUEUED si quedan reintentos."""
        rid = str(request_id)
        with self._lock:
            st = self._reqs.get(rid)
            if st is None:
                raise InvalidTransition(f"petición desconocida: {rid}")
            if revision is not None and int(revision) != st.revision:
                raise InvalidTransition(
                    f"revisión obsoleta: {revision}!={st.revision}")
            if st.state == ACKED:
                return {"status": "already_acked",
                        "request_id": rid, "revision": st.revision}
            st.attempts += 1
            self.nacks += 1
            if st.attempts > self.max_retries:
                st.state = DELIVERY_FAILED
                st.reason = str(reason or "nack_max_retries")
                st.updated_at = float(self.clock())
                if rid not in self._terminal_order:
                    self._terminal_order.append(rid)
                self.transitions += 1
                self._save_locked()
                return {"status": "delivery_failed",
                        "request_id": rid, "revision": st.revision}
            if st.state != QUEUED:
                st.state = QUEUED
                st.reason = str(reason or "nack_retry")
                st.updated_at = float(self.clock())
                self.transitions += 1
                self._save_locked()
            return {"status": "retry_queued", "request_id": rid,
                    "revision": st.revision, "attempts": st.attempts}

    def ack(self, request_id: str, *, revision: int | None = None,
            detail: str = "") -> dict:
        """ACK durable. Solo válido desde DELIVERING; idempotente tras ACKED."""
        rid = str(request_id)
        with self._lock:
            st = self._reqs.get(rid)
            if st is None:
                raise InvalidTransition(f"petición desconocida: {rid}")
            if revision is not None and int(revision) != st.revision:
                raise InvalidTransition(
                    f"revisión obsoleta: {revision}!={st.revision}")
            if st.state == ACKED:
                self.duplicates += 1
                return {"status": "duplicate", "request_id": rid,
                        "revision": st.revision, "published": st.published}
            if st.state != DELIVERING:
                raise InvalidTransition(
                    f"ACK sin DELIVERING ({st.state}) en {rid}")
            st.state = ACKED
            st.reason = str(detail or "")
            st.ack_count += 1
            st.published = True
            st.updated_at = float(self.clock())
            if rid not in self._terminal_order:
                self._terminal_order.append(rid)
            self._trim_terminal_locked()
            self.transitions += 1
            self._save_locked()
            return {"status": "acked", "request_id": rid,
                    "revision": st.revision, "published": True}
