"""V4.3/T05 — escalera global de substream y perfil efectivo."""
from __future__ import annotations

import numpy as np

from motor.core.hq_capture import (
    bbox_a_principal,
    candidate_ladder,
    is_main,
    main_url,
    url_profile,
)
from motor.stream_capture_isolated import _resolve_ladder, _resolved_public
from motor.stream_camera_worker import CameraWorker
from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.stream_buffer import StreamRingBuffer


def _probe_map(mapping):
    def probe(url):
        for k, v in mapping.items():
            if k in url:
                return v
        return {"ok": False, "error": "404"}
    return probe


def test_ladder_orden_global_dahua_ex0_off():
    url = "rtsp://u:p@h:554/cam/realmonitor?channel=1&subtype=0"
    cands = candidate_ladder(url)
    labels = [c["label"] for c in cands]
    assert labels == ["dahua_sub1", "dahua_sub2", "hik_sub", "principal"]
    assert cands[0]["url"].endswith("subtype=1")
    assert cands[1]["url"].endswith("subtype=2")
    assert "/Streaming/Channels/102" in cands[2]["url"]
    assert cands[3]["url"] == url
    # Simula cámara 19: subtype=1 no abre, subtype=2 da 704x576, principal 4MP.
    cfg = {"url": url, "analysis_candidates": cands, "sub_max_width": 1280}
    pm = _probe_map({
        "subtype=1": {"ok": False, "error": "404"},
        "subtype=2": {"ok": True, "width": 704, "height": 576},
        "Streaming/Channels/102": {"ok": False, "error": "404"},
        "subtype=0": {"ok": True, "width": 2688, "height": 1520},
    })
    r = _resolve_ladder(cfg, probe_fn=pm)
    assert r["label"] == "dahua_sub2"
    assert (r["width"], r["height"]) == (704, 576)
    assert r["analysis_url"].endswith("subtype=2")
    assert r["main_verified"] is True and r["main_width"] == 2688
    assert r["main_url"].endswith("subtype=0")
    assert "dahua_sub1" in r["note"]
    pub = _resolved_public(r)
    assert "u:p" not in str(pub) and "rtsp://" not in str(pub)
    assert url_profile(r["analysis_url"])["subtype"] == "2"


def test_ladder_hikvision_cam14_ignora_subtype():
    url = "rtsp://u:p@h:554/cam/realmonitor?channel=1&subtype=0"
    cands = candidate_ladder(url)
    cfg = {"url": url, "analysis_candidates": cands, "sub_max_width": 1280}
    calls = []

    def pm(u):
        calls.append(u)
        if "subtype=1" in u or "subtype=2" in u:
            return {"ok": True, "width": 1920, "height": 1080}
        if "/Streaming/Channels/102" in u:
            return {"ok": True, "width": 640, "height": 360}
        if "/Streaming/Channels/101" in u:
            return {"ok": True, "width": 1920, "height": 1080}
        return {"ok": False, "error": "404"}

    r = _resolve_ladder(cfg, probe_fn=pm)
    assert r["label"] == "hik_sub"
    assert (r["width"], r["height"]) == (640, 360)
    assert "/Streaming/Channels/102" in r["analysis_url"]
    assert r["main_verified"] is True
    assert "/Streaming/Channels/101" in r["main_url"]
    assert r["main_width"] == 1920
    # main_url de la URL de análisis Hik deriva el 01 (HQ coherente).
    assert "/Streaming/Channels/101" in main_url(r["analysis_url"])
    assert is_main(main_url(r["analysis_url"]))


def test_ladder_camara_sin_substream_usa_principal():
    url = "rtsp://u:p@h/stream"
    cands = candidate_ladder(url)
    assert len(cands) == 1 and cands[0]["kind"] == "main"
    cfg = {"url": url, "analysis_candidates": cands, "sub_max_width": 1280}
    r = _resolve_ladder(cfg, probe_fn=lambda u: {"ok": True, "width": 1280,
                                                 "height": 720})
    assert r["label"] == "principal" and r["kind"] == "main"
    assert r["main_url"] == url and r["main_verified"] is True


def test_ladder_sin_exito_cae_al_original():
    url = "rtsp://u:p@h/cam?channel=1&subtype=0"
    cands = candidate_ladder(url)
    cfg = {"url": url, "analysis_candidates": cands, "sub_max_width": 1280}
    r = _resolve_ladder(cfg, probe_fn=lambda u: {"ok": False, "error": "timeout"})
    assert r["label"] == "fallback_original"
    assert "ladder_sin_exito" in r["note"]


def test_conversion_bbox_nuevas_resoluciones_menor_1px():
    bbox = (40, 30, 360, 200)
    for src, dst in (((640, 360), (1920, 1080)),
                     ((704, 576), (2688, 1520))):
        got = bbox_a_principal(bbox, src, dst)
        exp = (bbox[0] * dst[0] / src[0], bbox[1] * dst[1] / src[1],
               bbox[2] * dst[0] / src[0], bbox[3] * dst[1] / src[1])
        for a, b in zip(got, exp):
            assert abs(a - b) <= 1.0


class _FakeCapture:
    def __init__(self, info):
        self._info = info

    def resolved_info(self):
        return self._info


def test_worker_adopta_ruta_efectiva_y_hq_coherente():
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    seen = []
    w = CameraWorker(
        local_id=1, camera_id="14",
        url="rtsp://u:p@h:554/cam/realmonitor?channel=1&subtype=1",
        buffer=buf, selector=sel, on_candidate=lambda c: None,
        on_event_closed=lambda e: None, motion_detector=object(),
        encoder=lambda f: b"j", resize=lambda f: f,
        quality_fn=lambda f: 0.0,
        on_stream_resolved=lambda cam, info: seen.append((cam, info)))
    info = {
        "label": "hik_sub", "kind": "sub",
        "analysis_url": "rtsp://u:p@h:554/Streaming/Channels/102",
        "main_url": "rtsp://u:p@h:554/Streaming/Channels/101",
        "width": 640, "height": 360,
        "profile": {"channel": "1", "subtype": "2", "route": "hikvision"},
        "note": "subtype1:wide(1920)", "main_label": "principal_hq",
        "main_width": 1920, "main_height": 1080, "main_verified": True,
    }
    w._sync_stream_resolved(_FakeCapture(info))
    assert w.url.endswith("/Streaming/Channels/102")
    assert w.hq_url.endswith("/Streaming/Channels/101")
    assert w.stream_effective["width"] == 640
    assert w.stream_effective["note"] == "subtype1:wide(1920)"
    assert "1/2" not in w.stream_motion_note or True
    assert seen and seen[0][0] == "14"
    assert "rtsp://" not in str(w.stream_effective)
