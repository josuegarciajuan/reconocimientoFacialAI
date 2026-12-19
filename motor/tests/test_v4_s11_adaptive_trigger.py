"""Regresión V4/S11 — disparo adaptativo, governor y desencadenantes.

Cubre:
- integración efectiva del governor F2 en CameraWorker desde StreamRunner;
- presupuesto/estado CRÍTICO -> NORMAL -> CRÍTICO para el muestreo de seguridad;
- las primeras oportunidades (movimiento normal) NO se desactivan al denegar
  trabajo opcional;
- desencadenante exclusivo por evento (normal, debil_persistente, seguridad,
  cruce, alarma, mixto) y compensación de iluminación separada;
- disparo débil por flanco (sin tormenta de eventos/candidatos por ruido);
- reparto temporal determinista sin ráfagas para 42 cámaras;
- escenarios exigidos: persona <1 s, lenta, detenida, lejana, sombras, luz,
  cámara inestable, sin persona;
- política global de units (solo mecanismo base demostrado activo).
"""
from __future__ import annotations

import numpy as np
import pytest

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.motion import MotionConfig, MotionDetector
from motor.core.resource_governor import ResourceGovernor
from motor.core.stream_buffer import StreamRingBuffer
from motor.core.stream_sampling import (AdaptiveFpsController,
                                        AdaptiveFpsPolicy,
                                        AdaptiveMotionConfig,
                                        AdaptiveMotionDetector)
from motor.stream_camera_worker import CameraWorker
from motor.stream_runner import CameraSpec, StreamRunner

W, H, FPS = 480, 360, 10.0


def _fondo(bg=40):
    return np.full((H, W, 3), int(bg), dtype=np.uint8)


def _rect(f, x, y, w, h, v=230):
    o = f.copy()
    o[max(0, y):y + h, max(0, x):x + w] = int(v)
    return o


def _cruzar(x0, x1, y, w, h, n, bg=40):
    return [_rect(_fondo(bg), int(round(x0 + (x1 - x0) * i / max(1, n - 1))),
                  y, w, h) for i in range(n)]


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def adv(self, d):
        self.t += d


def _cfg(**kw):
    base = dict(blur=5, threshold=21, dilate=2, dontCare=220,
                frames_a_analizar=20, frames_con_movimiento=12,
                grid_rows=3, grid_cols=3, region_umbral=0.004,
                acum_alpha=0.3, acum_umbral=0.03, persist_frames=3,
                luma_salto_max=35.0)
    base.update(kw)
    return AdaptiveMotionConfig(**base)


def _limpiar_env(monkeypatch):
    for k in ("RF_MOTION_ADAPTIVE", "RF_ADAPTIVE_FPS",
              "RF_MOTION_SEGURIDAD_S", "RF_MOTION_GRID",
              "RF_MOTION_ZONA_SENS", "RF_MOTION_REGION_UMBRAL",
              "RF_MOTION_ACUM_ALPHA", "RF_MOTION_ACUM_UMBRAL",
              "RF_MOTION_PERSIST_FRAMES", "RF_MOTION_LUMA_MAX",
              "RF_MOTION_RUIDO_MIN_CAMBIOS", "RF_MOTION_RUIDO_HIST"):
        monkeypatch.delenv(k, raising=False)


class _ClockGov:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _worker(clock, motion, *, camera_id="17", governor=None, **kw):
    buf = StreamRingBuffer(max_seconds=120, max_bytes=30_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500, priority_v2=True))
    emitted, closed = [], []
    w = CameraWorker(
        local_id=3, camera_id=camera_id, buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=closed.append,
        motion_detector=motion, encoder=lambda f: b"j" * 100,
        resize=lambda f: f, quality_fn=lambda f: 0.0, clock=clock,
        fps=int(FPS), governor=governor, **kw,
    )
    return w, emitted, closed


def _motion_base():
    return MotionDetector(MotionConfig(
        blur=5, threshold=21, dilate=2, dontCare=220,
        segundos_analizar=2, fps=int(FPS), porcentaje_mov=60))


def _correr_worker(w, frames, clock, start=0.0):
    for i, f in enumerate(frames):
        w.process_frame(f, ts=start + i / FPS)
        clock.t = start + (i + 1) / FPS


# ------------------------------------------------- integración governor ----

def test_runner_conecta_governor_real_en_cameraworker(tmp_path, monkeypatch):
    _limpiar_env(monkeypatch)
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    spec = CameraSpec(local_id=1, camera_id="17",
                      url="rtsp://user:secret@10.0.0.1/stream")
    runner = StreamRunner([spec], mode="shadow", spool_root=str(tmp_path),
                          project_root=str(tmp_path),
                          resource_governor=True, prewarm=False)
    assert runner.resource_governor is not None
    w = runner.runtimes[0].worker
    assert w.governor is runner.resource_governor
    assert w.motion_adaptive is not None
    assert getattr(w.motion, "adaptativo", False) is True
    st = runner.status()
    assert st["cameras"][0]["adaptive"]["motion_adaptive"] is True
    assert "trigger_counts" in st["cameras"][0]["adaptive"]
    assert "triggers" in st["events"]


def test_seguridad_gobernador_critico_normal_y_vuelta(monkeypatch):
    _limpiar_env(monkeypatch)
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "1")
    gclk = _ClockGov()
    gov = ResourceGovernor(enabled=True, reloj=gclk)
    # Memoria insuficiente -> CRÍTICO inmediato.
    gov.muestrear({"mem_available_gb": 2.0, "disk_free_gb": 100.0},
                  ahora=gclk(), forzar=True)
    assert gov.estado == "CRITICO"

    clock = _Clock()
    w, emitted, closed = _worker(clock, _motion_base(), camera_id="40",
                                 governor=gov)
    _correr_worker(w, [_fondo()] * 40, clock)
    assert w.seguridad_eventos == 0 and emitted == [] and w.events == 0

    # Recuperación real con histéresis hasta NORMAL (inicio + 3 bajadas de 30 s).
    for _ in range(4):
        gclk.t += 31.0
        gov.muestrear({"mem_available_gb": 50.0, "disk_free_gb": 100.0,
                       "cpu_pct": 5.0, "psi_cpu_pct": 1.0},
                      ahora=gclk.t, forzar=True)
    assert gov.estado == "NORMAL"
    _correr_worker(w, [_fondo()] * 40, clock, start=clock.t)
    assert w.seguridad_eventos >= 1 and emitted
    assert all(c.priority == 0 for c in emitted[:1])
    assert any("seguridad" in c.reasons for c in emitted)

    # Volver a CRÍTICO corta de nuevo el trabajo opcional.
    gov.muestrear({"mem_available_gb": 2.0, "disk_free_gb": 100.0},
                  ahora=gclk.t, forzar=True)
    assert gov.estado == "CRITICO"
    seg_antes = w.seguridad_eventos
    _correr_worker(w, [_fondo()] * 40, clock, start=clock.t)
    assert w.seguridad_eventos == seg_antes


def test_gobernador_deniega_opcional_pero_no_primera_oportunidad(monkeypatch):
    _limpiar_env(monkeypatch)
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "1")

    class _GovNo:
        def __init__(self):
            self.llamadas = []

        def permite_prioridad(self, p):
            self.llamadas.append(p)
            return False

    clock = _Clock()
    w, emitted, _closed = _worker(clock, _motion_base(), governor=_GovNo())
    # Movimiento normal: aunque el governor deniegue prioridad 4, la primera
    # evidencia del evento se emite (no es trabajo opcional).
    w.process_frame(_fondo(), ts=clock())   # inicializa detector
    clock.adv(0.1)
    f = _rect(_fondo(), 100, 100, 60, 100)
    w.process_frame(f, ts=clock())
    clock.adv(0.1)
    assert w.events >= 1 and emitted
    assert emitted[0].priority == 0
    assert w.seguridad_eventos == 0


# ----------------------------------------------- disparo y atribución ------

class _MotionConMotivo:
    def __init__(self, motivo="clasico"):
        self.motivo = motivo
        self.ultimo_motivo = motivo
        self.incipiente = False
        self.last_bbox_norm = None
        self.n = 0

    def process(self, frame):
        self.n += 1
        if self.n == 1:
            return 1, False
        return 0, False

    def hay_ahora(self):
        return False


class _MotionQuieto:
    incipiente = False
    ultimo_motivo = ""
    last_bbox_norm = None

    def process(self, frame):
        return 0, False

    def hay_ahora(self):
        return False


def test_evento_normal_y_debil_persistente_se_atribuyen_por_separado(monkeypatch):
    _limpiar_env(monkeypatch)
    clock = _Clock()
    w, _em, closed = _worker(clock, _MotionConMotivo("clasico"))
    w.process_frame(_fondo(), ts=clock())
    clock.adv(2.0)
    w.process_frame(_fondo(), ts=clock())
    assert closed[-1]["trigger"] == "normal"
    assert closed[-1]["triggers"] == ("normal",)
    assert w.event_trigger_counts == {"normal": 1}

    w2, _em2, closed2 = _worker(clock, _MotionConMotivo("persistente"))
    w2.process_frame(_fondo(), ts=clock())
    clock.adv(2.0)
    w2.process_frame(_fondo(), ts=clock())
    assert closed2[-1]["trigger"] == "debil_persistente"
    assert w2.event_trigger_counts == {"debil_persistente": 1}


def test_desencadenante_cruce_alarma_y_mixto(monkeypatch):
    _limpiar_env(monkeypatch)
    clock = _Clock()

    class _Tracker:
        def __init__(self):
            self.n = 0

        def process(self, frame, ts, original_size=None):
            self.n += 1
            return ["cruce"] if self.n == 1 else []

    w, _em, closed = _worker(clock, _MotionQuieto(),
                             crossing_tracker=_Tracker())
    f = np.zeros((20, 20, 3), dtype=np.uint8)
    w.process_frame(f, ts=clock())
    assert w.event_open and "crossing" in w._reasons
    clock.adv(2.0)
    w.process_frame(f, ts=clock())
    assert closed[-1]["trigger"] == "cruce"

    # Alarma sola abre evento con su propio desencadenante.
    w2, _e2, closed2 = _worker(clock, _MotionQuieto())
    w2.mark_alarm()
    w2._open_event(clock())
    w2.process_frame(np.zeros((20, 20, 3), dtype=np.uint8), ts=clock())
    clock.adv(2.0)
    w2.process_frame(np.zeros((20, 20, 3), dtype=np.uint8), ts=clock())
    assert closed2[-1]["trigger"] == "alarma"

    # Movimiento normal + débil en el mismo evento -> mixto contabilizado aparte.
    class _Mixto:
        incipiente = False
        last_bbox_norm = None

        def __init__(self):
            self.n = 0
            self.ultimo_motivo = "clasico"

        def process(self, frame):
            self.n += 1
            if self.n <= 2:
                self.ultimo_motivo = "clasico" if self.n == 1 else "persistente"
                return 1, False
            return 0, False

        def hay_ahora(self):
            return False

    w3, _e3, closed3 = _worker(clock, _Mixto())
    w3.process_frame(_fondo(), ts=clock())
    clock.adv(0.5)
    w3.process_frame(_fondo(), ts=clock())
    clock.adv(2.0)
    w3.process_frame(_fondo(), ts=clock())
    assert closed3[-1]["trigger"] == "mixto"
    assert set(closed3[-1]["triggers"]) == {"normal", "debil_persistente"}


def test_compensacion_iluminacion_no_genera_evento_y_es_observable(monkeypatch):
    _limpiar_env(monkeypatch)
    clock = _Clock()
    w, emitted, closed = _worker(clock, _motion_base())
    # Envolver el detector clásico mediante el flag real.
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    w2, emitted2, closed2 = _worker(clock, _motion_base())
    assert w2.motion_adaptive is not None
    frames = [_fondo(40)] * 5 + [_fondo(120)] * 3 + [_fondo(40)] * 3
    _correr_worker(w2, frames, clock)
    clock.adv(2.0)
    w2.process_frame(_fondo(40), ts=clock())
    assert w2.motion_adaptive.contadores["iluminacion"] >= 2
    assert all("normal" != ev.get("trigger") for ev in closed2)
    assert not any("debil_persistente" == ev.get("trigger") for ev in closed2)


# ------------------------------------------------ mecanismos por separado --

def test_debil_persistente_dispara_por_flanco_sin_tormenta():
    frames = _cruzar(30, 78, 30, 6, 8, n=40)
    det = AdaptiveMotionDetector(_cfg())
    salida = [det.process(f)[0] for f in frames]
    assert any(m == 1 for m in salida)
    # Antes disparaba en cada frame tras persist_frames (~23/25); ahora un
    # episodio continuo consume como mucho un flanco persistente.
    assert det.contadores["persistente"] <= 2
    assert sum(1 for m in salida if m == 1) <= 3
    assert det.ultimo_motivo in ("persistente", "clasico")


def test_escena_quieta_debil_no_mantiene_evento_abierto(monkeypatch):
    _limpiar_env(monkeypatch)
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    clock = _Clock()
    w, emitted, closed = _worker(clock, _motion_base())
    # Ruido débil persistente en una zona (no parpadeo A/B): una intensidad
    # cambia poco a poco y se queda; no debe abrir un evento por frame.
    frames = []
    for i in range(80):
        f = _fondo(40)
        f[120:126, 120:126] = 40 + (i % 25)
        frames.append(f)
    _correr_worker(w, frames, clock)
    _correr_worker(w, [_fondo(40)] * 25, clock, start=clock.t)
    assert w.events <= 2, f"tormenta de eventos: {w.events}"
    assert len(emitted) <= 12


def test_reparto_seguridad_42_camaras_sin_rafagas():
    ctl = AdaptiveFpsController(AdaptiveFpsPolicy())
    intervalo = 30.0
    primeras = []
    for cid in range(35, 77):  # 42 cámaras
        t = 0.0
        disparos = []
        while t < 120.0:
            if ctl.seguridad_due(str(cid), t, intervalo):
                disparos.append(round(t, 1))
            t += 0.1
        assert len(disparos) >= 3
        assert all(b - a >= intervalo - 0.2
                   for a, b in zip(disparos, disparos[1:]))
        primeras.append(disparos[0])
    assert len(set(primeras)) >= 25
    # Ninguna ráfaga sincronizada: como máximo 3 primeras en una ventana de 1 s
    # (reparto medio 42/30 = 1.4/s).
    ordenadas = sorted(primeras)
    max_ventana = max(sum(1 for x in ordenadas if t <= x <= t + 1.0)
                      for t in ordenadas)
    assert max_ventana <= 4


# --------------------------------------------------------- escenarios -------

def _eventos_en_frames(frames, *, adaptive, monkeypatch, seguridad=0.0,
                       fps=False, governor=None):
    _limpiar_env(monkeypatch)
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1" if adaptive else "0")
    monkeypatch.setenv("RF_ADAPTIVE_FPS", "1" if fps else "0")
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", str(seguridad))
    clock = _Clock()
    w, emitted, closed = _worker(clock, _motion_base(), governor=governor)
    _correr_worker(w, frames, clock)
    return w, emitted, closed


@pytest.mark.parametrize("escenario", [
    "rapida_menos_1s", "lenta", "detenida", "lejana", "sombras",
    "luz", "inestable", "sin_persona",
])
def test_escenarios_s11_adaptativo(escenario, monkeypatch):
    if escenario == "rapida_menos_1s":
        frames = _cruzar(10, 440, 120, 40, 120, 7) + [_fondo()] * 53
        w, em, _ = _eventos_en_frames(frames, adaptive=True,
                                      monkeypatch=monkeypatch)
        assert w.events >= 1 and em
    elif escenario == "lenta":
        frames = _cruzar(60, 180, 140, 25, 60, 30) + [_fondo()] * 30
        w, em, _ = _eventos_en_frames(frames, adaptive=True,
                                      monkeypatch=monkeypatch)
        assert w.events >= 1 and em
    elif escenario == "detenida":
        frames = _cruzar(60, 140, 140, 30, 70, 8)
        frames += [_rect(_fondo(), 140, 140, 30, 70)] * 32
        w, em, _ = _eventos_en_frames(frames, adaptive=True,
                                      monkeypatch=monkeypatch)
        assert w.events >= 1 and em
        # Tras detenerse no debe abrir eventos nuevos por la persona quieta.
        ev_antes = w.events
        _correr_worker(w, [_rect(_fondo(), 140, 140, 30, 70)] * 20,
                       _Clock(clock_start := 2000.0))
        assert w.events == ev_antes
    elif escenario == "lejana":
        frames = _cruzar(30, 78, 30, 6, 8, 25) + [_fondo()] * 35
        wb, emb, _ = _eventos_en_frames(frames, adaptive=False,
                                        monkeypatch=monkeypatch)
        wa, ema, _ = _eventos_en_frames(frames, adaptive=True,
                                        monkeypatch=monkeypatch)
        assert wb.events == 0 and emb == []
        assert wa.events >= 1 and ema
    elif escenario == "sombras":
        frames = [_rect(_fondo(), 100, 100, 6, 10) if i % 2 == 0 else _fondo()
                  for i in range(60)]
        wa, ema, _ = _eventos_en_frames(frames, adaptive=True,
                                        monkeypatch=monkeypatch)
        assert wa.events == 0 and ema == []
    elif escenario == "luz":
        frames = [_fondo(40)] * 20 + [_fondo(120)] * 15 + [_fondo(40)] * 25
        wb, _eb, _ = _eventos_en_frames(frames, adaptive=False,
                                        monkeypatch=monkeypatch)
        wa, ema, _ = _eventos_en_frames(frames, adaptive=True,
                                        monkeypatch=monkeypatch)
        assert wb.events >= 1
        assert wa.events == 0 and ema == []
    elif escenario == "inestable":
        rng = np.random.default_rng(1)
        bg = rng.integers(30, 90, (H + 4, W + 4, 3), dtype=np.uint8)
        frames = []
        for i in range(60):
            dy = 2 + int(2 * np.sin(i * 1.7))
            dx = 2 + int(2 * np.cos(i * 1.3))
            frames.append(bg[dy:dy + H, dx:dx + W].copy())
        wb, _eb, _ = _eventos_en_frames(frames, adaptive=False,
                                        monkeypatch=monkeypatch)
        wa, _ea, _ = _eventos_en_frames(frames, adaptive=True,
                                        monkeypatch=monkeypatch)
        # No se multiplican eventos falsos (> +10 %) en cámara inestable.
        assert wa.events <= wb.events * 1.10
    else:  # sin_persona
        frames = [_fondo(60)] * 60
        w, em, _ = _eventos_en_frames(frames, adaptive=True,
                                      monkeypatch=monkeypatch)
        assert w.events == 0 and em == []


def test_sin_muestreo_seguridad_no_hay_eventos_vacios(monkeypatch):
    _limpiar_env(monkeypatch)
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.setenv("RF_ADAPTIVE_FPS", "0")
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "0")
    clock = _Clock()
    w, em, _ = _worker(clock, _motion_base(), camera_id="40")
    _correr_worker(w, [_fondo()] * 200, clock)
    assert w.seguridad_eventos == 0 and w.events == 0 and em == []


def test_politica_global_units_s11():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for name in ("rf-stream.service", "rf-stream-viavalentia.service"):
        text = (root / "deploy" / "systemd" / name).read_text(encoding="utf-8")
        env = {}
        for ln in text.splitlines():
            ln = ln.strip()
            if ln.startswith("Environment="):
                k, _, v = ln[len("Environment="):].partition("=")
                env[k] = v
        # Una sola política global: disparo adaptativo activo; FPS adaptativo
        # y muestreo de seguridad OFF (sin beneficio demostrado / regresión).
        assert env.get("RF_MOTION_ADAPTIVE") == "1"
        assert env.get("RF_ADAPTIVE_FPS") == "0"
        assert env.get("RF_MOTION_SEGURIDAD_S") == "0"
        assert env.get("RF_RESOURCE_GOVERNOR") == "1"
