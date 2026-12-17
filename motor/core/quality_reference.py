"""Referencia de calidad para el pipeline de reconocimiento facial.

Este módculo define un marco para registrar casos de prueba representativos y
comparar los resultados del motor contra expectativas. No incluye datos
personales: los casos reales se cargan desde un directorio externo configurado
mediante ``RF_QUALITY_REF_DIR``.

Los casos permiten detectar regresiones cuando se añaden optimizaciones de
rendimiento. Las dimensiones evaluables son:

- deteccion     : ¿se detectan las caras esperadas?
- identificacion: ¿se identifican correctamente las personas conocidas?
- agrupacion    : ¿se agrupan las detecciones de una misma persona?
- cruce_linea   : ¿se detectan correctamente los cruces de línea?
"""
from __future__ import annotations

import dataclasses
import json
import os
from typing import Any


@dataclasses.dataclass(frozen=True, slots=True)
class QualityCase:
    """Caso de referencia de calidad."""

    case_id: str
    description: str
    source_path: str
    dimensions: list[str]
    expected_faces: int | None
    expected_persons: list[str] | None
    expected_crossings: dict[str, int] | None
    tags: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "description": self.description,
            "source_path": self.source_path,
            "dimensions": self.dimensions,
            "expected_faces": self.expected_faces,
            "expected_persons": self.expected_persons,
            "expected_crossings": self.expected_crossings,
            "tags": self.tags,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "QualityCase":
        return cls(
            case_id=str(d["case_id"]),
            description=str(d.get("description", "")),
            source_path=str(d["source_path"]),
            dimensions=list(d.get("dimensions") or []),
            expected_faces=int(d["expected_faces"]) if d.get("expected_faces") is not None else None,
            expected_persons=list(d["expected_persons"]) if d.get("expected_persons") is not None else None,
            expected_crossings=dict(d["expected_crossings"]) if d.get("expected_crossings") is not None else None,
            tags=list(d.get("tags") or []),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class QualityResult:
    """Resultado de evaluar un caso de referencia."""

    case_id: str
    dimension: str
    passed: bool
    score: float
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "dimension": self.dimension,
            "passed": self.passed,
            "score": self.score,
            "details": self.details,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class QualityReport:
    """Informe agregado de calidad."""

    evaluated_at: float
    total: int
    passed: int
    failed: int
    by_dimension: dict[str, dict[str, int]]
    results: list[QualityResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at": self.evaluated_at,
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "by_dimension": self.by_dimension,
            "results": [r.to_dict() for r in self.results],
        }

    def write(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, ensure_ascii=False, indent=2)


class QualityReference:
    """Colección de casos de referencia y evaluador."""

    def __init__(self, cases: list[QualityCase] | None = None):
        self.cases = cases or []

    def add(self, case: QualityCase) -> None:
        self.cases.append(case)

    def load_from_dir(self, directory: str) -> None:
        """Carga casos desde ficheros ``*.json`` de un directorio."""
        if not os.path.isdir(directory):
            return
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(directory, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, list):
                    for item in data:
                        self.add(QualityCase.from_dict(item))
                else:
                    self.add(QualityCase.from_dict(data))
            except (OSError, json.JSONDecodeError, KeyError):
                continue

    def evaluate_detection(
        self,
        case: QualityCase,
        detected_faces: int,
    ) -> QualityResult:
        expected = case.expected_faces
        if expected is None:
            return QualityResult(
                case_id=case.case_id,
                dimension="deteccion",
                passed=True,
                score=1.0,
                details={"expected": None, "detected": detected_faces},
            )
        # Tolerancia: al menos el 80% de las caras esperadas.
        score = min(1.0, detected_faces / max(1, expected))
        passed = detected_faces >= expected * 0.8
        return QualityResult(
            case_id=case.case_id,
            dimension="deteccion",
            passed=passed,
            score=round(score, 3),
            details={"expected": expected, "detected": detected_faces},
        )

    def evaluate_identification(
        self,
        case: QualityCase,
        detected_persons: list[str],
    ) -> QualityResult:
        expected = case.expected_persons
        if expected is None:
            return QualityResult(
                case_id=case.case_id,
                dimension="identificacion",
                passed=True,
                score=1.0,
                details={"expected": None, "detected": detected_persons},
            )
        expected_set = set(expected)
        detected_set = set(detected_persons)
        if not expected_set:
            score = 1.0 if not detected_set else 0.0
        else:
            score = len(expected_set & detected_set) / len(expected_set)
        return QualityResult(
            case_id=case.case_id,
            dimension="identificacion",
            passed=score >= 0.8,
            score=round(score, 3),
            details={"expected": sorted(expected_set), "detected": sorted(detected_set)},
        )

    def evaluate(
        self,
        case_results: dict[str, dict[str, Any]],
    ) -> QualityReport:
        """Evalúa una colección de resultados contra los casos cargados.

        ``case_results`` es un dict ``{case_id: {dimension: valor, ...}}``.
        """
        import time

        results: list[QualityResult] = []
        by_dimension: dict[str, dict[str, int]] = {}
        passed_total = 0
        failed_total = 0

        for case in self.cases:
            res = case_results.get(case.case_id, {})
            if "deteccion" in case.dimensions and "detected_faces" in res:
                r = self.evaluate_detection(case, res["detected_faces"])
                results.append(r)
                by_dimension.setdefault(r.dimension, {"passed": 0, "failed": 0})
                by_dimension[r.dimension]["passed" if r.passed else "failed"] += 1
                if r.passed:
                    passed_total += 1
                else:
                    failed_total += 1
            if "identificacion" in case.dimensions and "detected_persons" in res:
                r = self.evaluate_identification(case, res["detected_persons"])
                results.append(r)
                by_dimension.setdefault(r.dimension, {"passed": 0, "failed": 0})
                by_dimension[r.dimension]["passed" if r.passed else "failed"] += 1
                if r.passed:
                    passed_total += 1
                else:
                    failed_total += 1

        return QualityReport(
            evaluated_at=time.time(),
            total=len(results),
            passed=passed_total,
            failed=failed_total,
            by_dimension=by_dimension,
            results=results,
        )


# ===========================================================================
# V3/F9 — Protocolo de evaluación manual ciega y separación ajuste/validación
# ===========================================================================

BLIND_EVAL_OPTIONS = (
    "A_mejor",
    "B_mejor",
    "empate",
    "ambas_invalidas",
)

BLIND_EVAL_PROTOCOL = """\
Protocolo de evaluación manual ciega — V3/F9 (mejor fotografía del recorrido)
===========================================================================
Objetivo: medir si la selección F9 elige mejores fotografías que el flujo
anterior sin sesgar la decisión del evaluador.

1. Muestra: emparejar resultados ORIGINALES (flujo previo) y NUEVOS (F9) del
   mismo caso (mismo avistamiento/pase). No se inventan casos ni resultados.
2. Cegado: `write_blind_eval_manifest` asigna un `blind_id` por par y ordena
   aleatoriamente A/B con semilla fija; la clave (`key.json`) separa qué lado es
   original y cuál nuevo y NO se entrega al evaluador.
3. Presentación: cada ítem muestra A y B a igual tamaño/encuadre, sin metadatos
   de origen, score, nombre de persona ni timestamp visible.
4. Respuesta por ítem: `A_mejor`, `B_mejor`, `empate` o `ambas_invalidas`.
5. Análisis: se compara la proporción de `NUEVO_mejor` frente a
   `ORIGINAL_mejor` y empates; no se modifica la muestra tras ver resultados.
6. Cualquier ajuste de pesos se hace SOLO con el conjunto de ajuste
   (`tuning`), nunca con el de validación ciego; el protocolo no debe alterarse
   tras observar la validación.
"""


def split_tuning_validation(cases: list, *, validation_ratio: float = 0.25,
                            seed: int = 0) -> tuple[list, list]:
    """Divide casos en (ajuste, validación) de forma determinista y sin solape.

    La calibración de pesos F9 solo puede usar el conjunto de ajuste; el de
    validación se reserva para medir. Devuelve listas nuevas (no modifica la
    entrada). Si hay <2 casos, validación queda vacía.
    """
    import random

    items = list(cases or [])
    if len(items) < 2:
        return items, []
    r = max(0.0, min(0.9, float(validation_ratio)))
    n_val = max(1, min(len(items) - 1, int(round(len(items) * r))))
    idx = list(range(len(items)))
    random.Random(int(seed)).shuffle(idx)
    val_set = set(idx[:n_val])
    tuning = [x for i, x in enumerate(items) if i not in val_set]
    validation = [x for i, x in enumerate(items) if i in val_set]
    return tuning, validation


def write_blind_eval_manifest(pairs: list, manifest_path: str,
                              key_path: str, *, seed: int = 0,
                              require_existing: bool = False) -> dict:
    """Genera manifiesto ciego A/B y su clave a partir de pares original/nuevo.

    ``pairs``: lista de dicts ``{"case_id": ..., "original": ruta_o_ref,
    "new": ruta_o_ref}``. El orden A/B se aleatoriza con ``seed``; el manifiesto
    no contiene de qué lado está el original. Devuelve resumen con conteos.
    No evalúa ni inventa respuestas humanas.
    """
    import random

    rng = random.Random(int(seed))
    manifest = []
    key = []
    for i, p in enumerate(pairs or []):
        if not isinstance(p, dict):
            continue
        orig = p.get("original")
        new = p.get("new")
        if not orig or not new:
            continue
        if require_existing and not (os.path.exists(str(orig))
                                     and os.path.exists(str(new))):
            continue
        case_id = str(p.get("case_id") or f"caso_{i}")
        swap = rng.random() < 0.5
        blind_id = f"B{i:04d}"
        left, right = (new, orig) if swap else (orig, new)
        manifest.append({
            "blind_id": blind_id,
            "A": str(left),
            "B": str(right),
            "respuesta": None,
            "opciones": list(BLIND_EVAL_OPTIONS),
        })
        key.append({
            "blind_id": blind_id,
            "case_id": case_id,
            "original": str(orig),
            "new": str(new),
            "orden": "nuevo_A" if swap else "original_A",
        })
    os.makedirs(os.path.dirname(os.path.abspath(manifest_path)) or ".",
                exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    os.makedirs(os.path.dirname(os.path.abspath(key_path)) or ".",
                exist_ok=True)
    with open(key_path, "w", encoding="utf-8") as fh:
        json.dump(key, fh, ensure_ascii=False, indent=2)
    return {"n": len(manifest), "manifest": str(manifest_path),
            "key": str(key_path), "seed": int(seed)}


def write_blind_eval_protocol(path: str) -> None:
    """Escribe el protocolo de evaluación manual ciega (texto versionable)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".",
                exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(BLIND_EVAL_PROTOCOL)


def tally_blind_eval(manifest: list, key: list) -> dict:
    """Cuenta respuestas del manifiesto ciego separando original vs nuevo."""
    by_id = {str(k.get("blind_id")): k for k in (key or [])
             if isinstance(k, dict)}
    counts = {"n": 0, "respondidos": 0, "original_mejor": 0,
              "nuevo_mejor": 0, "empate": 0, "ambas_invalidas": 0,
              "sin_respuesta": 0}
    for row in (manifest or []):
        if not isinstance(row, dict):
            continue
        counts["n"] += 1
        ans = row.get("respuesta")
        if not ans:
            counts["sin_respuesta"] += 1
            continue
        counts["respondidos"] += 1
        if ans == "empate":
            counts["empate"] += 1
        elif ans == "ambas_invalidas":
            counts["ambas_invalidas"] += 1
        elif ans in ("A_mejor", "B_mejor"):
            k = by_id.get(str(row.get("blind_id"))) or {}
            lado = "A" if ans == "A_mejor" else "B"
            if k.get("orden") == "nuevo_A":
                es_nuevo = lado == "A"
            else:
                es_nuevo = lado == "B"
            if es_nuevo:
                counts["nuevo_mejor"] += 1
            else:
                counts["original_mejor"] += 1
        else:
            counts["sin_respuesta"] += 1
    return counts
