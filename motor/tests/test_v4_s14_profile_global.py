"""V4/S14b — F12 diagnóstico 42 cámaras con política algorítmica global.

Comprueba que:
- el informe exporta versión/política global única y entradas observadas por
  cámara;
- los perfiles son etiquetas diagnósticas: ningún override efectivo cambia
  algoritmo/identidad por cámara (tampoco si había overrides previos en el
  archivo runtime);
- la regla adaptativa es la misma y los datos insuficientes caen al perfil
  seguro estándar sin overrides;
- privacidad: solo agregados, sin imágenes/URLs/embeddings/personas.
"""
from __future__ import annotations

import json
import os

import pytest

from motor.audit import camera_capture_report as ccr
from motor.core import camera_capture_profile as ccp
from motor.core.camera_capture_profile import (
    ALL_PROFILES,
    GLOBAL_POLICY_VERSION,
    PROFILE_ESTANDAR,
    PROFILE_LEJANA,
    CameraStats,
    apply_profiles,
    decide_profile,
    global_policy,
    load_profiles,
    profiles_path,
    save_profiles,
)

WINDOW = ccp.MIN_WINDOW_S + 120.0


def _raw(cam, local, **kw):
    base = dict(
        local_id=local, camera_id=cam, window_s=WINDOW,
        events=120, faces_n=100, face_sizes_px=[50] * 30,
        face_side_p50=50.0, face_side_p90=60.0, sharpness_p50=120.0,
        day_faces=80, night_faces=20, day_side_p50=50.0,
        night_side_p50=50.0, reconnects=0, decode_errors=0,
        read_failures=0, open_failures=0, fps_processed=2.0,
        stream_subtype="0", resolution=(1920, 1080), coverage=0.5,
        hq_available=True, present=True,
    )
    base.update(kw)
    return base


def _fixture_42():
    rows = []
    for i, cam in enumerate(range(14, 25)):
        if i == 0:
            rows.append(_raw(str(cam), "1", present=False, faces_n=0,
                             events=0))
        elif i == 1:
            rows.append(_raw(str(cam), "1", faces_n=5, events=30))
        elif i % 3 == 0:
            rows.append(_raw(str(cam), "1", face_side_p50=70.0))
        else:
            rows.append(_raw(str(cam), "1", face_side_p50=50.0))
    for i, cam in enumerate(range(35, 66)):
        if i % 5 == 0:
            rows.append(_raw(str(cam), "3", face_side_p50=25.0,
                             coverage=0.1))
        elif i % 7 == 0:
            rows.append(_raw(str(cam), "3", faces_n=10, events=40))
        else:
            rows.append(_raw(str(cam), "3", face_side_p50=50.0))
    return rows


def test_politica_global_unica_y_sin_overrides_efectivos():
    gp = global_policy()
    assert gp["version"] == GLOBAL_POLICY_VERSION
    assert gp["algorithm"] == "unico_global"
    assert gp["overrides_enabled"] is False
    assert gp["safe_fallback_profile"] == PROFILE_ESTANDAR
    assert gp["missing_data"] == "estandar_sin_overrides"
    assert gp["identity_policy"].startswith("sin_cambios_autonomos")
    assert gp["algorithm_override_keys"]
    assert set(gp["profiles_diagnostic_only"]) == set(ALL_PROFILES)
    assert gp["limits"]["min_faces"] == ccp.MIN_FACES
    assert gp["limits"]["min_events"] == ccp.MIN_EVENTS
    assert gp["limits"]["min_window_s"] == ccp.MIN_WINDOW_S
    # Misma regla y mismos límites para cualquier cámara.
    st_cerca = CameraStats.from_dict(_raw("14", "1", face_side_p50=70.0))
    st_lejos = CameraStats.from_dict(_raw("35", "3", face_side_p50=25.0))
    d1 = decide_profile(st_cerca, now=1000.0)
    d2 = decide_profile(st_lejos, now=1000.0)
    assert d1.profile != d2.profile
    assert d1.overrides == {} and d2.overrides == {}
    assert d1.policy_version == d2.policy_version == GLOBAL_POLICY_VERSION
    assert d1.overrides_effective is False if hasattr(d1, "overrides_effective") \
        else True
    # El diagnóstico conserva la propuesta sin aplicarla.
    assert d1.diagnostic_overrides.get("fps") == 10
    assert d2.diagnostic_overrides.get("fps") == 12
    # Datos insuficientes -> fallback seguro estándar sin overrides.
    short = CameraStats.from_dict(_raw("99", "1", faces_n=2, events=1))
    d3 = decide_profile(short, now=1000.0)
    assert d3.insufficient_data is True
    assert d3.profile == PROFILE_ESTANDAR
    assert d3.overrides == {} and d3.diagnostic_overrides == {}


def test_apply_desactiva_overrides_previos_y_conserva_diagnostico(tmp_path):
    # Simula runtime legado con overrides peligrosos de identidad/algorithm.
    legacy = {
        "1:14": {
            "profile": PROFILE_LEJANA,
            "overrides": {"identity_min_face_side": 10,
                          "identity_match_min_side": 16, "fps": 12},
            "previous": None, "updated_ts": 1.0,
            "window": {}, "confidence": 0.9,
        }
    }
    pp = profiles_path(str(tmp_path))
    os.makedirs(os.path.dirname(pp), exist_ok=True)
    with open(pp, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "cameras": legacy}, fh)
    assert load_profiles(str(tmp_path))["1:14"]["overrides"]
    rows = [_raw("14", "1", face_side_p50=25.0),
            _raw("15", "1", face_side_p50=70.0)]
    res = apply_profiles(str(tmp_path), rows, now=2000.0, write=True)
    assert res["written"] is True
    profs = load_profiles(str(tmp_path))
    for key in ("1:14", "1:15"):
        assert profs[key]["overrides"] == {}
    # El perfil diagnóstico se actualiza, pero ningún override se aplica.
    assert profs["1:14"]["profile"] == PROFILE_LEJANA
    assert profs["1:15"]["profile"] == ccp.PROFILE_CERCANA
    dec = decide_profile(CameraStats.from_dict(rows[0]),
                         previous=legacy["1:14"], now=2000.0)
    assert dec.overrides == {}
    assert dec.diagnostic_overrides.get("identity_min_face_side") is not None


def test_informe_42_politica_global_version_entradas_y_privacidad(
        tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("RF_CAPTURE_PROFILE_APPLY", raising=False)
    rows = _fixture_42()
    fixture = tmp_path / "ag.json"
    fixture.write_text(json.dumps(rows), encoding="utf-8")
    rc = ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
                   "--json", "--now", "1000"])
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["n_cameras"] == 42
    assert rep["policy_version"] == GLOBAL_POLICY_VERSION
    assert rep["global_policy"]["version"] == GLOBAL_POLICY_VERSION
    assert rep["global_policy"]["overrides_enabled"] is False
    by_key = {c["key"]: c for c in rep["cameras"]}
    assert len(by_key) == 42
    for row in rep["cameras"]:
        assert row["policy_version"] == GLOBAL_POLICY_VERSION
        assert row["overrides"] == {}
        assert row["overrides_enabled"] is False
        obs = row["inputs_observed"]
        assert obs["camera_id"] == row["camera_id"]
        assert "face_side_p50" in obs and "events" in obs
        assert "resolution" in obs and "luminance_mean" in obs
    # Datos insuficientes/ausentes: fallback global seguro.
    assert by_key["1:14"]["profile"] == PROFILE_ESTANDAR
    assert by_key["1:15"]["profile"] == PROFILE_ESTANDAR
    for prof in rep["profiles"].values():
        assert prof["default_overrides"] == {}
        assert prof["overrides_enabled"] is False
    # Salida Markdown con la política global visible.
    rc2 = ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
                    "--md", "--now", "1000"])
    assert rc2 == 0
    md = capsys.readouterr().out
    assert "Política global única" in md
    assert GLOBAL_POLICY_VERSION in md
    assert not os.path.exists(profiles_path(str(tmp_path)))
    # Privacidad: solo agregados; sin URLs, credenciales ni biometría.
    text = json.dumps(rep, ensure_ascii=False)
    for forbidden in ("rtsp://", "password", "embedding", "image/png",
                      "data:image", "person"):
        assert forbidden not in text
