"""Evaluación de salud del pipeline de stream.

Convierte el estado JSON del runner en `ok | degraded | critical` con razones.
No ejecuta nada: es una función pura, testeable y reutilizable por el runner, el
watchdog y el panel.

Distinción clave (2026-12-07):

- **Saturación recuperable** (cola con atraso, spool alto, provisionales sin
  consolidar): `degraded`. El pipeline sigue vivo y el backpressure ya descarta
  trabajo obsoleto. NO debe reiniciar el servicio.
- **Fallo real** (sin workers de inferencia, pool bloqueado, captura caída,
  spool lleno): `critical` + ``restart_required=True``.

El watchdog del runner solo detiene el proceso cuando ``restart_required`` (o su
alias ``restart_recommended``) es verdadero: se acabó reiniciar un worker que
está trabajando bien.

Además se separan dos planos que antes se mezclaban:

- ``capture_state``: ¿llegan frames de las cámaras?
- ``pipeline_state``: ¿puede el pipeline (spool, cola de inferencia,
  consolidación, workers) seguir el ritmo?

``state`` es el peor de los dos (compatibilidad con el panel y los tests). Un
atraso de inferencia es saturación de pipeline y NO reconecta las cámaras: eso
producía ráfagas de errores HEVC y huecos de frames. Se corrige con backpressure.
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
    inference_stall_critical_s: float = 90.0,
    inference_latency_degraded_s: float = 10.0,
    inference_end_to_end_degraded_s: float = 30.0,
) -> dict:
    capture_state = "ok"
    pipeline_state = "ok"
    reasons: list[str] = []
    capture_reasons: list[str] = []
    pipeline_reasons: list[str] = []
    restart_required = False

    def mark(level: str, reason: str, restart: bool = False,
             plano: str = "pipeline") -> None:
        nonlocal capture_state, pipeline_state, restart_required
        if restart:
            restart_required = True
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
        # V4.1/R01.7: una cuota persistente llena NO se resuelve reiniciando el
        # motor; el reinicio solo añadía un bucle de reinicios (spool 145%
        # -> restart_required=True cada ciclo). Se alerta como `critical` pero
        # SIN `restart`: la saturación se gestiona con cuota/rechazo visible y
        # reducción de trabajo opcional. Los fallos reales (sin workers, pool
        # bloqueado, captura caída) siguen solicitando reinicio.
        mark("critical", f"spool al {pct:.0f}% (saturación persistente, sin reinicio)")
    elif pct >= spool_degraded_pct:
        mark("degraded", f"spool al {pct:.0f}%")

    # Cola durable: un paquete pendiente viejo no justifica reiniciar (no hay
    # consumidor en el pipeline en vivo); se vigila el disco, no la edad.
    oldest = float(spool.get("oldest_pending_s") or 0.0)
    if not warming and oldest >= pending_critical_s:
        mark("degraded", f"paquete en spool pendiente {oldest:.0f}s")

    # Cola de inferencia: el backpressure ya la mantiene acotada. Si aun así
    # aparece atraso, es saturación recuperable, nunca un reinicio.
    broker = status.get("broker") or {}
    if broker.get("saturated"):
        mark("degraded", "cola de inferencia llena (backpressure activo)")
    broker_oldest = float(
        broker.get("oldest_frame_age_s")
        if broker.get("oldest_frame_age_s") is not None
        else broker.get("oldest_pending_s") or 0.0)
    if not warming:
        if broker_oldest >= pending_critical_s:
            mark("degraded",
                 f"inferencia con retraso recuperable {broker_oldest:.0f}s")
        elif broker_oldest >= pending_degraded_s:
            mark("degraded", f"inferencia atrasada {broker_oldest:.0f}s")

    # Latencia del procesamiento: un p95 de minutos es saturación real aunque
    # la cola pendiente se mantenga acotada por el backpressure. Se marca
    # `degraded` (recuperable, no reinicia) para que desaparezca el falso `ok`.
    inf = status.get("inference") or {}
    if not warming:
        try:
            p95 = float(((inf.get("latency_s") or {}).get("p95")) or 0.0)
        except (TypeError, ValueError):
            p95 = 0.0
        if p95 >= float(inference_latency_degraded_s):
            mark("degraded", f"inferencia lenta p95 {p95:.1f}s")
        try:
            e2e = float(((inf.get("end_to_end_s") or {}).get("p95")) or 0.0)
        except (TypeError, ValueError):
            e2e = 0.0
        if e2e >= float(inference_end_to_end_degraded_s):
            mark("degraded", f"latencia extremo a extremo p95 {e2e:.1f}s")

    # Pool de inferencia: ¿está vivo y avanzando?
    workers = inf.get("workers") or {}
    if workers:
        threads = int(workers.get("threads") or 0)
        alive = int(workers.get("alive") or 0)
        hb = workers.get("heartbeat_age_s")
        if threads > 0 and alive == 0:
            mark("critical", "sin workers de inferencia vivos", restart=True)
        elif threads > 0 and alive < threads:
            # Capacidad reducida: se reconoce igual, pero es observable.
            mark("degraded",
                 f"solo {alive} de {threads} workers de inferencia vivos")
        if (not warming and hb is not None
                and float(hb) > float(inference_stall_critical_s)
                and int(broker.get("pending") or 0) > 0):
            mark("critical",
                 f"inferencia bloqueada {float(hb):.0f}s con cola pendiente",
                 restart=True)

    cameras = status.get("cameras") or []
    if not cameras:
        if not warming:
            mark("critical", "sin cámaras", restart=True, plano="capture")
    else:
        offline = [c for c in cameras if c.get("error")]
        vivas = [c for c in cameras if int(c.get("frames") or 0) > 0]
        if offline:
            mark("degraded", f"{len(offline)} cámara(s) con error",
                 plano="capture")
        if not warming:
            if len(offline) == len(cameras):
                mark("critical", "todas las cámaras con error", restart=True,
                     plano="capture")
            if not vivas:
                mark("critical", "ninguna cámara entrega frames", restart=True,
                     plano="capture")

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
                         restart=True, plano="capture")
                else:
                    for c, edad in edades:
                        if edad > camera_stale_degraded_s:
                            mark("degraded",
                                 f"cámara {c.get('camera_id')} sin frames {edad:.0f}s",
                                 plano="capture")

    state = _worst(capture_state, pipeline_state)
    return {
        "state": state,
        "reasons": reasons,
        "capture_state": capture_state,
        "pipeline_state": pipeline_state,
        "capture_reasons": capture_reasons,
        "pipeline_reasons": pipeline_reasons,
        "restart_required": bool(restart_required),
        # Alias explícito: el runner acepta cualquiera de los dos nombres.
        "restart_recommended": bool(restart_required),
    }
