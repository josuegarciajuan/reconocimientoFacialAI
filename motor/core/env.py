"""Carga del `.env` del proyecto (fuera de git) para los scripts del motor.

Regla de seguridad (AGENTS.md): el `.env` contiene secretos (RF_DB_PASS,
RF_LLM_API_KEY...) y NUNCA se commitea. Este módulo es el punto único de
lectura para que los daemons/scripts del motor no reimplementen el parseo.
"""
from __future__ import annotations

import os


def load_env(ruta: str | None = None) -> dict[str, str]:
    """Parsea `<ruta>/.env` y devuelve dict[str, str] (valores sin comillas)."""
    ruta = ruta or _default_ruta()
    env: dict[str, str] = {}
    f = os.path.join(ruta, ".env")
    if os.path.isfile(f):
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _default_ruta() -> str:
    """Raíz del proyecto: padre de motor/ (donde vive .env)."""
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def get(ruta: str | None, key: str, default: str = "") -> str:
    return load_env(ruta).get(key, default)


def get_int(ruta: str | None, key: str, default: int) -> int:
    try:
        return int(load_env(ruta).get(key, str(default)))
    except (TypeError, ValueError):
        return default


def get_float(ruta: str | None, key: str, default: float) -> float:
    try:
        return float(load_env(ruta).get(key, str(default)))
    except (TypeError, ValueError):
        return default


def get_bool(ruta: str | None, key: str, default: bool) -> bool:
    """Lee un booleano del `.env` (acepta 1/0, true/false, yes/no, on/off, si/no)."""
    raw = load_env(ruta).get(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "si", "sí")


# ---------------------------------------------------------------------------
# Preferencia explícita por proceso para la familia RF_RESCUE (V4/S01)
# ---------------------------------------------------------------------------
# Los flags de rescate deben poder apagarse desde la unit de systemd
# (`Environment=RF_RESCUE=0`) aunque `.env` diga lo contrario. Precedencia:
#   entorno de proceso > `.env` > default.
# Solo se aplica a la familia RF_RESCUE (no se cambia el comportamiento del
# resto de flags booleanos del proyecto).
#
# Política explícita para valores inválidos: un valor presente pero no
# parseable NO cae a una fuente inferior ni se interpreta como False/0
# silenciosamente; se aplica el `default` y se marca `valid=False` en el
# informe de flags efectivos.
#
# Los valores vacíos o solo espacios se consideran ausentes (siguen la cadena
# de precedencia normal).

_TRUE_BOOL = frozenset({"1", "true", "yes", "on", "si", "sí"})
_FALSE_BOOL = frozenset({"0", "false", "no", "off"})


def lookup_pref(ruta: str | None, key: str) -> tuple[str | None, str]:
    """Devuelve ``(valor_crudo, fuente)`` con precedencia entorno > .env.

    Fuentes: ``"environ"``, ``"dotenv"`` o ``"default"`` (ausente/vacío).
    """
    raw = os.environ.get(key)
    if raw is not None and str(raw).strip() != "":
        return str(raw), "environ"
    dot = load_env(ruta).get(key)
    if dot is not None and str(dot).strip() != "":
        return str(dot), "dotenv"
    return None, "default"


def _parse_bool(raw: str) -> bool | None:
    token = str(raw).strip().lower()
    if token in _TRUE_BOOL:
        return True
    if token in _FALSE_BOOL:
        return False
    return None


def _parse_int(raw: str) -> int | None:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value != value or abs(value) == float("inf"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_float(raw: str) -> float | None:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value != value or abs(value) == float("inf"):
        return None
    return value


_PARSERS = {
    "bool": (_parse_bool, bool),
    "int": (_parse_int, int),
    "float": (_parse_float, float),
}


def resolve_pref(ruta: str | None, key: str, kind: str,
                 default) -> tuple[object, str, bool]:
    """Resuelve un flag con precedencia entorno > .env > default.

    Devuelve ``(valor, fuente, valido)``. Si hay un valor presente pero
    inválido, devuelve ``(default, "default", False)``.
    """
    parser, caster = _PARSERS[kind]
    raw, source = lookup_pref(ruta, key)
    if raw is None:
        return caster(default), "default", True
    parsed = parser(raw)
    if parsed is None:
        return caster(default), "default", False
    return caster(parsed), source, True


def get_bool_pref(ruta: str | None, key: str, default: bool) -> bool:
    return bool(resolve_pref(ruta, key, "bool", default)[0])


def get_int_pref(ruta: str | None, key: str, default: int) -> int:
    return int(resolve_pref(ruta, key, "int", default)[0])


def get_float_pref(ruta: str | None, key: str, default: float) -> float:
    return float(resolve_pref(ruta, key, "float", default)[0])


def describe_pref(ruta: str | None, key: str, kind: str,
                  default) -> dict:
    """Informe compacto de un flag efectivo (valor + fuente, sin secretos)."""
    value, source, valid = resolve_pref(ruta, key, kind, default)
    entry = {"value": value, "source": source}
    if not valid:
        entry["invalid"] = True
    return entry
