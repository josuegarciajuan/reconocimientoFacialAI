"""Tests de las operaciones de identidad en BD — motor/tests/test_identity_db.py.

Sin MySQL: un runner falso aplica el mismo escapado que `mysql_runner` y registra
el SQL final. Se comprueban las invariantes de F4: nada se borra (la persona
absorbida queda `fusionada`), historial por avistamiento, restricción dura al
separar y reversión al deshacer.
"""
from __future__ import annotations

import json

import pytest

from motor.core.identity_db import (
    IdentityDB,
    IdentityDBError,
    _q,
    _sql_literal,
)


class FakeRunner:
    """Emula `mysql_runner`: aplica `_sql_literal` y devuelve filas fingidas."""

    def __init__(self, personas=None, avistamientos=None, estancias=0):
        self.calls: list[tuple[str, list]] = []
        self.personas = dict(personas or {1: "confirmada", 2: "tentativa"})
        self.avistamientos = dict(avistamientos or {1: [10, 11], 2: [12]})
        self.estancias = estancias
        self._last_id = 100

    def __call__(self, sql, params=None):
        params = list(params or [])
        self.calls.append((_sql_literal(sql, params), params))
        up = sql.strip().upper()
        if up.startswith("SELECT ID FROM PERSONAS WHERE ID"):
            return [[str(params[0])]] if int(params[0]) in self.personas else []
        if up.startswith("SELECT ESTADO FROM PERSONAS"):
            return [[self.personas[int(params[0])]]] if int(params[0]) in self.personas else []
        if up.startswith("SELECT ID FROM AVISTAMIENTOS"):
            return [[str(a)] for a in self.avistamientos.get(int(params[0]), [])]
        if up.startswith("SELECT COUNT(*) FROM ESTANCIAS"):
            return [[str(self.estancias)]]
        if up.startswith("INSERT INTO PERSONAS"):
            self._last_id += 1
            self.personas[self._last_id] = "confirmada"
            return []
        if up.startswith("SELECT LAST_INSERT_ID()"):
            return [[str(self._last_id)]]
        return []

    def statements(self) -> list[str]:
        return [s for s, _ in self.calls]


def test_q_escapa_comillas_y_nulos():
    assert _q(None) == "NULL"
    assert _q(3) == "3"
    assert _q("AbC1") == "'AbC1'"
    assert _q("O'Hara") == "'O\\'Hara'"


def test_sql_literal_respeta_orden_y_falla_si_faltan_parametros():
    assert _sql_literal("a=? AND b=?", [1, "x"]) == "a=1 AND b='x'"
    with pytest.raises(IdentityDBError):
        _sql_literal("a=? AND b=?", [1])


def test_fusionar_no_borra_y_deja_historial_por_avistamiento():
    r = FakeRunner(estancias=3)
    db = IdentityDB(r, clock=lambda: 1.0)
    res = db.fusionar(2, 1, score=0.5)
    assert res["avistamientos"] == 1 and res["estancias"] == 3
    st = r.statements()
    assert any("UPDATE avistamientos SET persona_id = 1" in s for s in st)
    assert any("estado = 'fusionada'" in s for s in st)
    assert not any(s.strip().upper().startswith("DELETE FROM PERSONAS") for s in st)
    hist = [c for c in r.calls if c[0].startswith("INSERT INTO asignaciones_historial")]
    assert len(hist) == 1
    assert json.loads(hist[0][1][-1])["op"] == "fusionar"
    # restricciones trasladadas y autorestricciones limpias
    assert any("SET a_id = 1" in s for s in st)


def test_fusionar_consigo_misma_falla():
    db = IdentityDB(FakeRunner(), clock=lambda: 1.0)
    with pytest.raises(IdentityDBError):
        db.fusionar(1, 1)


def test_separar_crea_persona_y_restriccion_dura():
    r = FakeRunner()
    db = IdentityDB(r, clock=lambda: 1.0)
    nueva = db.separar(1, [10], fuente="humano", cod_nuevo="NUEVA1")
    assert nueva == 101
    st = r.statements()
    assert any("INSERT INTO personas" in s for s in st)
    assert any("restricciones_identidad" in s and "'nunca_unir'" in s for s in st)
    assert any("UPDATE avistamientos SET persona_id = 101" in s for s in st)


def test_deshacer_devuelve_la_persona_y_revive_la_fusionada():
    r = FakeRunner()

    def runner(sql, params=None):
        if sql.strip().startswith("SELECT avistamiento_id"):
            return [["10", "2", "1"]]
        return r(sql, params)

    db = IdentityDB(runner, clock=lambda: 1.0)
    assert db.deshacer(7) is True
    st = r.statements()
    assert any("UPDATE avistamientos SET persona_id = 2" in s for s in st)
    assert any("fusionada_en = NULL" in s for s in st)
