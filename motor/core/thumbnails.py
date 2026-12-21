"""Miniaturas del panel generadas por el motor (V4.3/T06, D4).

El runner escribe `admin/fotos_camara/<id>.jpg` desde el último fotograma que
ya tiene del substream (sin abrir conexiones RTSP nuevas), cada
``RF_THUMB_EVERY_S`` segundos (default 30) y escalonado entre cámaras (nunca
42 a la vez). Misma ruta, ancho (`snapshot_ancho()` = RF_SNAP_WIDTH o 640),
JPEG q80 y escritura atómica (.tmp → rename) que dofoto.py; permisos legibles
por www-data (0644 + chown www-data si existe).

`dofoto.py` / `rf-snapshots.timer` quedan como respaldo para cámaras sin
fotogramas recientes del motor (parado, cámara caída, refresco manual).
"""
from __future__ import annotations

import os
import threading
import time

_DEFAULT_WIDTH = 640
_DEFAULT_QUALITY = 80


def _env_float(name: str, default: float) -> float:
    try:
        v = os.environ.get(name)
        if v is None or str(v).strip() == "":
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _safe_id(cam) -> str:
    s = "".join(ch for ch in str(cam) if ch.isalnum() or ch in "._-")
    return s or "x"


class ThumbnailWriter:
    """Escribe miniaturas escalonadas desde los fotogramas del motor."""

    def __init__(
        self,
        *,
        project_root: str,
        cameras: list[str],
        frame_provider,
        width: int | None = None,
        quality: int | None = None,
        every_s: float | None = None,
        stagger_s: float | None = None,
        owner: str = "www-data",
        clock=time.time,
    ):
        self.project_root = str(project_root)
        self.dir = os.path.join(self.project_root, "admin", "fotos_camara")
        self.cameras = [str(c) for c in cameras]
        self.frame_provider = frame_provider
        self.width = int(width if width is not None else _env_float(
            "RF_SNAP_WIDTH", _DEFAULT_WIDTH))
        if self.width < 160:
            self.width = _DEFAULT_WIDTH
        self.quality = int(quality if quality is not None else _env_float(
            "RF_SNAP_QUALITY", _DEFAULT_QUALITY))
        self.quality = min(100, max(1, self.quality))
        self.every_s = max(5.0, float(every_s if every_s is not None
                                      else _env_float("RF_THUMB_EVERY_S", 30.0)))
        self.stagger_s = max(0.1, float(stagger_s if stagger_s is not None
                                        else _env_float("RF_THUMB_STAGGER_S", 0.5)))
        self.owner = str(owner or "")
        self.clock = clock
        self._last: dict[str, float] = {}
        self._cursor = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.written = 0
        self.errors = 0
        self.skipped_no_frame = 0
        self.last_error = ""
        self._uid = None
        self._gid = None
        if self.owner:
            try:
                import pwd

                pw = pwd.getpwnam(self.owner)
                self._uid, self._gid = pw.pw_uid, pw.pw_gid
            except Exception:  # noqa: BLE001
                self._uid = self._gid = None

    # -- rutas/permisos -------------------------------------------------

    def path_for(self, cam: str) -> str:
        return os.path.join(self.dir, _safe_id(cam) + ".jpg")

    def _ensure_dir(self) -> None:
        os.makedirs(self.dir, exist_ok=True)
        try:
            os.chmod(self.dir, 0o775)
        except OSError:
            pass
        if self._gid is not None:
            try:
                os.chown(self.dir, -1, self._gid)
            except OSError:
                pass

    # -- escritura ------------------------------------------------------

    def _encode(self, frame) -> bytes | None:
        import cv2

        try:
            h, w = frame.shape[:2]
            if int(w) > self.width:
                nh = max(1, int(round(h * self.width / float(w))))
                frame = cv2.resize(frame, (self.width, nh),
                                   interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame,
                                   [cv2.IMWRITE_JPEG_QUALITY, self.quality])
            return buf.tobytes() if ok else None
        except Exception:
            return None

    def write_camera(self, cam: str, frame=None, now: float | None = None) -> bool:
        """Escribe la miniatura de una cámara (atómica). Devuelve True si ok."""
        if frame is None:
            provider = self.frame_provider
            try:
                frame = provider(cam) if callable(provider) else None
            except Exception:  # noqa: BLE001
                frame = None
        if frame is None:
            self.skipped_no_frame += 1
            return False
        data = self._encode(frame)
        if not data:
            self.errors += 1
            self.last_error = f"encode_failed cam={_safe_id(cam)}"
            return False
        try:
            self._ensure_dir()
            target = self.path_for(cam)
            tmp = target + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            try:
                os.chmod(tmp, 0o644)
            except OSError:
                pass
            if self._uid is not None:
                try:
                    os.chown(tmp, self._uid, self._gid)
                except OSError:
                    pass
            os.replace(tmp, target)
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            self.last_error = f"write_failed: {type(exc).__name__}"
            return False
        self.written += 1
        self._last[str(cam)] = float(now if now is not None else self.clock())
        return True

    # -- planificación escalonada --------------------------------------

    def due_cameras(self, now: float | None = None) -> list[str]:
        now = float(now if now is not None else self.clock())
        with self._lock:
            out = []
            for cam in self.cameras:
                last = self._last.get(cam)
                if last is None or (now - last) >= self.every_s:
                    out.append(cam)
            return out

    def tick_once(self, now: float | None = None) -> str | None:
        """Escribe como mucho UNA cámara vencida (escalonado, coste acotado)."""
        now = float(now if now is not None else self.clock())
        with self._lock:
            if not self.cameras:
                return None
            n = len(self.cameras)
            for step in range(n):
                idx = (self._cursor + step) % n
                cam = self.cameras[idx]
                last = self._last.get(cam)
                if last is None or (now - last) >= self.every_s:
                    self._cursor = (idx + 1) % n
                    break
            else:
                return None
        try:
            ok = self.write_camera(cam, now=now)
        except Exception:  # noqa: BLE001
            self.errors += 1
            return None
        if ok:
            return cam
        # Sin fotograma: se reprograma para no reintentar en cada tick.
        with self._lock:
            self._last[str(cam)] = now
        return None

    # -- hilo -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="thumbs",
                                        daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(self.stagger_s)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=timeout)

    def stats(self) -> dict:
        now = self.clock()
        ages = {}
        for cam in self.cameras:
            last = self._last.get(cam)
            ages[cam] = round(max(0.0, now - last), 1) if last is not None else None
        return {
            "enabled": True,
            "every_s": self.every_s,
            "stagger_s": self.stagger_s,
            "width": self.width,
            "quality": self.quality,
            "written": self.written,
            "errors": self.errors,
            "skipped_no_frame": self.skipped_no_frame,
            "last_error": self.last_error,
            "age_s": ages,
        }
