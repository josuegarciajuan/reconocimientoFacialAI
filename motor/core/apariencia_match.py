"""Re-ID tentativo por apariencia (torso/ropa) — spec 50, Fase 5 (D10).

Una cara descartada por calidad puede seguir aportando contexto: su descriptor
de torso se compara con la galería de apariencia ya aprendida de las personas
(`store.person_appearance`). El resultado es SOLO una pista tentativa para el
panel: esta función no decide identidad, no admite en galería y no crea
personas (regla conservadora de la fase).

Puro respecto a numpy opcional: si no hay numpy devuelve (None, 0.0).
"""
from __future__ import annotations


def _coseno(a, b) -> float:
    try:
        import numpy as np

        va = np.asarray(a, dtype=np.float32).ravel()
        vb = np.asarray(b, dtype=np.float32).ravel()
        if va.size == 0 or va.size != vb.size:
            return 0.0
        na = float(np.linalg.norm(va))
        nb = float(np.linalg.norm(vb))
        if na <= 1e-9 or nb <= 1e-9:
            return 0.0
        return float(np.dot(va, vb) / (na * nb))
    except Exception:  # noqa: BLE001
        return 0.0


def best_match(desc, store, persons, *, min_cos: float = 0.80,
               max_age_s: float = 120.0, now: float | None = None):
    """Mejor persona por apariencia: `(cod, cos)` o `(None, 0.0)`.

    Solo devuelve candidato si hay un único ganador claro por encima de
    `min_cos` y con evidencia reciente (`max_age_s`; 0 = sin límite).
    """
    if desc is None or store is None:
        return None, 0.0
    try:
        import time

        now_ts = float(now if now is not None else time.time())
        scores = {}
        for cod in (persons or []):
            try:
                app = store.person_appearance(str(cod))
            except Exception:  # noqa: BLE001
                continue
            if not app:
                continue
            descs = list(app.get("desc") or [])
            tss = list(app.get("ts") or [])
            best = 0.0
            for i, d in enumerate(descs):
                try:
                    ts = float(tss[i]) if i < len(tss) else 0.0
                except (TypeError, ValueError):
                    ts = 0.0
                if max_age_s and ts > 0 and (now_ts - ts) > float(max_age_s):
                    continue
                best = max(best, _coseno(desc, d))
            if best > 0.0:
                scores[str(cod)] = best
        if not scores:
            return None, 0.0
        orden = sorted(scores.items(), key=lambda kv: -kv[1])
        cod, cos = orden[0]
        segundo = orden[1][1] if len(orden) > 1 else 0.0
        if cos < float(min_cos):
            return None, 0.0
        # Margen anti-mezcla: un empate entre dos personas no es una pista.
        if len(orden) > 1 and (cos - segundo) < 0.05:
            return None, 0.0
        return cod, float(cos)
    except Exception:  # noqa: BLE001
        return None, 0.0
