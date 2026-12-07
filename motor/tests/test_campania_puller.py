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


def test_pull_serializado_por_lock(tmp_path):
    """Dos pullers no pueden correr a la vez (timer + manual)."""
    import fcntl
    import os
    from tools.campania.config import CampaniaConfig
    from tools.campania.puller import pull_once

    cfg = CampaniaConfig(root=str(tmp_path))
    os.makedirs(cfg.data_dir, exist_ok=True)
    lock = open(os.path.join(cfg.data_dir, "pull.lock"), "a+")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        res = pull_once(cfg)
        assert res.get("skipped") == "locked"
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
