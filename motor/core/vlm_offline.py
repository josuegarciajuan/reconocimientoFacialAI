"""VLM local SOLO OFFLINE para la cola de fusiones (F4.2.3).

Reglas duras:
  - `RF_VLM_OFFLINE_MERGE=0` (default): el módulo no cambia NADA.
  - Nunca se usa inline ni en el nacimiento; solo para candidatos de fusión
    pendientes, con CPU libre (ventana de medición: parar `rf-stream`).
  - Solo un veredicto "misma" MUY seguro y sin coexistencia en el mismo
    fotograma puede desbloquear una fusión.
  - "distinta" o "no sé" dejan el candidato para el barrido de evidencias; el
    VLM nunca crea ni asigna identidad.

`compare` es un callable inyectable (para tests y para el worker de Ollama) que
recibe dos rutas de imagen y devuelve `{"verdict": "same"|"different"|"unknown",
"confidence": 0..1}`.
"""
from __future__ import annotations

SAME = "same"
DIFFERENT = "different"
UNKNOWN = "unknown"


def enabled(cfg) -> bool:
    return bool(getattr(cfg, "vlm_offline_merge", False))


def decide(cfg, compare, crop_a: str | None, crop_b: str | None, *,
           same_frame: bool = False,
           min_conf: float = 0.90) -> dict:
    """Decide si el VLM permite fusionar dos candidatos pendientes.

    Devuelve `{"merge": bool, "reason": str, "verdict": ..., "confidence": ...}`.
    """
    out = {"merge": False, "reason": "off", "verdict": None, "confidence": 0.0}
    if not enabled(cfg):
        return out
    if same_frame:
        out["reason"] = "misma_frame"
        return out
    if not crop_a or not crop_b or compare is None:
        out["reason"] = "sin_imagen"
        return out
    try:
        res = compare(crop_a, crop_b) or {}
    except Exception:  # noqa: BLE001 — VLM caído => no decide
        out["reason"] = "vlm_error"
        return out
    verdict = str(res.get("verdict") or UNKNOWN).lower()
    try:
        conf = float(res.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    out.update({"verdict": verdict, "confidence": conf})
    if verdict == SAME and conf >= float(min_conf):
        out["merge"] = True
        out["reason"] = "vlm_same_seguro"
    elif verdict == DIFFERENT:
        out["reason"] = "vlm_distinta"
    else:
        out["reason"] = "vlm_no_concluyente"
    return out
