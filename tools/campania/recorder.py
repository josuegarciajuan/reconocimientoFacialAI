"""Grabador independiente de evidencia por cámara (se ejecuta en producción).

Un hilo por cámara, sin compartir frames ni decisiones con `rf-stream`:

1. Abre el **substream** RTSP de la cámara (`subtype=1`); si no existe, cae al
   stream principal. Transporte TCP y timeout acotado.
2. Lee a `fps` objetivo: drena unos fotogramas (`drain_frames`) para no servir
   imágenes viejas de un búfer lleno y se queda con el último.
3. Escribe un segmento MJPG (`.avi` atómico) + manifiesto `.json` con el
   `recv_ts` real de cada fotograma cada `segment_s` segundos.
4. Nunca tumba el proceso entero: si una cámara falla, reconecta con backoff y
   deja constancia en el estado. Las demás siguen.

El estado agregado (`spool/state.json`) lo escribe el proceso principal cada
pocos segundos; `status` lo lee y `stop` crea `spool/STOP`.
"""
from __future__ import annotations

import os
import signal
import threading
import time

try:  # OpenCV solo es necesario para grabar; los tests puros no lo importan.
    import cv2
except Exception:  # pragma: no cover - entorno sin OpenCV
    cv2 = None  # type: ignore

from .config import CampaniaConfig, load_cameras, substream_url
from .segments import (build_manifest, dir_size_bytes, list_segments,
                       segment_paths, write_json_atomic)


def _now() -> float:
    return time.time()


def capture_options(timeout_s: float) -> str:
    """Opciones de FFmpeg para OpenCV.

    `timeout` va en **microsegundos**: con milisegundos el socket expira al
    instante y ninguna cámara abre (bug detectado en el smoke de producción).
    """
    return f"rtsp_transport;tcp|timeout;{int(float(timeout_s) * 1_000_000)}"


class RecorderState:
    """Estado compartido entre hilos (con lock y escritura atómica)."""

    def __init__(self, cfg: CampaniaConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self.started_at = _now()
        self.cameras: dict[str, dict] = {}
        self.extra: dict[str, object] = {}

    def init_camera(self, cam: str) -> None:
        with self._lock:
            self.cameras.setdefault(cam, {
                "camera_id": str(cam),
                "state": "starting",
                "last_frame_ts": 0.0,
                "frames_total": 0,
                "segments_total": 0,
                "bytes_total": 0,
                "reconnects": 0,
                "last_error": "",
                "last_error_ts": 0.0,
                "source": "",
                "width": 0,
                "height": 0,
                "fps_15s": 0.0,
                "_recent": [],
            })

    def update(self, cam: str, **kw) -> None:
        with self._lock:
            d = self.cameras.setdefault(str(cam), {"camera_id": str(cam)})
            d.update(kw)

    def bump(self, cam: str, frames: int = 0, segments: int = 0,
             bytes_: int = 0) -> None:
        with self._lock:
            d = self.cameras[str(cam)]
            d["frames_total"] = int(d.get("frames_total", 0)) + frames
            d["segments_total"] = int(d.get("segments_total", 0)) + segments
            d["bytes_total"] = int(d.get("bytes_total", 0)) + bytes_

    def note_frame(self, cam: str, ts: float) -> None:
        with self._lock:
            d = self.cameras[str(cam)]
            d["last_frame_ts"] = float(ts)
            recent = d.setdefault("_recent", [])
            recent.append(float(ts))
            corte = ts - 15.0
            while recent and recent[0] < corte:
                recent.pop(0)
            if len(recent) >= 2:
                d["fps_15s"] = round((len(recent) - 1) /
                                     max(1e-6, recent[-1] - recent[0]), 2)

    def snapshot(self) -> dict:
        with self._lock:
            cams = []
            for d in self.cameras.values():
                cams.append({k: v for k, v in d.items() if not k.startswith("_")})
            extra = dict(self.extra)
        cams.sort(key=lambda c: c["camera_id"])
        return {
            "started_at": self.started_at,
            "now": _now(),
            "elapsed_s": round(_now() - self.started_at, 1),
            "fps_target": self.cfg.fps,
            "segment_s": self.cfg.segment_s,
            "cameras": cams,
            "extra": extra,
        }

    def write(self) -> None:
        try:
            os.makedirs(self.cfg.spool_dir, exist_ok=True)
            write_json_atomic(self.cfg.state_file, self.snapshot())
        except OSError:
            pass


class CameraSegmentWriter:
    """Escribe un segmento MJPG y su manifiesto al cerrarse."""

    def __init__(self, cfg: CampaniaConfig, camera_id: str, source: str):
        self.cfg = cfg
        self.camera_id = str(camera_id)
        self.source = source
        self.start_ts = _now()
        self.avi, self.json = segment_paths(cfg.spool_dir, camera_id, self.start_ts)
        # OJO: OpenCV elige el contenedor por la extensión. `.part` no la tiene y
        # VideoWriter no abre (bug del primer smoke). `.part.avi` escribe un AVI
        # válido que `list_segments` ignora por no ser un segmento final.
        self._tmp = self.avi + ".part.avi"
        self._writer = None
        self._frames: list[float] = []
        self._width = 0
        self._height = 0
        self._dropped = 0
        self._failures: list[dict] = []

    def write(self, frame, ts: float) -> bool:
        if cv2 is None or frame is None:  # pragma: no cover
            return False
        # Reencuadrar ANTES de comparar tamaños: `_width/_height` guardan la
        # resolución ya reescalada. Comparar con el frame crudo hacía que toda
        # cámara que necesita reescalado (14 y 19) rotara un segmento por
        # fotograma.
        try:
            if frame.shape[1] > self.cfg.max_long_side:
                alto, ancho = frame.shape[:2]
                nuevo_ancho = int(self.cfg.max_long_side)
                nuevo_alto = max(1, int(round(alto * nuevo_ancho / ancho)))
                frame = cv2.resize(frame, (nuevo_ancho, nuevo_alto),
                                   interpolation=cv2.INTER_AREA)
        except Exception:
            return False
        alto, ancho = frame.shape[:2]
        if self._writer is not None and (self._width, self._height) != (ancho, alto):
            return False  # resolución cambió: cerrar y rotar
        if self._writer is None:
            os.makedirs(os.path.dirname(self._tmp), exist_ok=True)
            fourcc = cv2.VideoWriter_fourcc(*(self.cfg.fourcc or "XVID")[:4].ljust(4))
            writer = cv2.VideoWriter(self._tmp, fourcc, float(self.cfg.fps),
                                     (int(ancho), int(alto)))
            if not writer.isOpened():
                self._failures.append({"error": "writer_no_abre", "ts": round(ts, 3)})
                return False
            self._writer = writer
            self._width, self._height = int(ancho), int(alto)
        try:
            self._writer.write(frame)
        except Exception as exc:  # pragma: no cover
            self._failures.append({"error": f"write:{exc}"[:120], "ts": round(ts, 3)})
            return False
        self._frames.append(float(ts))
        return True

    def close(self) -> dict | None:
        if self._writer is not None:
            try:
                self._writer.release()
            except Exception:
                pass
            self._writer = None
        if not self._frames:
            for p in (self._tmp,):
                try:
                    os.remove(p)
                except OSError:
                    pass
            return None
        try:
            os.replace(self._tmp, self.avi)
        except OSError:
            return None
        meta = build_manifest(
            camera_id=self.camera_id,
            start_ts=self.start_ts,
            end_ts=self._frames[-1] if self._frames else self.start_ts,
            fps_target=self.cfg.fps,
            width=self._width,
            height=self._height,
            source=self.source,
            frames=self._frames,
            dropped_drain=self._dropped,
            failures=self._failures,
        )
        write_json_atomic(self.json, meta)
        info = {"avi": self.avi, "json": self.json,
                "bytes": os.path.getsize(self.avi), "n_frames": len(self._frames)}
        self._frames = []
        return info


class CameraRecorder(threading.Thread):
    def __init__(self, cam: dict, cfg: CampaniaConfig, state: RecorderState,
                 stop_event: threading.Event):
        super().__init__(name=f"campania-cam-{cam['cam']}", daemon=True)
        self.cam = str(cam["cam"])
        self.url = str(cam["url"])
        self.cfg = cfg
        self.state = state
        self.stop_event = stop_event

    # -- apertura de captura -------------------------------------------------
    def _open(self):
        urls = []
        if self.cfg.substream:
            urls.append(("substream", substream_url(self.url)))
        urls.append(("main", self.url))
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS",
                              capture_options(self.cfg.read_timeout_s))
        for source, url in urls:
            if self.stop_event.is_set():
                return None, None
            cap = cv2.VideoCapture(url)
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass
            if cap.isOpened():
                self.state.update(self.cam, source=source, state="streaming")
                return cap, source
            try:
                cap.release()
            except Exception:
                pass
        return None, None

    def run(self) -> None:  # noqa: C901 - bucle operativo, controlado
        if cv2 is None:  # pragma: no cover
            self.state.update(self.cam, state="error", last_error="opencv_no_disponible")
            return
        self.state.init_camera(self.cam)
        intervalo = 1.0 / float(self.cfg.fps)
        reconnects = 0
        while not self.stop_event.is_set():
            cap, source = self._open()
            if cap is None:
                self.state.update(self.cam, state="reconnect_wait",
                                  reconnects=reconnects,
                                  last_error="sin_captura", last_error_ts=_now())
                if self.stop_event.wait(self.cfg.reconnect_backoff_s):
                    break
                reconnects += 1
                continue
            try:
                self._loop(cap, source, intervalo)
            except Exception as exc:  # pragma: no cover - red/decoder
                self.state.update(self.cam, last_error=str(exc)[:160],
                                  last_error_ts=_now())
            finally:
                try:
                    cap.release()
                except Exception:
                    pass
            if self.stop_event.is_set():
                break
            reconnects += 1
            self.state.update(self.cam, reconnects=reconnects,
                              state="reconnecting")
            if self.stop_event.wait(self.cfg.reconnect_backoff_s):
                break
        self.state.update(self.cam, state="stopped")

    def _loop(self, cap, source: str, intervalo: float) -> None:
        writer = CameraSegmentWriter(self.cfg, self.cam, source)
        next_tick = _now()
        ultimo_error = ""
        try:
            while not self.stop_event.is_set():
                ahora = _now()
                restante = next_tick - ahora
                if restante > 0:
                    if self.stop_event.wait(min(restante, 0.2)):
                        break
                    continue
                next_tick += intervalo
                if next_tick < ahora:  # se acumuló retraso: reanclar
                    next_tick = ahora + intervalo
                # Drenar para quedarnos con el fotograma más fresco disponible.
                ok = True
                for _ in range(max(0, int(self.cfg.drain_frames))):
                    if not cap.grab():
                        ok = False
                        break
                if ok:
                    ok, frame = cap.retrieve()
                if not ok or frame is None:
                    ultimo_error = "lectura_vacia"
                    raise RuntimeError("lectura_vacia")
                ts = _now()
                if not writer.write(frame, ts):
                    if writer._writer is not None:
                        # Cambio de resolución: cerrar y rotar sin perder datos.
                        self._cerrar(writer)
                        writer = CameraSegmentWriter(self.cfg, self.cam, source)
                        continue
                    ultimo_error = "writer_rechaza_frame"
                    continue
                self.state.note_frame(self.cam, ts)
                self.state.bump(self.cam, frames=1)
                if ts - writer.start_ts >= float(self.cfg.segment_s):
                    self._cerrar(writer)
                    writer = CameraSegmentWriter(self.cfg, self.cam, source)
        finally:
            self._cerrar(writer)
            if ultimo_error:
                self.state.update(self.cam, last_error=ultimo_error,
                                  last_error_ts=_now())

    def _cerrar(self, writer: CameraSegmentWriter) -> None:
        info = writer.close()
        if info:
            self.state.bump(self.cam, segments=1, bytes_=int(info["bytes"]))
            self.state.update(self.cam, last_segment=os.path.basename(info["avi"]),
                              last_segment_frames=int(info["n_frames"]))


def enforce_spool_limit(cfg: CampaniaConfig, state: RecorderState | None = None) -> int:
    """Guarda de disco del spool: borra los segmentos completos más viejos.

    Es una red de emergencia si el puller deja de traer datos. Se registra en el
    estado como `spool_pruned` para que la auditoría sepa que hubo pérdida.
    """
    limite = int(cfg.spool_max_gb * (1024 ** 3))
    if limite <= 0:
        return 0
    try:
        total = dir_size_bytes(cfg.spool_dir)
    except OSError:
        return 0
    if total <= limite:
        return 0
    borrados = 0
    for s in list_segments(cfg.spool_dir):
        if total <= limite:
            break
        try:
            size = os.path.getsize(s["avi"])
        except OSError:
            size = 0
        for p in (s["avi"], s["json"]):
            try:
                os.remove(p)
                borrados += 1
            except OSError:
                pass
        total -= size
    if borrados and state is not None:
        with state._lock:
            state.extra["spool_pruned"] = int(
                state.extra.get("spool_pruned", 0)) + borrados
    return borrados


def run_recorder(cfg: CampaniaConfig, cameras: list[dict] | None = None) -> int:
    """Arranca el grabador hasta que aparezca `spool/STOP` o llegue SIGTERM."""
    if cv2 is None:  # pragma: no cover
        print("[campania] OpenCV no disponible; no se puede grabar")
        return 2
    os.makedirs(cfg.spool_dir, exist_ok=True)
    try:
        os.remove(cfg.stop_file)
    except OSError:
        pass
    cams = cameras if cameras is not None else load_cameras(cfg)
    if not cams:
        print("[campania] no hay cámaras activas para grabar")
        return 3
    stop_event = threading.Event()
    state = RecorderState(cfg)

    def _sig(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    hilos = [CameraRecorder(c, cfg, state, stop_event) for c in cams]
    for h in hilos:
        h.start()
    state.write()
    print(f"[campania] grabando {len(hilos)} cámaras a {cfg.fps} fps "
          f"en {cfg.spool_dir}")
    ultimo_disco = 0.0
    try:
        while not stop_event.is_set():
            if os.path.exists(cfg.stop_file):
                print("[campania] STOP detectado; cerrando segmentos…")
                stop_event.set()
                break
            if _now() - ultimo_disco >= 10.0:
                enforce_spool_limit(cfg, state)
                ultimo_disco = _now()
            state.write()
            if stop_event.wait(2.0):
                break
    finally:
        stop_event.set()
        for h in hilos:
            h.join(timeout=15.0)
        state.write()
        print("[campania] grabador detenido")
    return 0
