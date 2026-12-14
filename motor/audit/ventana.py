"""Ventana temporal y filtros para las auditorías del stream (solo lectura).

Las auditorías mezclaban contadores desde el último arranque, el ledger de
varias generaciones y clips de días distintos, y eso producía cifras de recall
imposibles (p. ej. >1) que escondían las pérdidas reales. Este módulo concentra
el parseo de `--since`/`--until` y las comparaciones para que `embudo_pases`,
`oraculo_pases` y `medir_captura` apliquen EXACTAMENTE el mismo criterio.

Formatos aceptados (`parse_instante`):
  - epoch numérico (segundos o milisegundos > 1e11);
  - `-6h`, `-30m`, `-2d` (relativo a `ahora`);
  - `hoy` / `today` (medianoche local de hoy);
  - `YYYY-MM-DD`, `YYYY-MM-DD HH:MM[:SS]`, `YYYY-MM-DDTHH:MM[:SS]`;
  - vacío / `None` => sin límite.
"""
from __future__ import annotations

import datetime as _dt
import re
import time

_REL = re.compile(r"^-\s*(\d+(?:\.\d+)?)\s*([smhd])$", re.IGNORECASE)


def parse_instante(texto, *, ahora: float | None = None) -> float | None:
    """Convierte un límite temporal a epoch (float) o `None` si no hay límite."""
    if texto is None:
        return None
    if isinstance(texto, (int, float)):
        valor = float(texto)
        return valor / 1000.0 if valor > 1e11 else valor
    raw = str(texto).strip()
    if not raw:
        return None
    ahora = time.time() if ahora is None else float(ahora)
    m = _REL.match(raw)
    if m:
        n = float(m.group(1))
        unidad = m.group(2).lower()
        segundos = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unidad]
        return ahora - n * segundos
    baja = raw.lower()
    if baja in ("hoy", "today"):
        return _dt.datetime.fromtimestamp(ahora).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
    try:
        return float(raw)
    except ValueError:
        pass
    normal = raw.replace("T", " ").replace("Z", "")
    try:
        return _dt.datetime.fromisoformat(normal).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return _dt.datetime.strptime(normal.split(".")[0], fmt).timestamp()
        except ValueError:
            continue
    raise ValueError(f"fecha/hora no reconocida: {texto!r}")


def ts_de(registro: dict, *claves: str) -> float | None:
    """Primer timestamp numérico utilizable de `registro` (o `None`)."""
    if not isinstance(registro, dict):
        return None
    for clave in claves:
        valor = registro.get(clave)
        if valor is None or valor == "":
            continue
        try:
            if isinstance(valor, str):
                return parse_instante(valor)
            v = float(valor)
        except (TypeError, ValueError):
            continue
        if v > 1e11:
            v = v / 1000.0
        return v
    return None


def en_ventana(ts: float | None, since: float | None = None,
               until: float | None = None) -> bool:
    """¿`ts` cae en `[since, until]`?

    Un registro sin timestamp se conserva: los ledgers antiguos no lo traían y
    descartarlos en silencio ocultaría publicaciones reales. El aviso de
    cobertura está en el propio informe (`sin_ts`).
    """
    if since is None and until is None:
        return True
    if ts is None:
        return True
    if since is not None and ts < since:
        return False
    if until is not None and ts > until:
        return False
    return True


def coincide_generacion(registro: dict, generation: str | None) -> bool:
    """Filtro por generación (sin generación pedida, se conserva todo)."""
    if not generation:
        return True
    if not isinstance(registro, dict):
        return False
    return str(registro.get("generation") or "") == str(generation)


def coincide_camara(registro: dict, camera: str | None, *, clave: str = "camera_id") -> bool:
    """Filtro por cámara (acepta una o varias separadas por coma)."""
    if not camera:
        return True
    quiero = {c.strip() for c in str(camera).split(",") if c.strip()}
    if not quiero:
        return True
    cam = registro.get(clave) if isinstance(registro, dict) else None
    if cam is None and isinstance(registro, dict):
        cam = registro.get("_camera")
    return str(cam if cam is not None else "") in quiero
