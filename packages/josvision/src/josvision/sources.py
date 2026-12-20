"""Interfaz de fuente y fuentes mínimas del paquete (sin dependencias)."""
from __future__ import annotations

from typing import Iterable, Iterator, Protocol, runtime_checkable

from .store import RunReader


@runtime_checkable
class Source(Protocol):
    """Una fuente produce ``Observation`` (y opcionalmente ``Tick``) en orden de entrega."""

    source_id: str

    def __iter__(self) -> Iterator: ...
    def close(self) -> None: ...


class IterableSource:
    """Envuelve cualquier iterable de observaciones."""

    def __init__(self, source_id: str, items: Iterable):
        self.source_id = source_id
        self._items = items
        self.closed = False

    def __iter__(self):
        return iter(self._items)

    def close(self) -> None:
        self.closed = True


class RunReplaySource:
    """Reproduce una ejecución guardada con su cronología de entrega original. No invoca ningún proveedor."""

    def __init__(self, run_dir: str):
        self.reader = RunReader(run_dir)
        self.source_id = "replay:" + str(self.reader.manifest.get("run_id"))
        self.closed = False

    def __iter__(self):
        return self.reader.iter_samples()

    def close(self) -> None:
        self.closed = True
