"""T27 — pruebas de métricas y gates de recovery_report (stdlib, sin datos reales)."""
from __future__ import annotations

import json

from motor.audit import recovery_report as rr


def _caso(**kw):
    persona = kw.pop("persona_id", "PSEUDO-A")
    base = {
        "step_id": kw.pop("step_id", "s1"),
        "pass_id": kw.pop("pass_id", "p1"),
        "persona_id": persona,
        "persona_asignada": kw.pop("persona_asignada", persona),
        "publicado": kw.pop("publicado", True),
        "consumido": kw.pop("consumido", True),
        "resuelto": kw.pop("resuelto", True),
        "grupo_id": kw.pop("grupo_id", "visita-1"),
    }
    base.update(kw)
    return base


def test_publicacion_sin_persona_no_es_identificacion():
    casos = [
        {
            "step_id": "s1",
            "pass_id": "p1",
            "persona_id": "PSEUDO-A",
            "identificable": True,
            "persona_asignada": None,
            "publicado": True,
            "persona_publicada": None,  # publicación sin_rostro / sin persona
            "consumido": True,
            "resuelto": False,
            "candidatos": [],
            "grupo_id": "v1",
        },
        {
            "step_id": "s2",
            "pass_id": "p2",
            "persona_id": "PSEUDO-B",
            "identificable": True,
            "persona_asignada": "PSEUDO-B",
            "publicado": True,
            "persona_publicada": "PSEUDO-B",
            "consumido": False,
            "resuelto": True,
            "candidatos": ["PSEUDO-B"],
            "grupo_id": "v2",
        },
    ]
    rep = rr.agregar_casos(casos)
    ident = rep["metricas"]["identificacion"]
    ctr = rep["metricas"]["publicacion_consumo_resolucion"]
    assert ident["correctas"] == 1
    assert ident["pendientes"] == 1
    assert ctr["publicaciones"] == 2
    assert ctr["publicaciones_con_persona"] == 1
    assert ctr["publicaciones_sin_persona"] == 1
    assert ctr["publicacion_sin_persona_cuenta_como_identificacion"] is False
    # Consumo y resolución son contadores separados de publicación/identidad.
    assert ctr["consumos"] == 1
    assert ctr["resoluciones"] == 1


def test_top1_y_top2_con_dos_candidatos_distintos():
    casos = [
        _caso(step_id="s1", persona_id="PSEUDO-A",
              candidatos=["PSEUDO-B", "PSEUDO-A"], grupo_id="v1"),
        _caso(step_id="s2", persona_id="PSEUDO-A",
              candidatos=["PSEUDO-A", "PSEUDO-C"], grupo_id="v2"),
    ]
    rep = rr.agregar_casos(casos)
    top = rep["metricas"]["top"]
    assert top["denominador"] == 1  # mismo pase-persona se agrupa
    assert top["top1_aciertos"] == 1
    assert top["top2_aciertos"] == 1
    # Caso donde solo top2 acierta y otro donde top1 acierta.
    casos2 = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              candidatos=["PSEUDO-B", "PSEUDO-A"]),
        _caso(step_id="s2", pass_id="p2", persona_id="PSEUDO-X",
              candidatos=["PSEUDO-Y", "PSEUDO-Z"], persona_asignada="PSEUDO-Y"),
        _caso(step_id="s3", pass_id="p3", persona_id="PSEUDO-Q",
              candidatos=["PSEUDO-Q"]),
    ]
    top2 = rr.agregar_casos(casos2)["metricas"]["top"]
    assert top2["denominador"] == 3
    assert top2["top1_aciertos"] == 1
    assert top2["top2_aciertos"] == 2


def test_imagen_repetida_no_cuenta_dos_veces():
    casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              imagen="orig-1", recuperado_por="multiframe", grupo_id="v1"),
        _caso(step_id="s2", pass_id="p1", persona_id="PSEUDO-A",
              imagen="orig-1", recuperado_por="multiframe", grupo_id="v1"),
    ]
    rep = rr.agregar_casos(casos)
    ident = rep["metricas"]["identificacion"]
    assert ident["correctas"] == 1
    assert ident["recuperados_multiframe"] == 1
    assert rep["denominadores"]["eventos_entrada"] == 2
    assert rep["denominadores"]["eventos_unicos"] == 1
    assert rep["denominadores"]["eventos_duplicados_imagen"] == 1

    # La misma imagen repetida en otro pase tampoco se cuenta como otra
    # persona recuperada.
    otro_pase = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              imagen="orig-2", recuperado_por="multiframe"),
        _caso(step_id="s2", pass_id="p2", persona_id="PSEUDO-A",
              imagen="orig-2", recuperado_por="multiframe"),
    ]
    ro = rr.agregar_casos(otro_pase)
    assert ro["metricas"]["identificacion"]["correctas"] == 1
    assert ro["metricas"]["identificacion"]["recuperados_multiframe"] == 1
    assert ro["denominadores"]["eventos_duplicados_imagen"] == 1

    # Misma imagen repetida con personas asignadas distintas queda como
    # conflicto y no infla dos identificaciones.
    conflictivos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-A", imagen="orig-9"),
        _caso(step_id="s2", pass_id="p1", persona_id="PSEUDO-B",
              persona_asignada="PSEUDO-B", imagen="orig-9"),
    ]
    rc = rr.agregar_casos(conflictivos)
    assert len(rc["conflictos_imagen_repetida"]) == 1
    assert rc["denominadores"]["eventos_unicos"] == 1


def test_determinismo_serializacion_y_orden():
    casos = [
        _caso(step_id="s2", pass_id="p2", persona_id="PSEUDO-B",
              grupo_id="v2", candidatos=["PSEUDO-B"]),
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              grupo_id="v1", candidatos=["PSEUDO-A"]),
        {"step_id": "s3", "pass_id": "p3", "persona_id": None,
         "identificable": False, "persona_asignada": None,
         "publicado": True, "persona_publicada": None, "grupo_id": "v3"},
    ]
    a = rr.build_report(casos, variante="A2",
                        min_casos_independientes=1)
    b = rr.build_report(list(reversed(casos)), variante="A2",
                        min_casos_independientes=1)
    assert rr.to_json(a) == rr.to_json(b)
    assert json.loads(rr.to_json(a))["schema"] == rr.SCHEMA
    # Serializar dos veces es idéntico y sin NaN.
    assert rr.to_json(a, indent=None) == rr.to_json(
        json.loads(rr.to_json(a)), indent=None)


def test_regresion_bloquea_y_explicacion_revisada_la_resuelve():
    base_casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-A", grupo_id="v1"),
    ]
    base = rr.build_report(base_casos, variante="A0",
                           min_casos_independientes=1)
    # Variante pierde un acierto verificado del baseline -> queda pendiente.
    var_casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada=None, resuelto=False,
              publicado=True, persona_publicada=None, grupo_id="v1"),
    ]
    var = rr.build_report(var_casos, variante="A1", baseline=base,
                          min_casos_independientes=1)
    assert var["aprobado"] is False
    assert var["status"] == rr.STATUS_BLOCKED_REGRESSION
    assert var["gates"]["regresion"]["status"] == "blocked"
    assert var["gates"]["regresion"]["sin_resolver"] == 1
    assert len(var["regresiones"]) == 1

    # Explicada y revisada humanamente deja de bloquear.
    explicado = [dict(var_casos[0], explicacion="cambio de regla revisado",
                      revisado=True)]
    ok = rr.build_report(explicado, variante="A1", baseline=base,
                         min_casos_independientes=1)
    assert ok["gates"]["regresion"]["status"] == "passed"
    assert ok["gates"]["regresion"]["sin_resolver"] == 0

    # También puede aportarse la explicación por mapa auditable.
    ok2 = rr.build_report(
        var_casos, variante="A1", baseline=base,
        min_casos_independientes=1,
        explicaciones={"pase:p1:persona:PSEUDO-A": {
            "explicacion": "revisado con etiqueta", "revisado": True}})
    assert ok2["gates"]["regresion"]["status"] == "passed"


def test_nuevas_mezclas_o_incorrectas_fallan_seguridad():
    base_casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-A", grupo_id="v1"),
    ]
    base = rr.build_report(base_casos, variante="A0",
                           min_casos_independientes=1)
    variantes = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-B", grupo_id="v1"),
        _caso(step_id="s2", pass_id="p2", persona_id="PSEUDO-C",
              persona_asignada="PSEUDO-C", mezcla=True, grupo_id="v2"),
    ]
    var = rr.build_report(variantes, variante="A3", baseline=base,
                          min_casos_independientes=1)
    assert var["status"] == rr.STATUS_FAILED_SECURITY
    assert var["aprobado"] is False
    gate = var["gates"]["seguridad"]
    assert gate["status"] == "failed"
    assert gate["nuevas_mezclas"] == 1
    assert gate["nuevas_incorrectas"] == 1

    # Una incorrecta ya presente en baseline no se reporta como nueva si el
    # caso clave coincide.
    base_con_error = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-B", grupo_id="v1"),
    ]
    base_e = rr.build_report(base_con_error, variante="A0",
                             min_casos_independientes=1)
    var_misma = rr.build_report(base_con_error, variante="A1",
                                baseline=base_e, min_casos_independientes=1)
    assert var_misma["gates"]["seguridad"]["nuevas_incorrectas"] == 0


def test_muestra_insuficiente_es_validation_blocked():
    casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              grupo_id="v1"),
    ]
    rep = rr.build_report(casos, min_casos_independientes=5)
    assert rep["status"] == rr.STATUS_VALIDATION_BLOCKED
    assert rep["aprobado"] is False
    assert rep["gates"]["muestra"]["status"] == "blocked"
    # No se confunde con passed por tener cero errores.
    assert rep["metricas"]["identificacion"]["errores_seguridad"] == 0
    assert rr.STATUS_VALIDATION_BLOCKED != rr.STATUS_PASSED


def test_unavailable_no_es_passed():
    casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              disponible=False, grupo_id="v1"),
    ]
    rep = rr.build_report(casos, min_casos_independientes=1)
    assert rep["status"] == rr.STATUS_UNAVAILABLE
    assert rep["aprobado"] is False
    assert rep["datos_ausentes"]["casos_no_disponibles"] == 1
    assert rep["gates"]["datos"]["status"] == "unavailable"


def test_intervalos_denominadores_y_cero_errores_no_es_riesgo_cero():
    casos = [
        _caso(step_id=f"s{i}", pass_id=f"p{i}", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-A", grupo_id=f"v{i}",
              candidatos=["PSEUDO-A"])
        for i in range(1, 6)
    ] + [
        {"step_id": "n1", "pass_id": "p9", "persona_id": None,
         "identificable": False, "persona_asignada": None,
         "negativo_sin_rostro": True, "publicado": True,
         "persona_publicada": None, "grupo_id": "v9"},
    ]
    rep = rr.build_report(casos, min_casos_independientes=5)
    den = rep["denominadores"]
    assert den["casos_identificables_no_dudosos"] == 5
    assert den["negativos"] == 1
    assert den["grupos_independientes"] == 6
    assert den["personas_independientes"] == 1
    assert den["pases_independientes"] == 6
    assert rep["metricas"]["identificacion"][
        "negativos_sin_rostro_no_identificados"] == 1

    ci_correct = rep["intervalos"]["identificacion_correcta_grupos"]
    assert ci_correct["denominador"] == 5
    assert ci_correct["limite_inferior"] is not None
    assert ci_correct["limite_superior"] is not None
    assert 0.0 <= ci_correct["limite_inferior"] <= 1.0

    ci_err = rep["intervalos"]["errores_seguridad_grupos"]
    assert ci_err["aciertos"] == 0
    assert ci_err["limite_superior"] > 0.0
    assert "no_implica_riesgo_cero" in (ci_err["nota"] or "")
    assert rep["status"] == rr.STATUS_PASSED


def test_por_camara_local_y_dudosas():
    casos = [
        _caso(step_id="s1", pass_id="p1", persona_id="PSEUDO-A",
              persona_asignada="PSEUDO-B", camara_id="cam-1",
              local_id="1", grupo_id="v1"),
        _caso(step_id="s2", pass_id="p2", persona_id="PSEUDO-C",
              dudosa=True, camara_id="cam-2", local_id="2",
              grupo_id="v2"),
    ]
    rep = rr.agregar_casos(casos)
    assert rep["metricas"]["identificacion"]["incorrectas"] == 1
    assert rep["metricas"]["identificacion"]["dudosas_excluidas"] == 1
    assert "cam-1" in rep["por_camara"]
    assert "2" in rep["por_local"]
    assert len(rep["por_pase_persona"]) >= 1
