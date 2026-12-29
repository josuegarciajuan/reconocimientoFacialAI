"""Tests de la consolidación al nacer (Fase 5/M6) y del score robusto (M2)."""
import numpy as np

from motor.consolidar_nacidos import (choose_merge_candidate, enqueue,
                                      _read_queue)
from motor.core.config import Config
from motor.core.matching import best_cosine_robust, robust_scores_per_person
from motor.core.store import FaceStore


def _e(k: int, noise: float = 0.0, seed: int = 0) -> np.ndarray:
    v = np.zeros(512, dtype=np.float64)
    v[k] = 1.0
    if noise > 0:
        rng = np.random.default_rng(seed)
        v = v + noise * rng.standard_normal(512)
    return v / np.linalg.norm(v)


def _cfg(**kw):
    base = dict(consolidate_min_cos=0.50, consolidate_min_margin=0.05,
                merge_side_moving=False, merge_impure_dst_guard=False,
                purity_quarantine_veto=False)
    base.update(kw)
    return Config(**base)


def _store(tmp_path, groups: dict[str, list[np.ndarray]]):
    s = FaceStore(str(tmp_path / "face_enc_v2"), max_per_person=200)
    for cod, encs in groups.items():
        s.add(cod, encs, [80.0] * len(encs), ["f"] * len(encs))
    return s


def test_robust_topk_media_suaviza_max():
    """M2: media top-k; un solo valor alto no domina tanto como el max."""
    g = np.stack([_e(0, noise=0.01, seed=i) for i in range(8)])
    q = _e(0, noise=0.01, seed=99)
    m = float(np.max(g @ q))
    r = best_cosine_robust(q, g, k=5)
    assert 0.0 < r <= m + 1e-6


def test_consolidar_fusiona_gemelo(tmp_path):
    """La persona nueva (1 pose) y la ya rica (5 poses) de la misma persona:
    el worker elige fusionar cuando la galería rica ya da >=0.50."""
    cfg = _cfg()
    base = _e(0)
    rng = np.random.default_rng(3)
    ricas = []
    for _ in range(5):
        v = base + 0.02 * rng.standard_normal(512)
        ricas.append(v / np.linalg.norm(v))
    store = _store(tmp_path, {
        "RICA": ricas,
        "NUEVA": [base + 0.01 * rng.standard_normal(512)],
        "OTRA": [_e(1)],
    })
    cand = choose_merge_candidate(store, cfg, "NUEVA", exclude={"NUEVA"})
    assert cand == "RICA"


def test_consolidar_no_fusiona_personas_distintas(tmp_path):
    """Dos personas reales distintas con parecido moderado (caso 6-7 ~0.43):
    por debajo del mínimo 0.50 y/o sin margen -> NO fusionar."""
    cfg = _cfg()
    a = _e(0, noise=0.0)
    b = _e(0, noise=0.0)  # idénticas a propósito NO; usamos par distinto:
    store = _store(tmp_path, {
        "P6": [_e(0), _e(0, noise=0.01, seed=1)],
        "P7": [_e(1), _e(1, noise=0.01, seed=2)],
    })
    cand = choose_merge_candidate(store, cfg, "P6", exclude=set())
    assert cand is None          # coseno ~0 entre e0 y e1


def test_consolidar_requiere_margen_top1_top2(tmp_path):
    """A2: sin margen top1-top2, el resultado depende de si el 2º es del
    mismo individuo.

    - Con `consolidation_groups=0` se conserva el comportamiento histórico:
      sin margen NO se decide (riesgo de confundir personas parecidas).
    - Con grupos activados, dos candidatos que son COPIAS del mismo individuo
      (centroides >= identity_dup_group_cos) sí se fusionan: era el caso real
      que dejaba 3+ copias sin consolidar nunca.
    """
    base = _e(0, noise=0.02, seed=1)
    rng = np.random.default_rng(7)
    near1 = base + 0.005 * rng.standard_normal(512)
    near2 = base + 0.005 * rng.standard_normal(512)
    near1 /= np.linalg.norm(near1)
    near2 /= np.linalg.norm(near2)
    store = _store(tmp_path, {
        "NUEVA": [base],
        "A": [near1],
        "B": [near2],
    })
    # Comportamiento histórico (sin grupos): sin margen -> None.
    cfg_old = _cfg()
    cfg_old.consolidation_groups = False
    assert choose_merge_candidate(store, cfg_old, "NUEVA", exclude=set()) is None
    # Con grupos: A y B son el mismo individuo (copias) -> se fusiona.
    cfg = _cfg()
    cfg.consolidation_groups = True
    cfg.identity_dup_group_cos = 0.50
    cand = choose_merge_candidate(store, cfg, "NUEVA", exclude=set())
    assert cand in ("A", "B")


def test_consolidar_no_fusiona_sin_margen_entre_individuos_distintos(tmp_path):
    """Con grupos activos, si el 2º candidato es un individuo DISTINTO no se
    fusiona: la precisión manda (dos personas parecidas no se unen)."""
    cfg = _cfg()
    cfg.consolidation_groups = True
    cfg.identity_dup_group_cos = 0.50
    base = _e(0)
    off = float(np.sqrt(1.0 - 0.55 ** 2))
    # A y B se parecen a NUEVA (~0.55 cada uno, sin margen entre ellos) pero son
    # individuos DISTINTOS entre sí (coseno ~0.30): no deben fusionarse.
    a = 0.55 * base + off * _e(1)
    b = 0.55 * base + off * _e(2)
    store = _store(tmp_path, {"NUEVA": [base], "A": [a], "B": [b]})
    assert choose_merge_candidate(store, cfg, "NUEVA", exclude=set()) is None


def test_pending_queue_enqueue_y_lee(tmp_path):
    cfg = Config()
    ruta = str(tmp_path)
    enqueue(ruta, "1", "codX", "m45d")
    enqueue(ruta, "1", "codX", "aba")       # dedup por cod
    entries = _read_queue(ruta, "1")
    assert len(entries) == 1
    assert entries[0]["cod"] == "codX"
    assert entries[0]["attempts"] == 0


def test_robust_scores_per_person_fallback_sin_pose(tmp_path):
    store = _store(tmp_path, {"P": [_e(0, noise=0.01, seed=1)]})
    s = robust_scores_per_person([_e(0, noise=0.01, seed=2)], store, k=5, pose="pd")
    assert s["P"] > 0.5


def test_blocked_pairs_no_fusiona(tmp_path):
    """Fase 3: un par co-ocurrente (misma cámara a la vez = distintos) no se
    fusiona aunque el coseno sea alto."""
    cfg = _cfg()
    base = _e(0)
    store = _store(tmp_path, {"RICA": [base], "NUEVA": [base]})
    # sin bloqueo fusionaría (coseno 1.0)
    assert choose_merge_candidate(store, cfg, "NUEVA", exclude={"NUEVA"}) == "RICA"
    blocked = {frozenset(("NUEVA", "RICA"))}
    assert choose_merge_candidate(store, cfg, "NUEVA", exclude={"NUEVA"},
                                  blocked=blocked) is None


def test_cooccurring_pairs_misma_camara(tmp_path):
    """Dos personas en la misma cámara a la vez son un par co-ocurrente;
    en cámaras distintas no."""
    from motor.core.feedback import FeedbackCollector, cooccurring_pairs
    ruta = str(tmp_path)
    fc = FeedbackCollector(ruta, "1")
    fc.log_decision({"local": "1", "cam": "3", "verdict": "new", "person": "A",
                     "layers": {}, "query_hash": "h1"})
    fc.log_decision({"local": "1", "cam": "3", "verdict": "new", "person": "B",
                     "layers": {}, "query_hash": "h2"})
    fc.log_decision({"local": "1", "cam": "4", "verdict": "new", "person": "C",
                     "layers": {}, "query_hash": "h3"})
    pairs = cooccurring_pairs(ruta, "1", window_s=60.0)
    assert frozenset(("A", "B")) in pairs
    assert frozenset(("A", "C")) not in pairs


def test_confirm_after_s_clears_queue(tmp_path):
    """Una provisional sin pareja segura no queda colgando: se confirma por tiempo."""
    from motor.consolidar_nacidos import pending_count, run_once
    cfg = _cfg(pending_min_poses=0, pending_max_wait_s=0.0,
               pending_max_attempts=99, pending_hard_deadline_s=1e9)
    store = _store(tmp_path, {"NUEVA": [_e(0)], "OTRA": [_e(1)]})
    enqueue(str(tmp_path), "1", "NUEVA")
    assert pending_count(str(tmp_path), "1") == 1
    n = run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
                 confirm_after_s=0.0)
    assert n == 1
    assert pending_count(str(tmp_path), "1") == 0


def test_without_confirm_time_stays_pending(tmp_path):
    from motor.consolidar_nacidos import pending_count, run_once
    cfg = _cfg(pending_min_poses=0, pending_max_wait_s=0.0,
               pending_max_attempts=99, pending_hard_deadline_s=1e9)
    store = _store(tmp_path, {"NUEVA": [_e(0)], "OTRA": [_e(1)]})
    enqueue(str(tmp_path), "1", "NUEVA")
    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert pending_count(str(tmp_path), "1") == 1


# ---------------------------------------------------------------------------
# Anti-ciclos (2026-12-09): una identidad ya absorbida (`fusionada`) no vuelve
# a ser destino ni origen de otra fusión en la misma pasada.
# ---------------------------------------------------------------------------

def test_solo_vivas_filtra_absorbidas_y_fusionadas():
    from motor.consolidar_nacidos import _solo_vivas
    assert _solo_vivas(["A", "B", "C"],
                       {"A": "confirmada", "B": "fusionada"}, {"C"}) == ["A"]


def test_fusion_retenida_sale_de_la_cola_tras_el_tope(tmp_path, monkeypatch):
    """Una fusión que se retiene siempre NO puede quedarse en la cola para
    siempre (en producción 12 fichas con 196-2.918 intentos): tras el tope
    sale de la cola y queda para revisión humana."""
    import motor.consolidar_nacidos as cn
    from motor.consolidar_nacidos import pending_count, run_once

    monkeypatch.setattr(cn, "_person_estados",
                        lambda ruta: {"NUEVA": "tentativa", "RICA": "confirmada"})
    monkeypatch.setattr(cn, "_merge_pair", lambda *a, **k: False)
    cfg = _cfg(pending_min_poses=0, pending_max_wait_s=0.0,
               pending_max_attempts=999, pending_hard_deadline_s=1e9,
               pending_merge_review_attempts=2)
    store = _store(tmp_path, {"NUEVA": [_e(0)], "RICA": [_e(0)]})
    enqueue(str(tmp_path), "1", "NUEVA")
    for _ in range(3):
        run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert pending_count(str(tmp_path), "1") == 0


def test_run_once_no_fusiona_en_destino_ya_fusionado(tmp_path, monkeypatch):
    """Aunque la galería haga match, no se fusiona HACIA una absorbida."""
    import motor.consolidar_nacidos as cn
    from motor.consolidar_nacidos import pending_count, run_once

    monkeypatch.setattr(cn, "_person_estados",
                        lambda ruta: {"NUEVA": "tentativa", "RICA": "fusionada"})
    cfg = _cfg(pending_min_poses=0, pending_max_wait_s=0.0,
               pending_max_attempts=99, pending_hard_deadline_s=1e9)
    store = _store(tmp_path, {"NUEVA": [_e(0)], "RICA": [_e(0)]})
    enqueue(str(tmp_path), "1", "NUEVA")
    run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    # No se fusionó: ambas siguen en la galería y la ficha sigue pendiente.
    assert store.person("NUEVA") is not None and store.person("RICA") is not None
    assert pending_count(str(tmp_path), "1") == 1
