"""F3 — cola diferida persistente (sobrevive entre pasadas del barrido)."""
from __future__ import annotations

from motor.core.config import Config
from motor.core.merge_queue import MergeQueue
from motor.core import combined_evidence as ce


def _cfg(**kw):
    cfg = Config()
    cfg.combined_mode = "deferred"
    cfg.combined_defer_s = 900.0
    cfg.combined_defer_max_reeval = 64
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_sobrevive_entre_instancias(tmp_path):
    path = str(tmp_path / "merge_candidates" / "1.json")
    q1 = MergeQueue(_cfg(), clock=lambda: 100.0, path=path)
    assert q1.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is False
    assert q1.stats()["pending_merges"] == 1
    # Nueva pasada del barrido (nuevo objeto/proceso): lee la cola persistida
    # y, con la segunda confirmación, fusiona.
    q2 = MergeQueue(_cfg(), clock=lambda: 110.0, path=path)
    assert q2.stats()["pending_merges"] == 1
    assert q2.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is True


def test_ttl_expira_y_limpia(tmp_path):
    now = [0.0]
    path = str(tmp_path / "q.json")
    q = MergeQueue(_cfg(combined_defer_s=10.0), clock=lambda: now[0], path=path)
    q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5)
    now[0] = 20.0
    assert q.prune() == 1
    assert q.stats()["pending_merges"] == 0


def test_max_reeval_descarta_pares_inseguros(tmp_path):
    now = [0.0]
    q = MergeQueue(_cfg(combined_defer_max_reeval=1), clock=lambda: now[0],
                   path=str(tmp_path / "q.json"))
    q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5)   # reeval=1
    now[0] = 1.0
    # reeval=2 supera el máximo -> se descarta, no fusiona ni queda colgado.
    assert q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is False
    assert q.stats()["pending_merges"] == 0
