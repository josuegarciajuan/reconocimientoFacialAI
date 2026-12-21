"""Captura RTSP en proceso aislado por cámara — motor/stream_capture_isolated.py

Motivo: con 11 cámaras, un único proceso decodifica todos los streams con un
pool de hilos por captura (OpenCV creaba 145 hilos y ~5,5 núcleos). Un cuelgue,
un aborto nativo de OpenCV/FFmpeg o un bug del decoder afectaba a TODAS las
cámaras, y el stderr de FFmpeg no identificaba la cámara.

Diseño:

- Un proceso hijo por cámara (``spawn``, no ``fork``: no hereda el modelo de
  inferencia ni el estado del runner).
- Dentro del hijo se reutiliza ``LatestFrameCapture`` (TCP, timeouts, último
  frame, backoff con jitter): no se duplica la lógica de reconexión.
- El hijo publica SOLO el último frame en un doble búfer de memoria compartida.
  Nunca se envían arrays por pipe (copiar 1080p por IPC satura la CPU).
- El padre copia el frame pendiente bajo banderas de lectura/escritura en un
  bloque de control compartido (4 bytes): el hijo no pisa un slot mientras el
  padre lo está copiando.
- El stderr del hijo se drena y se atribuye a SU cámara, con ``rate limit`` y
  saneamiento (nunca URL ni credenciales).
- Si el hijo muere, solo esa cámara se reinicia (backoff con jitter); el resto
  sigue operando.

El protocolo de control viaja por un ``multiprocessing.Connection`` duplex. Los
mensajes son pequeños dicts JSON-ables; los frames nunca van por ahí.

Métricas: el padre mantiene un ``CaptureMetrics`` propio y fusiona los totales
del hijo (frames decodificados, reconexiones, errores) con ``merge_child_stats``.
Así los acumulados sobreviven a la muerte del proceso hijo.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import random
import sys
import threading
import time
from typing import Callable

from motor.stream_camera_worker import sanitize_error
from motor.stream_capture_metrics import CaptureMetrics, classify_error

def _env_float_cap(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return float(default)


#: Bytes del bloque de control: [busy0, busy1, reading0, reading1].
_CTRL_BYTES = 4

#: Cada cuánto el hijo manda un snapshot de sus contadores.
_STATS_EVERY_S = 0.5

#: Máximo de espera del hijo a que el padre responda al layout.
_LAYOUT_ACK_S = 5.0


# ---------------------------------------------------------------------------
# Hijo
# ---------------------------------------------------------------------------

def _dtype_desde(nombre: str):
    import numpy as np

    return getattr(np, str(nombre or "uint8"))


def _recv(conn):
    """Mensaje o ``None`` (sin bloquear)."""
    try:
        if conn is not None and conn.poll(0):
            return conn.recv()
    except (EOFError, OSError):
        return {"t": "stop"}
    except Exception:  # noqa: BLE001 — un pipe roto equivale a stop
        return {"t": "stop"}
    return None


class _MotionChild:
    """Resize + detección de movimiento dentro del proceso de captura (V4.3/T04).

    Replica la configuración y la envoltura adaptativa del runner; publica el
    resultado por fotograma como metadatos (sin arrays extra por IPC).
    """

    def __init__(self, mcfg: dict, camera_id: str = ""):
        import cv2  # noqa: F401 — asegura OpenCV antes de medir

        from motor.core.motion import MotionConfig, MotionDetector

        self.scale = float(mcfg.get("scale") or 0.5)
        self.stabilize_s = max(0.0, float(mcfg.get("stabilize_s") or 0.0))
        _pg = mcfg.get("publish_grace_s")
        self.grace_s = max(0.0, float(3.0 if _pg is None else _pg))
        _ka = mcfg.get("keepalive_s")
        self.keepalive_s = max(0.05, float(0.5 if _ka is None else _ka))
        self.racha = 0
        self.last_motion_ts = 0.0
        self.last_publish_ts = 0.0
        self.suppress_until = 0.0
        self._last_decerr = 0
        self._last_recon = 0
        self.rescale_ref = mcfg.get("rescale_ref")
        self.rescaled = self.rescale_ref is None
        base = MotionDetector(MotionConfig(
            segundos_analizar=int(mcfg.get("segundos_analizar") or 2),
            porcentaje_mov=int(mcfg.get("porcentaje_mov") or 60),
            dontCare=int(mcfg.get("dontCare") or 220),
            fps=int(mcfg.get("fps") or 12),
            sensibilidad=max(1, int(mcfg.get("sensibilidad") or 1)),
            threshold=(int(mcfg["threshold"]) if mcfg.get("threshold") is not None else 21),
            blur=(int(mcfg["blur"]) if mcfg.get("blur") is not None else 21),
            dilate=(int(mcfg["dilate"]) if mcfg.get("dilate") is not None else 2),
        ))
        det = base
        try:
            from motor.core.stream_sampling import envolver, motion_adaptive_enabled

            if motion_adaptive_enabled():
                det = envolver(base, camera_id=camera_id)
        except Exception:  # noqa: BLE001
            det = base
        self.det = det

    def _suppression(self, ts: float, stats) -> bool:
        if self.stabilize_s <= 0:
            return False
        if not isinstance(stats, dict):
            return ts <= self.suppress_until
        try:
            decerr = int(stats.get("decode_errors") or 0)
            recon = int(stats.get("reconnects") or 0)
        except (TypeError, ValueError):
            return ts <= self.suppress_until
        if decerr > self._last_decerr or recon > self._last_recon:
            self.suppress_until = max(
                self.suppress_until, float(ts) + self.stabilize_s)
        self._last_decerr = decerr
        self._last_recon = recon
        return float(ts) <= self.suppress_until

    def process(self, frame, ts: float, stats):
        """Devuelve ``(meta, publicar)`` para este fotograma."""
        import cv2

        if self._suppression(ts, stats):
            return {"suppressed": True}, True
        if self.scale and self.scale != 1.0:
            motion_frame = cv2.resize(frame, None, fx=self.scale, fy=self.scale)
        else:
            motion_frame = frame
        if not self.rescaled:
            try:
                ref_w, ref_h = self.rescale_ref
                mf_h, mf_w = motion_frame.shape[:2]
                ratio = (float(mf_w) * float(mf_h)) / max(
                    1.0, float(ref_w) * float(ref_h))
                for c in (getattr(self.det, "cfg", None),
                          getattr(getattr(self.det, "base", None), "cfg", None)):
                    if c is not None and hasattr(c, "dontCare"):
                        c.dontCare = max(
                            1, int(round(float(c.dontCare) * ratio)))
            except Exception:  # noqa: BLE001
                pass
            self.rescaled = True
        motion, hay = self.det.process(motion_frame)
        if motion == 1:
            self.racha += 1
        elif motion is not None:
            self.racha = 0
        if hay or motion == 1:
            self.last_motion_ts = float(ts)
        bbox = getattr(self.det, "last_bbox_norm", None)
        meta = {
            "suppressed": False,
            "motion": motion,
            "hay": bool(hay),
            "racha": int(self.racha),
            "incipiente": bool(getattr(self.det, "incipiente", False)),
            "bbox": (list(bbox) if bbox is not None else None),
            "motivo": str(getattr(self.det, "ultimo_motivo", "") or ""),
            "brusco": bool(getattr(self.det, "ultimo_brusco", False)),
            "contadores": dict(getattr(self.det, "contadores", {}) or {}),
            "adaptive": bool(getattr(self.det, "adaptativo", False)),
        }
        interes = bool(
            motion == 1 or hay or meta["incipiente"]
            or (self.last_motion_ts > 0
                and (float(ts) - self.last_motion_ts) <= self.grace_s))
        keepalive = (float(ts) - self.last_publish_ts) >= self.keepalive_s
        if interes or keepalive:
            self.last_publish_ts = float(ts)
            return meta, True
        return meta, False


def _probe_url(url: str, open_ms: int = 6000, read_ms: int = 4000,
               require_width_below: float | None = None) -> dict:
    """Prueba una URL RTSP: abre, lee un fotograma y mide la resolución."""
    import cv2

    try:
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(open_ms),
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(read_ms),
        ])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": sanitize_error(exc, url)}
    try:
        if not cap.isOpened():
            return {"ok": False, "error": "open_fail"}
        ret, frame = cap.read()
        if not ret or frame is None:
            return {"ok": False, "error": "no_frame"}
        h, w = frame.shape[:2]
        if require_width_below is not None and int(w) >= int(require_width_below):
            return {"ok": False, "error": f"width={w}>= {int(require_width_below)}",
                    "width": int(w), "height": int(h)}
        return {"ok": True, "width": int(w), "height": int(h)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": sanitize_error(exc, url)}
    finally:
        try:
            cap.release()
        except Exception:  # noqa: BLE001
            pass


def _resolve_ladder(cfg: dict, probe_fn=None) -> dict | None:
    """Recorre la escalera global de análisis y devuelve la fuente elegida.

    Acepta la primera que abra, entregue fotograma y (si es substream) tenga
    ancho < RF_SUBSTREAM_MAX_WIDTH. Para la ruta Hikvision verifica también el
    principal /Streaming/Channels/<canal>01 antes de usarlo para HQ.
    """
    from motor.core.hq_capture import is_main, main_url, url_profile

    cands = list(cfg.get("analysis_candidates") or [])
    if not cands:
        return None
    probe = probe_fn or (lambda u: _probe_url(
        u, open_ms=int(cfg.get("probe_open_ms") or 6000),
        read_ms=int(cfg.get("probe_read_ms") or 4000)))
    max_w = float(cfg.get("sub_max_width") or 1280)
    notes: list[str] = []
    for idx, c in enumerate(cands):
        kind = str(c.get("kind") or "sub")
        req = max_w if (kind == "sub" and idx < len(cands) - 1) else None
        if probe_fn is not None:
            r = probe(c["url"])
        else:
            r = _probe_url(c["url"], open_ms=int(cfg.get("probe_open_ms") or 6000),
                           read_ms=int(cfg.get("probe_read_ms") or 4000),
                           require_width_below=req)
        if not r.get("ok"):
            notes.append(f"{c.get('label')}:{r.get('error') or 'fail'}")
            continue
        w = int(r.get("width") or 0)
        h = int(r.get("height") or 0)
        if req is not None and w >= int(req):
            notes.append(f"{c.get('label')}:wide({w})")
            continue
        chosen = c
        prof = url_profile(chosen["url"])
        resolved = {
            "label": chosen.get("label"), "kind": kind,
            "analysis_url": chosen["url"], "width": w, "height": h,
            "profile": prof, "note": ";".join(notes),
        }
        if kind == "main" or is_main(chosen["url"]):
            resolved.update({
                "main_label": "principal", "main_url": chosen["url"],
                "main_width": w, "main_height": h, "main_verified": True,
            })
        else:
            murl = main_url(chosen["url"])
            mr = (probe(murl) if probe_fn is not None else _probe_url(
                murl, open_ms=int(cfg.get("probe_open_ms") or 6000),
                read_ms=int(cfg.get("probe_read_ms") or 4000)))
            verified = bool(mr.get("ok"))
            resolved.update({
                "main_label": "principal_hq" if verified else "no_verificado",
                "main_url": murl if verified else "",
                "main_width": mr.get("width") if verified else None,
                "main_height": mr.get("height") if verified else None,
                "main_verified": verified,
            })
            if not verified:
                tail = f"main_hq_no_verificado:{mr.get('error') or 'fail'}"
                resolved["note"] = (resolved["note"] + ";" + tail).strip(";")
        return resolved
    return {
        "label": "fallback_original", "kind": "main",
        "analysis_url": str(cfg.get("url") or ""), "width": 0, "height": 0,
        "profile": url_profile(cfg.get("url")),
        "note": "ladder_sin_exito:" + ";".join(notes),
        "main_label": "principal", "main_url": str(cfg.get("url") or ""),
        "main_width": 0, "main_height": 0, "main_verified": True,
    }


def _resolved_public(info: dict) -> dict:
    """Vista saneada (sin URL ni credenciales) del resultado de la escalera."""
    return {
        "label": info.get("label"),
        "kind": info.get("kind"),
        "profile": info.get("profile") or {},
        "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0),
        "note": str(info.get("note") or ""),
        "main_label": info.get("main_label"),
        "main_width": info.get("main_width"),
        "main_height": info.get("main_height"),
        "main_verified": bool(info.get("main_verified")),
    }


def _child_loop(conn, stop_evt, cfg: dict, opener=None,
                clock=time.time) -> None:
    """Bucle del proceso hijo: captura con ``LatestFrameCapture`` y publica.

    ``opener`` es inyectable para tests (frames falsos sin cámara). El hijo
    nunca registra la URL.
    """
    import numpy as np

    # Topes de hilos ANTES de cargar OpenCV/FFmpeg (V3/F1): este proceso hijo
    # decodifica UNA cámara; sin límites heredaría pools del tamaño de cores.
    try:
        from motor.core.threads import limit_threads

        limit_threads(limit_torch=False)
    except Exception:  # noqa: BLE001 — sin cv2 se sigue sin tope de runtime
        pass

    from motor.core.profiling import (get_stage_profiler,
                                      stage_profile_enabled)
    from motor.core.stream_capture import LatestFrameCapture

    url = str(cfg.get("url") or "")
    ladder = list(cfg.get("analysis_candidates") or [])
    resolved = None
    if ladder:
        try:
            resolved = _resolve_ladder(cfg)
        except Exception as exc:  # noqa: BLE001
            resolved = None
            try:
                conn.send({"t": "resolved", "info": {
                    "label": "fallback_original", "kind": "main",
                    "profile": {}, "width": 0, "height": 0,
                    "note": "ladder_error:" + sanitize_error(exc),
                    "main_verified": False}})
            except Exception:  # noqa: BLE001
                pass
        if resolved:
            url = str(resolved.get("analysis_url") or url)
            try:
                conn.send({"t": "resolved", "info": resolved})
            except Exception:  # noqa: BLE001
                pass
    stage_prof = (get_stage_profiler(f"capture_child:{cfg.get('camera_id', '?')}")
                  if stage_profile_enabled() else None)
    cap = LatestFrameCapture(
        url,
        open_timeout_ms=int(cfg.get("open_ms") or 5000),
        read_timeout_ms=int(cfg.get("read_ms") or 5000),
        rtsp_transport=str(cfg.get("transport") or "tcp"),
        n_threads=int(cfg.get("n_threads") or 0),
        max_read_fps=float(cfg.get("max_read_fps") or 0.0),
        stage_profiler=stage_prof,
        backoff_s=float(cfg.get("backoff_s") or 1.0),
        backoff_max_s=float(cfg.get("backoff_max_s") or 30.0),
        backoff_jitter=float(cfg.get("jitter") or 0.0),
        stable_reset_s=float(cfg.get("stable_reset_s") or 30.0),
        opener=opener,
        autostart=True,
        name=f"cam-{cfg.get('camera_id', '?')}",
    )

    slots = None            # [SharedMemory, SharedMemory]
    ctrl = None             # SharedMemory de banderas
    shape = None            # tuple de shape publicada
    published = -1          # slot publicado (-1 = ninguno)
    seq = 0
    last_stats = 0.0
    reval_t = time.monotonic()
    reval_of = 0
    reval_rc = 0
    motion_child = None
    if cfg.get("motion"):
        try:
            motion_child = _MotionChild(cfg["motion"],
                                        camera_id=str(cfg.get("camera_id") or ""))
        except Exception:  # noqa: BLE001 — sin movimiento local se sigue igual
            motion_child = None
    try:
        while not stop_evt.is_set():
            msg = _recv(conn)
            if msg is not None and msg.get("t") in ("stop", "shutdown"):
                break

            ok, frame, ts, _dropped = cap.read_latest(0.25)
            if ok and frame is not None:
                arr = np.asarray(frame)
                if arr.dtype != np.uint8:
                    arr = arr.astype(np.uint8, copy=False)
                meta = None
                publicar = True
                if motion_child is not None:
                    try:
                        st_m = cap.stats() if hasattr(cap, "stats") else {}
                        meta, publicar = motion_child.process(arr, float(ts), st_m)
                    except Exception:  # noqa: BLE001 — nunca romper captura
                        meta, publicar = None, True
                if not publicar:
                    # Sin movimiento ni keepalive: no se copia a shm.
                    continue
                if shape != tuple(arr.shape):
                    # Formato nuevo (primer frame, reconexión con otra
                    # resolución): el padre crea otro par de slots.
                    try:
                        conn.send({"t": "layout", "shape": list(arr.shape),
                                   "dtype": "uint8"})
                    except Exception:  # noqa: BLE001
                        break
                    respuesta = _esperar_shm(conn, stop_evt)
                    if respuesta is None:
                        break
                    nuevos = _adjuntar_slots(respuesta)
                    if nuevos is None:
                        break
                    _cerrar_slots(slots, ctrl)
                    slots, ctrl = nuevos
                    shape = tuple(arr.shape)
                    published = -1
                    try:
                        conn.send({"t": "shm_ack"})
                    except Exception:  # noqa: BLE001
                        break
                if slots and ctrl is not None:
                    destino = _publicar(slots, ctrl, arr, published)
                    if destino is None:
                        # Ambas ranuras en uso: frame perdido, el siguiente gana.
                        pass
                    else:
                        published = destino
                        seq += 1
                        try:
                            conn.send({"t": "frame", "seq": seq,
                                       "slot": destino, "ts": ts,
                                       "meta": meta})
                        except Exception:  # noqa: BLE001
                            break

            if ladder and resolved:
                # Revalidación por fallo repetido (ventana de 30 s): se vuelve
                # a recorrer la escalera; si la fuente sigue siendo la misma no
                # se reinicia el hijo (evita huecos de frames con errores
                # transitorios); solo se reinicia si la escalera elige otra.
                ahora_r = time.monotonic()
                if ahora_r - reval_t >= 30.0:
                    try:
                        st_r = cap.stats() if hasattr(cap, "stats") else {}
                    except Exception:  # noqa: BLE001
                        st_r = {}
                    of = int((st_r or {}).get("open_failures") or 0)
                    rc = int((st_r or {}).get("reconnects") or 0)
                    if (of - reval_of) >= 5 or (rc - reval_rc) >= 10:
                        nuevo = None
                        try:
                            nuevo = _resolve_ladder(cfg)
                        except Exception:  # noqa: BLE001
                            nuevo = None
                        if (nuevo
                                and str(nuevo.get("analysis_url") or "") != url):
                            raise RuntimeError("revalidar_escalera_substream")
                    reval_of, reval_rc, reval_t = of, rc, ahora_r

            ahora = clock()
            if (ahora - last_stats) >= _STATS_EVERY_S:
                last_stats = ahora
                try:
                    stats = cap.stats()
                    stats["t"] = "stats"
                    conn.send(stats)
                except Exception:  # noqa: BLE001
                    break
    except Exception as exc:  # noqa: BLE001 — el padre decide reiniciar
        try:
            conn.send({"t": "error", "msg": sanitize_error(exc),
                       "category": classify_error(exc)})
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            cap.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.send({"t": "bye"})
        except Exception:  # noqa: BLE001
            pass


def _esperar_shm(conn, stop_evt):
    """Espera la respuesta del padre con los slots, con timeout interrumpible."""
    limite = time.monotonic() + _LAYOUT_ACK_S
    while time.monotonic() < limite:
        if stop_evt is not None and stop_evt.is_set():
            return None
        msg = _recv(conn)
        if msg is None:
            time.sleep(0.01)
            continue
        if msg.get("t") in ("stop", "shutdown"):
            return None
        if msg.get("t") == "shm":
            return msg
    return None


def _adjuntar_slots(msg: dict):
    """Adjunta los shared memory por nombre y devuelve ``(slots, ctrl)``."""
    from multiprocessing import shared_memory

    slots = []
    ctrl = None
    try:
        slots = [shared_memory.SharedMemory(name=str(n))
                 for n in (msg.get("slots") or [])]
        ctrl = shared_memory.SharedMemory(name=str(msg.get("ctrl") or ""))
    except Exception:  # noqa: BLE001 — nombre inexistente o sin permisos
        _cerrar_slots(slots, ctrl)
        return None
    if len(slots) != 2 or ctrl is None:
        _cerrar_slots(slots, ctrl)
        return None
    return slots, ctrl


def _cerrar_slots(slots, ctrl) -> None:
    """Cierra handles locales SIN unlink (los owns el padre)."""
    for bloque in [*(slots or []), ctrl]:
        if bloque is None:
            continue
        try:
            bloque.close()
        except Exception:  # noqa: BLE001
            pass


def _publicar(slots, ctrl, arr, published: int):
    """Escribe el frame en la ranura no publicada. Devuelve el índice o None."""
    flags = ctrl.buf
    destino = 0 if published != 0 else 1
    if flags[2 + destino]:
        alterno = 1 - destino
        if flags[2 + alterno]:
            return None
        destino = alterno
    flags[destino] = 1
    try:
        import numpy as np

        vista = np.ndarray(arr.shape, dtype=arr.dtype,
                           buffer=slots[destino].buf[:arr.nbytes])
        vista[...] = arr
    finally:
        flags[destino] = 0
    return destino


def _child_entry(cfg: dict, conn, stop_evt) -> None:
    """Entrada del ``mp.Process`` (módulo-nivel para que ``spawn`` la importe).

    Redirige el stderr del hijo a un fichero por cámara: los mensajes de
    FFmpeg/OpenCV suelen ser globales al proceso, así que sin esto no se puede
    atribuir un error de decoder a una cámara concreta. El padre lo lee, lo
    clasifica y lo rate-limita (nunca la URL).
    """
    ruta = cfg.get("stderr_path")
    if ruta:
        try:
            import os as _os

            fd = _os.open(str(ruta), _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND,
                          0o600)
            _os.dup2(fd, 2)
            _os.close(fd)
        except OSError:
            pass
    try:
        _child_loop(conn, stop_evt, cfg)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Padre
# ---------------------------------------------------------------------------

class _ShmPair:
    """Doble búfer + bloque de control compartidos con el hijo."""

    def __init__(self, shape, ctrl: bool = True):
        from multiprocessing import shared_memory

        import numpy as np

        self.shape = tuple(int(v) for v in shape)
        self.nbytes = int(np.prod(self.shape))
        self.slots = [
            shared_memory.SharedMemory(create=True, size=max(1, self.nbytes))
            for _ in range(2)
        ]
        self.ctrl = (shared_memory.SharedMemory(create=True, size=_CTRL_BYTES)
                     if ctrl else None)

    @property
    def names(self) -> list[str]:
        return [s.name for s in self.slots]

    @property
    def ctrl_name(self) -> str:
        return self.ctrl.name if self.ctrl is not None else ""

    def read(self, slot: int):
        """Copia el frame de ``slot`` respetando las banderas. ``None`` si ocupado."""
        import numpy as np

        if not (0 <= int(slot) < 2):
            return None
        flags = self.ctrl.buf
        # Si el hijo está escribiendo esa ranura, se espera unos milisegundos.
        for _ in range(50):
            if not flags[int(slot)]:
                break
            time.sleep(0.001)
        if flags[int(slot)]:
            return None
        flags[2 + int(slot)] = 1
        try:
            vista = np.ndarray(self.shape, dtype=np.uint8,
                               buffer=self.slots[int(slot)].buf[:self.nbytes])
            return vista.copy()
        finally:
            flags[2 + int(slot)] = 0

    def close(self, unlink: bool = True) -> None:
        for bloque in [*self.slots, self.ctrl]:
            if bloque is None:
                continue
            try:
                bloque.close()
            except Exception:  # noqa: BLE001
                pass
            if unlink:
                try:
                    bloque.unlink()
                except Exception:  # noqa: BLE001
                    pass


class _ProcessHandle:
    """Adaptador mínimo del ``mp.Process`` (o de un falso en tests)."""

    def __init__(self, proc):
        self._proc = proc

    def start(self):
        self._proc.start()

    def join(self, timeout=None):
        self._proc.join(timeout)

    def is_alive(self):
        return bool(self._proc.is_alive())

    @property
    def exitcode(self):
        return getattr(self._proc, "exitcode", None)

    def terminate(self):
        try:
            self._proc.terminate()
        except Exception:  # noqa: BLE001
            pass

    def kill(self):
        try:
            self._proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _default_spawn(cfg: dict, conn, stop_evt):
    ctx = mp.get_context("spawn")
    return _ProcessHandle(ctx.Process(
        target=_child_entry, args=(cfg, conn, stop_evt), daemon=True,
        name=f"capture-{cfg.get('camera_id', '?')}"))


class IsolatedFrameCapture:
    """Capturador de una cámara en proceso independiente.

    Interfaz compatible con ``LatestFrameCapture`` para el consumidor:
    ``read_latest(timeout)``, ``stats()`` y ``stop()``.
    """

    def __init__(
        self,
        url: str,
        *,
        camera_id: str = "",
        open_timeout_ms: int = 5000,
        read_timeout_ms: int = 5000,
        rtsp_transport: str = "tcp",
        n_threads: int = 1,
        max_read_fps: float = 0.0,
        stage_profiler=None,
        backoff_s: float = 1.0,
        backoff_max_s: float = 30.0,
        backoff_jitter: float = 0.25,
        stable_reset_s: float = 30.0,
        startup_delay_s: float = 0.0,
        metrics: CaptureMetrics | None = None,
        spawn: Callable | None = None,
        child: Callable | None = None,
        opener=None,
        clock=time.time,
        rng: random.Random | None = None,
        motion_cfg: dict | None = None,
        analysis_candidates: list | None = None,
        autostart: bool = True,
        name: str = "isolated-capture",
    ):
        self.url = url
        self.camera_id = str(camera_id or "")
        self.open_timeout_ms = max(1, int(open_timeout_ms))
        self.read_timeout_ms = max(1, int(read_timeout_ms))
        self.rtsp_transport = str(rtsp_transport or "tcp").lower()
        self.n_threads = max(0, int(n_threads or 0))
        try:
            self.max_read_fps = max(0.0, float(max_read_fps or 0.0))
        except (TypeError, ValueError):
            self.max_read_fps = 0.0
        self.stage_profiler = stage_profiler
        self._child_stage_profile = None
        self.backoff_s = max(0.0, float(backoff_s))
        self.backoff_max_s = max(self.backoff_s, float(backoff_max_s))
        self.backoff_jitter = max(0.0, min(1.0, float(backoff_jitter)))
        self.stable_reset_s = max(0.0, float(stable_reset_s))
        self.startup_delay_s = max(0.0, float(startup_delay_s))
        self._clock = clock
        self._wall = time.time
        self._rng = rng or random.Random()
        self._child_fn = child or _child_loop
        self._spawn = spawn or _default_spawn
        self._opener = opener
        self._name = name
        self.motion_cfg = dict(motion_cfg) if isinstance(motion_cfg, dict) else None
        self.analysis_candidates = (list(analysis_candidates)
                                    if analysis_candidates else None)
        self._resolved: dict | None = None
        self._resolved_gen = 0
        self._ctx = mp.get_context("spawn")

        self.metrics = metrics or CaptureMetrics(
            backend="isolated", transport=self.rtsp_transport,
            decoder_threads=self.n_threads)

        # Compatibilidad de atributos con el capturador en hilos.
        self.dropped = 0
        self.capture_lag_s = 0.0
        self.last_frame_ts = 0.0

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._shm: _ShmPair | None = None
        self._retired: list[_ShmPair] = []
        self._pending: tuple[int, int, float] | None = None
        self._pending_meta: dict | None = None
        self._has_new = False
        self._last_seq = 0

        self._proc = None
        self._conn = None
        self._stop_evt = None
        self._supervisor: threading.Thread | None = None
        self._stopping = False
        # Stderr por cámara (tmpfs): el padre lo drena y clasifica.
        self._stderr_path = os.path.join(
            "/dev/shm", f"rf-cap-{os.getpid()}-{self.camera_id or 'x'}.log")
        self._stderr_off = 0
        self._stderr_last_print: dict[str, float] = {}
        self._stderr_max_bytes = 128 * 1024

        if autostart:
            self.start()

    # -- interfaz pública ------------------------------------------------

    def start(self) -> None:
        if self._supervisor is not None and self._supervisor.is_alive():
            return
        self._stopping = False
        self._supervisor = threading.Thread(
            target=self._supervise, name=f"{self._name}-supervisor", daemon=True)
        self._supervisor.start()

    def read_latest(self, timeout: float = 0.0):
        """``(ok, frame, ts_captura, dropped)`` con el último frame publicado."""
        with self._cond:
            if not self._has_new and timeout and timeout > 0:
                self._cond.wait_for(
                    lambda: self._has_new or self._stopping, timeout)
            if not self._has_new or self._pending is None:
                return (False, None, 0.0, self.dropped)
            pair = self._shm
            seq, slot, ts = self._pending
            if pair is None:
                return (False, None, 0.0, self.dropped)
            # V4.2/Q02: mide la transferencia/copia hijo→runner (shm→RAM) en el
            # consumidor (el par shm no conoce el perfilador).
            prof = getattr(self, "stage_profiler", None)
            if prof is not None and getattr(prof, "enabled", False):
                from motor.core.profiling import cpu_now

                t_wall = time.perf_counter()
                t_cpu = cpu_now()
                try:
                    frame = pair.read(slot)
                finally:
                    prof.add("shm_transfer", time.perf_counter() - t_wall,
                             cpu_now() - t_cpu)
            else:
                frame = pair.read(slot)
            if frame is None:
                # Ranura ocupada por el hijo: se reintenta en la próxima vuelta
                # sin consumir el pendiente (no se pierde frescura).
                return (False, None, 0.0, self.dropped)
            self._has_new = False
            self._pending = None
            self._last_meta = self._pending_meta
            self._pending_meta = None
            self._last_seq = seq

        lag = max(0.0, self._wall() - float(ts))
        self.capture_lag_s = round(lag, 3)
        self.last_frame_ts = float(ts)
        self.metrics.frame_delivered(lag_s=lag)
        return (True, frame, float(ts), self.dropped)

    def resolved_info(self) -> dict | None:
        """Último resultado saneado de la escalera (sin URL ni credenciales)."""
        info = self._resolved
        return dict(info) if isinstance(info, dict) else None

    def take_frame_meta(self) -> dict | None:
        """Metadatos de movimiento del último fotograma entregado (o None)."""
        meta = getattr(self, "_last_meta", None)
        self._last_meta = None
        return meta if isinstance(meta, dict) else None

    # Atributos que `CameraWorker._sync_capture` lee como getattr: sin ellos el
    # estado mostraría reconexiones a 0 aunque el hijo las acumule.
    @property
    def reconnects(self) -> int:
        return int(self.metrics.reconnect_count)

    @property
    def frames_read(self) -> int:
        return int(self.metrics.frames_decoded)

    @property
    def last_error(self) -> str:
        return str(self.metrics.last_error or "")

    def stats(self) -> dict:
        snap = self.metrics.snapshot()
        return {
            "reconnects": int(snap.get("reconnect_count") or 0),
            "dropped": int(self.dropped),
            "frames_read": int(snap.get("decoded_total") or 0),
            "last_error": snap.get("last_error") or "",
            "last_error_category": snap.get("last_error_category") or "",
            "last_frame_ts": self.last_frame_ts or None,
            "capture_lag_s": round(float(self.capture_lag_s), 3),
            "transport": self.rtsp_transport,
            "decoder_threads": self.n_threads,
            "reconnect_reasons": dict(snap.get("reconnect_reasons") or {}),
            "child_alive": bool(self._proc is not None and self._proc.is_alive()),
            "child_restarts": int(snap.get("child_restart_count") or 0),
            "max_read_fps": self.max_read_fps,
            **({"stage_profile": self._child_stage_profile}
               if isinstance(self._child_stage_profile, dict) else {}),
            **snap,
        }

    def stop(self) -> None:
        self._stopping = True
        self._stop_evt_safe_set()
        conn = self._conn
        if conn is not None:
            try:
                conn.send({"t": "stop"})
            except Exception:  # noqa: BLE001
                pass
        proc = self._proc
        if proc is not None and proc.is_alive():
            proc.join(max(1.0, self.read_timeout_ms / 1000.0) + 2.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(1.0)
            if proc.is_alive():
                proc.kill()
                proc.join(1.0)
        with self._cond:
            self._cond.notify_all()
        sup = self._supervisor
        if sup is not None and sup.is_alive() and sup is not threading.current_thread():
            sup.join(2.0)
        self._drenar_stderr()
        self._close_shm()
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            os.unlink(self._stderr_path)
        except OSError:
            pass
        self.metrics.set_state("stopped")

    close = stop

    # -- supervisión -----------------------------------------------------

    def _stop_evt_safe_set(self) -> None:
        evt = self._stop_evt
        if evt is not None:
            try:
                evt.set()
            except Exception:  # noqa: BLE001
                pass

    def _cfg(self) -> dict:
        return {
            "url": self.url,
            "camera_id": self.camera_id,
            "open_ms": self.open_timeout_ms,
            "read_ms": self.read_timeout_ms,
            "transport": self.rtsp_transport,
            "n_threads": self.n_threads,
            "max_read_fps": self.max_read_fps,
            "backoff_s": self.backoff_s,
            "backoff_max_s": self.backoff_max_s,
            "jitter": self.backoff_jitter,
            "stable_reset_s": self.stable_reset_s,
            "stderr_path": self._stderr_path,
            "motion": self.motion_cfg,
            "analysis_candidates": self.analysis_candidates,
            "sub_max_width": float(_env_float_cap("RF_SUBSTREAM_MAX_WIDTH", 1280)),
            "probe_open_ms": int(_env_float_cap("RF_SUBSTREAM_PROBE_OPEN_MS", 6000)),
            "probe_read_ms": int(_env_float_cap("RF_SUBSTREAM_PROBE_READ_MS", 4000)),
        }

    def _backoff_actual(self, intento: int) -> float:
        base = min(self.backoff_max_s,
                   self.backoff_s * (2 ** max(0, intento)))
        if self.backoff_jitter > 0:
            delta = base * self.backoff_jitter
            base = max(0.0, base + self._rng.uniform(-delta, delta))
        return min(base, self.backoff_max_s)

    def _supervise(self) -> None:
        """Arranca el hijo, drena mensajes y lo reinicia solo si muere."""
        self.metrics.launched()
        intento = 0
        primero = True
        while not self._stopping:
            if primero and self.startup_delay_s > 0:
                # Arranque escalonado entre cámaras (evita 11 RTSP a la vez).
                fin = time.monotonic() + self.startup_delay_s
                while not self._stopping and time.monotonic() < fin:
                    time.sleep(min(0.05, max(0.0, fin - time.monotonic())))
                primero = False
            if self._stopping:
                break
            if self._proc is None or not self._proc.is_alive():
                if self._proc is not None:
                    # Murió solo: se cuenta y se cierra la memoria del hijo,
                    # que se recreará en el próximo layout.
                    self.metrics.child_exit(getattr(self._proc, "exitcode", None))
                    self._close_shm()
                    intento += 1
                    self.metrics.child_restart()
                    espera = self._backoff_actual(intento)
                    fin = time.monotonic() + espera
                    while not self._stopping and time.monotonic() < fin:
                        time.sleep(min(0.05, max(0.0, fin - time.monotonic())))
                    if self._stopping:
                        break
                if not self._lanzar():
                    intento += 1
                    time.sleep(min(1.0, self._backoff_actual(intento)))
                    continue
                intento = 0
            self._drenar(0.25)
            self._drenar_stderr()

    def _lanzar(self) -> bool:
        try:
            parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        except OSError:
            return False
        stop_evt = self._ctx.Event()
        cfg = self._cfg()
        try:
            if self._opener is not None:
                # Tests: el hijo corre en un hilo con un opener inyectado.
                proc = self._spawn_thread(child_conn, stop_evt, cfg)
            else:
                proc = self._spawn(cfg, child_conn, stop_evt)
            proc.start()
        except Exception as exc:  # noqa: BLE001
            self.metrics.error(sanitize_error(exc), "child_exit")
            try:
                parent_conn.close()
            except Exception:  # noqa: BLE001
                pass
            return False
        self._conn = parent_conn
        self._stop_evt = stop_evt
        self._proc = proc
        # Clave: la secuencia del hijo nuevo vuelve a empezar en 1. Sin este
        # reset, `_aplicar_frame` descartaría TODOS sus frames (seq <= último).
        self._reset_sequence()
        self.metrics.set_state("connecting")
        if self._opener is None:
            # Con spawn, el padre debe soltar el extremo del hijo para que el
            # EOF del pipe funcione si el proceso muere.
            try:
                child_conn.close()
            except Exception:  # noqa: BLE001
                pass
        return True

    def _spawn_thread(self, child_conn, stop_evt, cfg: dict) -> _ProcessHandle:
        """Adaptador de test: ejecuta el hijo en un hilo con opener inyectado."""
        hijo = self._child_fn
        opener = self._opener

        class _Hilo:
            def __init__(self):
                self._th = threading.Thread(
                    target=hijo, args=(child_conn, stop_evt, cfg, opener),
                    daemon=True)
                self.exitcode = None

            def start(self):
                self._th.start()

            def join(self, timeout=None):
                self._th.join(timeout)

            def is_alive(self):
                return self._th.is_alive()

            def terminate(self):
                stop_evt.set()

            def kill(self):
                stop_evt.set()

        return _ProcessHandle(_Hilo())

    def _drenar(self, timeout: float) -> None:
        """Procesa los mensajes pendientes del hijo (no bloquea más de timeout)."""
        conn = self._conn
        if conn is None:
            return
        limite = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                restante = max(0.0, limite - time.monotonic())
                if not conn.poll(restante):
                    return
                msg = conn.recv()
            except (EOFError, OSError):
                return
            except Exception:  # noqa: BLE001
                return
            if isinstance(msg, dict):
                self._aplicar(msg)
            if time.monotonic() >= limite:
                return

    def _drenar_stderr(self) -> None:
        """Lee lo nuevo del stderr del hijo, lo clasifica y lo rate-limita.

        Escribe en el journal como mucho una línea por categoría cada 60 s con
        el contador acumulado: un stream corrupto no puede inundar el journal.
        El mensaje se sanea con ``sanitize_message`` (sin URL ni credenciales).
        """
        ruta = self._stderr_path
        try:
            tamaño = os.path.getsize(ruta)
        except OSError:
            return
        if tamaño <= self._stderr_off:
            if tamaño < self._stderr_off:  # truncado externo
                self._stderr_off = 0
            return
        try:
            with open(ruta, "rb") as fh:
                fh.seek(self._stderr_off)
                datos = fh.read(64 * 1024)
        except OSError:
            return
        corte = datos.rfind(b"\n")
        if corte < 0:
            return
        bloque = datos[:corte + 1]
        self._stderr_off += len(bloque)
        for linea in bloque.decode("utf-8", "replace").splitlines():
            linea = linea.strip()
            if not linea:
                continue
            categoria = classify_error(linea)
            self.metrics.error(linea, categoria)
            ahora = time.monotonic()
            ultimo = self._stderr_last_print.get(categoria, 0.0)
            if (ahora - ultimo) >= 60.0:
                self._stderr_last_print[categoria] = ahora
                total = self.metrics.errors_by_category.get(categoria, 0)
                print(f"[stream] cam {self.camera_id} {categoria} "
                      f"(total {total}): {linea[:160]}", file=sys.stderr)
            else:
                self.metrics.suppress_stderr()
        if self._stderr_off >= self._stderr_max_bytes:
            try:
                with open(ruta, "wb"):
                    pass
            except OSError:
                pass
            self._stderr_off = 0

    def _aplicar(self, msg: dict) -> None:
        tipo = msg.get("t")
        if tipo == "layout":
            self._crear_layout(msg)
            return
        if tipo == "shm_ack":
            self._retirar_viejos()
            return
        if tipo == "frame":
            self._aplicar_frame(msg)
            return
        if tipo == "resolved":
            info = msg.get("info")
            if isinstance(info, dict):
                with self._cond:
                    self._resolved = dict(info)
                    self._resolved_gen += 1
                    self._cond.notify_all()
            return
        if tipo == "stats":
            if isinstance(msg.get("stage_profile"), dict):
                self._child_stage_profile = msg.get("stage_profile")
            self.metrics.merge_child_stats(msg)
            return
        if tipo == "error":
            self.metrics.error(msg.get("msg"), msg.get("category"))
            return
        if tipo == "disconnect":
            self.metrics.disconnect(msg.get("reason") or "desconocido",
                                    msg.get("category") or "")
            return
        # "bye" y otros: nada que hacer.

    def _crear_layout(self, msg: dict) -> None:
        shape = tuple(int(v) for v in (msg.get("shape") or ()))
        if len(shape) != 3 or min(shape) <= 0:
            return
        nuevo = None
        try:
            nuevo = _ShmPair(shape)
        except Exception as exc:  # noqa: BLE001
            self.metrics.error(sanitize_error(exc), "unknown")
            return
        viejo = None
        with self._cond:
            viejo = self._shm
            self._shm = nuevo
            self._has_new = False
            self._pending = None
            self.metrics.format_change()
            self._cond.notify_all()
        if viejo is not None:
            self._retired.append(viejo)
        # El hijo adjunta por nombre y confirma con "shm_ack"; sólo entonces se
        # libera el par viejo (si se unlinkeara antes, el hijo no podría
        # adjuntarlo en una reconexión).
        try:
            self._conn.send({"t": "shm", "slots": nuevo.names,
                             "ctrl": nuevo.ctrl_name, "shape": list(shape)})
        except Exception as exc:  # noqa: BLE001
            self.metrics.error(sanitize_error(exc), "child_exit")

    def _retirar_viejos(self) -> None:
        with self._lock:
            viejos, self._retired = self._retired, []
        for par in viejos:
            par.close()

    def _aplicar_frame(self, msg: dict) -> None:
        try:
            seq = int(msg.get("seq") or 0)
            slot = int(msg.get("slot") or 0)
            ts = float(msg.get("ts") or 0.0)
        except (TypeError, ValueError):
            return
        with self._cond:
            if seq <= self._last_seq:
                return
            if self._has_new:
                # El consumidor no recogió el anterior: se sustituye (eso es
                # exactamente el retraso que se quiere descartar).
                self.dropped += 1
                self.metrics.frame_replaced()
            self._pending = (seq, slot, ts)
            meta = msg.get("meta")
            self._pending_meta = meta if isinstance(meta, dict) else None
            self._has_new = True
            self._cond.notify_all()

    def _reset_sequence(self) -> None:
        """Reinicia la secuencia vista: un productor nuevo empieza en 1."""
        with self._cond:
            self._last_seq = 0
            self._pending = None
            self._has_new = False

    def _close_shm(self) -> None:
        with self._cond:
            pair, self._shm = self._shm, None
            viejos, self._retired = self._retired, []
            self._has_new = False
            self._pending = None
            self._last_seq = 0
        for par in [pair, *viejos]:
            if par is not None:
                par.close()
