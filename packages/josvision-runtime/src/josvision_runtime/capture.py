"""Captura continua de baja latencia: desacoplada de inferencia y consumidores.

``CaptureLoop`` lee del adaptador en su propio hilo, sin bloquearse nunca por la
inferencia ni por un consumidor lento. Politica ``latest-frame``: si el bucle se
retrasa, los fotogramas intermedios se cuentan como ``replaced`` (nunca se
reproducen tarde). En cada cambio de generacion se notifica para purgar el
estado de la conexion anterior.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from .buffers import StoredFrame
from .sources import LocalClock, VideoSource


class CaptureLoop:
    def __init__(self, source: VideoSource, *, clock: Optional[LocalClock] = None,
                 on_frame: Optional[Callable[[StoredFrame], None]] = None,
                 on_generation_change: Optional[Callable[[int, int], None]] = None,
                 poll_timeout_s: float = 0.05):
        self.source = source
        self.clock = clock or source.clock
        self.on_frame = on_frame
        self.on_generation_change = on_generation_change
        self.poll_timeout_s = float(poll_timeout_s)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._delivered = 0
        self._replaced_skipped = 0
        self._generation_changes = 0
        self._last_frame_id: Optional[str] = None
        self._last_seq: Optional[int] = None
        self._generation: Optional[int] = None
        self._alive = False
        self._errors: list = []

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="jv-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        self._thread = None

    def _run(self) -> None:
        self._alive = True
        last_seq = self._last_seq
        generation = self._generation
        while not self._stop.is_set():
            frame = self.source.wait_newer(last_seq, timeout_s=self.poll_timeout_s,
                                           generation=generation)
            if frame is None:
                continue
            ident = frame.identity
            if generation is not None and ident.generation != generation:
                with self._lock:
                    self._generation_changes += 1
                if self.on_generation_change is not None:
                    try:
                        self.on_generation_change(generation, ident.generation)
                    except Exception:  # noqa: BLE001
                        pass
                last_seq = None
            elif last_seq is not None and ident.seq > last_seq + 1:
                with self._lock:
                    self._replaced_skipped += ident.seq - last_seq - 1
            generation = ident.generation
            last_seq = ident.seq
            with self._lock:
                self._delivered += 1
                self._last_frame_id = ident.frame_id
                self._last_seq = ident.seq
                self._generation = generation
            if self.on_frame is not None:
                try:
                    self.on_frame(frame)
                except Exception as exc:  # noqa: BLE001
                    # Un fallo interno no detiene la captura, pero queda registrado.
                    with self._lock:
                        self._errors.append(f"{type(exc).__name__}: {exc}")
                        if len(self._errors) > 16:
                            self._errors = self._errors[-16:]
        self._alive = False

    def stats(self) -> dict:
        with self._lock:
            return {
                "delivered": self._delivered,
                "replaced_skipped": self._replaced_skipped,
                "generation_changes": self._generation_changes,
                "last_frame_id": self._last_frame_id,
                "last_seq": self._last_seq,
                "generation": self._generation,
                "errors": list(self._errors),
                "running": bool(self._thread is not None and self._thread.is_alive()),
            }
