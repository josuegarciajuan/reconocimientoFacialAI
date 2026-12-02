"""Búfer circular de fotogramas en RAM para el pipeline de stream.

Reemplaza la cola de MP4 por una ventana temporal acotada por segundos y por
bytes. Los fotogramas marcados como *pinned* (candidatos aún no persistidos o
confirmados) **nunca** se desalojan por presión normal: si solo quedan fijados y
se supera el límite, el búfer incrementa `overflow_events` para que la capa
superior lo resuelva con el spool durable, en lugar de perder evidencia.

Módulo sin dependencias de OpenCV ni de modelos: testeable en aislamiento.
"""
from __future__ import annotations

import collections
import dataclasses


@dataclasses.dataclass(slots=True)
class BufferedFrame:
    """Un fotograma JPEG retenido en RAM."""

    frame_idx: int
    frame_ts: float
    jpeg: bytes
    quality: float = 0.0
    motion_ratio: float = 0.0
    pins: int = 0

    @property
    def nbytes(self) -> int:
        return len(self.jpeg)

    @property
    def pinned(self) -> bool:
        return self.pins > 0


class StreamRingBuffer:
    """Ventana acotada de fotogramas JPEG ordenados por índice.

    - Un mismo `frame_idx` se sobrescribe.
    - La evicción es siempre del fotograma no fijado más antiguo.
    - El límite temporal se mide contra el fotograma más reciente.
    """

    def __init__(self, max_seconds: float = 45.0, max_bytes: int = 64 * 1024 * 1024):
        self.max_seconds = max(1.0, float(max_seconds))
        self.max_bytes = max(1024, int(max_bytes))
        self._frames: "collections.OrderedDict[int, BufferedFrame]" = collections.OrderedDict()
        self._bytes = 0
        self.overflow_events = 0
        self.evicted = 0

    # -- escritura ------------------------------------------------------

    def push(
        self,
        frame_idx: int,
        frame_ts: float,
        jpeg: bytes,
        *,
        quality: float = 0.0,
        motion_ratio: float = 0.0,
    ) -> list[BufferedFrame]:
        """Añade un fotograma y devuelve los desalojados (no fijados)."""
        frame_idx = int(frame_idx)
        old = self._frames.get(frame_idx)
        if old is not None:
            self._bytes -= old.nbytes
            self._frames.pop(frame_idx, None)

        frame = BufferedFrame(
            frame_idx=frame_idx,
            frame_ts=float(frame_ts),
            jpeg=bytes(jpeg),
            quality=float(quality),
            motion_ratio=float(motion_ratio),
        )
        self._frames[frame_idx] = frame
        self._bytes += frame.nbytes
        return self._evict(frame.frame_ts, protect_idx=frame_idx)

    def _evict(self, newest_ts: float, protect_idx: int) -> list[BufferedFrame]:
        """Desaloja del más antiguo al más nuevo, saltando fijados y el recién añadido."""
        removed: list[BufferedFrame] = []
        cutoff = newest_ts - self.max_seconds

        for idx in list(self._frames.keys()):
            over_time = self._frames[idx].frame_ts < cutoff
            over_bytes = self._bytes > self.max_bytes
            if not (over_time or over_bytes):
                break
            if idx == protect_idx:
                continue
            frame = self._frames[idx]
            if frame.pinned:
                continue
            self._drop(idx)
            removed.append(frame)
            self.evicted += 1

        if self._bytes > self.max_bytes:
            self.overflow_events += 1
        return removed

    def _drop(self, frame_idx: int) -> BufferedFrame | None:
        frame = self._frames.pop(frame_idx, None)
        if frame is not None:
            self._bytes -= frame.nbytes
        return frame

    # -- fijado (reserva) ----------------------------------------------

    def pin(self, frame_idx: int) -> bool:
        frame = self._frames.get(int(frame_idx))
        if frame is None:
            return False
        frame.pins += 1
        return True

    def unpin(self, frame_idx: int) -> bool:
        frame = self._frames.get(int(frame_idx))
        if frame is None or frame.pins <= 0:
            return False
        frame.pins -= 1
        return True

    # -- lectura --------------------------------------------------------

    def get(self, frame_idx: int) -> BufferedFrame | None:
        return self._frames.get(int(frame_idx))

    def frames_between(self, ts0: float, ts1: float) -> list[BufferedFrame]:
        lo, hi = (float(ts0), float(ts1)) if ts0 <= ts1 else (float(ts1), float(ts0))
        return [f for f in self._frames.values() if lo <= f.frame_ts <= hi]

    def clear(self) -> int:
        n = len(self._frames)
        self._frames.clear()
        self._bytes = 0
        return n

    # -- métricas -------------------------------------------------------

    def stats(self) -> dict[str, float | int]:
        frames = list(self._frames.values())
        pinned = sum(1 for f in frames if f.pinned)
        pinned_bytes = sum(f.nbytes for f in frames if f.pinned)
        return {
            "frames": len(frames),
            "bytes": self._bytes,
            "pinned": pinned,
            "pinned_bytes": pinned_bytes,
            "max_seconds": self.max_seconds,
            "max_bytes": self.max_bytes,
            "oldest_ts": frames[0].frame_ts if frames else 0.0,
            "newest_ts": frames[-1].frame_ts if frames else 0.0,
            "evicted": self.evicted,
            "overflow_events": self.overflow_events,
            "over_capacity": self._bytes > self.max_bytes,
        }

    def __len__(self) -> int:
        return len(self._frames)
