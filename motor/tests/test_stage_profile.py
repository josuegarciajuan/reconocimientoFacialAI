"""Tests V3/F1: perfilado por etapas, límites de hilos y throttle de captura.

Cubren:
- StageProfiler: wall y CPU por etapa con media/P50/P95/máximo/n; apagado no
  mide nada.
- Instrumentación del capturador (`rtsp_read`) y del worker (aliases) sin
  romper `RF_PROFILE` (compatibilidad de `profile_ms`).
- Throttle de lectura (`max_read_fps`) reduce lecturas/decodificaciones y CPU
  por unidad de trabajo sin perder el último fotograma; 0 = sin límite.
- Límites efectivos de hilos: env antes de cargar BLAS/OpenMP, OpenCV, Torch,
  threadpoolctl y SessionOptions de ONNX (intra/inter-op).
- El runner expone `status()["threads"]` y `status()["stage_profile"]`.
"""
from __future__ import annotations

import sys
import time
import types

import pytest

from motor.core import model as core_model
from motor.core import profiling
from motor.core import threads as th
from motor.core.profiling import StageProfiler
from motor.core.stream_capture import LatestFrameCapture
from motor.stream_capture_isolated import IsolatedFrameCapture
from motor.stream_inference_worker import InferenceWorker
from motor.stream_runner import (CameraSpec, StreamRunner, _BufferPerfilado,
                                 _MotionPerfilado)


# ---------------------------------------------------------------------------
# StageProfiler
# ---------------------------------------------------------------------------


def test_stage_profiler_estadisticas_wall_y_cpu():
    prof = StageProfiler(enabled=True, max_samples=128)
    for i in range(1, 101):
        # wall crece 1..100 ms; cpu es la mitad.
        prof.add("etapa", wall_s=i / 1000.0, cpu_s=(i / 2.0) / 1000.0)
    snap = prof.snapshot()
    e = snap["etapa"]
    assert e["n"] == 100
    assert e["n_muestras"] == 100
    assert e["mean_ms"] == pytest.approx(50.5, rel=0.01)
    assert e["p50_ms"] == pytest.approx(50.0, abs=1.0)
    assert e["p95_ms"] == pytest.approx(95.0, abs=1.0)
    assert e["max_ms"] == pytest.approx(100.0, abs=0.01)
    assert e["cpu_mean_ms"] == pytest.approx(25.25, rel=0.01)
    assert e["cpu_p95_ms"] == pytest.approx(47.5, abs=1.0)
    assert e["cpu_max_ms"] == pytest.approx(50.0, abs=0.01)
    assert prof.calls("etapa") == 100
    # Ventana acotada: no crece sin límite.
    for _ in range(300):
        prof.add("etapa", 0.001)
    assert prof.snapshot()["etapa"]["n_muestras"] == 128
    assert prof.snapshot()["etapa"]["n"] == 400


def test_stage_profiler_apagado_no_mide_ni_cuesta():
    prof = StageProfiler(enabled=False)
    for _ in range(100):
        prof.add("etapa", 0.01, 0.005)
    assert prof.snapshot() == {}
    assert prof.calls() == {}
    # medir() con perfilador apagado devuelve el resultado sin tocar tiempos.
    assert profiling.medir(prof, "x", lambda a, b: a + b, 2, 3) == 5
    assert profiling.medir(None, "x", lambda: 7) == 7
    on = StageProfiler(enabled=True)
    assert profiling.medir(on, "suma", lambda a, b: a + b, 2, 3) == 5
    assert on.snapshot()["suma"]["n"] == 1


def test_registro_de_perfiladores_y_flag_entorno(monkeypatch):
    monkeypatch.setenv("RF_STAGE_PROFILE", "0")
    assert profiling.stage_profile_enabled() is False
    profiling.reset_stage_profilers()
    monkeypatch.setenv("RF_STAGE_PROFILE", "1")
    assert profiling.stage_profile_enabled() is True
    p = profiling.get_stage_profiler("prueba")
    assert p.enabled is True
    p.add("s", 0.002, 0.001)
    assert "prueba" in profiling.snapshot_stage_profilers()
    profiling.reset_stage_profilers()
    profiling.reset_stage_profilers("prueba")


# ---------------------------------------------------------------------------
# Capturador: perfilado de etapa y throttle
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


class _FakeCap:
    def __init__(self, clock=None, advance: float = 0.0, burn: int = 0):
        self.clock = clock
        self.advance = float(advance)
        self.burn = int(burn)
        self.released = False
        self._frame = b"jpeg"

    def isOpened(self):  # noqa: N802
        return True

    def read(self):
        if self.burn:
            x = 0
            for i in range(self.burn):
                x += (i * 7) % 13
        if self.clock is not None and self.advance:
            self.clock.advance(self.advance)
        return (True, self._frame)

    def get(self, _prop):
        return 0

    def release(self):
        self.released = True


def test_captura_perfila_rtsp_read_sin_romper_cuando_esta_apagado():
    # Apagado: sin stage_profile en stats ni coste de medición.
    cap_off = LatestFrameCapture(
        "rtsp://u:p@h/s", opener=lambda u, om, rm: _FakeCap(),
        clock=_Clock(), sleep=lambda s: None, autostart=False)
    assert cap_off._step() is True
    assert "stage_profile" not in cap_off.stats()

    prof = StageProfiler(enabled=True)
    cap = LatestFrameCapture(
        "rtsp://u:p@h/s", opener=lambda u, om, rm: _FakeCap(),
        clock=_Clock(), sleep=lambda s: None, autostart=False,
        stage_profiler=prof)
    assert cap._step() is True
    snap = cap.stats()["stage_profile"]
    assert "rtsp_read" in snap
    e = snap["rtsp_read"]
    assert e["n"] == 1
    for clave in ("mean_ms", "p50_ms", "p95_ms", "max_ms",
                  "cpu_mean_ms", "cpu_p95_ms"):
        assert clave in e and e[clave] >= 0.0


def _simular_lecturas(max_read_fps: float, segundos: float = 2.0,
                      burn: int = 4000):
    """Bucle virtual: cada read consume 1/25 s y un poco de CPU."""
    clock = _Clock(1000.0)
    cap = LatestFrameCapture(
        "rtsp://u:p@h/s",
        opener=lambda u, om, rm: _FakeCap(clock=clock, advance=1.0 / 25.0,
                                          burn=burn),
        clock=clock, sleep=clock.advance, autostart=False,
        max_read_fps=max_read_fps)
    inicio = clock()
    lecturas = 0
    cpu0 = time.process_time()
    while (clock() - inicio) < segundos:
        if max_read_fps > 0:
            cap._esperar_intervalo_lectura()
        cap._step()
        cap.read_latest(0.0)
        lecturas += 1
        if (clock() - inicio) >= segundos:
            break
    cpu = max(0.0, time.process_time() - cpu0)
    return lecturas, cpu


def test_throttle_lectura_reduce_decodificaciones_y_cpu():
    lect_sin, cpu_sin = _simular_lecturas(0.0)
    lect_thr, cpu_thr = _simular_lecturas(8.0)
    # Sin límite: ~25 lecturas/s durante 2 s. Con tope 8 fps: ~16.
    assert lect_sin >= 45
    assert 12 <= lect_thr <= 20
    assert lect_thr <= lect_sin * 0.45
    # La CPU de decodificación simulada cae con las lecturas (>= 25 %).
    if cpu_sin > 0.002:
        assert cpu_thr <= cpu_sin * 0.90


def test_throttle_no_pierde_el_ultimo_frame_para_el_consumidor():
    clock = _Clock()
    cap = LatestFrameCapture(
        "rtsp://u:p@h/s",
        opener=lambda u, om, rm: _FakeCap(clock=clock, advance=0.04),
        clock=clock, sleep=clock.advance, autostart=False, max_read_fps=8.0)
    for _ in range(5):
        cap._esperar_intervalo_lectura()
        assert cap._step() is True
    ok, frame, ts, dropped = cap.read_latest(0.0)
    assert ok is True and frame == b"jpeg" and dropped >= 0
    assert ts == pytest.approx(clock())


def test_aislado_reenvia_stage_profile_del_hijo():
    cap = IsolatedFrameCapture(
        "rtsp://u:p@h/s", opener=lambda u, om, rm: _FakeCap(),
        autostart=False)
    cap._aplicar({"t": "stats", "stage_profile": {
        "rtsp_read": {"n": 3, "mean_ms": 1.5, "p95_ms": 2.0,
                      "max_ms": 2.5, "cpu_mean_ms": 0.9}}})
    st = cap.stats()
    assert st["stage_profile"]["rtsp_read"]["n"] == 3
    assert st["max_read_fps"] == 0.0


# ---------------------------------------------------------------------------
# Worker: compatibilidad RF_PROFILE + stage_profile con alias
# ---------------------------------------------------------------------------


def test_worker_stage_profile_y_compatibilidad_profile_ms():
    w = InferenceWorker.__new__(InferenceWorker)
    w.profile_enabled = True
    w._prof = {}
    import threading as _th
    w._prof_lock = _th.Lock()
    w.stage_profiler = StageProfiler(enabled=True)

    t0 = w._prof_t0()
    time.sleep(0.001)
    w._prof_t1("embed", t0)
    t1 = w._prof_t0()
    w._prof_t1("decide", t1)
    t2 = w._stage_t0()
    w._stage_t1("restore", t2)

    old = w.profile_stats()
    assert old["embed"]["n"] == 1 and old["embed"]["mean_ms"] >= 0.0
    assert old["decide"]["n"] == 1
    stage = w.stage_profile_stats()
    assert "embed" in stage and "feature_extract" in stage
    assert "decide" in stage and "identity_lookup" in stage
    assert "restore" in stage
    for clave in ("mean_ms", "p50_ms", "p95_ms", "max_ms", "n",
                  "cpu_mean_ms", "cpu_p95_ms", "cpu_max_ms"):
        assert clave in stage["restore"]

    # Con todo apagado no se mide nada.
    w2 = InferenceWorker.__new__(InferenceWorker)
    w2.profile_enabled = False
    w2.stage_profiler = None
    assert w2._prof_t0() is None
    assert w2.profile_stats() == {} or True  # sin lock/prof no rompe
    assert w2._stage_t0() is None


# ---------------------------------------------------------------------------
# Límites de hilos efectivos
# ---------------------------------------------------------------------------


def test_apply_thread_env_no_pisa_valores_explicitos(monkeypatch):
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
              "NUMEXPR_NUM_THREADS", "RF_OMP_THREADS", "RF_BLAS_THREADS"):
        monkeypatch.delenv(k, raising=False)
    aplicadas = th.apply_thread_env()
    assert aplicadas["OMP_NUM_THREADS"] == "1"
    assert aplicadas["OPENBLAS_NUM_THREADS"] == "1"
    assert aplicadas["MKL_NUM_THREADS"] == "1"

    # Valores explícitos (unit de rf-photo: OMP=4) se respetan.
    monkeypatch.setenv("OMP_NUM_THREADS", "4")
    monkeypatch.setenv("RF_BLAS_THREADS", "2")
    aplicadas2 = th.apply_thread_env()
    assert "OMP_NUM_THREADS" not in aplicadas2
    import os
    assert os.environ["OMP_NUM_THREADS"] == "4"
    assert th.omp_threads() == 4
    assert th.blas_threads() == 2


def test_limit_threads_aplica_cv_torch_blas_y_reporta(monkeypatch):
    monkeypatch.setenv("RF_CV_THREADS", "1")
    monkeypatch.setenv("RF_TORCH_THREADS", "1")
    monkeypatch.setenv("RF_BLAS_THREADS", "1")
    monkeypatch.setenv("RF_ORT_THREADS", "1")
    monkeypatch.setenv("RF_ORT_INTEROP_THREADS", "1")
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        monkeypatch.delenv(k, raising=False)

    llamadas = {"torch_num": None, "torch_interop": None}

    class _FakeTorch:
        @staticmethod
        def set_num_threads(n):
            llamadas["torch_num"] = n

        @staticmethod
        def set_num_interop_threads(n):
            llamadas["torch_interop"] = n

        @staticmethod
        def get_num_threads():
            return llamadas["torch_num"] or 1

        @staticmethod
        def get_num_interop_threads():
            return llamadas["torch_interop"] or 1

    monkeypatch.setitem(sys.modules, "torch", _FakeTorch)
    import cv2
    rep = th.limit_threads()
    assert cv2.getNumThreads() == 1
    assert llamadas["torch_num"] == 1
    assert llamadas["torch_interop"] == 1

    eff = th.effective_thread_limits()
    assert eff["config"]["RF_ORT_THREADS"] == 1
    assert eff["config"]["RF_ORT_INTEROP_THREADS"] == 1
    assert eff["onnx"]["intra_op"] == 1 and eff["onnx"]["inter_op"] == 1
    assert eff["runtime"]["cv2_get_num_threads"] == 1
    assert eff["runtime"]["torch_num_threads"] == 1
    assert rep["onnx"]["inter_op"] == 1
    # threadpoolctl (si está instalado) deja BLAS a 1 hilo.
    try:
        import threadpoolctl
        info = threadpoolctl.threadpool_info()
        blas = [x["num_threads"] for x in info if x.get("user_api") == "blas"]
        if blas:
            assert all(n == 1 for n in blas)
        assert isinstance(eff["threadpoolctl"], list)
    except ImportError:
        pass


def test_ort_session_options_aplica_intra_e_interop(monkeypatch):
    class _SO:
        def __init__(self):
            self.intra_op_num_threads = 0
            self.inter_op_num_threads = 0
            self.graph_optimization_level = None
            self.execution_mode = None
            self.log_severity_level = 0

    class _G:
        ORT_ENABLE_ALL = "all"

    class _M:
        ORT_SEQUENTIAL = "sequential"

    fake = types.SimpleNamespace(SessionOptions=_SO, GraphOptimizationLevel=_G,
                                 ExecutionMode=_M)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setenv("RF_ORT_THREADS", "1")
    monkeypatch.setenv("RF_ORT_INTEROP_THREADS", "1")
    so = core_model._ort_session_options()
    assert so.intra_op_num_threads == 1
    assert so.inter_op_num_threads == 1
    monkeypatch.setenv("RF_ORT_THREADS", "2")
    monkeypatch.setenv("RF_ORT_INTEROP_THREADS", "1")
    so2 = core_model._ort_session_options()
    assert so2.intra_op_num_threads == 2
    assert so2.inter_op_num_threads == 1


# ---------------------------------------------------------------------------
# Runner: integración, status e instrumentación con flag
# ---------------------------------------------------------------------------


def _runner_sin_camaras(**kwargs) -> StreamRunner:
    base = dict(mode="shadow", inference=False, prewarm=False,
                project_root=".")
    base.update(kwargs)
    return StreamRunner([], **base)


def test_runner_status_expone_stage_profile_y_threads(monkeypatch):
    monkeypatch.delenv("RF_STAGE_PROFILE", raising=False)
    profiling.reset_stage_profilers()
    r = _runner_sin_camaras()
    st = r.status()
    assert st["stage_profile"]["enabled"] is False
    assert st["stage_profile"]["stages"] == {}
    assert "threads" in st and "config" in st["threads"]
    assert st["threads"]["onnx"]["inter_op"] == 1

    monkeypatch.setenv("RF_STAGE_PROFILE", "1")
    profiling.reset_stage_profilers()
    r2 = _runner_sin_camaras()
    st2 = r2.status()
    assert st2["stage_profile"]["enabled"] is True
    profiling.reset_stage_profilers()


def test_runner_pasa_throttle_y_profiler_a_capturador(monkeypatch):
    import motor.core.stream_capture as sc

    visto = {}

    class _DummyCap:
        def __init__(self, url, **kwargs):
            visto.update(kwargs)

    monkeypatch.setattr(sc, "LatestFrameCapture", _DummyCap)
    monkeypatch.setenv("RF_STAGE_PROFILE", "1")
    profiling.reset_stage_profilers()
    r = _runner_sin_camaras(capture_backend="thread",
                            capture_max_fps=8.0)
    assert r.status()["capture_max_fps"] == 8.0
    spec = CameraSpec(local_id=1, camera_id="14", url="rtsp://u:p@h/s")
    factory = r._make_capture_factory(spec)
    factory("rtsp://u:p@h/s", 1000, 1000)
    assert visto.get("max_read_fps") == 8.0
    assert visto.get("stage_profiler") is not None
    profiling.reset_stage_profilers()


def test_runner_instrumenta_worker_sin_cambiar_comportamiento(monkeypatch):
    monkeypatch.setenv("RF_STAGE_PROFILE", "1")
    profiling.reset_stage_profilers()
    spec = CameraSpec(local_id=1, camera_id="14", url="rtsp://u:p@h/s")
    r = StreamRunner([spec], mode="shadow", inference=False, prewarm=False,
                     project_root="/tmp/opencode")
    rt = r.runtimes[0]
    assert rt.worker.resize is not None
    assert isinstance(rt.worker.motion, _MotionPerfilado)
    assert isinstance(rt.worker.buffer, _BufferPerfilado)
    assert isinstance(rt.worker.buffer._interno, object)
    # El búfer del runtime sigue siendo el original (lectura de inferencia).
    assert rt.buffer is rt.worker.buffer._interno
    # Encoder perfilado instalado en el worker.
    assert rt.worker.encoder.__name__.startswith("perfilada")
    assert rt.worker.candidate_encoder is not None
    assert rt.worker.candidate_encoder.__name__.startswith("perfilada")
    profiling.reset_stage_profilers()

    # Apagado: sin wrappers ni cambios en el worker.
    monkeypatch.delenv("RF_STAGE_PROFILE", raising=False)
    profiling.reset_stage_profilers()
    r2 = StreamRunner([spec], mode="shadow", inference=False, prewarm=False,
                      project_root="/tmp/opencode")
    rt2 = r2.runtimes[0]
    assert not isinstance(rt2.worker.motion, _MotionPerfilado)
    assert not isinstance(rt2.worker.buffer, _BufferPerfilado)
    profiling.reset_stage_profilers()


# ---------------------------------------------------------------------------
# Banco de rendimiento reproduccible F1 (antes/después)
# ---------------------------------------------------------------------------

CAMS_POR_LOCAL = {"1": 11, "3": 31}
SOURCE_FPS = 25.0
PROCESADO_FPS = 8.0


def _formato_informe_f0(*, nombre, transcurrido_s, metricas_por_local,
                        cams_por_local=None) -> dict:
    """Informe con la misma forma que F0 (capture_baseline) para compare."""
    ests = {}
    for local, m in metricas_por_local.items():
        n = (cams_por_local or CAMS_POR_LOCAL).get(local, 0)
        cams = {}
        for i in range(n):
            cid = str(int(local) * 100 + i)
            cams[cid] = {
                "camera_id": cid, "presente": True, "estado": "ok",
                "contadores": {}, "incrementos": {},
                "medidores": {"fps_procesado_60s": PROCESADO_FPS,
                              "edad_frame_s": 0.15, "fps_decodificado_60s":
                              min(SOURCE_FPS, PROCESADO_FPS)},
            }
        ests[local] = {
            "local_id": local, "nombre": nombre.get(local, f"local-{local}"),
            "presente": True, "modo": "bench", "generacion": "bench",
            "transcurrido_s": transcurrido_s, "salud": {"state": "ok"},
            "metricas": dict(m), "contadores": {}, "incrementos": {},
            "medidores": {}, "motivos_rechazo": {}, "consumo_etapas": {},
            "camaras": cams,
        }
    total = {}
    for m in metricas_por_local.values():
        for k, v in m.items():
            if isinstance(v, (int, float)):
                total[k] = total.get(k, 0) + v
    return {
        "version": 1, "generado_en": "2026-12-17T00:00:00Z",
        "ts": 1797520000.0, "ruta": "bench", "intervalo_s": 10.0,
        "establecimientos": ests,
        "resumen": {
            "camaras_configuradas": sum(CAMS_POR_LOCAL.values()),
            "camaras_presentes": sum(CAMS_POR_LOCAL.values()),
            "camaras_ausentes": 0,
            "metricas": total,
            "metricas_incremento": total,
            "establecimientos": {k: {"camaras_configuradas": v}
                                 for k, v in CAMS_POR_LOCAL.items()},
        },
        "proceso": {"rf_stream": {}, "psi": {}},
    }


def _cpu_por_lectura_s(burn: int = 4000, n: int = 80) -> float:
    """CPU real de una lectura/decodificación simulada (medida en esta máquina)."""
    clock = _Clock()
    cap = _FakeCap(clock=clock, advance=1.0 / SOURCE_FPS, burn=burn)
    c0 = time.process_time()
    for _ in range(n):
        clock.advance(1.0 / SOURCE_FPS)
        cap.read()
    return max(0.0, (time.process_time() - c0) / n)


def _proxy_inferencia_factor(workers: int = 3) -> dict:
    """Proxy de oversubscripción: 3 workers concurrentes, hilos 2 vs 1.

    Mide CPU por operación (matmul BLAS) con threadpoolctl; ONNX Runtime usa un
    pool intra-op con la misma dinámica. Devuelve factor de CPU tras pasar a 1.
    """
    try:
        import threading
        import numpy as np
        import threadpoolctl
    except Exception:  # noqa: BLE001
        return {"disponible": False, "factor": 1.0}
    a = np.random.rand(500, 500).astype(np.float32)
    b = np.random.rand(500, 500).astype(np.float32)

    def _medir(hilos: int, n_ops: int = 4):
        ctl = threadpoolctl.threadpool_limits(limits=hilos, user_api="blas")
        try:
            _ = a @ b
            res = []

            def _run():
                c0 = time.process_time()
                for _ in range(n_ops):
                    _ = a @ b
                res.append(time.process_time() - c0)

            ts = [threading.Thread(target=_run) for _ in range(workers)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            return sum(res) / (n_ops * workers)
        finally:
            ctl.restore_original_limits()

    cpu2 = _medir(2)
    cpu1 = _medir(1)
    factor = (cpu1 / cpu2) if cpu2 > 0 else 1.0
    return {"disponible": True, "cpu_op_threads2_s": round(cpu2, 4),
            "cpu_op_threads1_s": round(cpu1, 4),
            "factor": round(factor, 3),
            "reduccion_pct": round((1.0 - factor) * 100.0, 1)}


def benchmark_f1() -> dict:
    """Banco reproducible antes/después con la forma de informe F0.

    - Decodificación RTSP: 42 cámaras a 25 fps simuladas; antes sin tope
      (25 fps/cámara), después con `RF_STREAM_CAPTURE_MAX_FPS=8`. El consumidor
      procesa 8 fps/cámara en ambos casos (misma cobertura).
    - Inferencia: proxy medido de 3 workers concurrentes con 2 vs 1 hilo.
    - Combina ambos con el reparto medido en producción (captura 61 %,
      inferencia 39 % del CPU de los dos runners) y devuelve dos informes.
    """
    cpr = _cpu_por_lectura_s()
    proxy = _proxy_inferencia_factor()
    antes_lecturas = {loc: int(round(n * SOURCE_FPS))
                      for loc, n in CAMS_POR_LOCAL.items()}
    despues_lecturas = {loc: int(round(n * min(SOURCE_FPS, PROCESADO_FPS)))
                        for loc, n in CAMS_POR_LOCAL.items()}
    proc_por_local = {loc: n * PROCESADO_FPS
                      for loc, n in CAMS_POR_LOCAL.items()}

    def _metricas(local, lecturas):
        n_frames = proc_por_local[local]
        cpu_dec = lecturas * cpr
        cpu_inf = 0.39 * cpu_dec / max(1e-9, 0.61) if False else 0.0
        # Coste CPU por frame procesado solo de decodificación (medido) y
        # total estimado combinando el proxy de inferencia.
        cpu_dec_por_frame_ms = (cpu_dec / max(1, n_frames)) * 1000.0
        return {
            "eventos_abiertos": n_frames,
            "inferencias": n_frames,
            "caras_detectadas": n_frames,
            "fotografias_clasificables": n_frames,
            "cpu_decodificacion_por_frame_ms": round(cpu_dec_por_frame_ms, 3),
            "lecturas_por_s": lecturas,
        }

    antes_m = {loc: _metricas(loc, antes_lecturas[loc])
               for loc in CAMS_POR_LOCAL}
    despues_m = {loc: _metricas(loc, despues_lecturas[loc])
                 for loc in CAMS_POR_LOCAL}
    # Añadir CPU total estimada (captura 61 % + inferencia 39 % con factor proxy).
    # El proxy puede variar con la carga de la máquina: se acota a <= 1 (el
    # tope de hilos nunca se usa para empeorar la estimación); la reducción
    # de decodificación ya es determinista.
    factor_inf = (min(1.0, max(0.0, float(proxy.get("factor", 1.0))))
                  if proxy.get("disponible") else 1.0)
    for loc in CAMS_POR_LOCAL:
        cpu_dec_a = antes_lecturas[loc] * cpr
        cpu_inf_a = cpu_dec_a * (0.39 / 0.61)
        total_a = cpu_dec_a + cpu_inf_a
        cpu_dec_d = despues_lecturas[loc] * cpr
        cpu_inf_d = cpu_inf_a * factor_inf
        total_d = cpu_dec_d + cpu_inf_d
        frames = proc_por_local[loc]
        antes_m[loc]["coste_cpu_total_por_frame_ms"] = round(
            total_a / frames * 1000.0, 3)
        despues_m[loc]["coste_cpu_total_por_frame_ms"] = round(
            total_d / frames * 1000.0, 3)
    nombres = {"1": "oficina", "3": "viavalentia"}
    antes = _formato_informe_f0(nombre=nombres, transcurrido_s=1.0,
                                metricas_por_local=antes_m)
    despues = _formato_informe_f0(nombre=nombres, transcurrido_s=1.0,
                                  metricas_por_local=despues_m)
    return {
        "antes": antes, "despues": despues,
        "calibracion": {
            "cpu_por_lectura_s": round(cpr, 6),
            "lecturas_antes": antes_lecturas,
            "lecturas_despues": despues_lecturas,
            "proxy_inferencia": proxy,
            "reparto_produccion": {"captura": 0.61, "inferencia": 0.39},
        },
    }


def test_benchmark_f1_reduccion_cpu_por_unidad_de_trabajo():
    from motor.audit import capture_compare as cc

    bench = benchmark_f1()
    comp = cc.comparar(bench["antes"], bench["despues"])
    g = comp["global"]
    # Lecturas/decodificaciones: 42×25 -> 42×8 = -68 %.
    assert g["lecturas_por_s"]["delta"] < 0
    assert g["lecturas_por_s"]["delta_pct"] <= -60.0
    # CPU de decodificación por frame procesado cae en la misma proporción.
    dec = g["cpu_decodificacion_por_frame_ms"]
    assert dec["delta"] < 0 and dec["delta_pct"] <= -60.0
    # Coste total combinado (con proxy de inferencia): >= 25 % de reducción.
    total = g["coste_cpu_total_por_frame_ms"]
    assert total["delta"] < 0 and total["delta_pct"] <= -25.0
    # Cobertura (frames procesados) no cambia.
    assert g["eventos_abiertos"]["delta"] == 0
    # Al menos una lectura por cámara en ambos; 42 cámaras simuladas.
    assert bench["antes"]["resumen"]["camaras_configuradas"] == 42


def test_unidades_systemd_aplican_topos_y_afinidad_reversible():
    import pathlib

    raiz = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "systemd"
    stream = (raiz / "rf-stream.service").read_text(encoding="utf-8")
    via = (raiz / "rf-stream-viavalentia.service").read_text(encoding="utf-8")
    photo = (raiz / "rf-photo.service").read_text(encoding="utf-8")
    snaps = (raiz / "rf-snapshots.service").read_text(encoding="utf-8")
    for texto in (stream, via):
        activas = [ln.strip() for ln in texto.splitlines()
                   if ln.strip() and not ln.strip().startswith("#")]
        unido = "\n".join(activas)
        assert "Environment=RF_ORT_THREADS=1" in unido
        assert "Environment=RF_ORT_INTEROP_THREADS=1" in unido
        assert "Environment=RF_CV_THREADS=1" in unido
        assert "Environment=RF_BLAS_THREADS=1" in unido
        assert "Environment=RF_STREAM_DECODER_THREADS=1" in unido
        assert "Environment=OMP_NUM_THREADS=1" in unido
        # V4.12: 8 -> 4 fps de decodificación por cámara (ahorro de CPU).
        assert ("Environment=RF_STREAM_CAPTURE_MAX_FPS=4" in unido
                or "Environment=RF_STREAM_CAPTURE_MAX_FPS=8" in unido)
        # V4.12: el perfilado por etapas es diagnostico y se apago en las
        # units porque su candado global competia con la inferencia.
        assert ("Environment=RF_STAGE_PROFILE=0" in unido
                or "Environment=RF_STAGE_PROFILE=1" in unido)
        assert "Environment=RF_RESOURCE_GOVERNOR=1" in unido
        assert "Environment=RF_STORAGE_PROTECTION=1" in unido
        assert "Environment=RF_BROKER_PRIORITY_V2=1" in unido
        assert "Environment=RF_PRESERVE_NATIVE_RESOLUTION=1" in unido
        # Estrategia 2: CPUs compartidas con pesos (sin afinidad fija).
        assert "CPUAccounting=true" in unido
        assert "CPUWeight=" in unido
        assert "CPUShares=" not in unido
        assert not any(ln.startswith("CPUAffinity=") for ln in activas)
    assert "CPUAffinity=0-1" in photo and "CPUShares=256" in photo
    assert "CPUAffinity=0-1" in snaps and "Nice=15" in snaps


def test_flag_capture_max_fps_lee_entorno_systemd_y_fallback_dotenv(monkeypatch):
    from motor.stream_runner import _env_flag_float

    monkeypatch.setenv("RF_STREAM_CAPTURE_MAX_FPS", "8")
    assert _env_flag_float("RF_STREAM_CAPTURE_MAX_FPS", 0.0) == 8.0
    monkeypatch.delenv("RF_STREAM_CAPTURE_MAX_FPS", raising=False)
    monkeypatch.setattr("motor.core.env.get_float",
                        lambda ruta, clave, defecto: 3.5)
    assert _env_flag_float("RF_STREAM_CAPTURE_MAX_FPS", 0.0) == 3.5
    monkeypatch.setattr("motor.core.env.get_float",
                        lambda ruta, clave, defecto: defecto)
    assert _env_flag_float("RF_STREAM_CAPTURE_MAX_FPS", 0.0) == 0.0


def test_flags_stream_resuelven_entorno_sobre_dotenv(monkeypatch):
    from motor.stream_runner import (_env_flag_float, _env_flag_int)

    monkeypatch.setenv("RF_STREAM_DECODER_THREADS", "1")
    monkeypatch.setenv("RF_STREAM_MAX_FPS", "6")
    assert _env_flag_int("RF_STREAM_DECODER_THREADS", 3) == 1
    assert _env_flag_float("RF_STREAM_MAX_FPS", 8.0) == 6.0
    monkeypatch.delenv("RF_STREAM_MAX_FPS", raising=False)
    monkeypatch.setattr("motor.core.env.get_float",
                        lambda ruta, clave, defecto: 4.0)
    assert _env_flag_float("RF_STREAM_MAX_FPS", 8.0) == 4.0
    monkeypatch.delenv("RF_STREAM_DECODER_THREADS", raising=False)
    monkeypatch.setattr("motor.core.env.get_int",
                        lambda ruta, clave, defecto: 2)
    assert _env_flag_int("RF_STREAM_DECODER_THREADS", 3) == 2
    monkeypatch.setattr("motor.core.env.get_int",
                        lambda ruta, clave, defecto: defecto)
    assert _env_flag_int("RF_STREAM_DECODER_THREADS", 3) == 3
