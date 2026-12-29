"""Selección de originales diversos (T16): casos puros y deterministas."""
from __future__ import annotations

from motor.core.recovery_selection import (
    R_AMBIGUOUS,
    R_DUP_HASH,
    R_DUP_ID,
    R_ITEM_BYTES,
    R_K_LIMIT,
    R_NO_DIVERSITY,
    R_NO_IDENTITY,
    R_SELECTED_BEST,
    R_SELECTED_DIVERSE,
    R_TOTAL_BYTES,
    SELECTION_VERSION,
    select_diverse_originals,
)


def _c(original_id, *, ts, quality=0.9, sha=None, pose=(0.0, 0.0),
       face_px=100.0, nbytes=1000, **extra):
    out = {
        "original_id": original_id,
        "capture_ts": ts,
        "quality_score": quality,
        "sha256": sha or f"hash-{original_id}",
        "yaw": pose[0],
        "pitch": pose[1],
        "face_px": face_px,
        "byte_size": nbytes,
    }
    out.update(extra)
    return out


def test_resultado_vacio_y_version():
    res = select_diverse_originals([])
    assert res.version == SELECTION_VERSION
    assert res.selected == () and res.rejected == ()
    assert res.best_original_id is None
    assert res.to_dict()["version"] == SELECTION_VERSION


def test_dedupe_por_original_id_y_hash():
    cands = [
        # Mismo original_id recompromido/recodificado: conserva el de más calidad.
        _c("o1", ts=0.0, quality=0.80, sha="h1b"),
        _c("o1", ts=0.0, quality=0.95, sha="h1a"),
        # Mismo hash con distinto id: es el mismo contenido.
        _c("o2", ts=2.0, quality=0.90, sha="samehash"),
        _c("o3", ts=3.0, quality=0.70, sha="samehash"),
    ]
    res = select_diverse_originals(cands, k=4)
    ids = res.reason_for
    assert res.selected_ids == ("o1", "o2")
    assert res.selected[0].quality_score == 0.95
    assert ids("o3") == R_DUP_HASH
    assert sum(1 for d in res.rejected if d.reason == R_DUP_ID) == 1
    # El duplicado de o1 rechazado es el de menor calidad (0.80).
    dup = next(d for d in res.rejected if d.reason == R_DUP_ID)
    assert dup.quality_score == 0.80


def test_diversidad_temporal_evita_casi_duplicados():
    cands = [
        _c("best", ts=0.00, quality=1.00),
        _c("clon", ts=0.01, quality=0.99),      # casi mismo instante/pose
        _c("lejos", ts=1.00, quality=0.80),     # diverso en tiempo
    ]
    res = select_diverse_originals(
        cands, k=3, min_time_delta_s=0.5, min_pose_delta_deg=15.0)
    assert res.selected_ids == ("best", "lejos")
    assert res.selected[0].reason == R_SELECTED_BEST
    assert res.selected[1].reason == R_SELECTED_DIVERSE
    assert res.selected[1].min_time_delta_s == 1.0
    assert res.reason_for("clon") == R_NO_DIVERSITY


def test_diversidad_de_pose_permite_mismo_instante_cercano():
    cands = [
        _c("frontal", ts=0.00, quality=1.00, pose=(0.0, 0.0)),
        _c("perfil", ts=0.01, quality=0.80, pose=(45.0, 0.0)),
    ]
    res = select_diverse_originals(
        cands, k=2, min_time_delta_s=0.5, min_pose_delta_deg=15.0)
    assert res.selected_ids == ("frontal", "perfil")
    assert res.selected[1].reason == R_SELECTED_DIVERSE
    assert res.selected[1].min_pose_delta_deg == 45.0


def test_limite_k_y_motivo():
    cands = [
        _c(f"o{i}", ts=float(i), quality=0.95 - i * 0.05)
        for i in range(5)
    ]
    res = select_diverse_originals(cands, k=3)
    assert len(res.selected) == 3
    assert [d.selection_order for d in res.selected] == [0, 1, 2]
    assert all(res.reason_for(f"o{i}") == R_K_LIMIT for i in (3, 4))


def test_empate_es_determinista_e_independiente_del_orden():
    a = _c("id_b", ts=5.0, quality=0.80, sha="hb")
    b = _c("id_a", ts=5.0, quality=0.80, sha="ha")
    r1 = select_diverse_originals([a, b], k=1)
    r2 = select_diverse_originals([b, a], k=1)
    assert r1.selected_ids == r2.selected_ids == ("id_a",)
    assert r1.to_dict() == r2.to_dict()


def test_asociacion_ambigua_y_sin_identidad_se_excluyen():
    cands = [
        _c("ok", ts=0.0, quality=0.5),
        _c("amb", ts=1.0, quality=1.0, association_state="ambiguous"),
        {"quality_score": 1.0, "capture_ts": 2.0},
    ]
    res = select_diverse_originals(cands, k=4)
    assert res.selected_ids == ("ok",)
    assert res.reason_for("amb") == R_AMBIGUOUS
    no_id = next(d for d in res.rejected if d.reason == R_NO_IDENTITY)
    assert no_id.original_id == ""


def test_nunca_selecciona_por_parecido_a_identidad_deseada():
    # El campo de parecido a una persona se ignora por completo.
    cands = [
        _c("sospechoso", ts=0.0, quality=0.30, identity_score=0.999,
           match_score=0.99, similarity=1.0),
        _c("estable", ts=1.0, quality=0.90, identity_score=0.01),
    ]
    res = select_diverse_originals(cands, k=1)
    assert res.selected_ids == ("estable",)
    assert res.reason_for("sospechoso") == R_K_LIMIT


def test_preserva_el_mejor_original_aunque_llegue_tarde():
    cands = [
        _c("normal", ts=1.0, quality=0.80),
        _c("mejor", ts=0.0, quality=0.99),
    ]
    res = select_diverse_originals(cands, k=2)
    assert res.selected[0].original_id == "mejor"
    assert res.best_original_id == "mejor"
    assert res.best_preserved is True


def test_limites_de_bytes_por_original_y_totales():
    cands = [
        _c("grande", ts=0.0, quality=1.0, nbytes=150),
        _c("best", ts=1.0, quality=0.95, nbytes=60),
        _c("medio", ts=2.0, quality=0.90, nbytes=60),
        _c("pequeno", ts=3.0, quality=0.80, nbytes=30),
    ]
    res = select_diverse_originals(
        cands, k=4, max_item_bytes=100, max_total_bytes=100)
    assert res.reason_for("grande") == R_ITEM_BYTES
    # best (60) se preserva; medio (60) no cabe; pequeno (30) sí cabe.
    assert res.selected_ids == ("best", "pequeno")
    assert res.reason_for("medio") == R_TOTAL_BYTES
    assert res.total_bytes == 90 <= 100
    assert res.best_preserved is True


def test_relleno_opcional_si_se_permite_sin_diversidad():
    cands = [
        _c("a", ts=0.0, quality=1.0),
        _c("b", ts=0.01, quality=0.9),
    ]
    estricto = select_diverse_originals(cands, k=2)
    assert estricto.selected_ids == ("a",)
    assert estricto.reason_for("b") == R_NO_DIVERSITY
    relleno = select_diverse_originals(
        cands, k=2, allow_near_duplicates=True)
    assert relleno.selected_ids == ("a", "b")
