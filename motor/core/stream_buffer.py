"""Búfer circular de fotogramas en RAM para el pipeline de stream.

Reemplaza la cola de MP4 por una ventana temporal acotada por segundos y por
bytes. Los fotogramas marcados como *pinned* (candidatos aún no persistidos o
confirmados) **nunca** se desalojan por presión normal: si solo quedan fijados y
se supera el límite, el búfer incrementa `overflow_events` para que la capa
superior lo resuelva con el spool durable, en lugar de perder evidencia.

Módulo sin dependencias de OpenCV ni de modelos: testeable en aislamiento.
"""
from __future__ import annotations

import collections
import dataclasses
import functools
import os
import threading


@dataclasses.dataclass(slots=True)
class BufferedFrame:
    """Un fotograma JPEG retenido en RAM.

    Campos aditivos (V3/F5) compatibles con el contrato anterior: permiten
    conservar metadatos de resolución original vs análisis sin romper sidecars.
    """

    frame_idx: int
    frame_ts: float
    jpeg: bytes
    quality: float = 0.0
    motion_ratio: float = 0.0
    pins: int = 0
    source: str = ""
    original_size: tuple | None = None
    analysis_size: tuple | None = None
    crop_origin: tuple = (0.0, 0.0)
    scale_x: float = 1.0
    scale_y: float = 1.0

    @property
    def nbytes(self) -> int:
        return len(self.jpeg)

    @property
    def pinned(self) -> bool:
        return self.pins > 0


class StreamRingBuffer:
    """Ventana acotada de fotogramas JPEG ordenados por índice.

    - Un mismo `frame_idx` se sobrescribe.
    - La evicción es siempre del fotograma no fijado más antiguo.
    - El límite temporal se mide contra el fotograma más reciente.
    """

    def __init__(self, max_seconds: float = 45.0, max_bytes: int = 64 * 1024 * 1024):
        self.max_seconds = max(1.0, float(max_seconds))
        self.max_bytes = max(1024, int(max_bytes))
        self._frames: "collections.OrderedDict[int, BufferedFrame]" = collections.OrderedDict()
        self._bytes = 0
        self.overflow_events = 0
        self.evicted = 0
        # V4.2/Q03: el búfer lo escriben ahora el hilo de la cámara y el hilo
        # de sesiones HQ (y lo leen inferencia/supervisor): proteger el estado.
        self._lock = threading.RLock()

    # -- escritura ------------------------------------------------------

    def push(
        self,
        frame_idx: int,
        frame_ts: float,
        jpeg: bytes,
        *,
        quality: float = 0.0,
        motion_ratio: float = 0.0,
        source: str = "",
        original_size=None,
        analysis_size=None,
        crop_origin=(0.0, 0.0),
        scale_x: float = 1.0,
        scale_y: float = 1.0,
    ) -> list[BufferedFrame]:
        """Añade un fotograma y devuelve los desalojados (no fijados)."""
        frame_idx = int(frame_idx)
        old = self._frames.get(frame_idx)
        if old is not None:
            self._bytes -= old.nbytes
            self._frames.pop(frame_idx, None)

        frame = BufferedFrame(
            frame_idx=frame_idx,
            frame_ts=float(frame_ts),
            jpeg=bytes(jpeg),
            quality=float(quality),
            motion_ratio=float(motion_ratio),
            source=str(source or ""),
            original_size=tuple(original_size) if original_size else None,
            analysis_size=tuple(analysis_size) if analysis_size else None,
            crop_origin=(float(crop_origin[0]), float(crop_origin[1]))
            if crop_origin else (0.0, 0.0),
            scale_x=float(scale_x or 1.0),
            scale_y=float(scale_y or 1.0),
        )
        self._frames[frame_idx] = frame
        self._bytes += frame.nbytes
        return self._evict(frame.frame_ts, protect_idx=frame_idx)

    def _evict(self, newest_ts: float, protect_idx: int) -> list[BufferedFrame]:
        """Desaloja del más antiguo al más nuevo, saltando fijados y el recién añadido."""
        removed: list[BufferedFrame] = []
        cutoff = newest_ts - self.max_seconds

        for idx in list(self._frames.keys()):
            over_time = self._frames[idx].frame_ts < cutoff
            over_bytes = self._bytes > self.max_bytes
            if not (over_time or over_bytes):
                break
            if idx == protect_idx:
                continue
            frame = self._frames[idx]
            if frame.pinned:
                continue
            self._drop(idx)
            removed.append(frame)
            self.evicted += 1

        if self._bytes > self.max_bytes:
            self.overflow_events += 1
        return removed

    def _drop(self, frame_idx: int) -> BufferedFrame | None:
        frame = self._frames.pop(frame_idx, None)
        if frame is not None:
            self._bytes -= frame.nbytes
        return frame

    # -- fijado (reserva) ----------------------------------------------

    def pin(self, frame_idx: int) -> bool:
        frame = self._frames.get(int(frame_idx))
        if frame is None:
            return False
        frame.pins += 1
        return True

    def unpin(self, frame_idx: int) -> bool:
        frame = self._frames.get(int(frame_idx))
        if frame is None or frame.pins <= 0:
            return False
        frame.pins -= 1
        return True

    # -- lectura --------------------------------------------------------

    def get(self, frame_idx: int) -> BufferedFrame | None:
        return self._frames.get(int(frame_idx))

    def frames_between(self, ts0: float, ts1: float) -> list[BufferedFrame]:
        lo, hi = (float(ts0), float(ts1)) if ts0 <= ts1 else (float(ts1), float(ts0))
        return [f for f in self._frames.values() if lo <= f.frame_ts <= hi]

    def clear(self) -> int:
        n = len(self._frames)
        self._frames.clear()
        self._bytes = 0
        return n

    # -- métricas -------------------------------------------------------

    def stats(self) -> dict[str, float | int]:
        frames = list(self._frames.values())
        pinned = sum(1 for f in frames if f.pinned)
        pinned_bytes = sum(f.nbytes for f in frames if f.pinned)
        return {
            "frames": len(frames),
            "bytes": self._bytes,
            "pinned": pinned,
            "pinned_bytes": pinned_bytes,
            "max_seconds": self.max_seconds,
            "max_bytes": self.max_bytes,
            "oldest_ts": frames[0].frame_ts if frames else 0.0,
            "newest_ts": frames[-1].frame_ts if frames else 0.0,
            "evicted": self.evicted,
            "overflow_events": self.overflow_events,
            "over_capacity": self._bytes > self.max_bytes,
        }

    def __len__(self) -> int:
        return len(self._frames)


def _lock_seguro(fn):
    @functools.wraps(fn)
    def _envuelto(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return _envuelto


for _metodo in ("push", "pin", "unpin", "get", "frames_between", "clear",
                "stats", "_drop"):
    setattr(StreamRingBuffer, _metodo, _lock_seguro(getattr(StreamRingBuffer, _metodo)))



# ---------------------------------------------------------------------------
# V3/F5: conservación de resolución original y geometría análisis↔original
# ---------------------------------------------------------------------------


def _tamano_imagen(img) -> tuple[int, int]:
    """(ancho, alto) de un ndarray/objeto con shape; (0,0) si no es válido."""
    shape = getattr(img, "shape", None)
    try:
        h, w = int(shape[0]), int(shape[1])
    except (TypeError, ValueError, IndexError):
        return (0, 0)
    return (w, h) if w > 0 and h > 0 else (0, 0)


def scale_factors(analysis_size, original_size) -> tuple[float, float]:
    """Factores (sx, sy) para pasar de espacio de análisis a original."""
    aw, ah = float(analysis_size[0]), float(analysis_size[1])
    ow, oh = float(original_size[0]), float(original_size[1])
    if aw <= 0 or ah <= 0:
        return (1.0, 1.0)
    return (ow / aw, oh / ah)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def transform_box_to_original(
    box,
    *,
    analysis_size,
    original_size,
    region_size=None,
    crop_origin=(0.0, 0.0),
    normalized: bool = False,
    margin: float = 0.0,
    clamp: bool = True,
    round_ints: bool = False,
) -> tuple[float, float, float, float]:
    """Transforma una caja del espacio de ANÁLISIS al espacio ORIGINAL.

    - ``analysis_size``: (w, h) de la imagen de análisis.
    - ``original_size``: (w, h) de la imagen original completa.
    - ``region_size``: (w, h) de la región original que cubre el análisis
      (por defecto ``original_size``). Permite análisis reducido o recortado.
    - ``crop_origin``: origen (x, y) de la región dentro del original.
    - ``normalized=True``: la caja viene en fracciones 0..1 del análisis.
    - ``margin``: fracción de expansión del lado (p. ej. 0.1 = 10 % por lado),
      aplicada ya en coordenadas originales.
    - ``clamp``: recorta a los límites del original.
    - No aplica el ROI dos veces: solo añade ``crop_origin`` una vez.
    """
    if box is None or len(box) != 4:
        raise ValueError("caja inválida")
    x1, y1, x2, y2 = (float(v) for v in box)
    aw, ah = float(analysis_size[0]), float(analysis_size[1])
    ow, oh = float(original_size[0]), float(original_size[1])
    rw, rh = ((float(region_size[0]), float(region_size[1]))
              if region_size else (ow, oh))
    if aw <= 0 or ah <= 0 or rw <= 0 or rh <= 0 or ow <= 0 or oh <= 0:
        raise ValueError("dimensiones inválidas")
    if normalized:
        x1, x2 = x1 * aw, x2 * aw
        y1, y2 = y1 * ah, y2 * ah
    sx, sy = rw / aw, rh / ah
    ox, oy = float(crop_origin[0]), float(crop_origin[1])
    X1 = ox + x1 * sx
    X2 = ox + x2 * sx
    Y1 = oy + y1 * sy
    Y2 = oy + y2 * sy
    if X2 < X1:
        X1, X2 = X2, X1
    if Y2 < Y1:
        Y1, Y2 = Y2, Y1
    m = max(0.0, float(margin or 0.0))
    if m > 0:
        bw, bh = X2 - X1, Y2 - Y1
        X1 -= bw * m
        X2 += bw * m
        Y1 -= bh * m
        Y2 += bh * m
    if clamp:
        X1 = _clamp(X1, 0.0, ow)
        Y1 = _clamp(Y1, 0.0, oh)
        X2 = _clamp(X2, 0.0, ow)
        Y2 = _clamp(Y2, 0.0, oh)
        if X2 <= X1:
            X2 = min(ow, X1 + 1.0)
        if Y2 <= Y1:
            Y2 = min(oh, Y1 + 1.0)
    if round_ints:
        return (int(round(X1)), int(round(Y1)), int(round(X2)),
                int(round(Y2)))
    return (X1, Y1, X2, Y2)


def transform_points_to_original(
    points,
    *,
    analysis_size,
    original_size,
    region_size=None,
    crop_origin=(0.0, 0.0),
    normalized: bool = False,
    clamp: bool = True,
) -> list[tuple[float, float]]:
    """Transforma puntos (x, y) del espacio de análisis al original."""
    aw, ah = float(analysis_size[0]), float(analysis_size[1])
    ow, oh = float(original_size[0]), float(original_size[1])
    rw, rh = ((float(region_size[0]), float(region_size[1]))
              if region_size else (ow, oh))
    sx, sy = rw / aw, rh / ah
    ox, oy = float(crop_origin[0]), float(crop_origin[1])
    out = []
    for p in points or []:
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if normalized:
            x, y = x * aw, y * ah
        X, Y = ox + x * sx, oy + y * sy
        if clamp:
            X, Y = _clamp(X, 0.0, ow), _clamp(Y, 0.0, oh)
        out.append((X, Y))
    return out


def compose_geometry(outer: dict, inner: dict) -> dict:
    """Compone dos recortes anidados sin aplicar el ROI dos veces.

    Cada geometría describe ``analysis -> original``: ``crop_origin`` en el
    espacio original y ``scale`` (region/análisis). El resultado mapea el
    análisis interno directamente al original externo.
    """
    sx_o = float(outer.get("scale_x", 1.0))
    sy_o = float(outer.get("scale_y", 1.0))
    sx_i = float(inner.get("scale_x", 1.0))
    sy_i = float(inner.get("scale_y", 1.0))
    ox_o, oy_o = outer.get("crop_origin", (0.0, 0.0))
    ox_i, oy_i = inner.get("crop_origin", (0.0, 0.0))
    aw_i = inner.get("analysis_size")
    rw_i = inner.get("region_size")
    ah_i = inner.get("analysis_size")
    # El origen interno está en coordenadas del original del nivel externo.
    return {
        "analysis_size": inner.get("analysis_size"),
        "original_size": outer.get("original_size"),
        "region_size": (
            float(inner["region_size"][0]) * sx_o,
            float(inner["region_size"][1]) * sy_o,
        ) if inner.get("region_size") else None,
        "crop_origin": (
            float(ox_o) + float(ox_i) * sx_o,
            float(oy_o) + float(oy_i) * sy_o,
        ),
        "scale_x": sx_o * sx_i,
        "scale_y": sy_o * sy_i,
    }


@dataclasses.dataclass
class NativeResolutionFrame:
    """Fotograma con imagen ORIGINAL y (opcional) imagen de análisis.

    El original nunca se reduce ni se reescala: la imagen de análisis (p. ej.
    limitada a 640 px) es un derivado distinto. Los recortes de cara se extraen
    del original transformando coordenadas al espacio nativo.
    """

    original: object
    original_size: tuple[int, int]
    analysis: object = None
    analysis_size: tuple[int, int] | None = None
    crop_origin: tuple[float, float] = (0.0, 0.0)
    region_size: tuple[float, float] | None = None
    frame_ts: float = 0.0
    stream_source: str = ""
    frame_id: str = ""
    derived: dict = dataclasses.field(default_factory=dict)

    def __post_init__(self):
        if not self.original_size:
            self.original_size = _tamano_imagen(self.original)
        if self.analysis is not None and not self.analysis_size:
            self.analysis_size = _tamano_imagen(self.analysis)
        if self.analysis is None:
            self.analysis = self.original
            self.analysis_size = self.original_size
        if not self.region_size:
            self.region_size = (float(self.original_size[0]),
                                float(self.original_size[1]))
        self.crop_origin = (float(self.crop_origin[0]),
                            float(self.crop_origin[1]))
        self.region_size = (float(self.region_size[0]),
                            float(self.region_size[1]))

    @property
    def scale_x(self) -> float:
        aw = self.analysis_size[0] if self.analysis_size else 0
        return (self.region_size[0] / aw) if aw else 1.0

    @property
    def scale_y(self) -> float:
        ah = self.analysis_size[1] if self.analysis_size else 0
        return (self.region_size[1] / ah) if ah else 1.0

    @classmethod
    def from_original(cls, original, *, analysis=None, crop_origin=(0.0, 0.0),
                      region_size=None, frame_ts: float = 0.0,
                      stream_source: str = "", frame_id: str = "",
                      analysis_max_side: float = 0.0) -> "NativeResolutionFrame":
        ow, oh = _tamano_imagen(original)
        if analysis is None and analysis_max_side and max(ow, oh) > analysis_max_side:
            analysis = analysis_image(original, max_side=analysis_max_side)
        return cls(original=original, original_size=(ow, oh),
                   analysis=analysis, frame_ts=frame_ts,
                   stream_source=stream_source, frame_id=frame_id,
                   crop_origin=crop_origin, region_size=region_size)

    @classmethod
    def from_crop(cls, original, crop_box, *, analysis=None,
                  analysis_size=None, max_analysis_side: float = 0.0,
                  frame_ts: float = 0.0, stream_source: str = "",
                  frame_id: str = "") -> "NativeResolutionFrame":
        ow, oh = _tamano_imagen(original)
        x1 = _clamp(min(float(crop_box[0]), float(crop_box[2])), 0, ow)
        y1 = _clamp(min(float(crop_box[1]), float(crop_box[3])), 0, oh)
        x2 = _clamp(max(float(crop_box[0]), float(crop_box[2])), 0, ow)
        y2 = _clamp(max(float(crop_box[1]), float(crop_box[3])), 0, oh)
        x1i, y1i, x2i, y2i = int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))
        region = original[y1i:y2i, x1i:x2i]
        rw, rh = max(1, x2i - x1i), max(1, y2i - y1i)
        if analysis is None:
            if analysis_size:
                analysis = analysis_image(region, max_side=max(
                    float(analysis_size[0]), float(analysis_size[1])),
                    exact_size=tuple(int(v) for v in analysis_size))
            elif max_analysis_side and max(rw, rh) > max_analysis_side:
                analysis = analysis_image(region, max_side=max_analysis_side)
            else:
                analysis = region
        return cls(original=original, original_size=(ow, oh),
                   analysis=analysis, analysis_size=_tamano_imagen(analysis),
                   crop_origin=(float(x1i), float(y1i)),
                   region_size=(float(rw), float(rh)), frame_ts=frame_ts,
                   stream_source=stream_source, frame_id=frame_id)

    def to_original_box(self, box, *, normalized: bool = False,
                        margin: float = 0.0, clamp: bool = True):
        return transform_box_to_original(
            box, analysis_size=self.analysis_size,
            original_size=self.original_size, region_size=self.region_size,
            crop_origin=self.crop_origin, normalized=normalized,
            margin=margin, clamp=clamp)

    def to_original_points(self, points, *, normalized: bool = False,
                           clamp: bool = True):
        return transform_points_to_original(
            points, analysis_size=self.analysis_size,
            original_size=self.original_size, region_size=self.region_size,
            crop_origin=self.crop_origin, normalized=normalized, clamp=clamp)

    def to_analysis_box(self, box_original):
        """Inversa: caja original → análisis (para tests/validación)."""
        x1, y1, x2, y2 = (float(v) for v in box_original)
        ox, oy = self.crop_origin
        x1, x2 = (x1 - ox) / self.scale_x, (x2 - ox) / self.scale_x
        y1, y2 = (y1 - oy) / self.scale_y, (y2 - oy) / self.scale_y
        return (x1, y1, x2, y2)

    def extract_face(self, box, *, normalized: bool = False,
                     margin: float = 0.0, from_original: bool = True,
                     marker: float = 0.0):
        """Extrae la cara DIRECTAMENTE del original (sin ampliar ni reducir).

        Devuelve ``(crop, meta)``. ``meta['size_original']`` es el tamaño antes
        de cualquier ampliación; el crop conserva los píxeles nativos.
        ``marker`` permite marcar el borde (no modifica el contenido por defecto).
        """
        X1, Y1, X2, Y2 = self.to_original_box(
            box, normalized=normalized, margin=margin, clamp=True)
        ow, oh = self.original_size
        if from_original and self.original is not None:
            arr = self.original
            bx1, by1, bx2, by2 = (int(round(v)) for v in (X1, Y1, X2, Y2))
            bx1 = max(0, min(ow - 1, bx1))
            by1 = max(0, min(oh - 1, by1))
            bx2 = max(bx1 + 1, min(ow, bx2))
            by2 = max(by1 + 1, min(oh, by2))
            crop = arr[by1:by2, bx1:bx2]
        else:
            a = self.analysis
            aw, ah = self.analysis_size
            ab = self.to_analysis_box((X1, Y1, X2, Y2))
            ax1, ay1, ax2, ay2 = (int(round(v)) for v in ab)
            ax1 = max(0, min(aw - 1, ax1))
            ay1 = max(0, min(ah - 1, ay1))
            ax2 = max(ax1 + 1, min(aw, ax2))
            ay2 = max(ay1 + 1, min(ah, ay2))
            crop = a[ay1:ay2, ax1:ax2]
        w, h = _tamano_imagen(crop)
        meta = {
            "bbox_original": (float(X1), float(Y1), float(X2), float(Y2)),
            "size_original": (w, h),
            "antes_de_ampliar": (w, h),
            "crop_origin": self.crop_origin,
            "scale_x": self.scale_x,
            "scale_y": self.scale_y,
            "frame_ts": self.frame_ts,
            "stream_source": self.stream_source,
            "frame_id": self.frame_id,
            "from_original": bool(from_original),
        }
        return crop, meta

    def encode_crop(self, box, *, normalized: bool = False,
                    margin: float = 0.0, quality: int = 95,
                    encoder=None, key: str | None = None,
                    from_original: bool = True):
        """Codifica el recorte UNA vez y reutiliza el derivado si se repite.

        Conserva el original y los derivados bajo identificadores distintos
        (``derived``) para no recomprimir JPEG→matriz→JPEG repetidamente.
        """
        k = key or f"face:{tuple(round(float(v), 3) for v in box)}:{quality}"
        if k in self.derived:
            return self.derived[k]
        crop, _meta = self.extract_face(box, normalized=normalized,
                                        margin=margin, from_original=from_original)
        if encoder is not None:
            data = encoder(crop)
        else:
            try:
                import cv2

                ok, buf = cv2.imencode(
                    ".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
                data = buf.tobytes() if ok else b""
            except Exception:  # noqa: BLE001
                data = b""
        self.derived[k] = data
        return data

    def release(self) -> dict:
        """Libera las referencias en memoria del original/análisis/derivados."""
        n_der = len(self.derived)
        try:
            bytes_orig = int(getattr(self.original, "nbytes", 0))
        except Exception:  # noqa: BLE001
            bytes_orig = 0
        self.original = None
        self.analysis = None
        self.derived.clear()
        return {"derived_liberados": n_der, "bytes_original": bytes_orig}


class ResolutionReferenceStore:
    """Referencias de imágenes originales acotadas en memoria (F5 + F2/F14A).

    Mantiene referencias mientras dure el evento y las libera al cerrar la pista
    o el evento. Respeta un presupuesto explícito (bytes o ``PresupuestoGlobal``
    de F2, categoría ``decoded``).
    """

    def __init__(self, max_bytes: int | None = None, *, presupuesto=None,
                 owner_id: str = "native-resolution") -> None:
        if max_bytes is None:
            try:
                from motor.core.storage_protection import (
                    presupuestos_desde_entorno)
                max_bytes = int(presupuestos_desde_entorno().get(
                    "decoded_bytes", 2 * 1024 ** 3))
            except Exception:  # noqa: BLE001
                max_bytes = 2 * 1024 ** 3
        self.max_bytes = int(max_bytes or 0)
        self.presupuesto = presupuesto
        self.owner_id = str(owner_id)
        # F14B: el presupuesto global F2 (categoría decoded) acota también el
        # límite local aunque se haya pasado un max_bytes explícito.
        if presupuesto is not None and hasattr(presupuesto, "limites"):
            try:
                gl = int((presupuesto.limites or {}).get("decoded", 0) or 0)
                if gl > 0:
                    self.max_bytes = (min(self.max_bytes, gl)
                                      if self.max_bytes > 0 else gl)
            except Exception:  # noqa: BLE001
                pass
        self._frames: dict[str, dict] = {}
        self._reserved: dict[str, int] = {}
        self.rechazos = 0
        self.liberadas = 0

    def _bytes_frame(self, frame: NativeResolutionFrame) -> int:
        total = 0
        vistos = set()
        for img in (frame.original, frame.analysis):
            if img is None or id(img) in vistos:
                continue
            vistos.add(id(img))
            try:
                total += int(getattr(img, "nbytes", 0))
            except Exception:  # noqa: BLE001
                pass
        return total

    def bytes_en_uso(self) -> int:
        return sum(int(r.get("bytes", 0)) for r in self._frames.values())

    def add(self, frame_id: str, frame: NativeResolutionFrame, *,
            event_id: str = "", track_id: str = "",
            bytes_: int | None = None) -> bool:
        fid = str(frame_id)
        if fid in self._frames:
            self.release(fid)
        nbytes = int(bytes_ if bytes_ is not None else self._bytes_frame(frame))
        if self.max_bytes and self.bytes_en_uso() + nbytes > self.max_bytes:
            self.rechazos += 1
            return False
        if self.presupuesto is not None and nbytes > 0:
            try:
                r = self.presupuesto.reservar(
                    self.owner_id, "decoded", nbytes, pid=os.getpid())
            except Exception:  # noqa: BLE001
                r = {"ok": False}
            if not r.get("ok"):
                self.rechazos += 1
                return False
            self._reserved[fid] = nbytes
        self._frames[fid] = {"frame": frame, "event_id": str(event_id or ""),
                             "track_id": str(track_id or ""),
                             "bytes": nbytes}
        return True

    def get(self, frame_id: str):
        rec = self._frames.get(str(frame_id))
        return rec["frame"] if rec else None

    def release(self, frame_id: str) -> dict:
        fid = str(frame_id)
        rec = self._frames.pop(fid, None)
        if rec is None:
            return {"liberado": False, "bytes": 0}
        nbytes = int(rec.get("bytes", 0))
        try:
            rec["frame"].release()
        except Exception:  # noqa: BLE001
            pass
        if fid in self._reserved:
            cantidad = self._reserved.pop(fid)
            if self.presupuesto is not None:
                try:
                    self.presupuesto.liberar(self.owner_id, "decoded", cantidad)
                except Exception:  # noqa: BLE001
                    pass
        self.liberadas += 1
        return {"liberado": True, "bytes": nbytes}

    def release_event(self, event_id: str) -> dict:
        ids = [fid for fid, rec in self._frames.items()
               if rec.get("event_id") == str(event_id)]
        bytes_lib = 0
        for fid in ids:
            bytes_lib += self.release(fid)["bytes"]
        return {"liberadas": len(ids), "bytes_liberados": bytes_lib}

    def release_track(self, track_id: str) -> dict:
        """Libera todas las referencias de una pista (cierre de seguimiento)."""
        key = str(track_id)
        ids = [fid for fid, rec in self._frames.items()
               if str(rec.get("track_id") or "") == key
               or str(rec.get("event_id") or "") == key]
        bytes_lib = 0
        for fid in ids:
            bytes_lib += self.release(fid)["bytes"]
        return {"liberadas": len(ids), "bytes_liberados": bytes_lib}

    def release_all(self) -> dict:
        ids = list(self._frames)
        bytes_lib = sum(self.release(fid)["bytes"] for fid in ids)
        return {"liberadas": len(ids), "bytes_liberados": bytes_lib}

    def activos(self) -> list[str]:
        return sorted(self._frames)

    def stats(self) -> dict:
        return {
            "frames": len(self._frames),
            "bytes_en_uso": self.bytes_en_uso(),
            "max_bytes": self.max_bytes,
            "rechazos": self.rechazos,
            "liberadas": self.liberadas,
            "presupuesto_f2": self.presupuesto is not None,
            "eventos": sorted({r["event_id"] for r in self._frames.values()
                               if r.get("event_id")}),
        }


def analysis_image(original, *, max_side: float = 640.0,
                   exact_size: tuple[int, int] | None = None):
    """Imagen de ANÁLISIS reducida sin modificar el original (F5).

    - Si se da ``exact_size`` (w, h), redimensiona a ese tamaño.
    - Si no, reduce (solo si hace falta) para que el lado mayor <= ``max_side``.
    El original no se toca ni se recompone.
    """
    try:
        import cv2

        arr = original
        ow, oh = _tamano_imagen(arr)
        if ow <= 0 or oh <= 0:
            return original
        if exact_size:
            tw, th = max(1, int(exact_size[0])), max(1, int(exact_size[1]))
            if (tw, th) == (ow, oh):
                return arr
            return cv2.resize(arr, (tw, th), interpolation=cv2.INTER_AREA)
        max_side = float(max_side or 0.0)
        if max_side > 0 and max(ow, oh) > max_side:
            f = max_side / float(max(ow, oh))
            return cv2.resize(arr, (max(1, int(round(ow * f))),
                                    max(1, int(round(oh * f)))),
                              interpolation=cv2.INTER_AREA)
        return arr
    except Exception:  # noqa: BLE001
        return original
