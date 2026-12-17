"""Tests V3/F6 — disparo adaptativo, movimiento sutil, FPS adaptativos y
muestreo de seguridad (sin cámara: escenas sintéticas).

Cubre los escenarios de aceptación:
- persona cruzando en < 1 s; persona lenta; persona lejana; persona que se detiene;
- cambios bruscos de iluminación; sombras/ruido recurrente; escena sin personas;
- cobertura mejorada sin multiplicar eventos falsos (> 10 %);
- FPS adaptativos por estado (procesamiento, no adquisición);
- muestreo de seguridad repartido temporalmente y condicionado al presupuesto;
- integración con CameraWorker y compatibilidad con el detector clásico.
"""
from __future__ import annotations

import numpy as np
import pytest

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.motion import MotionConfig, MotionDetector
from motor.core.stream_buffer import StreamRingBuffer
from motor.core.stream_sampling import (AdaptiveFpsController,
                                        AdaptiveFpsPolicy,
                                        AdaptiveMotionConfig,
                                        AdaptiveMotionDetector,
                                        adaptive_fps_enabled, envolver,
                                        motion_adaptive_enabled,
                                        seguridad_interval_s)
from motor.stream_camera_worker import CameraWorker

W, H = 480, 360
FPS = 10.0


# ---------------------------------------------------------------- escenas ---

def _fondo(bg=40, w=W, h=H):
    return np.full((h, w, 3), int(bg), dtype=np.uint8)


def _rect(frame, x, y, rw, rh, valor=230):
    f = frame.copy()
    f[max(0, y):y + rh, max(0, x):x + rw] = int(valor)
    return f


def _cruzar(x0, x1, y, rw, rh, n, bg=40, w=W, h=H):
    """n frames con un rectángulo desplazándose de x0 a x1."""
    out = []
    for i in range(n):
        x = int(round(x0 + (x1 - x0) * (i / max(1, n - 1))))
        out.append(_rect(_fondo(bg, w, h), x, y, rw, rh))
    return out


def _cfg(base=None, **kw):
    """Config adaptativa para los tests (rejilla 3x3, blur suave)."""
    defecto = dict(blur=5, threshold=21, dilate=2, dontCare=220,
                   frames_a_analizar=20, frames_con_movimiento=12,
                   grid_rows=3, grid_cols=3, region_umbral=0.004,
                   acum_alpha=0.3, acum_umbral=0.03, persist_frames=3,
                   luma_salto_max=35.0)
    defecto.update(kw)
    if base is not None:
        defecto.setdefault("threshold", base.threshold)
        defecto.setdefault("blur", base.blur)
        defecto.setdefault("dontCare", base.dontCare)
        defecto.setdefault("frames_a_analizar", base.frames_a_analizar)
        defecto.setdefault("frames_con_movimiento",
                           base.frames_con_movimiento)
    return AdaptiveMotionConfig(**defecto)


def _correr(det, frames, fps=FPS):
    """Alimenta frames al detector; devuelve [(t, motion, hay)]."""
    salida = []
    for i, f in enumerate(frames):
        m, hay = det.process(f)
        salida.append((i / fps, m, hay))
    return salida


def _eventos(secuencia):
    """Nº de transiciones a motion==1 (eventos abiertos por movimiento)."""
    n = 0
    prev = 0
    for _t, m, _hay in secuencia:
        if m == 1 and prev != 1:
            n += 1
        prev = m if m is not None else 0
    return n


# ------------------------------------------------- 6.2 señales adaptativas ---

def test_primer_frame_inicializa_y_api_compatible():
    det = AdaptiveMotionDetector(_cfg())
    m, hay = det.process(_fondo())
    assert m is None and hay is False
    assert det.hay_ahora() is False
    assert det.last_bbox_norm is None
    det.set_boost(True)
    assert det.boost is True


def test_persona_lejana_lenta_se_detecta_por_persistencia():
    """Rectángulo pequeño (180 px² < dontCare 220) lento: el clásico no ve,
    el adaptativo sí (señal débil persistente en su región)."""
    frames = _cruzar(40, 88, 30, 6, 8, n=25)  # lejana (6x8 px) y lenta (2 px)
    base = MotionDetector(MotionConfig(
        segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=220,
        threshold=21, blur=5, dilate=2))
    base_m = [m for _t, m, _h in _correr(base, frames)]
    assert 1 not in base_m            # línea base no lo detecta

    det = AdaptiveMotionDetector(_cfg(zona_sensibilidad=None))
    salida = _correr(det, frames)
    assert any(m == 1 for _t, m, _h in salida)
    assert det.contadores["persistente"] >= 1
    assert det.ultimo_motivo in ("persistente", "acumulacion", "clasico")
    # BBox de la zona activa (arriba)
    assert det.last_bbox_norm is not None
    assert det.last_bbox_norm[1] < 0.5


def test_persona_cruzando_en_menos_de_un_segundo():
    """Cruce rápido (10 frames a 10 fps = 0.9 s) con figura grande."""
    frames = _cruzar(10, 400, 120, 46, 140, n=10)
    det = AdaptiveMotionDetector(_cfg())
    salida = _correr(det, frames)
    t_primer = next(t for t, m, _h in salida if m == 1)
    assert t_primer < 1.0
    assert det.contadores["clasico"] >= 1


def test_persona_lenta_y_que_se_detiene_deja_de_disparar():
    frames = _cruzar(60, 130, 140, 30, 70, n=8)     # avanza lento
    detenido = _rect(_fondo(), 130, 140, 30, 70)
    frames += [detenido] * 12                     # se detiene
    det = AdaptiveMotionDetector(_cfg())
    salida = _correr(det, frames)
    assert any(m == 1 for _t, m, _h in salida[:8])
    # Al detenerse no vuelve a haber disparo (la señal desaparece: la persona
    # quieta no es diferencia entre frames).
    assert all(m != 1 for _t, m, _h in salida[-6:])


def test_iluminacion_brusca_no_dispara_al_adaptativo():
    frames = [_fondo(40)] * 6 + [_fondo(120)] * 4 + [_fondo(40)] * 4
    base = MotionDetector(MotionConfig(
        segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=220,
        threshold=21, blur=5, dilate=2))
    base_m = [m for _t, m, _h in _correr(base, frames)]
    assert 1 in base_m                # el clásico sí se dispara con el cambio

    det = AdaptiveMotionDetector(_cfg())
    salida = _correr(det, frames)
    assert all(m != 1 for _t, m, _h in salida)
    assert det.contadores["iluminacion"] >= 1


def test_sombra_o_ruido_recurrente_no_dispara():
    """Parche pequeño parpadeando cada frame: ruido recurrente suprimido."""
    frames = []
    for i in range(30):
        f = _fondo(40)
        if i % 2 == 0:
            f = _rect(f, 100, 100, 6, 10)
        frames.append(f)
    det = AdaptiveMotionDetector(_cfg(ruido_min_cambios=3,
                                      persist_frames=3))
    salida = _correr(det, frames)
    assert all(m != 1 for _t, m, _h in salida)
    assert det.contadores["ruido"] >= 1


def test_escena_vacia_sin_personas_no_dispara():
    det = AdaptiveMotionDetector(_cfg())
    salida = _correr(det, [_fondo(60)] * 40)
    assert all(m != 1 for _t, m, _h in salida)
    assert det.contadores["clasico"] == 0


def test_sensibilidad_por_zona():
    """Mismo objeto y velocidad: dispara arriba (sensible), abajo no."""
    sens = (1.6, 1.6, 1.6,
            1.0, 1.0, 1.0,
            0.05, 0.05, 0.05)
    arriba = _cruzar(60, 82, 20, 8, 8, n=12)     # fila superior (lejana)
    medio = _cruzar(60, 82, 140, 8, 8, n=12)
    abajo = _cruzar(60, 82, 280, 8, 8, n=12)
    det_a = AdaptiveMotionDetector(_cfg(zona_sensibilidad=sens))
    assert any(m == 1 for _t, m, _h in _correr(det_a, arriba))
    assert det_a.contadores["clasico"] >= 1
    det_m = AdaptiveMotionDetector(_cfg(zona_sensibilidad=sens))
    assert any(m == 1 for _t, m, _h in _correr(det_m, medio))
    assert det_m.contadores["persistente"] >= 1
    det_b = AdaptiveMotionDetector(_cfg(zona_sensibilidad=sens))
    salida_b = _correr(det_b, abajo)
    # Abajo la sensibilidad es muy baja (0.05): ni clásico ni señales débiles.
    assert all(m != 1 for _t, m, _h in salida_b)


def test_acumulacion_temporal_de_cambios_debiles():
    """Pulsos breves repetidos en la misma zona: la EMA acumula y dispara."""
    # Objeto moviéndose muy despacio dentro de la misma región (sin llegar al
    # área del clásico): la EMA de la fracción activa se acumula hasta disparar.
    frames = _cruzar(60, 130, 140, 18, 18, n=14)
    det = AdaptiveMotionDetector(_cfg(dontCare=1000, acum_alpha=0.3,
                                      acum_umbral=0.02, persist_frames=99))
    salida = _correr(det, frames)
    assert any(m == 1 for _t, m, _h in salida)
    assert det.contadores["acumulacion"] >= 1
    assert det.contadores["clasico"] == 0


def test_bbox_y_contadores_expuestos():
    det = AdaptiveMotionDetector(_cfg())
    _correr(det, _cruzar(100, 300, 140, 50, 120, n=8))
    assert det.contadores["frames"] >= 8
    assert det.last_bbox_norm is not None
    x1, y1, x2, y2 = det.last_bbox_norm
    assert 0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0


# ------------------------- eventos falsos vs cobertura (aceptación) --------

def test_cobertura_mejorada_sin_multiplicar_eventos_falsos():
    """Escena tipo calle: sin personas hay cambio de luz + parpadeo; con
    persona lejana lenta debe haber cobertura. Falsos ≤ baseline (no +10 %)."""
    # Escena "vacía": luz que cambia dos veces + parche parpadeante.
    vacia = []
    for i in range(60):
        bg = 40 if i < 20 or i >= 30 else 110
        f = _fondo(bg)
        if i % 2 == 0:
            f = _rect(f, 200, 60, 6, 8)
        vacia.append(f)
    base = MotionDetector(MotionConfig(
        segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=220,
        threshold=21, blur=5, dilate=2))
    falsos_base = _eventos(_correr(base, vacia))
    det = AdaptiveMotionDetector(_cfg(ruido_min_cambios=3))
    falsos_adap = _eventos(_correr(det, vacia))
    assert falsos_adap <= falsos_base * 1.10

    # Escena con persona lejana y lenta: la línea base pierde, la adaptativa ve.
    persona = _cruzar(30, 78, 30, 6, 8, n=22)
    base2 = MotionDetector(MotionConfig(
        segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=220,
        threshold=21, blur=5, dilate=2))
    cobertura_base = _eventos(_correr(base2, persona))
    det2 = AdaptiveMotionDetector(_cfg())
    cobertura_adap = _eventos(_correr(det2, persona))
    assert cobertura_base == 0
    assert cobertura_adap >= 1


# ------------------------------- 6.3 FPS adaptativos ------------------------

def test_politica_fps_por_estado():
    p = AdaptiveFpsPolicy()
    assert p.fps_para("inactividad") == 1.5
    assert p.fps_para("incipiente") == 4.0
    assert p.fps_para("evento") == 7.0
    assert p.fps_para("evento_sin_rostro") == 10.0
    assert p.fps_para("rostro_ok") == 3.0
    assert 1 <= p.fps_para("desconocido") <= 2


def test_controlador_fps_omite_y_respeta_intervalos_y_cambio_de_estado():
    ctl = AdaptiveFpsController(AdaptiveFpsPolicy(), fps_max=12.0)
    assert ctl.debe_procesar(100.0, "inactividad") is True
    assert ctl.debe_procesar(100.3, "inactividad") is False
    assert ctl.debe_procesar(100.67, "inactividad") is True   # 1/1.5 ≈ 0.667
    # Cambio de estado → análisis inmediato.
    assert ctl.debe_procesar(100.68, "incipiente") is True
    assert ctl.debe_procesar(100.80, "incipiente") is False   # 1/4 = 0.25
    assert ctl.debe_procesar(100.93, "incipiente") is True
    # Evento sin rostro: hasta 10 fps (0.1 s)
    assert ctl.debe_procesar(101.0, "evento_sin_rostro") is True
    assert ctl.debe_procesar(101.05, "evento_sin_rostro") is False
    assert ctl.debe_procesar(101.10, "evento_sin_rostro") is True
    # Rostro conseguido: baja a 3 fps
    assert ctl.debe_procesar(101.2, "rostro_ok") is True
    assert ctl.debe_procesar(101.3, "rostro_ok") is False
    assert ctl.debe_procesar(101.54, "rostro_ok") is True
    st = ctl.stats()
    assert st["omitidos"] >= 3 and st["analizados"] >= 5


def test_fps_max_recorta_objetivo():
    ctl = AdaptiveFpsController(AdaptiveFpsPolicy(), fps_max=2.0)
    assert ctl.fps_objetivo("evento_sin_rostro") == 2.0
    assert ctl.fps_objetivo("inactividad") == 1.5


def test_flags_y_env_f6(monkeypatch):
    monkeypatch.delenv("RF_MOTION_ADAPTIVE", raising=False)
    monkeypatch.delenv("RF_ADAPTIVE_FPS", raising=False)
    monkeypatch.delenv("RF_MOTION_SEGURIDAD_S", raising=False)
    assert motion_adaptive_enabled() is False
    assert adaptive_fps_enabled() is False
    assert seguridad_interval_s() == 0.0
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.setenv("RF_ADAPTIVE_FPS", "1")
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "45")
    assert motion_adaptive_enabled() is True
    assert adaptive_fps_enabled() is True
    assert seguridad_interval_s() == 45.0


def test_config_desde_entorno(monkeypatch):
    monkeypatch.setenv("RF_MOTION_GRID", "2x4")
    monkeypatch.setenv("RF_MOTION_ZONA_SENS", ",".join(["1.5"] * 8))
    monkeypatch.setenv("RF_MOTION_ACUM_UMBRAL", "0.05")
    monkeypatch.setenv("RF_MOTION_PERSIST_FRAMES", "5")
    monkeypatch.setenv("RF_MOTION_LUMA_MAX", "40")
    base = MotionConfig(threshold=19, blur=15, dilate=1, dontCare=200,
                        segundos_analizar=2, fps=14, porcentaje_mov=60)
    cfg = AdaptiveMotionConfig.desde_entorno(base)
    assert (cfg.grid_rows, cfg.grid_cols) == (2, 4)
    assert cfg.n_regiones == 8
    assert cfg.sensibilidades() == tuple([1.5] * 8)
    assert cfg.acum_umbral == 0.05 and cfg.persist_frames == 5
    assert cfg.luma_salto_max == 40.0
    assert cfg.threshold == 19 and cfg.dontCare == 200
    # Sensibilidades inválidas → todas 1.0 (nunca rompe).
    cfg2 = AdaptiveMotionConfig(grid_rows=2, grid_cols=2,
                                zona_sensibilidad=(2.0,))
    assert cfg2.sensibilidades() == (1.0, 1.0, 1.0, 1.0)


# --------------------------- 6.4 muestreo de seguridad ---------------------

def test_seguridad_reparto_temporal_entre_camaras():
    ctl = AdaptiveFpsController(AdaptiveFpsPolicy())
    intervalo = 30.0
    primeras = []
    for cid in ("14", "35", "40", "17", "99"):
        t = 0.0
        disparos = []
        while t < 120.0:
            if ctl.seguridad_due(cid, t, intervalo):
                disparos.append(t)
            t += 0.2
        assert len(disparos) >= 3
        assert all(b - a >= intervalo - 0.21
                   for a, b in zip(disparos, disparos[1:]))
        primeras.append(round(disparos[0], 2))
    # Las cámaras no disparan todas en el mismo instante (reparto).
    assert len(set(primeras)) > 1
    assert ctl.stats()["seguridad_disparos"] >= 15


def test_seguridad_desactivada_con_intervalo_cero():
    ctl = AdaptiveFpsController(AdaptiveFpsPolicy())
    for t in range(0, 100, 1):
        assert ctl.seguridad_due("14", float(t), 0.0) is False


# ------------------------- integración con CameraWorker --------------------

class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, d):
        self.t += d


def _worker(clock, motion_detector, *, camera_id="17", **kw):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    emitted, closed = [], []
    w = CameraWorker(
        local_id=1, camera_id=camera_id, buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=closed.append,
        motion_detector=motion_detector,
        encoder=lambda f: b"j" * 100,
        resize=lambda f: f,
        quality_fn=lambda f: 0.0,
        clock=clock, **kw,
    )
    return w, emitted, closed


def test_worker_flag_off_no_cambia_nada(monkeypatch):
    monkeypatch.delenv("RF_MOTION_ADAPTIVE", raising=False)
    monkeypatch.delenv("RF_ADAPTIVE_FPS", raising=False)
    monkeypatch.delenv("RF_MOTION_SEGURIDAD_S", raising=False)
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5))
    w, emitted, closed = _worker(clock, mot)
    assert w.motion is mot
    assert w.motion_adaptive is None and w.adaptive_fps is None
    for _ in range(5):
        clock.advance(0.1)
        w.process_frame(_fondo())
    assert w.frames == 5 and w.fps_omitidos == 0
    assert emitted == []


def test_worker_wrap_adaptativo_y_estado(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.delenv("RF_ADAPTIVE_FPS", raising=False)
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "0")
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5, dontCare=220,
                                      segundos_analizar=2, fps=10,
                                      porcentaje_mov=60))
    w, _emitted, _closed = _worker(clock, mot)
    assert w.motion_adaptive is not None
    assert getattr(w.motion, "adaptativo", False) is True
    assert w.motion is not mot and w.motion.base is mot
    # Estado: inactividad → evento sin rostro → rostro ok
    assert w._estado_adaptativo() == "inactividad"
    w._open_event(clock())
    assert w._estado_adaptativo() == "evento_sin_rostro"
    w.mark_face_found()
    assert w._estado_adaptativo() == "rostro_ok"
    w._close_event(clock())
    w._incipiente = True
    assert w._estado_adaptativo() == "incipiente"


def test_worker_fps_adaptativo_omite_en_inactividad(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.setenv("RF_ADAPTIVE_FPS", "1")
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "0")
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5))
    w, _emitted, _closed = _worker(clock, mot, fps=12)
    assert w.adaptive_fps is not None
    # 30 frames a 10 fps = 3 s: en inactividad (1.5 fps) se analizan ~5.
    for _ in range(30):
        w.process_frame(_fondo())
        clock.advance(0.1)
    assert w.fps_omitidos > 0
    assert w.frames < 30
    assert 3 <= w.adaptive_fps.stats()["analizados"] <= 8


def test_worker_muestreo_seguridad_abre_evento_y_cuenta(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.setenv("RF_ADAPTIVE_FPS", "1")
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "2")
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5))
    w, emitted, closed = _worker(clock, mot, camera_id="40")
    # Escena estática 8 s a 10 fps → seguridad dispara al menos una vez.
    for _ in range(80):
        w.process_frame(_fondo())
        clock.advance(0.1)
    assert w.seguridad_eventos >= 1
    assert w.seguridad_candidatos >= 1
    assert any("seguridad" in c.reasons for c in emitted)
    assert any("seguridad" in ev.get("reasons", ()) for ev in closed)


def test_worker_seguridad_respeta_presupuesto(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.setenv("RF_ADAPTIVE_FPS", "1")
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "1")
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5))
    w, emitted, _closed = _worker(clock, mot, camera_id="40",
                                  presupuesto_ok=lambda: False)
    for _ in range(60):
        w.process_frame(_fondo())
        clock.advance(0.1)
    assert w.seguridad_eventos == 0
    assert emitted == []


def test_worker_detecta_persona_lejana_con_adaptativo(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.delenv("RF_ADAPTIVE_FPS", raising=False)
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "0")
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5, dontCare=220,
                                      segundos_analizar=2, fps=10,
                                      porcentaje_mov=60))
    w, emitted, _closed = _worker(clock, mot)
    for f in _cruzar(40, 200, 30, 10, 18, n=25):
        w.process_frame(f)
        clock.advance(0.1)
    assert w.events >= 1
    assert emitted, "el candidato de la persona lejana debe emitirse"


def test_envolver_devuelve_adaptativo_sin_doble_wrap():
    mot = MotionDetector(MotionConfig(blur=5))
    a = envolver(mot, camera_id="14")
    assert a.adaptativo is True and a.base is mot
    assert envolver(a, camera_id="14") is a


def test_crear_detector_en_calibracion():
    from motor.calibrar_movimiento import crear_detector
    cfg = MotionConfig(blur=5)
    assert isinstance(crear_detector(cfg), MotionDetector)
    assert isinstance(crear_detector(cfg, adaptativo=True),
                      AdaptiveMotionDetector)


def test_seguridad_independiente_de_flags_de_motor_y_fps(monkeypatch):
    """Solo el muestreo de seguridad activo: no envuelve ni omite frames."""
    monkeypatch.delenv("RF_MOTION_ADAPTIVE", raising=False)
    monkeypatch.delenv("RF_ADAPTIVE_FPS", raising=False)
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "2")
    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5))
    w, emitted, _closed = _worker(clock, mot, camera_id="17")
    assert w.motion_adaptive is None and w.motion is mot
    assert w.adaptive_fps is not None and w._fps_adaptativo_on is False
    for _ in range(80):
        w.process_frame(_fondo())
        clock.advance(0.1)
    assert w.frames == 80 and w.fps_omitidos == 0
    assert w.seguridad_eventos >= 1
    assert w.seguridad_candidatos >= 1
    assert any("seguridad" in c.reasons for c in emitted)


def test_worker_seguridad_usa_gobernador_f2(monkeypatch):
    """El hook governor de F2 se consulta con prioridad de recuperación (4)."""
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "1")
    monkeypatch.delenv("RF_ADAPTIVE_FPS", raising=False)
    monkeypatch.setenv("RF_MOTION_SEGURIDAD_S", "1")

    class _Gov:
        def __init__(self, permitido):
            self.permitido = permitido
            self.llamadas = []

        def permite_prioridad(self, p):
            self.llamadas.append(p)
            return self.permitido

    clock = _Clock()
    mot = MotionDetector(MotionConfig(blur=5))
    gov_no = _Gov(False)
    w, emitted, _closed = _worker(clock, mot, camera_id="40", governor=gov_no)
    for _ in range(40):
        w.process_frame(_fondo())
        clock.advance(0.1)
    assert w.seguridad_eventos == 0 and emitted == []
    assert gov_no.llamadas and all(p == 4 for p in gov_no.llamadas)

    clock2 = _Clock()
    gov_si = _Gov(True)
    w2, emitted2, _closed2 = _worker(clock2, mot, camera_id="40",
                                     governor=gov_si)
    for _ in range(40):
        w2.process_frame(_fondo())
        clock2.advance(0.1)
    assert w2.seguridad_eventos >= 1 and emitted2
    assert any("seguridad" in c.reasons for c in emitted2)


def test_selector_prioridad_recuperacion_por_seguridad():
    sel = CandidateSelector(SelectorConfig(bucket_ms=500, priority_v2=True))
    sel.begin_event("ev", 1, "17", 100.0)
    c0 = sel.offer(0, 100.0, reasons=("seguridad",))
    assert c0.priority == 0
    c1 = sel.offer(1, 101.0, reasons=("seguridad",))
    assert c1.priority == 1  # recuperación de persona sin rostro
