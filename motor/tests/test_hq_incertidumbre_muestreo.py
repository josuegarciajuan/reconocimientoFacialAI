"""V4.12 — la incertidumbre del reloj con fotogramas muestreados es el paso."""
from motor.core.hq_frame_provider import _asignar_tiempos_detalle


def test_muestreo_no_infla_incertidumbre():
    # 45 s de captura a 25 fps (1125 paquetes) y 90 fotogramas (2 fps).
    t0, t1 = 1000.0, 1045.0
    tss = [t0 + i * 0.04 for i in range(1126)]
    n = 90
    pts = [i * 0.5 for i in range(n)]          # showinfo tras fps=2
    info = _asignar_tiempos_detalle(
        [b"j"] * n, pts, tss, t0, t1, fps=25.0)
    assert info["incertidumbre_s"] <= 0.9, info["incertidumbre_s"]
    assert abs(info["incertidumbre_s"] - 0.5) < 0.05


def test_sin_muestreo_conserva_desfase():
    # 10 fotogramas y 10 capturas: se detecta un desfase real de 2 s.
    t0, t1 = 1000.0, 1010.0
    tss = [t0 + i * 1.0 for i in range(10)]
    pts = [i * 1.0 for i in range(9)] + [11.0]  # último 2 s tarde
    info = _asignar_tiempos_detalle(list(b"j" * 10), pts, tss, t0, t1,
                                     fps=1.0)
    assert info["incertidumbre_s"] > 0.9, info["incertidumbre_s"]
