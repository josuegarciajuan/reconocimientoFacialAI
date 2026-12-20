"""Tests de la evaluación de salud del stream.

Regla del cambio 2026-12-07: la saturación recuperable (cola con retraso, spool
alto, provisionales) es `degraded` y NO reinicia; solo los fallos reales marcan
`restart_required`.
"""
from __future__ import annotations

from motor.core.stream_health import evaluate


def _status(**kw):
    base = {
        "elapsed_s": 300.0,
        "spool": {"usage_pct": 0.0, "oldest_pending_s": 0.0},
        "broker": {"saturated": False},
        "cameras": [{"camera_id": "17", "frames": 100, "error": ""}],
    }
    base.update(kw)
    return base


def test_ok():
    out = evaluate(_status())
    assert out["state"] == "ok"
    assert out["restart_required"] is False


def test_spool_degraded_and_critical():
    assert evaluate(_status(spool={"usage_pct": 86, "oldest_pending_s": 0}))["state"] == "degraded"
    # V4.1/R01.7: cuota persistente llena -> critical pero SIN reinicio (reiniciar
    # no libera espacio y provocaba un bucle de reinicios).
    out = evaluate(_status(spool={"usage_pct": 96, "oldest_pending_s": 0}))
    assert out["state"] == "critical"
    assert out["restart_required"] is False
    out2 = evaluate(_status(spool={"usage_pct": 146, "oldest_pending_s": 0}))
    assert out2["state"] == "critical"
    assert out2["restart_required"] is False


def test_pending_packet_age_is_recoverable():
    # Un paquete durable viejo no impide reconocer: degradado, sin reinicio.
    out = evaluate(_status(spool={"usage_pct": 0, "oldest_pending_s": 130}))
    assert out["state"] == "degraded"
    assert out["restart_required"] is False


def test_broker_saturated_is_degraded_not_restart():
    out = evaluate(_status(broker={"saturated": True}))
    assert out["state"] == "degraded"
    assert out["restart_required"] is False


def test_broker_backlog_age_is_recoverable():
    for age in (70, 130, 400):
        out = evaluate(_status(broker={"saturated": False, "oldest_frame_age_s": age}))
        assert out["state"] == "degraded", age
        assert out["restart_required"] is False, age


def test_backlog_not_penalized_during_warmup():
    hot = {"saturated": False, "oldest_pending_s": 200}
    assert evaluate(_status(broker=hot, elapsed_s=30))["state"] == "ok"
    assert evaluate(_status(
        spool={"usage_pct": 0, "oldest_pending_s": 200}, elapsed_s=30))["state"] == "ok"
    assert evaluate(_status(broker=hot, elapsed_s=400))["state"] == "degraded"


def test_dead_inference_workers_require_restart():
    inf = {"workers": {"threads": 3, "alive": 0, "heartbeat_age_s": 0.2}}
    out = evaluate(_status(inference=inf))
    assert out["state"] == "critical"
    assert out["restart_required"] is True
    assert any("sin workers" in r for r in out["reasons"])


def test_stalled_pool_with_backlog_requires_restart():
    inf = {"workers": {"threads": 3, "alive": 3, "heartbeat_age_s": 300.0}}
    out = evaluate(_status(inference=inf, broker={"saturated": False, "pending": 5}))
    assert out["state"] == "critical"
    assert out["restart_required"] is True
    assert any("bloqueada" in r for r in out["reasons"])


def test_partial_worker_loss_is_degraded():
    inf = {"workers": {"threads": 3, "alive": 2, "heartbeat_age_s": 0.5}}
    out = evaluate(_status(inference=inf))
    assert out["state"] == "degraded"
    assert out["restart_required"] is False
    assert any("de inferencia" in r for r in out["reasons"])


def test_stalled_pool_without_backlog_is_fine():
    # Sin trabajo pendiente, un latido viejo solo significa que no hay nada que
    # hacer: no es un fallo.
    inf = {"workers": {"threads": 3, "alive": 3, "heartbeat_age_s": 300.0}}
    out = evaluate(_status(inference=inf, broker={"saturated": False, "pending": 0}))
    assert out["state"] == "ok"


def test_degraded_saturation_never_restarts():
    out = evaluate(_status(
        broker={"saturated": True, "oldest_frame_age_s": 200, "pending": 9},
        consolidation={"pending": 80},
        spool={"usage_pct": 86, "oldest_pending_s": 200},
    ))
    assert out["state"] == "degraded"
    assert out["restart_required"] is False


def test_no_cameras_is_critical_after_warmup():
    out = evaluate(_status(cameras=[]))
    assert out["state"] == "critical" and out["restart_required"] is True
    assert evaluate(_status(cameras=[], elapsed_s=10))["state"] == "ok"


def test_all_cameras_error_is_critical():
    cams = [{"camera_id": "17", "frames": 0, "error": "boom"},
            {"camera_id": "24", "frames": 0, "error": "boom"}]
    out = evaluate(_status(cameras=cams))
    assert out["state"] == "critical" and out["restart_required"] is True


def test_one_camera_error_is_degraded():
    cams = [{"camera_id": "17", "frames": 100, "error": ""},
            {"camera_id": "24", "frames": 0, "error": "boom"}]
    out = evaluate(_status(cameras=cams))
    assert out["state"] == "degraded"
    assert out["restart_required"] is False


def test_no_frames_after_warmup_is_critical():
    cams = [{"camera_id": "17", "frames": 0, "error": ""}]
    assert evaluate(_status(cameras=cams))["state"] == "critical"
    assert evaluate(_status(cameras=cams, elapsed_s=5))["state"] == "ok"


def test_consolidation_pending_degrades():
    st = _status(consolidation={"pending": 60})
    out = evaluate(st)
    assert out["state"] == "degraded"
    assert any("sin consolidar" in r for r in out["reasons"])
    assert out["restart_required"] is False
    # Durante el calentamiento no penaliza.
    assert evaluate(_status(consolidation={"pending": 60}, elapsed_s=5))["state"] == "ok"


def _cam(camera_id, frame_age_s, frames=100):
    return {"camera_id": camera_id, "frames": frames, "error": "",
            "frame_age_s": frame_age_s}


def test_one_stale_camera_is_degraded():
    cams = [_cam("17", 5.0), _cam("24", 45.0)]
    out = evaluate(_status(cameras=cams))
    assert out["state"] == "degraded"
    assert any("cámara 24 sin frames" in r for r in out["reasons"])


def test_all_stale_cameras_is_critical():
    cams = [_cam("17", 70.0), _cam("24", 90.0)]
    out = evaluate(_status(cameras=cams))
    assert out["state"] == "critical"
    assert out["restart_required"] is True
    assert any("todas las cámaras sin frames" in r for r in out["reasons"])


def test_stale_camera_not_penalized_during_warmup():
    cams = [_cam("17", 500.0)]
    assert evaluate(_status(cameras=cams, elapsed_s=5))["state"] == "ok"


def test_none_frame_age_does_not_penalize():
    cams = [_cam("17", None), _cam("24", None)]
    assert evaluate(_status(cameras=cams))["state"] == "ok"


# ------------------------------------------------ separación de planos

def test_atraso_de_inferencia_no_recomienda_reiniciar():
    st = _status(broker={"saturated": False, "oldest_pending_s": 200})
    out = evaluate(st)
    # Saturación recuperable: degradado de pipeline, nunca fallo real.
    assert out["state"] == "degraded"
    assert out["pipeline_state"] == "degraded"
    assert out["capture_state"] == "ok"
    assert out["restart_required"] is False
    assert out["restart_recommended"] is False


def test_una_camara_estancada_no_recomienda_reiniciar():
    cams = [_cam("17", 5.0), _cam("24", 45.0)]
    out = evaluate(_status(cameras=cams))
    assert out["state"] == "degraded"
    assert out["capture_state"] == "degraded"
    assert out["restart_recommended"] is False


def test_todas_estancadas_recomienda_reiniciar():
    cams = [_cam("17", 70.0), _cam("24", 90.0)]
    out = evaluate(_status(cameras=cams))
    assert out["restart_recommended"] is True


def test_spool_critico_recomienda_reiniciar():
    # V4.1/R01.7: saturación persistente de spool -> critical SIN reinicio
    # (reiniciar no libera la cuota). Solo los fallos reales reinician.
    out = evaluate(_status(spool={"usage_pct": 96, "oldest_pending_s": 0}))
    assert out["state"] == "critical"
    assert out["restart_recommended"] is False


def test_sin_camaras_recomienda_reiniciar():
    out = evaluate(_status(cameras=[]))
    assert out["restart_recommended"] is True
    assert out["capture_state"] == "critical"


def test_todas_con_error_recomienda_reiniciar():
    cams = [{"camera_id": "17", "frames": 0, "error": "boom"},
            {"camera_id": "24", "frames": 0, "error": "boom"}]
    out = evaluate(_status(cameras=cams))
    assert out["restart_recommended"] is True


def test_estado_sano_no_recomienda_reiniciar():
    out = evaluate(_status())
    assert out["state"] == "ok"
    assert out["restart_recommended"] is False


def test_inferencia_lenta_degrada_aunque_la_cola_este_acotada():
    inf = {"workers": {"threads": 3, "alive": 3, "heartbeat_age_s": 0.3},
           "latency_s": {"p95": 40.0}, "end_to_end_s": {"p95": 60.0}}
    out = evaluate(_status(inference=inf, broker={"saturated": False,
                                                  "oldest_frame_age_s": 2.0}))
    assert out["state"] == "degraded"
    assert out["restart_required"] is False
    assert any("inferencia lenta" in r for r in out["reasons"])


def test_latencia_no_penaliza_durante_calentamiento():
    inf = {"workers": {"threads": 3, "alive": 3, "heartbeat_age_s": 0.3},
           "latency_s": {"p95": 40.0}, "end_to_end_s": {"p95": 60.0}}
    assert evaluate(_status(inference=inf, elapsed_s=5))["state"] == "ok"
