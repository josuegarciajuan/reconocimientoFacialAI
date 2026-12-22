#!/usr/bin/env python3
"""RF V4.10 — Fuentes históricas seleccionadas por CAPACIDADES (D02).

Una fuente histórica entrega ventanas pasadas de una cámara. La selección del
tipo de fuente depende de las capacidades descubiertas (URL/esquema real), no
de nombres, IDs ni listas manuales de cámaras:

- RTSP H.264/H.265  -> ``CompressedVideoHistorySource`` (tap + botón comprimido,
  implementado en ``compressed_ring_buffer``/``hq_frame_provider``).
- HTTP MJPEG (bridge ``camaraip`` de ojos) -> ``NativeJpegHistorySource``: búfer
  temporal de JPEG nativos alimentado por la MISMA conexión ya existente
  (``CameraWorker.process_frame``), sin abrir una segunda conexión.

``NativeJpegHistorySource`` es "drop-in" en el mapa ``MainHistoryService.buffers``
(implementa ``indice()``, ``snapshot_decodificable_detalle()``, ``clear()`` y
``len()``) para reutilizar admisión y resolución sin duplicar subsistemas.
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import threading
import time

MB = 1024 * 1024


def _jpeg_completo(jpeg: bytes) -> bool:
    """JPEG mínimo válido (SOI ... EOI). Ignora truncados."""
    if not jpeg or len(jpeg) < 4:
        return False
    return jpeg[:2] == b"\xff\xd8" and jpeg.rstrip(b"\x00")[-2:] == b"\xff\xd9"


def _jpeg_dims(jpeg: bytes) -> tuple[int, int] | None:
    try:
        from motor.core.evidence_readback import jpeg_dimensions_bytes
        d = jpeg_dimensions_bytes(jpeg)
        return (int(d[0]), int(d[1])) if d else None
    except Exception:  # noqa: BLE001
        return None


@dataclasses.dataclass(frozen=True)
class JpegHistoryEntry:
    source_id: str
    source_epoch: int
    local_id: int
    camera_id: str
    frame_id: str
    sequence: int
    capture_ts: float
    arrival_wall: float
    arrival_mono: float
    clock_domain: str
    clock_uncertainty_s: float | None
    capture_interval_s: float | None
    jpeg: bytes
    width: int
    height: int
    sha256: str
    size: int
    reencoded: bool = False
    jpeg_source_kind: str = "native_source_jpeg"

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "source_epoch": int(self.source_epoch),
            "local_id": int(self.local_id),
            "camera_id": self.camera_id,
            "frame_id": self.frame_id,
            "sequence": int(self.sequence),
            "capture_ts": float(self.capture_ts),
            "arrival_wall": float(self.arrival_wall),
            "arrival_mono": float(self.arrival_mono),
            "clock_domain": self.clock_domain,
            "clock_uncertainty_s": (float(self.clock_uncertainty_s)
                                    if self.clock_uncertainty_s is not None
                                    else None),
            "capture_interval_s": (float(self.capture_interval_s)
                                   if self.capture_interval_s is not None
                                   else None),
            "width": int(self.width),
            "height": int(self.height),
            "sha256": self.sha256,
            "bytes": int(self.size),
            "reencoded": bool(self.reencoded),
            "source_kind": self.jpeg_source_kind,
        }


class NativeJpegHistorySource:
    """Búfer temporal acotado de JPEG nativos (HTTP MJPEG / fuentes JPEG).

    - Reutiliza los fotogramas ya capturados por la conexión existente.
    - Conserva la resolución nativa recibida (mejor original disponible).
    - No recodifica: guarda el JPEG tal cual se le entrega.
    - Acota por tiempo (ventana) y por bytes (presupuesto por cámara).
    - Ignora JPEG truncados; controla reconexiones (epoch) sin borrar
      observaciones legítimas de una persona inmóvil (no deduplica por hash).
    """

    def __init__(self, *, camera_id: str, local_id: int = 1,
                 window_s: float = 45.0, budget_bytes: int = 64 * MB,
                 max_fps: float = 6.0, clock=time.time,
                 mono=time.monotonic, source_id: str | None = None) -> None:
        self.camera_id = str(camera_id)
        self.local_id = int(local_id)
        self.window_s = max(1.0, float(window_s))
        self.budget_bytes = max(1 * MB, int(budget_bytes))
        self.max_fps = max(0.5, float(max_fps))
        self.clock = clock
        self.mono = mono
        self.source_id = source_id or f"jpeg:{self.camera_id}"
        self._lock = threading.RLock()
        self._entries: collections.deque[JpegHistoryEntry] = collections.deque()
        self._bytes = 0
        self._epoch = 1
        self._seq = 0
        self._last_capture_ts = 0.0
        self._has_capture_ts = False
        self._last_accept_mono = 0.0
        self._last_sha = ""
        self._last_uncertainty_s: float | None = None
        self.started = True
        self.ultimo_motivo_snapshot = ""
        self.snapshots_ok = 0
        self.snapshots_fail = 0
        self.stats_d = {
            "received": 0, "accepted": 0, "rejected_truncated": 0,
            "rejected_rate": 0, "evicted": 0, "reconnects": 0,
            "repeated_same_sha": 0, "bytes_current": 0,
            "span_s": 0.0, "width": 0, "height": 0,
            "reencoded": 0, "native": 0, "uncertainty_measured": 0,
            "last_uncertainty_s": None,
        }

    # -- capacidades -----------------------------------------------------
    def capabilities(self) -> dict:
        return {
            "kind": "native_jpeg",
            "codec": "mjpeg",
            "history": True,
            "compressed": False,
            "snapshot": True,
            "native_resolution": True,
            "best_original_available": True,
        }

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def health(self) -> dict:
        with self._lock:
            n = len(self._entries)
            last = self._entries[-1].capture_ts if n else None
            age = (self.clock() - last) if last is not None else None
            return {"ok": n > 0, "entries": n, "last_ts": last,
                    "age_s": age, "epoch": self._epoch,
                    "bytes": self._bytes}

    # -- ingreso ---------------------------------------------------------
    def reconectar(self) -> None:
        """Reconexión de la fuente: nueva época; no mezcla paquetes de épocas."""
        with self._lock:
            self._epoch += 1
            self.stats_d["reconnects"] += 1

    def rate_ok(self, capture_ts: float | None = None) -> bool:
        """¿Toca aceptar un nuevo frame según max_fps? (evita codificar de más).

        Se basa en el timestamp de CAPTURA (determinista), no en el reloj de
        proceso; así el límite es real (fps de la fuente) y reproducible.
        """
        with self._lock:
            if capture_ts is None:
                return True
            ts = float(capture_ts)
            min_dt = 1.0 / self.max_fps
            return not (self._last_capture_ts
                        and (ts - self._last_capture_ts) < (min_dt * 0.9))

    def append_jpeg(self, jpeg: bytes, capture_ts: float, *,
                    width: int | None = None, height: int | None = None,
                    arrival_wall: float | None = None,
                    arrival_mono: float | None = None,
                    clock_domain: str = "capture",
                    clock_uncertainty_s: float | None = None,
                    frame_id: str = "",
                    reencoded: bool = False,
                    jpeg_source_kind: str | None = None) -> dict:
        """Añade un JPEG con procedencia honesta.

        - ``reencoded=True``: los bytes NO son del transporte original (se
          obtuvieron re-codificando un ndarray ya decodificado, p.ej. por
          ``cv2.VideoCapture``). Se etiqueta ``reencoded_ndarray_jpeg`` y nunca
          se declara ``native_source_jpeg``. El consumidor debe conocer que el
          original del bridge no está accesible por esa vía.
        - El intervalo entre capturas es CADENCIA, no incertidumbre del reloj.
          Se conserva en ``capture_interval_s``; si no se suministra una
          incertidumbre medida, ésta permanece ``None``.
        """
        with self._lock:
            self.stats_d["received"] += 1
            if not _jpeg_completo(jpeg):
                self.stats_d["rejected_truncated"] += 1
                return {"ok": False, "motivo": "jpeg_truncado"}
            # Acota tasa por timestamp de CAPTURA (determinista). No elimina
            # observaciones temporales legítimas de una persona inmóvil.
            now_mono = float(self.mono())
            ts_raw = float(capture_ts)
            ts = ts_raw
            min_dt = 1.0 / self.max_fps
            if (self._last_capture_ts
                    and (ts - self._last_capture_ts) < (min_dt * 0.9)):
                self.stats_d["rejected_rate"] += 1
                return {"ok": False, "motivo": "rate_limit"}
            interval = (round(ts_raw - self._last_capture_ts, 6)
                        if self._has_capture_ts
                        and ts_raw > self._last_capture_ts else None)
            if clock_uncertainty_s is not None:
                unc: float | None = max(0.0, float(clock_uncertainty_s))
                self.stats_d["uncertainty_measured"] += 1
            elif interval is not None and interval > 0.0:
                # Cota honesta en dominio de LLEGADA: el instante de captura
                # cae entre dos llegadas consecutivas, así que asignar la
                # llegada tiene error <= intervalo. NO es un valor fijo ni una
                # medida de sincronización entre relojes; si el intervalo es
                # grande, la compuerta temporal (tol) rechazará el pase.
                unc = round(float(interval), 6)
                self.stats_d["uncertainty_arrival_bound"] = int(
                    self.stats_d.get("uncertainty_arrival_bound", 0)) + 1
            else:
                unc = None
            if ts <= self._last_capture_ts:
                ts = self._last_capture_ts + 1e-4
            dims = _jpeg_dims(jpeg)
            w = int(width or (dims[0] if dims else 0))
            h = int(height or (dims[1] if dims else 0))
            sha = hashlib.sha256(jpeg).hexdigest()
            if sha == self._last_sha:
                self.stats_d["repeated_same_sha"] += 1
            self._last_sha = sha
            self._seq += 1
            kind = (jpeg_source_kind
                    or ("reencoded_ndarray_jpeg" if reencoded
                        else "native_source_jpeg"))
            entry = JpegHistoryEntry(
                source_id=self.source_id, source_epoch=self._epoch,
                local_id=self.local_id, camera_id=self.camera_id,
                frame_id=(frame_id or f"{self.camera_id}:{self._seq}"),
                sequence=self._seq, capture_ts=ts,
                arrival_wall=float(arrival_wall if arrival_wall is not None
                                   else self.clock()),
                arrival_mono=float(arrival_mono if arrival_mono is not None
                                   else now_mono),
                clock_domain=str(clock_domain),
                clock_uncertainty_s=unc,
                capture_interval_s=interval,
                jpeg=bytes(jpeg), width=w, height=h, sha256=sha,
                size=len(jpeg), reencoded=bool(reencoded),
                jpeg_source_kind=kind)
            self._entries.append(entry)
            self._bytes += entry.size
            self._last_capture_ts = ts
            self._has_capture_ts = True
            self._last_accept_mono = now_mono
            self._last_uncertainty_s = unc
            self.stats_d["accepted"] += 1
            self.stats_d["width"] = w
            self.stats_d["height"] = h
            self.stats_d["last_uncertainty_s"] = unc
            if entry.reencoded:
                self.stats_d["reencoded"] += 1
            else:
                self.stats_d["native"] += 1
            self._evict()
            return {"ok": True, "motivo": "", "sequence": entry.sequence}

    def _evict(self) -> None:
        # Ventana temporal (relativa al último capturado).
        limit = self._last_capture_ts - self.window_s
        while self._entries and self._entries[0].capture_ts < limit:
            e = self._entries.popleft()
            self._bytes -= e.size
            self.stats_d["evicted"] += 1
        # Presupuesto de bytes.
        while self._entries and self._bytes > self.budget_bytes:
            e = self._entries.popleft()
            self._bytes -= e.size
            self.stats_d["evicted"] += 1
        self.stats_d["bytes_current"] = self._bytes
        self.stats_d["span_s"] = (
            round(self._entries[-1].capture_ts - self._entries[0].capture_ts, 3)
            if len(self._entries) >= 2 else 0.0)

    # -- API compatible con CompressedRingBuffer -------------------------
    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def indice(self) -> dict:
        with self._lock:
            n = len(self._entries)
            return {
                "packets": n,
                "first_ts": self._entries[0].capture_ts if n else None,
                "last_ts": self._entries[-1].capture_ts if n else None,
                "span_s": (round(self._entries[-1].capture_ts
                                 - self._entries[0].capture_ts, 3)
                           if n >= 2 else 0.0),
                "bytes": self._bytes,
                "entries": n,
                "epoch": self._epoch,
                "codec": "mjpeg",
            }

    def clear(self) -> dict:
        with self._lock:
            n = len(self._entries)
            self._entries.clear()
            self._bytes = 0
            self.stats_d["bytes_current"] = 0
            return {"paquetes_liberados": n}

    def window_available(self, t0: float, t1: float) -> bool:
        det = self.snapshot_decodificable_detalle(t0, t1)
        return bool(det.get("ok"))

    def snapshot_decodificable_detalle(
            self, t0: float, t1: float, *, margen_s: float = 2.0,
            tol_cobertura_s: float = 1.0,
            max_gap_s: float | None = None) -> dict:
        tf0, tf1 = float(t0), float(t1)
        if tf1 < tf0:
            tf0, tf1 = tf1, tf0
        with self._lock:
            if not self._entries:
                self.snapshots_fail += 1
                self.ultimo_motivo_snapshot = "buffer_vacio"
                return {"ok": False, "motivo": "buffer_vacio"}
            fin = tf1 + max(0.0, float(margen_s))
            cand = [e for e in self._entries
                    if (tf0 - 1e-6) <= e.capture_ts <= fin]
            head_ts = self._entries[0].capture_ts
            tail_ts = self._entries[-1].capture_ts
            if not cand:
                self.snapshots_fail += 1
                if tail_ts < tf1 - float(tol_cobertura_s):
                    motivo = "waiting_tail"
                elif head_ts > tf0 + float(tol_cobertura_s):
                    motivo = "head_evicted"
                else:
                    motivo = "capture_gap"
                self.ultimo_motivo_snapshot = motivo
                return {"ok": False, "motivo": motivo, "head_ts": head_ts,
                        "tail_ts": tail_ts, "requested": {"start": tf0,
                                                          "end": tf1}}
            first_ts = min(e.capture_ts for e in cand)
            last_ts = max(e.capture_ts for e in cand)
            tol = float(tol_cobertura_s)
            if last_ts < tf1 - tol:
                if tail_ts < tf1 - tol:
                    motivo = "waiting_tail"
                elif head_ts > tf0 + tol:
                    motivo = "head_evicted"
                else:
                    motivo = "capture_gap"
                self.snapshots_fail += 1
                self.ultimo_motivo_snapshot = motivo
                return {"ok": False, "motivo": motivo, "head_ts": head_ts,
                        "tail_ts": tail_ts, "last_ts": last_ts,
                        "requested": {"start": tf0, "end": tf1}}
            # V4.10 (AC02/C): una ventana NUNCA mezcla épocas de fuente
            # (reconexión). Si el recorte cruza un cambio de época se rechaza
            # en lugar de aceptar una mezcla no fiable.
            epochs = {e.source_epoch for e in cand}
            if len(epochs) > 1:
                self.snapshots_fail += 1
                self.ultimo_motivo_snapshot = "epoch_mixta"
                return {"ok": False, "motivo": "epoch_mixta",
                        "epochs": sorted(int(x) for x in epochs),
                        "requested": {"start": tf0, "end": tf1}}
            # V4.10 (AC03/B): no devolver éxito si el inicio pedido no está
            # cubierto (inicio truncado) o si hay un hueco de captura excesivo.
            if first_ts > tf0 + tol:
                motivo = ("head_evicted" if head_ts > tf0 + tol
                          else "head_truncado")
                self.snapshots_fail += 1
                self.ultimo_motivo_snapshot = motivo
                return {"ok": False, "motivo": motivo,
                        "first_ts": float(first_ts), "head_ts": head_ts,
                        "requested": {"start": tf0, "end": tf1}}
            max_gap = max(
                (b.capture_ts - a.capture_ts)
                for a, b in zip(cand, cand[1:])) if len(cand) > 1 else 0.0
            gap_lim = (float(max_gap_s) if max_gap_s is not None
                       else max(2.0, 4.0 / self.max_fps))
            if max_gap > gap_lim:
                self.snapshots_fail += 1
                self.ultimo_motivo_snapshot = "hueco_captura"
                return {"ok": False, "motivo": "hueco_captura",
                        "max_gap_s": round(max_gap, 3),
                        "requested": {"start": tf0, "end": tf1}}
            self.snapshots_ok += 1
            self.ultimo_motivo_snapshot = ""
            epoch = cand[-1].source_epoch
            return {
                "ok": True,
                "motivo": "",
                "jpeg_frames": [e.to_dict() | {"jpeg": e.jpeg} for e in cand],
                "codec": "mjpeg",
                "codec_params": None,
                "keyframe_seq": int(cand[0].sequence),
                "keyframe_ts": float(cand[0].capture_ts),
                "source_epoch": int(epoch),
                "t0": float(first_ts),
                "t1": float(last_ts),
                "first_ts": float(first_ts),
                "last_ts": float(last_ts),
                "bytes": sum(e.size for e in cand),
                "packet_count": len(cand),
                "max_gap_s": round(max_gap, 3),
                "truncado": bool(first_ts > tf0 + 1e-6),
                "requested": {"start": tf0, "end": tf1,
                              "margen_s": float(margen_s)},
            }

    def stats(self) -> dict:
        with self._lock:
            d = dict(self.stats_d)
            d.update({"camera_id": self.camera_id, "epoch": self._epoch,
                      "entries": len(self._entries),
                      "snapshots_ok": self.snapshots_ok,
                      "snapshots_fail": self.snapshots_fail,
                      "ultimo_motivo_snapshot": self.ultimo_motivo_snapshot,
                      "capabilities": self.capabilities()})
            return d


def source_kind_for_url(url: str) -> str:
    """Capacidad histórica descubierta por esquema/URL (sin listas de cámaras)."""
    u = str(url or "").lower()
    if u.startswith("rtsp://"):
        return "compressed_rtsp"
    if u.startswith("http://") or u.startswith("https://"):
        return "native_jpeg"
    return "unknown"
