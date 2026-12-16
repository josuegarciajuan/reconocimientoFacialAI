"""Calidad aprendida: probabilidad de que el embedding sea fiable (spec 50, F3).

Las puertas actuales (`identity_min_sharpness`, `identity_min_face_side`,
`identity_min_det_score`, `identity_min_emb_norm`) son umbrales duros por
característica. Este módulo combina esas características en una probabilidad
`p_fiable` y permite aceptar una cara descartada por una sola puerta cuando la
evidencia combinada es claramente buena (p. ej. cara pequeña pero nítida y
frontal). Nunca pretende crear identidades: solo evita descartes evitables.

Modelo: regresión logística con coeficientes en `motor/models/calidad_facial.json`
(entrenable con `motor/audit/entrenar_calidad.py` sobre el banco etiquetado).
Sin fichero de modelo se usan coeficientes por defecto conservadores.
Todo puro y testeable; sin numpy obligatorio.
"""
from __future__ import annotations

import json
import math
import os

# Coeficientes por defecto (logística): p = sigmoid(b + sum(w_i * x_i))
# Características normalizadas 0..1 aprox.  Conservador: acepta solo caras con
# buena combinación de nitidez, tamaño relativo, confianza y faceness.
MODELO_DEFECTO = {
    "version": 1,
    "umbral": 0.85,
    "aviso": "coeficientes por defecto; entrenar con motor/audit/entrenar_calidad.py",
    "bias": -1.2,
    "pesos": {
        "lado": 1.6,
        "nitidez": 1.4,
        "det_score": 1.2,
        "faceness": 1.5,
    },
}


def _sigmoide(z: float) -> float:
    try:
        if z >= 0:
            return 1.0 / (1.0 + math.exp(-z))
        ez = math.exp(z)
        return ez / (1.0 + ez)
    except OverflowError:  # pragma: no cover
        return 0.0 if z < 0 else 1.0


def _clip01(v: float) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def caracteristicas(obs, cfg=None) -> dict:
    """Normaliza las características de una `Observation` a 0..1."""
    lado = float(getattr(obs, "face_side", 0.0) or 0.0)
    # 16 px = 0, 48 px (match_min_side redondeado) = 1
    f_lado = _clip01((lado - 16.0) / 32.0)
    nit = getattr(obs, "sharpness_norm", None)
    if nit is None or not (isinstance(nit, (int, float)) and nit == nit):
        nit = float(getattr(obs, "sharpness", 0.0) or 0.0)
    # La nitidez normalizada se compara con el umbral histórico (25) y un techo (120)
    f_nit = _clip01((float(nit) - 15.0) / 105.0)
    f_det = _clip01((float(getattr(obs, "det_score", 0.0) or 0.0) - 0.5) / 0.45)
    emb = getattr(obs, "emb_norm", None)
    if emb is None or not (isinstance(emb, (int, float)) and emb == emb):
        f_face = 0.5  # sin medida: neutro
    else:
        f_face = _clip01((float(emb) - 12.0) / 16.0)
    return {"lado": f_lado, "nitidez": f_nit, "det_score": f_det,
            "faceness": f_face}


def cargar_modelo(ruta: str | None = None) -> dict:
    """Carga el modelo JSON si existe; si no o si está corrupto, el defecto."""
    if ruta:
        try:
            with open(ruta, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("pesos"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return MODELO_DEFECTO


def p_fiable(obs, modelo: dict | None = None) -> float:
    """Probabilidad 0..1 de que el embedding de `obs` sea fiable."""
    m = modelo or MODELO_DEFECTO
    feats = caracteristicas(obs)
    z = float(m.get("bias", -1.2))
    for k, w in (m.get("pesos") or {}).items():
        z += float(w) * float(feats.get(k, 0.0))
    return _sigmoide(z)


def debe_aceptar(obs, motivo: str, cfg, modelo: dict | None = None) -> bool:
    """¿Esta cara descartada por `motivo` se acepta por calidad combinada?

    Solo aplica a puertas de calidad (no a pose/perfil ni a `no_evidence`).
    Conservador: exige `p_fiable >= `score_min` del modelo y del cfg.
    """
    if not bool(getattr(cfg, "calidad_fiable_enabled", False)):
        return False
    # Solo rescata caras pequeñas (donde el lado es el motivo del descarte y el
    # resto de la evidencia puede ser buena). Un descarte por borrosidad,
    # detección o faceness NO se relaja: ahí la puerta es la señal de la imagen.
    if str(motivo or "") != "small_face":
        return False
    # Un lado por debajo del piso absoluto no se rescata nunca.
    lado = float(getattr(obs, "face_side", 0.0) or 0.0)
    if lado < float(getattr(cfg, "identity_hard_floor_side", 16.0) or 16.0):
        return False
    m = modelo or MODELO_DEFECTO
    umbral = max(float(m.get("umbral", 0.85)),
                 float(getattr(cfg, "calidad_fiable_min", 0.85) or 0.85))
    return p_fiable(obs, m) >= umbral


def ruta_modelo(cfg) -> str:
    ruta = str(getattr(cfg, "calidad_fiable_model", "") or "")
    if ruta:
        return ruta
    try:
        from motor.core.config import PROYECTO
        return os.path.join(PROYECTO, "motor", "models", "calidad_facial.json")
    except Exception:  # noqa: BLE001
        return ""
