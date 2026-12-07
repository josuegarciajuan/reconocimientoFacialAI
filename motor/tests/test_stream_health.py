"""Tests de la evaluación de salud del stream."""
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
    assert evaluate(_status())["state"] == "ok"


def test_spool_degraded_and_critical():
    assert evaluate(_status(spool={"usage_pct": 86, "oldest_pending_s": 0}))["state"] == "degraded"
    assert evaluate(_status(spool={"usage_pct": 96, "oldest_pending_s": 0}))["state"] == "critical"


def test_pending_age():
    assert evaluate(_status(spool={"usage_pct": 0, "oldest_pending_s": 70}))["state"] == "degraded"
    assert evaluate(_status(spool={"usage_pct": 0, "oldest_pending_s": 130}))["state"] == "critical"


def test_broker_saturated_is_degraded():
    assert evaluate(_status(broker={"saturated": True}))["state"] == "degraded"


def test_broker_backlog_age():
    assert evaluate(_status(broker={"saturated": False, "oldest_pending_s": 70}))["state"] == "degraded"
    assert evaluate(_status(broker={"saturated": False, "oldest_pending_s": 130}))["state"] == "critical"


def test_backlog_not_penalized_during_warmup():
    hot = {"saturated": False, "oldest_pending_s": 200}
    # En calentamiento la cola puede crecer por la carga en frío del modelo.
    assert evaluate(_status(broker=hot, elapsed_s=30))["state"] == "ok"
    assert evaluate(_status(
        spool={"usage_pct": 0, "oldest_pending_s": 200}, elapsed_s=30))["state"] == "ok"
    # Pasada la ventana sí cuenta.
    assert evaluate(_status(broker=hot, elapsed_s=400))["state"] == "critical"


def test_no_cameras_is_critical_after_warmup():
    assert evaluate(_status(cameras=[]))["state"] == "critical"
    assert evaluate(_status(cameras=[], elapsed_s=10))["state"] == "ok"


def test_all_cameras_error_is_critical():
    cams = [{"camera_id": "17", "frames": 0, "error": "boom"},
            {"camera_id": "24", "frames": 0, "error": "boom"}]
    assert evaluate(_status(cameras=cams))["state"] == "critical"


def test_one_camera_error_is_degraded():
    cams = [{"camera_id": "17", "frames": 100, "error": ""},
            {"camera_id": "24", "frames": 0, "error": "boom"}]
    assert evaluate(_status(cameras=cams))["state"] == "degraded"


def test_no_frames_after_warmup_is_critical():
    cams = [{"camera_id": "17", "frames": 0, "error": ""}]
    assert evaluate(_status(cameras=cams))["state"] == "critical"
    assert evaluate(_status(cameras=cams, elapsed_s=5))["state"] == "ok"


def test_consolidation_pending_degrades():
    st = _status(consolidation={"pending": 60})
    out = evaluate(st)
    assert out["state"] == "degraded"
    assert any("sin consolidar" in r for r in out["reasons"])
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
    assert out["state"] == "critical"          # compatibilidad con el panel
    assert out["pipeline_state"] == "critical"
    assert out["capture_state"] == "ok"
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
    out = evaluate(_status(spool={"usage_pct": 96, "oldest_pending_s": 0}))
    assert out["restart_recommended"] is True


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
