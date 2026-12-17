"""Tests de F0: métricas de captura, línea base, banco y comparación.

Cubren:
- conversión acumulado → incremento por intervalo;
- detección de reinicio (generación/arranque/acumulado que baja) sin negativos;
- inclusión de todas las cámaras configuradas (ausentes marcadas);
- informe separado por establecimiento y cámara;
- reproducibilidad sobre el mismo fixture;
- banco de evaluación: validación, representación, split reproducible;
- comparación antes/después;
- lectura ligera de /proc y coste estimado del monitor.
"""
from __future__ import annotations

import copy
import json
import os

from motor.audit import capture_baseline as cb
from motor.audit import capture_benchmark as bench
from motor.audit import capture_compare as cc
from motor.core import capture_metrics as cm


# ---------------------------------------------------------------------------
# Fixtures sintéticos (sin datos reales ni imágenes)
# ---------------------------------------------------------------------------


def _camara(cid: str, *, local_id: int = 1, frames: int = 100,
            events: int = 4, crossings: int = 1, reconnects: int = 0,
            fps: float = 2.0, frame_age: float = 0.4) -> dict:
    return {
        "camera_id": str(cid),
        "local_id": local_id,
        "fps": 12,
        "stream_profile": {"channel": "1", "subtype": "1"},
        "frames": frames,
        "events": events,
        "crossings": crossings,
        "crossing_error": "",
        "buffer": {"frames": 10, "evicted": frames // 10,
                   "overflow_events": 0},
        "error": "",
        "last_frame_ts": 1797520000.0,
        "frame_age_s": frame_age,
        "reconnects": reconnects,
        "last_error": "",
        "capture_dropped": 5,
        "capture_lag_s": 0.05,
        "processed_fps_15s": fps,
        "processed_fps_60s": fps,
        "capture": {
            "state": "streaming", "backend": "thread", "codec": "H.264",
            "width": 1280, "height": 720, "source_fps": 12.0,
            "decoded_fps_15s": fps + 1, "decoded_fps_60s": fps + 1,
            "decoded_total": frames + 20, "delivered_total": frames,
            "replaced_total": 10, "reconnect_count": reconnects,
            "child_restart_count": 0, "errors_by_category": {"empty_read": 1},
            "reconnect_reasons": {"empty_read": reconnects},
        },
    }


def _status(*, local_id: int = 1, camaras=None, gen: str = "g1",
            started: float = 1000.0, elapsed: float = 100.0,
            events: int = 10, kept: int = 2, accepted: int = 50,
            replaced: int = 3, stale: int = 1, processed: int = 100,
            faces: int = 20, small_kept: int = 5, matches: int = 2,
            provisional: int = 1, reinforced: int = 1, deferred: int = 4,
            discarded: int = 2, hq_queued: int = 3, hq_faces: int = 1,
            rescue_queued: int = 2, discard_reasons=None,
            defer_reasons=None, admission_reasons=None) -> dict:
    cams = camaras if camaras is not None else [
        _camara("14", local_id=local_id), _camara("15", local_id=local_id)]
    return {
        "mode": "authority",
        "generation": gen,
        "instance": "rf",
        "started_at": started,
        "elapsed_s": elapsed,
        "ts": started + elapsed,
        "cameras": cams,
        "candidates": {"accepted": accepted, "duplicates": 0, "full": 0,
                       "shed": 0, "stale": stale, "replaced": replaced},
        "events": {"total": events, "kept_evidence": kept},
        "crossings": {"total": 3, "saved": 3, "errors": 0, "dropped": 0},
        "clips": {"encoded": 2, "failed": 0, "dropped": 0,
                  "frames_written": 12},
        "consolidation": {"ops": 1, "pending": 0},
        "broker": {"accepted": accepted, "duplicates": 0, "overflows": 0,
                   "completed": processed, "dropped_stale": stale,
                   "dropped_replaced": replaced, "dropped_worse": 0,
                   "dropped_protected": 0, "pending": 0,
                   "oldest_frame_age_s": 0.5, "saturated": False},
        "spool": {"pending": 0, "bytes": 0, "usage_pct": 0.0},
        "inference": {
            "processed": processed, "faces": faces, "matches": matches,
            "provisional": provisional, "reinforced": reinforced,
            "deferred": deferred, "discarded": discarded,
            "errors": 0, "low_calls": processed, "high_calls": 1,
            "escalated": 0, "crop_escalations": 0, "low_negatives": 0,
            "detect_roi": 0, "stale_skipped": 0, "out_of_order": 0,
            "publish_skipped_stale": 0, "admitted": 1,
            "admission_skipped": 2, "torso_admitted": 0, "symmetry_used": 0,
            "objects_suppressed": 0, "hq_faces": hq_faces,
            "hq_queued": hq_queued, "body_redetected": 0,
            "calidad_fiable_accepts": 0, "apariencia_hits": 0,
            "pending": 0, "profile_ms": {"det": 12.5},
            "latency_s": {"p50": 0.5, "p95": 1.2},
            "rescue": {"queued": rescue_queued, "done": 1, "matched": 1,
                       "rejected": 0, "breaker_trips": 0},
            "admission_reasons": {"ok": 1, "capped": 1},
            "identity": {
                "matched": matches, "provisional_created": provisional,
                "provisional_reinforced": reinforced, "deferred": deferred,
                "discarded": discarded, "small_face_kept": small_kept,
                "small_face_blocked": 1, "encodings_admitted": 4,
                "encodings_rejected": 0,
                "defer_reasons": dict(defer_reasons or {"accumulating": 3}),
                "discard_reasons": dict(discard_reasons or {"low_det_score": 2}),
                "admission_reasons": dict(admission_reasons or {"ok": 4}),
                "candidates_active": 1, "sessions_active": 0,
                "pending_publications": 0,
            },
        },
        "hq": {"manager": {"stats": {"started": 0, "frames": 0, "crops": 0,
                                     "paused": 0}, "open_ms_n": 0},
               "candidates": {"accepted": 0}},
        "health": {"state": "ok", "capture_state": "ok",
                   "pipeline_state": "ok", "restart_recommended": False,
                   "reasons": []},
    }


def _escribir(path, data) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return path


def _proc_falso(tmp_path, *, utime: int = 100, stime: int = 50,
                rss_pages: int = 250) -> str:
    proc = tmp_path / "proc"
    p = proc / "4242"
    p.mkdir(parents=True, exist_ok=True)
    (p / "comm").write_text("python3\n")
    (p / "cmdline").write_bytes(
        b"python3\x00-m\x00motor.stream_runner\x00--mode\x00authority\x00")
    # Tras ')' los índices 11 y 12 son utime y stime.
    (p / "stat").write_text(
        f"4242 (python3) S 1 1 1 0 -1 0 0 0 0 0 {utime} {stime} 0 0 20 0 "
        f"1 0 1000 0 0\n")
    (p / "statm").write_text(f"1000 {rss_pages} 0 0 0 0 0\n")
    # Un proceso que no es stream_runner no debe contarse.
    q = proc / "999"
    q.mkdir(parents=True, exist_ok=True)
    (q / "comm").write_text("nginx\n")
    (q / "cmdline").write_bytes(b"nginx\x00-g\x00daemon\x00")
    (q / "stat").write_text("999 (nginx) S 1 1 1 0 -1 0 0 0 0 0 999 999 0 0 20 0 1 0 1 0 0\n")
    (q / "statm").write_text("1000 9999 0 0 0 0 0\n")
    (proc / "pressure").mkdir(exist_ok=True)
    (proc / "pressure" / "cpu").write_text(
        "some avg10=1.50 avg60=2.00 avg300=3.00 total=123456\n"
        "full avg10=0.10 avg60=0.20 avg300=0.30 total=12\n")
    (proc / "pressure" / "io").write_text(
        "some avg10=0.05 avg60=0.10 avg300=0.20 total=42\n"
        "full avg10=0.01 avg60=0.02 avg300=0.03 total=4\n")
    return str(proc)


def _recolector(tmp_path, status_path, *, proc=None, camaras_config=None,
                reloj=None, interval_s=10.0):
    return cm.RecolectorCaptura(
        str(tmp_path), interval_s=interval_s,
        status_files={"1": status_path},
        camaras_config=camaras_config,
        permitir_php=False,
        proc_root=proc or _proc_falso(tmp_path),
        reloj=reloj)


# ---------------------------------------------------------------------------
# 1) Acumulados → incrementos por intervalo
# ---------------------------------------------------------------------------


def test_incrementos_acumulado_a_incremento_por_intervalo(tmp_path):
    path = str(tmp_path / "status.json")
    _escribir(path, _status())
    rec = _recolector(tmp_path, path)

    r1 = rec.recolectar(ahora=1797520000.0)
    est1 = r1["establecimientos"]["1"]
    assert est1["metricas"]["eventos_abiertos"] == 10
    assert est1["metricas"]["caras_detectadas"] == 20
    assert all(v == 0 for v in est1["incrementos"].values())
    assert est1["metricas_incremento"]["eventos_abiertos"] == 0

    _escribir(path, _status(
        events=15, accepted=63, processed=120, faces=28, small_kept=9,
        matches=5, discarded=4, hq_queued=7, rescue_queued=4,
        camaras=[_camara("14", frames=160, events=6),
                 _camara("15", frames=100, events=4)]))
    r2 = rec.recolectar(ahora=1797520010.0)
    est2 = r2["establecimientos"]["1"]
    inc = est2["metricas_incremento"]
    assert inc["eventos_abiertos"] == 5
    assert inc["candidatos_generados"] == 13
    assert inc["inferencias"] == 20
    assert inc["caras_detectadas"] == 8
    assert inc["caras_conservadas"] == 4
    assert inc["hq_queued"] == 4
    assert inc["rescue_queued"] == 2
    # fotografías clasificables = matches+provisional+reinforced+defer+discard
    # (matches 2→5 = +3, discarded 2→4 = +2).
    assert inc["fotografias_clasificables"] == 5
    # Incrementos por cámara.
    cam14 = est2["camaras"]["14"]
    assert cam14["incrementos"]["frames"] == 60
    assert cam14["incrementos"]["events"] == 2
    # Nunca negativos.
    assert all(v >= 0 for v in est2["incrementos"].values())
    for cam in est2["camaras"].values():
        assert all(v >= 0 for v in cam["incrementos"].values())


# ---------------------------------------------------------------------------
# 2) Reinicios: sin incrementos negativos
# ---------------------------------------------------------------------------


def test_reinicio_por_generacion_arranque_o_bajada_sin_negativos(tmp_path):
    path = str(tmp_path / "status.json")
    _escribir(path, _status(gen="g1", started=1000.0, events=30, faces=40))
    rec = _recolector(tmp_path, path)
    r1 = rec.recolectar(ahora=1797520000.0)
    assert all(v == 0 for v in r1["establecimientos"]["1"]["incrementos"].values())

    # Reinicio con nueva generación y acumulados que bajan.
    _escribir(path, _status(gen="g2", started=2000.0, events=2, faces=1))
    r2 = rec.recolectar(ahora=1797520010.0)
    est2 = r2["establecimientos"]["1"]
    assert est2["reinicio"] is True
    assert all(v == 0 for v in est2["incrementos"].values())
    assert all(v >= 0 for v in est2["metricas_incremento"].values())

    # Misma generación/arranque: los incrementos vuelven a calcularse.
    _escribir(path, _status(gen="g2", started=2000.0, events=7, faces=4))
    r3 = rec.recolectar(ahora=1797520020.0)
    est3 = r3["establecimientos"]["1"]
    assert est3["reinicio"] is False
    assert est3["metricas_incremento"]["eventos_abiertos"] == 5
    assert est3["metricas_incremento"]["caras_detectadas"] == 3

    # Cambio de started_at con la misma generación → reinicio, deltas 0.
    _escribir(path, _status(gen="g2", started=3000.0, events=8, faces=4))
    r4 = rec.recolectar(ahora=1797520030.0)
    assert r4["establecimientos"]["1"]["reinicio"] is True
    assert all(v == 0 for v in r4["establecimientos"]["1"]["incrementos"].values())

    # Bajada de un acumulado sin cambio de gen/arranque → reinicio.
    _escribir(path, _status(gen="g2", started=3000.0, events=3, faces=1))
    r5 = rec.recolectar(ahora=1797520040.0)
    assert r5["establecimientos"]["1"]["reinicio"] is True
    assert all(v >= 0 for v in r5["establecimientos"]["1"]["incrementos"].values())
    assert all(v == 0 for v in r5["establecimientos"]["1"]["incrementos"].values())


# ---------------------------------------------------------------------------
# 3) Todas las cámaras configuradas, incluidas ausentes
# ---------------------------------------------------------------------------


def test_incluye_todas_las_camaras_configuradas_aunque_esten_ausentes(tmp_path):
    logs = tmp_path / "motor" / "logs"
    # Los estados solo traen 2 cámaras de las 42 configuradas.
    _escribir(str(logs / "stream_status.json"), _status(
        local_id=1, camaras=[_camara("14", local_id=1)]))
    _escribir(str(logs / "stream_status_viavalentia.json"), _status(
        local_id=3, camaras=[_camara("35", local_id=3)]))
    cams_cfg = (
        [{"camera_id": str(c), "local_id": 1} for c in range(14, 25)] +   # 11
        [{"camera_id": str(c), "local_id": 3} for c in range(35, 66)]     # 31
    )
    assert len(cams_cfg) == 42
    rec = cm.RecolectorCaptura(
        str(tmp_path), camaras_config=cams_cfg,
        permitir_php=False, proc_root=_proc_falso(tmp_path))
    inf = rec.recolectar(ahora=1797520000.0)
    res = inf["resumen"]
    assert res["camaras_configuradas"] == 42
    assert res["camaras_presentes"] == 2
    assert res["camaras_ausentes"] == 40
    est1 = inf["establecimientos"]["1"]
    assert est1["camaras"]["14"]["presente"] is True
    assert est1["camaras"]["14"]["estado"] == "ok"
    ausente = est1["camaras"]["24"]
    assert ausente["presente"] is False
    assert ausente["estado"] == "desconocida"
    assert ausente["contadores"] == {}
    assert ausente["medidores"] == {}
    # La cámara 35 está configurada y presente en su local (3).
    est3 = inf["establecimientos"]["3"]
    assert "35" in est3["camaras"]
    assert est3["camaras"]["35"]["presente"] is True
    assert len(est3["camaras"]) == 31


def test_camaras_desde_env_y_normalizacion_de_listas():
    por_env = cm.camaras_desde_env("1:14,15,3:35")
    assert set(por_env["1"]) == {"14", "15"}
    assert set(por_env["3"]) == {"35"}
    lista = cm.normalizar_lista_camaras(["14", "15"])
    assert set(lista["1"]) == {"14", "15"}
    dict_local = cm.normalizar_lista_camaras({"1": ["14"], "3": [35]})
    assert set(dict_local["1"]) == {"14"}
    assert set(dict_local["3"]) == {"35"}


# ---------------------------------------------------------------------------
# 4) Informe separado por establecimiento y cámara
# ---------------------------------------------------------------------------


def test_informe_separado_por_establecimiento_y_camara(tmp_path):
    logs = tmp_path / "motor" / "logs"
    _escribir(str(logs / "stream_status.json"), _status(
        local_id=1, events=10, faces=20,
        camaras=[_camara("14", local_id=1), _camara("15", local_id=1)]))
    _escribir(str(logs / "stream_status_viavalentia.json"), _status(
        local_id=3, events=7, faces=9,
        camaras=[_camara("35", local_id=3), _camara("36", local_id=3)]))
    descubiertos = cm.descubrir_status(str(tmp_path))
    assert set(descubiertos) == {"1", "3"}
    rec = cm.RecolectorCaptura(
        str(tmp_path), permitir_php=False, proc_root=_proc_falso(tmp_path))
    inf = rec.recolectar(ahora=1797520000.0)
    assert set(inf["establecimientos"]) == {"1", "3"}
    e1 = inf["establecimientos"]["1"]
    e3 = inf["establecimientos"]["3"]
    assert e1["nombre"] == "oficina"
    assert e3["nombre"] == "viavalentia"
    assert set(e1["camaras"]) == {"14", "15"}
    assert set(e3["camaras"]) == {"35", "36"}
    assert e1["metricas"]["caras_detectadas"] == 20
    assert e3["metricas"]["caras_detectadas"] == 9
    assert inf["resumen"]["camaras_presentes"] == 4
    # La tabla legible separa los dos establecimientos.
    texto = cm.formatear_resumen(inf)
    assert "Establecimiento 1 (oficina)" in texto
    assert "Establecimiento 3 (viavalentia)" in texto


# ---------------------------------------------------------------------------
# 5) Reproducibilidad sobre el mismo fixture
# ---------------------------------------------------------------------------


def test_reproducibilidad_mismo_fixture(tmp_path):
    path = str(tmp_path / "status.json")
    _escribir(path, _status())
    proc = _proc_falso(tmp_path)
    r1 = cm.RecolectorCaptura(
        str(tmp_path), status_files={"1": path}, permitir_php=False,
        proc_root=proc).recolectar(ahora=1797520000.0)
    r2 = cm.RecolectorCaptura(
        str(tmp_path), status_files={"1": path}, permitir_php=False,
        proc_root=proc).recolectar(ahora=1797520000.0)
    for r in (r1, r2):
        for k in [k for k in r if k.startswith("coste_")]:
            r.pop(k, None)
    assert r1 == r2

    comparacion = cc.comparar(r1, r2)
    for fila in comparacion["global"].values():
        assert fila["delta"] == 0
    for est in comparacion["establecimientos"].values():
        for fila in est["metricas"].values():
            assert fila["delta"] == 0


# ---------------------------------------------------------------------------
# 6) Banco de evaluación: validación, representación y split reproducible
# ---------------------------------------------------------------------------


def _pasos_sinteticos(n_camaras: int = 42, por_camara: int = 12) -> list[dict]:
    pasos = []
    iluminaciones = list(bench.ILUMINACIONES)
    k = 0
    for cam in range(n_camaras):
        cid = str(14 + cam)
        for j in range(por_camara):
            k += 1
            escenario = j % 9
            paso = {
                "id": f"paso-{k:04d}",
                "camera_id": cid,
                "local_id": 1 if cam < 11 else 3,
                "inicio": 1797520000.0 + k * 20,
                "fin": 1797520000.0 + k * 20 + 12,
                "personas": 1,
                "rostros_visibles": 1,
                "rostro_px": 42 + (k % 60),
                "iluminacion": iluminaciones[k % len(iluminaciones)],
                "identificable": "si",
                "distancia": "cercana",
                "velocidad": "normal",
            }
            if escenario == 0:
                paso["distancia"] = "lejana"
            elif escenario == 1:
                paso["grupo"] = True
                paso["personas"] = 2
                paso["rostros_visibles"] = 2
            elif escenario == 2:
                paso["velocidad"] = "rapida"
            elif escenario == 3:
                paso["velocidad"] = "lenta"
            elif escenario == 4:
                paso["rostro_parcial"] = True
            elif escenario == 5:
                paso["personas"] = 0
                paso["rostros_visibles"] = 0
                paso["rostro_px"] = 0
                paso["identificable"] = "no"
                paso["sin_rostro"] = True
            elif escenario == 6:
                paso["personas"] = 0
                paso["rostros_visibles"] = 0
                paso["rostro_px"] = 0
                paso["identificable"] = "no"
                paso["movimiento_sin_persona"] = True
            elif escenario == 7:
                paso["identificable"] = "dudosa"
            pasos.append(paso)
    return pasos


def test_benchmark_validacion_representacion_y_split():
    pasos = _pasos_sinteticos()
    assert len(pasos) == 504
    rep = bench.validar_banco(pasos)
    assert rep["total"] == 504
    assert rep["validos"] == 504
    assert rep["invalidos"] == 0
    assert rep["requisitos"]["ok"] is True
    assert rep["requisitos"]["min_pasos"] is True
    assert rep["requisitos"]["camaras"] is True
    assert rep["requisitos"]["representacion"] is True
    assert rep["cobertura"]["camaras_distintas"] == 42
    assert rep["cobertura"]["faltan"] == []
    agregado = rep["agregado"]["global"]
    assert agregado["pasos"] == 504
    assert agregado["sin_rostro"] >= 1
    assert agregado["grupo"] >= 1
    assert agregado["rostro_parcial"] >= 1
    assert agregado["movimiento_sin_persona"] >= 1

    # Split reproducible e independiente del orden; sin solapamiento.
    s1 = bench.construir_split(pasos, validacion_frac=0.3, semilla=7)
    desordenado = list(reversed(copy.deepcopy(pasos)))
    s2 = bench.construir_split(desordenado, validacion_frac=0.3, semilla=7)
    ids1 = sorted(str(p["id"]) for p in s1["validacion"])
    ids2 = sorted(str(p["id"]) for p in s2["validacion"])
    assert ids1 == ids2
    assert s1["resumen"]["solapamiento"] == []
    assert s1["resumen"]["ajuste"] + s1["resumen"]["validacion"] == 504
    assert s1["resumen"]["ajuste"] > 0 and s1["resumen"]["validacion"] > 0


def test_benchmark_rechaza_pii_y_pasos_incoherentes():
    base = _pasos_sinteticos(1, 2)[0]
    con_pii = dict(base, persona="Ana")
    assert any("prohibido" in e for e in bench.validar_paso(con_pii))
    con_anidado = dict(base, extra={"identidad": "x"})
    assert any("prohibido" in e for e in bench.validar_paso(con_anidado))
    mal_fin = dict(base, fin=base["inicio"])
    assert any("posterior" in e for e in bench.validar_paso(mal_fin))
    mal_rostros = dict(base, personas=1, rostros_visibles=3)
    assert any("no puede superar" in e for e in bench.validar_paso(mal_rostros))
    mal_ilum = dict(base, iluminacion="lunar")
    assert any("iluminacion" in e for e in bench.validar_paso(mal_ilum))
    sin_cara_si = dict(base, rostros_visibles=0, rostro_px=0,
                       identificable="si")
    assert any("identificable" in e for e in bench.validar_paso(sin_cara_si))

    # Banco con duplicados: se reporta y no cuenta como válido de más.
    duplicado = [dict(base), dict(base)]
    rep = bench.validar_banco(duplicado, minimo=1, camaras_requeridas=1)
    assert rep["invalidos"] >= 1
    assert "paso-0001" in rep["duplicados"]
    assert rep["requisitos"]["ok"] is False


def test_benchmark_cargar_jsonl_y_plantilla(tmp_path):
    pasos = _pasos_sinteticos(1, 3)
    path = tmp_path / "banco.jsonl"
    path.write_text("\n".join(json.dumps(p, ensure_ascii=False)
                              for p in pasos) + "\n", encoding="utf-8")
    assert len(bench.cargar_banco(str(path))) == 3
    plantilla = bench.plantilla()
    assert plantilla["requisitos"]["min_pasos"] == 500
    assert plantilla["requisitos"]["camaras"] == 42
    assert "persona" not in plantilla["ejemplo"]
    out = tmp_path / "plantilla.json"
    assert bench.main(["--plantilla", str(out)]) == 0
    assert out.is_file()


# ---------------------------------------------------------------------------
# 7) Comparación antes/después
# ---------------------------------------------------------------------------


def _informe_de(tmp_path, **kwargs):
    path = str(tmp_path / "status.json")
    _escribir(path, _status(**kwargs))
    rec = cm.RecolectorCaptura(
        str(tmp_path), status_files={"1": path}, permitir_php=False,
        proc_root=_proc_falso(tmp_path))
    return rec.recolectar(ahora=1797520000.0)


def test_compare_antes_despues_deltas(tmp_path):
    antes = _informe_de(tmp_path, events=10, faces=20, small_kept=5,
                        processed=100)
    despues = _informe_de(tmp_path, events=15, faces=30, small_kept=12,
                          processed=140)
    rep = cc.comparar(antes, despues)
    g = rep["global"]
    assert g["eventos_abiertos"]["delta"] == 5
    assert g["caras_detectadas"]["delta"] == 10
    assert g["caras_conservadas"]["delta"] == 7
    assert g["inferencias"]["delta"] == 40
    assert g["eventos_abiertos"]["delta_pct"] == 50.0
    est = rep["establecimientos"]["1"]
    assert est["metricas"]["eventos_abiertos"]["delta"] == 5
    assert est["metricas"]["eventos_abiertos"]["direccion"] == "subir"
    cam14 = est["camaras"]["14"]
    assert cam14["contadores"]["frames"]["delta"] == 0
    texto = cc.formatear_comparacion(rep)
    assert "Métricas globales" in texto
    assert "Establecimiento 1" in texto

    # Misma foto → deltas 0.
    ident = cc.comparar(antes, antes)
    assert all(f["delta"] == 0 for f in ident["global"].values())

    # Cámara presente solo en un lado → se reporta sin romper.
    despues2 = copy.deepcopy(despues)
    despues2["establecimientos"]["1"]["camaras"].pop("15", None)
    rep2 = cc.comparar(antes, despues2)
    assert rep2["establecimientos"]["1"]["camaras"]["15"]["presente_despues"] is False


# ---------------------------------------------------------------------------
# 8) /proc, PSI, coste del monitor y sin decodificación de vídeo
# ---------------------------------------------------------------------------


def test_consumo_proceso_psi_y_coste_monitor(tmp_path):
    proc = _proc_falso(tmp_path, utime=100, stime=50, rss_pages=250)
    consumo = cm.leer_consumo_proceso(proc, "stream_runner")
    assert consumo["procesos"] == 1
    assert consumo["pids"] == [4242]
    assert consumo["cpu_ticks"] == 150
    page_kb = int(os.sysconf("SC_PAGE_SIZE")) // 1024
    assert consumo["rss_kb"] == 250 * page_kb
    psi = cm.leer_psi(proc)
    assert psi["cpu"]["some"]["avg10"] == 1.5
    assert psi["io"]["full"]["total"] == 4

    # Incremento de CPU entre dos tomas.
    path = str(tmp_path / "status.json")
    _escribir(path, _status())
    rec = _recolector(tmp_path, path, proc=proc)
    rec.recolectar(ahora=1797520000.0)
    (tmp_path / "proc" / "4242" / "stat").write_text(
        "4242 (python3) S 1 1 1 0 -1 0 0 0 0 0 250 100 0 0 20 0 1 0 1000 0 0\n")
    r2 = rec.recolectar(ahora=1797520010.0)
    assert r2["proceso"]["rf_stream"]["cpu_ticks"] == 350
    assert r2["proceso"]["rf_stream"]["cpu_pct_intervalo"] == 20.0
    assert r2["proceso"]["psi"]["cpu"]["some"]["avg10"] == 1.5

    # Coste objetivo del monitor < 1 % de una CPU (con intervalo 10 s).
    assert r2["coste_cpu_pct_estimado"] is not None
    assert r2["coste_cpu_pct_estimado"] < 1.0
    assert isinstance(r2["coste_colecta_s"], float)

    # El monitor es ligero: el módulo no importa decodificadores de vídeo.
    ruta_mod = cm.__file__
    codigo = open(ruta_mod, encoding="utf-8").read()
    assert "import cv2" not in codigo
    assert "VideoCapture" not in codigo
    assert "import av" not in codigo


# ---------------------------------------------------------------------------
# 9) CLI de línea base y muestreo periódico
# ---------------------------------------------------------------------------


def test_baseline_periodico_y_cli(tmp_path, capsys):
    path = str(tmp_path / "status.json")
    _escribir(path, _status())
    proc = _proc_falso(tmp_path)
    informe = cb.ejecutar_captura(
        ruta=str(tmp_path), intervalo_s=10, iteraciones=2,
        status_files={"1": path}, permitir_php=False, proc_root=proc,
        dormir=lambda _s: None)
    assert informe["muestreo"]["iteraciones"] == 2
    assert len(informe["muestreo"]["historial"]) == 2

    salida_json = tmp_path / "base.json"
    salida_md = tmp_path / "base.md"
    rc = cb.main([
        "--ruta", str(tmp_path), "--status-file", f"1={path}",
        "--no-php", "--proc-root", proc,
        "--salida-json", str(salida_json),
        "--salida-md", str(salida_md),
        "--json",
    ])
    assert rc == 0
    data = json.loads(salida_json.read_text(encoding="utf-8"))
    assert "establecimientos" in data and "1" in data["establecimientos"]
    md = salida_md.read_text(encoding="utf-8")
    assert "Establecimiento 1" in md
    assert "| Cámara |" in md

    # El CLI de comparación acepta los dos informes.
    salida_json2 = tmp_path / "base2.json"
    assert cb.main([
        "--ruta", str(tmp_path), "--status-file", f"1={path}",
        "--no-php", "--proc-root", proc,
        "--salida-json", str(salida_json2),
    ]) == 0
    assert cc.main(["--antes", str(salida_json),
                    "--despues", str(salida_json2), "--json"]) == 0
    assert cc.main(["--antes", str(tmp_path / "no-existe.json"),
                    "--despues", str(salida_json2)]) == 1


def test_salida_legible_metricas_y_motivos(tmp_path):
    path = str(tmp_path / "status.json")
    _escribir(path, _status(discard_reasons={"low_det_score": 6},
                            defer_reasons={"accumulating": 3},
                            admission_reasons={"ok": 2}))
    inf = _recolector(tmp_path, path).recolectar(ahora=1797520000.0)
    est = inf["establecimientos"]["1"]
    assert est["motivos_rechazo"]["discard"] == {"low_det_score": 6}
    assert est["motivos_rechazo"]["defer"] == {"accumulating": 3}
    assert est["motivos_rechazo"]["admission"] == {"ok": 2}
    assert "rechazo/discard" in cm.formatear_resumen(inf)
    # consumo por etapa presente (aunque sea {} en antiguos).
    assert isinstance(est["consumo_etapas"], dict)
