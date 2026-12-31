"""V4.12 — el tope de decodificación (RF_STREAM_CAPTURE_MAX_FPS) manda también
en el fps de ANÁLISIS: la ventana del detector de movimiento se expresa en
segundos, así que debe construirse con el fps real y no duplicar su duración.
"""
from types import SimpleNamespace

from motor.stream_runner import StreamRunner
from motor.core.motion import MotionConfig


def _runner(max_fps=8.0, capture_max_fps=4.0):
    return SimpleNamespace(max_fps=max_fps, capture_max_fps=capture_max_fps)


def test_eff_fps_usa_el_tope_de_decodificacion():
    assert StreamRunner._analysis_eff_fps(
        _runner(8.0, 4.0), SimpleNamespace(fps=15)) == 4.0
    # Sin tope de decodificación (0 = ilimitado) manda max_fps.
    assert StreamRunner._analysis_eff_fps(
        _runner(8.0, 0.0), SimpleNamespace(fps=15)) == 8.0
    # Una cámara lenta por debajo de los topes conserva su fps nominal.
    assert StreamRunner._analysis_eff_fps(
        _runner(8.0, 4.0), SimpleNamespace(fps=2)) == 2.0
    # Nunca por debajo de 1 fps (división por cero en la ventana).
    assert StreamRunner._analysis_eff_fps(
        _runner(8.0, 4.0), SimpleNamespace(fps=0)) == 4.0


def test_ventana_de_movimiento_sigue_midiendo_segundos():
    eff = StreamRunner._analysis_eff_fps(
        _runner(8.0, 4.0), SimpleNamespace(fps=15))
    cfg = MotionConfig(segundos_analizar=2, porcentaje_mov=60,
                       fps=int(round(eff)))
    # 2 s a 4 fps = 8 frames; con 8 fps serían 16 y cubrirían 2 s solo a 8 fps.
    assert cfg.frames_a_analizar == 8
    assert cfg.frames_con_movimiento == 5
    # A 8 fps la proporción (tiempo con movimiento) es la misma.
    cfg8 = MotionConfig(segundos_analizar=2, porcentaje_mov=60, fps=8)
    assert cfg8.frames_a_analizar == 16
    assert cfg8.frames_con_movimiento == 10
    assert cfg.frames_con_movimiento / cfg.frames_a_analizar == \
        cfg8.frames_con_movimiento / cfg8.frames_a_analizar


def test_units_llevan_el_tope_de_decodificacion_a_4():
    import pathlib

    raiz = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "systemd"
    for nombre in ("rf-stream.service", "rf-stream-viavalentia.service"):
        texto = (raiz / nombre).read_text(encoding="utf-8")
        activas = [ln.strip() for ln in texto.splitlines()
                   if ln.strip() and not ln.strip().startswith("#")]
        assert "Environment=RF_STREAM_CAPTURE_MAX_FPS=4" in activas
