"""V4/S07 — camino opcional (C) separado del camino inmediato (B).

El stream tiene tres rutas con presupuestos y prioridades distintos:

* **A — Captura y preservación de evidencia**: `CameraWorker` + búfer/broker.
  No se toca aquí; los pines y copias inmutables garantizan la señal.
* **B — Primera inferencia protegida**: decodificar, detectar y decidir la
  primera oportunidad de cada evento. Nunca espera trabajo opcional.
* **C — Recuperaciones y procesamiento avanzado**: búsquedas adicionales,
  publicaciones tardías, HQ/mejor foto, consolidación y rescate.

Este módulo implementa la cola acotada y el **único trabajador opcional** por
proceso (un hilo) que ejecuta C:

- cola acotada por **edad**, **elementos** y **bytes**; los mensajes son
  inmutables (`OptionalMessage`: ids, payload con bytes/imagen propia y
  geometría), nunca referencias al hilo/TLS del productor;
- prioridades (menor número = más urgente): publicación tardía obligatoria
  (2) antes que búsquedas adicionales (4), media opcional (5), rescate (7) y
  mantenimiento (8); los diferidos F3 ya tienen su propio consumidor y no
  compiten con estas tareas;
- `wakeup`, `shutdown`, errores y backpressure explícitos;
- el trabajo **obligatorio** (publicación) nunca se descarta en silencio: si
  la cola está llena o cerrada, el llamador lo ejecuta en línea (se cuenta
  `inline_mandatory`);
- en **CRÍTICO** el governor corta el trabajo extra (prioridad > 2): las
  tareas no obligatorias se descartan con causa `governor`, las obligatorias
  siguen ejecutándose.

Cuando el worker no ha arrancado su hilo (tests unitarios que llaman
`process_once` sin `run()`), el mismo contrato se aplica ejecutando en línea
de forma determinista.
"""
from __future__ import annotations

import dataclasses
import heapq
import threading
import time

#: Prioridades del camino opcional (coherentes con `resource_governor`).
PRIORIDADES_OPCIONAL = {
    "late_publish": 2,      # publicación tardía de evidencia (obligatoria)
    "presence_publish": 2,  # publicación obligatoria de presencia sin cara
    "extra_search": 4,      # búsqueda adicional de caras (descartable)
    "media_optional": 5,    # HQ / mejor fotografía / flush HQ
    "image_enhance": 5,     # V4/S13: F10 diagnóstico/mejora clásica en C
    "rescue": 7,            # rescate multiframe (F11B)
    "maintenance": 8,       # consolidación / tareas de fondo
}

#: Tipos cuyo trabajo es obligatorio (no se descartan en silencio).
OBLIGATORIOS = frozenset({
    "late_publish", "presence_publish", "sin_rostro_publish"})


@dataclasses.dataclass(frozen=True, slots=True)
class OptionalMessage:
    """Mensaje inmutable entre el camino inmediato y el trabajador opcional."""

    kind: str
    task_id: str
    priority: int = 5
    mandatory: bool = False
    event_id: str = ""
    camera_id: str = ""
    local_id: int = 0
    frame_idx: int = 0
    ts: float = 0.0
    geometry: tuple = ()
    payload: object = None
    size_bytes: int = 0
    enqueued_at: float = 0.0


class OptionalQueue:
    """Cola acotada por edad/bytes/elementos con despertador y cierre."""

    def __init__(self, *, max_items: int = 128, max_bytes: int = 64 * 1024 * 1024,
                 max_age_s: float = 30.0, clock=time.monotonic) -> None:
        self.max_items = max(1, int(max_items or 128))
        self.max_bytes = max(1, int(max_bytes or 64 * 1024 * 1024))
        self.max_age_s = max(0.0, float(max_age_s or 0.0))
        self.clock = clock
        self._heap: list[tuple[int, int, OptionalMessage]] = []
        self._seq = 0
        self._bytes = 0
        self._closed = False
        self._lock = threading.Lock()
        self.wakeup = threading.Event()
        self.submitted = 0
        self.dropped_age = 0
        self.dropped_capacity = 0
        self.dropped_bytes = 0
        self.dropped_shutdown = 0
        self.dropped_governor = 0
        self.max_age_observed = 0.0
        self.by_kind: dict[str, int] = {}

    # -- básicos ---------------------------------------------------------
    def __len__(self) -> int:
        with self._lock:
            return len(self._heap)

    def size(self) -> int:
        return len(self)

    def bytes_queued(self) -> int:
        with self._lock:
            return int(self._bytes)

    def _prune_expired_locked(self, now: float) -> None:
        if self.max_age_s <= 0.0 or not self._heap:
            return
        vivos = []
        for prio, seq, msg in self._heap:
            edad = max(0.0, now - float(msg.enqueued_at or now))
            if edad > self.max_age_s:
                self.dropped_age += 1
                self._bytes = max(0, self._bytes - int(msg.size_bytes or 0))
                continue
            self.max_age_observed = max(self.max_age_observed, edad)
            vivos.append((prio, seq, msg))
        if len(vivos) != len(self._heap):
            heapq.heapify(vivos)
            self._heap = vivos

    def submit(self, msg: OptionalMessage) -> str:
        """Encola un mensaje; devuelve el resultado explícito del intento."""
        now = float(self.clock())
        if self._closed:
            with self._lock:
                if msg.mandatory:
                    return "closed_mandatory"
                self.dropped_shutdown += 1
                return "dropped_shutdown"
        with self._lock:
            self._prune_expired_locked(now)
            if self.max_age_s > 0.0 and msg.enqueued_at:
                edad = max(0.0, now - float(msg.enqueued_at))
                if edad > self.max_age_s:
                    self.dropped_age += 1
                    return "dropped_age"
            tam = max(0, int(msg.size_bytes or 0))
            if len(self._heap) >= self.max_items:
                if msg.mandatory:
                    return "full_mandatory"
                self.dropped_capacity += 1
                return "dropped_capacity"
            if tam > 0 and (self._bytes + tam) > self.max_bytes:
                if msg.mandatory:
                    return "full_mandatory"
                self.dropped_bytes += 1
                return "dropped_bytes"
            self._seq += 1
            heapq.heappush(self._heap, (int(msg.priority), self._seq, msg))
            self._bytes += tam
            self.submitted += 1
            self.by_kind[msg.kind] = int(self.by_kind.get(msg.kind, 0)) + 1
        self.wakeup.set()
        return "queued"

    def pop(self, timeout: float = 0.0) -> OptionalMessage | None:
        blocking = bool(timeout and timeout > 0)
        deadline = (time.monotonic() + float(timeout)) if blocking else None
        while True:
            msg = None
            with self._lock:
                now = float(self.clock())
                self._prune_expired_locked(now)
                if self._heap:
                    _prio, _seq, msg = heapq.heappop(self._heap)
                    self._bytes = max(0, self._bytes - int(msg.size_bytes or 0))
            if msg is not None:
                return msg
            if self._closed:
                return None
            if not blocking:
                return None
            if deadline is not None and time.monotonic() >= deadline:
                return None
            self.wakeup.wait(timeout=0.05)
            self.wakeup.clear()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.wakeup.set()

    def clear(self, *, keep_mandatory: bool = False) -> int:
        with self._lock:
            n = len(self._heap)
            if keep_mandatory:
                self._heap = [t for t in self._heap if t[2].mandatory]
                self._bytes = sum(int(t[2].size_bytes or 0)
                                  for t in self._heap)
                heapq.heapify(self._heap)
            else:
                self._heap = []
                self._bytes = 0
        return n

    def stats(self) -> dict:
        with self._lock:
            return {
                "queued": len(self._heap),
                "queued_bytes": int(self._bytes),
                "max_items": self.max_items,
                "max_bytes": self.max_bytes,
                "max_age_s": self.max_age_s,
                "closed": bool(self._closed),
                "submitted": int(self.submitted),
                "dropped_age": int(self.dropped_age),
                "dropped_capacity": int(self.dropped_capacity),
                "dropped_bytes": int(self.dropped_bytes),
                "dropped_shutdown": int(self.dropped_shutdown),
                "dropped_governor": int(self.dropped_governor),
                "max_age_observed_s": round(float(self.max_age_observed), 3),
                "by_kind": dict(self.by_kind),
            }


class OptionalWorker:
    """Trabajador opcional único del proceso, con governor y cierre ordenado."""

    def __init__(self, handler, *, max_items: int = 128,
                 max_bytes: int = 64 * 1024 * 1024, max_age_s: float = 30.0,
                 governor=None, clock=time.monotonic) -> None:
        self.handler = handler
        self.governor = governor
        self.queue = OptionalQueue(max_items=max_items, max_bytes=max_bytes,
                                   max_age_s=max_age_s, clock=clock)
        self.clock = clock
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._start_lock = threading.Lock()
        self._life_lock = threading.Lock()
        self.started = False
        self.executed = 0
        self.errors = 0
        self.inline_mandatory = 0
        self.inline_executed = 0
        self.last_error = ""
        self.executed_by_kind: dict[str, int] = {}

    # -- ciclo de vida ---------------------------------------------------
    def start(self) -> bool:
        with self._start_lock:
            if self.started and self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="optional-worker", daemon=True)
            self.started = True
            self._thread.start()
            return True

    def _run(self) -> None:
        while not self._stop.is_set() or len(self.queue) > 0:
            msg = self.queue.pop(timeout=0.1)
            if msg is None:
                if self._stop.is_set():
                    break
                continue
            self._execute(msg)

    def stop(self, *, drain: bool = True, timeout: float = 5.0) -> dict:
        if not self.started:
            return self.stats()
        if not drain:
            self.queue.close()
        self._stop.set()
        self.queue.wakeup.set()
        th = self._thread
        if th is not None:
            th.join(timeout=float(timeout))
        # Si el join venció con trabajo obligatorio pendiente, se ejecuta en
        # línea para no perder publicación obligatoria.
        while True:
            msg = self.queue.pop(timeout=0.0)
            if msg is None:
                break
            if msg.mandatory:
                self.inline_mandatory += 1
                self._execute(msg)
            else:
                with self.queue._lock:  # noqa: SLF001 — contador explícito
                    self.queue.dropped_shutdown += 1
        self.queue.close()
        self.started = False
        return self.stats()

    # -- envío -----------------------------------------------------------
    def _governor_ok(self, msg: OptionalMessage) -> bool:
        if msg.mandatory:
            return True
        gov = self.governor
        if gov is None:
            return True
        try:
            permite = getattr(gov, "permite_prioridad", None)
            if callable(permite) and bool(permite(int(msg.priority))):
                return True
            # V4.9 C04: en governor ALTO sostenido el trabajo opcional (AE,
            # multiescala, mejor foto) se bloqueaba para siempre. Se concede un
            # goteo ACOTADO (1 tarea por intervalo y kind) mientras el estado
            # sea ALTO; nunca en CRITICO y sin bajar umbrales de identidad.
            trickle = getattr(gov, "permite_trickle", None)
            if callable(trickle):
                try:
                    ok = bool(trickle(f"optional:{msg.kind}",
                                      prioridad=int(msg.priority)))
                except Exception:  # noqa: BLE001
                    ok = False
                if ok:
                    self.trickle_allowed = int(
                        getattr(self, "trickle_allowed", 0)) + 1
                return ok
            return bool(permite(int(msg.priority))) if callable(permite) else True
        except Exception:  # noqa: BLE001 — ante duda no gastar extra
            return False

    def submit(self, msg: OptionalMessage) -> str:
        if not self._governor_ok(msg):
            with self.queue._lock:  # noqa: SLF001
                self.queue.dropped_governor += 1
            return "dropped_governor"
        if not self.started:
            # Sin hilo arrancado (tests/llamadas directas): en línea.
            if not msg.mandatory:
                self.queue.dropped_governor += 0
            try:
                self._call_handler(msg)
                self.inline_executed += 1
                if msg.mandatory:
                    self.inline_mandatory += 1
                return "executed_inline"
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = type(exc).__name__
                return "error_inline"
        res = self.queue.submit(msg)
        if res in ("full_mandatory", "closed_mandatory"):
            # Backpressure explícito para trabajo obligatorio: nunca se pierde.
            if res == "full_mandatory":
                self.inline_mandatory += 1
            else:
                self.inline_mandatory += 1
            try:
                self._call_handler(msg)
                return "executed_inline_mandatory"
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = type(exc).__name__
                return "error_inline"
        if res == "queued":
            self.queue.wakeup.set()
        return res

    # -- ejecución -------------------------------------------------------
    def _call_handler(self, msg: OptionalMessage) -> None:
        self.handler(msg)
        self.executed += 1
        self.executed_by_kind[msg.kind] = int(
            self.executed_by_kind.get(msg.kind, 0)) + 1

    def _execute(self, msg: OptionalMessage) -> None:
        if not self._governor_ok(msg):
            with self.queue._lock:  # noqa: SLF001
                self.queue.dropped_governor += 1
            return
        try:
            self._call_handler(msg)
        except Exception as exc:  # noqa: BLE001 — una tarea opcional nunca
            # mata al trabajador; se cuenta el error y el hilo sigue.
            self.errors += 1
            self.last_error = type(exc).__name__

    def stats(self) -> dict:
        q = self.queue.stats()
        q.update({
            "started": bool(self.started),
            "alive": bool(self._thread is not None
                          and self._thread.is_alive()),
            "workers": 1,
            "executed": int(self.executed),
            "errors": int(self.errors),
            "last_error": str(self.last_error or ""),
            "inline_mandatory": int(self.inline_mandatory),
            "inline_executed": int(self.inline_executed),
            "executed_by_kind": dict(self.executed_by_kind),
            "trickle_allowed": int(getattr(self, "trickle_allowed", 0)),
            "priorities": dict(PRIORIDADES_OPCIONAL),
        })
        return q
