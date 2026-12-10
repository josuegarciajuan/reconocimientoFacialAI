"""Proyección métrica auto-supervisada (F4.2.1, 2026-12-10).

Un mapa lineal 512×d aprendido OFFLINE desde las pistas (`session_key`):
  - positivos: misma pista, frames distintos, Δt corto, sin conflicto de frame;
  - negativos: misma frame con pistas distintas, otras pistas/personas.

El objetivo es separar mejor las poses difíciles (perfil/cross-pose) sin subir
los falsos match. En runtime:

  - `RF_PROJECTION=off` (default): no se usa;
  - `shadow`: calcula y registra, no decide;
  - `active`: ensemble `alpha·proj + (1-alpha)·raw` con umbrales recalibrados.

Fallback SIEMPRE al embedding crudo si falta el modelo o algo falla.
"""
from __future__ import annotations

import json
import os

import numpy as np


class Projection:
    """Matriz de proyección lineal (d_entrada → d_salida)."""

    def __init__(self, matrix: np.ndarray | None = None, bias: np.ndarray | None = None):
        self.matrix = matrix
        self.bias = (np.zeros(matrix.shape[1], dtype=np.float32)
                     if bias is None and matrix is not None else bias)

    def project(self, embedding) -> np.ndarray:
        v = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if self.matrix is None or v.size != self.matrix.shape[0]:
            return v
        out = v @ self.matrix
        if self.bias is not None and self.bias.size == out.size:
            out = out + self.bias
        n = float(np.linalg.norm(out))
        return (out / n).astype(np.float32) if n > 1e-12 else out

    def to_dict(self) -> dict:
        return {"version": 1, "dim_in": int(self.matrix.shape[0]),
                "dim_out": int(self.matrix.shape[1]),
                "matrix": self.matrix.astype(float).tolist(),
                "bias": None if self.bias is None else self.bias.astype(float).tolist()}

    @classmethod
    def from_dict(cls, data: dict) -> "Projection":
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("proyección no válida")
        return cls(np.asarray(data["matrix"], dtype=np.float32),
                   None if data.get("bias") is None
                   else np.asarray(data["bias"], dtype=np.float32))

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "Projection | None":
        try:
            with open(path, encoding="utf-8") as fh:
                return cls.from_dict(json.load(fh))
        except (OSError, ValueError, KeyError, TypeError):
            return None


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-12 else v


def train_projection(positive_pairs, negative_pairs, *,
                     dim_out: int = 256, epochs: int = 200,
                     lr: float = 0.05, margin: float = 0.30,
                     seed: int = 0) -> Projection:
    """Entrena una proyección lineal con pérdida de margen coseno.

    `positive_pairs`/`negative_pairs`: iterables de (vec_a, vec_b). Se proyecta
    cada vector con una matriz inicializada a la identidad recortada (o aleatoria
    determinista si dim_out > dim_in) y se optimiza con descenso de gradiente
    sobre `max(0, margin - cos_pos) + max(0, cos_neg - (1-margin))`.
    """
    pos = [(_unit(a), _unit(b)) for a, b in positive_pairs]
    neg = [(_unit(a), _unit(b)) for a, b in negative_pairs]
    if not pos and not neg:
        raise ValueError("sin pares para entrenar")
    dim_in = len((pos or neg)[0][0])
    rng = np.random.RandomState(seed)
    if dim_out <= dim_in:
        M = np.zeros((dim_in, dim_out), dtype=np.float32)
        for i in range(dim_out):
            M[i, i] = 1.0
    else:
        M = rng.randn(dim_in, dim_out).astype(np.float32) / np.sqrt(dim_in)

    def grad_pair(a, b, positive):
        pa = a @ M
        pb = b @ M
        na = float(np.linalg.norm(pa)) + 1e-12
        nb = float(np.linalg.norm(pb)) + 1e-12
        cos = float(np.dot(pa, pb) / (na * nb))
        if positive:
            if cos >= 1.0 - margin:
                return None
            dcos_dpa = pb / (na * nb) - cos * pa / (na * na)
            dcos_dpb = pa / (na * nb) - cos * pb / (nb * nb)
            return (np.outer(a, dcos_dpa) + np.outer(b, dcos_dpb))
        if cos <= margin:
            return None
        dcos_dpa = pb / (na * nb) - cos * pa / (na * na)
        dcos_dpb = pa / (na * nb) - cos * pb / (nb * nb)
        return -(np.outer(a, dcos_dpa) + np.outer(b, dcos_dpb))

    for _ in range(max(1, int(epochs))):
        for a, b in pos:
            g = grad_pair(a, b, True)
            if g is not None:
                M -= lr * g.astype(np.float32)
        for a, b in neg:
            g = grad_pair(a, b, False)
            if g is not None:
                M -= lr * g.astype(np.float32)
    return Projection(M, np.zeros(dim_out, dtype=np.float32))


def scores_per_person(query, store, projection: Projection, *,
                      alpha: float = 0.5, gallery_project=None) -> dict[str, float]:
    """Puntúa con ensemble proyección+crudo (max por persona)."""
    q_raw = _unit(query)
    q_proj = projection.project(q_raw)
    alpha = min(max(float(alpha), 0.0), 1.0)
    out: dict[str, float] = {}
    for cod in store.persons():
        encs = store.person_encodings(cod)
        if encs is None or len(encs) == 0:
            continue
        E = np.asarray(encs, dtype=np.float32)
        raw = float(np.max(E @ q_raw))
        if gallery_project is None:
            P = np.stack([projection.project(e) for e in E])
        else:
            P = gallery_project(cod, E)
        proj = float(np.max(P @ q_proj)) if P is not None and len(P) else raw
        out[cod] = float(alpha * proj + (1.0 - alpha) * raw)
    return out


def load_for_cfg(cfg) -> Projection | None:
    if str(getattr(cfg, "projection", "off") or "off").lower() == "off":
        return None
    path = str(getattr(cfg, "projection_model", "") or "")
    return Projection.load(path) if path else None
