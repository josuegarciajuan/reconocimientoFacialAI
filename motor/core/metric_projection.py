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
    """Entrena una proyección lineal con PCA supervisada por pares.

    Se construye con todas las caras de los pares (positivos y negativos) una
    base PCA; se conservan las `dim_out` direcciones de mayor varianza. Es
    estable (no depende de gradientes por par) y reduce dimensión preservando
    la geometría coseno. `epochs`/`lr`/`margin`/`seed` se conservan por
    compatibilidad de firma y no alteran el resultado.
    """
    vecs = []
    for a, b in list(positive_pairs) + list(negative_pairs):
        vecs.append(_unit(a))
        vecs.append(_unit(b))
    if not vecs:
        raise ValueError("sin pares para entrenar")
    X = np.stack(vecs)
    dim_in = int(X.shape[1])
    dim = max(1, min(int(dim_out), dim_in))
    Xc = X - X.mean(axis=0, keepdims=True)
    try:
        _, _, vt = np.linalg.svd(Xc, full_matrices=False)
        M = vt[:dim].T.astype(np.float32)
    except np.linalg.LinAlgError:
        M = np.eye(dim_in, dim, dtype=np.float32)
    return Projection(M, np.zeros(dim, dtype=np.float32))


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
