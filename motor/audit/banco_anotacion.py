#!/usr/bin/env python3
"""Selección de intervalos continuos y utilidad de etiquetado del banco V4/S03.

Genera una plantilla anotable **fuera de Git** a partir de material autorizado
local (sin copiar vídeo, rostros, vectores ni rutas reales al manifiesto). El
``video_id`` es un hash opaco de la referencia local; el manifiesto final solo
contiene ids opacos, cámara/local, intervalo, tamaño nativo y las etiquetas
humanas.

Reglas de independencia:
  - Los intervalos se seleccionan de grabaciones/segmentos continuos, sin usar
    disparos, eventos ni salidas del detector como verdad.
  - Las cámaras sin detecciones del sistema se incluyen igualmente (secciones
    continuas / negativos); ``disparo_sistema`` solo se registra como inventario.
  - Ninguna etiqueta se rellena automáticamente: ``personas``,
    ``rostros_visibles``, ``iluminacion``, ``desenfoque``, ``identificable``,
    ``visibilidad``, ``bbox``, etc. quedan vacías para revisión humana.
  - Una foto por persona: en grupos, cada persona usa su propio
    ``persona_paso_id`` y ``foto_ref_id`` no puede repetirse en dos personas.

Uso típico (en el entorno donde viven los vídeos autorizados):
    python3 -m motor.audit.banco_anotacion --ruta <repo> \\
        --segmentos /ruta/segmentos.json \\
        --out /ruta/fuera-del-repo/banco_s03 \\
        --camaras-esperadas "1:14,15;3:35,36" --duracion 6 --semilla 7
    python3 -m motor.audit.banco_anotacion --ruta <repo> \\
        --importar-csv /ruta/fuera-del-repo/banco_s03_plantilla.csv \\
        --salida-jsonl /ruta/fuera-del-repo/banco_s03.jsonl
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

from motor.audit import capture_benchmark as bench

VERSION = 1

COLS_PLANTILLA = [
    "id", "persona_paso_id", "video_id", "camera_id", "local_id",
    "inicio", "fin", "ancho", "alto", "personas", "rostros_visibles",
    "rostro_px", "iluminacion", "desenfoque", "identificable", "visibilidad",
    "grupo", "bbox_x1", "bbox_y1", "bbox_x2", "bbox_y2", "foto_ref_id",
    "pista_id", "origen_seleccion", "origen_etiqueta", "etiqueta_dudosa",
    "revisado", "disparo_sistema", "captura_valida",
]

#: Columnas que una persona debe rellenar (las demás vienen del inventario).
COLS_HUMANAS = [
    "personas", "rostros_visibles", "rostro_px", "iluminacion", "desenfoque",
    "identificable", "visibilidad", "grupo", "bbox_x1", "bbox_y1",
    "bbox_x2", "bbox_y2", "origen_etiqueta", "etiqueta_dudosa", "revisado",
]


def id_opaco(valor, *, prefijo="vid", salto="") -> str:
    """Id opaco determinista (sha256) — nunca guarda la ruta original."""
    material = f"{prefijo}|{salto}|{valor}".encode("utf-8")
    return f"{prefijo}-{hashlib.sha256(material).hexdigest()[:16]}"


def fecha_iso(epoch) -> str:
    if epoch is None:
        return ""
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _instante(v):
    return bench._instante(v)


def _bool_csv(valor):
    if valor is None:
        return None
    if isinstance(valor, bool):
        return valor
    s = str(valor).strip().lower()
    if s in ("", "none", "null", "?"):
        return None
    if s in ("1", "si", "sí", "true", "t", "yes", "y"):
        return True
    if s in ("0", "no", "false", "f", "n"):
        return False
    return None


def _int_csv(valor):
    if valor is None:
        return None
    s = str(valor).strip()
    if s == "":
        return None
    try:
        return int(float(s))
    except ValueError:
        return valor  # se deja tal cual para que la validación lo reporte


def _float_csv(valor):
    if valor is None:
        return None
    s = str(valor).strip()
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return valor


def _parse_camaras(raw):
    return bench._parse_camaras_esperadas(raw)


def _normalizar_segmento(seg: dict, *, salto: str):
    """Devuelve un segmento continuo normalizado (con video_id opaco)."""
    if not isinstance(seg, dict):
        return None
    inicio = _instante(seg.get("inicio"))
    fin = _instante(seg.get("fin"))
    if inicio is None or fin is None or fin <= inicio:
        return None
    ref = seg.get("video_ref") or seg.get("video") or seg.get("id") or ""
    if not ref:
        return None
    tam = seg.get("tamano_nativo")
    if not isinstance(tam, dict):
        tam = {"ancho": seg.get("ancho"), "alto": seg.get("alto")}
    try:
        ancho = int(tam.get("ancho")) if tam.get("ancho") is not None else None
        alto = int(tam.get("alto")) if tam.get("alto") is not None else None
    except (TypeError, ValueError):
        ancho = alto = None
    if not ancho or not alto or ancho <= 0 or alto <= 0:
        ancho = alto = None
    out = {
        "video_ref": str(ref),
        "video_id": id_opaco(ref, prefijo="vid", salto=salto),
        "camera_id": str(seg.get("camera_id") or ""),
        "local_id": str(seg.get("local_id") if seg.get("local_id") is not None
                        else ""),
        "inicio": inicio,
        "fin": fin,
        "tamano_nativo": ({"ancho": ancho, "alto": alto}
                          if ancho and alto else None),
    }
    if seg.get("pista_id"):
        out["pista_id"] = id_opaco(seg.get("pista_id"), prefijo="pista",
                                   salto=salto)
    if "disparo_sistema" in seg and _bool_csv(seg.get("disparo_sistema")) is not None:
        out["disparo_sistema"] = _bool_csv(seg.get("disparo_sistema"))
    return out


def seleccionar_intervalos(segmentos, *, duracion: float = 6.0,
                           max_por_camara: int = 0, semilla=0,
                           camaras_esperadas=None,
                           salto: str = "") -> dict:
    """Muestrea intervalos continuos deterministas (independientes del disparo).

    ``segmentos`` son tramos continuos grabados: dicts con ``video_ref`` (ruta
    local autorizada), ``camera_id``, ``local_id``, ``inicio``, ``fin`` y
    opcionalmente ``tamano_nativo``, ``pista_id`` y ``disparo_sistema``. La
    salida NO incluye ``video_ref`` ni rutas reales, solo ``video_id`` opaco.
    """
    try:
        dur = float(duracion)
    except (TypeError, ValueError):
        dur = 6.0
    dur = max(0.5, dur)
    norm = []
    for s in segmentos or []:
        n = _normalizar_segmento(s, salto=salto)
        if n is not None:
            norm.append(n)
    norm.sort(key=lambda x: (str(x.get("local_id")), str(x.get("camera_id")),
                             x["inicio"], x["fin"], x["video_id"]))

    candidatos = []
    for seg in norm:
        t = seg["inicio"]
        k = 0
        while t + dur <= seg["fin"] + 1e-6:
            inicio, fin = t, t + dur
            clave = f"{seg['video_id']}|{seg['camera_id']}|{inicio:.3f}"
            pid = id_opaco(clave, prefijo="paso", salto=str(semilla))
            fila = {
                "id": pid,
                "video_id": seg["video_id"],
                "camera_id": seg["camera_id"],
                "local_id": seg["local_id"],
                "inicio": inicio,
                "fin": fin,
                "tamano_nativo": dict(seg["tamano_nativo"])
                if seg.get("tamano_nativo") else None,
                "origen_seleccion": "intervalo_continuo",
            }
            if seg.get("pista_id"):
                fila["pista_id"] = seg["pista_id"]
            if "disparo_sistema" in seg:
                fila["disparo_sistema"] = seg["disparo_sistema"]
            candidatos.append(fila)
            t += dur
            k += 1
        seg["_n_intervalos"] = k

    # Límite determinista por cámara (si se pide), sin depender del orden.
    if max_por_camara and int(max_por_camara) > 0:
        por_cam = {}
        for f in candidatos:
            key = (str(f.get("local_id")), str(f.get("camera_id")))
            por_cam.setdefault(key, []).append(f)
        seleccion = []
        for key in sorted(por_cam):
            grupo = por_cam[key]
            if len(grupo) <= int(max_por_camara):
                seleccion.extend(grupo)
                continue
            ordenados = sorted(
                grupo,
                key=lambda f: (
                    hashlib.sha256(
                        f"{semilla}|{f['id']}".encode()).hexdigest(),
                    f["inicio"], f["id"]))
            elegidos = ordenados[:int(max_por_camara)]
            elegidos.sort(key=lambda f: (f["inicio"], f["id"]))
            seleccion.extend(elegidos)
        candidatos = sorted(
            seleccion,
            key=lambda f: (str(f.get("local_id")), str(f.get("camera_id")),
                           f["inicio"], f["id"]))

    esperadas = _parse_camaras(camaras_esperadas)
    presentes = {f"{f.get('local_id')}:{f.get('camera_id')}"
                 for f in candidatos}
    presentes |= {str(f.get("camera_id")) for f in candidatos}
    faltan = [c for c in esperadas
              if c not in presentes and c.split(":")[-1] not in presentes]

    # Cámaras con material continuo pero sin detecciones del sistema (según
    # el inventario opcional; nunca se usa como etiqueta de verdad).
    sin_sistema = set()
    con_sistema = set()
    for seg in norm:
        key = f"{seg.get('local_id')}:{seg.get('camera_id')}"
        if seg.get("disparo_sistema") is False:
            sin_sistema.add(key)
        elif seg.get("disparo_sistema") is True:
            con_sistema.add(key)
    camaras_presentes = sorted({f"{f.get('local_id')}:{f.get('camera_id')}"
                                for f in candidatos})
    inventario = {
        "version": VERSION,
        "segmentos": len(norm),
        "intervalos": len(candidatos),
        "por_camara": {},
        "camaras_esperadas": esperadas,
        "camaras_presentes": camaras_presentes,
        "camaras_ausentes": faltan,
        "camaras_con_segmento_sin_deteccion_sistema": sorted(sin_sistema),
        "camaras_con_deteccion_sistema": sorted(con_sistema),
        "nota": ("disparo_sistema es solo inventario operativo; no es verdad "
                 "de referencia ni se usa para etiquetar"),
    }
    for f in candidatos:
        key = f"{f.get('local_id')}:{f.get('camera_id')}"
        inventario["por_camara"][key] = \
            inventario["por_camara"].get(key, 0) + 1
    return {"intervalos": candidatos, "inventario": inventario}


def plantilla_csv(intervalos) -> list[dict]:
    """Filas CSV con etiquetas humanas vacías (no usa detecciones)."""
    filas = []
    for itv in intervalos or []:
        tam = itv.get("tamano_nativo") or {}
        fila = {c: "" for c in COLS_PLANTILLA}
        fila.update({
            "id": itv.get("id", ""),
            "video_id": itv.get("video_id", ""),
            "camera_id": itv.get("camera_id", ""),
            "local_id": itv.get("local_id", ""),
            "inicio": fecha_iso(itv.get("inicio")),
            "fin": fecha_iso(itv.get("fin")),
            "ancho": tam.get("ancho", ""),
            "alto": tam.get("alto", ""),
            "pista_id": itv.get("pista_id", ""),
            "origen_seleccion": itv.get("origen_seleccion",
                                        "intervalo_continuo"),
            "origen_etiqueta": "",
            "disparo_sistema": ("" if "disparo_sistema" not in itv
                                else ("1" if itv.get("disparo_sistema")
                                      else "0")),
        })
        filas.append(fila)
    return filas


def escribir_csv(filas, path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS_PLANTILLA)
        w.writeheader()
        for fila in filas:
            w.writerow({k: fila.get(k, "") for k in COLS_PLANTILLA})
    os.replace(tmp, path)


def banco_a_csv(pasos) -> list[dict]:
    """Vuelca un banco S03 a filas CSV (una por persona-paso) para revisión."""
    filas = []
    for p in pasos or []:
        if not isinstance(p, dict):
            continue
        anots = p.get("anotaciones") or [{
            "persona_paso_id": f"{p.get('id')}-p1",
            "visibilidad": p.get("visibilidad"),
            "rostro_px": p.get("rostro_px"),
            "identificable": p.get("identificable"),
            "captura_valida": p.get("captura_valida"),
            "bbox": (p.get("referencia") or {}).get("bbox"),
            "foto_ref_id": p.get("foto_ref_id"),
        }]
        tam = p.get("tamano_nativo") or {}
        for a in anots:
            bbox = a.get("bbox") or []
            if not isinstance(bbox, (list, tuple)):
                bbox = []
            fila = {
                "id": p.get("id", ""),
                "persona_paso_id": a.get("persona_paso_id", ""),
                "video_id": p.get("video_id", ""),
                "camera_id": p.get("camera_id", ""),
                "local_id": p.get("local_id", ""),
                "inicio": fecha_iso(_instante(p.get("inicio"))),
                "fin": fecha_iso(_instante(p.get("fin"))),
                "ancho": tam.get("ancho", ""),
                "alto": tam.get("alto", ""),
                "personas": p.get("personas", ""),
                "rostros_visibles": p.get("rostros_visibles", ""),
                "rostro_px": a.get("rostro_px", ""),
                "iluminacion": p.get("iluminacion", ""),
                "desenfoque": p.get("desenfoque", ""),
                "identificable": a.get("identificable", ""),
                "visibilidad": a.get("visibilidad", ""),
                "grupo": "1" if p.get("grupo") else "0",
                "bbox_x1": bbox[0] if len(bbox) == 4 else "",
                "bbox_y1": bbox[1] if len(bbox) == 4 else "",
                "bbox_x2": bbox[2] if len(bbox) == 4 else "",
                "bbox_y2": bbox[3] if len(bbox) == 4 else "",
                "foto_ref_id": a.get("foto_ref_id", ""),
                "pista_id": p.get("pista_id", ""),
                "origen_seleccion": p.get("origen_seleccion", ""),
                "origen_etiqueta": p.get("origen_etiqueta", ""),
                "etiqueta_dudosa": "1" if p.get("etiqueta_dudosa") else "0",
                "revisado": "1" if p.get("revisado") else "0",
                "disparo_sistema": ("" if "disparo_sistema" not in p
                                    else ("1" if p.get("disparo_sistema")
                                          else "0")),
                "captura_valida": ("" if a.get("captura_valida") is None
                                   else ("1" if a.get("captura_valida")
                                         else "0")),
            }
            filas.append(fila)
    return filas


def _leer_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def csv_a_banco(filas) -> tuple[list[dict], list[dict]]:
    """Convierte filas CSV anotadas en pasos S03 validados.

    Devuelve ``(pasos_validos, errores)``. No inventa etiquetas: si faltan
    campos humanos, ``validar_paso_s03`` los reporta como errores.
    """
    grupos: dict[str, list[dict]] = {}
    orden: list[str] = []
    for fila in filas or []:
        pid = str(fila.get("id") or "").strip()
        if not pid:
            continue
        if pid not in grupos:
            grupos[pid] = []
            orden.append(pid)
        grupos[pid].append(fila)

    pasos: list[dict] = []
    errores: list[dict] = []
    for pid in orden:
        filas_p = grupos[pid]
        base = filas_p[0]
        inicio = _instante(base.get("inicio"))
        fin = _instante(base.get("fin"))
        anots = []
        for k, f in enumerate(filas_p):
            bbox = None
            if str(f.get("bbox_x1", "")).strip() != "":
                bbox = [
                    _float_csv(f.get("bbox_x1")),
                    _float_csv(f.get("bbox_y1")),
                    _float_csv(f.get("bbox_x2")),
                    _float_csv(f.get("bbox_y2")),
                ]
            a = {
                "persona_paso_id": (str(f.get("persona_paso_id") or "").strip()
                                    or f"{pid}-p{k + 1}"),
                "visibilidad": str(f.get("visibilidad") or "").strip() or None,
                "rostro_px": _float_csv(f.get("rostro_px")),
                "identificable": (str(f.get("identificable") or "").strip()
                                  or None),
                "bbox": bbox,
            }
            if str(f.get("foto_ref_id") or "").strip():
                a["foto_ref_id"] = str(f.get("foto_ref_id")).strip()
            cv = _bool_csv(f.get("captura_valida"))
            if cv is not None:
                a["captura_valida"] = cv
            anots.append(a)
        primero = filas_p[0]
        grupo = _bool_csv(primero.get("grupo"))
        if grupo is None:
            grupo = len(filas_p) >= 2
        ref = None
        if anots and anots[0].get("bbox"):
            ref = {"bbox": anots[0]["bbox"]}
        tam = {"ancho": _int_csv(base.get("ancho")),
               "alto": _int_csv(base.get("alto"))}
        paso = {
            "id": pid,
            "video_id": str(base.get("video_id") or "").strip(),
            "camera_id": str(base.get("camera_id") or "").strip(),
            "local_id": str(base.get("local_id") or "").strip(),
            "inicio": inicio if inicio is not None else base.get("inicio"),
            "fin": fin if fin is not None else base.get("fin"),
            "tamano_nativo": tam,
            "personas": _int_csv(primero.get("personas")),
            "rostros_visibles": _int_csv(primero.get("rostros_visibles")),
            "rostro_px": _float_csv(primero.get("rostro_px")),
            "iluminacion": str(primero.get("iluminacion") or "").strip(),
            "desenfoque": str(primero.get("desenfoque") or "").strip(),
            "identificable": str(primero.get("identificable") or "").strip(),
            "visibilidad": str(primero.get("visibilidad") or "").strip(),
            "grupo": bool(grupo),
            "referencia": ref,
            "anotaciones": anots,
            "origen_seleccion": str(
                base.get("origen_seleccion") or "intervalo_continuo").strip(),
            "origen_etiqueta": str(
                base.get("origen_etiqueta") or "").strip(),
            "etiqueta_dudosa": bool(_bool_csv(
                primero.get("etiqueta_dudosa")) or False),
            "revisado": bool(_bool_csv(primero.get("revisado")) or False),
        }
        if str(primero.get("pista_id") or "").strip():
            paso["pista_id"] = str(primero.get("pista_id")).strip()
        part = str(primero.get("particion") or "").strip()
        if part:
            paso["particion"] = part
        ds = _bool_csv(primero.get("disparo_sistema"))
        if "disparo_sistema" in primero and ds is not None:
            paso["disparo_sistema"] = ds
        cvp = _bool_csv(primero.get("captura_valida"))
        if cvp is not None:
            paso["captura_valida"] = cvp
        # Si el paso es un negativo con un único renglón sin bbox, no manda
        # anotaciones ficticias con bbox nula (la validación lo comprueba).
        if paso["rostros_visibles"] == 0:
            paso["referencia"] = None
        errs = bench.validar_paso_s03(paso)
        if errs:
            errores.append({"id": pid, "errores": errs})
        else:
            pasos.append(paso)
    return pasos, errores


def instrucciones(metas=None) -> str:
    metas = metas or bench.META_PASOS
    return f"""# Banco de evaluación V4/S03 — instrucciones de etiquetado humano

Material autorizado: los vídeos/segmentos deben permanecer SOLO en su entorno
autorizado (producción/servidor local autorizado). No copies vídeos, rostros,
vectores, credenciales ni URLs a Git, al panel ni a informes. El manifiesto usa
`video_id` opaco y `id` de paso anónimo.

## 1. Selección ya hecha (sin mirar detecciones)
La plantilla CSV se generó de tramos continuos con `origen_seleccion=
intervalo_continuo`, independiente de disparos/eventos. Las cámaras sin
detecciones del sistema también están incluidas (si hay material continuo).
`disparo_sistema` es solo inventario operativo: NO es verdad de referencia.

## 2. Qué debes rellenar en cada fila (una fila por persona-paso)
- `personas`: número total de personas en el intervalo (0 en negativos).
- `rostros_visibles`: caras visibles (0 si no hay; <= personas).
- `rostro_px`: lado mayor nativo de la cara en píxeles (0 si no hay).
- `iluminacion`: buena|media|baja|contraluz|nocturna|ir.
- `desenfoque`: ninguno|leve|moderado|severo|desconocido.
- `identificable`: si|no|dudosa (evaluación humana; nunca del detector).
- `visibilidad`: completa|parcial|nuca|oculta|no_aplica.
- `grupo`: 1 si >=2 personas, 0 si no.
- `bbox_x1,bbox_y1,bbox_x2,bbox_y2`: caja nativa de referencia de esa persona
  (o `foto_ref_id` si se adjunta fuera del CSV). En grupos, cada persona lleva
  su propia caja y **una foto no puede cubrir dos personas**.
- `origen_etiqueta`: `humano` o `revision_humana` (nunca `detector`/`sistema`).
- `etiqueta_dudosa`: 1 si hay ambigüedad de segmentación/identidad; se revisará
  manualmente.
- `revisado`: 1 cuando hayas revisado la fila.
- `captura_valida`: (opcional, solo evaluación) 1/0 si el sistema produjo una
  captura válida de esa persona; déjalo vacío si aún no se evaluó.

Para grupos: duplica la fila con el mismo `id`, distintos `persona_paso_id`
(o déjalo vacío y se asigna), y `personas`/`rostros_visibles` coherentes.
Para negativos: una fila con `personas=0`, `rostros_visibles=0`, `rostro_px=0`,
`identificable=no`, `visibilidad=no_aplica`, `grupo=0`.

## 3. Congelar tolerancias (antes de ajustar)
Propuesta de emparejamiento uno-a-uno por persona (temporal + espacial):
- Ventana temporal de emparejamiento: ±0.5 s entre el instante del paso y la
  detección/publicación de esa persona (ajustar tras revisión manual).
- Solape espacial mínimo (IoU) bbox de referencia vs bbox detectada: 0.3.
- Una detección/photo solo puede emparejarse con una persona del grupo
  (emparejamiento máximo bipartito; si refs ambiguas, revisar a mano).
- Todo par ambiguo (empates/vecinos solapados) se marca `etiqueta_dudosa=1` y
  se revisa manualmente; no se decide por score.
- Congela estas tolerancias en el conjunto de ajuste y no las cambies con el
  conjunto de validación.

## 4. Particiones y reserva independiente
Metas: diagnóstico {metas.get('diagnostico')}, ajuste {metas.get('ajuste')},
validación independiente {metas.get('validacion')} pasos, 42 cámaras.
El reparto es por vídeo/día/recorrido completo (sin fuga entre particiones).
`validacion` queda RESERVADA para S15: no ajustes parámetros con ella. Si se
retoca algo tras reservar, hay que renovar la reserva.

## 5. Importar y validar (fuera de Git)
```bash
python3 -m motor.audit.banco_anotacion --ruta <repo> \\
  --importar-csv <ruta_fuera_de_git>/banco_s03_plantilla.csv \\
  --salida-jsonl <ruta_fuera_de_git>/banco_s03.jsonl
python3 -m motor.audit.capture_benchmark --banco <ruta_fuera_de_git>/banco_s03.jsonl \\
  --validar-s03 --camaras-esperadas "1:14,15;3:35,36" --split-v2 --json
```

Estado actual sin vídeos/etiquetas humanas: PARCIAL. No se han inventado
etiquetas ni se ha usado la salida del detector como verdad de referencia.
"""


def _esta_dentro(path: str, raiz: str) -> bool:
    p = os.path.realpath(os.path.abspath(path))
    r = os.path.realpath(os.path.abspath(raiz))
    return p == r or p.startswith(r + os.sep)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".",
                    help="raíz del proyecto (para impedir salida dentro de Git)")
    ap.add_argument("--segmentos", default=None,
                    help="JSON con tramos continuos autorizados (lista/dict)")
    ap.add_argument("--camaras-esperadas", default=None,
                    help="ej. '1:14,15;3:35,36'")
    ap.add_argument("--duracion", type=float, default=6.0,
                    help="duración del intervalo seleccionado (s)")
    ap.add_argument("--max-por-camara", type=int, default=0)
    ap.add_argument("--semilla", default=0)
    ap.add_argument("--salto", default="", help="sal para ids opacos")
    ap.add_argument("--out", default=None,
                    help="prefijo de salida fuera de Git (CSV+inventario+md)")
    ap.add_argument("--importar-csv", default=None)
    ap.add_argument("--salida-jsonl", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--forzar-dentro", action="store_true",
                    help="permite salida dentro del repo (solo tests)")
    args = ap.parse_args(argv)

    def _comprobar_out(path):
        if not path:
            return True
        if _esta_dentro(path, args.ruta) and not args.forzar_dentro:
            print("error: la salida del banco debe quedar fuera de Git "
                  f"({args.ruta})", file=sys.stderr)
            return False
        return True

    if args.importar_csv:
        if not _comprobar_out(args.salida_jsonl):
            return 2
        try:
            filas = _leer_csv(args.importar_csv)
        except OSError as exc:
            print(f"error leyendo CSV: {exc}", file=sys.stderr)
            return 1
        pasos, errores = csv_a_banco(filas)
        resumen = {
            "version": VERSION,
            "filas": len(filas),
            "pasos_validos": len(pasos),
            "pasos_invalidos": len(errores),
            "errores": errores[:50],
        }
        if args.salida_jsonl and pasos:
            os.makedirs(os.path.dirname(os.path.abspath(args.salida_jsonl)),
                        exist_ok=True)
            tmp = args.salida_jsonl + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                for p in pasos:
                    fh.write(json.dumps(p, ensure_ascii=False) + "\n")
            os.replace(tmp, args.salida_jsonl)
        if args.json:
            print(json.dumps(resumen, ensure_ascii=False, indent=1))
        else:
            print(f"filas={len(filas)} válidos={len(pasos)} "
                  f"inválidos={len(errores)}")
            for e in errores[:10]:
                print(f"  {e['id']}: {'; '.join(e['errores'])}")
        return 0 if pasos and not errores else 2

    if not args.segmentos:
        print("error: indica --segmentos o --importar-csv", file=sys.stderr)
        return 2
    try:
        with open(args.segmentos, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error leyendo segmentos: {exc}", file=sys.stderr)
        return 1
    if isinstance(data, dict):
        segmentos = data.get("segmentos") or data.get("segments") or []
    elif isinstance(data, list):
        segmentos = data
    else:
        segmentos = []
    sel = seleccionar_intervalos(
        segmentos, duracion=args.duracion,
        max_por_camara=args.max_por_camara, semilla=args.semilla,
        camaras_esperadas=args.camaras_esperadas, salto=args.salto)
    filas = plantilla_csv(sel["intervalos"])
    salida = {"version": VERSION, "inventario": sel["inventario"]}
    if args.out:
        if not _comprobar_out(args.out):
            return 2
        pref = args.out
        escribir_csv(filas, pref + "_plantilla.csv")
        with open(pref + "_inventario.json", "w", encoding="utf-8") as fh:
            json.dump(salida, fh, ensure_ascii=False, indent=1)
        with open(pref + "_instrucciones.md", "w", encoding="utf-8") as fh:
            fh.write(instrucciones())
        salida["ficheros"] = {
            "plantilla_csv": pref + "_plantilla.csv",
            "inventario_json": pref + "_inventario.json",
            "instrucciones_md": pref + "_instrucciones.md",
        }
    if args.json:
        print(json.dumps(salida, ensure_ascii=False, indent=1))
    else:
        inv = sel["inventario"]
        print(f"segmentos={inv['segmentos']} intervalos={inv['intervalos']} "
              f"cámaras={len(inv['camaras_presentes'])} "
              f"ausentes={len(inv['camaras_ausentes'])}")
        if args.out:
            print(f"plantilla/instrucciones en {args.out}_*")
    return 0


if __name__ == "__main__":
    sys.exit(main())
