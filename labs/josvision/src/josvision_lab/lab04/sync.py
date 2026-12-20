"""LAB04.3 · Sincronía entre la señal audible y el reloj del vídeo.

El retraso audio→vídeo se mide con pares (instante del pitido, instante del destello/gesto en
vídeo) y se declara ``t_err_us``. La compensación del audio es independiente de la tolerancia
humana (150 ms) y de la caducidad (300 ms): se reutiliza ``wall_timing.evaluate_wall_move``.
"""
from __future__ import annotations

import statistics

from ..lab02.live_camera import estimate_capture_delay
from ..wall_timing import evaluate_wall_move


def estimate_audio_delay(pairs) -> dict:
    """Resumen del retraso audio→vídeo (µs) y ``t_err_us`` declarable."""
    est = estimate_capture_delay(pairs)
    if not est["n"]:
        est.update({"t_err_us": None, "usable": False, "note": "sin pares"})
        return est
    spread = max(0, (est["p95_us"] or 0) - (est["median_us"] or 0))
    err = max(int(est["sigma_us"] or 0), int(spread))
    est.update({"t_err_us": err, "usable": est["n"] >= 3,
                "note": "mediana como retraso audio→vídeo; t_err=max(sigma,p95-mediana)"})
    return est


def signal_in_video_clock(signal_audio_us: int, delay_us: int) -> int:
    """Instante de la señal audible expresado en el reloj del vídeo."""
    return int(signal_audio_us) + int(delay_us)


def evaluate_synced_wall(*, move_video_us: int, recv_video_us: int, signal_audio_us: int,
                         delay_us: int, t_err_us: int, **kwargs) -> dict:
    """Aplica ``evaluate_wall_move`` tras compensar el retraso audio→vídeo.

    ``move_video_us``/``recv_video_us`` están en el reloj del vídeo; ``signal_audio_us`` en el
    reloj del audio; ``delay_us`` = retraso audio→vídeo estimado. ``t_err_us`` sustituye al
    error por defecto de 30 ms salvo que se pase ``err_us`` explícito en ``kwargs``.
    """
    sig_video = signal_in_video_clock(signal_audio_us, delay_us)
    kwargs.setdefault("err_us", int(t_err_us))
    res = evaluate_wall_move(int(move_video_us) - sig_video, int(recv_video_us) - sig_video, **kwargs)
    res["signal_video_us"] = sig_video
    res["audio_delay_us"] = int(delay_us)
    return res
