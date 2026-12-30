#!/usr/bin/env python3
"""Búfer circular comprimido H.264/H.265 (V3/F4A).

Evita perder el instante de máxima calidad cuando el stream principal tarda en
abrir. Almacena **paquetes comprimidos** (no imágenes) en una ventana temporal
acotada, sin decodificación adicional permanente:

- ventana base 7 s (pre-evento 4 s + post-evento 3 s), configurable;
- presupuesto global 512 MB (ampliable a 2 GB tras medición;
  ``RF_F4_RETRO_BUDGET_MB``), respetando ``resource_budget``/F2 si se inyecta
  un ``PresupuestoGlobal``;
- conserva el **fotograma clave anterior** a la ventana solicitada y los
  **parámetros de códec** (extradata/SPS/PPS/VPS); nunca trata un paquete
  comprimido aislado como imagen decodificable independientemente;
- índice temporal de keyframes/timestamps con búsqueda binaria; liberación
  determinista y sin crecimiento ilimitado.

Estimación de referencia: 4 Mbps × 7 s ÷ 8 ≈ 3.5 MB por cámara; 42 cámaras
≈ 147 MB (no incluye índices, sobrecarga, keyframes extra ni memoria de
decodificación; la red disponible debe medirse aparte).

Flag ``RF_F4_RETRO_BUFFER`` (off por defecto; ``os.environ`` > ``.env``).
"""
from __future__ import annotations

import bisect
import collections
import dataclasses
import functools
import os
import threading
import time

MB = 1024 * 1024
GB = 1024 * 1024 * 1024

DEFAULT_PRE_S = 4.0
DEFAULT_POST_S = 3.0
DEFAULT_WINDOW_S = 7.0
DEFAULT_MAX_WINDOW_S = 60.0
DEFAULT_BUDGET_MB = 512
MAX_BUDGET_MB = 2048
CODECS = ("h264", "h265")
# V4/S09: las reservas F2 del búfer se sincronizan en bloques, no paquete a
# paquete. Con 42 taps concurrentes, reservar/liberar cada paquete provocaba
# flock+escritura+fsync continuos sobre el fichero compartido entre procesos.
F2_SYNC_BYTES = 256 * 1024


def _cfg_bool(nombre: str, defecto: bool) -> bool:
    raw = os.environ.get(nombre)
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None or str(raw).strip() == "":
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _cfg_float(nombre: str, defecto: float) -> float:
    raw = os.environ.get(nombre)
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None or str(raw).strip() == "":
        return float(defecto)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(defecto)


def retro_buffer_enabled() -> bool:
    """Flag de activación (`RF_F4_RETRO_BUFFER`, off por defecto)."""
    raw = os.environ.get("RF_F4_RETRO_BUFFER")
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get("RF_F4_RETRO_BUFFER")
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def ventana_por_defecto() -> dict:
    pre = max(0.0, _cfg_float("RF_F4_RETRO_PRE_S", DEFAULT_PRE_S))
    post = max(0.0, _cfg_float("RF_F4_RETRO_POST_S", DEFAULT_POST_S))
    window = max(pre + post, _cfg_float("RF_F4_RETRO_WINDOW_S",
                                        DEFAULT_WINDOW_S))
    # V3/F4B-FIX5: cuando el GOP real de la cámara es mayor que `window_s` la
    # retención se dimensiona al GOP observado (hasta `max_window_s`) para
    # conservar siempre un GOP decodificable (keyframe → evento).
    auto_gop = _cfg_bool("RF_F4_RETRO_AUTO_GOP", True)
    max_window = max(window, _cfg_float("RF_F4_RETRO_MAX_WINDOW_S",
                                        DEFAULT_MAX_WINDOW_S))
    budget_mb = int(_cfg_float("RF_F4_RETRO_BUDGET_MB", DEFAULT_BUDGET_MB))
    budget_mb = max(1, min(MAX_BUDGET_MB, budget_mb))
    return {"pre_s": pre, "post_s": post, "window_s": window,
            "max_window_s": max_window, "auto_gop": auto_gop,
            "budget_bytes": budget_mb * MB, "budget_mb": budget_mb}


def estimar_memoria_camara(bitrate_mbps: float = 4.0,
                           window_s: float = DEFAULT_WINDOW_S) -> dict:
    """Estimación de referencia (sin índices ni memoria de decodificación)."""
    mbps = max(0.0, float(bitrate_mbps))
    win = max(0.0, float(window_s))
    bytes_ = int(mbps * 1_000_000 / 8.0 * win)
    return {"bitrate_mbps": mbps, "window_s": win,
            "bytes": bytes_, "mb": round(bytes_ / 1_000_000.0, 3)}


def _locked(fn):
    """Serializa el acceso al búfer (V4.9): tap + lectores concurrentes.

    ``CompressedRingBuffer`` lo alimenta el hilo del tap y lo leen los
    servicios de retro/HQ histórico desde otros hilos. Sin protección, una
    lectura durante un ``append``/``evict`` podía ver índices incoherentes
    (keyframe sin paquete, eviction a medias). El candado es reentrante
    porque los métodos públicos se llaman entre sí.
    """
    @functools.wraps(fn)
    def _wrap(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return _wrap


@dataclasses.dataclass(frozen=True)
class CodecParams:
    """Parámetros del códec (extradata SPS/PPS/VPS) necesarios para decodificar."""
    codec: str
    width: int
    height: int
    extradata: bytes = b""
    nal_length_size: int = 4

    def to_dict(self) -> dict:
        return {"codec": self.codec, "width": int(self.width),
                "height": int(self.height),
                "extradata_bytes": len(self.extradata or b""),
                "nal_length_size": int(self.nal_length_size)}


@dataclasses.dataclass(frozen=True)
class CompressedPacket:
    """Paquete comprimido (unidad de acceso/NAL) con timestamp y keyframe."""
    seq: int
    ts: float
    data: bytes
    keyframe: bool = False
    codec: str = "h264"
    pts: int | None = None
    dts: int | None = None
    time_base: object | None = None
    # Procedencia temporal aditiva: ``receipt`` = ts de llegada sin PTS real;
    # ``pts`` = alineado con marcas de la fuente; ``unknown`` = no demostrable.
    clock_domain: str = "unknown"
    pts_synthetic: bool = True

    @property
    def size(self) -> int:
        return len(self.data or b"")

    def to_dict(self) -> dict:
        return {"seq": int(self.seq), "ts": float(self.ts),
                "bytes": self.size, "keyframe": bool(self.keyframe),
                "codec": self.codec, "pts": self.pts, "dts": self.dts,
                "time_base": (str(self.time_base)
                              if self.time_base is not None else None),
                "clock_domain": self.clock_domain,
                "pts_synthetic": bool(self.pts_synthetic)}


class CompressedRingBuffer:
    """Ventana circular de paquetes comprimidos con índice y presupuesto."""

    def __init__(
        self,
        *,
        pre_s: float | None = None,
        post_s: float | None = None,
        window_s: float | None = None,
        budget_bytes: int | None = None,
        codec: str = "h264",
        codec_params: CodecParams | None = None,
        presupuesto=None,
        owner_id: str = "compressed-ring",
        reloj=time.time,
        permitir_sobre_presupuesto_un_gop: bool = False,
        permitir_reorder_s: float = 2.0,
        auto_gop: bool | None = None,
        max_window_s: float | None = None,
    ) -> None:
        cfg = ventana_por_defecto()
        self._lock = threading.RLock()
        self.pre_s = max(0.0, float(cfg["pre_s"] if pre_s is None else pre_s))
        self.post_s = max(0.0, float(cfg["post_s"] if post_s is None else post_s))
        base = max(float(cfg["window_s"] if window_s is None else window_s),
                   self.pre_s + self.post_s)
        self.window_s = base
        # F4B-FIX5: retención GOP-aware (ver `ventana_efectiva`).
        self.auto_gop = bool(cfg["auto_gop"] if auto_gop is None
                             else auto_gop)
        self.max_window_s = max(
            base, float(cfg["max_window_s"] if max_window_s is None
                        else max_window_s))
        self._gop_muestras: collections.deque = collections.deque(maxlen=8)
        self._ultimo_kf_ts: float | None = None
        self.gop_estimado_s = 0.0
        self.gop_max_s = 0.0
        if budget_bytes is None:
            budget_bytes = int(cfg["budget_bytes"])
        budget_bytes = max(0, int(budget_bytes))
        # F14B: el presupuesto global F2 (si se inyecta) acota SIEMPRE el
        # búfer local, aunque el presupuesto local por defecto sea > 0.
        if presupuesto is not None and hasattr(presupuesto, "limites"):
            try:
                lim = int(presupuesto.limites.get("buffer", 0) or 0)
                if lim > 0:
                    budget_bytes = (min(budget_bytes, lim)
                                    if budget_bytes > 0 else lim)
            except Exception:  # noqa: BLE001
                pass
        self.budget_bytes = budget_bytes
        codec = str(codec or "h264").lower()
        if codec not in CODECS:
            raise ValueError(f"códec no soportado: {codec}")
        self.codec = codec
        self.codec_params = codec_params
        if codec_params is not None and codec_params.codec != codec:
            raise ValueError("codec_params no corresponden al códec")
        self.presupuesto = presupuesto
        self.owner_id = str(owner_id)
        self.reloj = reloj
        self.permitir_sobre_presupuesto_un_gop = bool(
            permitir_sobre_presupuesto_un_gop)
        # Compresión con B-frames: los PTS pueden llegar en orden de
        # decodificación con pequeños retrocesos (se conserva orden de
        # llegada para decodificar; el índice de keyframes va ordenado).
        self.permitir_reorder_s = max(0.0, float(permitir_reorder_s or 0.0))

        self._packets: collections.deque[CompressedPacket] = collections.deque()
        self._keyframe_ts: list[float] = []
        self._keyframe_seq: list[int] = []
        self._bytes = 0
        self._reservado_f2 = 0
        self._next_seq = 0
        self._last_ts: float | None = None
        self.packets_aceptados = 0
        self.paquetes_rechazados = 0
        self.evicted_packets = 0
        self.evicted_bytes = 0
        self.evicted_gops = 0
        self.desplazados_sin_keyframe = 0
        # V4.9: contadores de snapshots decodificables (HQ histórico).
        self.snapshots_ok = 0
        self.snapshots_fail = 0
        self.ultimo_motivo_snapshot = ""
        # V4.10 (AC03): reservas de ventana (clave -> [t0, t1]). Los paquetes
        # dentro de una ventana reservada NO se evictan por antigüedad ni por
        # presupuesto mientras el pase espera tail o se decodifica.
        self._reservas: dict[str, tuple] = {}
        self.reservas_activas = 0
        self.reservas_evitadas = 0
        self.reservas_liberadas = 0
        self.reservas_vencidas = 0

    # -- parámetros/índice ----------------------------------------------
    @_locked
    def configurar_codec(self, params: CodecParams) -> None:
        if params.codec not in CODECS:
            raise ValueError(f"códec no soportado: {params.codec}")
        if params.codec != self.codec:
            raise ValueError("códec incompatible con el búfer")
        self.codec_params = params

    @_locked
    def adoptar_codec(self, codec: str, params: "CodecParams | None" = None) -> bool:
        """V4.9: adopta el códec REAL del stream si el búfer aún está vacío.

        El tap FFmpeg detecta el códec real (H.264/H.265). Crear el búfer con
        un códec fijo hacía que las cámaras HEVC rechazaran TODOS los paquetes
        (`codec_distinto`) y se quedaran sin ventana. Solo se cambia mientras
        no hay paquetes retenidos (nunca se mezclan códecs).
        """
        c = str(codec or "").lower()
        if c not in CODECS:
            return False
        if self._packets:
            return c == self.codec
        self.codec = c
        if params is not None and getattr(params, "codec", None) == c:
            self.codec_params = params
        return True

    @property
    def bytes(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._packets)

    @_locked
    def timestamps(self) -> list[float]:
        return [p.ts for p in self._packets]

    @_locked
    def keyframes(self) -> list[dict]:
        return [{"ts": ts, "seq": seq} for ts, seq in
                zip(self._keyframe_ts, self._keyframe_seq)]

    # -- V4.10 (AC03): reservas de ventana --------------------------------
    def _reserva_ttl_default(self) -> float:
        try:
            return max(30.0, float(_cfg_float("RF_RING_RESERVA_TTL_S", 300.0)))
        except Exception:  # noqa: BLE001
            return 300.0

    def _purgar_reservas_locked(self) -> None:
        """Caduca reservas olvidadas (V4.12).

        Una reserva nunca liberada (ruta terminal sin `liberar_ventana`,
        excepción o reinicio del resolutor) bloqueaba la evicción de TODOS los
        GOP protegidos y hacía crecer el búfer sin límite (viavalentia: 31 GB
        el 30-dic, con el presupuesto sin poder aplicarse). La caducidad es la
        red de seguridad: una ventana que lleva más que su vida útil esperando
        ya no se puede usar.
        """
        if not self._reservas:
            return
        now = time.monotonic()
        vencidas = [k for k, v in self._reservas.items()
                    if len(v) > 2 and now >= float(v[2])]
        for k in vencidas:
            self._reservas.pop(k, None)
            self.reservas_vencidas = int(
                getattr(self, "reservas_vencidas", 0)) + 1
        if vencidas:
            self.reservas_activas = len(self._reservas)

    @_locked
    def reservar_ventana(self, token: str, t0: float, t1: float, *,
                         margen_s: float = 0.0,
                         ttl_s: float | None = None) -> dict:
        """Protege ``[t0, t1]`` (+margen) frente a eviction (antigüedad/budget).

        ``ttl_s`` acota la vida de la reserva (caduca sola).
        """
        self._purgar_reservas_locked()
        lo = min(float(t0), float(t1)) - max(0.0, float(margen_s))
        hi = max(float(t0), float(t1)) + max(0.0, float(margen_s))
        ttl = (self._reserva_ttl_default() if ttl_s is None
               else max(1.0, float(ttl_s)))
        self._reservas[str(token)] = (lo, hi, time.monotonic() + ttl)
        self.reservas_activas = len(self._reservas)
        return {"ok": True, "token": str(token), "t0": lo, "t1": hi,
                "ttl_s": ttl}

    @_locked
    def liberar_ventana(self, token: str) -> bool:
        if str(token) in self._reservas:
            self._reservas.pop(str(token), None)
            self.reservas_activas = len(self._reservas)
            self.reservas_liberadas += 1
            return True
        return False

    @_locked
    def reservas(self) -> dict:
        self._purgar_reservas_locked()
        return {k: [float(v[0]), float(v[1])]
                for k, v in self._reservas.items()}

    def _protegido_locked(self, ts: float) -> bool:
        self._purgar_reservas_locked()
        for lo, hi, *_ in self._reservas.values():
            if lo - 1e-9 <= float(ts) <= hi + 1e-9:
                return True
        return False

    @_locked
    def indice(self) -> dict:
        return {
            "packets": len(self._packets),
            "keyframes": len(self._keyframe_ts),
            "first_ts": self._packets[0].ts if self._packets else None,
            "last_ts": self._packets[-1].ts if self._packets else None,
            "span_s": (round(self._packets[-1].ts - self._packets[0].ts, 3)
                       if len(self._packets) >= 2 else 0.0),
        }

    @_locked
    def keyframe_anterior(self, ts: float) -> CompressedPacket | None:
        """Keyframe más reciente con ts <= ``ts`` (búsqueda binaria)."""
        if not self._keyframe_ts:
            return None
        idx = bisect.bisect_right(self._keyframe_ts, float(ts)) - 1
        if idx < 0:
            return None
        seq = self._keyframe_seq[idx]
        for p in self._packets:
            if p.seq == seq:
                return p
        return None

    @_locked
    def paquetes_entre(self, t0: float, t1: float) -> list[CompressedPacket]:
        lo, hi = (float(t0), float(t1)) if t0 <= t1 else (float(t1), float(t0))
        return [p for p in self._packets if lo <= p.ts <= hi]

    # -- ingreso ---------------------------------------------------------
    @_locked
    def append(self, packet: CompressedPacket | dict) -> dict:
        """Añade un paquete comprimido; aplica ventana y presupuesto.

        - Nunca acepta un paquete no-key antes del primer keyframe (no sería
          decodificable de forma independiente).
        - Mantiene la ventana temporal y evicta GOPs completos desde el más
          antiguo para respetar ``budget_bytes`` (invariante: el búfer
          recuperable empieza en un keyframe).
        Devuelve ``{ok, motivo, seq, bytes, evicted}``.
        """
        if isinstance(packet, dict):
            packet = CompressedPacket(**packet)
        if packet.codec not in CODECS:
            self.paquetes_rechazados += 1
            return {"ok": False, "motivo": "codec_invalido",
                    "evicted": 0, "bytes": self._bytes}
        if packet.codec != self.codec:
            self.paquetes_rechazados += 1
            return {"ok": False, "motivo": "codec_distinto",
                    "evicted": 0, "bytes": self._bytes}
        if packet.size > self.budget_bytes and self.budget_bytes > 0:
            self.paquetes_rechazados += 1
            return {"ok": False, "motivo": "paquete_sobre_presupuesto",
                    "evicted": 0, "bytes": self._bytes}
        # Antes del primer keyframe no se puede decodificar nada.
        es_primer = not self._packets
        if es_primer and not packet.keyframe:
            self.paquetes_rechazados += 1
            self.desplazados_sin_keyframe += 1
            return {"ok": False, "motivo": "sin_keyframe_previo",
                    "evicted": 0, "bytes": self._bytes}
        if (self._last_ts is not None
                and packet.ts < self._last_ts - self.permitir_reorder_s):
            # Retroceso de timestamp mayor que la ventana de reordenación
            # (B-frames): se rechaza; el índice se mantiene coherente.
            self.paquetes_rechazados += 1
            return {"ok": False, "motivo": "timestamp_regresivo",
                    "evicted": 0, "bytes": self._bytes}

        seq = self._next_seq
        self._next_seq += 1
        pkt = dataclasses.replace(packet, seq=seq)
        self._packets.append(pkt)
        self._bytes += pkt.size
        prev_last_ts = self._last_ts
        self._last_ts = (pkt.ts if self._last_ts is None
                         else max(self._last_ts, pkt.ts))
        if pkt.keyframe:
            # F4B-FIX5: estimar el GOP real por cámara con la distancia entre
            # keyframes consecutivos (para dimensionar la retención).
            # Un hueco de llegada (>2 s sin paquetes) es reconexión, no GOP.
            hueco = (float(pkt.ts - prev_last_ts)
                     if prev_last_ts is not None else None)
            if (self._ultimo_kf_ts is not None
                    and pkt.ts > self._ultimo_kf_ts
                    and (hueco is None or hueco <= 2.0)):
                delta = float(pkt.ts - self._ultimo_kf_ts)
                # Ignorar huecos de reconexión (no son GOP reales).
                if 0 < delta <= max(120.0, self.max_window_s * 2):
                    self._gop_muestras.append(round(delta, 3))
                    self.gop_max_s = round(max(self._gop_muestras), 3)
                    self.gop_estimado_s = self.gop_max_s
            if self._ultimo_kf_ts is None or pkt.ts > self._ultimo_kf_ts:
                self._ultimo_kf_ts = float(pkt.ts)
            idx = len(self._keyframe_ts)
            # Inserción ordenada por timestamp (normalmente al final).
            pos = bisect.bisect_right(self._keyframe_ts, pkt.ts)
            self._keyframe_ts.insert(pos, pkt.ts)
            self._keyframe_seq.insert(pos, seq)
            if idx != pos:
                pass
        self.packets_aceptados += 1

        evicted = 0
        # 1) Ventana temporal: conservar desde el keyframe anterior al inicio
        # de ventana (nunca dejar el búfer empezando en un no-keyframe). Con
        # F4B-FIX5 la ventana efectiva cubre al menos un GOP completo.
        evicted += self._evict_older_than(pkt.ts - self.ventana_efectiva())
        # 2) Presupuesto global/local: evictar GOPs completos desde el más
        # antiguo.
        evicted += self._enforce_budget()
        # 3) Presupuesto compartido F2 (si se inyectó): sincronizar en bloques.
        if not self._sincronizar_f2():
            # No cabe en el global compartido: liberar GOPs propios y
            # reintentar; si aun así no cabe, vaciar este búfer para no
            # sobrecomprometer el límite común.
            for _ in range(64):
                if self._sincronizar_f2():
                    break
                if self._evict_oldest_gop() <= 0:
                    break
            if not self._sincronizar_f2():
                while self._packets:
                    p = self._pop_packet()
                    evicted += p.size
                    self.evicted_packets += 1
                self._sincronizar_f2(force=True)
                self.paquetes_rechazados += 1
                self.packets_aceptados = max(0, self.packets_aceptados - 1)
                return {"ok": False, "motivo": "presupuesto_f2",
                        "evicted": evicted, "bytes": self._bytes}
        return {"ok": True, "motivo": "", "seq": seq,
                "bytes": self._bytes, "evicted": evicted,
                "total_bytes": self._bytes}

    # -- ventana GOP-aware (F4B-FIX5) ------------------------------------
    @_locked
    def ventana_efectiva(self) -> float:
        """Ventana de retención: al menos un GOP observado (acotada).

        Si la cámara tiene GOP de 45 s y la ventana base es 7 s, retener solo
        7 s deja el búfer sin keyframe la mayor parte del tiempo y toda
        recuperación falla (`sin_keyframe_o_parametros`). La ventana efectiva
        se dimensiona al GOP estimado con margen y se acota a ``max_window_s``;
        el presupuesto global (``budget_bytes``/F2) sigue mandando.
        """
        base = float(self.window_s)
        if not self.auto_gop or self.gop_estimado_s <= 0:
            return base
        gop = float(self.gop_estimado_s)
        return float(min(self.max_window_s, max(base, gop * 1.1 + 0.5)))

    # -- evicción --------------------------------------------------------
    def _sincronizar_f2(self, force: bool = False) -> bool:
        """Sincroniza la reserva F2 con los bytes retenidos, en bloques.

        Reserva/libera ``delta`` solo cuando alcanza ``F2_SYNC_BYTES`` (o al
        forzar en ``clear``). Devuelve False si el presupuesto compartido no
        permite la reserva pendiente.
        """
        if self.presupuesto is None:
            return True
        target = int(self._bytes)
        delta = target - int(self._reservado_f2)
        if delta > 0:
            if not force and delta < F2_SYNC_BYTES:
                return True
            try:
                r = self.presupuesto.reservar(
                    self.owner_id, "buffer", delta, pid=os.getpid())
            except Exception:  # noqa: BLE001
                r = {"ok": False}
            if not r.get("ok"):
                return False
            self._reservado_f2 += delta
            return True
        if delta < 0:
            liberar = -delta
            if not force and liberar < F2_SYNC_BYTES:
                return True
            try:
                self.presupuesto.liberar(self.owner_id, "buffer", liberar)
            except Exception:  # noqa: BLE001
                pass
            self._reservado_f2 = max(0, self._reservado_f2 - liberar)
        return True

    def _pop_packet(self) -> CompressedPacket | None:
        if not self._packets:
            return None
        pkt = self._packets.popleft()
        self._bytes = max(0, self._bytes - pkt.size)
        if pkt.keyframe:
            try:
                idx = self._keyframe_seq.index(pkt.seq)
                self._keyframe_seq.pop(idx)
                self._keyframe_ts.pop(idx)
            except ValueError:
                pass
        return pkt

    def _evict_oldest_gop(self) -> int:
        """Evicta el GOP más antiguo completo; devuelve bytes liberados.

        V4.10 (AC03): si algún paquete del GOP está en una ventana reservada,
        no se evicta (se cuenta ``reservas_evitadas``) y se detiene la
        evicción para no romper el orden ni el GOP.
        """
        if not self._packets:
            return 0
        n = len(self._packets)
        if self._packets[0].keyframe:
            end = 1
            while end < n and not self._packets[end].keyframe:
                end += 1
        else:
            end = 0
            while end < n and not self._packets[end].keyframe:
                end += 1
        if end <= 0:
            return 0
        gop = [self._packets[i] for i in range(end)]
        if any(self._protegido_locked(p.ts) for p in gop):
            self.reservas_evitadas += 1
            return 0
        liberado = 0
        for _ in range(end):
            p = self._pop_packet()
            if p is None:
                break
            liberado += p.size
            self.evicted_packets += 1
        self.evicted_bytes += liberado
        if liberado:
            self.evicted_gops += 1
        return liberado

    def _evict_older_than(self, cutoff: float) -> int:
        liberado = 0
        while self._packets and self._packets[0].ts < cutoff:
            # F4B-FIX5: nunca evictar por antigüedad el GOP más reciente. Si el
            # GOP real es mayor que la ventana, quedarse sin keyframe deja el
            # búfer inservible; se conserva el último GOP (acotado por el
            # presupuesto, que sí puede descartarlo en `_enforce_budget`).
            if sum(1 for p in self._packets if p.keyframe) <= 1:
                break
            # Solo evicta si el paquete más antiguo pertenece a un GOP que
            # puede retirarse completo sin dejar el inicio sin keyframe.
            n = self._evict_oldest_gop()
            if n <= 0:
                break
            liberado += n
        self.evicted_bytes += 0
        return liberado

    def _enforce_budget(self) -> int:
        liberado = 0
        if self.budget_bytes <= 0:
            return 0
        while self._bytes > self.budget_bytes and self._packets:
            # Contar GOPs restantes.
            n_gops = sum(1 for p in self._packets if p.keyframe)
            if n_gops <= 1:
                if self.permitir_sobre_presupuesto_un_gop:
                    break
                if any(self._protegido_locked(p.ts) for p in self._packets):
                    # Ventana reservada: no se descarta material en uso.
                    self.reservas_evitadas += 1
                    break
                # Un único GOP supera el presupuesto: se descarta completo
                # (no se deja un GOP parcial/indecodificable).
                while self._packets:
                    p = self._pop_packet()
                    liberado += p.size
                    self.evicted_packets += 1
                self.evicted_bytes += liberado
                self.evicted_gops += 1
                break
            ev = self._evict_oldest_gop()
            if ev <= 0:
                # GOP más antiguo protegido por una reserva: no se puede
                # seguir evictando sin romper el orden/GOP.
                break
            liberado += ev
        return liberado

    # -- recuperación ----------------------------------------------------
    @_locked
    def recover(self, start_ts: float, end_ts: float, *,
                pre_s: float | None = None, post_s: float | None = None,
                requiere_keyframe: bool = True) -> dict | None:
        """Recupera un paquete decodificable que cubre ``[start_ts, end_ts]``.

        Incluye el keyframe anterior al inicio (o el más cercano dentro del
        rango si no hay anterior), los parámetros de códec y todos los paquetes
        hasta ``end_ts + post_s``. Devuelve ``None`` si no hay keyframe o
        parámetros de códec suficientes.
        """
        pre = self.pre_s if pre_s is None else max(0.0, float(pre_s))
        post = self.post_s if post_s is None else max(0.0, float(post_s))
        inicio = min(float(start_ts), float(end_ts)) - pre
        fin = max(float(start_ts), float(end_ts)) + post
        kf = self.keyframe_anterior(inicio)
        if kf is None:
            # El inicio pedido precede a lo retenido: se usa el PRIMER
            # keyframe disponible, siempre que sea anterior al fin del evento
            # (la ventana pre puede quedar parcialmente fuera del búfer).
            primero = (self.keyframe_anterior(float("inf"))
                       if self._keyframe_ts else None)
            primer_ts = min(self._keyframe_ts) if self._keyframe_ts else None
            if primero is not None and primer_ts is not None and \
                    primer_ts <= fin + 1e-9:
                # El keyframe más antiguo del búfer (invariante: primer paquete).
                if self._packets and self._packets[0].keyframe:
                    kf = self._packets[0]
                else:
                    kf = primero
            if kf is None:
                return None
        if requiere_keyframe and not kf.keyframe:
            return None
        if self.codec_params is None:
            return None
        lista = list(self._packets)
        inicio_idx = None
        for i, p in enumerate(lista):
            if p.seq == kf.seq:
                inicio_idx = i
                break
        if inicio_idx is None:
            return None
        candidatos = lista[inicio_idx:]
        ultimo_idx = -1
        for i, p in enumerate(candidatos):
            if p.ts <= fin + 1e-9:
                ultimo_idx = i
        if ultimo_idx < 0:
            return None
        paquetes = candidatos[:ultimo_idx + 1]
        if not paquetes or paquetes[0].seq != kf.seq:
            return None
        # El primer paquete debe ser el keyframe y estar dentro de la ventana
        # solicitada (keyframe anterior + parámetros de códec).
        return {
            "codec": self.codec,
            "codec_params": self.codec_params,
            "codificacion": self.codec,
            "keyframe": kf.to_dict(),
            "keyframe_ts": kf.ts,
            "packets": list(paquetes),
            "packet_count": len(paquetes),
            "bytes": sum(p.size for p in paquetes),
            "first_ts": min(p.ts for p in paquetes),
            "last_ts": max(p.ts for p in paquetes),
            "ventana": {"start": inicio, "end": fin, "pre_s": pre,
                        "post_s": post},
            "cubre_evento": (min(p.ts for p in paquetes) <= float(start_ts)
                             and max(p.ts for p in paquetes)
                             >= float(end_ts)),
            "decodable_independientemente": False,
            "requiere_keyframe": True,
            "decodificable": True,
            "incluye_keyframe_y_parametros": True,
        }

    def recover_event(self, event_start: float, event_end: float) -> dict | None:
        """Recupera un pase/evento usando la ventana pre/post configurada."""
        return self.recover(event_start, event_end)

    @_locked
    def snapshot_decodificable_detalle(
            self, t0: float, t1: float, *, margen_s: float = 2.0,
            tol_cobertura_s: float = 1.0,
            max_gap_s: float | None = None) -> dict:
        """V4.9: ventana decodificable para la ruta HQ histórica.

        A diferencia de ``recover`` (ventana pre/post de retro), devuelve la
        ventana EXACTA pedida ``[t0, t1]`` **incluyendo** el keyframe más
        reciente con ``ts <= t0`` (sin el cual no se puede decodificar) y los
        paquetes hasta ``t1 + margen_s`` (reordenación/B-frames). Rechaza con
        motivo exacto si el búfer perdió el inicio, no hay keyframe, no cubre
        ``t1`` o hay un hueco de captura incompatible. Las referencias a los
        paquetes son inmutables (``CompressedPacket`` congelado) y se copian
        fuera del candado.
        """
        tf0, tf1 = float(t0), float(t1)
        if tf1 < tf0:
            tf0, tf1 = tf1, tf0
        if not self._packets:
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = "buffer_vacio"
            return {"ok": False, "motivo": "buffer_vacio"}
        if self.codec_params is None:
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = "sin_parametros_codec"
            return {"ok": False, "motivo": "sin_parametros_codec"}
        kf = self.keyframe_anterior(tf0)
        if kf is None:
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = "sin_keyframe_previo"
            return {"ok": False, "motivo": "sin_keyframe_previo",
                    "oldest_ts": float(self._packets[0].ts),
                    "requested": {"start": tf0, "end": tf1}}
        lista = list(self._packets)
        idx_kf = None
        for i, p in enumerate(lista):
            if p.seq == kf.seq:
                idx_kf = i
                break
        if idx_kf is None:
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = "keyframe_no_retenido"
            return {"ok": False, "motivo": "keyframe_no_retenido"}
        fin = tf1 + max(0.0, float(margen_s))
        cand = []
        for p in lista[idx_kf:]:
            if p.ts <= fin + 1e-9:
                cand.append(p)
            else:
                break
        if not cand:
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = "ventana_vacia"
            return {"ok": False, "motivo": "ventana_vacia"}
        first_ts = min(p.ts for p in cand)
        last_ts = max(p.ts for p in cand)
        tol = float(tol_cobertura_s)
        if last_ts < tf1 - tol:
            # V4.10 (D04): distinguir ESPERA DE COLA de VENTANA PERDIDA.
            # V4.9 hacía `evicted = _packets[-1].ts < tf1 - tol` y etiquetaba
            # "ventana_evictada" cualquier cola retrasada, descartando pases que
            # aún podían recuperarse al llegar el resto del stream.
            tail_ts = float(self._packets[-1].ts)
            head_ts = float(self._packets[0].ts)
            if tail_ts < tf1 - tol:
                motivo = "waiting_tail"     # la cola aún no alcanza t1
            elif head_ts > tf0 + tol:
                motivo = "head_evicted"     # el inicio pedido ya fue desalojado
            else:
                motivo = "capture_gap"      # falta cobertura interna hasta t1
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = motivo
            return {"ok": False, "motivo": motivo, "last_ts": float(last_ts),
                    "tail_ts": tail_ts, "head_ts": head_ts,
                    "t1": tf1, "requested": {"start": tf0, "end": tf1}}
        gap_lim = (float(max_gap_s) if max_gap_s is not None
                   else max(2.0, self.permitir_reorder_s * 2.0))
        max_gap = 0.0
        for a, b in zip(cand, cand[1:]):
            d = float(b.ts) - float(a.ts)
            if d > max_gap:
                max_gap = d
        if max_gap > gap_lim:
            self.snapshots_fail += 1
            self.ultimo_motivo_snapshot = "hueco_captura"
            return {"ok": False, "motivo": "hueco_captura",
                    "max_gap_s": round(max_gap, 3),
                    "requested": {"start": tf0, "end": tf1}}
        truncado = bool(first_ts > tf0 + 1e-6)
        self.snapshots_ok += 1
        self.ultimo_motivo_snapshot = ""
        return {
            "ok": True,
            "motivo": "",
            "packets": cand,
            "codec": self.codec,
            "codec_params": self.codec_params,
            "keyframe_seq": int(kf.seq),
            "keyframe_ts": float(kf.ts),
            "t0": float(first_ts),
            "t1": float(last_ts),
            "first_ts": float(first_ts),
            "last_ts": float(last_ts),
            "bytes": sum(p.size for p in cand),
            "packet_count": len(cand),
            "max_gap_s": round(max_gap, 3),
            "truncado": truncado,
            "requested": {"start": tf0, "end": tf1,
                          "margen_s": float(margen_s)},
        }

    @_locked
    def snapshot_parcial_detalle(
            self, t0: float, t1: float, *, margen_s: float = 2.0,
            tol_cobertura_s: float = 1.0,
            max_gap_s: float | None = None) -> dict:
        """V4.11: ventana TOLERANTE con cobertura explícita.

        Se usa cuando el snapshot estricto falla por
        ``sin_keyframe_previo``/``hueco_captura``/``head_evicted``: elige el
        mejor segmento continuo decodificable (desde un keyframe retenido)
        que cubra total o parcialmente ``[t0, t1]``. NUNCA oculta el hueco:
        devuelve ``cobertura='parcial'`` y ``motivo_original`` con la causa.
        Sin ningún tramo que solape el paso, falla con motivo exacto.
        """
        tf0, tf1 = float(t0), float(t1)
        if tf1 < tf0:
            tf0, tf1 = tf1, tf0
        if not self._packets:
            return {"ok": False, "motivo": "buffer_vacio"}
        if self.codec_params is None:
            return {"ok": False, "motivo": "sin_parametros_codec"}
        fin = tf1 + max(0.0, float(margen_s))
        tol = float(tol_cobertura_s)
        gap_lim = (float(max_gap_s) if max_gap_s is not None
                   else max(2.0, self.permitir_reorder_s * 2.0))
        lista = list(self._packets)
        # Primer keyframe retenido que pueda servir (al anterior a tf0 o, si
        # el inicio fue desalojado, el primer keyframe DENTRO del paso).
        kf = self.keyframe_anterior(tf0)
        motivo_original = ""
        if kf is None:
            kf = next((p for p in lista
                       if p.keyframe and p.ts <= fin + 1e-9), None)
            motivo_original = "sin_keyframe_previo"
            if kf is None or kf.ts > tf1 + tol:
                return {"ok": False, "motivo": "sin_keyframe_previo"}
        try:
            idx_kf = next(i for i, p in enumerate(lista) if p.seq == kf.seq)
        except StopIteration:
            return {"ok": False, "motivo": "keyframe_no_retenido"}
        cand = [p for p in lista[idx_kf:] if p.ts <= fin + 1e-9]
        if not cand:
            return {"ok": False, "motivo": "ventana_vacia"}
        # Segmentar por huecos > gap_lim; cada segmento debe empezar en keyframe.
        raw_segs: list[list] = []
        cur = [cand[0]]
        for a, b in zip(cand, cand[1:]):
            if (float(b.ts) - float(a.ts)) > gap_lim:
                raw_segs.append(cur)
                cur = [b]
            else:
                cur.append(b)
        raw_segs.append(cur)
        segs: list[list] = []
        gaps: list[dict] = []
        for i, seg in enumerate(raw_segs):
            if i > 0:
                prev = raw_segs[i - 1][-1]
                gaps.append({"from": round(float(prev.ts), 3),
                             "to": round(float(seg[0].ts), 3),
                             "gap_s": round(float(seg[0].ts) - float(prev.ts),
                                            3)})
            # Recortar al primer keyframe del segmento (sin él no decodifica).
            kf_i = next((j for j, p in enumerate(seg) if p.keyframe), None)
            if kf_i is None:
                continue
            segs.append(seg[kf_i:])
        if not segs:
            return {"ok": False, "motivo": "sin_keyframe_previo"}
        best = None
        best_key = None
        for seg in segs:
            s0, s1 = float(seg[0].ts), float(seg[-1].ts)
            overlap = max(0.0, min(s1, tf1) - max(s0, tf0))
            cubre = (s0 <= tf0 + tol and s1 >= tf1 - tol)
            if s1 < tf0 - tol or s0 > tf1 + tol:
                continue
            key = (1 if cubre else 0, overlap, s1)
            if best_key is None or key > best_key:
                best_key, best = key, seg
        if best is None:
            # Ningún tramo solapa el paso pedido: motivo exacto, nunca silencio.
            tail_ts = float(lista[-1].ts)
            if tail_ts < tf1 - tol:
                motivo = "waiting_tail"
            elif float(lista[0].ts) > tf0 + tol:
                motivo = "head_evicted"
            else:
                motivo = "capture_gap"
            return {"ok": False, "motivo": motivo,
                    "oldest_ts": float(lista[0].ts), "tail_ts": tail_ts,
                    "requested": {"start": tf0, "end": tf1}}
        s0, s1 = float(best[0].ts), float(best[-1].ts)
        max_gap = 0.0
        for a, b in zip(best, best[1:]):
            d = float(b.ts) - float(a.ts)
            if d > max_gap:
                max_gap = d
        completa = (s0 <= tf0 + tol and s1 >= tf1 - tol
                    and max_gap <= gap_lim and not motivo_original)
        motivo_final = motivo_original
        if not motivo_final:
            if max_gap > gap_lim or gaps:
                motivo_final = "hueco_captura"
            elif s0 > tf0 + tol:
                motivo_final = "head_truncado"
            elif s1 < tf1 - tol:
                motivo_final = "tail_truncado"
        return {
            "ok": True,
            "motivo": "",
            "cobertura": "completa" if completa else "parcial",
            "motivo_original": motivo_final,
            "huecos": gaps,
            "packets": best,
            "codec": self.codec,
            "codec_params": self.codec_params,
            "keyframe_seq": int(best[0].seq),
            "keyframe_ts": float(best[0].ts),
            "t0": s0, "t1": s1,
            "first_ts": s0, "last_ts": s1,
            "bytes": sum(p.size for p in best),
            "packet_count": len(best),
            "max_gap_s": round(max_gap, 3),
            "truncado": bool(s0 > tf0 + tol or s1 < tf1 - tol),
            "requested": {"start": tf0, "end": tf1,
                          "margen_s": float(margen_s)},
        }

    @_locked
    def snapshot_decodificable(self, t0: float, t1: float, *,
                               margen_s: float = 2.0) -> dict | None:
        """Ventana decodificable ``[t0, t1]`` o ``None`` si no es recuperable."""
        res = self.snapshot_decodificable_detalle(t0, t1, margen_s=margen_s)
        return res if res.get("ok") else None

    @_locked
    def es_decodificable(self, seq: int) -> bool:
        """¿El paquete está precedido por su keyframe y hay codec params?"""
        if self.codec_params is None:
            return False
        for p in self._packets:
            if p.keyframe:
                pass
            if p.seq == seq:
                return True
        return False

    # -- liberación/estado ----------------------------------------------
    @_locked
    def clear(self) -> dict:
        """Liberación determinista de todo el búfer."""
        libres = 0
        n = 0
        while self._packets:
            p = self._pop_packet()
            libres += p.size
            n += 1
        self._keyframe_ts.clear()
        self._keyframe_seq.clear()
        self._bytes = 0
        self._sincronizar_f2(force=True)
        return {"paquetes_liberados": n, "bytes_liberados": libres,
                "bytes": self._bytes}

    def release(self) -> dict:
        return self.clear()

    @_locked
    def stats(self) -> dict:
        idx = self.indice()
        util = (round(self._bytes / self.budget_bytes * 100.0, 2)
                if self.budget_bytes else 0.0)
        return {
            "enabled_flag": retro_buffer_enabled(),
            "codec": self.codec,
            "codec_params": (self.codec_params.to_dict()
                             if self.codec_params else None),
            "window_s": self.window_s,
            "pre_s": self.pre_s,
            "post_s": self.post_s,
            "auto_gop": self.auto_gop,
            "max_window_s": self.max_window_s,
            "ventana_efectiva_s": round(self.ventana_efectiva(), 3),
            "gop_estimado_s": self.gop_estimado_s,
            "gop_max_s": self.gop_max_s,
            "budget_bytes": self.budget_bytes,
            "budget_mb": round(self.budget_bytes / MB, 1),
            "bytes": self._bytes,
            "utilizacion_pct": util,
            "packets": len(self._packets),
            "packets_aceptados": self.packets_aceptados,
            "paquetes_rechazados": self.paquetes_rechazados,
            "evicted_packets": self.evicted_packets,
            "evicted_bytes": self.evicted_bytes,
            "evicted_gops": self.evicted_gops,
            "desplazados_sin_keyframe": self.desplazados_sin_keyframe,
            "snapshots_ok": self.snapshots_ok,
            "snapshots_fail": self.snapshots_fail,
            "ultimo_motivo_snapshot": self.ultimo_motivo_snapshot,
            "indice": idx,
            "reservado_f2": self._reservado_f2,
            "reservas_activas": self.reservas_activas,
            "reservas_vencidas": int(getattr(self, "reservas_vencidas", 0)),
            "reservas_evitadas": self.reservas_evitadas,
            "presupuesto_f2": self.presupuesto is not None,
            "sobre_presupuesto": bool(self.budget_bytes
                                      and self._bytes > self.budget_bytes),
        }
