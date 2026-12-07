"""Regresión: el puller nunca copia segmentos en escritura (.part.avi)."""
from __future__ import annotations

from tools.campania.puller import rsync_args


def test_excluye_segmentos_en_escritura():
    p = {"user": "root", "host": "h", "port": "22", "pass": ""}
    args = rsync_args(p, "src/", "dst/", rsh="ssh")
    assert "--exclude=*.part.avi" in args
    # El exclude debe ir ANTES del include de *.avi (rsync usa la 1ª regla).
    assert args.index("--exclude=*.part.avi") < args.index("--include=*.avi")
    # No se traen metadatos de estado del grabador.
    assert "--exclude=state.json" in args and "--exclude=STOP" in args
