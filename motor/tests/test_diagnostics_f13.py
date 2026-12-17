"""Tests V3/F13 — diagnóstico solo lectura, embudo y contrato F13API."""
from __future__ import annotations

import json

import pytest

from motor.core import diagnostics_f13 as d13


def _status(now=1000.0, **kw):
    cams = []
    for i in range(42):
        local = "1" if i < 11 else "3"
        cam_id = str(14 + i) if i < 11 else str(35 + (i - 11))
        c = {
            "camera_id": cam_id, "fps": 10, "processed_fps_60s": 2.0,
            "frame_age_s": 1.5, "events": 20, "reconnects": 0,
            "error": False, "capture": {
                "state": "ok", "child_alive": True, "width": 1920,
                "height": 1080, "codec": "h264", "frames_read": 100,
                "dropped": 1, "delivered_fps_60s": 2.0,
                "decoded_fps_60s": 2.0, "source_fps": 25.0,
                "time_to_first_frame_s": 1.2, "open_attempts": 1,
                "open_failures": 0, "decode_errors": 0, "read_failures": 0,
            },
            "stream_profile": {"channel": 1, "subtype": 0},
        }
        if i == 2:
            c["error"] = True
            c["last_error"] = "read_timeout"
        if i == 3:
            c["frame_age_s"] = 45.0
        cams.append(c)
    st = {
        "ts": now - 10.0, "started_at": now - 283.0, "elapsed_s": 273.0,
        "mode": "authority", "generation": "1797-test",
        "threads": 42, "capture_max_fps": 8.0,
        "health": {"state": "degraded", "capture_state": "degraded",
                   "pipeline_state": "ok", "reasons": ["1 cámara(s) con error"],
                   "restart_required": False},
        "cameras": cams,
        "events": {"total": 981, "kept_evidence": 172},
        "candidates": {"accepted": 4465, "replaced": 1869, "stale": 0,
                       "shed": 0, "full": 0},
        "broker": {"pending": 17, "saturated": False, "overflows": 3},
        "consolidation": {"pending": 0},
        "hq": {"enabled": False, "manager": {"stats": {"paused": 0},
                                             "last_error": None},
               "candidates": {"accepted": 0}},
        "inference": {
            "processed": 1329, "faces": 576, "matches": 30,
            "provisional": 1, "reinforced": 0, "deferred": 361,
            "discarded": 159, "errors": 0, "pending": 0,
            "hq_queued": 41, "hq_faces": 0,
            "latency_s": {"n": 256, "p50": 4.7, "p95": 17.9, "max": 38.1},
            "queue_wait_s": {"n": 10, "p50": 0.1, "p95": 0.2, "max": 0.3},
            "frame_age_s": {"n": 10, "p50": 1.0, "p95": 2.0, "max": 3.0},
            "end_to_end_s": {"n": 10, "p50": 5.0, "p95": 36.5, "max": 40.0},
            "lock_wait_s": 0.0,
            "publication": {"applied": 120, "duplicates": 1, "errors": 0,
                            "evidence": {"written": 10}},
            "identity": {
                "matched": 30, "provisional_created": 1,
                "provisional_reinforced": 0, "candidate_expired": 65,
                "candidates_active": 12, "deferred": 361, "discarded": 159,
                "pending_publications": 2,
                "discard_reasons": {"small_face": 20, "low_sharpness": 0,
                                    "low_det_score": 99, "low_faceness": 62},
                "defer_reasons": {"candidate_pending": 132,
                                  "small_face_existing": 78,
                                  "accumulating": 58, "gray_pending": 4},
            },
            "rescue": {"queued": 0, "done": 0, "matched": 0,
                       "rejected": 0, "breaker_trips": 0},
        },
    }
    st.update(kw)
    return st


def test_estados_frescura_fresh_late_sin_datos_desconocido(tmp_path):
    now = 1000.0
    ok_path = tmp_path / "stream_status.json"
    ok_path.write_text(json.dumps(_status(now)), encoding="utf-8")
    st, block = d13.read_status_file(str(ok_path), now)
    assert st is not None and block["estado"] == "fresh"
    assert block["age_s"] == pytest.approx(10.0)

    # atrasado (>60 s)
    late = _status(now - 120.0)
    late_path = tmp_path / "late.json"
    late_path.write_text(json.dumps(late), encoding="utf-8")
    st2, b2 = d13.read_status_file(str(late_path), now)
    assert st2 is not None and b2["estado"] == "datos_atrasados"
    r2 = d13.normalize_resumen(st2, "1", now, freshness_block=b2)
    assert r2["freshness"]["estado"] == "datos_atrasados"
    assert r2["status"]["freshness"] == "datos_atrasados"

    # ausente -> sin_datos con nulls + missing_fields (nunca ceros)
    st3, b3 = d13.read_status_file(str(tmp_path / "nope.json"), now)
    assert st3 is None and b3["estado"] == "sin_datos"
    r3 = d13.normalize_resumen(None, "1", now)
    assert r3["freshness"]["estado"] == "sin_datos"
    assert r3["counters"] is None and r3["funnel"] is None
    assert "counters.faces" in r3["missing_fields"]

    # corrupto -> desconocido
    bad = tmp_path / "bad.json"
    bad.write_text("{esto no es json", encoding="utf-8")
    st4, b4 = d13.read_status_file(str(bad), now)
    assert st4 is None and b4["estado"] == "desconocido"
    r4 = d13.normalize_resumen({"ts": None}, "1", now)
    assert r4["freshness"]["estado"] == "desconocido"


def test_resumen_correspondencia_contadores_embudo_y_null_missing():
    now = 1000.0
    r = d13.normalize_resumen(_status(now), "1", now)
    assert r["schema_version"] == 1 and r["scope"] == "live"
    assert r["local_id"] == "1"
    assert r["freshness"]["estado"] == "fresh"
    assert r["cameras"]["configuradas"] == 42
    assert r["cameras"]["presentes"] == 42
    assert r["cameras"]["ok"] == 40
    assert r["cameras"]["degradadas"] == 1
    assert r["cameras"]["error"] == 1

    c = r["counters"]
    assert c["events_total"] == 981 and c["events_kept"] == 172
    assert c["processed"] == 1329 and c["faces"] == 576
    assert c["matches"] == 30 and c["provisional"] == 1
    assert c["deferred"] == 361 and c["discarded"] == 159
    assert c["candidate_expired"] == 65
    assert c["candidates_active"] == 12

    f = r["funnel"]
    assert f["events"] == c["events_total"]
    assert f["processed"] == c["processed"]
    assert f["faces"] == c["faces"]
    assert f["faces_discarded"] == c["discarded"]
    assert f["faces_conserved"] == c["faces"] - c["discarded"]
    assert f["candidates"]["accepted"] == 4465
    assert f["identificaciones"]["capturas"] == 31
    # Capturas != personas únicas: no se inventa el dato live.
    assert f["identificaciones"]["personas_unicas"] is None
    assert "funnel.identificaciones.personas_unicas" in r["missing_fields"]
    assert f["faces_no_face_events"] is None
    assert "funnel.faces_no_face_events" in r["missing_fields"]

    lr = r["loss_reasons"]
    assert lr["small_face"] == 20
    assert lr["low_det_score"] == 99
    assert lr["low_faceness"] == 62
    assert lr["candidate_pending"] == 132
    assert lr["small_face_existing"] == 78
    assert lr["accumulating"] == 58
    assert lr["gray_pending"] == 4
    assert lr["sin_cara"] is None
    assert lr["hq_no_disponible"] is True
    assert lr["saturacion"] is False
    assert lr["identidad_no_resuelta"] == 361
    assert lr["fuentes"]["small_face"] == \
        "st.inference.identity.discard_reasons"

    assert r["latency"]["inference"]["p95"] == pytest.approx(17.9)
    assert r["latency"]["end_to_end"]["p95"] == pytest.approx(36.5)
    assert r["latency"]["bd_e2e"] is None
    assert r["hq"]["hq_queued"] == 41
    assert r["rescue"]["queued"] == 0
    assert r["by_camera_available"] is False


def test_camaras_filtros_paginacion_y_fecha_live():
    st = _status()
    now = 1000.0
    out = d13.normalize_camaras(st, "1", now)
    assert out["scope"] == "live"
    assert out["total"] == 42 and len(out["cameras"]) == 42
    # filtros por cámara y estado
    out2 = d13.normalize_camaras(st, "1", now,
                                 filters={"camara": "16"})
    assert out2["total"] == 1 and out2["cameras"][0]["camera_id"] == "16"
    out3 = d13.normalize_camaras(st, "1", now,
                                 filters={"estado": "error"})
    assert out3["total"] == 1
    assert out3["cameras"][0]["camera_id"] == "16"
    out4 = d13.normalize_camaras(st, "1", now,
                                 filters={"estado": "degradada"})
    assert out4["total"] == 1 and out4["cameras"][0]["camera_id"] == "17"
    # paginación
    pag = d13.normalize_camaras(st, "1", now,
                                filters={"page": 2, "per_page": 10})
    assert pag["page"] == 2 and pag["per_page"] == 10
    assert len(pag["cameras"]) == 10 and pag["total"] == 42
    # fecha en live no miente: se ignora y se indica
    fe = d13.normalize_camaras(st, "1", now,
                               filters={"desde": "2026-01-01"})
    assert fe.get("nota") == "filtro_fecha_ignorado_en_live"
    assert fe["by_camera_available"] is False
    assert "calidad_por_camara" in fe["missing_fields"]
    assert all(c["calidad"] is None and c["hq"] is None
               and c["latencia"] is None for c in out["cameras"])


def test_motivos_separados_discard_defer_sin_cara_y_filtro_camara():
    st = _status()
    out = d13.normalize_motivos(st, "1", 1000.0)
    rows = {r["motivo"]: r for r in out["motivos"]}
    assert rows["sin_cara"]["rama"] == "sin_cara"
    assert rows["small_face"]["rama"] == "discard"
    assert rows["low_det_score"]["rama"] == "discard"
    assert rows["candidate_pending"]["rama"] == "defer"
    assert rows["small_face_existing"]["rama"] == "defer"
    assert rows["small_face"]["n"] == 20
    assert rows["candidate_pending"]["n"] == 132
    assert rows["small_face"]["pct"] == pytest.approx(
        round(100.0 * 20 / 576, 2))
    # Filtro por cámara sin desglose live: n/pct null + missing by_camera.
    filt = d13.normalize_motivos(st, "1", 1000.0,
                                 filters={"camara": "14"})
    assert filt["by_camera_available"] is False
    assert "by_camera" in filt["missing_fields"]
    assert all(r["n"] is None for r in filt["motivos"]
               if r["rama"] != "sin_cara")


def test_foto_ficha_persistido_faltantes_y_privacidad():
    sidecar = {
        "foto_id": "f1", "clave": "g1:1:17:0", "generation": "g1",
        "session_key": "1:17:0", "camera_id": "17", "local_id": 1,
        "ts": 1000.0, "estado": "asignado", "verdict": "match",
        "reason": "match", "source": "", "n_frames": 1, "n_caras": 1,
        "mejor_lado_px": 58.0, "mejor_nitidez": 714.9,
        "mejor_faceness": None, "calidad": 0.8, "p_fiable": 0.97,
        "person": "AbC123", "embedding": [0.1, 0.2],
        "face_bbox": [0.1, 0.2, 0.5, 0.6],
    }
    f = d13.foto_ficha(sidecar, {"e2e_s": 12.3, "cam": "17"},
                       foto_bd={"id": 55, "original_width": 1920,
                                "original_height": 1080,
                                "generada_hq": 1, "sr_applied": 0,
                                "display_upscaled": 0},
                       avist={"id": 7, "estado": "asignado",
                              "metodo": "match"})
    assert f["resolucion_facial_original"] == 58.0
    assert f["calidad"]["sharpness"] == 714.9
    assert f["tratamientos"]["generada_hq"] == 1
    assert f["tiempo_procesamiento_s"] == pytest.approx(12.3)
    assert f["metodo_recuperacion"]["verdict"] == "match"
    assert f["persona_identificada"] is True
    # Nulos explícitos para lo no persistido.
    assert f["resolucion_facial_final"] is None
    assert "resolucion_facial_final" in f["faltantes"]
    assert "tratamientos.adaptativo" in f["faltantes"]
    assert "fotogramas_mfsr" in f["faltantes"]
    # Privacidad: sin embedding ni bbox en la respuesta.
    blob = json.dumps(f)
    assert "embedding" not in f["sidecar"]
    assert "face_bbox" not in f["sidecar"]
    assert "0.1, 0.2" not in blob.replace(" ", "")
    # Sin persona -> motivo_no_identificacion
    sc2 = dict(sidecar)
    sc2.pop("person")
    sc2["estado"] = "sin_rostro"
    sc2["verdict"] = "discard"
    sc2["reason"] = "small_face"
    f2 = d13.foto_ficha(sc2, None)
    assert f2["persona_identificada"] is False
    assert f2["motivo_no_identificacion"] == "small_face"
    assert "tiempo_procesamiento_s" in f2["faltantes"]


def test_serie_buckets_filtros_y_error_metrica():
    eventos = [
        {"ts": 3600.0, "cam": "14", "valor": 2},
        {"ts": 3610.0, "cam": "14", "valor": 3},
        {"ts": 3660.0, "cam": "15", "valor": 5},
        {"ts": 90000.0, "cam": "14", "valor": 7},
    ]
    s = d13.build_serie(eventos, "eventos", 0, 200000, bucket="hour")
    assert s["bucket"] == "hour"
    vals = {b["ts"]: b["valor"] for b in s["buckets"]}
    assert vals["1970-01-01 01:00"] == 10.0
    assert vals["1970-01-02 01:00"] == 7.0
    s2 = d13.build_serie(eventos, "eventos", 0, 200000, bucket="day",
                         camara="14")
    assert sum(b["valor"] for b in s2["buckets"]) == 12.0
    lat = d13.build_serie([
        {"ts": 3600.0, "cam": "14", "e2e_s": 10.0},
        {"ts": 3610.0, "cam": "14", "e2e_s": 20.0},
    ], "latencia_bd", 0, 9999)
    assert lat["buckets"][0]["valor"] == pytest.approx(15.0)
    assert lat["buckets"][0]["n"] == 2
    bad = d13.build_serie([], "inventada", 0, 10)
    assert bad["error"] == "metrica_no_permitida"


def test_cli_determinismo_y_schema_aditivo(tmp_path, capsys):
    now = 1000.0
    p = tmp_path / "status.json"
    p.write_text(json.dumps(_status(now)), encoding="utf-8")
    rc = d13.main(["--status", str(p), "--local", "1",
                   "--now", str(now), "--accion", "resumen"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == 1
    assert out["scope"] == "live"
    # Determina determinista con mismos inputs/now.
    out2 = d13.normalize_resumen(_status(now), "1", now)
    assert json.dumps(out, sort_keys=True) == json.dumps(out2, sort_keys=True)
