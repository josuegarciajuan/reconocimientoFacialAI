"""Regresiones V4/S03 — banco de pasos, anotación y reproducción controlada.

Cubren:
- validación del manifiesto autorizado S03 (ids opacos, sin PII/rutas/URLs);
- paso sin disparo, negativo, grupo y una foto por persona;
- particiones diagnóstico/ajuste/validación sin fuga por vídeo/día/pista;
- solapamientos, duplicados, cámaras ausentes y etiquetas dudosas;
- cobertura facial con n e IC95 Wilson conocidos sobre fixtures;
- plantilla de anotación (etiquetas vacías, sin usar salida del detector);
- reproducción con reloj controlado, semilla, hashes y sin escritura;
- embudo con cámaras esperadas sin detecciones;
- aviso de comparación entre esquemas de métricas distintos.
"""
from __future__ import annotations

import csv
import json
import os

import pytest

from motor.audit import banco_anotacion as ba
from motor.audit import capture_benchmark as bench
from motor.audit import capture_compare as cc
from motor.audit import embudo_pases as ep
from motor.audit import replay_banco as rb


def _paso(**kw):
    p = {
        "id": "paso-0001",
        "video_id": "vid-0123456789abcdef",
        "camera_id": "14",
        "local_id": "1",
        "inicio": 1797520000.0,
        "fin": 1797520006.0,
        "personas": 1,
        "rostros_visibles": 1,
        "rostro_px": 48,
        "iluminacion": "media",
        "identificable": "si",
        "distancia": "cercana",
        "velocidad": "normal",
        "desenfoque": "ninguno",
        "visibilidad": "completa",
        "tamano_nativo": {"ancho": 1920, "alto": 1080},
        "referencia": {"bbox": [100, 100, 200, 220]},
        "grupo": False,
        "rostro_parcial": False,
        "sin_rostro": False,
        "movimiento_sin_persona": False,
        "origen_seleccion": "intervalo_continuo",
        "origen_etiqueta": "humano",
        "etiqueta_dudosa": False,
        "disparo_sistema": False,
        "pista_id": "pista-abc",
    }
    p.update(kw)
    return p


def _negativo(**kw):
    base = _paso(
        id="paso-neg-0001", personas=0, rostros_visibles=0, rostro_px=0,
        identificable="no", visibilidad="no_aplica", referencia=None,
        sin_rostro=True, origen_seleccion="negativo_continuo",
        grupo=False, etiqueta_dudosa=False)
    base.update(kw)
    return base


def _grupo(**kw):
    base = _paso(
        id="paso-grupo-0001", personas=2, rostros_visibles=2, grupo=True,
        anotaciones=[
            {"persona_paso_id": "grupo-p1", "visibilidad": "completa",
             "rostro_px": 50, "identificable": "si",
             "bbox": [100, 100, 200, 220], "foto_ref_id": "foto-p1"},
            {"persona_paso_id": "grupo-p2", "visibilidad": "parcial",
             "rostro_px": 34, "identificable": "si",
             "bbox": [300, 120, 380, 220], "foto_ref_id": "foto-p2"},
        ])
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# Validación S03
# ---------------------------------------------------------------------------


def test_paso_s03_valido_y_rechazos_de_anonimato_y_origen():
    assert bench.validar_paso_s03(_paso()) == []
    assert bench.validar_paso_s03(_negativo()) == []
    assert bench.validar_paso_s03(_grupo()) == []

    assert any("video_id" in e for e in bench.validar_paso_s03(_paso(video_id="")))
    assert any("opaco" in e for e in bench.validar_paso_s03(
        _paso(video_id="rtsp://cam/stream")))
    assert any("prohibido" in e for e in bench.validar_paso_s03(
        _paso(ruta="/root/reconocimientoFacial/video.mp4")))
    assert any("prohibido" in e for e in bench.validar_paso_s03(
        _paso(url="https://ejemplo/x")))
    assert any("origen_seleccion" in e for e in bench.validar_paso_s03(
        _paso(origen_seleccion="disparo")))
    assert any("origen_etiqueta" in e for e in bench.validar_paso_s03(
        _paso(origen_etiqueta="detector")))
    assert any("bbox fuera" in e for e in bench.validar_paso_s03(
        _paso(referencia={"bbox": [1900, 100, 2000, 200]})))
    assert any("desenfoque" in e for e in bench.validar_paso_s03(
        _paso(desenfoque="muy")))


def test_paso_sin_disparo_negativo_y_una_foto_por_persona():
    # Intervalo continuo sin disparo del sistema no es verdad ni error.
    p = _paso(disparo_sistema=False)
    assert p["disparo_sistema"] is False
    assert bench.validar_paso_s03(p) == []
    # Negativo: sin rostro, sin referencia.
    assert bench.validar_paso_s03(_negativo()) == []
    # Grupos: cada persona con su caja/foto.
    assert bench.validar_paso_s03(_grupo()) == []
    # Una misma foto no puede cubrir dos personas del grupo.
    g = _grupo()
    g["anotaciones"][1]["foto_ref_id"] = "foto-p1"
    errs = bench.validar_paso_s03(g)
    assert any("una foto no puede cubrir dos personas" in e for e in errs)
    # Grupo sin anotaciones suficientes.
    g2 = _grupo(anotaciones=[_grupo()["anotaciones"][0]])
    assert any("grupo=true" in e for e in bench.validar_paso_s03(g2))


# ---------------------------------------------------------------------------
# Particiones anti-fuga
# ---------------------------------------------------------------------------


def _cinco_pasos():
    return [
        _paso(id="s1", video_id="vid-a", inicio=1000.0, fin=1006.0),
        _paso(id="s2", video_id="vid-a", inicio=1006.0, fin=1012.0),
        _paso(id="s3", video_id="vid-b", camera_id="15",
              inicio=2000.0, fin=2006.0),
        _paso(id="s4", video_id="vid-c", camera_id="35", local_id="3",
              inicio=3000.0, fin=3006.0),
        _paso(id="s5", video_id="vid-d", camera_id="36", local_id="3",
              inicio=4000.0, fin=4006.0),
    ]


def test_particiones_mismo_video_dos_veces_y_determinismo():
    pasos = _cinco_pasos()
    a = bench.asignar_particiones(pasos, semilla=7)
    b = bench.asignar_particiones(list(reversed(pasos)), semilla=7)
    assert a["asignacion"] == b["asignacion"]
    # Las dos mitades del mismo vídeo caen en la misma partición.
    assert a["asignacion"]["s1"] == a["asignacion"]["s2"]
    split = bench.construir_split_v2(pasos, semilla=7)
    assert split["fuga"] == []
    assert split["resumen"]["total"] == 5


def test_partition_leakage_rechazada_en_validacion_s03():
    pasos = _cinco_pasos()
    # Forzar particiones explícitas distintas para dos pasos del mismo vídeo.
    pasos[0]["particion"] = "diagnostico"
    pasos[1]["particion"] = "validacion"
    rep = bench.validar_banco_s03(pasos, camaras_esperadas=["14"])
    assert rep["fuga"]
    assert any("fuga" in " ".join(e["errores"]) for e in rep["errores"])
    assert rep["requisitos"]["sin_fuga"] is False
    assert rep["requisitos"]["ok_estructural"] is False


def test_validacion_s03_solapamientos_duplicados_camaras_y_dudosas():
    p1 = _paso(id="d1", video_id="vid-x", inicio=1000.0, fin=1010.0,
               identificable="dudosa")
    p2 = _paso(id="d2", video_id="vid-y", inicio=1005.0, fin=1015.0)
    dup = _paso(id="d3", video_id="vid-x", inicio=1000.0, fin=1010.0)
    rep = bench.validar_banco_s03(
        [p1, p2, dup], camaras_esperadas=["1:14", "3:35"])
    assert rep["n_dudosas"] == 1
    assert any(s["a"] == "d1" and s["b"] == "d2"
               for s in rep["solapamientos"])
    assert rep["duplicados"] == []  # ids distintos; el intervalo duplicado se reporta
    assert any("intervalo duplicado" in " ".join(e["errores"])
               for e in rep["errores"])
    assert "3:35" in rep["camaras_ausentes"]
    assert rep["requisitos"]["camaras_esperadas"] is False
    # Cámara con solo negativos se identifica sin confundir con ausente.
    neg = _negativo(id="n1", camera_id="35", local_id="3")
    rep2 = bench.validar_banco_s03([neg], camaras_esperadas=["3:35"])
    assert rep2["camaras_solo_negativas"] == ["35"]
    assert rep2["camaras_ausentes"] == []
    assert rep2["pasos_negativos"] == 1


# ---------------------------------------------------------------------------
# Cobertura M3 con Wilson
# ---------------------------------------------------------------------------


def test_wilson_ci_valor_conocido():
    ci = bench.wilson_ci(50, 100)
    assert ci["p"] == 0.5
    assert abs(ci["lim_inf"] - 0.4038) < 0.001
    assert abs(ci["lim_sup"] - 0.5962) < 0.001
    assert bench.wilson_ci(0, 0) is None


def test_cobertura_facial_n_e_ic95_sobre_fixture():
    pasos = [
        _paso(id="c1", captura_valida=True),
        _paso(id="c2", captura_valida=True),
        _paso(id="c3", captura_valida=False),
        _paso(id="c4", captura_valida=None),  # visible, sin evaluar
        _paso(id="c5", visibilidad="nuca", rostro_px=0, referencia=None,
              captura_valida=False),  # no entra al denominador
        _negativo(id="c6"),
    ]
    cov = bench.cobertura_facial(pasos)
    g = cov["global"]
    assert g["k"] == 2
    assert g["n"] == 4
    assert g["tasa"] == 0.5
    assert g["sin_evaluar"] == 1
    assert g["ic95"] == bench.wilson_ci(2, 4)
    assert cov["por_camara"]["14"]["n"] == 4
    assert cov["personas_visibles_sin_disparo"] == 4
    # Un paso visible no evaluado nunca cuenta como acierto.
    solo_unknown = bench.cobertura_facial([_paso(captura_valida=None)])
    assert solo_unknown["global"]["k"] == 0
    assert solo_unknown["global"]["n"] == 1
    assert solo_unknown["global"]["tasa"] == 0.0


# ---------------------------------------------------------------------------
# Anotación (plantilla sin usar detecciones)
# ---------------------------------------------------------------------------


def test_plantilla_seleccion_independiente_del_disparo_y_sin_rutas():
    segs = [
        {"video_ref": "/datos/privados/cam14_20261218.mp4", "camera_id": "14",
         "local_id": "1", "inicio": 1797520000.0, "fin": 1797520030.0,
         "tamano_nativo": {"ancho": 1920, "alto": 1080},
         "disparo_sistema": False},
        {"video_ref": "/datos/privados/cam15_20261218.mp4", "camera_id": "15",
         "local_id": "1", "inicio": 1797520000.0, "fin": 1797520020.0,
         "tamano_nativo": {"ancho": 1280, "alto": 720},
         "disparo_sistema": True},
    ]
    sel = ba.seleccionar_intervalos(
        segs, duracion=10.0, semilla=3, camaras_esperadas="1:14,15;3:35")
    inv = sel["inventario"]
    assert inv["intervalos"] == 5  # 3 de cam14 + 2 de cam15
    assert set(inv["camaras_presentes"]) == {"1:14", "1:15"}
    assert inv["camaras_ausentes"] == ["3:35"]
    assert "1:14" in inv["camaras_con_segmento_sin_deteccion_sistema"]
    assert all(f["origen_seleccion"] == "intervalo_continuo"
               for f in sel["intervalos"])
    # No se filtra por disparo_sistema: quitar el campo no cambia intervalos.
    segs_sin = [{k: v for k, v in s.items() if k != "disparo_sistema"}
                for s in segs]
    sel2 = ba.seleccionar_intervalos(segs_sin, duracion=10.0, semilla=3)
    assert [f["id"] for f in sel["intervalos"]] == \
        [f["id"] for f in sel2["intervalos"]]
    # video_id es opaco: nunca contiene la ruta real.
    texto = json.dumps(sel)
    assert "/datos/privados" not in texto
    assert "cam14_20261218" not in texto
    # Plantilla: etiquetas humanas vacías (no inventa ni copia detecciones).
    filas = ba.plantilla_csv(sel["intervalos"])
    assert len(filas) == 5
    for col in ("personas", "rostros_visibles", "identificable",
                "iluminacion", "desenfoque", "visibilidad",
                "bbox_x1", "origen_etiqueta"):
        assert all(f[col] == "" for f in filas)


def test_csv_anotado_importa_valido_y_plantilla_vacia_falla(tmp_path):
    segs = [
        {"video_ref": "cam14-a", "camera_id": "14", "local_id": "1",
         "inicio": 1797520000.0, "fin": 1797520010.0,
         "tamano_nativo": {"ancho": 1920, "alto": 1080}},
    ]
    sel = ba.seleccionar_intervalos(segs, duracion=10.0, semilla=1)
    filas = ba.plantilla_csv(sel["intervalos"])
    csv_path = tmp_path / "plantilla.csv"
    ba.escribir_csv(filas, str(csv_path))

    # Plantilla sin rellenar: no se inventan etiquetas, importación inválida.
    leidas = ba._leer_csv(str(csv_path))
    pasos, errores = ba.csv_a_banco(leidas)
    assert pasos == [] and len(errores) == 1

    # Rellenar una fila humana (negativa para simplificar) y reimportar.
    for f in leidas:
        f.update({
            "personas": "0", "rostros_visibles": "0", "rostro_px": "0",
            "iluminacion": "media", "desenfoque": "ninguno",
            "identificable": "no", "visibilidad": "no_aplica", "grupo": "0",
            "origen_etiqueta": "humano", "revisado": "1",
        })
    pasos, errores = ba.csv_a_banco(leidas)
    assert errores == [] and len(pasos) == 1
    assert pasos[0]["origen_etiqueta"] == "humano"
    assert pasos[0]["rostros_visibles"] == 0
    assert bench.validar_paso_s03(pasos[0]) == []


def test_utilidad_rechaza_salida_dentro_del_repo(tmp_path):
    segs = [{"video_ref": "x", "camera_id": "14", "local_id": "1",
             "inicio": 1000.0, "fin": 1010.0,
             "tamano_nativo": {"ancho": 640, "alto": 480}}]
    seg_path = tmp_path / "seg.json"
    seg_path.write_text(json.dumps(segs), encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    rc = ba.main(["--ruta", str(repo), "--segmentos", str(seg_path),
                  "--out", str(repo / "banco")])
    assert rc == 2
    rc2 = ba.main(["--ruta", str(repo), "--segmentos", str(seg_path),
                   "--out", str(tmp_path / "fuera" / "banco")])
    assert rc2 == 0
    assert (tmp_path / "fuera" / "banco_plantilla.csv").is_file()
    assert (tmp_path / "fuera" / "banco_instrucciones.md").is_file()


# ---------------------------------------------------------------------------
# Reproducción controlada
# ---------------------------------------------------------------------------


def test_replay_controlado_determinista_sin_rutas_ni_escritura(tmp_path):
    banco = [
        _paso(id="r1", video_id="vid-a", particion="diagnostico",
              inicio=1000.0, fin=1004.0),
        _paso(id="r2", video_id="vid-a", particion="diagnostico",
              inicio=1004.0, fin=1008.0),
    ]
    vmap = {"vid-a": {"ruta": str(tmp_path / "privado.mp4"),
                      "inicio": 1000.0, "fps": 2.0}}

    def lector(path, indices, fps=None):
        return {i: {"idx": i} for i in indices}

    def analizar_a(frame, paso):
        return [] if paso["id"] == "r1" else [object(), object()]

    r1 = rb.reproducir(banco, vmap, lector=lector, analizar=analizar_a,
                       semilla=5, fps=2.0, max_frames=2,
                       versiones={"prueba": "v1"})
    r2 = rb.reproducir(banco, vmap, lector=lector, analizar=analizar_a,
                       semilla=5, fps=2.0, max_frames=2,
                       versiones={"prueba": "v1"})
    assert r1 == r2
    assert r1["reloj"]["controlado"]["usa_reloj_sistema"] is False
    assert r1["reloj"]["semilla"] == 5
    assert "banco_sha256" in r1["hashes"]
    texto = json.dumps(r1)
    assert "privado.mp4" not in texto  # nunca se exponen rutas
    assert [x["inferencia_real"] for x in r1["resultados"]] == [True, True]
    assert [x["deteccion_no_vacia"] for x in r1["resultados"]] == [False, True]
    assert r1["resumen"]["por_particion"]["diagnostico"]["ejecutados"] == 2
    # No se escribió nada en el repo protegido ni por defecto.
    assert not (tmp_path / "privado.mp4").exists()


def test_replay_salida_fuera_de_repo_y_comparacion_emparejada(tmp_path):
    banco = [_paso(id="r1", video_id="vid-a", particion="ajuste",
                   inicio=1000.0, fin=1004.0)]
    vmap = {"vid-a": {"ruta": "x", "inicio": 1000.0, "fps": 2.0}}

    def lector(path, indices, fps=None):
        return {i: i for i in indices}

    a = rb.reproducir(banco, vmap, lector=lector,
                      analizar=lambda f, p: [], semilla=1)
    b = rb.reproducir(banco, vmap, lector=lector,
                      analizar=lambda f, p: [1], semilla=1)
    comp = rb.comparar_observables(a, b)
    assert comp["compatible"] is True
    assert comp["resumen"]["deteccion_no_vacia"]["ganados"] == 1
    assert comp["resumen"]["deteccion_no_vacia"]["perdidos"] == 0
    # Semilla distinta -> no comparable.
    c = rb.reproducir(banco, vmap, lector=lector,
                      analizar=lambda f, p: [], semilla=2)
    assert rb.comparar_observables(a, c)["compatible"] is False

    # Salida dentro del repo protegido se rechaza; fuera se escribe.
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ValueError):
        rb.reproducir(banco, vmap, lector=lector,
                      analizar=lambda f, p: [], salida=str(repo / "x.json"),
                      ruta_protegida=str(repo))
    out = tmp_path / "informe" / "replay.json"
    rb.reproducir(banco, vmap, lector=lector, analizar=lambda f, p: [],
                  salida=str(out), ruta_protegida=str(repo))
    assert out.is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["version"] == rb.VERSION


# ---------------------------------------------------------------------------
# Embudo y comparación de esquemas
# ---------------------------------------------------------------------------


def test_embudo_incluye_camaras_esperadas_sin_detecciones(tmp_path):
    status = {"mode": "authority", "generation": "g1", "elapsed_s": 10,
              "cameras": [{"camera_id": "14", "frames": 10, "events": 0}],
              "events": {"total": 0}, "candidates": {},
              "inference": {"faces": 0, "identity": {}}}
    rep = ep.construir_embudo(
        status, [], [], "1",
        camaras_esperadas=["14", "99", "1:100"])
    cams = {c["camera_id"]: c for c in rep["camaras"]}
    assert set(cams) == {"14", "99", "100"}
    assert cams["99"]["sin_detecciones"] is True
    assert cams["99"]["eventos_movimiento"] == 0
    assert rep["cobertura_camaras"]["ausentes"] == ["99", "100"]
    assert "99" in rep["cobertura_camaras"]["sin_detecciones"]


def test_compare_advierte_esquemas_de_metricas_distintos():
    a = {"metrics_version": 1, "resumen": {"metricas": {
        "metrics_version": 1, "eventos_abiertos": 10}},
        "establecimientos": {}}
    b = {"resumen": {"metricas": {
        "metrics_version": 2, "eventos_abiertos": 12}},
        "establecimientos": {}}
    rep = cc.comparar(a, b)
    assert rep["compatible_esquema"] is False
    assert rep["metrics_version_antes"] == 1
    assert rep["metrics_version_despues"] == 2
    assert rep["advertencias"]
    assert "AVISO:" in cc.formatear_comparacion(rep)
