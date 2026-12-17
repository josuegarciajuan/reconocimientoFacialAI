#!/usr/bin/env python3
"""Banco de evaluación de captura facial V3 (F0) — sin datos reales en git.

Define, valida, agrega y divide el banco de **≥ 500 pasos anotados** con el
que se comparará la captura antes/después de V3. El banco real vive fuera del
repositorio (se pasa por ``--banco``); este módulo solo contiene la herramienta
y la plantilla de esquema. **Nunca** se guardan identidades personales: la
anotación es por cámara/intervalo y evaluación manual de identificabilidad.

Campos de un paso (JSON o JSONL)::

    {
      "id": "paso-0001",
      "camera_id": "14",
      "local_id": 1,
      "inicio": 1797520106.0,
      "fin": 1797520118.0,
      "personas": 1,
      "rostros_visibles": 1,
      "rostro_px": 48,
      "iluminacion": "media",          # buena|media|baja|contraluz|nocturna|ir
      "identificable": "si",           # si|no|dudosa (evaluación manual)
      "distancia": "cercana",          # cercana|lejana (opcional)
      "velocidad": "normal",           # lenta|normal|rapida (opcional)
      "grupo": false,                  # >=2 personas (opcional)
      "rostro_parcial": false,         # (opcional)
      "sin_rostro": false,             # escena sin rostro visible (opcional)
      "movimiento_sin_persona": false  # movimiento sin persona (opcional)
    }

La división **ajuste vs validación** es reproducible: se ordena por clave
canónica y se asigna por hash estable (semilla incluida), sin depender del
orden de entrada.

Ejemplos:
    python3 -m motor.audit.capture_benchmark --plantilla /tmp/opencode/banco_plantilla.json
    python3 -m motor.audit.capture_benchmark --banco /ruta/banco.jsonl --validar --split --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

VERSION = 1
MIN_PASOS = 500
CAMARAS_REQUERIDAS = 42

ILUMINACIONES = ("buena", "media", "baja", "contraluz", "nocturna", "ir")
IDENTIFICABLES = ("si", "no", "dudosa")
DISTANCIAS = ("cercana", "lejana")
VELOCIDADES = ("lenta", "normal", "rapida")

CAMPOS_OBLIGATORIOS = (
    "id", "camera_id", "inicio", "fin", "personas", "rostros_visibles",
    "rostro_px", "iluminacion", "identificable",
)

#: Claves prohibidas en cualquier nivel (identidades personales / biometría).
CAMPOS_PROHIBIDOS = frozenset({
    "persona", "persona_id", "nombre", "nombres", "apellidos", "identidad",
    "identidades", "dni", "nif", "nie", "cod_interno", "embedding",
    "embeddings", "face_encoding", "encoding", "email", "telefono",
    "telefono_movil", "direccion", "pasaporte",
})

#: Escenarios que debe cubrir el banco (representación mínima).
ESCENARIOS = (
    "cercana", "lejana", "iluminacion", "grupo", "rapida", "lenta",
    "rostro_parcial", "sin_rostro", "movimiento_sin_persona",
)


# ---------------------------------------------------------------------------
# Instantes y tipos
# ---------------------------------------------------------------------------


def _instante(valor):
    """Epoch numérico o ISO-8601 → float epoch (UTC) o ``None``."""
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    if isinstance(valor, str):
        texto = valor.strip()
        if not texto:
            return None
        try:
            return float(texto)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _entero(valor):
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        return valor
    if isinstance(valor, float) and valor.is_integer():
        return int(valor)
    return None


def _numero(valor):
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    return None


def _bool(valor):
    return valor if isinstance(valor, bool) else None


# ---------------------------------------------------------------------------
# Validación
# ---------------------------------------------------------------------------


def _claves_prohibidas(obj, ruta: str = "") -> list[str]:
    hallazgos: list[str] = []
    if isinstance(obj, dict):
        for clave, valor in obj.items():
            nombre = str(clave).strip().lower()
            if nombre in CAMPOS_PROHIBIDOS:
                hallazgos.append(f"{ruta}{clave}" if ruta else str(clave))
            hallazgos += _claves_prohibidas(valor, f"{ruta}{clave}.")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            hallazgos += _claves_prohibidas(item, f"{ruta}{i}.")
    return hallazgos


def validar_paso(paso) -> list[str]:
    """Valida un paso anotado; devuelve la lista de errores (vacía = válido)."""
    errores: list[str] = []
    if not isinstance(paso, dict):
        return ["el paso no es un objeto"]

    prohibidas = _claves_prohibidas(paso)
    if prohibidas:
        errores.append(
            "campos de identidad personal prohibidos: " + ", ".join(prohibidas))

    for campo in CAMPOS_OBLIGATORIOS:
        if campo not in paso or paso.get(campo) in (None, ""):
            errores.append(f"falta campo obligatorio '{campo}'")

    pid = paso.get("id")
    if pid is not None and str(pid).strip() == "":
        errores.append("id vacío")

    cid = paso.get("camera_id")
    if cid is not None and str(cid).strip() == "":
        errores.append("camera_id vacío")

    inicio = _instante(paso.get("inicio")) if "inicio" in paso else None
    fin = _instante(paso.get("fin")) if "fin" in paso else None
    if "inicio" in paso and inicio is None:
        errores.append("inicio no es una fecha/epoch válido")
    if "fin" in paso and fin is None:
        errores.append("fin no es una fecha/epoch válido")
    if inicio is not None and fin is not None and fin <= inicio:
        errores.append("fin debe ser posterior a inicio")

    personas = _entero(paso.get("personas")) if "personas" in paso else None
    if "personas" in paso and (personas is None or personas < 0):
        errores.append("personas debe ser entero >= 0")

    rostros = _entero(paso.get("rostros_visibles")) \
        if "rostros_visibles" in paso else None
    if "rostros_visibles" in paso and (rostros is None or rostros < 0):
        errores.append("rostros_visibles debe ser entero >= 0")

    rostro_px = _numero(paso.get("rostro_px")) if "rostro_px" in paso else None
    if "rostro_px" in paso and (rostro_px is None or rostro_px < 0):
        errores.append("rostro_px debe ser número >= 0")

    if personas is not None and rostros is not None:
        if rostros > personas:
            errores.append("rostros_visibles no puede superar personas")
        if personas == 0 and rostros > 0:
            errores.append("sin personas no puede haber rostros visibles")
    if rostros is not None and rostro_px is not None:
        if rostros == 0 and rostro_px > 0:
            errores.append("rostro_px debe ser 0 si no hay rostros visibles")
        if rostros > 0 and rostro_px <= 0:
            errores.append("rostro_px debe ser > 0 si hay rostros visibles")

    iluminacion = paso.get("iluminacion")
    if "iluminacion" in paso and str(iluminacion) not in ILUMINACIONES:
        errores.append(
            f"iluminacion inválida (esperado: {', '.join(ILUMINACIONES)})")

    identificable = paso.get("identificable")
    if "identificable" in paso and str(identificable) not in IDENTIFICABLES:
        errores.append(
            f"identificable inválido (esperado: {', '.join(IDENTIFICABLES)})")
    if str(identificable) == "si" and rostros is not None and rostros == 0:
        errores.append("identificable=si requiere al menos un rostro visible")
    if rostros is not None and rostros == 0 and \
            str(identificable) == "si":
        errores.append("sin rostros visibles no puede ser identificable=si")

    for campo, validos in (("distancia", DISTANCIAS),
                           ("velocidad", VELOCIDADES)):
        if campo in paso and paso.get(campo) not in (None, ""):
            if str(paso.get(campo)) not in validos:
                errores.append(
                    f"{campo} inválido (esperado: {', '.join(validos)})")

    for campo in ("grupo", "rostro_parcial", "sin_rostro",
                  "movimiento_sin_persona"):
        if campo in paso and paso.get(campo) is not None and \
                _bool(paso.get(campo)) is None:
            errores.append(f"{campo} debe ser booleano")

    if _bool(paso.get("sin_rostro")) is True and \
            rostros is not None and rostros > 0:
        errores.append("sin_rostro=true pero hay rostros visibles")
    if _bool(paso.get("movimiento_sin_persona")) is True:
        if personas not in (0, None) or rostros not in (0, None):
            errores.append(
                "movimiento_sin_persona=true exige personas=0 y rostros=0")
    if _bool(paso.get("rostro_parcial")) is True and \
            rostros is not None and rostros == 0:
        errores.append("rostro_parcial=true exige algún rostro visible")
    if _bool(paso.get("grupo")) is True and \
            personas is not None and personas < 2:
        errores.append("grupo=true exige personas >= 2")

    return errores


def normalizar_paso(paso: dict) -> dict:
    """Paso limpio con tipos canónicos y solo campos conocidos (sin PII)."""
    inicio = _instante(paso.get("inicio"))
    fin = _instante(paso.get("fin"))
    out = {
        "id": str(paso.get("id")),
        "camera_id": str(paso.get("camera_id")),
        "local_id": str(paso.get("local_id") or ""),
        "inicio": inicio,
        "fin": fin,
        "intervalo_s": (round(fin - inicio, 3)
                        if inicio is not None and fin is not None else None),
        "personas": _entero(paso.get("personas")),
        "rostros_visibles": _entero(paso.get("rostros_visibles")),
        "rostro_px": _numero(paso.get("rostro_px")),
        "iluminacion": str(paso.get("iluminacion") or ""),
        "identificable": str(paso.get("identificable") or ""),
        "distancia": str(paso.get("distancia") or ""),
        "velocidad": str(paso.get("velocidad") or ""),
        "grupo": bool(paso.get("grupo") or False),
        "rostro_parcial": bool(paso.get("rostro_parcial") or False),
        "sin_rostro": bool(paso.get("sin_rostro") or False),
        "movimiento_sin_persona": bool(
            paso.get("movimiento_sin_persona") or False),
    }
    return out


def _percentil(valores: list[float], p: float):
    if not valores:
        return None
    orden = sorted(valores)
    if len(orden) == 1:
        return round(orden[0], 2)
    idx = int(round(p * (len(orden) - 1)))
    return round(orden[max(0, min(len(orden) - 1, idx))], 2)


def agregar_pasos(pasos: list[dict]) -> dict:
    """Agrega los pasos (global y por cámara) sin identidades personales."""
    normales = [normalizar_paso(p) for p in pasos if isinstance(p, dict)]
    return {
        "global": _agregar_lista(normales),
        "por_camara": _agrupar_por_camara(normales),
    }


def _agregar_lista(pasos: list[dict]) -> dict:
    n = len(pasos)
    lados = [p["rostro_px"] for p in pasos
             if isinstance(p.get("rostro_px"), (int, float))]
    duraciones = [p["intervalo_s"] for p in pasos
                  if isinstance(p.get("intervalo_s"), (int, float))]

    def _cuenta(clave):
        out: dict[str, int] = {}
        for p in pasos:
            v = p.get(clave)
            if v not in (None, ""):
                out[str(v)] = out.get(str(v), 0) + 1
        return out

    return {
        "pasos": n,
        "duracion_total_s": round(sum(duraciones), 2),
        "personas_total": sum(int(p.get("personas") or 0) for p in pasos),
        "rostros_total": sum(
            int(p.get("rostros_visibles") or 0) for p in pasos),
        "con_rostro": sum(1 for p in pasos
                          if int(p.get("rostros_visibles") or 0) > 0),
        "sin_rostro": sum(1 for p in pasos
                          if int(p.get("rostros_visibles") or 0) == 0),
        "identificable": _cuenta("identificable"),
        "iluminacion": _cuenta("iluminacion"),
        "distancia": _cuenta("distancia"),
        "velocidad": _cuenta("velocidad"),
        "grupo": sum(1 for p in pasos if p.get("grupo")),
        "rostro_parcial": sum(1 for p in pasos if p.get("rostro_parcial")),
        "movimiento_sin_persona": sum(
            1 for p in pasos if p.get("movimiento_sin_persona")),
        "rostro_px": {
            "min": min(lados) if lados else None,
            "p50": _percentil(lados, 0.5),
            "p90": _percentil(lados, 0.9),
            "max": max(lados) if lados else None,
        },
    }


def _agrupar_por_camara(pasos: list[dict]) -> dict[str, dict]:
    grupos: dict[str, list[dict]] = {}
    for p in pasos:
        grupos.setdefault(str(p.get("camera_id")), []).append(p)
    return {cid: _agregar_lista(grupos[cid])
            for cid in sorted(grupos, key=lambda c: (len(c), c))}


def _cobertura(pasos: list[dict]) -> dict:
    """Cuenta la representación exigida (escenarios y cámaras)."""
    normales = [normalizar_paso(p) for p in pasos if isinstance(p, dict)]
    cubre = {
        "cercana": sum(1 for p in normales if p["distancia"] == "cercana"),
        "lejana": sum(1 for p in normales if p["distancia"] == "lejana"),
        "iluminacion": len({p["iluminacion"] for p in normales
                            if p["iluminacion"]}),
        "grupo": sum(1 for p in normales if p["grupo"]),
        "rapida": sum(1 for p in normales if p["velocidad"] == "rapida"),
        "lenta": sum(1 for p in normales if p["velocidad"] == "lenta"),
        "rostro_parcial": sum(1 for p in normales if p["rostro_parcial"]),
        "sin_rostro": sum(1 for p in normales if p["sin_rostro"]),
        "movimiento_sin_persona": sum(
            1 for p in normales if p["movimiento_sin_persona"]),
    }
    faltan = [k for k in ESCENARIOS if not cubre.get(k)]
    camaras = sorted({p["camera_id"] for p in normales if p["camera_id"]},
                     key=lambda c: (len(c), c))
    return {
        "camaras_distintas": len(camaras),
        "camaras": camaras,
        "escenarios": cubre,
        "faltan": faltan,
    }


def validar_banco(pasos: list[dict], *, minimo: int = MIN_PASOS,
                  camaras_requeridas: int = CAMARAS_REQUERIDAS) -> dict:
    """Valida el banco completo y devuelve errores, agregados y requisitos."""
    errores: list[dict] = []
    validos: list[dict] = []
    vistos: dict[str, int] = {}
    duplicados: list[str] = []
    for i, paso in enumerate(pasos or []):
        errs = validar_paso(paso)
        if not errs:
            pid = str(paso.get("id"))
            vistos[pid] = vistos.get(pid, 0) + 1
            if vistos[pid] > 1:
                duplicados.append(pid)
                errs = [f"id duplicado '{pid}'"]
        if errs:
            errores.append({
                "indice": i,
                "id": str(paso.get("id")) if isinstance(paso, dict) else None,
                "errores": errs,
            })
        elif not duplicados or str(paso.get("id")) not in duplicados:
            validos.append(paso)
    cobertura = _cobertura(validos)
    cumple = {
        "min_pasos": len(validos) >= int(minimo),
        "camaras": cobertura["camaras_distintas"] >= int(camaras_requeridas),
        "representacion": not cobertura["faltan"],
    }
    return {
        "version": VERSION,
        "total": len(pasos or []),
        "validos": len(validos),
        "invalidos": len(errores),
        "errores": errores[:50],
        "duplicados": sorted(set(duplicados)),
        "cobertura": cobertura,
        "requisitos": {
            "min_pasos": minimo,
            "camaras_requeridas": camaras_requeridas,
            **cumple,
            "ok": all(cumple.values()) and not errores,
        },
        "agregado": agregar_pasos(validos),
    }


# ---------------------------------------------------------------------------
# Split ajuste / validación reproducible
# ---------------------------------------------------------------------------


def _clave_canonica(paso: dict) -> tuple:
    inicio = _instante(paso.get("inicio"))
    fin = _instante(paso.get("fin"))
    return (
        str(paso.get("camera_id") or ""),
        inicio if inicio is not None else 0.0,
        fin if fin is not None else 0.0,
        str(paso.get("id") or ""),
    )


def _es_validacion(paso: dict, semilla, frac: float) -> bool:
    cam, inicio, fin, pid = _clave_canonica(paso)
    material = f"{semilla}|{cam}|{inicio:.6f}|{fin:.6f}|{pid}".encode("utf-8")
    entero = int(hashlib.sha256(material).hexdigest()[:12], 16)
    return (entero / float(0xFFFFFFFFFFFF)) < frac


def construir_split(pasos: list[dict], *, validacion_frac: float = 0.3,
                    semilla=0) -> dict:
    """Divide en ajuste/validación de forma reproducible y sin solapamiento.

    Ordena por clave canónica y decide por hash estable; no depende del orden
    de entrada. Si la fracción dejara un lado vacío se reequilibra de forma
    determinista.
    """
    try:
        frac = float(validacion_frac)
    except (TypeError, ValueError):
        frac = 0.3
    frac = max(0.0, min(1.0, frac))
    validos = [p for p in (pasos or []) if isinstance(p, dict)]
    ordenados = sorted(validos, key=_clave_canonica)
    ajuste: list[dict] = []
    validacion: list[dict] = []
    for paso in ordenados:
        if _es_validacion(paso, semilla, frac):
            validacion.append(paso)
        else:
            ajuste.append(paso)
    if len(ordenados) >= 2:
        if not validacion and ajuste:
            validacion.append(ajuste.pop(len(ajuste) // 2))
        elif not ajuste and validacion:
            ajuste.append(validacion.pop(len(validacion) // 2))
    ids_ajuste = {str(p.get("id")) for p in ajuste}
    ids_valid = {str(p.get("id")) for p in validacion}
    resumen = {
        "ajuste": len(ajuste),
        "validacion": len(validacion),
        "total": len(ordenados),
        "solapamiento": sorted(ids_ajuste & ids_valid),
        "camaras_ajuste": sorted({str(p.get("camera_id")) for p in ajuste},
                                 key=lambda c: (len(c), c)),
        "camaras_validacion": sorted(
            {str(p.get("camera_id")) for p in validacion},
            key=lambda c: (len(c), c)),
    }
    return {
        "version": VERSION,
        "semilla": semilla,
        "validacion_frac": frac,
        "ajuste": ajuste,
        "validacion": validacion,
        "resumen": resumen,
    }


# ---------------------------------------------------------------------------
# Carga / plantilla / CLI
# ---------------------------------------------------------------------------


def cargar_banco(path: str) -> list[dict]:
    """Carga un banco JSON (lista/dict) o JSONL."""
    with open(path, encoding="utf-8") as fh:
        texto = fh.read()
    if not texto.strip():
        return []
    try:
        data = json.loads(texto)
    except json.JSONDecodeError:
        pasos = []
        for linea in texto.splitlines():
            linea = linea.strip()
            if not linea:
                continue
            try:
                obj = json.loads(linea)
            except json.JSONDecodeError as exc:
                raise ValueError(f"JSONL inválido: {exc}") from exc
            if isinstance(obj, dict):
                pasos.append(obj)
        return pasos
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for clave in ("pasos", "steps", "banco", "items"):
            if isinstance(data.get(clave), list):
                return data[clave]
        return []
    return []


def plantilla() -> dict:
    """Plantilla de esquema (sin datos reales)."""
    ejemplo = {
        "id": "paso-0001",
        "camera_id": "14",
        "local_id": 1,
        "inicio": 1797520106.0,
        "fin": 1797520118.0,
        "personas": 1,
        "rostros_visibles": 1,
        "rostro_px": 48,
        "iluminacion": "media",
        "identificable": "si",
        "distancia": "cercana",
        "velocidad": "normal",
        "grupo": False,
        "rostro_parcial": False,
        "sin_rostro": False,
        "movimiento_sin_persona": False,
    }
    return {
        "version": VERSION,
        "pasos": [],
        "requisitos": {
            "min_pasos": MIN_PASOS,
            "camaras": CAMARAS_REQUERIDAS,
            "iluminaciones": list(ILUMINACIONES),
            "identificable": list(IDENTIFICABLES),
            "distancias": list(DISTANCIAS),
            "velocidades": list(VELOCIDADES),
            "escenarios": list(ESCENARIOS),
            "campos_obligatorios": list(CAMPOS_OBLIGATORIOS),
            "campos_prohibidos": sorted(CAMPOS_PROHIBIDOS),
            "nota": "sin identidades personales; el banco real vive fuera de git",
        },
        "ejemplo": ejemplo,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--banco", default=None,
                    help="banco JSON/JSONL (fuera del repo)")
    ap.add_argument("--validar", action="store_true", help="valida el banco")
    ap.add_argument("--split", action="store_true",
                    help="añade la división ajuste/validación reproducible")
    ap.add_argument("--min-pasos", type=int, default=MIN_PASOS)
    ap.add_argument("--camaras-requeridas", type=int,
                    default=CAMARAS_REQUERIDAS)
    ap.add_argument("--validacion-frac", type=float, default=0.3)
    ap.add_argument("--semilla", default=0)
    ap.add_argument("--plantilla", default=None,
                    help="escribe la plantilla JSON en esta ruta")
    ap.add_argument("--forzar", action="store_true",
                    help="sobrescribe la plantilla si existe")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    args = ap.parse_args(argv)

    if args.plantilla:
        if os.path.exists(args.plantilla) and not args.forzar:
            print(f"error: {args.plantilla} existe (usa --forzar)",
                  file=sys.stderr)
            return 2
        tmp = args.plantilla + ".tmp"
        os.makedirs(os.path.dirname(os.path.abspath(args.plantilla)),
                    exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(plantilla(), fh, ensure_ascii=False, indent=1)
        os.replace(tmp, args.plantilla)
        print(f"plantilla escrita en {args.plantilla}")
        if not args.banco:
            return 0

    if not args.banco:
        esquema = plantilla()
        if args.json:
            print(json.dumps(esquema, ensure_ascii=False, indent=1))
        else:
            print("Banco de evaluación V3 (F0) — esquema")
            print(json.dumps(esquema["requisitos"], ensure_ascii=False,
                             indent=1))
            print("ejemplo de paso:")
            print(json.dumps(esquema["ejemplo"], ensure_ascii=False, indent=1))
        return 0

    try:
        pasos = cargar_banco(args.banco)
    except (OSError, ValueError) as exc:
        print(f"error cargando banco: {exc}", file=sys.stderr)
        return 1

    rep = validar_banco(pasos, minimo=args.min_pasos,
                        camaras_requeridas=args.camaras_requeridas)
    if args.split:
        parts = construir_split(pasos, validacion_frac=args.validacion_frac,
                                semilla=args.semilla)
        rep["split"] = {
            "resumen": parts["resumen"],
            "ajuste_ids": [str(p.get("id")) for p in parts["ajuste"]],
            "validacion_ids": [str(p.get("id")) for p in parts["validacion"]],
        }
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0
    print(f"banco: total={rep['total']} válidos={rep['validos']} "
          f"inválidos={rep['invalidos']}")
    print(f"requisitos: {rep['requisitos']}")
    print(f"cobertura: cámaras={rep['cobertura']['camaras_distintas']} "
          f"faltan={rep['cobertura']['faltan']}")
    if rep["errores"]:
        print("primeros errores:")
        for e in rep["errores"][:10]:
            print(f"  [{e['indice']}] {e.get('id')}: {'; '.join(e['errores'])}")
    if args.split:
        print(f"split: {rep['split']['resumen']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
