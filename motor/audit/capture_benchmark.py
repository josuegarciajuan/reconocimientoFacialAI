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
import math
import os
import re
import sys
from datetime import datetime, timezone

VERSION = 2
MIN_PASOS = 500
CAMARAS_REQUERIDAS = 42

#: Metas V4/S03 por partición (pasos-persona / pasos anotados).
META_PASOS = {"diagnostico": 500, "ajuste": 2000, "validacion": 3000}
PARTICIONES = ("diagnostico", "ajuste", "validacion")
#: La validación independiente queda reservada solo para S15.
PARTICION_RESERVADA = "validacion"

ILUMINACIONES = ("buena", "media", "baja", "contraluz", "nocturna", "ir")
IDENTIFICABLES = ("si", "no", "dudosa")
DISTANCIAS = ("cercana", "lejana")
VELOCIDADES = ("lenta", "normal", "rapida")
DESENFOQUES = ("ninguno", "leve", "moderado", "severo", "desconocido")
VISIBILIDADES = ("completa", "parcial", "nuca", "oculta", "no_aplica")
ORIGENES_ETIQUETA = ("humano", "revision_humana")
#: La selección de intervalos NO puede depender de un disparo/detección.
ORIGENES_SELECCION = ("intervalo_continuo", "negativo_continuo")
ORIGENES_PROHIBIDOS = ("disparo", "deteccion", "detector", "sistema", "evento",
                       "auto", "automatico")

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
    # V4/S03: el manifiesto no guarda rutas, URLs ni credenciales reales.
    "ruta", "path", "ruta_video", "video_path", "url", "video_url", "rtsp",
    "host", "ip", "password", "passwd", "token", "api_key", "apikey",
    "secret", "client_secret", "private_key", "credencial", "credenciales",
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


# ---------------------------------------------------------------------------
# V4/S03 — manifiesto local autorizado, particiones y cobertura
# ---------------------------------------------------------------------------

_ID_OPACO = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")


def _id_opaco(valor) -> bool:
    """Id opaco: identificador corto sin rutas, URLs ni @ (no reversible)."""
    if not isinstance(valor, str):
        return False
    v = valor.strip()
    if not v or v != valor:
        return False
    if "://" in v or "/" in v or "\\" in v or "@" in v or " " in v:
        return False
    return bool(_ID_OPACO.match(v))


def _numero_finito(valor):
    if isinstance(valor, bool) or not isinstance(valor, (int, float)):
        return None
    v = float(valor)
    return v if math.isfinite(v) else None


def _validar_bbox(bbox, tamano=None) -> list[str]:
    """bbox nativo [x1,y1,x2,y2]; si hay tamaño nativo, debe estar dentro."""
    errores: list[str] = []
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return ["bbox debe ser [x1, y1, x2, y2]"]
    vals = []
    for v in bbox:
        n = _numero_finito(v)
        if n is None:
            return ["bbox contiene valores no numéricos"]
        vals.append(n)
    x1, y1, x2, y2 = vals
    if x2 <= x1 or y2 <= y1:
        errores.append("bbox debe tener x2>x1 e y2>y1")
    if tamano:
        ancho, alto = tamano
        if ancho and alto and ancho > 0 and alto > 0:
            if x1 < 0 or y1 < 0 or x2 > ancho or y2 > alto:
                errores.append("bbox fuera del tamaño nativo")
    return errores


def _validar_trayectoria(tray, tamano=None) -> list[str]:
    errores: list[str] = []
    if not isinstance(tray, list) or not tray:
        return ["trayectoria debe ser una lista no vacía"]
    for i, p in enumerate(tray):
        if not isinstance(p, dict):
            errores.append(f"trayectoria[{i}] no es objeto")
            continue
        ts = _numero_finito(p.get("ts"))
        if ts is None:
            errores.append(f"trayectoria[{i}].ts inválido")
        errores += [f"trayectoria[{i}]: {e}"
                    for e in _validar_bbox(p.get("bbox"), tamano)]
    return errores


def _referencia(paso, tamano=None) -> list[str]:
    """Valida la caja o trayectoria de referencia (si hay rostros visibles)."""
    ref = paso.get("referencia")
    errores: list[str] = []
    if not isinstance(ref, dict):
        return ["falta/referencia inválida (bbox o trayectoria)"]
    tiene_bbox = "bbox" in ref and ref.get("bbox") is not None
    tiene_tray = "trayectoria" in ref and ref.get("trayectoria") is not None
    if not tiene_bbox and not tiene_tray:
        return ["referencia debe incluir bbox o trayectoria"]
    if tiene_bbox:
        errores += ["referencia." + e for e in _validar_bbox(ref.get("bbox"),
                                                             tamano)]
    if tiene_tray:
        errores += ["referencia." + e for e in _validar_trayectoria(
            ref.get("trayectoria"), tamano)]
    return errores


def _validar_tamano_nativo(valor) -> tuple[list[str], tuple | None]:
    if not isinstance(valor, dict):
        return ["tamano_nativo debe ser {ancho, alto}"], None
    w = _entero(valor.get("ancho"))
    h = _entero(valor.get("alto"))
    errores = []
    if w is None or w <= 0:
        errores.append("tamano_nativo.ancho debe ser entero > 0")
    if h is None or h <= 0:
        errores.append("tamano_nativo.alto debe ser entero > 0")
    tamano = (w, h) if w and h and w > 0 and h > 0 else None
    return errores, tamano


def _validar_anotaciones(paso, tamano=None) -> list[str]:
    """Valida anotaciones por persona-paso (grupos, una foto por persona)."""
    anots = paso.get("anotaciones")
    errores: list[str] = []
    if anots is None:
        return errores
    if not isinstance(anots, list):
        return ["anotaciones debe ser una lista"]
    vistos_pid: set[str] = set()
    fotos: dict[str, str] = {}
    for i, a in enumerate(anots):
        if not isinstance(a, dict):
            errores.append(f"anotaciones[{i}] no es objeto")
            continue
        pid = a.get("persona_paso_id")
        if not _id_opaco(pid if isinstance(pid, str) else str(pid or "")):
            errores.append(f"anotaciones[{i}].persona_paso_id inválido")
        elif str(pid) in vistos_pid:
            errores.append(f"anotaciones[{i}].persona_paso_id duplicado")
        else:
            vistos_pid.add(str(pid))
        vis = a.get("visibilidad")
        if vis is not None and str(vis) not in VISIBILIDADES:
            errores.append(f"anotaciones[{i}].visibilidad inválida")
        if a.get("bbox") is not None:
            errores += [f"anotaciones[{i}]: {e}"
                        for e in _validar_bbox(a.get("bbox"), tamano)]
        if a.get("trayectoria") is not None:
            errores += [f"anotaciones[{i}]: {e}"
                        for e in _validar_trayectoria(a.get("trayectoria"),
                                                      tamano)]
        if a.get("bbox") is None and a.get("trayectoria") is None and \
                str(vis or "") not in ("nuca", "oculta", "no_aplica"):
            errores.append(
                f"anotaciones[{i}] requiere bbox o trayectoria si hay rostro")
        fr = a.get("foto_ref_id")
        if fr is not None and fr != "":
            if not _id_opaco(str(fr)):
                errores.append(f"anotaciones[{i}].foto_ref_id inválido")
            else:
                if str(fr) in fotos:
                    errores.append(
                        "una foto no puede cubrir dos personas de un grupo: "
                        f"foto_ref_id '{fr}' repetido en el paso")
                fotos[str(fr)] = str(pid)
        if a.get("identificable") is not None and \
                str(a.get("identificable")) not in IDENTIFICABLES:
            errores.append(f"anotaciones[{i}].identificable inválido")
    if paso.get("grupo") is True and len(anots) < 2:
        errores.append("grupo=true exige al menos 2 anotaciones por persona")
    return errores


def validar_paso_s03(paso) -> list[str]:
    """Valida un paso del manifiesto V4/S03 (superset compatible de v1)."""
    errores = list(validar_paso(paso))
    if not isinstance(paso, dict):
        return errores

    for campo in ("video_id",):
        if not _id_opaco(paso.get(campo)):
            errores.append(f"{campo} debe ser un id opaco (sin rutas/URLs)")
    if not _id_opaco(str(paso.get("id") or "")):
        errores.append("id debe ser un id opaco (sin rutas/URLs)")

    tam_errores, tamano = _validar_tamano_nativo(paso.get("tamano_nativo"))
    errores += tam_errores

    if str(paso.get("desenfoque") or "") not in DESENFOQUES:
        errores.append(
            f"desenfoque inválido (esperado: {', '.join(DESENFOQUES)})")

    origen_sel = str(paso.get("origen_seleccion") or "")
    if origen_sel in ORIGENES_PROHIBIDOS or origen_sel not in ORIGENES_SELECCION:
        errores.append(
            "origen_seleccion debe ser independiente del disparo "
            f"({', '.join(ORIGENES_SELECCION)})")

    origen_etq = str(paso.get("origen_etiqueta") or "")
    if origen_etq in ORIGENES_PROHIBIDOS or origen_etq not in ORIGENES_ETIQUETA:
        errores.append(
            "origen_etiqueta debe ser humano/revision_humana; la salida del "
            "detector no es verdad de referencia")

    rostros = _entero(paso.get("rostros_visibles"))
    if rostros is not None and rostros > 0:
        vis = paso.get("visibilidad")
        if str(vis or "") not in VISIBILIDADES:
            errores.append(
                f"visibilidad inválida (esperado: {', '.join(VISIBILIDADES)})")
        errores += _referencia(paso, tamano)
    elif rostros == 0:
        if paso.get("referencia") not in (None, {}, []):
            errores.append("un paso sin rostros visibles no lleva referencia")

    particion = paso.get("particion")
    if particion not in (None, "") and str(particion) not in PARTICIONES:
        errores.append(
            f"particion inválida (esperado: {', '.join(PARTICIONES)})")

    if "pista_id" in paso and paso.get("pista_id") not in (None, ""):
        if not _id_opaco(str(paso.get("pista_id"))):
            errores.append("pista_id debe ser un id opaco")

    errores += _validar_anotaciones(paso, tamano)
    return errores


def wilson_ci(k: int, n: int, z: float = 1.96):
    """Intervalo de confianza 95 % de Wilson para una proporción (k/n)."""
    if n is None or n <= 0 or k is None:
        return None
    if k < 0 or k > n:
        return None
    p = float(k) / float(n)
    z2 = float(z) * float(z)
    den = 1.0 + z2 / n
    centro = (p + z2 / (2.0 * n)) / den
    margen = (z / den) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return {
        "p": round(p, 6),
        "lim_inf": round(max(0.0, centro - margen), 6),
        "lim_sup": round(min(1.0, centro + margen), 6),
    }


def _iter_personas_paso(paso: dict):
    """Devuelve anotaciones por persona-paso (o una pseudo-anotación)."""
    anots = paso.get("anotaciones")
    if isinstance(anots, list) and anots:
        for a in anots:
            if isinstance(a, dict):
                yield a
        return
    yield {
        "persona_paso_id": str(paso.get("id") or ""),
        "visibilidad": paso.get("visibilidad"),
        "rostro_px": paso.get("rostro_px"),
        "identificable": paso.get("identificable"),
        "captura_valida": paso.get("captura_valida"),
        "disparo_sistema": paso.get("disparo_sistema"),
        "origen_seleccion": paso.get("origen_seleccion"),
    }


def cobertura_facial(pasos: list[dict]) -> dict:
    """Cobertura facial M3 con n e IC95 Wilson, global y por estrato.

    Denominador: pasos-persona etiquetados con cara visible (visibilidad
    completa/parcial; si no hay campo de visibilidad, rostros_visibles>0).
    Numerador: aquellos con ``captura_valida=True``. Un valor ausente/None NO
    cuenta como acierto (queda en ``sin_evaluar``).
    """
    global_k = global_n = sin_eval = sin_disp = 0
    por_cam: dict[str, list[int]] = {}
    por_local: dict[str, list[int]] = {}
    por_part: dict[str, list[int]] = {}

    def _suma(d, clave):
        if clave not in d:
            d[clave] = [0, 0, 0]  # k, n, sin_evaluar
        return d[clave]

    for paso in pasos or []:
        if not isinstance(paso, dict):
            continue
        cam = str(paso.get("camera_id") or "")
        local = str(paso.get("local_id") or "")
        part = str(paso.get("particion") or "")
        for a in _iter_personas_paso(paso):
            vis = a.get("visibilidad")
            if vis is not None:
                visible = str(vis) in ("completa", "parcial")
            else:
                rostros = _entero(paso.get("rostros_visibles"))
                visible = bool(rostros and rostros > 0)
            if not visible:
                continue
            if a.get("disparo_sistema") is False or (
                    a.get("origen_seleccion") == "intervalo_continuo"
                    and paso.get("disparo_sistema") is False):
                sin_disp += 1
            cv = a.get("captura_valida")
            if cv is None:
                sin_eval += 1
                estado = 2
            elif bool(cv):
                estado = 0
            else:
                estado = 1
            for d, clave in ((por_cam, cam), (por_local, local),
                             (por_part, part)):
                arr = _suma(d, clave)
                if estado == 0:
                    arr[0] += 1
                    arr[1] += 1
                elif estado == 1:
                    arr[1] += 1
                else:
                    arr[1] += 1
                    arr[2] += 1
            if estado == 0:
                global_k += 1
                global_n += 1
            else:
                global_n += 1

    def _bloque(k, n, se):
        return {
            "k": k, "n": n, "tasa": (round(k / n, 6) if n else None),
            "ic95": wilson_ci(k, n), "sin_evaluar": se,
        }

    def _estratos(d):
        return {c: _bloque(*v) for c, v in sorted(d.items()) if c != ""}

    return {
        "global": _bloque(global_k, global_n, sin_eval),
        "por_camara": _estratos(por_cam),
        "por_local": _estratos(por_local),
        "por_particion": _estratos(por_part),
        "personas_visibles_sin_disparo": sin_disp,
        "nota": ("sin captura_valida no se imputa éxito; la validez debe "
                 "definirse con reglas existentes congeladas y revisión humana"),
    }


def detectar_solapamientos(pasos: list[dict]) -> list[dict]:
    """Pares de pasos de la misma cámara/local con intervalos solapados."""
    validos = [p for p in (pasos or []) if isinstance(p, dict)]
    out: list[dict] = []
    for i in range(len(validos)):
        a = validos[i]
        ia = _instante(a.get("inicio"))
        fa = _instante(a.get("fin"))
        if ia is None or fa is None:
            continue
        for j in range(i + 1, len(validos)):
            b = validos[j]
            if (str(a.get("camera_id")) != str(b.get("camera_id")) or
                    str(a.get("local_id") or "") != str(b.get("local_id") or "")):
                continue
            ib = _instante(b.get("inicio"))
            fb = _instante(b.get("fin"))
            if ib is None or fb is None:
                continue
            if max(ia, ib) < min(fa, fb):
                out.append({
                    "a": str(a.get("id")), "b": str(b.get("id")),
                    "camera_id": str(a.get("camera_id")),
                    "local_id": str(a.get("local_id") or ""),
                    "particion_a": a.get("particion"),
                    "particion_b": b.get("particion"),
                })
    return out


def _dia_utc(instante_float) -> str:
    if instante_float is None:
        return ""
    try:
        return datetime.fromtimestamp(float(instante_float), tz=timezone.utc
                                      ).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _unidades_agrupacion(pasos: list[dict]) -> list[list[int]]:
    """Componentes conectados por vídeo, pista y día+cámara+local.

    Mantener vídeos/días/recorridos completos en una sola partición evita fuga
    entre ajuste y validación.
    """
    n = len(pasos)
    padre = list(range(n))

    def find(x):
        while padre[x] != x:
            padre[x] = padre[padre[x]]
            x = padre[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            padre[rb] = ra

    claves: dict[tuple, int] = {}
    for i, p in enumerate(pasos):
        if not isinstance(p, dict):
            continue
        inicio = _instante(p.get("inicio"))
        claves_a = []
        vid = p.get("video_id")
        if vid:
            claves_a.append(("video", str(vid)))
        pista = p.get("pista_id")
        if pista:
            claves_a.append(("pista", str(pista)))
        dia = _dia_utc(inicio)
        if dia:
            claves_a.append(("dia", str(p.get("local_id") or ""),
                             str(p.get("camera_id") or ""), dia))
        for k in claves_a:
            if k in claves:
                union(i, claves[k])
            else:
                claves[k] = i
    comps: dict[int, list[int]] = {}
    for i in range(n):
        comps.setdefault(find(i), []).append(i)
    return [sorted(v) for v in comps.values()]


def _clave_unidad(pasos, indices) -> str:
    ks = sorted(_clave_canonica(pasos[i]) for i in indices
                if isinstance(pasos[i], dict))
    return "|".join(f"{c}:{i:.6f}:{f:.6f}:{pid}" for c, i, f, pid in ks)


def asignar_particiones(pasos: list[dict], *, semilla=0,
                        fracciones: dict | None = None) -> dict:
    """Asigna particiones deterministas sin partir vídeo/día/recorrido."""
    lista = [p for p in (pasos or []) if isinstance(p, dict)]
    if fracciones is None:
        total_meta = float(sum(META_PASOS.values()))
        fracciones = {k: v / total_meta for k, v in META_PASOS.items()}
    orden_part = list(PARTICIONES)
    # Normalizar fracciones.
    acumulado = []
    acc = 0.0
    for k in orden_part:
        acc += max(0.0, float(fracciones.get(k, 0.0)))
        acumulado.append((k, acc))
    if acc <= 0:
        acumulado = [("ajuste", 1.0)]

    comps = _unidades_agrupacion(lista)
    unidades = []
    for idxs in comps:
        clave = _clave_unidad(lista, idxs)
        material = f"{semilla}|{clave}".encode("utf-8")
        h = int(hashlib.sha256(material).hexdigest()[:16], 16)
        u = (h % 10_000_000) / 10_000_000.0 * (acumulado[-1][1] or 1.0)
        destino = acumulado[-1][0]
        for nombre, lim in acumulado:
            if u <= lim:
                destino = nombre
                break
        unidades.append((clave, idxs, destino))
    unidades.sort(key=lambda t: t[0])

    # Reequilibrar deterministamente si alguna partición quedó vacía.
    presentes = {d for _, _, d in unidades}
    if len(unidades) >= len(orden_part):
        for nombre in orden_part:
            if nombre in presentes:
                continue
            # Mover la unidad más pequeña de la partición más poblada.
            conteo: dict[str, int] = {}
            for _, _, d in unidades:
                conteo[d] = conteo.get(d, 0) + 1
            origen = max(orden_part, key=lambda d: conteo.get(d, 0))
            donantes = [u for u in unidades if u[2] == origen]
            if len(donantes) <= 1:
                continue
            donantes.sort(key=lambda t: (len(t[1]), t[0]))
            elegida = donantes[0]
            unidades = [(c, i, nombre if (c == elegida[0] and i == elegida[1])
                         else d) for c, i, d in unidades]
            presentes = {d for _, _, d in unidades}

    salida = {k: [] for k in orden_part}
    asignacion = {}
    for clave, idxs, dest in unidades:
        for i in idxs:
            salida[dest].append(lista[i])
            asignacion[str(lista[i].get("id"))] = dest
    resumen = {
        "total": len(lista),
        "unidades": len(unidades),
        "conteo": {k: len(v) for k, v in salida.items()},
        "metas": dict(META_PASOS),
        "cumple_metas": {k: len(salida.get(k, [])) >= META_PASOS[k]
                         for k in orden_part},
    }
    return {
        "version": VERSION,
        "semilla": semilla,
        "fracciones": {k: fracciones.get(k, 0.0) for k in orden_part},
        "particiones": salida,
        "asignacion": asignacion,
        "resumen": resumen,
    }


def construir_split_v2(pasos: list[dict], *, semilla=0,
                       fracciones: dict | None = None) -> dict:
    """Alias explícito V4/S03 del reparto diagnóstico/ajuste/validación."""
    rep = asignar_particiones(pasos, semilla=semilla, fracciones=fracciones)
    rep["fuga"] = detectar_fuga_particiones(pasos, rep["asignacion"])
    return rep


def detectar_fuga_particiones(pasos: list[dict],
                              asignacion: dict | None = None) -> list[dict]:
    """Detecta vídeo/día/pista compartidos entre particiones distintas."""
    lista = [p for p in (pasos or []) if isinstance(p, dict)]
    if asignacion is None:
        asignacion = {str(p.get("id")): p.get("particion") for p in lista}
    comps = _unidades_agrupacion(lista)
    fugas = []
    for idxs in comps:
        partes = set()
        for i in idxs:
            p = lista[i]
            dest = asignacion.get(str(p.get("id")), p.get("particion"))
            if dest:
                partes.add(str(dest))
        if len(partes) > 1:
            fugas.append({
                "ids": sorted(str(lista[i].get("id")) for i in idxs),
                "particiones": sorted(partes),
            })
    return fugas


def validar_banco_s03(pasos: list[dict], *,
                      camaras_esperadas: list | None = None,
                      camaras_requeridas: int = CAMARAS_REQUERIDAS,
                      semilla: int = 0) -> dict:
    """Valida el manifiesto autorizado V4/S03 y su partición anti-fuga."""
    lista = [p for p in (pasos or []) if isinstance(p, dict)]
    errores: list[dict] = []
    validos: list[dict] = []
    vistos_id: dict[str, int] = {}
    vistos_intervalo: dict[tuple, str] = {}
    fotos_global: dict[str, str] = {}
    for i, paso in enumerate(pasos or []):
        errs = list(validar_paso_s03(paso))
        if isinstance(paso, dict):
            pid = str(paso.get("id"))
            vistos_id[pid] = vistos_id.get(pid, 0) + 1
            if vistos_id[pid] > 1:
                errs.append(f"id duplicado '{pid}'")
            inicio = _instante(paso.get("inicio"))
            fin = _instante(paso.get("fin"))
            clave_int = (str(paso.get("video_id")), str(paso.get("camera_id")),
                         str(paso.get("local_id") or ""), inicio, fin)
            if all(v is not None for v in clave_int):
                if clave_int in vistos_intervalo:
                    errs.append(
                        "intervalo duplicado en el mismo vídeo/cámara que "
                        f"'{vistos_intervalo[clave_int]}'")
                else:
                    vistos_intervalo[clave_int] = pid
            for a in paso.get("anotaciones") or []:
                if isinstance(a, dict) and a.get("foto_ref_id"):
                    fr = str(a.get("foto_ref_id"))
                    prev = fotos_global.get(fr)
                    if prev and prev != pid:
                        errs.append(
                            "foto_ref_id usado en pasos distintos (una foto "
                            f"no puede cubrir dos personas): '{fr}'")
                    fotos_global.setdefault(fr, pid)
        if errs:
            errores.append({
                "indice": i,
                "id": str(paso.get("id")) if isinstance(paso, dict) else None,
                "errores": errs,
            })
        else:
            validos.append(paso)

    # Partición: calcular y comprobar consistencia/fuga.
    asignado = asignar_particiones(validos, semilla=semilla)
    asignacion = asignado["asignacion"]
    destinos = {}
    for paso in validos:
        pid = str(paso.get("id"))
        exp = paso.get("particion")
        destinos[pid] = str(exp) if exp not in (None, "") else asignacion.get(pid)
    fuga = detectar_fuga_particiones(validos, destinos)
    for paso in validos:
        pid = str(paso.get("id"))
        exp = paso.get("particion")
        calc = asignacion.get(pid)
        if exp not in (None, "") and str(exp) != str(calc):
            errores.append({
                "indice": None, "id": pid,
                "errores": [
                    f"particion explícita '{exp}' no coincide con la "
                    f"asignación anti-fuga '{calc}'"],
            })
    for f in fuga:
        errores.append({"indice": None, "id": ",".join(f["ids"][:5]),
                        "errores": ["fuga entre particiones: vídeo/día/pista "
                                    "compartido"]})

    cobertura = _cobertura(validos)
    solapamientos = detectar_solapamientos(validos)
    dudosas = [str(p.get("id")) for p in validos
               if str(p.get("identificable")) == "dudosa" or
               bool(p.get("etiqueta_dudosa"))]
    camaras = cobertura["camaras"]
    presentes = set(str(c) for c in camaras)
    presentes_local = {f"{p.get('local_id')}:{p.get('camera_id')}"
                       for p in validos if p.get("camera_id") is not None}
    esperadas = []
    if camaras_esperadas:
        esperadas = sorted({str(c) for c in camaras_esperadas},
                           key=lambda c: (len(c), c))
    ausentes = [c for c in esperadas
                if c not in presentes and c not in presentes_local]
    solo_negativas = sorted(
        {str(p.get("camera_id")) for p in validos} -
        {str(p.get("camera_id")) for p in validos
         if (_entero(p.get("rostros_visibles")) or 0) > 0},
        key=lambda c: (len(c), c))
    sin_disparo = sum(1 for p in validos if p.get("disparo_sistema") is False)
    conteo_part = {k: len(v) for k, v in asignado["particiones"].items()}
    metas = {k: {"meta": META_PASOS[k], "actual": conteo_part.get(k, 0),
                 "cumple": conteo_part.get(k, 0) >= META_PASOS[k]}
             for k in PARTICIONES}
    cumple = {
        "camaras": len(camaras) >= int(camaras_requeridas),
        "camaras_esperadas": not ausentes if esperadas else True,
        "representacion": not cobertura["faltan"],
        "sin_fuga": not fuga,
    }
    return {
        "version": VERSION,
        "total": len(pasos or []),
        "validos": len(validos),
        "invalidos": len([e for e in errores if e["indice"] is not None]),
        "errores": errores[:50],
        "fuga": fuga,
        "solapamientos": solapamientos[:100],
        "duplicados": sorted(k for k, v in vistos_id.items() if v > 1),
        "dudosas": dudosas[:100],
        "n_dudosas": len(dudosas),
        "camaras_esperadas": esperadas,
        "camaras_ausentes": ausentes,
        "camaras_solo_negativas": solo_negativas,
        "pasos_sin_disparo_sistema": sin_disparo,
        "pasos_negativos": sum(1 for p in validos
                               if (_entero(p.get("rostros_visibles")) or 0) == 0),
        "cobertura": cobertura,
        "cobertura_facial": cobertura_facial(validos),
        "particiones": {
            "conteo": conteo_part,
            "metas": metas,
            "asignacion": asignacion,
            "unidades": asignado["resumen"]["unidades"],
            "semilla": semilla,
        },
        "requisitos": {
            "camaras_requeridas": int(camaras_requeridas),
            "min_pasos": 1,
            "metas_ok": all(m["cumple"] for m in metas.values()),
            **cumple,
            "ok_estructural": all(cumple.values()) and not errores,
            "ok": all(cumple.values()) and not errores and
                  all(m["cumple"] for m in metas.values()),
        },
        "agregado": agregar_pasos(validos),
    }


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
    # Campos V4/S03 opcionales (se conservan si existen; nunca PII).
    for campo in ("video_id", "desenfoque", "visibilidad", "particion",
                  "origen_seleccion", "origen_etiqueta", "pista_id"):
        if paso.get(campo) not in (None, ""):
            out[campo] = str(paso.get(campo))
    if isinstance(paso.get("tamano_nativo"), dict):
        out["tamano_nativo"] = dict(paso["tamano_nativo"])
    for campo in ("disparo_sistema", "etiqueta_dudosa", "captura_valida"):
        if paso.get(campo) is not None:
            out[campo] = bool(paso.get(campo))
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
        "desenfoque": _cuenta("desenfoque"),
        "visibilidad": _cuenta("visibilidad"),
        "origen_seleccion": _cuenta("origen_seleccion"),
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
    ejemplo_s03 = dict(ejemplo)
    ejemplo_s03.update({
        "video_id": "vid-7f3a1c9b2d4e5f60",
        "local_id": "1",
        "tamano_nativo": {"ancho": 1920, "alto": 1080},
        "desenfoque": "ninguno",
        "visibilidad": "completa",
        "referencia": {"bbox": [820, 340, 940, 500]},
        "particion": "diagnostico",
        "origen_seleccion": "intervalo_continuo",
        "origen_etiqueta": "humano",
        "etiqueta_dudosa": False,
        "disparo_sistema": False,
        "pista_id": "pista-0001",
    })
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
        "requisitos_s03": {
            "metas_pasos": dict(META_PASOS),
            "particiones": list(PARTICIONES),
            "desenfoques": list(DESENFOQUES),
            "visibilidades": list(VISIBILIDADES),
            "origenes_etiqueta": list(ORIGENES_ETIQUETA),
            "origenes_seleccion": list(ORIGENES_SELECCION),
            "campos_obligatorios_s03": [
                "video_id", "tamano_nativo", "desenfoque",
                "origen_seleccion", "origen_etiqueta",
            ],
            "nota": ("video_id es opaco; nunca rutas/URLs/identidades; la "
                     "validación queda reservada para S15"),
        },
        "ejemplo": ejemplo,
        "ejemplo_s03": ejemplo_s03,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--banco", default=None,
                    help="banco JSON/JSONL (fuera del repo)")
    ap.add_argument("--validar", action="store_true", help="valida el banco")
    ap.add_argument("--validar-s03", action="store_true",
                    help="valida manifiesto V4/S03 (particiones anti-fuga)")
    ap.add_argument("--camaras-esperadas", default=None,
                    help="lista esperada local:cam,ej. '1:14,15,3:35,36'")
    ap.add_argument("--split", action="store_true",
                    help="añade la división ajuste/validación reproducible")
    ap.add_argument("--split-v2", action="store_true",
                    help="reparte diagnóstico/ajuste/validación sin fuga")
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
    if args.validar_s03:
        esperadas = _parse_camaras_esperadas(args.camaras_esperadas)
        rep_s03 = validar_banco_s03(
            pasos, camaras_esperadas=esperadas,
            camaras_requeridas=args.camaras_requeridas,
            semilla=args.semilla)
        rep["s03"] = rep_s03
    if args.split:
        parts = construir_split(pasos, validacion_frac=args.validacion_frac,
                                semilla=args.semilla)
        rep["split"] = {
            "resumen": parts["resumen"],
            "ajuste_ids": [str(p.get("id")) for p in parts["ajuste"]],
            "validacion_ids": [str(p.get("id")) for p in parts["validacion"]],
        }
    if args.split_v2:
        parts2 = construir_split_v2(pasos, semilla=args.semilla)
        rep["split_v2"] = {
            "resumen": parts2["resumen"],
            "fuga": parts2["fuga"],
            "ids": {k: [str(p.get("id")) for p in v]
                    for k, v in parts2["particiones"].items()},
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
    if args.validar_s03:
        s = rep["s03"]
        print(f"S03: válidos={s['validos']} errores={len(s['errores'])} "
              f"fuga={len(s['fuga'])} particiones={s['particiones']['conteo']}")
    if args.split:
        print(f"split: {rep['split']['resumen']}")
    if args.split_v2:
        print(f"split_v2: {rep['split_v2']['resumen']} "
              f"fuga={len(rep['split_v2']['fuga'])}")
    return 0


def _parse_camaras_esperadas(raw) -> list[str]:
    """Acepta '1:14,15;3:35,36' o lista simple de ids de cámara.

    En '1:14,15;3:35,36' los ids sin local heredan el último local indicado.
    """
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(c) for c in raw if str(c).strip()]
    out: list[str] = []
    local_actual = ""
    for bloque in str(raw).split(";"):
        for token in bloque.split(","):
            t = token.strip()
            if not t:
                continue
            if ":" in t:
                local_actual, cam = t.split(":", 1)
                local_actual = local_actual.strip()
                cam = cam.strip()
                if cam:
                    out.append(f"{local_actual}:{cam}")
            elif local_actual:
                out.append(f"{local_actual}:{t}")
            else:
                out.append(t)
    return out


if __name__ == "__main__":
    sys.exit(main())
