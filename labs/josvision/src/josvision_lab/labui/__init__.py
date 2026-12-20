"""UI local de laboratorio JosVision servida en ``/rf/lab`` (solo 127.0.0.1).

No toca el panel (`admin/`), ni Apache, ni el motor: es un servidor propio de laboratorio
que ejecuta las comprobaciones sintéticas (y la real si se configura ``--model``) y enseña
si pasan o fallan.
"""
from .server import LabUiServer, build_server, cmd_labui  # noqa: F401
