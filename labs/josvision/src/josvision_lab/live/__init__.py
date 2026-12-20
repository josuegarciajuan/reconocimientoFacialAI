"""Ejecución en vivo del laboratorio (M1/M2): HUD local y orquestación ``live-run``.

Todo vive en ``labs/josvision``; no importa ``motor`` ni cambia ``packages/josvision``.
Las dependencias reales (``cv2``, ``onnxruntime``) se importan de forma perezosa.
"""
from .hud import (HUD_HTML, HtmlHudServer, LiveHudConsumer, format_lines,
                  render_overlay, write_static_hud)

__all__ = ["HUD_HTML", "HtmlHudServer", "LiveHudConsumer", "format_lines",
           "render_overlay", "write_static_hud"]
