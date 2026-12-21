"""RT-02 / RT-03 / RT-09: memoria acotada, historial temporal, eventos y calibracion."""
import pytest

from josvision_runtime.buffers import (
    BoundedMailbox, EventChannel, FrameHistory, LatestSlot, ObservationHistory, StoredFrame,
)
from josvision_runtime.calibration import (
    CalibrationAnalyzer, FlashSchedule, calibration_procedure, detect_flashes,
)
from josvision_runtime.timing import CoverageContract, FrameIdentity, evaluate_coverage


def frame(seq, gen=1, t=0, payload=b"x" * 10, scope="lab", cam="c1"):
    return StoredFrame(identity=FrameIdentity(
        scope=scope, camera_id=cam, session_id="s1", generation=gen, seq=seq,
        t_origin_us=t, origin_clock="mono:t", t_err_us=1000, t_recv_us=t,
        recv_clock="mono:t", width=8, height=8, fmt="raw_rgb"), payload=payload,
        nbytes=len(payload))


def test_latest_slot_keeps_only_newest_and_wakes_on_new_generation():
    slot = LatestSlot()
    assert slot.set(frame(1), 10) is None
    prev = slot.set(frame(2), 20)
    assert prev.identity.seq == 1
    assert slot.get().identity.seq == 2
    assert slot.stats()["replaced"] == 1
    # espera con after de generacion anterior: despierta con la nueva generacion
    waiter = slot.wait_newer(2, timeout_s=0.01)
    assert waiter is None
    slot.set(frame(1, gen=2), 30)
    got = slot.wait_newer(5, timeout_s=0.2, generation=1)
    assert got is not None and got.identity.generation == 2


def test_frame_history_limits_count_bytes_and_age():
    h = FrameHistory(max_age_us=1000, max_count=3, max_bytes=1000)
    for i in range(1, 6):
        h.add(frame(i, t=i * 100), now_us=i * 100)
    st = h.stats()
    assert st["count"] <= 3
    assert st["bytes"] <= 1000
    h2 = FrameHistory(max_age_us=250, max_count=100, max_bytes=400)
    for i in range(1, 6):
        h2.add(frame(i, t=i * 100), now_us=i * 100)
    assert h2.stats()["evicted_age"] >= 1
    big = frame(9, payload=b"z" * 5000)
    assert h2.add(big, now_us=600) == 0
    assert h2.stats()["rejected"] == 1
    # duplicado exacto rechazado
    before = h2.stats()["rejected"]
    h2.add(frame(4, t=400), now_us=600)
    assert h2.stats()["rejected"] == before + 1
    assert h2.purge_generation(2) >= 0


def test_observation_history_100k_observations_stay_bounded():
    """T-RT03-01."""
    hist = ObservationHistory(max_age_us=10_000_000, max_count=1000, max_bytes=2_000_000)
    for i in range(100_000):
        hist.add({"obs_id": f"o{i}", "t_origin_us": i * 1000, "_size": 16}, now_us=i * 1000)
    st = hist.stats()
    assert st["count"] <= 1000
    assert st["bytes"] <= 2_000_000
    assert st["evicted"] > 0
    times = hist.times()
    assert times == sorted(times)
    assert times[-1] == 99_999_000


def test_observation_history_out_of_order_does_not_rejuvenate():
    """T-RT03-05."""
    hist = ObservationHistory(max_age_us=1_000_000, max_count=100)
    assert hist.add({"obs_id": "a", "t_origin_us": 300}, now_us=300)
    assert hist.add({"obs_id": "b", "t_origin_us": 100}, now_us=300)
    assert hist.add({"obs_id": "a", "t_origin_us": 300}, now_us=300) is False  # duplicado
    assert [it["t_origin_us"] for it in hist.items()] == [100, 300]
    assert hist.times()[-1] == 300  # el estado actual no retrocede ni se rejuvenece


def test_removing_intermediate_frames_declares_insufficient_coverage():
    """T-RT03-03."""
    hist = ObservationHistory(max_age_us=2_000_000, max_count=100)
    for i in range(10):
        hist.add({"obs_id": f"o{i}", "t_origin_us": 1_000_000 + i * 50_000}, now_us=2_000_000)
    contract = CoverageContract(min_rate_hz=15, max_gap_us=200_000, max_age_us=500_000, min_samples=3)
    ok = hist.coverage(contract, now_us=1_800_000)
    assert ok.state == "OK"
    hist.remove_between(1_100_000, 1_300_000)
    after = hist.coverage(contract, now_us=1_800_000)
    assert after.state == "INSUFFICIENT_COVERAGE"
    assert after.reason == "gap_exceeds_max"


def test_velocities_must_use_real_origin_times_not_frame_counts():
    """T-RT03-04: misma distancia con la misma cadencia real da la misma velocidad."""
    def velocity_units_per_s(items, start_us, end_us, delta):
        inside = [it for it in items if start_us <= it["t_origin_us"] <= end_us]
        dt = (inside[-1]["t_origin_us"] - inside[0]["t_origin_us"]) / 1e6
        return delta / dt

    nominal_30 = [{"obs_id": f"n{i}", "t_origin_us": 1_000_000 + int(i * 1_000_000 / 30)}
                  for i in range(31)]
    real_12 = [{"obs_id": f"r{i}", "t_origin_us": 1_000_000 + int(i * 1_000_000 / 12)}
               for i in range(13)]
    v30 = velocity_units_per_s(nominal_30, 1_000_000, 2_000_000, 0.5)
    v12 = velocity_units_per_s(real_12, 1_000_000, 2_000_000, 0.5)
    assert v30 == pytest.approx(v12, rel=0.05)
    assert v30 == pytest.approx(0.5, rel=0.05)


def test_event_channel_overflow_is_explicit_and_deduplicated():
    """T-RT03-07."""
    ch = EventChannel(max_events=3)
    for i in range(6):
        ch.publish({"event_id": f"e{i}", "at_us": i})
    events, gap = ch.poll()
    assert [e["event_id"] for e in events] == ["e3", "e4", "e5"]
    assert gap["dropped"] == 3
    assert gap["recovery_required"] is True
    assert gap["from_event_id"] == "e0"
    assert ch.recover() == 3
    assert ch.publish({"event_id": "e5", "at_us": 9}) is False  # duplicado
    assert ch.stats()["duplicates"] == 1
    # un evento confirmado no desaparece en silencio: queda el aviso de hueco
    with pytest.raises(ValueError):
        ch.publish({"at_us": 1})


def test_bounded_mailbox_latest_policy_does_not_grow():
    """T-RT02-02 / T-RT02-12."""
    box = BoundedMailbox(maxsize=3)
    for i in range(100):
        box.put(i)
    assert box.qsize() == 3
    assert box.stats()["replaced"] == 97
    assert box.get(0.01) == 97  # los intermedios se descartan, no se reproducen tarde
    box.close()


# --------------------------------------------------------------------------
# Calibracion fisica (RT-09)
# --------------------------------------------------------------------------

def test_calibration_recovers_100_known_events_and_percentiles():
    """T-RT09-14."""
    series = CalibrationAnalyzer.synthetic_series(count=100, base_delay_us=120_000,
                                                  jitter_us=15_000, seed=11)
    analyzer = CalibrationAnalyzer()
    result = analyzer.analyze_series(series, tolerance_ms=200.0)
    assert result["expected"] == 100 and result["matched"] == 100
    assert result["lost_ids"] == []
    stats = result["latency_ms"]
    assert 105.0 <= stats["p50"] <= 135.0
    assert stats["max"] <= 140.0
    assert result["verdict"] == "PASS"


def test_calibration_declares_lost_events_instead_of_hiding_them():
    """T-RT09-15."""
    lost = ["ev-0003", "ev-0042"]
    series = CalibrationAnalyzer.synthetic_series(count=100, lost_ids=lost, seed=5)
    result = CalibrationAnalyzer().analyze_series(series, tolerance_ms=500.0)
    assert result["matched"] == 98
    assert result["lost_ids"] == lost
    assert result["loss_rate"] == 0.02
    assert result["verdict"] == "PASS"  # las perdidas se declaran, no se ocultan


def test_calibration_incomparable_clocks_is_unknown():
    a = CalibrationAnalyzer()
    a.add_reference("e1", 1_000_000, clock="mono:pattern")
    a.add_observation("e1", 1_200_000, clock="performance:client")
    out = a.analyze()
    assert out["verdict"] == "UNKNOWN"
    assert out["incomparable_ids"] == ["e1"]
    assert out["latency_ms"]["n"] == 0


def test_flash_detection_finds_rising_edges():
    samples = []
    for i in range(200):
        on = (i // 20) % 2 == 0 and i >= 10
        samples.append((i * 10_000, 0.9 if on else 0.1))
    out = detect_flashes(samples, threshold=0.5, min_gap_us=20_000, clock="mono:cam")
    assert out["clock"] == "mono:cam"
    assert len([e for e in out["events"] if e["kind"] == "flash_on"]) >= 4
    flat = detect_flashes([(0, 0.5), (10, 0.5)], threshold=0.5)
    assert flat["events"] == [] and flat.get("note") == "sin contraste"


def test_flash_schedule_stable_ids_and_procedure():
    sched = FlashSchedule(start_us=1_000_000, period_us=500_000, count=4)
    events = sched.events()
    assert [e.event_id for e in events] == ["flash-0000", "flash-0001", "flash-0002", "flash-0003"]
    assert events[0].t_ref_us == 1_000_000 and events[-1].t_ref_us == 2_500_000
    proc = calibration_procedure()
    assert any("perdidos" in n for n in proc["notes"])
