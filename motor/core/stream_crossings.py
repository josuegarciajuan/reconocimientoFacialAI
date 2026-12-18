"""Detección de cruces de línea sobre el stream en directo.

El pipeline clásico (`motor/procesa_video.py`) detecta cruces al analizar cada
clip grabado. En el modo `authority` del stream (`motor/stream_runner.py`) ya no
hay clips que analizar, así que el detector corre sobre los fotogramas que llegan
de la cámara. Este módulo lo conecta:

- carga las líneas de la cámara (vía `ws.php`, sin drivers de BD en Python),
- mantiene UN `CrossingEngine` por cámara (un MOG2 y un tracking común para
  todas sus líneas) sobre el fotograma reducido,
- transforma las líneas del lienzo del panel (`750×562`) al fotograma y los
  cruces de vuelta al lienzo,
- persiste foto + registro en `cruces_lineas` con el mismo contrato que el
  pipeline clásico, desde una cola dedicada para no bloquear la captura.

Reglas:
- La detección nunca debe tumbar la captura: todos los errores se aíslan.
- Todas las líneas se evalúan en cada fotograma (tiempo real); el refresco
  periódico solo actualiza la configuración de líneas.
"""
from __future__ import annotations

import collections
import os
import queue
import random
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Sequence

import cv2

from motor.cruces import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    CrossingConfig,
    CrossingEngine,
    Line,
)

ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
REFRESH_S = 30.0


def _project_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def random_code(n: int = 25) -> str:
    return "".join(random.choice(ALPHABET) for _ in range(n))


def _php_ws(ruta: str, *args: object) -> tuple[bool, str]:
    """Ejecuta `ws.php <args>`; devuelve (ok, stdout)."""
    try:
        proc = subprocess.run(
            ["php", os.path.join(ruta, "ws.php"), *[str(a) for a in args]],
            capture_output=True, text=True, timeout=30, cwd=ruta,
        )
    except (OSError, subprocess.SubprocessError):
        return False, ""
    return proc.returncode == 0, (proc.stdout or "").strip()


def load_lineas_from_ws(camara_id: str | int, ruta: str | None = None) -> list[Line]:
    """Líneas de una cámara (coordenadas del lienzo del panel)."""
    raiz = os.path.abspath(ruta or _project_root())
    ok, ids = _php_ws(raiz, "listado_lineas", camara_id)
    if not ok:
        return []
    lineas: list[Line] = []
    for lid in [x.strip() for x in ids.split(",") if x.strip()]:
        ok_c, coords = _php_ws(raiz, "coordenadas_linea", lid)
        if not ok_c:
            continue
        partes = coords.split(",")
        if len(partes) != 4:
            continue
        try:
            lineas.append(Line(
                float(partes[0]), float(partes[1]),
                float(partes[2]), float(partes[3]), line_id=lid,
            ))
        except ValueError:
            continue
    return lineas


@dataclass(frozen=True)
class StreamCrossing:
    """Un cruce detectado, en coordenadas del lienzo del panel.

    `body_track_key` identifica la pista corporal que cruzó (cámara:gen:track)
    y `body_bbox_norm` es su caja normalizada [x1,y1,x2,y2] en [0,1]; ambos
    permiten asociar el cruce con la cara del mismo cuerpo.
    """

    camera_id: str
    line: Line
    direction: int     # 1: A -> B ; 2: B -> A (mismo criterio que cruces.py)
    x: float
    y: float
    ts: float          # epoch del fotograma del cruce
    uid: str = ""
    body_track_key: str = ""
    body_bbox_norm: tuple[float, float, float, float] | None = None
    frame_idx: int = 0
    # Fotograma elegido como evidencia (el más cercano a la línea). Puede ser el
    # anterior a la lectura que confirmó el cruce (`frame_is_prev`).
    frame: object | None = None
    # Evento estimado por conteo de grupo (varias personas fundidas).
    group_member: bool = False
    estimated: bool = False


def _line_signature(lineas: Sequence[Line]) -> tuple:
    return tuple(
        (str(l.line_id), round(l.x1, 1), round(l.y1, 1),
         round(l.x2, 1), round(l.y2, 1))
        for l in lineas
    )


class CameraCrossingTracker:
    """Motor de cruces de una cámara alimentado fotograma a fotograma."""

    def __init__(
        self,
        camera_id: str | int,
        lineas: Sequence[Line],
        cfg: CrossingConfig | None = None,
        *,
        lines_provider: Callable[[str], Sequence[Line]] | None = None,
        refresh_s: float = REFRESH_S,
        clock: Callable[[], float] = time.time,
    ):
        self.camera_id = str(camera_id)
        self.lineas: list[Line] = list(lineas)
        self.base_cfg = cfg or CrossingConfig()
        self.lines_provider = lines_provider
        self.refresh_s = float(refresh_s)
        self.clock = clock
        self.total = 0
        self._lock = threading.Lock()
        self._signature = _line_signature(self.lineas)
        self._next_refresh = self.clock() + self.refresh_s
        self._dims: tuple[int, int, int, int] | None = None
        self._sx = 1.0
        self._sy = 1.0
        self._engine: CrossingEngine | None = None
        # Generación de pistas: cambia al reconstruir el motor (los track_id se
        # reinician). La clave corporal (cámara:gen:track) sigue siendo estable
        # mientras la pista vive.
        self._track_gen = random_code(6)
        self._frame_idx = 0
        # Correspondencia ts -> fotograma ORIGINAL de los últimos fotogramas:
        # el motor puede elegir como evidencia un fotograma de varios atrás
        # (cuando el cruce se confirma tarde), no solo el inmediatamente previo.
        self._recent_originals: collections.deque = collections.deque(maxlen=32)

    # -- líneas ---------------------------------------------------------

    def _maybe_refresh(self) -> None:
        """Recarga las líneas cada `refresh_s`; reconstruye solo si cambiaron."""
        if self.lines_provider is None:
            return
        now = self.clock()
        if now < self._next_refresh:
            return
        self._next_refresh = now + self.refresh_s
        try:
            nuevas = list(self.lines_provider(self.camera_id) or [])
        except Exception:  # noqa: BLE001 — sin BD se mantiene lo que haya
            return
        sig = _line_signature(nuevas)
        with self._lock:
            if sig != self._signature:
                self.lineas = nuevas
                self._signature = sig
                self._engine = None
                self._dims = None   # fuerza reconstrucción en el próximo frame

    # -- construcción del motor ----------------------------------------

    def _rebuild(self, proc_w: int, proc_h: int, orig_w: int, orig_h: int) -> None:
        # Escala fotograma procesado -> lienzo del panel (por eje).
        sx = (proc_w / CANVAS_WIDTH) if CANVAS_WIDTH else 1.0
        sy = (proc_h / CANVAS_HEIGHT) if CANVAS_HEIGHT else 1.0
        # `area_min/max` están en px² del fotograma completo; el stream procesa
        # una copia reducida cuyo contorno tiene area * (proc/orig)².
        factor_area = max(1e-6, (proc_w / orig_w if orig_w else 1.0)
                          * (proc_h / orig_h if orig_h else 1.0))
        cfg = replace(
            self.base_cfg,
            area_min=self.base_cfg.area_min * factor_area,
            area_max=self.base_cfg.area_max * factor_area,
        )
        # Las líneas y la geometría se quedan en el lienzo canónico.
        self._engine = CrossingEngine(self.lineas, cfg, coord_scale=(sx, sy))
        self._sx, self._sy = sx, sy
        self._dims = (proc_w, proc_h, orig_w, orig_h)
        # Los track_id empiezan de cero en el motor nuevo.
        self._track_gen = random_code(6)

    # -- procesamiento --------------------------------------------------

    def _record_original(self, ts: float, motion_frame, original_frame) -> None:
        """Recuerda el fotograma original de cada ts/objeto reducido."""
        original = original_frame if original_frame is not None else motion_frame
        self._recent_originals.append(
            (float(ts), id(motion_frame), original))

    def _original_for(self, ev):
        """Fotograma ORIGINAL correspondiente al fotograma elegido por el motor.

        Usa el timestamp del evento y, si no hay coincidencia, la identidad del
        fotograma reducido. Así la evidencia es de resolución completa aunque el
        motor haya elegido un fotograma de varios atrás.
        """
        for ts, mid, original in reversed(self._recent_originals):
            if ts == float(ev.timestamp) or mid == id(ev.frame):
                return original
        return ev.frame


    def process(self, frame, ts: float, *, original_size: tuple[int, int] | None = None,
                original_frame=None) -> list[StreamCrossing]:
        """Procesa un fotograma (reducido) y devuelve los cruces del instante.

        `original_size` es `(ancho, alto)` del fotograma completo de la cámara;
        si falta se asume que `frame` ya está a resolución original. Si se pasa
        `original_frame` (resolución completa), la evidencia del cruce se toma
        del fotograma original más cercano a la línea.
        """
        if self.lines_provider is not None:
            # Se refresca aunque no haya líneas: una línea dibujada en el panel
            # con el stream ya arrancado debe empezar a detectar sin reiniciar.
            self._maybe_refresh()
        if frame is None or not self.lineas:
            # V4/S06: sin líneas no hay cruces ni evidencia que rescatar; antes
            # se retenían 32 fotogramas ORIGINALES por cámara a resolución
            # completa (~5 GB en el servidor de producción) sin usarse.
            return []
        self._record_original(ts, frame, original_frame)
        try:
            proc_h, proc_w = frame.shape[:2]
        except (AttributeError, ValueError):
            return []
        orig_w, orig_h = original_size or (proc_w, proc_h)
        with self._lock:
            if self._engine is None or self._dims != (proc_w, proc_h, orig_w, orig_h):
                self._rebuild(proc_w, proc_h, orig_w, orig_h)
            engine = self._engine

        lineas_por_id = {str(l.line_id): l for l in self.lineas}
        eventos: list[StreamCrossing] = []
        for ev in engine.process(frame, ts):
            # El motor ya devuelve el punto en el espacio del lienzo.
            evidencia = self._original_for(ev)
            # Caja corporal normalizada [0,1] respecto al fotograma procesado
            # (escalado uniforme: equivale a la del fotograma real).
            bbox_norm = None
            if getattr(ev, "bbox", None) is not None:
                x, y, w, h = (float(v) for v in ev.bbox)
                if w > 0 and h > 0:
                    bbox_norm = (
                        max(0.0, min(1.0, x / proc_w)),
                        max(0.0, min(1.0, y / proc_h)),
                        max(0.0, min(1.0, (x + w) / proc_w)),
                        max(0.0, min(1.0, (y + h) / proc_h)),
                    )
            tid = int(getattr(ev, "track_id", 0))
            track_key = f"{self.camera_id}:{self._track_gen}:{tid}" if tid else ""
            eventos.append(StreamCrossing(
                camera_id=self.camera_id,
                line=lineas_por_id.get(str(ev.line_id), Line(0, 0, 0, 0,
                                                             line_id=ev.line_id)),
                direction=int(ev.direction),
                x=float(ev.x),
                y=float(ev.y),
                ts=float(ev.timestamp),
                uid=random_code(25),
                body_track_key=track_key,
                body_bbox_norm=bbox_norm,
                frame_idx=self._frame_idx,
                frame=evidencia,
                group_member=bool(getattr(ev, "group_member", False)),
                estimated=bool(getattr(ev, "estimated", False)),
            ))
        self._frame_idx += 1
        self.total += len(eventos)
        return eventos

    def active_tracks(self) -> list[dict]:
        """Pistas activas normalizadas: [{track_key, bbox:[x1,y1,x2,y2], ts}]."""
        with self._lock:
            engine = self._engine
            dims = self._dims
            gen = self._track_gen
        if engine is None or dims is None:
            return []
        proc_w, proc_h = dims[0], dims[1]
        if proc_w <= 0 or proc_h <= 0:
            return []
        out = []
        for t in engine.snapshot_tracks():
            bbox = t.get("bbox")
            if not bbox:
                continue
            x, y, w, h = (float(v) for v in bbox)
            if w <= 0 or h <= 0:
                continue
            out.append({
                "track_key": f"{self.camera_id}:{gen}:{int(t['track_id'])}",
                "bbox": [
                    max(0.0, min(1.0, x / proc_w)),
                    max(0.0, min(1.0, y / proc_h)),
                    max(0.0, min(1.0, (x + w) / proc_w)),
                    max(0.0, min(1.0, (y + h) / proc_h)),
                ],
                "ts": float(t.get("last_ts") or 0.0),
            })
        return out

    def stats(self) -> dict:
        stats = self._engine.stats() if self._engine is not None else {}
        return {
            "camera_id": self.camera_id,
            "lines": len(self.lineas),
            "total": int(self.total),
            **stats,
        }


def persist_crossing(ruta: str, crossing: StreamCrossing, frame) -> bool:
    """Guarda la foto del cruce y lo registra en `cruces_lineas`.

    Mismo contrato que `procesa_video.guardar_cruce`: JPEG en
    `motor/fotos_lineas/<linea_id>/<uid>.jpg` y `ws.php guarda_cruce` con
    (linea_id, fecha, direccion, x, y, uid) en coordenadas del lienzo.
    Devuelve True si el registro se pudo escribir; si el INSERT falla, se retira
    la foto para no dejar huérfanos.
    """
    if frame is None:
        return False
    # La evidencia elegida (la más cercana a la línea) manda sobre el fotograma
    # actual que llega desde el hilo de captura.
    frame = getattr(crossing, "frame", None) if getattr(crossing, "frame", None) is not None else frame
    line_id = str(getattr(crossing.line, "line_id", "") or "")
    if not line_id:
        return False
    raiz = os.path.abspath(ruta)
    out_dir = os.path.join(raiz, "motor", "fotos_lineas", line_id)
    try:
        os.makedirs(out_dir, exist_ok=True)
        uid = str(getattr(crossing, "uid", "") or "") or random_code()
        jpg = os.path.join(out_dir, uid + ".jpg")
        if not cv2.imwrite(jpg, frame):
            return False
    except Exception:  # noqa: BLE001 — E/S nunca debe romper la captura
        return False

    fecha = datetime.fromtimestamp(float(crossing.ts)).strftime("%Y-%m-%d %H:%M:%S")
    bbox = getattr(crossing, "body_bbox_norm", None) or (None, None, None, None)
    ok, _ = _php_ws(
        raiz, "guarda_cruce_v2", line_id, fecha, str(int(crossing.direction)),
        str(int(round(crossing.x))), str(int(round(crossing.y))), uid,
        repr(float(crossing.ts)),
        "",
        "" if getattr(crossing, "frame_idx", None) is None else str(int(crossing.frame_idx)),
        str(getattr(crossing, "body_track_key", "") or ""),
        "" if bbox[0] is None else repr(float(bbox[0])),
        "" if bbox[1] is None else repr(float(bbox[1])),
        "" if bbox[2] is None else repr(float(bbox[2])),
        "" if bbox[3] is None else repr(float(bbox[3])),
    )
    if not ok:
        # Compatibilidad con ws.php antiguo (sin guarda_cruce_v2).
        ok, _ = _php_ws(
            raiz, "guarda_cruce", line_id, fecha, str(int(crossing.direction)),
            str(int(round(crossing.x))), str(int(round(crossing.y))), uid,
        )
    if not ok:
        try:
            os.remove(jpg)
        except OSError:
            pass
    return ok


class CrossingWriter:
    """Cola acotada que persiste cruces fuera del hilo de captura.

    El hilo RTSP solo copia el fotograma y encola. Si la cola está llena se
    descarta el evento (y se contabiliza): perder un cruce es preferible a
    bloquear la captura y arrastrar todas las cámaras.
    """

    def __init__(self, ruta: str, persist: Callable | None = None,
                 max_queue: int = 8, workers: int = 1):
        self.ruta = os.path.abspath(ruta)
        self.persist = persist or persist_crossing
        self.max_queue = max(1, int(max_queue))
        self._q: queue.Queue = queue.Queue(maxsize=self.max_queue)
        self._workers = max(1, int(workers))
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._started = False
        self.saved = 0
        self.errors = 0
        self.dropped = 0
        self.enqueued = 0

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            for i in range(self._workers):
                th = threading.Thread(target=self._loop, name=f"crossing-writer-{i}",
                                      daemon=True)
                th.start()
                self._threads.append(th)
            self._started = True

    def submit(self, crossing: StreamCrossing, frame) -> bool:
        if frame is None:
            return False
        self.start()
        if getattr(crossing, "frame", None) is not None:
            frame = crossing.frame
        try:
            copia = frame.copy() if hasattr(frame, "copy") else frame
        except Exception:  # noqa: BLE001
            copia = frame
        try:
            self._q.put_nowait((crossing, copia))
        except queue.Full:
            with self._lock:
                self.dropped += 1
            return False
        with self._lock:
            self.enqueued += 1
        return True

    def _loop(self) -> None:
        while True:
            item = self._q.get()
            try:
                if item is None:
                    return
                crossing, frame = item
                try:
                    ok = bool(self.persist(self.ruta, crossing, frame))
                except Exception:  # noqa: BLE001 — un cruce no puede tumbar el hilo
                    ok = False
                with self._lock:
                    if ok:
                        self.saved += 1
                    else:
                        self.errors += 1
            finally:
                self._q.task_done()

    def stop(self, timeout: float = 10.0) -> None:
        """Vacía la cola y detiene los hilos."""
        with self._lock:
            if not self._started:
                return
            self._started = False
            threads = list(self._threads)
            self._threads = []
        for _ in threads:
            self._q.put(None)
        for th in threads:
            th.join(timeout=timeout)

    def stats(self) -> dict:
        return {
            "pending": self._q.qsize(),
            "enqueued": self.enqueued,
            "saved": self.saved,
            "errors": self.errors,
            "dropped": self.dropped,
            "max_queue": self.max_queue,
        }
