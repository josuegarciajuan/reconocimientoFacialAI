"""Regresiones de las infiltraciones de fotos (2026-12-04).

Causa medida en producción: al añadir una foto a una persona existente,
`clasificadorV2.php` buscaba la estancia SOLO por cámara y ventana temporal,
sin `persona_id`. Con dos personas delante de la misma cámara, la foto de una
se colgaba de la estancia de la otra (y el borrado de duplicados podía
eliminar la correcta). Re-embediendo 204 crops publicados: 9,3 % de fotos
infiltradas; 22,7 % cuando la escena tenía otra cara.
"""
from __future__ import annotations

import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]


def test_estancia_filtra_por_persona():
    php = (RAIZ / "clasificadorV2.php").read_text(encoding="utf-8")
    # Localiza el SELECT de estancias dentro de procesa_foto()
    m = re.search(r"SELECT id, fecha_fin FROM estancias(.*?)\"", php, re.S)
    assert m, "no se encontró el SELECT de estancias en clasificadorV2.php"
    sql = " ".join(m.group(1).split())
    assert "persona_id" in sql, (
        "el SELECT de estancias debe filtrar por persona_id: sin él dos "
        "personas en la misma cámara mezclan sus fotos")
    assert "camara_id" in sql


def test_estancia_pasa_persona_id_como_parametro():
    php = (RAIZ / "clasificadorV2.php").read_text(encoding="utf-8")
    m = re.search(r"SELECT id, fecha_fin FROM estancias.*?\n\s*\)", php, re.S)
    assert m, "no se encontró la llamada a DB::selectOne de estancias"
    bloque = m.group(0)
    assert "$persona_id" in bloque, (
        "el binding del SELECT debe incluir $persona_id")
