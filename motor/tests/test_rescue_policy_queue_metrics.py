"""Tests V3/F11B — política, cola diferida y métricas del rescate."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from motor.core import rescue_policy as rp
from motor.core.rescue_metrics import RescueMetrics
from motor.core.rescue_queue import RescueQueue


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


def _kps(dx=0.0, dy=0.0):
    base = np.array([[10, 12], [30, 12], [20, 22], [12, 34], [28, 34]],
                    dtype=np.float32)
    base[:, 0] += dx
    base[:, 1] += dy
    return base


def _frame(ts=1000.0, *, side=40, kps=True, dx=0.0, dy=0.0):
    crop = np.full((side, side, 3), 120, dtype=np.uint8)
    k = _kps(dx, dy) if kps else None
    return (crop, k, ts)


def _obs(embedding=(1.0, 0.0, 0.0)):
    emb = None if embedding is None else np.asarray(embedding, dtype=np.float32)
    return SimpleNamespace(embedding=emb, sharpness=80.0, det_score=0.9,
                           face_side=30.0, pose="f", yaw=0.0, pitch=0.0)


class Cfg:
    def __init__(self, **kw):
        self.rescue_enabled = True
        self.rescue_min_frames = 1
        self.rescue_max_age_s = 30.0
        self.rescue_max_load = 0.0
        self.rescue_max_queue = 64
        self.rescue_max_retries = 1
        for k, v in kw.items():
            setattr(self, k, v)


# ------------------------------------------------------------------ política

def test_rescue_policy_motivos():
    assert rp.normalize_reason("accumulating:3") == "accumulating"
    assert rp.normalize_reason("gray_pending:2") == "gray_pending"
    assert rp.normalize_reason(" Small_Face ") == "small_face"
    for r in ("small_face", "low_sharpness", "low_det_score", "low_faceness",
              "accumulating", "candidate_pending", "small_face_existing",
              "gray_pending", "low_faceness_pending_improvement"):
        assert rp.reason_allowed(r)
        assert rp.reason_allowed(r + ":4")
    for r in ("profile_cascade", "profile_known",
              "birth_contradiccion_cara_buena", "birth_pending", "sin_cara", ""):
        assert not rp.reason_allowed(r)

    cfg = Cfg()
    obs = _obs()
    ok = _frame()
    assert rp.rescue_eligible("small_face", obs=obs, material=[ok], cfg=cfg,
                              now=1000.0) is True
    assert rp.rescue_eligible("accumulating:2", obs=obs, material=[ok],
                              cfg=cfg, now=1000.0) is True
    assert rp.rescue_eligible("gray_pending:1", obs=obs, material=[ok],
                              cfg=cfg, now=1000.0) is True
    assert rp.rescue_eligible("small_face", obs=_obs(None), material=[ok],
                              cfg=cfg, now=1000.0) is False
    assert rp.rescue_eligible("small_face", obs=obs, material=[], cfg=cfg,
                              now=1000.0) is False
    assert rp.rescue_eligible("small_face", obs=obs, material=[ok],
                              cfg=Cfg(rescue_enabled=False), now=1000.0) is False
    assert rp.rescue_eligible("small_face", obs=obs, material=[_frame(kps=False)],
                              cfg=cfg, now=1000.0) is False
    assert rp.rescue_eligible("small_face", obs=obs,
                              material=[_frame(side=12)], cfg=cfg,
                              now=1000.0) is False
    # TTL: material de hace 40 s con max_age 30 s no es elegible.
    assert rp.rescue_eligible("small_face", obs=obs,
                              material=[_frame(ts=900.0)], cfg=cfg,
                              now=1000.0) is False


def test_rescue_policy_causas_explicitas_y_min_frames():
    cfg = Cfg()
    obs = _obs()
    good = _frame(ts=1000.0)
    now = 1000.0

    def cause(reason="small_face", **kw):
        args = dict(cfg=cfg, obs=obs, material=[good], session_key="1:17:0",
                    now=now)
        args.update(kw)
        return rp.evaluate_request(reason, **args)

    assert cause().eligible is True
    r = cause(cfg=Cfg(rescue_enabled=False))
    assert not r.eligible and r.cause == "disabled"
    r = cause("profile_known")
    assert not r.eligible and r.cause == "reason_not_eligible"
    r = cause(obs=_obs(None))
    assert not r.eligible and r.cause == "no_embedding"
    r = cause(material=[])
    assert not r.eligible and r.cause == "no_material"
    r = cause(material=[_frame(kps=False)])
    assert not r.eligible and r.cause == "no_kps"
    r = cause(material=[_frame(side=10)])
    assert not r.eligible and r.cause == "bad_crop"
    r = cause(material=[_frame(ts=900.0)])
    assert not r.eligible and r.cause == "ttl"
    # Sin piso duro max(2,...): con min_frames=1 un solo recorte es válido;
    # con min_frames=2 se rechaza con causa explícita low_material.
    assert rp.evaluate_request("small_face", cfg=Cfg(rescue_min_frames=1),
                               obs=obs, material=[good], session_key="1:17:0",
                               now=now).eligible is True
    r2 = rp.evaluate_request("small_face", cfg=Cfg(rescue_min_frames=2),
                             obs=obs, material=[good], session_key="1:17:0",
                             now=now)
    assert not r2.eligible and r2.cause == "low_material"
    assert cause(already_seen=True).cause == "duplicate_session"
    assert cause(paused_until=2000.0).cause == "breaker_paused"
    assert cause(governor_ok=False).cause == "governor"
    assert cause(max_load=1.0, load1=80.0, cpu_count=16).cause == "load"
    assert cause(max_load=1.0, load1=80.0, cpu_count=128).eligible is True


def test_rescue_carga_relativa(monkeypatch):
    assert rp.load_ratio(70.0, 128) == pytest.approx(70.0 / 128)
    assert rp.load_exceeded(70.0, 128, 1.0) is False
    assert rp.load_exceeded(70.0, 16, 1.0) is True
    assert rp.load_exceeded(999.0, 1, 0.0) is False   # 0 = desactivada
    assert rp.load_exceeded(999.0, 1, None) is False
    # El 6.0 legado (umbral absoluto sobre loadavg) se interpreta desactivado
    # para no bloquear hosts con carga base alta como mail (loadavg ~67).
    assert rp.resolve_max_load(Cfg(rescue_max_load=6.0)) == 0.0
    assert rp.resolve_max_load(Cfg(rescue_max_load=1.5)) == 1.5

    # En el worker/política: loadavg alto pero ratio bajo encola; ratio alto
    # produce skipped{load} (nunca umbral absoluto 6.0 sobre loadavg bruto).
    cfg = Cfg(rescue_max_load=1.0)
    obs = _obs()
    mat = [_frame(ts=1000.0)]
    r_ok = rp.evaluate_request("small_face", cfg=cfg, obs=obs, material=mat,
                               session_key="1:17:0", now=1000.0,
                               load1=70.0, cpu_count=128)
    assert r_ok.eligible is True
    r_hi = rp.evaluate_request("small_face", cfg=cfg, obs=obs, material=mat,
                               session_key="1:17:0", now=1000.0,
                               load1=70.0, cpu_count=16)
    assert not r_hi.eligible and r_hi.cause == "load"


# ------------------------------------------------------------------ cola

class Gov:
    def __init__(self, max_priority=8):
        self.max_priority = max_priority
        self.calls = []

    def permite_prioridad(self, p):
        self.calls.append(p)
        return int(p) <= int(self.max_priority)


def _req(session="1:17:0", *, gen="g1", ts=1000.0, reason="small_face",
         material=None):
    return rp.RescueRequest(
        generation=gen, session_key=session, event_id="evt", camera_id="17",
        local_id=1, frame_idx=0, ts=ts, reason=reason, obs=_obs(),
        material=material or [_frame(ts=ts)], meta={"camera_id": "17"})


def test_queue_idempotente_por_evidencia_y_tras_terminar():
    clk = Clock(1000.0)
    q = RescueQueue(max_queue=4, max_attempts=2, max_age_s=30.0, clock=clk)
    r1 = q.enqueue(_req("1:17:0"))
    assert r1.ok and r1.job.attempts == 0
    # Misma evidencia (misma generation:session_key) -> duplicado, no crece.
    r2 = q.enqueue(_req("1:17:0"))
    assert not r2.ok and r2.cause == "duplicate_session"
    assert q.pending_count() == 1
    j = q.pop(now=1000.0)
    assert j is r1.job and j.attempts == 1
    q.complete(j, "matched")
    assert q.pending_count() == 0 and q.running_count() == 0
    # Tras terminar sigue siendo idempotente (registro terminal acotado).
    r3 = q.enqueue(_req("1:17:0"))
    assert not r3.ok and r3.cause == "duplicate_session"
    # Otra generación con el mismo session_key (tid reiniciado) sí entra.
    r4 = q.enqueue(_req("1:17:0", gen="g2"))
    assert r4.ok and r4.job.evidence_id == "g2:1:17:0"
    # session_key vacío -> bad_request.
    r5 = q.enqueue(_req(""))
    assert not r5.ok and r5.cause == "bad_request"


def test_queue_limite_prioridad_due_ts_y_ttl():
    clk = Clock(1000.0)
    q = RescueQueue(max_queue=2, max_age_s=100.0, clock=clk)
    assert q.enqueue(_req("1:17:0")).ok
    assert q.enqueue(_req("1:17:1")).ok
    r_full = q.enqueue(_req("1:17:2"))
    assert not r_full.ok and r_full.cause == "queue_full"
    assert q.pop(now=1000.0).session_key == "1:17:0"
    # Due_ts futuro: no sale hasta que el reloj lo alcanza.
    r = q.enqueue(_req("1:17:3"), now=1000.0, due_ts=1050.0)
    assert r.ok
    assert q.pop(now=1000.0).session_key == "1:17:1"
    assert q.pop(now=1000.0) is None
    assert q.pop(now=1050.0).session_key == "1:17:3"
    # TTL: petición caducada al encolar y trabajo pendiente caducado.
    assert q.enqueue(_req("1:17:9", ts=800.0), now=1000.0).cause == "ttl"
    q2 = RescueQueue(max_age_s=5.0, clock=clk)
    q2.enqueue(_req("1:17:4", ts=1000.0), now=1000.0)
    clk.advance(10.0)
    expired = q2.drain_expired(now=1010.0)
    assert len(expired) == 1
    assert expired[0].status == "deferred"
    assert q2.stats()["expired"] == 1
    assert q2.pop(now=1010.0) is None


def test_queue_pausa_governor_reanuda_pendientes():
    clk = Clock(1000.0)
    q = RescueQueue(clock=clk)
    gov = Gov(max_priority=8)
    q.enqueue(_req("1:17:0"))
    assert q.pop(now=1000.0, governor=gov) is not None
    q.enqueue(_req("1:17:1"))
    # Governor en CRITICO/ALTO (prioridad 7 denegada): pausa y no saca nada.
    gov_crit = Gov(max_priority=4)
    q.update_governor(gov_crit, now=1000.0)
    assert q.paused and q.pause_reason == "governor"
    assert q.pop(now=1000.0, governor=gov_crit) is None
    assert q.pending_count() == 1
    # Reanudación automática al volver NORMAL.
    q.update_governor(gov, now=1001.0)
    assert not q.paused
    j = q.pop(now=1001.0, governor=gov)
    assert j is not None and j.session_key == "1:17:1"
    # Pausa manual explícita.
    q.pause("manual")
    assert q.paused and q.pause_reason == "manual"
    q.resume()
    assert not q.paused


def test_queue_reintentos_limitados_y_registro_terminal():
    clk = Clock(1000.0)
    q = RescueQueue(max_attempts=2, clock=clk)
    q.enqueue(_req("1:17:0"))
    j1 = q.pop(now=1000.0)
    assert j1.attempts == 1
    assert q.retry(j1, now=1000.0, error="transient") is True
    assert q.pending_count() == 1 and q.running_count() == 0
    j2 = q.pop(now=1000.0)
    assert j2 is j1 and j2.attempts == 2
    # Agotados los intentos, retry devuelve False y se cierra como rechazo.
    assert q.retry(j2, now=1000.0, error="transient") is False
    q.complete(j2, "rejected", "exception")
    assert q.terminal_status("g1:1:17:0") == "rejected"
    st = q.stats()
    assert st["retries"] == 1
    assert st["by_status"]["rejected"] == 1
    assert st["rejected_causes"]["exception"] == 1


# ------------------------------------------------------------------ métricas

def test_rescue_embudo_invariantes_en_secuencia():
    m = RescueMetrics()
    m.skip("reason_not_eligible")
    m.skip("load")
    m.enqueue()
    m.start()
    m.finish_matched()
    m.enqueue()
    m.start()
    m.finish_rejected("low_cos")
    st = m.stats()
    assert st["considered"] == 4
    assert sum(st["skipped"].values()) == 2
    assert st["queued"] == 2
    assert st["started"] == 2 and st["done"] == 2
    assert st["matched"] == 1 and st["rejected"]["low_cos"] == 1
    inv = st["funnel"]["invariants"]
    assert inv["considered_ok"] is True
    assert inv["started_ok"] is True
    assert inv["done_ok"] is True
    assert inv["terminal_ok"] is True
    assert inv["complete_ok"] is True
    # Deferred también cierra el embudo.
    m.enqueue()
    m.start()
    m.finish_deferred("ttl")
    st2 = m.stats()
    assert st2["deferred"] == 1 and st2["done"] == 3
    assert st2["funnel"]["invariants"]["done_ok"] is True
    assert st2["funnel"]["invariants"]["complete_ok"] is True


def test_rescue_metrics_start_idempotente_por_reintento():
    m = RescueMetrics()
    m.enqueue()
    m.start(already_started=True)   # p.ej. reintento de un trabajo ya iniciado
    assert m.started == 0
    m.start()
    m.finish_rejected("exception")
    assert m.stats()["funnel"]["invariants"]["done_ok"] is True
    assert m.stats()["funnel"]["invariants"]["terminal_ok"] is True
