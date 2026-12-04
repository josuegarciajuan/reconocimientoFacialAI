"""Evaluación de salud del pipeline de stream.

Convierte el estado JSON del runner en `ok | degraded | critical` con razones.
No ejecuta nada: es una función pura, testeable y reutilizable por el runner, el
watchdog y el panel.
"""
from __future__ import annotations

_LEVEL = {"ok": 0, "degraded": 1, "critical": 2}


def evaluate(
    status: dict,
    *,
    spool_degraded_pct: float = 85.0,
    spool_critical_pct: float = 95.0,
    pending_degraded_s: float = 60.0,
    pending_critical_s: float = 120.0,
    warmup_s: float = 60.0,
    consolidation_pending_degraded: int = 50,
    camera_stale_degraded_s: float = 30.0,
    camera_stale_critical_s: float = 60.0,
) -> dict:
    state = "ok"
    reasons: list[str] = []

    def mark(level: str, reason: str) -> None:
        nonlocal state
        if _LEVEL[level] > _LEVEL[state]:
            state = level
        reasons.append(reason)

    elapsed = float(status.get("elapsed_s") or 0.0)
    warming = elapsed < float(warmup_s)

    # Consolidación: si las provisionales se acumulan sin resolverse, la
    # identidad autónoma está fragmentando y hay que mirarlo.
    consol = status.get("consolidation") or {}
    if not warming:
        pend = int(consol.get("pending") or 0)
        if pend >= int(consolidation_pending_degraded):
            mark("degraded", f"{pend} provisionales sin consolidar")

    spool = status.get("spool") or {}
    pct = float(spool.get("usage_pct") or 0.0)
    if pct >= spool_critical_pct:
        mark("critical", f"spool al {pct:.0f}%")
    elif pct >= spool_degraded_pct:
        mark("degraded", f"spool al {pct:.0f}%")

    # Durante el arranque la cola puede crecer mientras se carga el modelo en
    # frío (arranque con la galería vacía): no se penaliza la antigüedad hasta
    # pasar la ventana de calentamiento.
    oldest = float(spool.get("oldest_pending_s") or 0.0)
    if not warming:
        if oldest >= pending_critical_s:
            mark("critical", f"evento pendiente {oldest:.0f}s")
        elif oldest >= pending_degraded_s:
            mark("degraded", f"evento pendiente {oldest:.0f}s")

    broker = status.get("broker") or {}
    if broker.get("saturated"):
        mark("degraded", "cola de inferencia saturada")
    broker_oldest = float(broker.get("oldest_pending_s") or 0.0)
    if not warming:
        if broker_oldest >= pending_critical_s:
            mark("critical", f"inferencia atrasada {broker_oldest:.0f}s")
        elif broker_oldest >= pending_degraded_s:
            mark("degraded", f"inferencia atrasada {broker_oldest:.0f}s")

    cameras = status.get("cameras") or []
    if not cameras:
        if not warming:
            mark("critical", "sin cámaras")
    else:
        offline = [c for c in cameras if c.get("error")]
        vivas = [c for c in cameras if int(c.get("frames") or 0) > 0]
        if offline:
            mark("degraded", f"{len(offline)} cámara(s) con error")
        if not warming:
            if len(offline) == len(cameras):
                mark("critical", "todas las cámaras con error")
            if not vivas:
                mark("critical", "ninguna cámara entrega frames")

            # Frescura: `frames > 0` solo dice que alguna vez hubo fotograma.
            # Un lector puede quedarse bloqueado y seguir "vivo" con frames
            # históricos (incidente de captura congelada). Solo puntúan las
            # cámaras con `frame_age_s` conocido: None = aún sin frame, no se
            # penaliza (arranque y compatibilidad con estados antiguos).
            edades: list[tuple[dict, float]] = []
            for c in cameras:
                edad = c.get("frame_age_s")
                if edad is None:
                    continue
                try:
                    edades.append((c, float(edad)))
                except (TypeError, ValueError):
                    continue
            if edades:
                todas_criticas = all(
                    edad > camera_stale_critical_s for _, edad in edades)
                if todas_criticas:
                    mark("critical", "todas las cámaras sin frames")
                else:
                    for c, edad in edades:
                        if edad > camera_stale_degraded_s:
                            mark("degraded",
                                 f"cámara {c.get('camera_id')} sin frames {edad:.0f}s")

    return {"state": state, "reasons": reasons}
