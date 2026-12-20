"""Errores públicos de JosVision. Todos llevan un ``code`` estable y diagnosticable."""
from __future__ import annotations


class JosVisionError(Exception):
    """Base. ``code`` es un identificador corto y estable (apto para contadores)."""

    code = "error"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class ContractError(JosVisionError):
    """Dato que incumple el contrato (campo ausente, no finito, fuera de rango...)."""

    code = "contract"


class UnsupportedVersion(ContractError):
    """Versión mayor de formato/esquema desconocida."""

    code = "unsupported_version"


class IncompleteRunError(JosVisionError):
    """Ejecución guardada incompleta, interrumpida o alterada: no es una ejecución válida."""

    code = "incomplete_run"


class SessionClosedError(JosVisionError):
    code = "session_closed"
