"""UI local de laboratorio JosVision servida en ``/rf/lab`` (solo 127.0.0.1).

No toca el panel (`admin/`), ni Apache, ni el motor: es un servidor propio que muestra el
catálogo de capacidades observables y el banco de pruebas visuales. Las verificaciones
técnicas (pytest, empaquetado, regresión) se ejecutan desde OpenCode.
"""
from .server import LabUiServer, build_server, cmd_labui  # noqa: F401
from .store import LabError, LabStore  # noqa: F401
