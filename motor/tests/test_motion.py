"""Tests de la detección de movimiento pura — motor/tests/test_motion.py.

Cubre motor/core/motion.py: MotionConfig (ventana/umbral), hay_movimiento y
MotionDetector (estático, movimiento, primer frame, dontCare). No requiere
cámara: frames sintéticos.

Runner:
    motor/venv/bin/python -m pytest motor/tests/test_motion.py -q
"""
from __future__ import annotations

import cv2
import numpy as np

from motor.core.motion import MotionConfig, MotionDetector, hay_movimiento


# ---------------------------------------------------------------- MotionConfig

def test_frames_a_analizar_defaults():
    cfg = MotionConfig(segundos_analizar=2, fps=14, porcentaje_mov=60)
    # 2 s x 14 fps = 28 frames en el buffer; 60% de 28 = 17 para disparar
    assert cfg.frames_a_analizar == 28
    assert cfg.frames_con_movimiento == 17


def test_frames_a_analizar_independiente_de_sensibilidad():
    # Semántica legacy preservada: el buffer se mide en frames ANALIZADOS y no
    # se divide por sensibilidad (la ventana de reloj se alarga, no se rompe).
    c1 = MotionConfig(segundos_analizar=2, fps=14, sensibilidad=1)
    c3 = MotionConfig(segundos_analizar=2, fps=14, sensibilidad=3)
    assert c1.frames_a_analizar == 28
    assert c3.frames_a_analizar == 28
    assert c1.frames_con_movimiento == 17
    assert c3.frames_con_movimiento == 17


# ------------------------------------------------------------- hay_movimiento

def test_hay_movimiento_umbral_exacto():
    assert hay_movimiento([1] * 17 + [0] * 11, 17) is True
    assert hay_movimiento([1] * 16 + [0] * 12, 17) is False


def test_hay_movimiento_con_nones():
    # Los None (buffer legacy en arranque) no cuentan como movimiento
    buf = [None] * 10 + [1] * 17 + [0] * 1
    assert hay_movimiento(buf, 17) is True


# -------------------------------------------------------------- MotionDetector

def _base(w=320, h=240):
    return np.zeros((h, w, 3), dtype=np.uint8)


def _con_rect(x, w=320, h=240, size=60):
    f = np.zeros((h, w, 3), dtype=np.uint8)
    cv2.rectangle(f, (x, 100), (x + size, 100 + size), (255, 255, 255), -1)
    return f


def test_primer_frame_inicializa_sin_movimiento():
    det = MotionDetector(MotionConfig())
    motion, hay = det.process(_base())
    assert motion is None          # primer frame: solo inicializa prevFrame
    assert hay is False


def test_escena_estatica_no_dispara():
    det = MotionDetector(MotionConfig(segundos_analizar=2, fps=10, porcentaje_mov=60))
    f = _base()
    for _ in range(40):
        motion, hay = det.process(f)
        assert motion != 1
        assert hay is False


def test_movimiento_dispara():
    det = MotionDetector(MotionConfig(
        segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=200,
        threshold=21, blur=21, dilate=2))
    # 20 frames en el buffer; 12 con movimiento -> debe disparar
    for i in range(30):
        motion, hay = det.process(_con_rect(x=(i * 5) % 200))
        if hay:
            return  # OK: disparó
    raise AssertionError("el movimiento no disparó hay_movimiento")


def test_dontcare_filtra_contorno_pequeno():
    # Rectángulo 60x60 moviéndose 10px/frame: con blur 21 + dilate 2 el contorno
    # real mide ~1.6k px². dontCare=20000 lo ignora; dontCare=1000 lo detecta.
    det_big = MotionDetector(MotionConfig(dontCare=20000, threshold=21, blur=21, dilate=2))
    det_small = MotionDetector(MotionConfig(dontCare=1000, threshold=21, blur=21, dilate=2))
    ok_big = ok_small = False
    for i in range(10):
        f = _con_rect(x=(i * 10) % 200)
        mb, _ = det_big.process(f)
        ms, _ = det_small.process(f)
        if mb == 0:
            ok_big = True
        if ms == 1:
            ok_small = True
    assert ok_big, "dontCare alto no filtró el contorno"
    assert ok_small, "dontCare bajo no detectó el contorno"


def test_hay_ahora_refleja_buffer():
    det = MotionDetector(MotionConfig(
        segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=200))
    # Tras alimentar movimiento continuo, hay_ahora() (re-lectura usada por el
    # worker al parar) debe reflejar el mismo buffer que process().
    disparo = False
    for i in range(30):
        motion, hay = det.process(_con_rect(x=(i * 5) % 200))
        if hay:
            disparo = True
            assert det.hay_ahora() is True
            break
    assert disparo


# ------------------------------------------------- Modo asedio (boost, alarmas)

def test_boost_sin_cambios_por_defecto():
    # Sin valores de boost configurados, set_boost() no altera la detección.
    cfg = MotionConfig(segundos_analizar=2, fps=10, porcentaje_mov=60, dontCare=200)
    det = MotionDetector(cfg)
    det.set_boost(True)
    disparo = False
    for i in range(30):
        motion, hay = det.process(_con_rect(x=(i * 5) % 200))
        if hay:
            disparo = True
            break
    assert disparo


def test_boost_baja_el_umbral_de_frames():
    # Config normal: hace falta 60% del buffer (12/20). Con boost
    # frames_con_movimiento_boost=1: UN frame con movimiento ya dispara.
    cfg = MotionConfig(segundos_analizar=2, fps=10, porcentaje_mov=60,
                       dontCare=200, frames_con_movimiento_boost=1)
    det = MotionDetector(cfg)
    det.set_boost(True)
    det.process(_base())  # primer frame: inicializa prevFrame
    # Un único frame con un rectángulo (contorno grande) debe disparar en boost
    motion, hay = det.process(_con_rect(x=10))
    assert motion == 1
    assert hay is True


def test_boost_baja_dontcare():
    # Rectángulo pequeño que con dontCare normal se filtra, con boost se detecta.
    def rect_pequeno(w=320, h=240, size=6):
        f = np.zeros((h, w, 3), dtype=np.uint8)
        cv2.rectangle(f, (10, 10), (10 + size, 10 + size), (255, 255, 255), -1)
        return f

    cfg = MotionConfig(dontCare=5000, threshold=21, blur=21, dilate=2,
                       dontCare_boost=50, frames_con_movimiento_boost=1)
    det = MotionDetector(cfg)
    det.process(_base())
    # Sin boost: contorno pequeño no supera dontCare=5000 -> motion 0
    motion_off, _ = det.process(rect_pequeno())
    assert motion_off == 0
    # Con boost: dontCare_boost=50 -> el cambio base->rect (o rect->base) detecta
    det.set_boost(True)
    motion_on, hay = det.process(_base())  # el rect desaparece: mismo contorno
    assert motion_on == 1
    assert hay is True


def test_boost_se_puede_desactivar():
    cfg = MotionConfig(segundos_analizar=2, fps=10, porcentaje_mov=60,
                       dontCare=200, frames_con_movimiento_boost=1)
    det = MotionDetector(cfg)
    det.set_boost(True)
    det.process(_base())
    motion_on, _ = det.process(_con_rect(x=10))
    assert motion_on == 1
    det.set_boost(False)
    # Sin boost vuelve al umbral normal: un solo frame no dispara
    det.motion_list = []
    det.process(_base())
    motion_off, hay = det.process(_con_rect(x=10))
    assert motion_off == 1          # el contorno sigue siendo grande
    assert hay is False             # pero el buffer (1 frame) no llega al 60%


# --------------------------------------------- Multicontorno (recall, Fase 1)

def _con_dos_rects(x, w=320, h=240, size=30):
    f = np.zeros((h, w, 3), dtype=np.uint8)
    cv2.rectangle(f, (x, 60), (x + size, 60 + size), (255, 255, 255), -1)
    cv2.rectangle(f, (x + 160, 150), (x + 160 + size, 150 + size), (255, 255, 255), -1)
    return f


def test_multicontorno_suma_dispara():
    # Dos objetos pequeños por separado (cada contorno < dontCare) pero cuya SUMA
    # supera dontCare_total: sin suma NO se detecta; con suma SÍ (recall).
    base = dict(dontCare=3000, threshold=25, blur=5, dilate=1)
    det_max = MotionDetector(MotionConfig(**base))
    det_sum = MotionDetector(MotionConfig(**base, dontCare_total=600, count_min_area=50))
    ok_max_filtra = False
    ok_sum_detecta = False
    for i in range(10):
        f = _con_dos_rects(x=(i * 8) % 200)
        m1, _ = det_max.process(f)
        m2, _ = det_sum.process(f)
        if m1 == 0:
            ok_max_filtra = True
        if m2 == 1:
            ok_sum_detecta = True
    assert ok_max_filtra, "sin multicontorno el contorno mayor no debería disparar"
    assert ok_sum_detecta, "la suma de contornos debería disparar el movimiento"


# ----------------------------------- BBox de movimiento (spec 34, F2)

def _rect_en(x, y, w=320, h=240, size=60):
    f = np.zeros((h, w, 3), dtype=np.uint8)
    cv2.rectangle(f, (x, y), (x + size, y + size), (255, 255, 255), -1)
    return f


def test_last_bbox_norm_sin_movimiento_es_none():
    det = MotionDetector(MotionConfig(blur=5, dilate=1, threshold=20, dontCare=50))
    det.process(_base())                  # primer frame: inicializa prevFrame
    motion, _ = det.process(_base())      # idéntico -> sin contornos
    assert motion == 0
    assert det.last_bbox_norm is None


def test_last_bbox_norm_en_la_esquina_del_movimiento():
    det = MotionDetector(MotionConfig(blur=5, dilate=1, threshold=20, dontCare=50))
    det.process(_base())                  # inicializa
    motion, _ = det.process(_rect_en(10, 10))
    assert motion == 1
    x1, y1, x2, y2 = det.last_bbox_norm
    # El rectángulo está arriba a la izquierda: la caja debe quedar ahí.
    assert x1 < 0.20 and y1 < 0.20
    assert 0.15 < x2 < 0.45 and 0.15 < y2 < 0.45
    assert all(0.0 <= v <= 1.0 for v in det.last_bbox_norm)


def test_last_bbox_norm_union_de_contornos():
    det = MotionDetector(MotionConfig(blur=5, dilate=1, threshold=20, dontCare=50))
    det.process(_base())
    f = _base()
    cv2.rectangle(f, (10, 10), (70, 70), (255, 255, 255), -1)
    cv2.rectangle(f, (240, 160), (300, 220), (255, 255, 255), -1)
    det.process(f)
    x1, y1, x2, y2 = det.last_bbox_norm
    assert x1 < 0.10 and y1 < 0.10          # incluye el de arriba-izquierda
    assert x2 > 0.75 and y2 > 0.65          # y el de abajo-derecha

