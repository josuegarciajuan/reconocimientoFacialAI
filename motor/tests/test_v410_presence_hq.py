"""AC11: solicitudes HQ nacidas de presencia/región, antes de ver una cara."""
from __future__ import annotations

from types import SimpleNamespace

from motor.core.pipeline_contracts import FrameCandidate
from motor.core.presence_hq import build_presence_hq_requests
from motor.stream_runner import StreamRunner


def _candidate(*, bodies=(), roi=None, motion=0.0):
    return FrameCandidate(
        candidate_id="cand-1",
        event_id="evt-static",
        local_id=1,
        camera_id="4",
        frame_idx=31,
        frame_ts=1_700_000_100.25,
        bucket_idx=0,
        motion_ratio=motion,
        roi=roi,
        body_tracks=tuple(bodies),
        reasons=("seguridad",),
        ref_size=(640, 360),
    )


def test_persona_estatica_sin_cara_previa_genera_peticion_reproducible():
    """Una pista corporal basta; no depende de una detección facial anterior."""
    candidate = _candidate(bodies=({
        "track_key": "body-7",
        "bbox": [0.20, 0.15, 0.55, 0.95],
        "score": 0.91,
    },))
    jpeg = b"jpeg-substream-estatico"

    first = build_presence_hq_requests(candidate, jpeg=jpeg)
    second = build_presence_hq_requests(candidate, jpeg=jpeg)

    assert len(first) == 1
    assert first[0].request == second[0].request
    assert first[0].request.track_id == "body-7"
    assert first[0].request.roi_norm == (0.20, 0.15, 0.55, 0.95)
    assert first[0].request.source == "presence_body"
    assert first[0].context["trigger"] == "presence_body"
    assert first[0].context["face_required"] is False


def test_dos_personas_producen_solicitudes_separadas_no_mezcladas():
    candidate = _candidate(bodies=(
        {"track_key": "left", "bbox": [0.05, 0.10, 0.35, 0.90]},
        {"track_key": "right", "bbox": [0.60, 0.12, 0.95, 0.92]},
    ))

    plans = build_presence_hq_requests(candidate, jpeg=b"same-frame")

    assert [p.request.track_id for p in plans] == ["left", "right"]
    assert len({p.request.request_id for p in plans}) == 2
    assert plans[0].request.roi_norm[2] < plans[1].request.roi_norm[0]
    assert all(len(p.request.samples) == 1 for p in plans)


def test_region_de_movimiento_sin_cara_es_indicio_no_persona_inventada():
    plausible = _candidate(roi=(0.2, 0.2, 0.6, 0.9), motion=0.2)
    no_signal = _candidate(roi=(0.2, 0.2, 0.6, 0.9), motion=0.0)

    plans = build_presence_hq_requests(plausible, jpeg=b"motion")

    assert len(plans) == 1
    assert plans[0].request.source == "presence_motion"
    assert plans[0].context["person_confirmed"] is False
    assert build_presence_hq_requests(no_signal, jpeg=b"motion") == []


def test_procedencia_no_afirma_que_upscaling_sea_nativo():
    candidate = _candidate(bodies=({
        "track_key": "seated",
        "bbox": [0.25, 0.25, 0.70, 0.98],
    },))
    plan = build_presence_hq_requests(candidate, jpeg=b"source")[0]

    assert plan.context["pixel_provenance"] == "source_frame"
    assert plan.context["native_pixels"] is False
    assert plan.context["upscaled"] is False


def test_runner_envia_presencia_estatica_a_historia_sin_esperar_inferencia():
    candidate = _candidate(bodies=({
        "track_key": "seated",
        "bbox": [0.25, 0.25, 0.70, 0.98],
    },))
    submitted = []
    runner = StreamRunner.__new__(StreamRunner)
    runner.mode = "authority"
    runner.hq_history_service = object()
    runner._buffer_for = lambda _c: SimpleNamespace(
        jpeg=b"substream", original_size=(1920, 1080))
    runner._hq_history_request = lambda req: (
        submitted.append(req) or {"admitted": True, "status": "queued"})
    runner._hq_presence_counts = {}

    admitted = runner._request_hq_for_presence(candidate)

    assert admitted == 1
    assert len(submitted) == 1
    assert submitted[0].track_id == "seated"
    assert runner._hq_presence_counts["admitted"] == 1


def test_misma_pista_en_fotogramas_distintos_reutiliza_peticion():
    """La petición de presencia es estable por pista: dos frames de la misma
    persona extienden la MISMA petición (no compiten entre sí en 1:1)."""
    body = ({"track_key": "body-9", "bbox": [0.20, 0.15, 0.55, 0.95]},)
    cand1 = _candidate(bodies=body)
    cand2 = _candidate(bodies=body)
    # Mismo track, otro instante/fotograma.
    import dataclasses
    cand2 = dataclasses.replace(cand2, frame_ts=1_700_000_101.25, frame_idx=45)
    p1 = build_presence_hq_requests(cand1, jpeg=b"frame-1")[0]
    p2 = build_presence_hq_requests(cand2, jpeg=b"frame-2")[0]
    assert p1.request.request_id == p2.request.request_id
    assert p1.request.session_key == p2.request.session_key
    assert p2.request.last_ts > p1.request.last_ts


def test_presencia_throttle_por_camara_no_inunda_la_cola(monkeypatch):
    import os
    monkeypatch.setenv("RF_HQ_PRESENCE_MIN_INTERVAL_S", "60")
    submitted = []
    runner = StreamRunner.__new__(StreamRunner)
    runner.mode = "authority"
    runner.hq_history_service = object()
    runner._buffer_for = lambda _c: SimpleNamespace(
        jpeg=b"substream", original_size=(1920, 1080))
    runner._hq_history_request = lambda req: (
        submitted.append(req) or {"admitted": True, "status": "queued"})
    runner._hq_presence_counts = {}
    cand = _candidate(bodies=({
        "track_key": "seated", "bbox": [0.25, 0.25, 0.70, 0.98]},))
    assert runner._request_hq_for_presence(cand) == 1
    assert runner._request_hq_for_presence(cand) == 0
    assert len(submitted) == 1
    assert runner._hq_presence_counts["throttled"] == 1
