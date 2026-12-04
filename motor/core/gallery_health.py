"""Salud de galerías: coherencia, outliers y división de identidades (2026-12-04).

Medido en producción: una galería contaminada (una cara de cada persona) actúa
como IMÁN. Con el término `max` del scoring, cualquier cara nueva hace match
contra ella y el error se retroalimenta. Personas 7 de la ronda 3: 21 fotos
ajenas con scores 0,52-0,79.

Este módulo mide la coherencia interna de cada galería y detecta:
  - galerías sospechosas (coherencia < umbral) -> cuarentena de scoring;
  - encodings OUTLIER (no se parecen a la mediana de su propia galería);
  - grupos internos separados -> división en dos identidades.

No escribe nada por sí mismo: devuelve planes para que los aplique la
herramienta de auditoría (con snapshot) o la consolidación.
"""
from __future__ import annotations

import numpy as np


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def gallery_matrix(store, cod: str) -> np.ndarray | None:
    p = store.person(cod) or {}
    enc = p.get("encodings") or []
    if not enc:
        return None
    E = np.stack([_unit(e) for e in enc])
    return E


def coherence(store, cod: str) -> float:
    """Coherencia interna: mediana de los cosenos entre pares de la galería.

    Una galería limpia de la misma persona en poses distintas ronda 0,40-0,55
    (medido); una contaminada con una cara de cada persona baja de 0,10.
    Devuelve 1.0 para 0/1 encodings (no hay evidencia de incoherencia).
    """
    E = gallery_matrix(store, cod)
    if E is None or len(E) < 2:
        return 1.0
    S = E @ E.T
    iu = np.triu_indices(len(E), 1)
    return float(np.median(S[iu]))


def outliers(store, cod: str, min_cos: float = 0.15) -> list[int]:
    """Índices de encodings que no se parecen a la mediana del resto.

    Para cada encoding se calcula su coseno con el centroide del resto
    (leave-one-out); si queda por debajo de `min_cos` es un outlier probable.
    """
    E = gallery_matrix(store, cod)
    if E is None or len(E) < 4:
        return []
    out = []
    for i in range(len(E)):
        rest = np.delete(E, i, axis=0)
        c = rest.mean(axis=0)
        n = float(np.linalg.norm(c))
        if n <= 1e-12:
            continue
        if float(E[i] @ (c / n)) < min_cos:
            out.append(i)
    return out


def split_plan(store, cod: str, cos: float = 0.45,
               min_group: int = 3) -> list[list[int]] | None:
    """Divide la galería en 2 grupos si hay dos bloques claramente separados.

    Devuelve [[índices_grupo_A], [índices_grupo_B]] o None. Usa el par de
    encodings más lejanos como semillas y asigna por coseno (enlace al
    centroide). Exige `min_group` en ambos lados para no trocear una persona
    con dos poses legítimamente distintas.
    """
    E = gallery_matrix(store, cod)
    if E is None or len(E) < 2 * min_group:
        return None
    S = E @ E.T
    i, j = np.unravel_index(int(np.argmin(S)), S.shape)
    if i == j:
        return None
    a, b = _unit(E[i]), _unit(E[j])
    ga, gb = [], []
    for k in range(len(E)):
        ca = float(E[k] @ a)
        cb = float(E[k] @ b)
        if ca >= cb:
            ga.append(k)
        else:
            gb.append(k)
    if len(ga) < min_group or len(gb) < min_group:
        return None
    # separación: los dos subgrupos no deben ser compatibles entre sí
    ca = _unit(np.stack([E[k] for k in ga]).mean(axis=0))
    cb = _unit(np.stack([E[k] for k in gb]).mean(axis=0))
    if float(ca @ cb) >= cos:
        return None
    return [ga, gb]


def report(store, cods=None, min_coh: float = 0.30) -> list[dict]:
    """Informe por persona (para auditoría / panel)."""
    out = []
    for cod in (cods if cods is not None else store.persons()):
        E = gallery_matrix(store, cod)
        if E is None:
            continue
        out.append({
            "cod": cod,
            "n": int(len(E)),
            "coherence": round(coherence(store, cod), 3),
            "suspect": coherence(store, cod) < float(min_coh),
            "outliers": outliers(store, cod),
            "split": split_plan(store, cod),
        })
    return out
