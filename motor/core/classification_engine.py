"""Motor de decisión de identidad reutilizable.

Extrae la decisión que antes vivía dentro de `motor/clasificador.py` para que la
usen por igual el clasificador legacy y el sink del pipeline de stream, sin
duplicar reglas ni umbrales.

No hace E/S, no carga modelos y no toca ficheros: recibe embeddings ya
calculados y un `store` (galería) inyectable. Es determinista y testeable en
aislamiento.

Ramas (idénticas al clasificador):
1. `low_quality` → `uncertain` (nunca match; va a revisión).
2. coincidencia exacta con UNA persona → `match` directo.
3. cascada activada → delega en `cascade_runner`.
4. por defecto → `match_group` (pose-consciente si `zones_enabled`).
"""
from __future__ import annotations

import dataclasses
from typing import Callable

import numpy as np

from motor.core.matching import (
    LayerScore,
    MatchResult,
    face_confidence,
    face_scores_per_person,
    match_group,
    select_candidates,
)


def aggregate_scores(embeddings, store, cfg, pose: str | None = None) -> dict[str, float]:
    """Similitud por persona agregada con MAX entre las caras del grupo.

    Mismo criterio que el clasificador: una cara fuerte no se diluye por otras
    débiles de la misma batería.
    """
    agg: dict[str, list[float]] = {}
    for q in embeddings:
        for cod, s in face_scores_per_person(q, store, cfg, pose).items():
            agg.setdefault(cod, []).append(s)
    return {cod: float(np.max(v)) for cod, v in agg.items()}


@dataclasses.dataclass(frozen=True, slots=True)
class DecisionInput:
    """Entradas ya calculadas de una decisión de identidad."""

    embeddings: list
    pose: str | None = None
    sharpness: float = 0.0
    low_quality: bool = False
    exact_persons: tuple[str, ...] = ()
    best_exact: float = 0.0
    # Devuelve (resultado, scores_por_persona). Solo si la cascada está activa.
    cascade_runner: Callable[[], tuple[MatchResult, dict[str, float]]] | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class Decision:
    result: MatchResult
    face_scores: dict[str, float]


class ClassificationEngine:
    """Decide identidad a partir de embeddings y una galería inyectada."""

    def __init__(self, store, cfg):
        self.store = store
        self.cfg = cfg

    def decide(self, inp: DecisionInput) -> Decision:
        cfg = self.cfg
        embs = inp.embeddings

        if inp.low_quality:
            scores = aggregate_scores(embs, self.store, cfg, inp.pose)
            result = MatchResult(
                verdict="uncertain", person=None, best_score=0.0, second_score=0.0,
                scores=dict(scores), confidence=0.0,
                layer_scores={"cara": LayerScore(score=0.0, confidence=0.0)},
                candidates=select_candidates(scores, cfg),
            )
            return Decision(result, scores)

        if len(inp.exact_persons) == 1:
            scores = aggregate_scores(embs, self.store, cfg, inp.pose)
            result = MatchResult(
                verdict="match", person=inp.exact_persons[0],
                best_score=float(inp.best_exact), second_score=0.0,
                scores=dict(scores), confidence=1.0,
                layer_scores={"cara": LayerScore(score=float(inp.best_exact),
                                                 confidence=1.0)},
                candidates=[inp.exact_persons[0]],
            )
            return Decision(result, scores)

        if getattr(cfg, "cascade_enabled", False) and inp.cascade_runner is not None:
            result, scores = inp.cascade_runner()
            return Decision(result, dict(scores))

        result = match_group(embs, self.store, cfg)
        if getattr(cfg, "zones_enabled", False):
            result = match_group(embs, self.store, cfg,
                                 sharpness=inp.sharpness, pose=inp.pose)

        scores = aggregate_scores(embs, self.store, cfg, inp.pose)
        s1 = result.best_score
        s2 = result.second_score
        result.layer_scores = {
            "cara": LayerScore(score=s1,
                               confidence=face_confidence(s1, s2, inp.sharpness, cfg))
        }
        result.candidates = select_candidates(scores, cfg)
        return Decision(result, scores)


def debe_crear_identidad(verdict: str, person: str | None, cfg,
                         hay_galeria: bool = True, low_quality: bool = False) -> bool:
    """Guarda anti-fragmentación: ¿este veredicto debe crear/actualizar identidad?

    - Baja calidad: nunca (su embedding no discrimina).
    - Galería vacía (bootstrap): siempre.
    - `match` con persona: siempre.
    - Resto: solo con `cfg.autoenroll_new`.
    """
    if low_quality:
        return False
    if not hay_galeria:
        return True
    if verdict == "match" and person is not None:
        return True
    return bool(getattr(cfg, "autoenroll_new", False))
