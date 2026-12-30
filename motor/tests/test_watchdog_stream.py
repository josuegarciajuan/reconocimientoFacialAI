"""V4.12 — vigilante externo: sólo captura REAL cuenta como sano."""
import json
import os
import time

from motor.audit import watchdog_stream as wd


def _status(tmp_path, **kw):
    st = {
        "ts": time.time(),
        "elapsed_s": 600.0,
        "health": {"state": "ok"},
        "heartbeat": {"inference_heartbeat_age_s": 1.2,
                      "cameras_con_frames_30s": 11,
                      "inference_alive": True},
        "lifecycle": {"stopping": False},
    }
    st.update(kw)
    p = tmp_path / "stream_status.json"
    p.write_text(json.dumps(st), encoding="utf-8")
    return str(p)


def test_sano(tmp_path):
    r = wd.evaluar(_status(tmp_path))
    assert r["ok"] is True and r["motivos"] == []


def test_calentamiento_no_es_anomalia(tmp_path):
    """Recién arrancado (0 cámaras aún) no se reinicia."""
    r = wd.evaluar(_status(tmp_path, elapsed_s=13.0, heartbeat={
        "inference_heartbeat_age_s": 19.0,
        "cameras_con_frames_30s": 0, "inference_alive": True}))
    assert r["ok"] is True and r["calentando"] is True


def test_estado_obsoleto(tmp_path):
    p = _status(tmp_path)
    os.utime(p, (time.time() - 600, time.time() - 600))
    r = wd.evaluar(p)
    assert r["ok"] is False and any("estado_obsoleto" in m for m in r["motivos"])


def test_inferencia_bloqueada(tmp_path):
    r = wd.evaluar(_status(tmp_path, heartbeat={
        "inference_heartbeat_age_s": 400,
        "cameras_con_frames_30s": 11, "inference_alive": True}))
    assert r["ok"] is False and any("inferencia_bloqueada" in m
                                    for m in r["motivos"])


def test_sin_captura(tmp_path):
    r = wd.evaluar(_status(tmp_path, heartbeat={
        "inference_heartbeat_age_s": 1.0,
        "cameras_con_frames_30s": 0, "inference_alive": True}))
    assert r["ok"] is False and any("sin_captura" in m for m in r["motivos"])


def test_parada_en_curso_no_es_anomalia(tmp_path):
    p = _status(tmp_path, lifecycle={"stopping": True})
    r = wd.evaluar(p)
    assert r["ok"] is True and r.get("parada_en_curso") is True


def test_unidades_y_script_instalados():
    import pathlib
    raiz = pathlib.Path(__file__).resolve().parents[2]
    assert (raiz / "deploy/systemd/rf-watchdog.service").is_file()
    assert (raiz / "deploy/systemd/rf-watchdog.timer").is_file()
    inst = (raiz / "deploy/install_services.sh").read_text(encoding="utf-8")
    assert "rf-watchdog" in inst
    timer = (raiz / "deploy/systemd/rf-watchdog.timer").read_text(
        encoding="utf-8")
    assert "OnCalendar=*-*-* *:*:00" in timer


def test_smoke_exige_captura_real():
    import pathlib
    raiz = pathlib.Path(__file__).resolve().parents[2]
    txt = (raiz / "deploy/smoke_v44.sh").read_text(encoding="utf-8")
    assert "check_capture" in txt and "captura_real" in txt
