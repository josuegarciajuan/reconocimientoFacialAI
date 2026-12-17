#!/usr/bin/env python3
"""Interfaz/proveedor de fotogramas HQ (esqueleto F4A para F4B).

F4A deja el contrato estable y proveedores nulos/básicos; la recuperación
retrospectiva completa (decodificación bajo demanda + cableado end-to-end) se
implementa en F4B.

Contrato:
- ``capabilities() -> dict``: capacidades del proveedor (main, nvr, buffer...).
- ``available(camera_id: str) -> bool``.
- ``request_frame(camera_id, ts, *, deadline_s=None) -> dict | None``: devuelve
  una referencia/paquete recuperable (no necesariamente una imagen ya
  decodificada); ``None`` si no está disponible.
- ``close() -> None``.

Nunca se interpreta un paquete comprimido aislado como imagen decodificable:
el proveedor devuelve el **paquete recuperable** con keyframe y parámetros de
códec (``decodable_independientemente=False``); la decodificación es explícita
en la capa que lo consuma.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class HQFrameProvider(Protocol):
    def capabilities(self) -> dict: ...

    def available(self, camera_id: str) -> bool: ...

    def request_frame(self, camera_id: str, ts: float, *,
                      deadline_s: float | None = None) -> dict | None: ...

    def close(self) -> None: ...


class NullHQFrameProvider:
    """Proveedor nulo (sin captura HQ; comportamiento por defecto seguro)."""

    def capabilities(self) -> dict:
        return {"main": False, "nvr": False, "compressed_buffer": False,
                "provider": "null"}

    def available(self, camera_id: str) -> bool:
        return False

    def request_frame(self, camera_id: str, ts: float, *,
                      deadline_s: float | None = None) -> dict | None:
        return None

    def close(self) -> None:
        return None


class CompressedRingProvider:
    """Proveedor básico sobre búferes comprimidos por cámara (F4A).

    Devuelve el paquete recuperable del ``CompressedRingBuffer`` de la cámara
    para el instante pedido (con keyframe anterior + parámetros de códec). No
    decodifica: F4B realiza la decodificación bajo demanda.
    """

    def __init__(self, buffers: dict | None = None) -> None:
        self.buffers = dict(buffers or {})
        self.solicitudes = 0
        self.recuperadas = 0

    def capabilities(self) -> dict:
        return {"main": True, "nvr": False, "compressed_buffer": True,
                "provider": "compressed_ring"}

    def available(self, camera_id: str) -> bool:
        return str(camera_id) in self.buffers

    def request_frame(self, camera_id: str, ts: float, *,
                      deadline_s: float | None = None) -> dict | None:
        self.solicitudes += 1
        ring = self.buffers.get(str(camera_id))
        if ring is None:
            return None
        rec = ring.recover(float(ts) - ring.pre_s, float(ts) + ring.post_s)
        if rec is not None:
            self.recuperadas += 1
        return rec

    def close(self) -> None:
        for ring in self.buffers.values():
            try:
                ring.clear()
            except Exception:  # noqa: BLE001
                pass
        self.buffers.clear()

    def stats(self) -> dict:
        return {"buffers": len(self.buffers),
                "solicitudes": self.solicitudes,
                "recuperadas": self.recuperadas}
