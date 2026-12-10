"""F1 — `posible_duplicado_de` es solo UI/auditoría, no influye en la decisión."""
from __future__ import annotations

from motor.core.identity_service import IdentityDecision, PROVISIONAL


def test_campo_por_defecto_vacio():
    d = IdentityDecision(PROVISIONAL, "new", person="X")
    assert d.posible_duplicado_de is None


def test_campo_no_cambia_la_accion():
    d = IdentityDecision(PROVISIONAL, "new_tentative", person="X",
                         posible_duplicado_de="Y")
    assert d.action == PROVISIONAL
    assert d.creates_identity is True
    assert d.posible_duplicado_de == "Y"
