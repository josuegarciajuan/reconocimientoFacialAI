"""Guarda de cobertura del reset: ninguna tabla/directorio de identidad reciente
puede quedar fuera de `deploy/reset_datos.sh`.

Este test es el que impide que un cambio futuro añada datos persistentes de
identidad y el reset deje basura de la campaña anterior.
"""
from __future__ import annotations

import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
RESET = os.path.join(ROOT, "deploy", "reset_datos.sh")


def _texto() -> str:
    with open(RESET, encoding="utf-8") as fh:
        return fh.read()


def test_tablas_f4_en_el_reset():
    txt = _texto()
    for tabla in ("avistamientos", "asignaciones_historial",
                  "restricciones_identidad"):
        assert tabla in txt, f"falta la tabla {tabla} en reset_datos.sh"


def test_directorios_de_identidad_en_el_reset():
    txt = _texto()
    for ruta in ("motor/identity_evidence", "motor/stream_clips",
                 "motor/stream_published", "motor/pending", "motor/campania"):
        assert ruta in txt, f"falta la ruta {ruta} en reset_datos.sh"


def test_config_sigue_preservada():
    txt = _texto()
    # La huella de configuración debe incluir cámaras/líneas/planos y no debe
    # haberse añadido ninguna tabla de identidad a TABLAS_CONFIG.
    assert "TABLAS_CONFIG=(camaras locales lineas lineas_plano" in txt
    assert "calibraciones)" in txt
    # Las tablas de datos NO pueden estar en la lista de configuración.
    for tabla in ("avistamientos", "personas", "fotos"):
        idx = txt.find("TABLAS_CONFIG=")
        fin = txt.find(")", idx)
        assert tabla not in txt[idx:fin], f"{tabla} no debe preservarse"
