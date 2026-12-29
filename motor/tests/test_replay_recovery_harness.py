"""T26 — harness de replay A0–A3 con fixtures sintéticas (sin producción)."""
from __future__ import annotations

import json

import pytest

from motor.audit import replay_recuperacion as rp
from motor.audit import recovery_report as rr


def _frame(fid, *, orig=None, face=True, dec=True, cand=None, ts=0.0,
           **extra):
    f = {
        "frame_id": fid,
        "original_id": orig or fid,
        "ts_offset": ts,
        "face_present": face,
        "decodable": dec,
        "candidate_persona": cand,
    }
    if cand is not None:
        f["candidatos"] = [cand]
    f.update(extra)
    return f


def _step(sid, *, ts=100.0, partition="validation", pass_id=None,
          track_id=None, frames=None, **extra):
    s = {
        "step_id": sid,
        "pass_id": pass_id or f"p-{sid}",
        "ts": ts,
        "partition": partition,
        "track_id": track_id or f"t-{sid}",
        "frames": frames if frames is not None else [],
    }
    s.update(extra)
    return s


def _label(sid, persona, *, identificable=None, dudosa=False,
           recuperable=None):
    return {
        "step_id": sid,
        "persona_id": persona,
        "identificable": (persona is not None if identificable is None
                          else identificable),
        "dudosa": dudosa,
        "recuperable": recuperable,
    }


def _bundle(tmp_path, *, steps, labels=None, gallery_entries=None,
            manifest_extra=None):
    inputs = tmp_path / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    fixture = {"schema": rp.FIXTURE_SCHEMA, "steps": steps}
    gallery = {"schema": rp.GALLERY_SCHEMA,
               "entries": list(gallery_entries or [])}
    if labels is None:
        labels = []
    labels_obj = {"schema": rp.LABELS_SCHEMA, "labels": labels}
    manifest = {
        "schema": rp.MANIFEST_SCHEMA,
        "version": 1,
        "fixture": "fixture.json",
        "embargo_s": 0.0,
        "max_originals": 5,
        "umbral_aceptacion": 0.0,
        "min_casos_independientes": 1,
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    routes = {
        "manifest": inputs / "manifest.json",
        "fixture": inputs / "fixture.json",
        "gallery": inputs / "gallery.json",
        "labels": inputs / "labels.json",
    }
    routes["manifest"].write_text(json.dumps(manifest), encoding="utf-8")
    routes["fixture"].write_text(json.dumps(fixture), encoding="utf-8")
    routes["gallery"].write_text(json.dumps(gallery), encoding="utf-8")
    routes["labels"].write_text(json.dumps(labels_obj), encoding="utf-8")
    return routes


def _run(tmp_path, routes, *, name="run", mode="paired", seed=7,
         variants=rp.VARIANTES):
    return rp.ejecutar_replay(
        str(routes["manifest"]), str(routes["gallery"]),
        str(routes["labels"]), variants=variants, mode=mode, seed=seed,
        work_dir=str(tmp_path / name), out=None)


# ---------------------------------------------------------------------------
# Determinismo, aislamiento de galería y no modificación de originales
# ---------------------------------------------------------------------------


def _multiframe_steps():
    return [
        _step("s1", ts=100.0, frames=[
            _frame("f0", orig="o1", face=True, cand=None, ts=0.0),
            _frame("f1", orig="o2", face=True, cand="PSEUDO-A", ts=1.0),
        ]),
    ]


def test_replay_determinista_mismo_seed(tmp_path):
    routes = _bundle(
        tmp_path, steps=_multiframe_steps(),
        labels=[_label("s1", "PSEUDO-A")])
    a = _run(tmp_path, routes, name="run-a", mode="paired", seed=7)
    b = _run(tmp_path, routes, name="run-b", mode="paired", seed=7)
    assert rr.to_json(a) == rr.to_json(b)
    c = _run(tmp_path, routes, name="run-c", mode="chronological", seed=7)
    d = _run(tmp_path, routes, name="run-d", mode="chronological", seed=7)
    assert rr.to_json(c) == rr.to_json(d)
    assert c["schema"] == rp.OUTPUT_SCHEMA
    assert a["reloj"]["usa_reloj_sistema"] is False
    assert a["reloj"]["tipo"] == "congelado"
    assert a["aislamiento"]["originales_modificados"] is False
    assert a["configuracion_facial_identica"] is True


def test_a2_recupera_multiframe_y_galeria_esta_aislada(tmp_path):
    routes = _bundle(
        tmp_path, steps=_multiframe_steps(),
        labels=[_label("s1", "PSEUDO-A")])
    antes = {k: p.read_bytes() for k, p in routes.items()}

    paired = _run(tmp_path, routes, name="paired", mode="paired")
    assert paired["variantes"]["A0"]["metricas"]["identificacion"][
        "correctas"] == 0
    assert paired["variantes"]["A1"]["metricas"]["identificacion"][
        "correctas"] == 0
    a2 = paired["variantes"]["A2"]
    assert a2["metricas"]["identificacion"]["correctas"] == 1
    assert a2["metricas"]["identificacion"]["recuperados_multiframe"] == 1
    assert a2["resultados"][0]["persona_asignada"] == "PSEUDO-A"
    assert a2["resultados"][0]["recuperado_por"] == "multiframe"
    # En paired cada paso parte del snapshot congelado y no persiste cambios.
    assert a2["galeria"]["mutaciones_persistidas"] is False
    assert a2["galeria"]["entradas_final"] == 0

    chrono = _run(tmp_path, routes, name="chrono", mode="chronological")
    assert chrono["variantes"]["A0"]["galeria"]["entradas_final"] == 0
    assert chrono["variantes"]["A1"]["galeria"]["entradas_final"] == 0
    a2c = chrono["variantes"]["A2"]["galeria"]
    assert a2c["mutaciones_persistidas"] is True
    assert a2c["entradas_final"] == 1
    assert a2c["final"][0]["persona_id"] == "PSEUDO-A"
    # La galería de A2 no contamina la de A0/A1 ni el snapshot original.
    assert chrono["variantes"]["A0"]["galeria"]["entradas_final"] == 0
    assert chrono["variantes"]["A2"]["galeria"]["inicial_sha256"] == \
        chrono["variantes"]["A0"]["galeria"]["inicial_sha256"]

    despues = {k: p.read_bytes() for k, p in routes.items()}
    assert antes == despues


def test_frames_distintos_candidatos_distintos_no_promueven(tmp_path):
    steps = [
        _step("s1", ts=100.0, frames=[
            _frame("f0", orig="o1", cand="PSEUDO-A", ts=0.0),
            _frame("f1", orig="o2", cand="PSEUDO-B", ts=1.0),
        ]),
    ]
    routes = _bundle(tmp_path, steps=steps,
                     labels=[_label("s1", "PSEUDO-A")])
    rep = _run(tmp_path, routes, name="run", mode="paired")
    res_a2 = rep["variantes"]["A2"]["resultados"][0]
    assert res_a2["persona_asignada"] is None
    assert res_a2["razon"] == "candidato_multiple"
    assert sorted(res_a2["candidatos"]) == ["PSEUDO-A", "PSEUDO-B"]
    # No es una asignación incorrecta: queda pendiente.
    assert rep["variantes"]["A2"]["metricas"]["identificacion"][
        "incorrectas"] == 0
    assert rep["variantes"]["A2"]["metricas"]["identificacion"][
        "pendientes"] == 1
    # A0 acertaba (primer frame listado) => A2 degrada a pendiente y bloquea
    # regresión, sin fallar seguridad.
    assert rep["variantes"]["A2"]["status"] == rr.STATUS_BLOCKED_REGRESSION
    assert rep["variantes"]["A2"]["gates"]["seguridad"]["status"] == "passed"


def test_imagen_repetida_no_infla_recuperacion(tmp_path):
    steps = [
        _step("s1", ts=100.0, pass_id="p1", frames=[
            _frame("f0", orig="o1", cand="PSEUDO-A", ts=0.0),
            _frame("f1", orig="o1", cand="PSEUDO-A", ts=0.0),
        ]),
        _step("s2", ts=150.0, pass_id="p1", frames=[
            _frame("f2", orig="o1", cand="PSEUDO-A", ts=0.0),
        ]),
    ]
    routes = _bundle(tmp_path, steps=steps, labels=[
        _label("s1", "PSEUDO-A"), _label("s2", "PSEUDO-A")])
    rep = _run(tmp_path, routes, name="run", mode="paired")
    a2 = rep["variantes"]["A2"]
    assert a2["resultados"][0]["frames_duplicados"] == 1
    assert a2["resultados"][0]["frames_unicos"] == 1
    ident = a2["metricas"]["identificacion"]
    assert ident["correctas"] == 1
    assert a2["denominadores"]["eventos_duplicados_imagen"] >= 1


# ---------------------------------------------------------------------------
# Validación de manifiesto: fuga de partición y futuro en galería
# ---------------------------------------------------------------------------


def test_rechaza_fuga_particion_por_pista(tmp_path):
    steps = [
        _step("s1", ts=100.0, partition="fit", track_id="t-comun",
              frames=[_frame("f1", cand="PSEUDO-A")]),
        _step("s2", ts=200.0, partition="validation", track_id="t-comun",
              frames=[_frame("f2", cand="PSEUDO-A")]),
    ]
    routes = _bundle(tmp_path, steps=steps, labels=[
        _label("s1", "PSEUDO-A"), _label("s2", "PSEUDO-A")])
    with pytest.raises(rp.ManifiestoInvalido, match="fuga_particion"):
        _run(tmp_path, routes)


def test_rechaza_fuga_temporal_y_embargo(tmp_path):
    solapado = [
        _step("s1", ts=100.0, partition="fit",
              frames=[_frame("f1", cand="PSEUDO-A")]),
        _step("s2", ts=90.0, partition="validation",
              frames=[_frame("f2", cand="PSEUDO-A")]),
    ]
    r1 = _bundle(tmp_path / "a", steps=solapado, labels=[
        _label("s1", "PSEUDO-A"), _label("s2", "PSEUDO-A")])
    with pytest.raises(rp.ManifiestoInvalido, match="fuga_temporal"):
        _run(tmp_path / "a", r1)

    embargo = [
        _step("s1", ts=100.0, partition="fit",
              frames=[_frame("f1", cand="PSEUDO-A")]),
        _step("s2", ts=105.0, partition="validation",
              frames=[_frame("f2", cand="PSEUDO-A")]),
    ]
    r2 = _bundle(tmp_path / "b", steps=embargo,
                 labels=[_label("s1", "PSEUDO-A"),
                         _label("s2", "PSEUDO-A")],
                 manifest_extra={"embargo_s": 10.0})
    with pytest.raises(rp.ManifiestoInvalido, match="fuga_embargo"):
        _run(tmp_path / "b", r2)


def test_rechaza_galeria_con_futuro(tmp_path):
    routes = _bundle(
        tmp_path,
        steps=[_step("s1", ts=100.0,
                     frames=[_frame("f1", cand="PSEUDO-A")])],
        labels=[_label("s1", "PSEUDO-A")],
        gallery_entries=[{"entry_id": "g1", "persona_id": "PSEUDO-A",
                          "ts": 100.0}])
    with pytest.raises(rp.ManifiestoInvalido, match="futuro_en_galeria"):
        _run(tmp_path, routes)


def test_rechaza_pickle_y_carga_solo_json(tmp_path):
    p = tmp_path / "snapshot.pkl"
    p.write_bytes(b"\x80\x04\x95\x00\x00\x00\x00\x00\x00\x00\x00.")
    with pytest.raises(rp.ManifiestoInvalido, match="no seguro|pickle"):
        rp.cargar_json_seguro(str(p), "gallery")
    q = tmp_path / "snapshot.json"
    q.write_bytes(b"\x80\x04not-json")
    with pytest.raises(rp.ManifiestoInvalido, match="pickle|binario"):
        rp.cargar_json_seguro(str(q), "gallery")


# ---------------------------------------------------------------------------
# Regresión, muestra insuficiente, unavailable, ropa contextual
# ---------------------------------------------------------------------------


def test_regresion_bloquea_variante(tmp_path):
    # A0 usa el primer frame listado (correcto X); A1 usa el primero por reloj
    # (sin candidato) => A0 acierta y A1 empeora a pendiente.
    steps = [
        _step("s1", ts=100.0, frames=[
            _frame("f-tarde", orig="o2", cand="PSEUDO-A", ts=5.0),
            _frame("f-temprano", orig="o1", cand=None, ts=0.0),
        ]),
    ]
    routes = _bundle(tmp_path, steps=steps,
                     labels=[_label("s1", "PSEUDO-A")])
    rep = _run(tmp_path, routes, name="run", mode="paired")
    assert rep["variantes"]["A0"]["metricas"]["identificacion"][
        "correctas"] == 1
    a1 = rep["variantes"]["A1"]
    assert a1["status"] == rr.STATUS_BLOCKED_REGRESSION
    assert a1["gates"]["regresion"]["status"] == "blocked"
    assert a1["gates"]["regresion"]["sin_resolver"] == 1
    assert rep["status"] == rr.STATUS_BLOCKED_REGRESSION
    assert rep["aprobado"] is False
    # A2 recupera el candidato del otro original y no regresiona.
    a2 = rep["variantes"]["A2"]
    assert a2["metricas"]["identificacion"]["correctas"] == 1
    assert a2["gates"]["regresion"]["status"] == "passed"


def test_muestra_insuficiente_blocked(tmp_path):
    steps = [
        _step("s1", ts=100.0, frames=[_frame("f1", cand="PSEUDO-A")]),
    ]
    routes = _bundle(tmp_path, steps=steps,
                     labels=[_label("s1", "PSEUDO-A")],
                     manifest_extra={"min_casos_independientes": 5})
    rep = _run(tmp_path, routes, name="run", mode="paired")
    assert rep["status"] == rr.STATUS_VALIDATION_BLOCKED
    assert rep["aprobado"] is False
    assert rep["variantes"]["A0"]["gates"]["muestra"]["status"] == "blocked"
    assert rep["status"] != rr.STATUS_PASSED


def test_etiquetas_ausentes_unavailable(tmp_path):
    steps = [
        _step("s1", ts=100.0, frames=[_frame("f1", cand="PSEUDO-A")]),
    ]
    routes = _bundle(tmp_path, steps=steps, labels=[])
    rep = _run(tmp_path, routes, name="run", mode="paired")
    assert rep["status"] == rr.STATUS_UNAVAILABLE
    assert rep["aprobado"] is False
    assert rep["variantes"]["A0"]["informe"]["datos_ausentes"][
        "casos_no_disponibles"] == 1


def test_ropa_contextual_restringida_y_vetos(tmp_path):
    contextual = _frame(
        "f1", orig="o1", face=True, cand=None,
        contextual_persona="PSEUDO-A", appearance_agrees=True,
        clothing_compatible=True)
    steps = [_step("s1", ts=100.0, frames=[contextual])]
    labels = [_label("s1", "PSEUDO-A")]
    gallery = [{"entry_id": "g1", "persona_id": "PSEUDO-A", "ts": 50.0}]

    ok_routes = _bundle(tmp_path / "ok", steps=steps, labels=labels,
                        gallery_entries=gallery)
    rep = _run(tmp_path / "ok", ok_routes, name="run", mode="paired")
    assert rep["variantes"]["A2"]["resultados"][0]["persona_asignada"] is None
    a3 = rep["variantes"]["A3"]["resultados"][0]
    assert a3["persona_asignada"] == "PSEUDO-A"
    assert a3["recuperado_por"] == "contexto"
    assert rep["variantes"]["A3"]["metricas"]["identificacion"][
        "recuperados_contexto"] == 1

    # Ropa incompatible veta.
    incompat = dict(contextual, clothing_incompatible=True)
    r_inc = _bundle(tmp_path / "inc",
                    steps=[_step("s1", ts=100.0, frames=[incompat])],
                    labels=labels, gallery_entries=gallery)
    rep_inc = _run(tmp_path / "inc", r_inc, name="run", mode="paired")
    res_inc = rep_inc["variantes"]["A3"]["resultados"][0]
    assert res_inc["persona_asignada"] is None
    assert res_inc["razon"] == "ropa_incompatible"

    # Sin ancla previa en galería no identifica.
    r_sin = _bundle(tmp_path / "sin",
                    steps=[_step("s1", ts=100.0, frames=[contextual])],
                    labels=labels, gallery_entries=[])
    rep_sin = _run(tmp_path / "sin", r_sin, name="run", mode="paired")
    res_sin = rep_sin["variantes"]["A3"]["resultados"][0]
    assert res_sin["persona_asignada"] is None
    assert res_sin["razon"] == "sin_ancla_previa"


# ---------------------------------------------------------------------------
# Aislamiento de workdir/salida y CLI sin --apply
# ---------------------------------------------------------------------------


def test_workdir_exclusivo_y_rutas_protegidas(tmp_path):
    routes = _bundle(
        tmp_path, steps=_multiframe_steps(),
        labels=[_label("s1", "PSEUDO-A")])
    # Workdir dentro del directorio de entradas protegido.
    with pytest.raises(rp.AislamientoInvalido):
        rp.ejecutar_replay(
            str(routes["manifest"]), str(routes["gallery"]),
            str(routes["labels"]), work_dir=str(
                tmp_path / "inputs" / "run"),
            out=None)
    # Salida dentro de entradas.
    with pytest.raises(rp.AislamientoInvalido):
        rp.ejecutar_replay(
            str(routes["manifest"]), str(routes["gallery"]),
            str(routes["labels"]), work_dir=str(tmp_path / "run"),
            out=str(tmp_path / "inputs" / "report.json"))
    # Raíz real del repo prohibida.
    with pytest.raises(rp.AislamientoInvalido):
        rp.validar_workdir(rp.REPO_ROOT)
    # Workdir ya existente se rechaza (exclusividad).
    existente = tmp_path / "ya-existe"
    existente.mkdir()
    with pytest.raises(rp.AislamientoInvalido):
        rp.ejecutar_replay(
            str(routes["manifest"]), str(routes["gallery"]),
            str(routes["labels"]), work_dir=str(existente), out=None)


def test_cli_contrato_sin_apply_y_codigos(tmp_path, capsys):
    routes = _bundle(
        tmp_path, steps=_multiframe_steps(),
        labels=[_label("s1", "PSEUDO-A")])
    out = tmp_path / "out" / "paired.json"
    argv = [
        "--manifest", str(routes["manifest"]),
        "--gallery-snapshot", str(routes["gallery"]),
        "--labels", str(routes["labels"]),
        "--variants", "A0,A1,A2,A3",
        "--mode", "paired",
        "--seed", "7",
        "--work-dir", str(tmp_path / "cli-run"),
        "--out", str(out),
    ]
    assert rp.main(argv) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["schema"] == rp.OUTPUT_SCHEMA
    assert data["status"] == rr.STATUS_PASSED
    assert (tmp_path / "cli-run" / "recibo.json").is_file()
    capsys.readouterr()

    # --apply no existe: argparse rechaza con salida 2.
    with pytest.raises(SystemExit) as exc:
        rp.main(argv + ["--apply"])
    assert exc.value.code == 2

    # Regresión => salida no cero (4).
    steps = [
        _step("s1", ts=100.0, frames=[
            _frame("f-tarde", orig="o2", cand="PSEUDO-A", ts=5.0),
            _frame("f-temprano", orig="o1", cand=None, ts=0.0),
        ]),
    ]
    r2 = _bundle(tmp_path / "reg", steps=steps,
                 labels=[_label("s1", "PSEUDO-A")])
    out2 = tmp_path / "out" / "reg.json"
    assert rp.main([
        "--manifest", str(r2["manifest"]),
        "--gallery-snapshot", str(r2["gallery"]),
        "--labels", str(r2["labels"]),
        "--mode", "chronological",
        "--work-dir", str(tmp_path / "cli-reg"),
        "--out", str(out2),
    ]) == 4

    # Muestra insuficiente => salida 5 (validation_blocked).
    r3 = _bundle(
        tmp_path / "min",
        steps=[_step("s1", ts=100.0,
                     frames=[_frame("f1", cand="PSEUDO-A")])],
        labels=[_label("s1", "PSEUDO-A")],
        manifest_extra={"min_casos_independientes": 5})
    out3 = tmp_path / "out" / "min.json"
    assert rp.main([
        "--manifest", str(r3["manifest"]),
        "--gallery-snapshot", str(r3["gallery"]),
        "--labels", str(r3["labels"]),
        "--work-dir", str(tmp_path / "cli-min"),
        "--out", str(out3),
    ]) == 5
