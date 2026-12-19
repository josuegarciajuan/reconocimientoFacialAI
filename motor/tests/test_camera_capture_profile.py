"""Tests V3/F12 — perfil de captura por cámara y aprendizaje controlado.

Cubre el contrato congelado F12S §4: 7 perfiles + estandar, datos
insuficientes, límites/clamp, no bloquear captura, reversión, histéresis,
determinismo, día/noche, entrada corrupta, informe CLI con 42 cámaras,
aplicación explícita y privacidad de agregados.
"""
from __future__ import annotations

import json
import os

import pytest

from motor.audit import camera_capture_report as ccr
from motor.core.camera_capture_profile import (
    ALL_PROFILES,
    CAPTURE_RANGOS,
    HYSTERESIS_CONFIDENCE,
    MIN_EVENTS,
    MIN_FACES,
    MIN_WINDOW_S,
    PROFILE_ALTO_TRANSITO,
    PROFILE_BAJO_TRANSITO,
    PROFILE_CERCANA,
    PROFILE_ESTANDAR,
    PROFILE_INESTABLE,
    PROFILE_LEJANA,
    PROFILE_MOVIMIENTO_RAPIDO,
    PROFILE_OSCURA,
    WORKING_PROFILES,
    CameraStats,
    CaptureProfileDecision,
    apply_profiles,
    bounds_for,
    decide_profile,
    default_overrides,
    get_profile_entry,
    load_profiles,
    profile_summary,
    propose_profile,
    profiles_path,
    revert_all,
    revert_profile,
    sanitize_overrides,
    validate_overrides,
)

WINDOW = MIN_WINDOW_S + 60.0


def _raw(cam="14", local="1", **kw):
    base = dict(
        local_id=local, camera_id=cam, window_s=WINDOW,
        events=120, faces_n=100, face_sizes_px=[50] * 30,
        face_side_p50=50.0, face_side_p90=60.0, sharpness_p50=120.0,
        day_faces=80, night_faces=20,
        day_side_p50=50.0, night_side_p50=50.0,
        reconnects=0, decode_errors=0, read_failures=0, open_failures=0,
        fps_processed=2.0, stream_subtype="0", resolution=(1920, 1080),
        coverage=0.5, hq_available=True, present=True,
    )
    base.update(kw)
    return base


def _stats(cam="14", local="1", **kw):
    return CameraStats.from_dict(_raw(cam, local, **kw))


# ------------------------------------------------------------ 1) perfiles

def test_perfiles_7_y_estandar_fixtures():
    # Cercana: p50 >= 60
    d = propose_profile(_stats(face_side_p50=70.0))
    assert d.profile == PROFILE_CERCANA
    assert d.overrides["fps"] == 10
    assert d.overrides["identity_min_face_side"] == 20
    assert d.overrides["identity_match_min_side"] == 40
    assert d.within_bounds is True

    # Lejana: p50 < 40
    d = propose_profile(_stats(face_side_p50=25.0))
    assert d.profile == PROFILE_LEJANA
    assert d.overrides["fps"] == 12
    assert d.overrides["porcentaje_mov"] == 30
    assert d.overrides["identity_min_face_side"] == 12
    assert d.overrides["identity_match_min_side"] == 24
    assert d.overrides["sr_embed_min_face"] == 64

    # Oscura: ratio noche/día < 0.7 y luminancia media baja
    d = propose_profile(_stats(
        face_side_p50=50.0, day_faces=50, night_faces=50,
        day_side_p50=60.0, night_side_p50=30.0, luminance_mean=30.0))
    assert d.profile == PROFILE_OSCURA
    assert d.overrides["identity_min_sharpness"] == 40
    assert d.overrides["identity_min_det_score"] == 0.35
    # Sin luminancia medida NO se confirma "oscura".
    d2 = propose_profile(_stats(
        face_side_p50=50.0, day_faces=50, night_faces=50,
        day_side_p50=60.0, night_side_p50=30.0, luminance_mean=None))
    assert d2.profile != PROFILE_OSCURA

    # Alto tránsito: events/h >= 60 y frames/evento >= 40
    d = propose_profile(_stats(
        face_side_p50=50.0, events=500, fps_processed=3.0))
    assert d.profile == PROFILE_ALTO_TRANSITO
    assert d.overrides["fps"] == 12
    assert d.overrides["porcentaje_mov"] == 35
    assert d.overrides["identity_session_ttl_s"] == 10

    # Bajo tránsito: events/h < 15
    d = propose_profile(_stats(
        face_side_p50=50.0, events=60, fps_processed=1.0))
    assert d.profile == PROFILE_BAJO_TRANSITO
    assert d.overrides["fps"] == 8
    assert d.overrides["dontCare"] == 160

    # Movimiento rápido: events/h >= 60 y frames/evento < 40
    d = propose_profile(_stats(
        face_side_p50=50.0, events=500, fps_processed=0.5))
    assert d.profile == PROFILE_MOVIMIENTO_RAPIDO
    assert d.overrides["identity_track_iou"] == 0.2
    assert d.overrides["identity_track_max_age_s"] == 1.5

    # Inestable: reconexiones/h >= 10
    d = propose_profile(_stats(
        face_side_p50=50.0, events=100, reconnects=200))
    assert d.profile == PROFILE_INESTABLE
    assert d.overrides["fps"] == 8
    assert d.overrides["dontCare"] == 160

    # Estándar: sin señal
    d = propose_profile(_stats(face_side_p50=50.0, events=100))
    assert d.profile == PROFILE_ESTANDAR
    assert d.overrides == {}
    assert d.within_bounds is True

    assert len(WORKING_PROFILES) == 7
    assert set(ALL_PROFILES) == set(WORKING_PROFILES) | {PROFILE_ESTANDAR}
    for p in ALL_PROFILES:
        assert profile_summary(p)["profile"] == p


def test_perfil_inestable_por_errores_y_porcentaje():
    # fallo lectura/decode >= 1 %
    d = propose_profile(_stats(
        face_side_p50=50.0, events=100, decode_errors=2,
        read_failures=3, frames_read=400))
    assert d.profile == PROFILE_INESTABLE
    # >= 50 errores / 67 min (con ventana de 6 h)
    d2 = propose_profile(_stats(
        face_side_p50=50.0, events=100, decode_errors=150,
        read_failures=150))
    assert d2.profile == PROFILE_INESTABLE


# ---------------------------------------------------- 2) datos insuficientes

@pytest.mark.parametrize("kw", [
    dict(faces_n=MIN_FACES - 1, events=200, window_s=WINDOW),
    dict(faces_n=100, events=MIN_EVENTS - 1, window_s=WINDOW),
    dict(faces_n=100, events=200, window_s=MIN_WINDOW_S - 1),
])
def test_datos_insuficientes_estandar_sin_overrides(kw):
    raw = _raw(**kw)
    d = propose_profile(raw)
    assert d.insufficient_data is True
    assert d.profile == PROFILE_ESTANDAR
    assert d.overrides == {}
    assert d.previous is None
    # También con aprendizaje: no lanza y devuelve salida segura.
    d2 = decide_profile(raw, now=1000.0)
    assert d2.insufficient_data is True
    assert d2.profile == PROFILE_ESTANDAR
    assert d2.overrides == {}


# ---------------------------------------------------------- 3) clamp límites

def test_clamp_overrides_descarta_fuera_de_rango_y_within_bounds():
    clean, within, rejected = validate_overrides(
        PROFILE_LEJANA, {"fps": 99, "identity_min_face_side": 12})
    assert within is False
    assert clean == {"identity_min_face_side": 12}
    assert any(r[0] == "fps" for r in rejected)
    # Por debajo del mínimo global/perfil también se descarta.
    clean, within, _ = validate_overrides(PROFILE_CERCANA, {"fps": 4})
    assert clean == {} and within is False
    # Clave prohibida (nunca tocar encendida/sistema) o de otro perfil.
    clean, within, _ = validate_overrides(
        PROFILE_OSCURA, {"encendida": 0, "sistema": 1, "fps": 12})
    assert clean == {} and within is False
    # Estándar no admite overrides.
    clean, within, _ = validate_overrides(PROFILE_ESTANDAR, {"fps": 10})
    assert clean == {} and within is False
    assert sanitize_overrides(PROFILE_LEJANA, {"fps": 12, "x": 1}) == \
        {"fps": 12}


# ------------------------------------------------------ 4) no bloquear

def test_no_bloquea_captura_fps_mov_dontcare_y_claves():
    # Señales extremas/fixtures raros: nunca fps<5, mov<20 ni dontCare>220.
    cases = [
        _stats(face_side_p50=100.0, events=1000, reconnects=1000,
               decode_errors=1000, fps_processed=10.0),
        _stats(face_side_p50=5.0, events=10000, fps_processed=0.01),
        _stats(face_side_p50=50.0, events=20, reconnects=500,
               frames_read=10, decode_errors=9),
    ]
    for st in cases:
        d = propose_profile(st)
        ov = d.overrides
        assert d.within_bounds is True
        assert ov.get("fps", 5) >= 5
        assert ov.get("porcentaje_mov", 20) >= 20
        assert ov.get("dontCare", 0) <= 220
        assert ov.get("identity_min_face_side", 10) >= 10
        assert "encendida" not in ov and "sistema" not in ov
    # Todos los perfiles definidos respetan los mínimos/máximos.
    for prof in WORKING_PROFILES:
        for key, val in default_overrides(prof).items():
            lo, hi = bounds_for(prof, key)
            assert lo <= float(val) <= hi
    assert CAPTURE_RANGOS["fps"][0] == 5.0
    assert CAPTURE_RANGOS["porcentaje_mov"][0] == 20.0
    assert CAPTURE_RANGOS["dontCare"][1] == 220.0


# ---------------------------------------------------------- 5) reversión

def test_reversion_restaura_estado_anterior_e_idempotente(tmp_path):
    st = _stats(cam="14", face_side_p50=25.0)   # lejana
    res = apply_profiles(tmp_path, [st], now=1000.0, write=True)
    assert res["written"] is True
    profs = load_profiles(tmp_path)
    entry = profs["1:14"]
    assert entry["profile"] == PROFILE_LEJANA
    assert entry["previous"] == {"profile": PROFILE_ESTANDAR,
                                 "overrides": {}}
    saved_before = json.loads(json.dumps(entry["overrides"]))
    rev = revert_profile(tmp_path, "1:14", now=2000.0)
    assert rev["reverted"] is True
    assert rev["entry"]["profile"] == PROFILE_ESTANDAR
    assert rev["entry"]["overrides"] == {}
    # Idempotente: una segunda reversión no cambia nada.
    rev2 = revert_profile(tmp_path, "1:14", now=3000.0)
    assert rev2["reverted"] is False
    assert load_profiles(tmp_path)["1:14"]["profile"] == PROFILE_ESTANDAR

    # Cambio A -> B -> revert restaura exactamente A (perfil + overrides).
    st_a = _stats(cam="15", face_side_p50=70.0)   # cercana
    apply_profiles(tmp_path, [st_a], now=1000.0, write=True)
    a = load_profiles(tmp_path)["1:15"]
    assert a["profile"] == PROFILE_CERCANA
    st_b = _stats(cam="15", face_side_p50=20.0)   # lejana (confianza alta)
    apply_profiles(tmp_path, [st_b], now=1000.0 + 6 * 3600 + 10, write=True)
    b = load_profiles(tmp_path)["1:15"]
    assert b["profile"] == PROFILE_LEJANA
    assert b["previous"]["profile"] == PROFILE_CERCANA
    rev_b = revert_profile(tmp_path, "1:15", now=1000.0 + 8 * 3600)
    assert rev_b["reverted"] is True
    assert rev_b["entry"]["profile"] == PROFILE_CERCANA
    assert rev_b["entry"]["overrides"] == a["overrides"]
    assert saved_before == entry["overrides"]

    # revert_all también es idempotente.
    apply_profiles(tmp_path, [_stats(cam="16", face_side_p50=20.0)],
                   now=1000.0, write=True)
    all1 = revert_all(tmp_path, now=5000.0)
    assert all1["reverted"] >= 1
    all2 = revert_all(tmp_path, now=6000.0)
    assert all2["reverted"] == 0


# ---------------------------------------------------------- 6) histéresis

def test_histeresis_una_ventana_ambigua_no_cambia_dos_si(tmp_path):
    t0 = 1000.0
    # Perfil inicial cercana.
    st_cerca = _stats(cam="21", face_side_p50=70.0)
    apply_profiles(tmp_path, [st_cerca], now=t0, write=True)
    assert load_profiles(tmp_path)["1:21"]["profile"] == PROFILE_CERCANA

    # Propuesta lejana con confianza 0.68 (<0.7): una ventana no cambia.
    st_amb = _stats(cam="21", face_side_p50=35.0)
    d = propose_profile(st_amb)
    assert d.profile == PROFILE_LEJANA
    assert d.confidence < HYSTERESIS_CONFIDENCE
    apply_profiles(tmp_path, [st_amb], now=t0 + 6 * 3600, write=True)
    e1 = load_profiles(tmp_path)["1:21"]
    assert e1["profile"] == PROFILE_CERCANA
    assert e1["pending_profile"] == PROFILE_LEJANA
    assert e1["pending_count"] == 1

    # Segunda ventana consecutiva con la misma propuesta: cambia.
    apply_profiles(tmp_path, [st_amb], now=t0 + 12 * 3600, write=True)
    e2 = load_profiles(tmp_path)["1:21"]
    assert e2["profile"] == PROFILE_LEJANA
    assert e2["previous"]["profile"] == PROFILE_CERCANA

    # Confianza alta (>=0.7) cambia en una sola ventana.
    st_fuerte = _stats(cam="22", face_side_p50=20.0)
    assert propose_profile(st_fuerte).confidence >= HYSTERESIS_CONFIDENCE
    apply_profiles(tmp_path, [_stats(cam="22", face_side_p50=70.0)],
                   now=t0, write=True)
    apply_profiles(tmp_path, [st_fuerte], now=t0 + 6 * 3600 + 5, write=True)
    assert load_profiles(tmp_path)["1:22"]["profile"] == PROFILE_LEJANA


def test_histeresis_no_recalcula_ventana_corta_ni_cooldown(tmp_path):
    t0 = 1000.0
    st = _stats(cam="23", face_side_p50=70.0)
    apply_profiles(tmp_path, [st], now=t0, write=True)
    # Cambio propuesto con confianza alta pero dentro del cooldown de 6 h.
    st_new = _stats(cam="23", face_side_p50=20.0)
    apply_profiles(tmp_path, [st_new], now=t0 + 3600, write=True)
    e = load_profiles(tmp_path)["1:23"]
    assert e["profile"] == PROFILE_CERCANA
    assert e["last_change_ts"] == t0
    # Ventana < 6 h / <30 muestras: salida segura sin tocar el perfil.
    short = _stats(cam="23", face_side_p50=20.0, window_s=3600.0)
    apply_profiles(tmp_path, [short], now=t0 + 20 * 3600, write=True)
    assert load_profiles(tmp_path)["1:23"]["profile"] == PROFILE_CERCANA


# --------------------------------------------------------- 7) determinismo

def test_determinismo_misma_entrada_mismo_json(tmp_path):
    st = _stats(cam="24", face_side_p50=25.0, events=400, fps_processed=0.5)
    a = propose_profile(st, now=1234.5).to_dict()
    b = propose_profile(st, now=1234.5).to_dict()
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    # Persistencia byte a byte iguales para mismos inputs/now.
    apply_profiles(tmp_path / "a", [st], now=1000.0, write=True)
    apply_profiles(tmp_path / "b", [st], now=1000.0, write=True)
    pa = open(profiles_path(tmp_path / "a", None), encoding="utf-8").read()
    pb = open(profiles_path(tmp_path / "b", None), encoding="utf-8").read()
    assert pa == pb


# --------------------------------------------------------- 8) día/noche

def test_dia_noche_sin_muestras_night_none_sin_dividir_cero():
    st = _stats(day_faces=50, night_faces=0, day_side_p50=60.0,
                night_side_p50=None)
    d = propose_profile(st)
    assert d.day_night["day"] is not None
    assert d.day_night["night"] is None
    assert d.window["day"] == 50 and d.window["night"] == 0
    # Menos de 30 muestras en ambas franjas -> ambas None.
    st2 = _stats(day_faces=10, night_faces=10, day_side_p50=60.0,
                 night_side_p50=30.0)
    d2 = propose_profile(st2)
    assert d2.day_night == {"day": None, "night": None}
    # Con >=30 en ambas franjas se rellenan.
    st3 = _stats(day_faces=40, night_faces=40, day_side_p50=60.0,
                 night_side_p50=30.0)
    d3 = propose_profile(st3)
    assert d3.day_night["day"]["profile"] == PROFILE_CERCANA
    assert d3.day_night["night"]["profile"] == PROFILE_LEJANA


# ----------------------------------------------- 9) entrada corrupta/fail-safe

def test_entrada_corrupta_o_parcial_estandar_fail_safe():
    for bad in (None, "basura", 123, [],
                {"camera_id": "x", "faces_n": "abc", "events": None,
                 "window_s": "mal", "face_sizes_px": "no"},
                {"camera_id": "y", "face_sizes_px": {10: 3, 20: 2}}):
        d = decide_profile(bad, now=0.0)
        assert d.profile == PROFILE_ESTANDAR
        assert isinstance(d.overrides, dict)
        assert d.insufficient_data is True
    d = decide_profile({"camera_id": "y",
                        "face_sizes_px": {10: 30, 20: 30, 30: 30},
                        "events": 50, "window_s": WINDOW}, now=0.0)
    assert d.insufficient_data is False
    assert d.profile == PROFILE_LEJANA
    # V4/S14b: política global -> overrides efectivos {}; diagnóstico conserva
    # el valor propuesto sin aplicarlo.
    assert d.overrides == {}
    assert d.diagnostic_overrides["fps"] == 12


# --------------------------------------------- 10) informe CLI 42 cámaras

def _fixture_42():
    rows = []
    # 11 cámaras local 1 (14..24), 31 local 3 (35..65)
    for i, cam in enumerate(range(14, 25)):
        if i == 0:
            # ausente explícita
            rows.append(_raw(str(cam), "1", present=False, faces_n=0,
                             events=0))
        elif i == 1:
            # insuficiente (pocas muestras)
            rows.append(_raw(str(cam), "1", faces_n=4, events=30))
        elif i % 3 == 0:
            rows.append(_raw(str(cam), "1", face_side_p50=70.0))
        else:
            rows.append(_raw(str(cam), "1", face_side_p50=50.0))
    for i, cam in enumerate(range(35, 66)):
        if i % 5 == 0:
            rows.append(_raw(str(cam), "3", face_side_p50=25.0,
                             coverage=0.1))
        elif i % 7 == 0:
            rows.append(_raw(str(cam), "3", faces_n=10, events=40,
                             face_side_p50=50.0))
        else:
            rows.append(_raw(str(cam), "3", face_side_p50=50.0,
                             coverage=0.6))
    return rows


def test_informe_cli_42_camaras_marca_ausente_insuficiente_y_no_escribe(
        tmp_path, capsys, monkeypatch):
    rows = _fixture_42()
    fixture = tmp_path / "agregados42.json"
    fixture.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.delenv("RF_CAPTURE_PROFILE_APPLY", raising=False)

    # JSON por stdout, solo lectura: no crea camera_profiles.json.
    rc = ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
                   "--json", "--now", "1000"])
    assert rc == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["n_cameras"] == 42
    assert len(report["cameras"]) == 42
    by_key = {c["key"]: c for c in report["cameras"]}
    assert "1:14" in by_key and "3:65" in by_key
    assert by_key["1:14"]["status"] == "ausente"
    assert by_key["1:15"]["status"] == "insuficiente"
    assert by_key["3:35"]["profile"] == PROFILE_LEJANA
    assert any(c["status"] == "ok" for c in report["cameras"])
    assert not os.path.exists(profiles_path(tmp_path))

    # Markdown: tabla con todas las cámaras y marcas ausente/insuficiente.
    rc2 = ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
                    "--md", "--now", "1000"])
    assert rc2 == 0
    md = capsys.readouterr().out
    assert "Cámaras: **42**" in md
    assert "ausente" in md and "insuficiente" in md
    assert "| 1 | 14 |" in md and "| 3 | 65 |" in md
    assert not os.path.exists(profiles_path(tmp_path))

    # --apply --dry-run sigue sin escribir.
    rc3 = ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
                    "--apply", "--dry-run", "--json", "--now", "1000"])
    assert rc3 == 0
    rep3 = json.loads(capsys.readouterr().out)
    assert rep3["apply"]["dry_run"] is True
    assert rep3["apply"]["written"] is False
    assert not os.path.exists(profiles_path(tmp_path))

    # --apply explícito persiste perfiles (solo runtime gitignored).
    rc4 = ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
                    "--apply", "--json", "--now", "1000"])
    assert rc4 == 0
    rep4 = json.loads(capsys.readouterr().out)
    assert rep4["apply"]["written"] is True
    prof = load_profiles(tmp_path)
    assert len(prof) == 42
    assert prof["3:35"]["profile"] == PROFILE_LEJANA
    assert prof["1:14"]["profile"] == PROFILE_ESTANDAR
    # Privacidad: sin imágenes/embeddings/personas/URLs en el JSON.
    raw_prof = open(profiles_path(tmp_path), encoding="utf-8").read()
    for forbidden in ("rtsp://", "password", "embedding", "\"persona\"",
                      "\"person\""):
        assert forbidden not in raw_prof


def test_informe_riesgos_cobertura_resolucion_frames_y_antes_despues(tmp_path):
    rows = [
        _raw("14", "1", coverage=0.05, face_side_p50=25.0,
             last_frame_age_s=120.0),
        _raw("15", "1", coverage=0.8, face_side_p50=70.0,
             last_frame_age_s=2.0, reconnects=200),
    ]
    rep = ccr.build_report(rows, now=1000.0)
    rl = rep["risk_lists"]
    assert "1:14" in rl["baja_cobertura"]
    assert "1:14" in rl["escasa_resolucion_facial"]
    assert "1:14" in rl["sin_fotogramas_recientes"]
    assert "1:15" in rl["inestables"]
    # Antes/después por cámara al aplicar (dry-run no escribe).
    res = apply_profiles(tmp_path, rows, now=1000.0, write=False)
    assert res["written"] is False
    assert res["before"]["1:14"] is None
    assert res["after"]["1:14"]["profile"] == PROFILE_LEJANA
    assert "1:14" in res["changed"]
    assert res["decisions"]["1:14"]["profile"] == PROFILE_LEJANA
    assert not os.path.exists(profiles_path(tmp_path))


def test_apply_respeta_env_flag_y_dry_run_default(tmp_path, capsys,
                                                  monkeypatch):
    rows = _fixture_42()
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setenv("RF_CAPTURE_PROFILE_APPLY", "1")
    # Sin --apply explícito pero con env y --dry-run: no escribe.
    ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
              "--dry-run", "--json", "--now", "1000"])
    assert not os.path.exists(profiles_path(tmp_path))
    # Env + sin dry-run: aplica (flag explícito por entorno).
    ccr.main(["--input", str(fixture), "--ruta", str(tmp_path),
              "--json", "--now", "1000"])
    assert os.path.exists(profiles_path(tmp_path))
    capsys.readouterr()
