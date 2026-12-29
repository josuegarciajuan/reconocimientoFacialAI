"""Política pura de corroboración contextual por ropa (T23) y caso C05."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from motor.core.contextual_corroboration import (
    AppearanceAnchor,
    CandidateObservation,
    CorroborationPolicy,
    D_CORROBORATED,
    D_NO_CORROBORA,
    D_SIN_SENAL,
    D_VETO,
    DESCRIPTOR_TORSO_HSV_GRID_V1,
    FacialEvidence,
    METRIC_COSINE_V1,
    METRIC_HIST_GRID_V1,
    R_ANCHOR_NOT_PRIOR,
    R_ANCHOR_SAME_ASSUMPTION,
    R_ANCHOR_STALE,
    R_BAND_HIGH,
    R_BAND_LOW,
    R_BODIES_SIMULTANEOUS,
    R_CAMERA_DIFF,
    R_CANDIDATE_MISMATCH,
    R_DESCRIPTOR_INCOMPATIBLE,
    R_DESCRIPTOR_MISSING,
    R_DESCRIPTOR_UNUSABLE,
    R_FACIAL_AMBIGUOUS,
    R_FACIAL_CONTRADICTION,
    R_METRIC_INCOMPATIBLE,
    R_NO_ANCHOR,
    R_NO_SAFE_ANCHOR,
    R_OK,
    R_SIM_LOW,
    R_TIE,
    TorsoObservation,
    c05_synthetic_fixture,
    corroborate_context,
    evaluate_c05_separated_bodies,
    policy_from_config,
    similarity_with_version,
)


def _hist_grid_desc(bin_idx=10, grid=0.5):
    hist = np.zeros(96, dtype=np.float64)
    hist[bin_idx] = 1.0
    return np.concatenate([hist, np.full(48, grid, dtype=np.float64)])


def _cosine_desc(index, second_index=None, second_weight=0.0):
    v = np.zeros(144, dtype=np.float64)
    v[index] = 1.0
    if second_index is not None:
        v[second_index] = second_weight
    return v / np.linalg.norm(v)


def _policy(**kw):
    params = dict(
        metric=METRIC_HIST_GRID_V1,
        min_similarity=0.80,
        min_margin=0.05,
        band_min=0.48,
        band_max=0.55,
        max_anchor_age_s=120.0,
    )
    params.update(kw)
    return CorroborationPolicy(**params)


def _torso(desc, *, metric=METRIC_HIST_GRID_V1, ts=999_999.0,
           cam="15", oid="a-1", version=DESCRIPTOR_TORSO_HSV_GRID_V1, **kw):
    return TorsoObservation(
        values=desc, descriptor_version=version, metric=metric,
        ts=ts, camera_id=cam, observation_id=oid, **kw)


def _query(desc=None, *, ts=1_000_000.0, cam="15", oid="q-1",
           bbox=(100.0, 100.0, 140.0, 180.0), key="evt:1:0",
           metric=METRIC_HIST_GRID_V1, torso_kw=None):
    torso = None
    if desc is not None:
        torso = _torso(desc, metric=metric, ts=ts, cam=cam, oid=oid,
                       **(torso_kw or {}))
    return CandidateObservation(
        camera_id=cam, capture_ts=ts, bbox=bbox, key=key, face_side=40.0,
        original_id=oid, torso=torso,
    )


def _anchor(desc=None, *, person="P1", oid="a-1", cam="15", ts=999_999.0,
            verified=True, facial_score=0.90, metric=METRIC_HIST_GRID_V1,
            torso_kw=None):
    torso = None
    if desc is not None:
        torso = _torso(desc, metric=metric, ts=ts, cam=cam, oid=oid,
                       **(torso_kw or {}))
    return AppearanceAnchor(
        person_id=person, observation_id=oid, camera_id=cam, ts=ts,
        torso=torso, verified_facial=verified, facial_score=facial_score,
    )


def _facial(person="P1", score=0.50, **kw):
    return FacialEvidence(candidate_person_id=person, score=score, **kw)


def test_corroboracion_positiva_en_banda_con_ancla_segura():
    desc = _hist_grid_desc()
    res = corroborate_context(
        _query(desc), _facial(score=0.50), [_anchor(desc)], _policy())
    assert res.decision == D_CORROBORATED
    assert res.allowed is True and res.reason == R_OK
    assert res.detail["contextual_person_id"] == "P1"
    assert res.detail["contextual_score"] > 0.99
    # La ropa nunca crea identidad ni eleva/admite embeddings débiles.
    assert res.may_create_identity is False
    assert res.may_elevate_embedding is False
    payload = res.to_dict()
    assert payload["may_create_identity"] is False
    assert payload["may_elevate_embedding"] is False


def test_banda_existente_limites_sin_epsilon_nuevo():
    desc = _hist_grid_desc()
    anchors = [_anchor(desc)]
    pol = _policy()
    # Borde inferior inclusivo (match_threshold) y techo exclusivo (secure).
    assert corroborate_context(
        _query(desc), _facial(score=0.48), anchors, pol).decision == D_CORROBORATED
    alta = corroborate_context(
        _query(desc), _facial(score=0.55), anchors, pol)
    assert alta.decision == D_NO_CORROBORA and alta.reason == R_BAND_HIGH
    baja = corroborate_context(
        _query(desc), _facial(score=0.4799), anchors, pol)
    assert baja.decision == D_SIN_SENAL and baja.reason == R_BAND_LOW


def test_candidato_contextual_distinto_es_veto_no_promedio():
    desc = _hist_grid_desc()
    res = corroborate_context(
        _query(desc), _facial(person="P2", score=0.50),
        [_anchor(desc, person="P1")], _policy())
    assert res.decision == D_VETO
    assert res.allowed is False and res.reason == R_CANDIDATE_MISMATCH


def test_contradiccion_facial_fuerte_veta():
    desc = _hist_grid_desc()
    anchors = [_anchor(desc)]
    por_capa = corroborate_context(
        _query(desc),
        _facial(score=0.50, contradiction_layers=((0.10, 0.90),)),
        anchors, _policy())
    assert por_capa.decision == D_VETO
    assert por_capa.reason == R_FACIAL_CONTRADICTION
    directa = corroborate_context(
        _query(desc), _facial(score=0.50, strong_contradiction=True),
        anchors, _policy())
    assert directa.decision == D_VETO
    assert directa.reason == R_FACIAL_CONTRADICTION


def test_empate_facial_no_corrobora():
    desc = _hist_grid_desc()
    res = corroborate_context(
        _query(desc), _facial(score=0.50, second_score=0.46),
        [_anchor(desc)], _policy())
    assert res.decision == D_NO_CORROBORA
    assert res.reason == R_FACIAL_AMBIGUOUS


def test_sin_ancla_o_ancla_no_segura_no_identifica():
    desc = _hist_grid_desc()
    sin = corroborate_context(_query(desc), _facial(), [], _policy())
    assert sin.decision == D_SIN_SENAL and sin.reason == R_NO_ANCHOR
    assert sin.allowed is False and sin.may_create_identity is False
    no_verificada = corroborate_context(
        _query(desc), _facial(), [_anchor(desc, verified=False)], _policy())
    assert no_verificada.allowed is False
    assert no_verificada.reason == R_NO_SAFE_ANCHOR
    score_bajo = corroborate_context(
        _query(desc), _facial(),
        [_anchor(desc, facial_score=0.50)], _policy())
    assert score_bajo.allowed is False
    assert score_bajo.reason == R_NO_SAFE_ANCHOR


def test_misma_camara_y_camara_distinta():
    desc = _hist_grid_desc()
    ok = corroborate_context(
        _query(desc, cam="15"), _facial(),
        [_anchor(desc, cam="15")], _policy())
    assert ok.decision == D_CORROBORATED
    otra = corroborate_context(
        _query(desc, cam="15"), _facial(),
        [_anchor(desc, cam="19")], _policy())
    assert otra.allowed is False
    assert otra.reason == R_CAMERA_DIFF


def test_frescura_al_capture_ts_no_al_reloj_actual():
    desc = _hist_grid_desc()
    # capture_ts sintético antiguo (1970): si se usara time.time() caducaría.
    query = _query(desc, ts=1_000_000.0)
    ancla = _anchor(desc, ts=999_999.0)
    ok = corroborate_context(query, _facial(), [ancla], _policy())
    assert ok.decision == D_CORROBORATED
    assert ok.detail["anchor_age_s"] == 1.0
    assert 0.99 < ok.detail["anchor_freshness"] <= 1.0

    caducada = corroborate_context(
        _query(desc, ts=2_000.0), _facial(),
        [_anchor(desc, ts=1_000.0)], _policy())
    assert caducada.allowed is False and caducada.reason == R_ANCHOR_STALE

    no_previa = corroborate_context(
        _query(desc, ts=1_000.0), _facial(),
        [_anchor(desc, ts=1_001.0)], _policy())
    assert no_previa.allowed is False and no_previa.reason == R_ANCHOR_NOT_PRIOR


def test_ancla_no_puede_ser_el_mismo_supuesto():
    desc = _hist_grid_desc()
    res = corroborate_context(
        _query(desc, oid="mismo-origen"), _facial(),
        [_anchor(desc, oid="mismo-origen")], _policy())
    assert res.allowed is False
    assert res.reason == R_ANCHOR_SAME_ASSUMPTION


def test_uniformes_o_fondo_similar_no_dan_ganador_claro():
    desc = _hist_grid_desc()
    anchors = [
        _anchor(desc, person="P1", oid="a-1"),
        _anchor(desc, person="P2", oid="a-2"),
    ]
    res = corroborate_context(_query(desc), _facial(person="P1"), anchors, _policy())
    assert res.decision == D_NO_CORROBORA
    assert res.reason == R_TIE
    assert res.detail["contextual_margin"] == 0.0


def test_descriptor_ausente_inutilizable_o_con_fondo_dominante():
    sin = corroborate_context(
        _query(None), _facial(), [_anchor(_hist_grid_desc())], _policy())
    assert sin.decision == D_SIN_SENAL and sin.reason == R_DESCRIPTOR_MISSING
    fondo = corroborate_context(
        _query(_hist_grid_desc(), torso_kw={"background_dominant": True}),
        _facial(), [_anchor(_hist_grid_desc())], _policy())
    assert fondo.decision == D_SIN_SENAL
    assert fondo.reason == R_DESCRIPTOR_UNUSABLE
    oculto = corroborate_context(
        _query(_hist_grid_desc()), _facial(),
        [_anchor(_hist_grid_desc(), torso_kw={"occluded": True})], _policy())
    assert oculto.allowed is False
    assert oculto.reason == R_DESCRIPTOR_UNUSABLE


def test_metrica_y_version_no_se_mezclan_histograma_vs_coseno():
    desc_hist = _hist_grid_desc()
    desc_cos = _cosine_desc(0)
    q = _torso(desc_cos, metric=METRIC_COSINE_V1, oid="q")
    a = _torso(desc_hist, metric=METRIC_HIST_GRID_V1, oid="a")
    score, reason = similarity_with_version(
        q, a, _policy(metric=METRIC_COSINE_V1))
    # Incompatibilidad = sin señal (None), nunca un 0 interpretable.
    assert score is None and reason == R_METRIC_INCOMPATIBLE

    res = corroborate_context(
        _query(desc_cos, metric=METRIC_COSINE_V1), _facial(),
        [_anchor(desc_hist, metric=METRIC_HIST_GRID_V1)],
        _policy(metric=METRIC_COSINE_V1))
    assert res.decision == D_SIN_SENAL
    assert res.reason == R_METRIC_INCOMPATIBLE

    version = corroborate_context(
        _query(desc_hist), _facial(),
        [_anchor(desc_hist, torso_kw={"version": "torso_v2"})], _policy())
    assert version.decision == D_SIN_SENAL
    assert version.reason == R_DESCRIPTOR_INCOMPATIBLE


def test_coseno_con_ganador_claro_y_margen():
    qdesc = _cosine_desc(0)
    p1 = _cosine_desc(0)
    p2_cerca = _cosine_desc(0, 1, 0.203)   # coseno ~0.98 -> margen ~0.02
    p2_lejos = _cosine_desc(1)             # coseno 0
    pol = _policy(metric=METRIC_COSINE_V1, min_similarity=0.80,
                  min_margin=0.05)
    cerca = corroborate_context(
        _query(qdesc, metric=METRIC_COSINE_V1), _facial(person="P1"),
        [_anchor(p1, person="P1", oid="a1", metric=METRIC_COSINE_V1),
         _anchor(p2_cerca, person="P2", oid="a2", metric=METRIC_COSINE_V1)],
        pol)
    assert cerca.decision == D_NO_CORROBORA
    assert cerca.reason == R_TIE
    ok = corroborate_context(
        _query(qdesc, metric=METRIC_COSINE_V1), _facial(person="P1"),
        [_anchor(p1, person="P1", oid="a1", metric=METRIC_COSINE_V1),
         _anchor(p2_lejos, person="P2", oid="a2", metric=METRIC_COSINE_V1)],
        pol)
    assert ok.decision == D_CORROBORATED
    assert ok.detail["contextual_margin"] > 0.99


def test_similitud_contextual_insuficiente():
    qdesc = _cosine_desc(0)
    adesc = _cosine_desc(1)
    res = corroborate_context(
        _query(qdesc, metric=METRIC_COSINE_V1), _facial(),
        [_anchor(adesc, metric=METRIC_COSINE_V1)],
        _policy(metric=METRIC_COSINE_V1))
    assert res.decision == D_NO_CORROBORA
    assert res.reason == R_SIM_LOW


def test_cuerpos_simultaneos_separados_vetan_aunque_ropa_coincida():
    desc = _hist_grid_desc()
    query = _query(desc, bbox=(100.0, 100.0, 140.0, 180.0), key="evt:1:0")
    otro = CandidateObservation(
        camera_id="15", capture_ts=1_000_000.0,
        bbox=(500.0, 100.0, 540.0, 180.0), key="evt:1:1",
        face_side=40.0, original_id="otro-orig",
    )
    res = corroborate_context(
        query, _facial(score=0.50), [_anchor(desc)], _policy(),
        other_bodies=[otro])
    assert res.decision == D_VETO
    assert res.allowed is False and res.reason == R_BODIES_SIMULTANEOUS
    # Mismo cuerpo/cajas solapadas NO activan la guarda física.
    casi = CandidateObservation(
        camera_id="15", capture_ts=1_000_000.0,
        bbox=(105.0, 105.0, 145.0, 185.0), key="evt:1:0",
        face_side=40.0, original_id="casi-orig",
    )
    permitido = corroborate_context(
        query, _facial(score=0.50), [_anchor(desc)], _policy(),
        other_bodies=[casi])
    assert permitido.decision == D_CORROBORATED


def test_c05_sintetico_dos_cajas_simultaneas_veto():
    fixture = c05_synthetic_fixture()
    assert fixture["synthetic"] is True
    assert fixture["clothing_score_hint"] == 0.888
    res = evaluate_c05_separated_bodies()
    assert res.decision == D_VETO
    assert res.allowed is False
    assert res.reason == R_BODIES_SIMULTANEOUS
    assert res.may_create_identity is False
    assert res.may_elevate_embedding is False
    assert R_BODIES_SIMULTANEOUS in res.detail["vetoes"]
    # Sin la geometría física, C05 sigue sin corroborar (0,3939 < banda).
    sin_otro = corroborate_context(
        fixture["query"], fixture["facial"], fixture["anchors"],
        fixture["policy"])
    assert sin_otro.allowed is False
    assert sin_otro.reason == R_BAND_LOW


def test_policy_from_config_toma_banda_y_vetos_existentes():
    cfg = SimpleNamespace(
        match_threshold=0.48, secure_threshold=0.55, gray_low=0.38,
        veto_conf=0.80, margin=0.07)
    pol = policy_from_config(
        cfg, metric=METRIC_HIST_GRID_V1, min_similarity=0.80,
        min_margin=0.05)
    assert pol.band_min == 0.48 and pol.band_max == 0.55
    assert pol.gray_low == 0.38 and pol.veto_conf == 0.80
    assert pol.facial_margin_min == 0.07
