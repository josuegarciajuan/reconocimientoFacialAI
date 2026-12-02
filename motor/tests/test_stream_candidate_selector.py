"""Tests del selector de candidatos por cobertura temporal."""
from __future__ import annotations

import pytest

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.pipeline_contracts import CandidatePriority


def _sel(**cfg) -> CandidateSelector:
    base = dict(bucket_ms=500, max_alt_per_bucket=2, quality_step=0.10,
                post_face_stride=2, quality_jump=0.15)
    base.update(cfg)
    s = CandidateSelector(SelectorConfig(**base))
    s.begin_event("evt", 1, "17", started_at=1000.0)
    return s


def test_offer_without_event_raises():
    with pytest.raises(RuntimeError):
        CandidateSelector().offer(0, 1.0)


def test_first_frame_is_emitted_as_new_event():
    s = _sel()
    c = s.offer(1, 1000.0, quality=0.0)
    assert c is not None
    assert c.priority == int(CandidatePriority.NEW_EVENT)
    assert c.bucket_idx == 0


def test_one_primary_per_bucket():
    s = _sel()
    assert s.offer(1, 1000.0, quality=0.0) is not None
    # segundo frame del mismo cubo sin mejora de calidad: no se emite
    assert s.offer(2, 1000.1, quality=0.05) is None
    # cubo nuevo: se emite siempre (cobertura)
    c = s.offer(3, 1000.6, quality=0.0)
    assert c is not None
    assert c.priority == int(CandidatePriority.POSSIBLE_NEW_PERSON)


def test_alternative_requires_quality_step():
    s = _sel()
    s.offer(1, 1000.0, quality=0.0)
    assert s.offer(2, 1000.1, quality=0.05) is None
    c = s.offer(3, 1000.2, quality=0.12)
    assert c is not None
    assert c.priority == int(CandidatePriority.QUALITY_IMPROVEMENT)


def test_alternatives_capped_per_bucket():
    s = _sel()
    s.offer(1, 1000.0, quality=0.0)          # 1ª
    s.offer(2, 1000.1, quality=0.20)         # 2ª (mejora)
    assert s.offer(3, 1000.2, quality=0.90) is None  # tope alcanzado


def test_post_face_suppresses_frequency_but_keeps_coverage():
    s = _sel()
    s.offer(1, 1000.0, quality=0.0)
    s.mark_face_found()
    assert s.offer(2, 1000.6, quality=0.0) is None      # demasiado pronto
    c = s.offer(3, 1001.1, quality=0.0)                 # stride cumplido
    assert c is not None


def test_post_face_big_quality_jump_overrides_stride():
    s = _sel()
    s.offer(1, 1000.0, quality=0.0)
    s.mark_face_found()
    c = s.offer(2, 1000.6, quality=0.90)
    assert c is not None


def test_negative_timestamp_clamps_to_first_bucket():
    s = _sel()
    c = s.offer(1, 999.0, quality=0.0)
    assert c is not None and c.bucket_idx == 0


def test_coverage_report():
    s = _sel()
    s.offer(1, 1000.0)
    s.offer(2, 1001.1)
    cov = s.coverage()
    assert cov["expected"] == 3          # cubos 0,1,2
    assert cov["covered"] == 2
    assert cov["coverage_pct"] == pytest.approx(66.67, abs=0.01)


def test_candidate_ids_are_unique_and_ordered():
    s = _sel()
    ids = []
    for i in range(4):
        c = s.offer(i, 1000.0 + i * 0.5)
        if c is not None:
            ids.append(c.candidate_id)
    assert len(ids) == len(set(ids)) == 4
    assert ids == sorted(ids, key=lambda x: int(x.rsplit("c", 1)[1]))


def test_min_gap_limits_rate_per_camera():
    s = CandidateSelector(SelectorConfig(bucket_ms=100, max_alt_per_bucket=5,
                                         min_gap_ms=2000))
    s.begin_event("evt", 1, "17", 1000.0)
    # El primero del evento siempre se emite.
    assert s.offer(0, 1000.0) is not None
    # Dentro del gap no se emite nada aunque cambie el cubo.
    assert s.offer(1, 1000.5) is None
    assert s.offer(2, 1001.9) is None
    # Pasado el gap vuelve a emitir.
    assert s.offer(3, 1002.1) is not None


def test_end_event_returns_all_and_resets():
    s = _sel()
    s.offer(1, 1000.0)
    s.offer(2, 1000.6)
    out = s.end_event(1001.0)
    assert len(out) == 2
    assert s.active is False
    assert s.candidates == []
    assert s.coverage()["buckets"] == 0
