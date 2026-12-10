"""Calibración por POSE y CALIDAD (2026-12-10, F3.2.1).

El umbral de coseno es global, pero la fiabilidad depende de la pose (un perfil
a 70° y una frontal nítida no valen lo mismo), el tamaño, la nitidez y el nº de
plantillas. Este módulo convierte esas variables en una probabilidad calibrada
(log-odds) con un modelo lineal entrenado OFFLINE:

  - positivos: misma pista / etiquetas del estudio;
  - negativos: misma frame (personas distintas), otras pistas e impostores;
  - validación group-aware por persona y cámara (leave-one-camera-out).

En runtime:
  - `RF_POSE_CALIB=shadow` (default): calcula y REGISTRA la decisión calibrada.
    NO cambia la decisión.
  - `RF_POSE_CALIB=active`: solo si el informe offline demuestra Pareto.
  - `off`: no se calcula.

Nunca lanza: sin modelo o con un fichero roto se degrada a "sin calibración".
"""
from __future__ import annotations

import json
import math
import os

import numpy as np

FEATURES = ("score", "abs_yaw", "abs_pitch", "side", "sharpness",
            "n_templates", "delta_yaw", "cam_frac", "bias")


def feature_vector(score: float, *, yaw: float = 0.0, pitch: float = 0.0,
                   side: float = 0.0, sharpness: float = 0.0,
                   n_templates: int = 1, delta_yaw: float = 0.0,
                   camera: str | None = None) -> np.ndarray:
    """Vector de features (orden estable `FEATURES`)."""
    try:
        cam_frac = 0.0
        if camera:
            cam_frac = (sum(bytearray(str(camera).encode("utf-8"))[:8])
                        % 97) / 97.0
        return np.asarray([
            float(score),
            abs(float(yaw)) / 90.0,
            abs(float(pitch)) / 90.0,
            float(side) / 200.0,
            float(sharpness) / 100.0,
            min(float(n_templates), 32.0) / 32.0,
            abs(float(delta_yaw)) / 90.0,
            cam_frac,
            1.0,
        ], dtype=np.float64)
    except (TypeError, ValueError):
        return np.zeros(len(FEATURES), dtype=np.float64)


class PoseCalibrator:
    """Regresión logística L2 con estandarización (implementación numpy)."""

    def __init__(self, weights: np.ndarray | None = None,
                 mean: np.ndarray | None = None,
                 std: np.ndarray | None = None):
        self.weights = (np.zeros(len(FEATURES), dtype=np.float64)
                        if weights is None else np.asarray(weights, dtype=np.float64))
        self.mean = (np.zeros(len(FEATURES), dtype=np.float64)
                     if mean is None else np.asarray(mean, dtype=np.float64))
        self.std = (np.ones(len(FEATURES), dtype=np.float64)
                    if std is None else np.asarray(std, dtype=np.float64))

    def _norm(self, X: np.ndarray) -> np.ndarray:
        return (X - self.mean) / np.where(self.std <= 1e-9, 1.0, self.std)

    def fit(self, X, y, *, epochs: int = 300, lr: float = 0.1,
            l2: float = 1e-3) -> "PoseCalibrator":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64).reshape(-1)
        if X.ndim != 2 or len(X) != len(y) or len(X) == 0:
            return self
        self.mean = X.mean(axis=0)
        self.std = X.std(axis=0)
        Xn = self._norm(X)
        w = np.zeros(X.shape[1], dtype=np.float64)
        for _ in range(max(1, int(epochs))):
            p = 1.0 / (1.0 + np.exp(-np.clip(Xn @ w, -30, 30)))
            grad = Xn.T @ (p - y) / len(y) + l2 * w
            w -= lr * grad
        self.weights = w
        return self

    def predict_proba(self, x) -> float:
        x = np.asarray(x, dtype=np.float64).reshape(-1)
        xn = self._norm(x.reshape(1, -1))[0]
        z = float(np.clip(xn @ self.weights, -30, 30))
        return 1.0 / (1.0 + math.exp(-z))

    def to_dict(self) -> dict:
        return {"version": 1, "features": list(FEATURES),
                "weights": self.weights.tolist(),
                "mean": self.mean.tolist(), "std": self.std.tolist()}

    @classmethod
    def from_dict(cls, data: dict) -> "PoseCalibrator":
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("modelo de calibración no válido")
        return cls(np.asarray(data["weights"], dtype=np.float64),
                   np.asarray(data["mean"], dtype=np.float64),
                   np.asarray(data["std"], dtype=np.float64))

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "PoseCalibrator | None":
        try:
            with open(path, encoding="utf-8") as fh:
                return cls.from_dict(json.load(fh))
        except (OSError, ValueError, KeyError, TypeError):
            return None


def log_shadow(ruta: str, local_id: int | str, *, camera_id: str,
               score: float, proba: float, decision: str,
               gate: float) -> None:
    """Registra la decisión calibrada sin cambiarla (modo shadow)."""
    try:
        p = os.path.join(str(ruta), "motor", "stream_published",
                         f"pose_calib_shadow_{local_id}.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        entry = {"ts": __import__("time").time(), "camera_id": str(camera_id),
                 "score": round(float(score), 4), "proba": round(float(proba), 4),
                 "decision": str(decision), "gate": float(gate)}
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:  # noqa: BLE001 — instrumentar nunca rompe el stream
        return


def split_group_aware(rows: list[dict], key: str = "camera") -> list[list[int]]:
    """Índices por grupo (validación leave-one-group-out por persona/cámara)."""
    groups: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(str(r.get(key, "")), []).append(i)
    return list(groups.values())
