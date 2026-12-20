"""JSON estricto y canónico: sin NaN/Infinity, claves ordenadas, sin ejecutar código."""
from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, Mapping

from .errors import ContractError


def _reject_constant(name: str):
    raise ContractError(f"número no finito en JSON: {name}", "non_finite_number")


def dumps(obj: Any) -> str:
    try:
        return json.dumps(thaw(obj), sort_keys=True, separators=(",", ":"),
                          allow_nan=False, ensure_ascii=False)
    except ValueError as exc:  # allow_nan=False
        raise ContractError(f"valor no serializable: {exc}", "non_finite_number") from exc


def loads(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ContractError(f"JSON inválido: {exc}", "invalid_json") from exc


def freeze(v: Any) -> Any:
    if isinstance(v, Mapping):
        return MappingProxyType({str(k): freeze(x) for k, x in v.items()})
    if isinstance(v, (list, tuple)):
        return tuple(freeze(x) for x in v)
    return v


def thaw(v: Any) -> Any:
    if isinstance(v, Mapping):
        return {k: thaw(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [thaw(x) for x in v]
    return v
