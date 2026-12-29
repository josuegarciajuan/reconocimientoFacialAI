#!/usr/bin/env python3
"""Métricas y gates de recuperación/identidad para evaluación histórica.

Módulo puro (stdlib) que convierte observaciones de replay en un informe
JSON-serializable con:

- identificación correcta / incorrecta / mezcla / duplicado / pendientes;
- contadores **separados** de publicación, consumo y resolución (una
  publicación sin persona nunca cuenta como identificación);
- Top-1 / Top-2;
- recuperados por multiframe y por contexto, separados;
- denominadores, grupos independientes (visita/pista), intervalos de Wilson y
  cotas superiores explícitas cuando hay cero errores;
- gates de seguridad (cero nuevas incorrectas/mezclas) y de regresión contra
  una referencia (una degradación humana-verificada sin explicar/revisar
  bloquea);
- estados terminales ``passed`` / ``validation_blocked`` / ``unavailable`` /
  ``blocked_regression`` / ``failed_security``.  ``unavailable`` y
  ``validation_blocked`` nunca equivalen a ``passed``.

Formato de entrada: una lista de diccionarios, uno por observación de
pase-persona (o negativo). Campos reconocidos (todos opcionales salvo los que
aporten sentido al caso)::

    {
      "step_id": "s1",
      "pass_id": "p1",
      "persona_id": "PSEUDO-A",      # verdad humana seudónima (None en negativos)
      "identificable": true,          # por defecto: persona_id is not None
      "dudosa": false,                # se excluye de precisión (incertidumbre)
      "persona_asignada": "PSEUDO-A", # decisión de identidad; NO sale de publicado
      "publicado": true,
      "persona_publicada": "PSEUDO-A",# None si se publicó sin persona/sin_rostro
      "consumido": true,
      "resuelto": true,
      "candidatos": ["PSEUDO-A", "PSEUDO-B"],  # ranking Top-1, Top-2, ...
      "mezcla": false,
      "duplicado": false,
      "pendiente": false,
      "negativo_sin_rostro": false,
      "recuperado_por": null,         # "multiframe" | "contexto" | null
      "imagen": "orig-001",           # clave del original; una imagen repetida
                                      # en el mismo pase se cuenta una sola vez
      "grupo_id": "visita-1",         # visita/pista para intervalos agrupados
      "camara_id": "cam-1",
      "local_id": "1",
      "recuperable": null,            # opcional; denominador de recuperación
      "incertidumbre_temporal_ms": null,
      "originales_disponibles": null,
      "disponible": true,             # false => datos ausentes/unavailable
      "explicacion": null,            # explicación de una regresión
      "revisado": false               # revisión humana de la explicación
    }

La salida es determinista: las claves se serializan ordenadas y el orden de
entrada no altera los agregados (se ordena por representación canónica antes
de deduplicar).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any, Iterable

VERSION = 1
SCHEMA = "rf.recovery_report.v1"

DEFAULT_MIN_CASOS_INDEPENDIENTES = 20
Z95 = 1.959963984540054
#: Aproximación de regla de tres para cotas superiores con cero errores.
RULE_OF_THREE = 3.0

STATUS_PASSED = "passed"
STATUS_VALIDATION_BLOCKED = "validation_blocked"
STATUS_UNAVAILABLE = "unavailable"
STATUS_BLOCKED_REGRESSION = "blocked_regression"
STATUS_FAILED_SECURITY = "failed_security"

ESTADOS_CORRECTA = "correcta"
ESTADOS_INCORRECTA = "incorrecta"
ESTADOS_PENDIENTE = "pendiente"
ESTADOS_NEGATIVO_CORRECTO = "negativo_correcto"
ESTADOS_NEGATIVO_ASIGNADO = "negativo_asignado"


# ---------------------------------------------------------------------------
# Utilidades numéricas / normalización
# ---------------------------------------------------------------------------


def _es_numero(valor: Any) -> bool:
    return (isinstance(valor, (int, float)) and not isinstance(valor, bool)
            and math.isfinite(float(valor)))


def _a_float(valor: Any) -> float | None:
    if valor is None:
        return None
    if isinstance(valor, bool):
        return None
    try:
        x = float(valor)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _a_texto(valor: Any) -> str | None:
    if valor is None:
        return None
    s = str(valor).strip()
    return s or None


def _como_bool(valor: Any, por_defecto: bool = False) -> bool:
    if valor is None:
        return por_defecto
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, str):
        v = valor.strip().lower()
        if v in ("1", "true", "si", "sí", "yes"):
            return True
        if v in ("0", "false", "no", "none", ""):
            return False
    return bool(valor)


def _canonico(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


def _redondear(x: float | None, nd: int = 6) -> float | None:
    if x is None:
        return None
    return round(float(x), nd)


def wilson_interval(aciertos: int, denominador: int,
                    *, z: float = Z95) -> dict:
    """Intervalo de Wilson para una proporción binomial.

    Con ``denominador == 0`` devuelve ``tasa=None`` y límites nulos (no se
    inventa precisión sin muestra).  Con cero aciertos/errores el límite
    superior se informa explícitamente como cota aproximada; **no** implica
    riesgo cero.
    """
    n = int(denominador) if denominador is not None else 0
    k = int(aciertos) if aciertos is not None else 0
    if n <= 0:
        return {
            "aciertos": k,
            "denominador": 0,
            "tasa": None,
            "limite_inferior": None,
            "limite_superior": None,
            "nota": "sin_muestra_no_se_estima",
        }
    k = max(0, min(n, k))
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centro = (p + z2 / (2.0 * n)) / denom
    margen = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    li = max(0.0, centro - margen)
    ls = min(1.0, centro + margen)
    nota = None
    if k == 0:
        # Cota superior conservadora y explícita para cero eventos.
        cota = 1.0 - (0.05 ** (1.0 / n)) if n > 0 else 1.0
        ls = max(ls, min(1.0, cota))
        nota = ("cero_observados_no_implica_riesgo_cero;"
                f"cota_superior_aprox={_redondear(cota)};"
                f"regla_tres={_redondear(RULE_OF_THREE / n)}")
    return {
        "aciertos": k,
        "denominador": n,
        "tasa": _redondear(p),
        "limite_inferior": _redondear(li),
        "limite_superior": _redondear(ls),
        "nota": nota,
    }


def _percentil(ordenados: list[float], q: float) -> float | None:
    if not ordenados:
        return None
    if len(ordenados) == 1:
        return _redondear(ordenados[0])
    pos = (len(ordenados) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return _redondear(ordenados[lo])
    frac = pos - lo
    return _redondear(ordenados[lo] * (1.0 - frac) + ordenados[hi] * frac)


def normalizar_caso(caso: dict, indice: int = 0) -> dict:
    """Normaliza un caso sin inferir identidad desde la publicación."""
    if not isinstance(caso, dict):
        caso = {}
    persona_id = _a_texto(caso.get("persona_id"))
    identificable = _como_bool(caso.get("identificable"),
                               por_defecto=persona_id is not None)
    asignada = _a_texto(caso.get("persona_asignada"))
    paso = _a_texto(caso.get("pass_id")) or "sin_pase"
    step_id = _a_texto(caso.get("step_id"))
    if "persona_publicada" in caso:
        publicada = _a_texto(caso.get("persona_publicada"))
    else:
        publicada = asignada
    publicado = _como_bool(caso.get("publicado"), False)
    consumido = _como_bool(caso.get("consumido"), False)
    resuelto = _como_bool(caso.get("resuelto"), asignada is not None)

    candidatos_crudos = caso.get("candidatos")
    candidatos: list[str] = []
    if isinstance(candidatos_crudos, (list, tuple)):
        for c in candidatos_crudos:
            t = _a_texto(c)
            if t is not None:
                candidatos.append(t)
    elif isinstance(candidatos_crudos, str) and candidatos_crudos.strip():
        candidatos = [candidatos_crudos.strip()]
    if not candidatos and asignada is not None:
        candidatos = [asignada]

    recuperado_por = _a_texto(caso.get("recuperado_por"))
    if recuperado_por not in ("multiframe", "contexto"):
        recuperado_por = None

    imagen = (_a_texto(caso.get("imagen"))
              or _a_texto(caso.get("original_id"))
              or _a_texto(caso.get("image_sha256")))
    grupo_id = (_a_texto(caso.get("grupo_id"))
                or _a_texto(caso.get("visit_id"))
                or paso)

    explicacion = _a_texto(caso.get("explicacion"))
    revisado = _como_bool(caso.get("revisado"), False)

    disponible = _como_bool(caso.get("disponible"), True)

    clave = step_id or f"{paso}|{persona_id or 'neg'}|{imagen or indice}"
    norm = {
        "step_id": step_id,
        "pass_id": paso,
        "persona_id": persona_id,
        "identificable": identificable,
        "dudosa": _como_bool(caso.get("dudosa"), False),
        "persona_asignada": asignada,
        "persona_publicada": publicada,
        "publicado": publicado,
        "consumido": consumido,
        "resuelto": resuelto,
        "candidatos": candidatos,
        "mezcla": _como_bool(caso.get("mezcla"), False),
        "duplicado": _como_bool(caso.get("duplicado"), False),
        "pendiente": _como_bool(caso.get("pendiente"), False),
        "negativo_sin_rostro": _como_bool(caso.get("negativo_sin_rostro"),
                                           False),
        "recuperado_por": recuperado_por,
        "imagen": imagen,
        "grupo_id": grupo_id,
        "camara_id": _a_texto(caso.get("camara_id")),
        "local_id": _a_texto(caso.get("local_id")),
        "recuperable": (None if caso.get("recuperable") is None
                        else _como_bool(caso.get("recuperable"), False)),
        "incertidumbre_temporal_ms": _a_float(
            caso.get("incertidumbre_temporal_ms")),
        "originales_disponibles": (
            None if caso.get("originales_disponibles") is None
            else int(caso.get("originales_disponibles"))),
        "disponible": disponible,
        "explicacion": explicacion,
        "revisado": revisado,
        "_clave_caso": clave,
        "_indice": int(indice),
    }
    return norm


def _deduplicar_imagenes(registros: list[dict]) -> tuple[list[dict], int, list[dict]]:
    """Una imagen repetida no cuenta dos veces (ni infla recuperaciones)."""
    vistos: dict[str, dict] = {}
    salida: list[dict] = []
    duplicados = 0
    conflictos: list[dict] = []
    for r in registros:
        img = r.get("imagen")
        if img is None:
            salida.append(r)
            continue
        if img not in vistos:
            vistos[img] = r
            salida.append(r)
            continue
        duplicados += 1
        primero = vistos[img]
        if ((primero.get("pass_id"), primero.get("persona_id"),
             primero.get("persona_asignada"))
                != (r.get("pass_id"), r.get("persona_id"),
                    r.get("persona_asignada"))):
            conflictos.append({
                "pass_id": r["pass_id"],
                "imagen": img,
                "primero": {
                    "pass_id": primero.get("pass_id"),
                    "persona_id": primero.get("persona_id"),
                    "persona_asignada": primero.get("persona_asignada"),
                },
                "duplicado": {
                    "pass_id": r.get("pass_id"),
                    "persona_id": r.get("persona_id"),
                    "persona_asignada": r.get("persona_asignada"),
                },
            })
    return salida, duplicados, conflictos


def _agrupar_identificables(registros: list[dict]) -> tuple[list[dict], list[dict]]:
    """Devuelve (casos pase-persona agrupados, casos negativos)."""
    grupos: dict[tuple[str, str], list[dict]] = {}
    negativos: list[dict] = []
    for r in registros:
        if r["identificable"] and r["persona_id"] is not None:
            grupos.setdefault((r["pass_id"], r["persona_id"]), []).append(r)
        else:
            negativos.append(r)

    casos: list[dict] = []
    for (paso, persona), regs in sorted(grupos.items()):
        verdad = persona
        asignaciones = sorted({r["persona_asignada"] for r in regs
                               if r.get("persona_asignada") is not None})
        if not asignaciones:
            estado = ESTADOS_PENDIENTE
            asignada_unica = None
        elif asignaciones == [verdad]:
            estado = ESTADOS_CORRECTA
            asignada_unica = verdad
        else:
            estado = ESTADOS_INCORRECTA
            asignada_unica = (asignaciones[0] if len(asignaciones) == 1
                              else None)
        dudosa = any(r["dudosa"] for r in regs)
        candidatos_union: list[str] = []
        for r in regs:
            for c in r.get("candidatos") or []:
                if c not in candidatos_union:
                    candidatos_union.append(c)
        top1 = any(bool(r["candidatos"]) and r["candidatos"][0] == verdad
                   for r in regs)
        top2 = any(verdad in (r["candidatos"] or [])[:2] for r in regs)
        imagenes = sorted({r["imagen"] for r in regs if r.get("imagen")})
        rec = sorted({r["recuperado_por"] for r in regs
                      if r.get("recuperado_por")})
        explicacion = next((r["explicacion"] for r in regs
                            if r.get("explicacion")), None)
        revisado = any(r.get("revisado") for r in regs)
        recup_flags = [r["recuperable"] for r in regs
                       if r.get("recuperable") is not None]
        caso_mezcla = any(r["mezcla"] for r in regs)
        caso = {
            "_clave_caso": f"pase:{paso}:persona:{persona}",
            "pass_id": paso,
            "persona_id": verdad,
            "identificable": True,
            "dudosa": dudosa,
            "estado": estado,
            "persona_asignada": asignada_unica,
            "asignaciones": asignaciones,
            "candidatos": candidatos_union,
            "top1_hit": bool(top1),
            "top2_hit": bool(top2),
            "mezcla": caso_mezcla,
            "duplicado": any(r["duplicado"] for r in regs),
            "pendiente": any(r["pendiente"] for r in regs),
            "recuperado_por": rec,
            "imagenes": imagenes,
            "publicado": any(r["publicado"] for r in regs),
            "consumido": any(r["consumido"] for r in regs),
            "resuelto": any(r["resuelto"] for r in regs),
            "camara_id": next((r["camara_id"] for r in regs
                               if r.get("camara_id")), None),
            "local_id": next((r["local_id"] for r in regs
                              if r.get("local_id")), None),
            "grupo_id": regs[0]["grupo_id"],
            "recuperable": (any(recup_flags) if recup_flags else None),
            "incertidumbre_temporal_ms": _redondear(
                next((r["incertidumbre_temporal_ms"] for r in regs
                      if r.get("incertidumbre_temporal_ms") is not None), None)),
            "originales_disponibles": next(
                (r["originales_disponibles"] for r in regs
                 if r.get("originales_disponibles") is not None), None),
            "disponible": all(r.get("disponible", True) for r in regs),
            "explicacion": explicacion,
            "revisado": revisado,
            "error_seguridad": (estado == ESTADOS_INCORRECTA
                                or caso_mezcla),
        }
        casos.append(caso)

    for r in sorted(negativos, key=lambda x: _canonico(x)):
        asignada = r.get("persona_asignada")
        estado = (ESTADOS_NEGATIVO_ASIGNADO if asignada is not None
                  else ESTADOS_NEGATIVO_CORRECTO)
        error = asignada is not None or r["mezcla"]
        caso = {
            "_clave_caso": r["_clave_caso"],
            "pass_id": r["pass_id"],
            "persona_id": None,
            "identificable": False,
            "dudosa": r["dudosa"],
            "estado": estado,
            "persona_asignada": asignada,
            "asignaciones": [asignada] if asignada is not None else [],
            "candidatos": list(r.get("candidatos") or []),
            "top1_hit": False,
            "top2_hit": False,
            "mezcla": r["mezcla"],
            "duplicado": r["duplicado"],
            "pendiente": bool(r["pendiente"]),
            "negativo_sin_rostro": r["negativo_sin_rostro"],
            "recuperado_por": ([r["recuperado_por"]]
                               if r.get("recuperado_por") else []),
            "imagenes": [r["imagen"]] if r.get("imagen") else [],
            "publicado": r["publicado"],
            "consumido": r["consumido"],
            "resuelto": r["resuelto"],
            "camara_id": r.get("camara_id"),
            "local_id": r.get("local_id"),
            "grupo_id": r["grupo_id"],
            "recuperable": r.get("recuperable"),
            "incertidumbre_temporal_ms": _redondear(
                r.get("incertidumbre_temporal_ms")),
            "originales_disponibles": r.get("originales_disponibles"),
            "disponible": r.get("disponible", True),
            "explicacion": r.get("explicacion"),
            "revisado": bool(r.get("revisado")),
            "error_seguridad": bool(error),
        }
        casos.append(caso)

    casos.sort(key=lambda c: (c["pass_id"], c["identificable"],
                              c["persona_id"] or "", c["_clave_caso"]))
    return casos, []


def _resumir_grupo(casos: list[dict]) -> dict:
    """Métricas de identificación/errores a partir de casos ya agrupados."""
    ident = [c for c in casos if c["identificable"] and not c["dudosa"]]
    dudosas = [c for c in casos if c["identificable"] and c["dudosa"]]
    negativos = [c for c in casos if not c["identificable"]]
    correctas = sum(1 for c in ident if c["estado"] == ESTADOS_CORRECTA)
    incorrectas = sum(1 for c in ident if c["estado"] == ESTADOS_INCORRECTA)
    pendientes = sum(1 for c in ident if c["estado"] == ESTADOS_PENDIENTE)
    mezclas = sum(1 for c in ident if c["mezcla"])
    duplicados = sum(1 for c in ident if c["duplicado"])
    neg_asignados = sum(1 for c in negativos
                        if c["estado"] == ESTADOS_NEGATIVO_ASIGNADO)
    neg_sin_rostro_ok = sum(1 for c in negativos
                            if c.get("negativo_sin_rostro")
                            and c["estado"] == ESTADOS_NEGATIVO_CORRECTO)
    neg_mezclas = sum(1 for c in negativos if c["mezcla"])
    top1 = sum(1 for c in ident if c["top1_hit"])
    top2 = sum(1 for c in ident if c["top2_hit"])

    rec_multi = {c["_clave_caso"] for c in ident
                 if "multiframe" in (c.get("recuperado_por") or [])}
    rec_ctx = {c["_clave_caso"] for c in ident
               if "contexto" in (c.get("recuperado_por") or [])}

    n_ident = len(ident)
    errores_seguridad = incorrectas + neg_asignados + mezclas + neg_mezclas
    return {
        "identificacion": {
            "correctas": correctas,
            "incorrectas": incorrectas,
            "mezclas": mezclas,
            "duplicados": duplicados,
            "pendientes": pendientes,
            "dudosas_excluidas": len(dudosas),
            "identificables_evaluados": n_ident,
            "negativos_evaluados": len(negativos),
            "negativos_asignados": neg_asignados,
            "negativos_sin_rostro_no_identificados": neg_sin_rostro_ok,
            "errores_seguridad": errores_seguridad,
            "recuperados_multiframe": len(rec_multi),
            "recuperados_contexto": len(rec_ctx),
        },
        "top": {
            "top1_aciertos": top1,
            "top2_aciertos": top2,
            "denominador": n_ident,
            "top1_tasa": (_redondear(top1 / n_ident) if n_ident else None),
            "top2_tasa": (_redondear(top2 / n_ident) if n_ident else None),
        },
        "_casos_ident": ident,
        "_casos_negativos": negativos,
        "_recuperados_multiframe": rec_multi,
        "_recuperados_contexto": rec_ctx,
    }


def _intervalos(casos: list[dict], base: dict) -> dict:
    ident = base["_casos_ident"]
    negativos = base["_casos_negativos"]
    # Grupos independientes (visita/pista) para no inflar N con frames vecinos.
    grupos: dict[str, list[dict]] = {}
    for c in casos:
        grupos.setdefault(str(c.get("grupo_id") or "sin_grupo"), []).append(c)
    grupos_ident: dict[str, list[dict]] = {}
    for c in ident:
        grupos_ident.setdefault(str(c.get("grupo_id") or "sin_grupo"),
                                []).append(c)
    grupos_seguridad: dict[str, list[dict]] = {}
    for c in ident + negativos:
        grupos_seguridad.setdefault(str(c.get("grupo_id") or "sin_grupo"),
                                    []).append(c)

    correctas = base["identificacion"]["correctas"]
    n_ident = len(ident)
    grupos_correctos = sum(
        1 for regs in grupos_ident.values()
        if all(c["estado"] == ESTADOS_CORRECTA for c in regs))
    errores = base["identificacion"]["errores_seguridad"]
    grupos_con_error = sum(
        1 for regs in grupos_seguridad.values()
        if any(c["error_seguridad"] for c in regs))
    n_grupos_seg = len(grupos_seguridad)

    recup_denominador = sum(1 for c in ident
                            if c.get("recuperable") is True)
    if recup_denominador:
        denom_rec = recup_denominador
        nota_rec = "denominador=recuperables_explicitos"
    else:
        denom_rec = n_ident
        nota_rec = ("denominador=identificables_sin_campo_recuperable;"
                    "no_es_tasa_de_exito_sobre_recuperables")
    rec_multi = len(base["_recuperados_multiframe"])
    rec_ctx = len(base["_recuperados_contexto"])

    return {
        "identificacion_correcta_casos": wilson_interval(correctas, n_ident),
        "identificacion_correcta_grupos": wilson_interval(
            grupos_correctos, len(grupos_ident)),
        "errores_seguridad_casos": wilson_interval(
            errores, n_ident + len(negativos)),
        "errores_seguridad_grupos": wilson_interval(
            grupos_con_error, n_grupos_seg),
        "recuperacion_multiframe": dict(
            wilson_interval(rec_multi, denom_rec), nota=nota_rec),
        "recuperacion_contexto": dict(
            wilson_interval(rec_ctx, denom_rec), nota=nota_rec),
    }


def _contadores_eventos(registros: list[dict]) -> dict:
    publicados = [r for r in registros if r["publicado"]]
    sin_persona = [r for r in publicados
                   if r.get("persona_publicada") is None]
    con_persona = [r for r in publicados
                   if r.get("persona_publicada") is not None]
    consumidos = [r for r in registros if r["consumido"]]
    resueltos = [r for r in registros if r["resuelto"]]
    return {
        "publicaciones": len(publicados),
        "publicaciones_con_persona": len(con_persona),
        "publicaciones_sin_persona": len(sin_persona),
        "publicacion_sin_persona_cuenta_como_identificacion": False,
        "consumos": len(consumidos),
        "resoluciones": len(resueltos),
        "eventos_evaluados": len(registros),
        "nota": ("publicacion, consumo y resolucion son contadores distintos;"
                 " la identidad solo se deriva de persona_asignada"),
    }


def _resumen_auxiliares(casos: list[dict]) -> tuple[dict, dict]:
    incert = sorted(c["incertidumbre_temporal_ms"] for c in casos
                    if c.get("incertidumbre_temporal_ms") is not None)
    orig = sorted(int(c["originales_disponibles"]) for c in casos
                  if c.get("originales_disponibles") is not None)
    incertidumbre = {
        "casos_con_dato": len(incert),
        "p50_ms": _percentil(incert, 0.50),
        "p95_ms": _percentil(incert, 0.95),
        "max_ms": _redondear(incert[-1]) if incert else None,
    }
    cobertura = {
        "casos_con_dato": len(orig),
        "min": orig[0] if orig else None,
        "promedio": _redondear(sum(orig) / len(orig)) if orig else None,
        "max": orig[-1] if orig else None,
    }
    return incertidumbre, cobertura


def _resumir_registros(registros_norm: list[dict]) -> dict:
    """Pipeline completo sobre registros ya normalizados."""
    ordenados = sorted(registros_norm, key=_canonico)
    unicos, dup_img, conflictos_img = _deduplicar_imagenes(ordenados)
    casos, _ = _agrupar_identificables(unicos)
    base = _resumir_grupo(casos)
    contadores = _contadores_eventos(unicos)

    no_disponibles = [r for r in unicos if not r.get("disponible", True)]
    motivos: list[str] = []
    if no_disponibles:
        motivos.append("casos_no_disponibles")
    if conflictos_img:
        motivos.append("imagen_repetida_con_personas_distintas")
    datos_ausentes = {
        "casos_no_disponibles": len(no_disponibles),
        "conflictos_imagen_repetida": len(conflictos_img),
        "motivos": motivos,
        "disponible": not no_disponibles,
    }

    ident = base["_casos_ident"]
    negativos = base["_casos_negativos"]
    grupos = {str(c.get("grupo_id") or "sin_grupo") for c in casos}
    grupos_ident = {str(c.get("grupo_id") or "sin_grupo") for c in ident}
    grupos_seg = {str(c.get("grupo_id") or "sin_grupo")
                  for c in ident + negativos}
    personas = {c["persona_id"] for c in ident if c["persona_id"]}
    pases = {c["pass_id"] for c in casos}
    camaras = {str(c["camara_id"]) for c in casos if c.get("camara_id")}
    locales = {str(c["local_id"]) for c in casos if c.get("local_id")}

    incertidumbre, cobertura = _resumen_auxiliares(casos)

    metricas = {
        "identificacion": base["identificacion"],
        "top": base["top"],
        "publicacion_consumo_resolucion": contadores,
    }
    intervalos = _intervalos(casos, base)
    denominadores = {
        "eventos_entrada": len(registros_norm),
        "eventos_unicos": len(unicos),
        "eventos_duplicados_imagen": dup_img,
        "casos": len(casos),
        "casos_identificables": len(ident),
        "casos_identificables_no_dudosos": len(ident),
        "casos_dudosos": base["identificacion"]["dudosas_excluidas"],
        "negativos": len(negativos),
        "grupos_independientes": len(grupos),
        "grupos_independientes_identificables": len(grupos_ident),
        "grupos_independientes_seguridad": len(grupos_seg),
        "personas_independientes": len(personas),
        "pases_independientes": len(pases),
        "camaras": len(camaras),
        "locales": len(locales),
        "datos_ausentes": len(no_disponibles),
    }
    return {
        "casos": casos,
        "metricas": metricas,
        "intervalos": intervalos,
        "denominadores": denominadores,
        "datos_ausentes": datos_ausentes,
        "conflictos_imagen_repetida": conflictos_img,
        "incertidumbre_temporal": incertidumbre,
        "cobertura_originales": cobertura,
    }


def agregar_casos(casos: Iterable[dict]) -> dict:
    """Agrega casos y devuelve métricas por pase/persona y globales."""
    registros = [normalizar_caso(c, i) for i, c in enumerate(casos or [])]
    completo = _resumir_registros(registros)

    def _por(campo: str) -> dict:
        buckets: dict[str, list[dict]] = {}
        for r in registros:
            valor = r.get(campo)
            if valor is None:
                continue
            buckets.setdefault(str(valor), []).append(r)
        salida = {}
        for clave in sorted(buckets):
            res = _resumir_registros(buckets[clave])
            salida[clave] = {
                "metricas": res["metricas"],
                "intervalos": res["intervalos"],
                "denominadores": res["denominadores"],
                "datos_ausentes": res["datos_ausentes"],
            }
        return salida

    por_pase_persona = []
    for c in completo["casos"]:
        por_pase_persona.append({
            "pass_id": c["pass_id"],
            "persona_id": c["persona_id"],
            "identificable": c["identificable"],
            "dudosa": c["dudosa"],
            "estado": c["estado"],
            "persona_asignada": c["persona_asignada"],
            "top1_hit": c["top1_hit"],
            "top2_hit": c["top2_hit"],
            "mezcla": c["mezcla"],
            "duplicado": c["duplicado"],
            "pendiente": c["pendiente"],
            "recuperado_por": list(c["recuperado_por"]),
            "imagenes": list(c["imagenes"]),
            "error_seguridad": c["error_seguridad"],
            "explicacion": c.get("explicacion"),
            "revisado": bool(c.get("revisado")),
        })

    return {
        "schema": SCHEMA,
        "version": VERSION,
        "casos": completo["casos"],
        "metricas": completo["metricas"],
        "intervalos": completo["intervalos"],
        "denominadores": completo["denominadores"],
        "datos_ausentes": completo["datos_ausentes"],
        "conflictos_imagen_repetida": completo["conflictos_imagen_repetida"],
        "incertidumbre_temporal": completo["incertidumbre_temporal"],
        "cobertura_originales": completo["cobertura_originales"],
        "por_pase": _por("pass_id"),
        "por_camara": _por("camara_id"),
        "por_local": _por("local_id"),
        "por_pase_persona": por_pase_persona,
    }


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def _mapa_casos(reporte: dict) -> dict[str, dict]:
    return {str(c.get("_clave_caso")): c for c in (reporte.get("casos") or [])}


def evaluar_gates(actual: dict, *, baseline: dict | None = None,
                  min_casos_independientes: int = DEFAULT_MIN_CASOS_INDEPENDIENTES,
                  explicaciones: dict | None = None) -> dict:
    """Evalúa seguridad, regresión, muestra y disponibilidad de datos.

    ``actual`` y ``baseline`` pueden ser la salida de :func:`agregar_casos` o
    de :func:`build_report`.  Devuelve ``status`` terminal, ``aprobado`` y el
    detalle de cada gate.
    """
    explicaciones = explicaciones or {}
    if "metricas" not in actual:
        raise ValueError("informe actual sin metricas")
    datos = actual.get("datos_ausentes") or {}
    denom = actual.get("denominadores") or {}
    ident = (actual.get("metricas") or {}).get("identificacion") or {}

    # 1) Datos disponibles
    datos_motivos = []
    if datos.get("casos_no_disponibles", 0) > 0:
        datos_motivos.append("casos_no_disponibles")
    if actual.get("unavailable") or actual.get("estado_datos") == "unavailable":
        datos_motivos.append("marcado_unavailable")
    gate_datos = {
        "status": "unavailable" if datos_motivos else "passed",
        "motivos": datos_motivos,
    }

    # 2) Muestra independiente suficiente
    n_indep = int(denom.get("grupos_independientes") or 0)
    n_casos = int(denom.get("casos") or 0)
    min_n = max(0, int(min_casos_independientes))
    muestra_motivos = []
    if n_indep < min_n or n_casos == 0:
        muestra_motivos.append(
            f"muestra_insuficiente:grupos_independientes={n_indep}<min={min_n}")
    gate_muestra = {
        "status": "blocked" if muestra_motivos else "passed",
        "grupos_independientes": n_indep,
        "min_requerido": min_n,
        "motivos": muestra_motivos,
    }

    # 3) Seguridad: errores nuevos contra baseline.
    casos_actual = _mapa_casos(actual)
    casos_base = _mapa_casos(baseline) if baseline is not None else {}
    nuevos_errores = []
    for clave, c in sorted(casos_actual.items()):
        if not c.get("error_seguridad"):
            continue
        base_c = casos_base.get(clave)
        if baseline is not None and base_c is not None \
                and base_c.get("error_seguridad"):
            continue
        nuevos_errores.append({
            "clave": clave,
            "pass_id": c.get("pass_id"),
            "persona_id": c.get("persona_id"),
            "estado": c.get("estado"),
            "mezcla": bool(c.get("mezcla")),
        })
    nuevas_mezclas = sum(1 for e in nuevos_errores if e["mezcla"])
    nuevas_incorrectas = sum(1 for e in nuevos_errores
                             if e["estado"] in (ESTADOS_INCORRECTA,
                                                ESTADOS_NEGATIVO_ASIGNADO))
    seg_motivos = []
    if nuevos_errores:
        seg_motivos.append(f"nuevos_errores_seguridad={len(nuevos_errores)}")
        if nuevas_mezclas:
            seg_motivos.append(f"nuevas_mezclas={nuevas_mezclas}")
        if nuevas_incorrectas:
            seg_motivos.append(f"nuevas_incorrectas={nuevas_incorrectas}")
    gate_seguridad = {
        "status": "failed" if nuevos_errores else "passed",
        "nuevas_mezclas": nuevas_mezclas,
        "nuevas_incorrectas": nuevas_incorrectas,
        "errores_totales": int(ident.get("errores_seguridad") or 0),
        "nuevos_errores": nuevos_errores[:200],
        "motivos": seg_motivos,
    }

    # 4) Regresión de aciertos verificados del baseline.
    regresiones = []
    if baseline is not None:
        for clave, base_c in sorted(casos_base.items()):
            if base_c.get("estado") != ESTADOS_CORRECTA:
                continue
            act_c = casos_actual.get(clave)
            estado_actual = (act_c or {}).get("estado", "ausente")
            if estado_actual == ESTADOS_CORRECTA:
                continue
            expl = (act_c or {}).get("explicacion")
            rev = bool((act_c or {}).get("revisado"))
            extra = explicaciones.get(clave) or {}
            if isinstance(extra, dict):
                expl = expl or extra.get("explicacion")
                rev = rev or bool(extra.get("revisado"))
            elif isinstance(extra, str):
                expl = expl or extra
            regresiones.append({
                "clave": clave,
                "pass_id": base_c.get("pass_id"),
                "persona_id": base_c.get("persona_id"),
                "baseline": ESTADOS_CORRECTA,
                "actual": estado_actual,
                "explicado": bool(expl),
                "revisado": bool(rev),
                "resuelto": bool(expl and rev),
                "explicacion": expl,
            })
    sin_resolver = [r for r in regresiones if not r["resuelto"]]
    reg_motivos = []
    if sin_resolver:
        reg_motivos.append(f"regresiones_sin_resolver={len(sin_resolver)}")
    gate_regresion = {
        "status": "blocked" if sin_resolver else "passed",
        "total": len(regresiones),
        "sin_resolver": len(sin_resolver),
        "regresiones": regresiones[:200],
        "motivos": reg_motivos,
    }

    gates = {
        "datos": gate_datos,
        "muestra": gate_muestra,
        "seguridad": gate_seguridad,
        "regresion": gate_regresion,
    }
    motivos: list[str] = []
    for nombre in ("seguridad", "regresion", "datos", "muestra"):
        motivos.extend(f"{nombre}:{m}" for m in gates[nombre]["motivos"])

    if gate_seguridad["status"] == "failed":
        status = STATUS_FAILED_SECURITY
    elif gate_regresion["status"] == "blocked":
        status = STATUS_BLOCKED_REGRESSION
    elif gate_datos["status"] == "unavailable":
        status = STATUS_UNAVAILABLE
    elif gate_muestra["status"] == "blocked":
        status = STATUS_VALIDATION_BLOCKED
    else:
        status = STATUS_PASSED

    return {
        "status": status,
        "aprobado": status == STATUS_PASSED,
        "gates": gates,
        "motivos": motivos,
        "regresiones": regresiones[:200],
        "nuevos_errores_seguridad": nuevos_errores[:200],
    }


def build_report(casos: Iterable[dict], *, variante: str | None = None,
                 baseline: dict | None = None,
                 min_casos_independientes: int = DEFAULT_MIN_CASOS_INDEPENDIENTES,
                 explicaciones: dict | None = None,
                 metadatos: dict | None = None) -> dict:
    """Construye el informe completo JSON-serializable con gates."""
    agregado = agregar_casos(casos)
    gates = evaluar_gates(
        agregado, baseline=baseline,
        min_casos_independientes=min_casos_independientes,
        explicaciones=explicaciones)
    informe = {
        "schema": SCHEMA,
        "version": VERSION,
        "variante": variante,
        "status": gates["status"],
        "aprobado": gates["aprobado"],
        "gates": gates["gates"],
        "motivos": gates["motivos"],
        "regresiones": gates["regresiones"],
        "nuevos_errores_seguridad": gates["nuevos_errores_seguridad"],
        "metricas": agregado["metricas"],
        "intervalos": agregado["intervalos"],
        "denominadores": agregado["denominadores"],
        "datos_ausentes": agregado["datos_ausentes"],
        "conflictos_imagen_repetida": agregado["conflictos_imagen_repetida"],
        "incertidumbre_temporal": agregado["incertidumbre_temporal"],
        "cobertura_originales": agregado["cobertura_originales"],
        "por_pase": agregado["por_pase"],
        "por_camara": agregado["por_camara"],
        "por_local": agregado["por_local"],
        "por_pase_persona": agregado["por_pase_persona"],
        "casos": agregado["casos"],
        "metadatos": dict(metadatos or {}),
    }
    return informe


def to_json(obj: Any, *, indent: int | None = 2) -> str:
    """Serialización JSON estable (claves ordenadas, sin NaN)."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=indent,
                      allow_nan=False)


def guardar_json(path: str, obj: Any, *, indent: int | None = 2) -> None:
    """Escritura atómica de un JSON determinista."""
    texto = to_json(obj, indent=indent)
    directorio = os.path.dirname(os.path.abspath(path))
    os.makedirs(directorio, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(texto)
        fh.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# CLI auxiliar (sin acceso a BD/red; solo transforma un JSON de casos)
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Agrega casos de recuperación y evalúa gates (stdlib).")
    ap.add_argument("--casos", required=True,
                    help="JSON con lista de casos o {casos:[...]}")
    ap.add_argument("--baseline", default=None,
                    help="JSON de informe baseline (salida de este módulo)")
    ap.add_argument("--min-casos", type=int,
                    default=DEFAULT_MIN_CASOS_INDEPENDIENTES)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    try:
        with open(args.casos, encoding="utf-8") as fh:
            data = json.load(fh)
        casos = data.get("casos", []) if isinstance(data, dict) else data
        baseline = None
        if args.baseline:
            with open(args.baseline, encoding="utf-8") as fh:
                baseline = json.load(fh)
        rep = build_report(casos, baseline=baseline,
                           min_casos_independientes=args.min_casos)
        if args.out:
            guardar_json(args.out, rep)
        else:
            sys.stdout.write(to_json(rep) + "\n")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0 if rep.get("aprobado") else 3


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
