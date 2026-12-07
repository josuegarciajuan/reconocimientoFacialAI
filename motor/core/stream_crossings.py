"""Detección de cruces de línea sobre el stream en directo.

El pipeline clásico (`motor/procesa_video.py`) detecta cruces al analizar cada
clip grabado. En el modo `authority` del stream (`motor/stream_runner.py`) ya no
hay clips que analizar, así que el detector tiene que correr sobre los
fotogramas que llegan de la cámara. Este módulo lo conecta:

- carga las líneas de la cámara (vía `ws.php`, sin drivers de BD en Python),
- mantiene un `CrossingDetector` (MOG2 + tracking de `motor/cruces.py`) por
  línea sobre un fotograma reducido (mismo factor que usa el worker),
- devuelve los cruces en coordenadas del fotograma ORIGINAL (las que espera el
  panel y `cruces_lineas`),
- persiste foto + registro en `cruces_lineas` con el mismo contrato que el
  pipeline clásico (`motor/fotos_lineas/<linea>/<uid>.jpg` + `ws.php
  guarda_cruce`).

Reglas:
- La detección es barata comparada con la inferencia, pero nunca debe tumbar la
  captura: todos los errores se aíslan en el worker.
- Los umbrales (`RF_CRUCE_*`) se escalan con la resolución del fotograma
  procesado: `area_min` está expresado en píxeles del fotograma completo, y el
  stream trabaja sobre una copia reducida.
"""
from __future__ import annotations

import os
import random
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Sequence

import cv2

from motor.cruces import CrossingConfig, CrossingDetector, Line

ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_REFRESH_S = 300.0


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
    """Líneas de una cámara con el mismo contrato que `procesa_video.cargar_lineas`.

    No importa `motor.procesa_video` a propósito: ese módulo arrastra la
    inferencia (torch/insightface) y este código corre en el hilo de captura.
    """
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
    """Un cruce detectado, en coordenadas del fotograma original."""

    camera_id: str
    line: Line
    direction: int     # 1: A -> B ; 2: B -> A (mismo criterio que cruces.py)
    x: float
    y: float
    ts: float          # epoch del fotograma del cruce


def _line_signature(lineas: Sequence[Line]) -> tuple:
    return tuple(
        (str(l.line_id), round(l.x1, 1), round(l.y1, 1),
         round(l.x2, 1), round(l.y2, 1))
        for l in lineas
    )


class CameraCrossingTracker:
    """Detectores de cruce de una cámara, alimentados fotograma a fotograma."""

    def __init__(
        self,
        camera_id: str | int,
        lineas: Sequence[Line],
        cfg: CrossingConfig | None = None,
        *,
        lines_provider: Callable[[str], Sequence[Line]] | None = None,
        refresh_s: float = _REFRESH_S,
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
        self._detectors: list[CrossingDetector] = []
        self._lines_scaled: list[Line] = []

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
                self._dims = None   # fuerza reconstrucción en el próximo frame

    # -- construcción de detectores ------------------------------------

    def _rebuild(self, proc_w: int, proc_h: int, orig_w: int, orig_h: int) -> None:
        sx = (proc_w / orig_w) if orig_w > 0 else 1.0
        sy = (proc_h / orig_h) if orig_h > 0 else 1.0
        # `area_min`/`area_max` están en px² del fotograma COMPLETO; al procesar
        # una copia reducida el área del contorno cae con sx*sy. Sin este ajuste
        # un objeto válido quedaría por debajo del mínimo y no habría cruces.
        escala_area = max(sx * sy, 1e-6)
        escala_dist = max((sx + sy) / 2.0, 1e-6)
        cfg = replace(
            self.base_cfg,
            area_min=self.base_cfg.area_min * escala_area,
            area_max=self.base_cfg.area_max * escala_area,
            hysteresis=self.base_cfg.hysteresis * escala_dist,
        )
        self._lines_scaled = [
            Line(l.x1 * sx, l.y1 * sy, l.x2 * sx, l.y2 * sy, line_id=l.line_id)
            for l in self.lineas
        ]
        self._detectors = [CrossingDetector(l, cfg) for l in self._lines_scaled]
        self._sx, self._sy = sx, sy
        self._dims = (proc_w, proc_h, orig_w, orig_h)

    # -- procesamiento --------------------------------------------------

    def process(self, frame, ts: float, *, original_size: tuple[int, int] | None = None
                ) -> list[StreamCrossing]:
        """Procesa un fotograma (reducido) y devuelve los cruces del instante.

        `original_size` es `(ancho, alto)` del fotograma completo de la cámara;
        si falta se asume que `frame` ya está a resolución original.
        """
        if self.lines_provider is not None:
            # Se refresca aunque no haya líneas: una línea dibujada en el panel
            # con el stream ya arrancado debe empezar a detectar sin reiniciar.
            self._maybe_refresh()
        if frame is None or not self.lineas:
            return []
        try:
            proc_h, proc_w = frame.shape[:2]
        except (AttributeError, ValueError):
            return []
        orig_w, orig_h = original_size or (proc_w, proc_h)
        with self._lock:
            if self._dims != (proc_w, proc_h, orig_w, orig_h):
                self._rebuild(proc_w, proc_h, orig_w, orig_h)
            detectores = list(self._detectors)
            lineas = list(self.lineas)

        eventos: list[StreamCrossing] = []
        for det, linea in zip(detectores, lineas):
            for ev in det.process(frame, ts):
                eventos.append(StreamCrossing(
                    camera_id=self.camera_id,
                    line=linea,
                    direction=int(ev.direction),
                    x=float(ev.x) / self._sx if self._sx else float(ev.x),
                    y=float(ev.y) / self._sy if self._sy else float(ev.y),
                    ts=float(ts),
                ))
        self.total += len(eventos)
        return eventos

    def stats(self) -> dict:
        return {
            "camera_id": self.camera_id,
            "lines": len(self.lineas),
            "total": int(self.total),
        }


def persist_crossing(ruta: str, crossing: StreamCrossing, frame) -> bool:
    """Guarda la foto del cruce y lo registra en `cruces_lineas`.

    Mismo contrato que `procesa_video.guardar_cruce`: JPEG en
    `motor/fotos_lineas/<linea_id>/<uid>.jpg` y `ws.php guarda_cruce` con
    (linea_id, fecha, direccion, x, y, uid). Devuelve True si el registro se
    pudo escribir; si el INSERT falla, se retira la foto para no dejar huérfanos.
    """
    if frame is None:
        return False
    line_id = str(getattr(crossing.line, "line_id", "") or "")
    if not line_id:
        return False
    raiz = os.path.abspath(ruta)
    out_dir = os.path.join(raiz, "motor", "fotos_lineas", line_id)
    try:
        os.makedirs(out_dir, exist_ok=True)
        uid = random_code()
        jpg = os.path.join(out_dir, uid + ".jpg")
        if not cv2.imwrite(jpg, frame):
            return False
    except Exception:  # noqa: BLE001 — E/S nunca debe romper la captura
        return False

    fecha = datetime.fromtimestamp(float(crossing.ts)).strftime("%Y-%m-%d %H:%M:%S")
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
