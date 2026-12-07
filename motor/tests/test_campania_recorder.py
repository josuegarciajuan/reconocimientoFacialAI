"""Regresión: las opciones de FFmpeg deben usar microsegundos en `timeout`.

El smoke en producción reveló que `timeout;5000` (milisegundos) hacía que
ninguna cámara abriera: FFmpeg interpreta ese campo en microsegundos.
"""
from __future__ import annotations

from tools.campania.recorder import capture_options


def test_timeout_en_microsegundos():
    opts = capture_options(5.0)
    assert "rtsp_transport;tcp" in opts
    assert "timeout;5000000" in opts


def test_timeout_fraccional():
    assert "timeout;2500000" in capture_options(2.5)


def test_temporal_con_extension_avi(tmp_path):
    """OpenCV elige contenedor por extensión: el temporal debe acabar en .avi."""
    from tools.campania.config import CampaniaConfig
    from tools.campania.recorder import CameraSegmentWriter

    cfg = CampaniaConfig(root=str(tmp_path))
    w = CameraSegmentWriter(cfg, "15", "substream")
    assert w._tmp.endswith(".avi")
    assert ".part.avi" in w._tmp


def test_codec_por_defecto_compacto():
    """El códec por defecto debe ser compacto (MJPG a 704x576 son ~85 KB/frame)."""
    from tools.campania.config import CampaniaConfig
    assert CampaniaConfig(root=".").fourcc == "XVID"


def test_reescalado_no_rota_cada_fotograma(tmp_path):
    """Cámaras que necesitan reescalado deben escribir varios frames por segmento.

    Regresión del bug visto en producción: se comparaba el tamaño del frame crudo
    con la resolución reescalada almacenada y cada frame abría un segmento nuevo.
    """
    import numpy as np
    from tools.campania.config import CampaniaConfig
    from tools.campania.recorder import CameraSegmentWriter

    cfg = CampaniaConfig(root=str(tmp_path), max_long_side=64, fps=3.0,
                         segment_s=60.0)
    w = CameraSegmentWriter(cfg, "19", "main")
    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    assert w.write(frame, 1.0) is True
    assert w.write(frame, 1.1) is True
    assert w.write(frame, 1.2) is True
    info = w.close()
    assert info is not None and info["n_frames"] == 3
