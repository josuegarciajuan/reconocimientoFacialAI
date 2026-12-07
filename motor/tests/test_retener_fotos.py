"""Retención de fotos no portada — motor/tests/test_retener_fotos.py.

Sin MySQL: runner falso. Comprueba que en dry-run no toca nada, que con --apply
borra solo la fila y el fichero de la foto no portada, y que un fallo no corta el
barrido (best-effort).
"""
from __future__ import annotations

import os

from motor.retener_fotos import purgar, ruta_foto


def _runner(filas):
    calls = []

    def run(sql, params=None):
        calls.append((sql, params))
        if sql.strip().startswith("SELECT f.id"):
            return filas
        return []

    run.calls = calls
    return run


def test_dry_run_no_borra_nada(tmp_path):
    (tmp_path / "admin" / "fotos").mkdir(parents=True)
    foto = tmp_path / "admin" / "fotos" / "5.jpg"
    foto.write_bytes(b"x")
    run = _runner([["5", "3", "a.jpg"]])
    res = purgar(str(tmp_path), dias=30, aplicar=False, runner=run, log=lambda *a: None)
    assert res == {"candidatas": 1, "borradas": 0, "ficheros": 0, "errores": 0}
    assert foto.exists()
    assert not any(s.strip().upper().startswith("DELETE") for s, _ in run.calls)


def test_apply_borra_fila_y_fichero(tmp_path):
    (tmp_path / "admin" / "fotos").mkdir(parents=True)
    foto = tmp_path / "admin" / "fotos" / "7.jpg"
    foto.write_bytes(b"x")
    run = _runner([["7", "3", "a.jpg"]])
    res = purgar(str(tmp_path), dias=30, aplicar=True, runner=run, log=lambda *a: None)
    assert res["borradas"] == 1 and res["ficheros"] == 1
    assert not foto.exists()
    assert any(s.strip().upper().startswith("DELETE FROM FOTOS") for s, _ in run.calls)


def test_error_en_una_foto_no_corta(tmp_path):
    run = _runner([["no-num", "3", "a"], ["9", "3", "b"]])

    def falla(sql, params=None):
        if sql.strip().upper().startswith("DELETE"):
            raise RuntimeError("boom")
        return run(sql, params)

    res = purgar(str(tmp_path), dias=30, aplicar=True, runner=falla, log=lambda *a: None)
    assert res["errores"] == 1


def test_ruta_foto_prioriza_existente(tmp_path):
    (tmp_path / "admin" / "caras_procesadas").mkdir(parents=True)
    p = tmp_path / "admin" / "caras_procesadas" / "3.jpg"
    p.write_bytes(b"x")
    assert ruta_foto(str(tmp_path), 3).endswith("caras_procesadas/3.jpg")
    assert ruta_foto(str(tmp_path), 99).endswith("fotos/99.jpg")
