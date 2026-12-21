#!/usr/bin/env python3
"""RF V4.7 F09 — medición independiente del objetivo de cobertura de caras.

Herramienta de SOLO LECTURA. Separa dos cosas que NO deben confundirse:

  * métricas del pipeline (eventos, evidencia, colas, identidad, HQ, readback):
    describen el proceso, NO cuántas caras visibles se capturaron;
  * cobertura real de caras: solo se puede medir con un BANCO ETIQUETADO
    (humano) que incluya pasos que NO generaron evento y etiquete tamaño,
    nitidez e identidad.

Si no existe banco etiquetado, el informe declara ``cobertura_medida=False`` y
NO inventa porcentajes. El porcentaje de cobertura de EVENTOS nunca se presenta
como cobertura de CARAS.

Formato del banco (JSONL; una línea por paso/cara visible)::

    {"id": "paso-1", "camera_id": "15", "local_id": 1, "rostro_px": 38,
     "nitidez": "borrosa", "desenfoque": 1, "detectado": true,
     "genero_evento": true, "evidencia": true, "evidencia_perdida_motivo": "",
     "identidad": "P1", "identidad_real": "P1", "duplicado": false,
     "fusion_incorrecta": false, "ts": 1797880000.0, "generacion": "g1"}

Uso:
    python3 -m motor.audit.objetivo_cobertura --ruta . --local-id 1
    python3 -m motor.audit.objetivo_cobertura --banco /ruta/banco.jsonl --json
    python3 -m motor.audit.objetivo_cobertura --plantilla /ruta/plantilla.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict

# Perillas de tamaño (px del lado mayor del rostro) compartidas con F07.
BUCKETS = (("<24", 24), ("24-39", 40), ("40-55", 56), (">=56", 10 ** 9))


def _bucket(px) -> str:
    try:
        v = float(px)
    except (TypeError, ValueError):
        return "desconocido"
    for name, hi in BUCKETS:
        if v < hi:
            return name
    return ">=56"


def _nitidez_key(paso: dict) -> str:
    n = str(paso.get("nitidez") or "").strip().lower()
    if n in ("borrosa", "baja", "bajo"):
        return "borrosa"
    if n in ("nitida", "nítida", "alta", "alto"):
        return "nitida"
    try:
        if float(paso.get("desenfoque", 0) or 0) > 0:
            return "borrosa"
    except (TypeError, ValueError):
        pass
    return "desconocida"


def cargar_banco(path: str) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict):
                out.append(d)
    return out


def evaluar_banco(pasos: list[dict]) -> dict:
    """Calcula recall por tamaño/nitidez, evidencia e identidad desde el banco."""
    total = len(pasos)
    detectadas = sum(1 for p in pasos if p.get("detectado"))
    con_evento = sum(1 for p in pasos if p.get("genero_evento"))
    con_evid = sum(1 for p in pasos if p.get("evidencia"))
    perdidas: dict = defaultdict(int)
    for p in pasos:
        if p.get("detectado") and not p.get("evidencia"):
            perdidas[str(p.get("evidencia_perdida_motivo") or "desconocido")] += 1
    # Recall por tamaño y nitidez (caras visibles = denomindador real).
    por_tam: dict = {}
    for name, _hi in BUCKETS:
        sub = [p for p in pasos if _bucket(p.get("rostro_px")) == name]
        if sub:
            det = sum(1 for p in sub if p.get("detectado"))
            por_tam[name] = {"visibles": len(sub), "detectadas": det,
                             "recall": round(det / len(sub), 4)}
    por_nit: dict = {}
    for key in ("borrosa", "nitida", "desconocida"):
        sub = [p for p in pasos if _nitidez_key(p) == key]
        if sub:
            det = sum(1 for p in sub if p.get("detectado"))
            por_nit[key] = {"visibles": len(sub), "detectadas": det,
                            "recall": round(det / len(sub), 4)}
    # Identidad: solo sobre pasos etiquetados con identidad_real.
    ident_n = correctas = falsas = duplicados = fusiones = 0
    for p in pasos:
        real = p.get("identidad_real")
        if real is None:
            continue
        ident_n += 1
        asign = p.get("identidad")
        if p.get("fusion_incorrecta"):
            fusiones += 1
        elif asign == real:
            correctas += 1
        elif asign not in (None, "", "sin_rostro"):
            falsas += 1
        if p.get("duplicado"):
            duplicados += 1
    return {
        "caras_visibles": total,
        "caras_detectadas": detectadas,
        "recall_global": round(detectadas / total, 4) if total else None,
        "pasos_con_evento": con_evento,
        "pasos_con_evidencia": con_evid,
        "evidencia_perdida": sum(perdidas.values()),
        "evidencia_perdida_por_motivo": dict(perdidas),
        "recall_por_tamano": por_tam,
        "recall_por_nitidez": por_nit,
        "identidad": {
            "etiquetadas": ident_n,
            "correctas": correctas,
            "falsas_asignaciones": falsas,
            "fusiones_incorrectas": fusiones,
            "duplicados": duplicados,
        },
    }


def informe_pipeline(ruta: str, local_id=1) -> dict:
    """Métricas del PIPELINE (no son cobertura de caras). Solo lectura."""
    out = {"local_id": local_id, "metricas_pipeline": {},
           "nota": "Métricas de eventos/proceso; NO son cobertura de caras."}
    try:
        from motor.core import capture_metrics as cm
        est = cm.descubrir_estado_clasico(str(ruta), str(local_id),
                                          permitir_php=True)
        if isinstance(est, dict) and est:
            out["metricas_pipeline"] = {
                "modo": est.get("mode"),
                "generacion": est.get("generation"),
                "camaras": len(est.get("cameras") or []),
                "classic": est.get("classic") or {},
            }
    except Exception:  # noqa: BLE001
        pass
    return out


def informe(ruta: str = ".", local_id=1, banco_path: str | None = None) -> dict:
    base = {
        "schema": "objetivo_cobertura_v1",
        "pipeline": informe_pipeline(ruta, local_id),
        "cobertura_medida": False,
        "motivo": ("sin banco etiquetado humano: la cobertura/precision real "
                   "de caras NO esta medida; no se inventan porcentajes"),
        "banco": None,
        "limitaciones_fisicas": [
            "resolucion del sensor/substream", "optica y distancia",
            "iluminacion/contraluz/nocturna", "oclusion y movimiento",
        ],
    }
    if banco_path and os.path.isfile(banco_path):
        pasos = cargar_banco(banco_path)
        if pasos:
            base["cobertura_medida"] = True
            base["motivo"] = ""
            base["banco"] = {"ruta": banco_path, "origen": "etiquetado",
                             "pasos": len(pasos),
                             **evaluar_banco(pasos)}
    return base


def plantilla_anotacion(path: str) -> str:
    """Escribe una plantilla JSONL vacía para anotación humana (no auto-rellena)."""
    campos = {
        "id": "", "camera_id": "", "local_id": 1, "rostro_px": None,
        "nitidez": "", "desenfoque": None, "detectado": None,
        "genero_evento": None, "evidencia": None,
        "evidencia_perdida_motivo": "", "identidad": None,
        "identidad_real": None, "duplicado": None,
        "fusion_incorrecta": None, "ts": None, "generacion": "",
    }
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(campos, ensure_ascii=False) + "\n")
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cobertura de caras (solo lectura)")
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default=1)
    ap.add_argument("--banco", default=None)
    ap.add_argument("--plantilla", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.plantilla:
        p = plantilla_anotacion(args.plantilla)
        print(p)
        return 0
    rep = informe(args.ruta, args.local_id, args.banco)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print("Cobertura medida:", rep["cobertura_medida"])
        if not rep["cobertura_medida"]:
            print("Motivo:", rep["motivo"])
        else:
            b = rep["banco"]
            print("Recall global:", b["recall_global"],
                  "por tamaño:", b["recall_por_tamano"],
                  "por nitidez:", b["recall_por_nitidez"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
