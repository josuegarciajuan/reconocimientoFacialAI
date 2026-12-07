"""Evaluación de salud del pipeline de stream.

Convierte el estado JSON del runner en `ok | degraded | critical` con razones.
No ejecuta nada: es una función pura, testeable y reutilizable por el runner, el
watchdog y el panel.

Desde 2026-12-07 separa dos planos que antes se mezclaban:

- ``capture_state``: ¿llegan frames de las cámaras?
- ``pipeline_state``: ¿puede el pipeline (spool, cola de inferencia,
  consolidación) seguir el ritmo?

El campo ``state`` se mantiene como el peor de los dos (compatibilidad con el
panel y los tests), pero el runner sólo reinicia cuando ``restart_recommended``
es True. Un atraso de inferencia NO debe reconectar las 11 cámaras: eso producía
ráfagas de errores HEVC y huecos de frames. El atraso se corrige con
backpressure (``shed_above``), no reiniciando la captura.
"""
from __future__ import annotations

_LEVEL = {"ok": 0, "degraded": 1, "critical": 2}


def _worst(a: str, b: str) -> str:
    return a if _LEVEL[a] >= _LEVEL[b] else b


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
    capture_state = "ok"
    pipeline_state = "ok"
    reasons: list[str] = []
    capture_reasons: list[str] = []
    pipeline_reasons: list[str] = []
    # Sólo un fallo de CAPTURA global justifica reconectar todo.
    restart_recommended = False

    def mark(level: str, reason: str, plano: str = "pipeline") -> None:
        nonlocal capture_state, pipeline_state
        reasons.append(reason)
        if plano == "capture":
            capture_state = _worst(capture_state, level)
            capture_reasons.append(reason)
        else:
            pipeline_state = _worst(pipeline_state, level)
            pipeline_reasons.append(reason)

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
        # Un spool lleno bloquea la evidencia: reiniciar es la última red.
        restart_recommended = True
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
            mark("critical", "sin cámaras", plano="capture")
            restart_recommended = True
    else:
        offline = [c for c in cameras if c.get("error")]
        vivas = [c for c in cameras if int(c.get("frames") or 0) > 0]
        if offline:
            mark("degraded", f"{len(offline)} cámara(s) con error", plano="capture")
        if not warming:
            if len(offline) == len(cameras):
                mark("critical", "todas las cámaras con error", plano="capture")
                restart_recommended = True
            if not vivas:
                mark("critical", "ninguna cámara entrega frames", plano="capture")
                restart_recommended = True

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
                    mark("critical", "todas las cámaras sin frames",
                         plano="capture")
                    restart_recommended = True
                else:
                    for c, edad in edades:
                        if edad > camera_stale_degraded_s:
                            mark("degraded",
                                 f"cámara {c.get('camera_id')} sin frames {edad:.0f}s",
                                 plano="capture")

    return {
        "state": _worst(capture_state, pipeline_state),
        "reasons": reasons,
        "capture_state": capture_state,
        "pipeline_state": pipeline_state,
        "capture_reasons": capture_reasons,
        "pipeline_reasons": pipeline_reasons,
        "restart_recommended": bool(restart_recommended),
    }
