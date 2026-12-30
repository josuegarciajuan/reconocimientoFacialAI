"""V4.12 — el candidato HQ histórico no se pierde por el cupo de cámara."""
from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import FrameCandidate


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t


def _cand(cid, event, cam="14", idx=1, ts=1000.0, source="", reasons=()):
    return FrameCandidate(
        candidate_id=str(cid), event_id=str(event), local_id=1,
        camera_id=str(cam), frame_idx=int(idx), frame_ts=float(ts),
        bucket_idx=0, quality=0.5, priority=4, reasons=tuple(reasons),
        source=str(source))


def test_hq_confirm_prioridad_1_y_entra_con_primeros_protegidos():
    clk = Clock(1000.0)
    b = CandidateBroker(max_items=64, max_per_camera=2, max_frame_age_s=30.0,
                        priority_v2=True, max_skips_por_camara=16, clock=clk)
    # Dos primeros candidatos protegidos de la misma cámara ocupan su cupo.
    assert b.submit(_cand("e1-c0", "e1")) is SubmitResult.ACCEPTED
    assert b.submit(_cand("e2-c0", "e2")) is SubmitResult.ACCEPTED
    # El HQ histórico del pase debe entrar (antes: capacity_historical).
    hq = _cand("hq-1", "e1", idx=2_000_001, ts=999.0, source="hq_confirm",
               reasons=("hq", "hq_confirm"))
    assert b._priority_v2(hq) == 1
    assert b.submit(hq) is SubmitResult.ACCEPTED
    st = b.stats()
    assert st["drop_reasons_by_local"].get("1", {}).get(
        "capacity_historical", 0) == 0
