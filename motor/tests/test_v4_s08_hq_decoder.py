"""V4/S08 — integridad y tiempo del decodificador retrospectivo HQ.

Pruebas con FFmpeg real (misma versión del entorno de producción) para H.264,
H.265, B-frames, PTS repetidos, truncamientos, rc!=0, JPEG corrupto, FPS
inválido, timeouts con hijos, tope de salida, GOP de 117 s, reconexión y
reloj visual conocido. Sin datos reales ni escritura en producción.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from motor.core.compressed_ring_buffer import (CodecParams,
                                               CompressedPacket,
                                               CompressedRingBuffer)
from motor.core.hq_frame_provider import (AnnexBParser,
                                          _asignar_tiempos_detalle,
                                          _jpeg_completo,
                                          _probar_decode,
                                          decodificar_ventana_ffmpeg)

MB = 1024 * 1024
REAL_FFMPEG = "/usr/bin/ffmpeg"
need_ffmpeg = pytest.mark.skipif(
    not (os.path.exists(REAL_FFMPEG) or __import__("shutil").which("ffmpeg")),
    reason="ffmpeg real no disponible")


def _ffmpeg_bin() -> str:
    return REAL_FFMPEG if os.path.exists(REAL_FFMPEG) else "ffmpeg"


def _run(cmd, timeout=120):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _generar_annexb(tmp_path, codec="h264", *, duration=1.0, fps=10,
                    bf=2, gop=10, size="64x64", nombre="cam"):
    ruta = tmp_path / f"{nombre}.{'264' if codec == 'h264' else '265'}"
    cmd = [_ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i",
           f"color=black:s={size}:r={fps}:d={duration},format=gray,"
           "geq=lum='mod(N*25,256)'"]
    if codec == "h264":
        cmd += ["-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-bf", str(bf), "-g", str(gop),
                "-x264-params",
                f"keyint={gop}:min-keyint={gop}:scenecut=0", "-f", "h264"]
    else:
        cmd += ["-c:v", "libx265", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-bf", str(bf),
                "-x265-params",
                f"keyint={gop}:min-keyint={gop}:scenecut=0:log-level=error",
                "-f", "hevc"]
    r = _run(cmd + [str(ruta)])
    if r.returncode != 0 or not ruta.exists():
        pytest.skip(f"ffmpeg no puede codificar {codec}")
    raw = ruta.read_bytes()
    parser = AnnexBParser()
    aus = parser.feed(raw) + parser.flush()
    if parser.codec != codec or not aus:
        pytest.skip(f"parser no reconoce {codec}")
    extradata = b"".join(aus[0]["params"])
    params = CodecParams(codec, 64, 64, extradata)
    return aus, params


def _paquetes(aus, base=1000.0, fps=10, codec="h264"):
    return [CompressedPacket(0, base + i / float(fps), a["data"],
                             bool(a["keyframe"]), codec)
            for i, a in enumerate(aus)]


def _ring_con_paquetes(pkts, codec="h264", params=None, **kw):
    kw.setdefault("pre_s", 0.5)
    kw.setdefault("post_s", 0.5)
    kw.setdefault("window_s", 7)
    kw.setdefault("budget_bytes", 10 * MB)
    kw.setdefault("auto_gop", True)
    kw.setdefault("max_window_s", 130)
    ring = CompressedRingBuffer(codec=codec, **kw)
    if params is not None:
        ring.configurar_codec(params)
    for p in pkts:
        res = ring.append(p)
        assert res["ok"] is True, res
    return ring


def _wrapper(tmp_path, *, mode="rc", rc=1, sleep_s=0.0, truncate_bytes=0,
             rewrite_fps=None, repeat_pts=False, out_cap=None,
             spawn_child=False, pidfile=None):
    """Crea un ffmpeg falso que envuelve al ffmpeg REAL y altera su salida."""
    ruta = tmp_path / f"ffmpeg_{mode}_{rc}_{truncate_bytes}_{len(str(rewrite_fps))}_{int(repeat_pts)}_{int(spawn_child)}.py"
    real = _ffmpeg_bin()
    script = f"""#!{sys.executable}
import os, re, subprocess, sys, time
REAL = {real!r}
data = sys.stdin.buffer.read()
if {spawn_child!r}:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    if {pidfile!r}:
        with open({pidfile!r}, "w") as f:
            f.write(f"{{os.getpid()}} {{child.pid}}\\n")
    time.sleep({sleep_s})
    sys.exit(0)
if {sleep_s} > 0:
    time.sleep({sleep_s})
proc = subprocess.run([REAL] + sys.argv[1:], input=data,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
out = proc.stdout
err = proc.stderr
m = re.search(rb"frame_rate:\\s*(\\d+)/(\\d+)", err)
if {rewrite_fps!r} is not None and m:
    err = err.replace(m.group(0), ("frame_rate: " + {rewrite_fps!r}).encode())
if {repeat_pts!r}:
    vals = re.findall(rb"pts_time:\\s*(-?[0-9.]+)", err)
    if vals:
        primero = vals[0]
        vals_iter = iter(vals)
        def _rep(mo):
            next(vals_iter, primero)
            return b"pts_time:" + primero
        err = re.sub(rb"pts_time:\\s*-?[0-9.]+", _rep, err)
if {truncate_bytes} > 0:
    out = out[:-{truncate_bytes}]
sys.stdout.buffer.write(out)
sys.stderr.buffer.write(err)
sys.stdout.buffer.flush()
sys.stderr.buffer.flush()
sys.exit({rc} if {rc} != 0 else proc.returncode)
"""
    ruta.write_text(script)
    ruta.chmod(ruta.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(ruta)


@need_ffmpeg
@pytest.mark.parametrize("codec", ["h264", "h265"])
def test_s08_h264_h265_bframes_reloj_visual_y_tiempo(tmp_path, codec):
    aus, params = _generar_annexb(tmp_path, codec, duration=1.0, fps=10,
                                  bf=2, gop=10, nombre=f"clock_{codec}")
    assert len(aus) >= 8 and any(a["keyframe"] for a in aus)
    pkts = _paquetes(aus, base=1000.0, fps=10, codec=codec)
    ring = _ring_con_paquetes(pkts, codec=codec, params=params)
    rec = ring.recover(1000.3, 1000.8)
    assert rec is not None and rec["packets"][0].keyframe
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"])
    assert len(frames) == len(aus)
    # Reloj visual conocido: el brillo codifica el índice de fotograma.
    brillos = [float(f["frame"].mean()) for f in frames]
    assert brillos == sorted(brillos)
    assert brillos[-1] - brillos[0] >= 100
    tss = [f["ts"] for f in frames]
    assert tss == sorted(tss)
    assert tss[0] >= 1000.0 - 1e-6 and tss[-1] <= 1000.0 + len(aus) / 10.0 + 1e-6
    for f in frames:
        assert f["reloj"] == "ingesta"
        assert f["pts_sinteticos"] is True
        assert f["incertidumbre_s"] > 0
        assert "pts_presentacion" in f


@need_ffmpeg
def test_s08_pts_repetidos_usa_normalizacion_fps_y_sin_fps_falla():
    jpegs = [b"x"] * 5
    pts = [0.0, 0.0, 0.0, 0.0, 0.0]
    tss = [10.0 + i * 0.2 for i in range(5)]
    info = _asignar_tiempos_detalle(jpegs, pts, tss, 10.0, 11.0, fps=10.0)
    assert info["repetidos"] is True and info["normalizado"] is True
    assert info["tiempos"] == sorted(info["tiempos"])
    assert len(set(info["tiempos"])) == 5
    assert info["incertidumbre_s"] > 0
    with pytest.raises(ValueError, match="fps_desconocido"):
        _asignar_tiempos_detalle(jpegs, pts, tss, 10.0, 11.0, fps=None)
    # PTS no monótonos: con FPS válido se usa la normalización validada;
    # sin FPS no se inventa hora (motivo explícito).
    info2 = _asignar_tiempos_detalle(
        jpegs, [0.0, 1.0, 0.5, 2.0, 3.0], tss, 10.0, 11.0, fps=10.0)
    assert info2["normalizado"] is True
    assert info2["tiempos"] == sorted(info2["tiempos"])
    with pytest.raises(ValueError, match="pts_no_monotono"):
        _asignar_tiempos_detalle(jpegs, [0.0, 1.0, 0.5, 2.0, 3.0], tss,
                                 10.0, 11.0, fps=None)
    with pytest.raises(ValueError, match="correspondencia_pts_cantidad"):
        _asignar_tiempos_detalle(jpegs, [0.0, 0.1], tss, 10.0, 11.0, fps=10.0)


@need_ffmpeg
def test_s08_pts_repetidos_e2e_con_ffmpeg_real(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=1.0, fps=10,
                                  bf=2, gop=10, nombre="ptsrep")
    pkts = _paquetes(aus, base=2000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    rec = ring.recover(2000.3, 2000.7)
    wrapper = _wrapper(tmp_path, mode="ptsrep", rc=0, repeat_pts=True)
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"],
                                        rec["last_ts"], ffmpeg_bin=wrapper)
    assert len(frames) == len(aus)
    tss = [f["ts"] for f in frames]
    assert tss == sorted(tss) and len(set(tss)) == len(tss)
    assert all(f["pts_repetidos"] is True for f in frames)
    assert all(f["pts_normalizados"] is True for f in frames)


@need_ffmpeg
def test_s08_rc_no_cero_descarta_jpeg_aparentemente_valido(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=1.0, fps=10,
                                  bf=2, gop=10, nombre="rc1")
    pkts = _paquetes(aus, base=3000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    rec = ring.recover(3000.3, 3000.7)
    wrapper = _wrapper(tmp_path, mode="rc1", rc=1)
    jpegs, pts, rc, _ = _probar_decode(
        wrapper, b"".join(p.data for p in rec["packets"]), "h264",
        timeout_s=10, showinfo=True, normalizar=True)
    # El escenario produce JPEG reales aparentemente válidos pero rc!=0.
    assert jpegs and rc == 1
    with pytest.raises(RuntimeError) as exc:
        decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"],
                                   ffmpeg_bin=wrapper)
    msg = str(exc.value)
    assert msg.startswith("ffmpeg_decode_failed:")
    assert "rc_1" in msg or "error" in msg.lower() or "invalid" in msg.lower()


@need_ffmpeg
def test_s08_rc_cero_jpeg_corrupto_rechazado(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=1.0, fps=10,
                                  bf=2, gop=10, nombre="rc0corrupt")
    pkts = _paquetes(aus, base=4000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    rec = ring.recover(4000.3, 4000.7)
    wrapper = _wrapper(tmp_path, mode="rc0corrupt", rc=0, truncate_bytes=64)
    with pytest.raises(RuntimeError) as exc:
        decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"],
                                   ffmpeg_bin=wrapper)
    assert str(exc.value).startswith("ffmpeg_decode_failed:")
    # Validación directa de integridad JPEG.
    bueno = b"\xff\xd8\xff\xd9"
    assert _jpeg_completo(bueno) is False  # sin SOS/scan real
    full = subprocess.run(
        [_ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=red:s=32x32:d=0.1", "-frames:v", "1", "-f", "image2",
         "-vcodec", "mjpeg", "pipe:1"], capture_output=True, timeout=20).stdout
    assert _jpeg_completo(full) is True
    assert _jpeg_completo(full[:-4]) is False


@need_ffmpeg
def test_s08_fps_invalido_estrategia_validada_o_motivo(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=1.0, fps=10,
                                  bf=2, gop=10, nombre="fpsbad")
    pkts = _paquetes(aus, base=5000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    rec = ring.recover(5000.3, 5000.7)
    # FPS 0/0 con PTS estrictamente crecientes: estrategia validada sin setpts.
    wrapper_ok = _wrapper(tmp_path, mode="fpsbad_ok", rc=0,
                          rewrite_fps="0/0")
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"],
                                        rec["last_ts"],
                                        ffmpeg_bin=wrapper_ok)
    assert len(frames) == len(aus)
    assert all(f["pts_normalizados"] is False for f in frames)
    assert [f["ts"] for f in frames] == sorted(f["ts"] for f in frames)
    # FPS 0/0 y PTS repetidos: sin hora inventada -> motivo explícito.
    wrapper_bad = _wrapper(tmp_path, mode="fpsbad_rep", rc=0,
                           rewrite_fps="0/0", repeat_pts=True)
    with pytest.raises(RuntimeError, match="fps_desconocido"):
        decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"],
                                   ffmpeg_bin=wrapper_bad)


@need_ffmpeg
def test_s08_truncado_real_se_rechaza_no_es_parcial(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=3.0, fps=10,
                                  bf=2, gop=30, nombre="trunc")
    assert len(aus) >= 20
    pkts = _paquetes(aus, base=6000.0, fps=10)
    # Cortar en mitad de un AU: clave + fotogramas completos + slice parcial.
    corte = len(pkts) // 2
    parcial = CompressedPacket(
        0, pkts[corte].ts, pkts[corte].data[:max(8, len(pkts[corte].data) // 3)],
        False, "h264")
    ring = _ring_con_paquetes(pkts[:corte] + [parcial], params=params)
    rec = ring.recover(6001.2, 6001.4)
    assert rec is not None
    with pytest.raises(RuntimeError):
        decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"])


@need_ffmpeg
def test_s08_timeout_total_mata_y_recoge_hijos(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=0.5, fps=10,
                                  bf=0, gop=5, nombre="to")
    pkts = _paquetes(aus, base=7000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    rec = ring.recover(7000.1, 7000.3)
    pidfile = tmp_path / "pids.txt"
    wrapper = _wrapper(tmp_path, mode="timeout", rc=0, spawn_child=True,
                       sleep_s=30.0, pidfile=str(pidfile))
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="timeout"):
        decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"],
                                   ffmpeg_bin=wrapper, timeout_s=0.4)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    pids = [int(x) for x in pidfile.read_text().split()]
    limite = time.monotonic() + 2.0
    while time.monotonic() < limite and any(_pid_vivo(p) for p in pids):
        time.sleep(0.05)
    assert all(not _pid_vivo(p) for p in pids)


def _pid_vivo(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            campos = f.read().split()
        return len(campos) > 2 and campos[2] != "Z"
    except FileNotFoundError:
        return False


@need_ffmpeg
def test_s08_salida_acotada_corta_ffmpeg(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=1.0, fps=10,
                                  bf=0, gop=10, nombre="cap")
    pkts = _paquetes(aus, base=8000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    rec = ring.recover(8000.3, 8000.7)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as exc:
        decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"],
                                   timeout_s=5.0, max_output_bytes=500)
    assert time.monotonic() - t0 < 5.0
    msg = str(exc.value)
    assert "excedida" in msg or "rc_-14" in msg


@need_ffmpeg
def test_s08_gop_117s_real_y_reconexion(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=118.0, fps=1,
                                  bf=0, gop=117, size="64x64", nombre="gop117")
    assert len(aus) >= 115
    pkts = _paquetes(aus, base=9000.0, fps=1)
    ring = _ring_con_paquetes(pkts, params=params, pre_s=1.0, post_s=1.0,
                              window_s=7, max_window_s=130, auto_gop=True)
    rec = ring.recover(9110.0, 9112.0)
    assert rec is not None and rec["packets"][0].keyframe
    frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"], rec["last_ts"],
                                        timeout_s=60.0)
    assert len(frames) >= 1
    assert [f["ts"] for f in frames] == sorted(f["ts"] for f in frames)
    assert any(abs(f["ts"] - 9110.0) <= 1.5 for f in frames)
    # Reconexión: segundo GOP con hueco temporal grande conserva su keyframe.
    pkts2 = [CompressedPacket(0, p.ts + 500.0, p.data, p.keyframe, "h264")
             for p in pkts[:20]]
    ring2 = _ring_con_paquetes(pkts, params=params, pre_s=0.5, post_s=0.5)
    ring2.clear()
    ring2.configurar_codec(params)
    for p in pkts2:
        assert ring2.append(p)["ok"] is True
    rec2 = ring2.recover(9505.0, 9507.0)
    assert rec2 is not None and rec2["packets"][0].keyframe
    frames2 = decodificar_ventana_ffmpeg(rec2, rec2["first_ts"],
                                         rec2["last_ts"], timeout_s=30.0)
    assert len(frames2) >= 1
    assert all(9500.0 <= f["ts"] <= 9525.0 for f in frames2)


@need_ffmpeg
def test_s08_60_muestras_equivalentes_ok(tmp_path):
    aus, params = _generar_annexb(tmp_path, "h264", duration=6.0, fps=10,
                                  bf=2, gop=15, size="64x64", nombre="m60")
    assert len(aus) >= 60
    pkts = _paquetes(aus, base=10000.0, fps=10)
    ring = _ring_con_paquetes(pkts, params=params)
    ok = 0
    for i in range(60):
        t = 10000.0 + i * 0.1
        rec = ring.recover(t, t + 0.2)
        if rec is None:
            continue
        frames = decodificar_ventana_ffmpeg(rec, rec["first_ts"],
                                            rec["last_ts"], timeout_s=15.0)
        if frames and [f["ts"] for f in frames] == sorted(
                f["ts"] for f in frames):
            ok += 1
    assert ok == 60, f"solo {ok}/60 muestras equivalentes"


def test_s08_retro_off_global_hasta_s09(monkeypatch):
    from motor.core.compressed_ring_buffer import retro_buffer_enabled
    from motor.core.hq_frame_provider import retro_async_enabled
    from motor.core.hq_strategy import (retro_cameras_enabled,
                                        retro_global_enabled)
    for k in ("RF_F4_RETRO_BUFFER", "RF_F4_RETRO_CAMERAS",
              "RF_F4_RETRO_CAMERAS_FORZAR", "RF_F4_RETRO_ASYNC"):
        monkeypatch.delenv(k, raising=False)
    assert retro_buffer_enabled() is False
    assert retro_cameras_enabled() == set()
    assert retro_global_enabled() is False
    # El código del decodificador no cambia el flag (sigue explícito).
    assert retro_async_enabled() is True  # async no implica buffer ON
    # V4/S09: activación global única en las 42 cámaras (sin listas/pilotos).
    monkeypatch.setenv("RF_F4_RETRO_BUFFER", "1")
    assert retro_global_enabled() is True
    root = Path(__file__).resolve().parents[2]
    for unit in ("rf-stream.service", "rf-stream-viavalentia.service"):
        text = (root / "deploy" / "systemd" / unit).read_text()
        # V4/S09+: el retro esta ACTIVO globalmente en las 42 camaras (sin
        # listas ni pilotos). V4.12: la expectativa anterior (OFF) quedo
        # obsoleta cuando se activo el 29-dic y hacia fallar la bateria.
        assert "RF_F4_RETRO_BUFFER=1" in text
        assert "RF_F4_RETRO_CAMERAS=\n" in text
        assert "RF_F4_RETRO_CAMERAS_FORZAR=0" in text
