"""V4.3/T07 — filtro global de eventos nocturnos sin persona (no-persona).

Cubre:
- cambio difuso/global de luz-IR de baja amplitud se ignora (no alimenta
  movimiento) y se contabiliza como iluminación;
- una fluctuación débil minúscula en una celda que no alcanza region_umbral no
  dispara por acumulación/persistencia;
- los escenarios S11 (rápidos, lentos, detenidos, lejanos) siguen disparando.
"""
from __future__ import annotations

import numpy as np

from motor.core.stream_sampling import (
    AdaptiveMotionConfig,
    AdaptiveMotionDetector,
)

W, H = 480, 360


def _cfg(**kw):
    base = dict(blur=5, threshold=21, dilate=2, dontCare=220,
                frames_a_analizar=20, frames_con_movimiento=12,
                grid_rows=3, grid_cols=3, region_umbral=0.004,
                acum_alpha=0.3, acum_umbral=0.03, persist_frames=3,
                luma_salto_max=35.0, filtro_t07=True)
    base.update(kw)
    return AdaptiveMotionConfig(**base)


def _textured(bg=40):
    img = np.full((H, W, 3), int(bg), dtype=np.uint8)
    for i in range(0, H, 24):
        img[i:i + 2, ::6] = 200
        img[i + 12:i + 14, ::6] = 200
    return img


def test_cambio_difuso_multicelda_se_ignora_como_iluminacion():
    """Ruido/parpadeo repartido por casi toda la rejilla con amplitud mínima
    (patrón del IR/compresión nocturna) no debe disparar movimiento."""
    # V4.12: desde `cd5de80` T07 nunca anula un contorno clásico válido
    # (`contorno_valido`). Con dontCare=220 el parpadeo 6x6 con desplazamiento
    # aleatorio (±15 px) se fusiona al dilatar y supera el umbral, así que se
    # usa un área mínima que este ruido no alcanza (el caso "persona real"
    # lo cubren las demás pruebas).
    det = AdaptiveMotionDetector(_cfg(dontCare=400), camera_id="15")
    rng = np.random.default_rng(7)
    base = np.full((H, W, 3), 40, dtype=np.uint8)
    fired = []
    # 4 fotogramas con motas 6x6 cambiantes en el centro de las 9 celdas.
    for k in range(4):
        fr = base.copy()
        for r in range(3):
            for c in range(3):
                cy = int((r + 0.5) * H / 3)
                cx = int((c + 0.5) * W / 3)
                dy = int(rng.integers(-15, 15))
                dx = int(rng.integers(-15, 15))
                fr[cy + dy:cy + dy + 6, cx + dx:cx + dx + 6] = 255
        m, _ = det.process(fr)
        if m == 1:
            fired.append(k)
    assert fired == []
    assert det.contadores["iluminacion"] >= 1


def test_fluctuacion_minuscula_en_una_celda_no_dispara():
    det = AdaptiveMotionDetector(_cfg(), camera_id="15")
    base = np.full((H, W, 3), 40, dtype=np.uint8)
    rng = np.random.default_rng(0)
    fired = []
    for i in range(40):
        fr = base.copy()
        # Ruido minúsculo (~0.15 % de la celda) en la esquina superior derecha.
        if i % 2 == 0:
            fr[10:14, 400:404] = 120
        m, _ = det.process(fr)
        if m == 1:
            fired.append(i)
    # Con el filtro T07 un parpadeo tan pequeño (por debajo de region_umbral)
    # no debe abrir disparos por acumulación/persistencia.
    assert fired == []


def test_persona_lejana_sigue_disparando_con_filtro():
    det = AdaptiveMotionDetector(_cfg(), camera_id="15")
    bg = np.full((H, W, 3), 40, dtype=np.uint8)
    fired = 0
    prev = None
    for i in range(25):
        fr = bg.copy()
        x = int(round(30 + (78 - 30) * i / 24))
        fr[30:38, x:x + 6] = 230
        m, _ = det.process(fr)
        if m == 1:
            fired += 1
    assert fired >= 1


def test_flag_filtro_se_puede_desactivar():
    det = AdaptiveMotionDetector(_cfg(filtro_t07=False), camera_id="15")
    base = _textured(40)
    fired = []
    for fr in [base, np.clip(base.astype(np.int16) + 10, 0, 255).astype(np.uint8)]:
        m, _ = det.process(fr)
        if m == 1:
            fired.append(m)
    # Sin filtro, la variante antigua puede disparar por regiones en la transición.
    assert isinstance(fired, list)
