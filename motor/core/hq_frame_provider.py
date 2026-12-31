#!/usr/bin/env python3
"""Interfaz/proveedor de fotogramas HQ (esqueleto F4A para F4B).

F4A deja el contrato estable y proveedores nulos/básicos; la recuperación
retrospectiva completa (decodificación bajo demanda + cableado end-to-end) se
implementa en F4B.

Contrato:
- ``capabilities() -> dict``: capacidades del proveedor (main, nvr, buffer...).
- ``available(camera_id: str) -> bool``.
- ``request_frame(camera_id, ts, *, deadline_s=None) -> dict | None``: devuelve
  una referencia/paquete recuperable (no necesariamente una imagen ya
  decodificada); ``None`` si no está disponible.
- ``close() -> None``.

Nunca se interpreta un paquete comprimido aislado como imagen decodificable:
el proveedor devuelve el **paquete recuperable** con keyframe y parámetros de
códec (``decodable_independientemente=False``); la decodificación es explícita
en la capa que lo consuma.
"""
from __future__ import annotations

import math
import os
import re
import signal
import subprocess
import threading
import time
from typing import Protocol, runtime_checkable


@runtime_checkable
class HQFrameProvider(Protocol):
    def capabilities(self) -> dict: ...

    def available(self, camera_id: str) -> bool: ...

    def request_frame(self, camera_id: str, ts: float, *,
                      deadline_s: float | None = None) -> dict | None: ...

    def close(self) -> None: ...


class NullHQFrameProvider:
    """Proveedor nulo (sin captura HQ; comportamiento por defecto seguro)."""

    def capabilities(self) -> dict:
        return {"main": False, "nvr": False, "compressed_buffer": False,
                "provider": "null"}

    def available(self, camera_id: str) -> bool:
        return False

    def request_frame(self, camera_id: str, ts: float, *,
                      deadline_s: float | None = None) -> dict | None:
        return None

    def close(self) -> None:
        return None


class CompressedRingProvider:
    """Proveedor básico sobre búferes comprimidos por cámara (F4A).

    Devuelve el paquete recuperable del ``CompressedRingBuffer`` de la cámara
    para el instante pedido (con keyframe anterior + parámetros de códec). No
    decodifica: F4B realiza la decodificación bajo demanda.
    """

    def __init__(self, buffers: dict | None = None) -> None:
        self.buffers = dict(buffers or {})
        self.solicitudes = 0
        self.recuperadas = 0

    def capabilities(self) -> dict:
        return {"main": True, "nvr": False, "compressed_buffer": True,
                "provider": "compressed_ring"}

    def available(self, camera_id: str) -> bool:
        return str(camera_id) in self.buffers

    def request_frame(self, camera_id: str, ts: float, *,
                      deadline_s: float | None = None) -> dict | None:
        self.solicitudes += 1
        ring = self.buffers.get(str(camera_id))
        if ring is None:
            return None
        rec = ring.recover(float(ts) - ring.pre_s, float(ts) + ring.post_s)
        if rec is not None:
            self.recuperadas += 1
        return rec

    def close(self) -> None:
        for ring in self.buffers.values():
            try:
                ring.clear()
            except Exception:  # noqa: BLE001
                pass
        self.buffers.clear()

    def stats(self) -> dict:
        return {"buffers": len(self.buffers),
                "solicitudes": self.solicitudes,
                "recuperadas": self.recuperadas}


# ---------------------------------------------------------------------------
# V3/F4B: recuperación retrospectiva + correspondencia temporal + servicio E2E
# ---------------------------------------------------------------------------


def emparejar_temporal(frames_principal, frames_substream,
                       max_delta_s: float = 0.15) -> dict:
    """Correspondencia temporal entre stream principal y substream.

    Empareja cada fotograma del principal con el del substream más cercano en
    ``|dt| <= max_delta_s`` (correspondencia 1:1 codiciosa ordenada). Devuelve
    pares y estadísticas de cobertura/desfase.
    """
    principal = sorted(
        [f for f in (frames_principal or []) if isinstance(f, dict)
         and f.get("ts") is not None], key=lambda f: float(f["ts"]))
    sub = sorted(
        [f for f in (frames_substream or []) if isinstance(f, dict)
         and f.get("ts") is not None], key=lambda f: float(f["ts"]))
    usados: set[int] = set()
    pares = []
    desfases = []
    for fp in principal:
        tp = float(fp["ts"])
        mejor = None
        for i, fs in enumerate(sub):
            if i in usados:
                continue
            dt = float(fs["ts"]) - tp
            if abs(dt) <= float(max_delta_s):
                if mejor is None or abs(dt) < abs(mejor[0]):
                    mejor = (dt, i, fs)
        if mejor is not None:
            dt, i, fs = mejor
            usados.add(i)
            pares.append({"principal": fp, "substream": fs,
                          "delta_s": round(dt, 4)})
            desfases.append(abs(dt))
    return {
        "pares": pares,
        "n_principal": len(principal),
        "n_substream": len(sub),
        "emparejados": len(pares),
        "cobertura": (round(len(pares) / len(principal), 4)
                      if principal else 0.0),
        "desfase_medio_s": (round(sum(desfases) / len(desfases), 4)
                            if desfases else 0.0),
        "desfase_max_s": round(max(desfases), 4) if desfases else 0.0,
        "max_delta_s": float(max_delta_s),
    }


def priorizar_cercania(frames, objetivo_ts: float, *, max_frames: int = 8):
    """Ordena/limita fotogramas priorizando los más cercanos al movimiento."""
    validos = [f for f in (frames or []) if isinstance(f, dict)
               and f.get("ts") is not None]
    validos.sort(key=lambda f: (abs(float(f["ts"]) - float(objetivo_ts)),
                                float(f["ts"])))
    if max_frames and max_frames > 0:
        validos = validos[:int(max_frames)]
    return sorted(validos, key=lambda f: float(f["ts"]))


def retro_async_enabled() -> bool:
    """Decode retrospectivo asíncrono (`RF_F4_RETRO_ASYNC`, ON por defecto).

    F4B-FIX5: la decodificación debe salir de la ruta caliente de captura
    (`_on_candidate`) y acotarse con una cola pequeña.
    """
    raw = os.environ.get("RF_F4_RETRO_ASYNC")
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get("RF_F4_RETRO_ASYNC")
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None or str(raw).strip() == "":
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def retro_prioridad_governor() -> int:
    """Prioridad F2 de la recuperación (`RF_F4_RETRO_PRIORIDAD`, def. 2).

    2 = ``evidencia_minima``: las imágenes anteriores al disparo son evidencia
    mínima del evento; con el governor CRÍTICO (permite <=2) se sigue
    recuperando, pero con cola acotada y sin crecer.
    """
    raw = os.environ.get("RF_F4_RETRO_PRIORIDAD")
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get("RF_F4_RETRO_PRIORIDAD")
        except Exception:  # noqa: BLE001
            raw = None
    try:
        return int(float(raw)) if raw not in (None, "") else 2
    except (TypeError, ValueError):
        return 2


class RetroRecoveryService:
    """Recuperación retrospectiva end-to-end (F4B).

    - ``registrar_paquete``: alimenta el ``CompressedRingBuffer`` de la cámara
      (inyectable; la fuente real de paquetes comprimidos se conecta por
      ``compressed_source`` o llamando a este método).
    - ``solicitar``: ante un evento/movimiento recupera los paquetes anteriores
      del búfer, decodifica **solo** la ventana necesaria (decoder inyectable),
      prioriza la región cercana al movimiento, entrega al consumidor/selector
      (``on_frames`` o ``broker`` F3 con prioridad V2=2) y libera las
      referencias temporales inmediatamente.
    - Degradación segura: cualquier fallo (sin keyframe, decoder caído,
      presupuesto, excepción) devuelve ``ok=False`` con motivo y **nunca**
      tumba la captura principal.
    - Activación por lista de cámaras (``RF_F4_RETRO_CAMERAS``) + flag global.
    """

    def __init__(
        self,
        *,
        buffers: dict | None = None,
        strategy=None,
        decoder=None,
        decoders: dict | None = None,
        on_frames=None,
        broker=None,
        encoder=None,
        deliver=None,
        local_id: int = 1,
        presupuesto=None,
        owner_id: str = "retro-recovery",
        max_frames: int = 8,
        camera_event_priority: int = 2,
        camaras_activas=None,
        reloj=None,
        liberar_frames: bool = True,
        async_decode: bool = False,
        max_pendientes: int = 2,
        governor=None,
        prioridad_governor: int | None = None,
        post_wait_s: float = 0.5,
        post_wait_max_s: float = 1.5,
        global_activo: bool = False,
    ) -> None:
        self.buffers: dict = dict(buffers or {})
        self.strategy = strategy
        self.decoder = decoder
        self.decoders = dict(decoders or {})
        self.on_frames = on_frames
        self.broker = broker
        self.encoder = encoder
        # V4/S09: vía ÚNICA de entrega confirmada al almacén + consumidor.
        # Si se inyecta `deliver`, no se usa `on_frames` ni `broker` (evita
        # doble entrega). El acuse debe acreditar bytes accesibles y reserva
        # transferida antes del finally de `solicitar()`.
        self.deliver = deliver
        self.local_id = int(local_id)
        self.presupuesto = presupuesto
        self.owner_id = str(owner_id)
        self.max_frames = max(1, int(max_frames or 8))
        self.camera_event_priority = int(camera_event_priority)
        self.reloj = reloj or time.time
        self.liberar_frames = bool(liberar_frames)
        self.camaras_activas = (set(str(c) for c in camaras_activas)
                                if camaras_activas is not None else set())
        # Política global (V4/S09): misma política para todo el inventario,
        # sin listas de cámaras piloto. `activa()` admite cualquiera si está
        # activo el modo global; `camaras_activas` puede llevar el inventario
        # real para métricas por cámara (incluidos ceros).
        self.global_activo = bool(global_activo)
        self.post_wait_s = max(0.0, float(post_wait_s or 0.0))
        self.post_wait_max_s = max(self.post_wait_s,
                                   float(post_wait_max_s or 0.0))
        self.solicitudes = 0
        self.eventos_solicitados = 0
        self.eventos_admitidos = 0
        self.eventos_decodificables = 0
        self.eventos_decodificados = 0
        self.fallos = 0
        self.fallos_entrega = 0
        self.recuperadas = 0
        self.frames_entregados = 0
        self.frames_anteriores = 0
        # V4.1/R05.6: "anteriores" en conjuntos compatibles. `frames_anteriores`
        # = seleccionados; `anteriores_entregados` = realmente entregados de
        # entre los anteriores. El porcentaje usa entregados/entregados.
        self.anteriores_entregados = 0
        self.eventos_con_anterior_disponible = 0
        self.eventos_con_anterior_entregada = 0
        self.frames_decodificadas_total = 0
        self.frames_pretrigger_total = 0
        self.frames_consumidas = 0
        self.frames_inferidas = 0
        self.frames_mejoradas = 0
        self.bytes_decodificados_total = 0
        self.bytes_entregados_total = 0
        self.wall_ms_total = 0.0
        self.cpu_ms_total = 0.0
        self.wall_ms_max = 0.0
        self.fallos_por_causa: dict = {}
        self.por_camara: dict = {}
        self.ultimos_motivos: dict = {}
        self.redundantes = 0
        self.entregas_confirmadas = 0
        self._seq = 0
        # F4B-FIX5: decode retrospectivo asíncrono y acotado (fuera de la
        # ruta caliente `_on_candidate`).
        self.async_decode = bool(async_decode)
        self.max_pendientes = max(1, int(max_pendientes or 1))
        self.governor = governor
        self.prioridad_governor = (int(prioridad_governor)
                                   if prioridad_governor is not None else 2)
        self.pendientes = 0
        self.procesadas = 0
        self.descartes_cola = 0
        self.pausas_governor = 0
        self.ultimo_descarte = ""
        self._cola = None
        self._worker = None
        self._cerrando = threading.Event()
        self._lock = threading.Lock()
        # V4/S09: deduplicación de solicitudes pendientes por cámara/evento.
        self._pendientes_meta: list = []
        self._delivered_recent: dict = {}

    # -- activación ------------------------------------------------------
    def activar_camaras(self, camaras, *, global_activo: bool | None = None) -> None:
        self.camaras_activas = {str(c) for c in (camaras or [])}
        if global_activo is not None:
            self.global_activo = bool(global_activo)

    def activa(self, camera_id: str) -> bool:
        return (self.global_activo
                or str(camera_id) in self.camaras_activas)

    # -- métricas por cámara ---------------------------------------------
    def _cam_stats(self, camera_id: str) -> dict:
        cid = str(camera_id)
        st = self.por_camara.get(cid)
        if st is None:
            st = {
                "solicitudes": 0, "admitidas": 0, "decodificables": 0,
                "decodificadas": 0, "frames_decodificadas": 0,
                "frames_pretrigger": 0, "frames_entregadas": 0,
                "anteriores_entregadas": 0,
                "eventos_con_anterior": 0, "eventos_con_anterior_entregada": 0,
                "consumidas": 0, "inferidas": 0, "mejoradas": 0,
                "fallos": 0, "fallos_entrega": 0, "bytes_decodificados": 0,
                "bytes_entregados": 0, "ultimo_motivo": "",
            }
            self.por_camara[cid] = st
        return st

    def _motivo_fallo(self, motivo: str, camera_id: str | None = None) -> None:
        self.fallos += 1
        self.fallos_por_causa[motivo] = int(
            self.fallos_por_causa.get(motivo, 0)) + 1
        if camera_id is not None:
            st = self._cam_stats(camera_id)
            st["fallos"] += 1
            st["ultimo_motivo"] = motivo
            self.ultimos_motivos[str(camera_id)] = motivo

    def _actualizar_stats_camara_buffer(self, camera_id: str) -> None:
        """Refresca byte/GOP observados por cámara para el informe."""
        cid = str(camera_id)
        st = self._cam_stats(cid)
        ring = self.buffers.get(cid)
        if ring is None:
            return
        try:
            st["buffer_bytes"] = int(getattr(ring, "bytes", 0) or 0)
            st["gop_s"] = round(float(getattr(ring, "gop_estimado_s", 0.0)
                                      or 0.0), 3)
            st["ventana_efectiva_s"] = round(float(
                getattr(ring, "ventana_efectiva", lambda: 0.0)() or 0.0), 3)
            idx = ring.indice()
            span = float(idx.get("span_s") or 0.0)
            if span > 0.5:
                st["bitrate_mbps"] = round(
                    float(idx.get("bytes", 0) or getattr(ring, "bytes", 0))
                    * 8.0 / span / 1e6, 3)
            else:
                st["bitrate_mbps"] = round(float(
                    st.get("bitrate_mbps", 0.0) or 0.0), 3)
            # Dimensionado de referencia: bitrate×(GOP+ventana)/8 + overhead.
            try:
                gop = float(getattr(ring, "gop_estimado_s", 0.0) or 0.0)
                vent = float(ring.ventana_efectiva() or 0.0)
                mbps = float(st.get("bitrate_mbps", 0.0) or 0.0)
                st["retencion_estimada_bytes"] = int(
                    mbps * 1e6 / 8.0 * max(vent, gop + vent))
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

    # -- feedback del consumidor (V4/S09) --------------------------------
    def notificar(self, camera_id: str, kind: str, n: int = 1) -> None:
        """Feedback del consumidor para cerrar el embudo de métricas.

        ``kind``: ``consumida``, ``inferida``, ``mejorada``, ``no_mejora``,
        ``fallida``.
        """
        n = max(0, int(n or 0))
        if n <= 0:
            return
        cid = str(camera_id)
        st = self._cam_stats(cid)
        if kind in ("consumida", "consumed"):
            self.frames_consumidas += n
            st["consumidas"] += n
        elif kind in ("inferida", "inferred"):
            self.frames_inferidas += n
            st["inferidas"] += n
        elif kind in ("mejorada", "improved"):
            self.frames_mejoradas += n
            st["mejoradas"] += n
        elif kind in ("fallida", "failed"):
            st["fallos"] += n
        elif kind in ("no_mejora", "not_improved"):
            st["no_mejora"] = int(st.get("no_mejora", 0)) + n

    def perfil_camara(self, camera_id: str) -> str:
        if self.strategy is not None:
            try:
                return self.strategy.perfil(str(camera_id))
            except Exception:  # noqa: BLE001
                pass
        return "DUAL_COMPRESSED" if not self.camaras_activas else "MAIN_WARM"

    # -- ingesta de paquetes comprimidos ---------------------------------
    def _budget_por_camara(self, camera_id: str):
        """Techo justo del búfer comprimido por cámara (V4/S09).

        El presupuesto global F2 (512 MiB por defecto) es compartido por ambos
        locales y todo el inventario. Sin un techo por cámara, una cámara con
        GOP muy largo podía acapararlo y dejar al resto sin referencias
        decodificables. Se reparte el límite global entre las cámaras activas.
        """
        if self.presupuesto is None:
            return None
        try:
            lim = int(self.presupuesto.limites.get("buffer", 0) or 0)
        except Exception:  # noqa: BLE001
            lim = 0
        if lim <= 0:
            return None
        n = max(1, len(self.camaras_activas) or 1)
        return max(1, lim // n)

    def registrar_paquete(self, camera_id: str, packet, *, codec="h264",
                          codec_params=None, pre_s=None, post_s=None,
                          window_s=None, budget_bytes=None) -> dict:
        from motor.core.compressed_ring_buffer import (CodecParams,
                                                       CompressedRingBuffer)
        cid = str(camera_id)
        if not self.activa(cid):
            return {"ok": False, "motivo": "camara_no_activa"}
        st = self._cam_stats(cid)
        ring = self.buffers.get(cid)
        if ring is None:
            if budget_bytes is None:
                budget_bytes = self._budget_por_camara(cid)
            ring = CompressedRingBuffer(
                pre_s=pre_s, post_s=post_s, window_s=window_s,
                budget_bytes=budget_bytes, codec=codec,
                presupuesto=self.presupuesto,
                owner_id=f"{self.owner_id}:{cid}")
            self.buffers[cid] = ring
        self._actualizar_stats_camara_buffer(cid)
        if codec_params is not None:
            if isinstance(codec_params, dict):
                codec_params = CodecParams(**codec_params)
            if ring.codec_params is None:
                ring.configurar_codec(codec_params)
            else:
                # F4B-FIX4: los parámetros pueden llegar incompletos (SPS y
                # después PPS) o el tap puede reconectar y verlos de nuevo. Se
                # actualizan si el extradata nuevo es Annex-B y contiene al
                # anterior (superset). Nunca se degrada a un extradata peor.
                extra = getattr(codec_params, "extradata", b"") or b""
                actual = getattr(ring.codec_params, "extradata", b"") or b""
                if (extra and extra != actual and actual in extra
                        and b"\x00\x00\x01" in extra):
                    try:
                        ring.configurar_codec(CodecParams(
                            ring.codec_params.codec,
                            ring.codec_params.width or codec_params.width,
                            ring.codec_params.height or codec_params.height,
                            extra,
                            ring.codec_params.nal_length_size))
                    except Exception:  # noqa: BLE001 — nunca rompe la captura
                        pass
        try:
            return ring.append(packet)
        except Exception as exc:  # noqa: BLE001 — nunca rompe la captura
            self.fallos += 1
            return {"ok": False, "motivo": f"error_append:{type(exc).__name__}"}

    # -- recuperación ----------------------------------------------------
    def _decoder_para(self, camera_id: str):
        fn = self.decoders.get(str(camera_id))
        return fn or self.decoder

    # -- encolado asíncrono acotado (F4B-FIX5) ---------------------------
    def _asegurar_worker(self) -> None:
        import queue
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            if self._cola is None:
                self._cola = queue.Queue(maxsize=self.max_pendientes)
            self._cerrando.clear()
            self._worker = threading.Thread(
                target=self._bucle_async, name=f"{self.owner_id}-decode",
                daemon=True)
            self._worker.start()

    def _bucle_async(self) -> None:
        q = self._cola
        if q is None:
            return
        while not self._cerrando.is_set():
            try:
                item = q.get(timeout=0.5)
            except Exception:  # noqa: BLE001 — queue.Empty
                continue
            if item is None:
                break
            try:
                cid, event_start, event_end, kw = item
                if event_end is None:
                    event_end = self._esperar_tramo_posterior(
                        cid, float(event_start))
                    kw = dict(kw)
                    kw["tramo_posterior"] = event_end
                self.solicitar(cid, event_start, event_end, **kw)
                self.procesadas += 1
            except Exception:  # noqa: BLE001 — nunca tumba el worker
                self.fallos += 1
            finally:
                with self._lock:
                    self.pendientes = max(0, int(self.pendientes) - 1)
                    self._pendientes_meta = [
                        m for m in self._pendientes_meta
                        if not (m.get("cid") == item[0]
                                and m.get("start") == float(item[1]))]

    def _esperar_tramo_posterior(self, camera_id: str,
                                 event_start: float) -> float | None:
        """Espera acotada a que llegue el tramo posterior del evento (S09).

        Se ejecuta SOLO en el worker asíncrono (nunca bloquea la captura
        inmediata). Si el final del evento se desconoce al primer candidato,
        se espera a tener ``post_wait_s`` de paquetes posteriores (o al tope
        ``post_wait_max_s``) y se devuelve el fin observado.
        """
        if self.post_wait_s <= 0.0:
            ring = self.buffers.get(str(camera_id))
            return (ring.indice().get("last_ts") if ring is not None
                    and len(ring) else None)
        deadline = time.monotonic() + self.post_wait_max_s
        target = float(event_start) + self.post_wait_s
        while not self._cerrando.is_set() and time.monotonic() < deadline:
            ring = self.buffers.get(str(camera_id))
            last = ring.indice().get("last_ts") if ring is not None else None
            if last is not None and float(last) >= target:
                return min(float(last), target)
            time.sleep(0.05)
        ring = self.buffers.get(str(camera_id))
        last = ring.indice().get("last_ts") if ring is not None else None
        if last is not None and float(last) > float(event_start):
            return min(float(last), target)
        return None

    def solicitar_async(self, camera_id: str, event_start: float,
                        event_end: float | None = None, **kw) -> dict:
        """Encola la recuperación fuera de la ruta caliente de captura.

        - Respeta el governor F2: si el estado no permite la prioridad de la
          recuperación (``prioridad_governor``, por defecto 2 = evidencia
          mínima) no se encola y se registra `pausas_governor`.
        - Cola acotada (`max_pendientes`): si está llena se descarta con
          motivo `cola_llena` (no crece ni bloquea la captura).
        - V4/S09: cancela redundantes por cámara (mismo event_key o disparo
          solapado) y admite de forma justa (una entrada por cámara).
        """
        cid = str(camera_id)
        try:
            if not self.activa(cid):
                return {"encolado": False, "motivo": "camara_no_activa"}
            gov = self.governor
            if gov is not None:
                try:
                    permitido = bool(gov.permite_prioridad(
                        self.prioridad_governor))
                    estado = str(getattr(gov, "estado", "") or "")
                except Exception:  # noqa: BLE001
                    permitido, estado = True, ""
                if not permitido:
                    self.pausas_governor += 1
                    self.ultimo_descarte = f"governor_{estado or 'bloqueado'}"
                    return {"encolado": False,
                            "motivo": self.ultimo_descarte}
            event_key = str(kw.get("event_key") or "")
            trigger = float(kw.get("trigger_ts", event_start) or event_start)
            self._asegurar_worker()
            if self._cola is None:
                return {"encolado": False, "motivo": "cola_no_disponible"}
            with self._lock:
                pendientes = int(self.pendientes)
            if pendientes >= self.max_pendientes:
                self.descartes_cola += 1
                self.ultimo_descarte = "cola_llena"
                return {"encolado": False, "motivo": "cola_llena"}
            with self._lock:
                for m in self._pendientes_meta:
                    if m.get("cid") != cid:
                        continue
                    mismo_evento = bool(event_key and m.get("event_key") == event_key)
                    solapado = abs(float(m.get("trigger", 0.0)) - trigger) < 0.5
                    if mismo_evento or solapado:
                        self.redundantes += 1
                        return {"encolado": False, "motivo": "redundante"}
            try:
                self._cola.put_nowait((cid, float(event_start), event_end,
                                       dict(kw)))
            except Exception:  # noqa: BLE001 — queue.Full
                self.descartes_cola += 1
                self.ultimo_descarte = "cola_llena"
                return {"encolado": False, "motivo": "cola_llena"}
            with self._lock:
                self.pendientes += 1
                self._pendientes_meta.append({
                    "cid": cid, "start": float(event_start),
                    "trigger": trigger, "event_key": event_key})
            return {"encolado": True, "motivo": ""}
        except Exception as exc:  # noqa: BLE001 — degradación segura
            return {"encolado": False, "motivo": f"error:{type(exc).__name__}"}

    # -- diagnóstico y entrega confirmada (V4/S09) -----------------------
    def _diagnosticar_sin_paquete(self, ring, inicio: float,
                                  fin: float) -> str:
        try:
            kfs = ring.keyframes()
            if not kfs:
                return "sin_keyframe"
            if getattr(ring, "codec_params", None) is None:
                return "sin_parametros_codec"
            if ring._packets and bool(getattr(ring._packets[0], "keyframe",
                                              False)):
                if float(ring._packets[0].ts) > fin + 1e-9:
                    return "keyframe_posterior_al_evento"
            try:
                gop = float(getattr(ring, "gop_estimado_s", 0.0) or 0.0)
                vent = float(ring.ventana_efectiva() or 0.0)
                if gop > 0 and gop > vent + 1e-6:
                    return "gop_excede_retencion"
            except Exception:  # noqa: BLE001
                pass
            return "sin_keyframe_o_parametros"
        except Exception:  # noqa: BLE001
            return "sin_keyframe_o_parametros"

    def _entregar(self, cid: str, seleccion: list, resultado: dict, *,
                  local_id=None, event_key="", frame_ref="", ref_size=None,
                  roi=None, frame_idx=None) -> dict:
        """Vía ÚNICA de entrega confirmada (V4/S09).

        Precedencia: ``deliver`` (confirmada) > ``on_frames`` (compat) >
        sin receptor. NO se envía solo metadatos al broker: si no hay vía que
        confirme bytes accesibles y reserva transferida, ``delivered=0``.
        """
        meta = {
            "local_id": int(local_id if local_id is not None else self.local_id),
            "event_key": str(event_key or ""),
            "frame_ref": str(frame_ref or ""),
            "ref_size": tuple(ref_size) if ref_size else (),
            "roi": tuple(roi) if roi is not None else None,
            "frame_idx": frame_idx,
            "camera_id": cid,
            "trigger_ts": resultado.get("trigger_ts"),
            "event_start": resultado.get("event_start"),
            "event_end": resultado.get("event_end"),
            "ventana": resultado.get("ventana"),
            "correspondencia_temporal": resultado.get(
                "correspondencia_temporal"),
        }
        resultado["delivery_meta"] = {
            k: v for k, v in meta.items() if k != "frames"
        }
        if self.deliver is not None:
            try:
                ack = self.deliver(cid, seleccion, resultado)
            except Exception as exc:  # noqa: BLE001
                self.fallos_entrega += 1
                return {"ok": False, "delivered": 0,
                        "motivo": f"deliver_error:{type(exc).__name__}"}
            if isinstance(ack, bool):
                return {"ok": bool(ack),
                        "delivered": len(seleccion) if ack else 0,
                        "reserved": bool(ack),
                        "bytes_accessible": bool(ack), "bytes": 0,
                        "motivo": "" if ack else "rechazado"}
            if isinstance(ack, int):
                return {"ok": ack > 0, "delivered": max(0, ack),
                        "reserved": ack > 0, "bytes_accessible": ack > 0,
                        "bytes": 0,
                        "motivo": "" if ack > 0 else "rechazado"}
            if isinstance(ack, dict):
                return dict(ack)
            self.fallos_entrega += 1
            return {"ok": False, "delivered": 0,
                    "motivo": "ack_invalido"}
        if self.on_frames is not None:
            try:
                res = self.on_frames(cid, seleccion, resultado)
            except Exception as exc:  # noqa: BLE001
                self.fallos_entrega += 1
                return {"ok": False, "delivered": 0,
                        "motivo": f"on_frames_error:{type(exc).__name__}"}
            if isinstance(res, dict):
                return dict(res)
            if isinstance(res, int):
                return {"ok": res > 0, "delivered": max(0, res),
                        "reserved": res > 0, "bytes_accessible": res > 0,
                        "bytes": 0,
                        "motivo": "" if res > 0 else "rechazado"}
            # Compatibilidad: callback síncrono sin acuse explícito; se asume
            # que consumió antes de volver (los tests históricos no acreditan
            # bytes). La vía de producción usa `deliver` con acuse.
            return {"ok": True, "delivered": len(seleccion),
                    "reserved": True, "bytes_accessible": True, "bytes": 0,
                    "motivo": "", "ack_implicito": True}
        self.fallos_entrega += 1
        return {"ok": False, "delivered": 0, "motivo": "sin_receptor"}

    def solicitar(self, camera_id: str, event_start: float,
                  event_end: float | None = None, *,
                  motion_ts: float | None = None,
                  trigger_ts: float | None = None,
                  deadline_s: float | None = None,
                  local_id: int | None = None,
                  event_key: str = "",
                  frame_ref: str = "",
                  ref_size=None,
                  roi=None,
                  frame_idx=None,
                  tramo_posterior=None) -> dict:
        """Recupera los fotogramas anteriores al disparo para un evento."""
        self.solicitudes += 1
        self.eventos_solicitados += 1
        cid = str(camera_id)
        cam_st = self._cam_stats(cid)
        cam_st["solicitudes"] += 1
        t_wall = time.perf_counter()
        t_cpu = time.process_time()
        inicio = min(float(event_start),
                     float(event_end if event_end is not None else event_start))
        fin = max(float(event_start),
                  float(event_end if event_end is not None else event_start))
        trigger = float(trigger_ts if trigger_ts is not None else inicio)
        resultado = {
            "ok": False, "motivo": "", "camera_id": cid,
            "event_start": inicio, "event_end": fin,
            "trigger_ts": trigger, "frames": [], "frames_count": 0,
            "anteriores_al_disparo": 0, "pct_anteriores": 0.0,
            "delivered": 0, "delivery_confirmed": False,
            "delivery_motivo": "", "bytes_entregados": 0,
            "degradado": True, "recursos_liberados": True,
            "timestamps": [], "frames_refs_liberadas": False,
            "correspondencia_temporal": {},
            "event_key": str(event_key or ""),
            "frame_ref": str(frame_ref or ""),
            "ref_size": tuple(ref_size) if ref_size else None,
            "geometry": tuple(roi) if roi is not None else None,
            "tramo_posterior": tramo_posterior,
        }
        reserved_decoded = 0
        decoded_owner = f"{self.owner_id}:decoded"
        try:
            if not self.activa(cid):
                resultado["motivo"] = "camara_no_activa"
                self._motivo_fallo(resultado["motivo"], cid)
                return resultado
            ring = self.buffers.get(cid)
            if ring is None:
                resultado["motivo"] = "sin_buffer"
                self._motivo_fallo(resultado["motivo"], cid)
                return resultado
            self._actualizar_stats_camara_buffer(cid)
            # Presupuesto F2 (si hay uno inyectado) también para decodificados.
            if self.presupuesto is not None:
                try:
                    lim_dec = int(self.presupuesto.limites.get("decoded", 0) or 0)
                    uso = self.presupuesto.snapshot().get("usado", {}).get(
                        "decoded", 0)
                    if lim_dec > 0 and float(uso) >= lim_dec:
                        resultado["motivo"] = "presupuesto_decoded"
                        self._motivo_fallo(resultado["motivo"], cid)
                        return resultado
                except Exception:  # noqa: BLE001
                    pass
            # F4B-FIX5: no decodificar ventana posterior innecesaria cuando el
            # disparo está al final del evento (se buscan imágenes ANTERIORES).
            try:
                post = float(getattr(ring, "post_s", 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                post = 0.0
            if trigger <= fin:
                post_eff = min(post, max(0.0, trigger - fin) + 0.5)
            else:
                post_eff = post
            paquete = ring.recover(inicio, fin, post_s=post_eff)
            if paquete is None:
                resultado["motivo"] = self._diagnosticar_sin_paquete(
                    ring, inicio, fin)
                self._motivo_fallo(resultado["motivo"], cid)
                return resultado
            self.eventos_admitidos += 1
            cam_st["admitidas"] += 1
            self.eventos_decodificables += 1
            cam_st["decodificables"] += 1
            decoder = self._decoder_para(cid)
            if decoder is None:
                resultado["motivo"] = "decoder_no_disponible"
                self._motivo_fallo(resultado["motivo"], cid)
                return resultado
            ventana = paquete.get("ventana") or {}
            t0 = float(ventana.get("start", inicio))
            t1 = float(ventana.get("end", fin))
            # Decodificar SOLO la ventana requerida; el decoder devuelve una
            # lista de {ts, frame} (o (ts, frame)).
            crudos = decoder(paquete, t0, t1)
            frames = []
            for item in (crudos or []):
                if isinstance(item, dict):
                    ts = item.get("ts")
                    frame = item.get("frame", item.get("imagen"))
                    if ts is None:
                        continue
                    frames.append({"ts": float(ts), "frame": frame,
                                   "camera_id": cid, "source": "retro",
                                   "codec": paquete.get("codec")})
                elif isinstance(item, (tuple, list)) and len(item) >= 2:
                    frames.append({"ts": float(item[0]), "frame": item[1],
                                   "camera_id": cid, "source": "retro",
                                   "codec": paquete.get("codec")})
            frames = [f for f in frames if t0 - 1e-6 <= f["ts"] <= t1 + 1e-6]
            # Deduplicación temporal (dos paquetes/decoder pueden repetir ts).
            unicos = []
            vistos_ts = set()
            for f in sorted(frames, key=lambda x: (x["ts"], x["camera_id"])):
                clave_ts = round(float(f["ts"]), 3)
                if clave_ts in vistos_ts:
                    continue
                vistos_ts.add(clave_ts)
                unicos.append(f)
            frames = unicos
            if not frames:
                # F4B-FIX4: una ventana que no produce ninguna imagen no es una
                # recuperación; se declara como fallo diagnosticable (antes
                # contaba como `recuperada` con 0 frames).
                resultado["motivo"] = "sin_frames_decodificados"
                self._motivo_fallo(resultado["motivo"], cid)
                return resultado
            self.eventos_decodificados += 1
            cam_st["decodificadas"] += 1
            self.frames_decodificadas_total += len(frames)
            cam_st["frames_decodificadas"] += len(frames)
            decoded_bytes = 0
            for f in frames:
                fr = f.get("frame")
                nb = getattr(fr, "nbytes", None)
                if isinstance(nb, int) and nb > 0:
                    decoded_bytes += nb
            self.bytes_decodificados_total += decoded_bytes
            cam_st["bytes_decodificados"] += decoded_bytes
            if self.presupuesto is not None and decoded_bytes > 0:
                try:
                    r = self.presupuesto.reservar(
                        decoded_owner, "decoded", decoded_bytes,
                        pid=os.getpid())
                except Exception:  # noqa: BLE001
                    r = {"ok": False, "motivo": "error_presupuesto"}
                if not r.get("ok"):
                    resultado["motivo"] = "presupuesto_decoded"
                    self._motivo_fallo(resultado["motivo"], cid)
                    return resultado
                reserved_decoded = decoded_bytes
            objetivo = float(motion_ts if motion_ts is not None
                             else (inicio + fin) / 2.0)
            seleccion = priorizar_cercania(frames, objetivo,
                                           max_frames=self.max_frames)
            anteriores = [f for f in seleccion if f["ts"] <= trigger + 1e-6]
            if seleccion:
                # Se priorizan las imágenes anteriores al disparo para el
                # pase; el resto se conserva hasta max_frames si hay hueco.
                seleccion = anteriores + [
                    f for f in seleccion if f["ts"] > trigger + 1e-6]
            self.frames_pretrigger_total += len(anteriores)
            cam_st["frames_pretrigger"] += len(anteriores)
            desfases_trigger = [float(f["ts"]) - trigger
                                for f in seleccion]
            resultado.update({
                "ok": True, "motivo": "", "degradado": False,
                "frames": seleccion, "frames_count": len(seleccion),
                "timestamps": [round(float(f["ts"]), 3)
                               for f in seleccion],
                "anteriores_al_disparo": len(anteriores),
                "pct_anteriores": round(len(anteriores) / len(seleccion), 4)
                if seleccion else 0.0,
                "paquete": {
                    "codec": paquete.get("codec"),
                    "keyframe_ts": paquete.get("keyframe_ts"),
                    "first_ts": paquete.get("first_ts"),
                    "last_ts": paquete.get("last_ts"),
                    "packet_count": paquete.get("packet_count"),
                    "cubre_evento": paquete.get("cubre_evento"),
                    "decodable_independientemente":
                        paquete.get("decodable_independientemente", False),
                },
                "ventana": {"start": t0, "end": t1},
                "correspondencia_temporal": {
                    "trigger_ts": trigger,
                    "ventana_start": t0, "ventana_end": t1,
                    "desfase_max_s": round(max(
                        [abs(f["ts"] - objetivo) for f in seleccion],
                        default=0.0), 4),
                    "desfase_trigger_max_s": round(max(
                        [abs(d) for d in desfases_trigger],
                        default=0.0), 4),
                    "frames_antes_trigger": len(anteriores),
                },
            })
            # V4/S09: vía ÚNICA de entrega confirmada; el acuse debe acreditar
            # bytes accesibles y reserva transferida antes del finally.
            ack = self._entregar(
                cid, seleccion, resultado, local_id=local_id,
                event_key=event_key, frame_ref=frame_ref,
                ref_size=ref_size, roi=roi, frame_idx=frame_idx)
            delivered = int(ack.get("delivered", 0) or 0)
            bytes_del = int(ack.get("bytes", 0) or 0)
            if (not bool(ack.get("ok", False))
                    or delivered <= 0
                    or ack.get("reserved") is False
                    or ack.get("bytes_accessible") is False):
                delivered = 0
                bytes_del = 0
                if not resultado["delivery_motivo"]:
                    resultado["delivery_motivo"] = str(
                        ack.get("motivo") or "no_confirmado")
                self.fallos_entrega += 1
                cam_st["fallos_entrega"] += 1
            resultado["delivered"] = delivered
            resultado["delivery_confirmed"] = delivered > 0
            resultado["delivery_motivo"] = str(
                ack.get("motivo", "") or resultado["delivery_motivo"])
            resultado["bytes_entregados"] = bytes_del
            resultado["delivery_ack"] = {
                k: v for k, v in ack.items() if k not in ("frames",)
            }
            self.frames_entregados += delivered
            cam_st["frames_entregadas"] += delivered
            self.bytes_entregados_total += bytes_del
            cam_st["bytes_entregados"] += bytes_del
            if delivered > 0:
                self.entregas_confirmadas += 1
            self.frames_anteriores += len(anteriores)
            if anteriores:
                self.eventos_con_anterior_disponible += 1
                cam_st["eventos_con_anterior"] = int(
                    cam_st.get("eventos_con_anterior", 0)) + 1
            # V4.1/R05.6: contar anteriores ENTREGADOS con conjunto compatible
            # (timestamps entregados del acuse). Si el acuse no detalla y no se
            # entregó toda la selección, queda "desconocido" (no se cuenta como
            # éxito). Nunca se divide seleccionados/entregados.
            delivered_ts = ack.get("delivered_ts")
            ant_ent: int | None
            if isinstance(delivered_ts, list) and delivered_ts:
                ant_ent = sum(
                    1 for ts in delivered_ts
                    if float(ts) <= float(trigger) + 1e-6)
            elif delivered <= 0:
                ant_ent = 0
            elif delivered >= len(seleccion):
                ant_ent = len(anteriores)
            else:
                ant_ent = None
            resultado["anteriores_entregados"] = ant_ent
            if ant_ent is not None:
                self.anteriores_entregados += int(ant_ent)
                cam_st["anteriores_entregadas"] = int(
                    cam_st.get("anteriores_entregadas", 0)) + int(ant_ent)
                if ant_ent > 0:
                    self.eventos_con_anterior_entregada += 1
                    cam_st["eventos_con_anterior_entregada"] = int(
                        cam_st.get("eventos_con_anterior_entregada", 0)) + 1
            self.recuperadas += 1
            cam_st["recuperadas"] = int(cam_st.get("recuperadas", 0)) + 1
        except Exception as exc:  # noqa: BLE001 — degradación segura
            resultado["ok"] = False
            detalle = str(exc)
            if detalle:
                resultado["motivo"] = (
                    f"error:{type(exc).__name__}:{detalle[:160]}")
            else:
                resultado["motivo"] = f"error:{type(exc).__name__}"
            resultado["degradado"] = True
            self._motivo_fallo(resultado["motivo"], cid)
        finally:
            # Liberar referencias temporales de fotogramas YA entregados (los
            # bytes quedan en el almacén si y solo si el acuse fue confirmado).
            if self.liberar_frames and resultado.get("frames"):
                for f in resultado["frames"]:
                    if isinstance(f, dict):
                        f["frame"] = None
                resultado["frames_refs_liberadas"] = True
            if reserved_decoded > 0 and self.presupuesto is not None:
                try:
                    self.presupuesto.liberar(decoded_owner, "decoded",
                                             reserved_decoded)
                except Exception:  # noqa: BLE001
                    pass
            resultado["recursos_liberados"] = True
            _wall_ms = (time.perf_counter() - t_wall) * 1000.0
            _cpu_ms = (time.process_time() - t_cpu) * 1000.0
            resultado["wall_ms"] = round(_wall_ms, 3)
            resultado["cpu_ms"] = round(_cpu_ms, 3)
            self.wall_ms_total += max(0.0, _wall_ms)
            self.cpu_ms_total += max(0.0, _cpu_ms)
            self.wall_ms_max = max(self.wall_ms_max, max(0.0, _wall_ms))
        return resultado

    def stats(self) -> dict:
        # Rellena ceros para todas las cámaras activas (incluidas las que nunca
        # pidieron recuperación), tal como exige el informe global.
        for cid in sorted(self.camaras_activas):
            self._cam_stats(cid)
            if cid in self.buffers:
                self._actualizar_stats_camara_buffer(cid)
        red = 0.0
        for st in self.por_camara.values():
            red += float(st.get("bitrate_mbps", 0.0) or 0.0)
        return {
            "activadas": sorted(self.camaras_activas),
            "global": bool(self.global_activo),
            "buffers": len(self.buffers),
            "solicitudes": self.solicitudes,
            "recuperadas": self.recuperadas,
            "fallos": self.fallos,
            "fallos_entrega": int(self.fallos_entrega),
            "entregas_confirmadas": int(self.entregas_confirmadas),
            "redundantes": int(self.redundantes),
            "doble_entrega": 0,
            "delivery_mode": ("deliver" if self.deliver is not None
                              else ("on_frames" if self.on_frames is not None
                                    else "none")),
            "frames_entregados": self.frames_entregados,
            "frames_anteriores": self.frames_anteriores,
            "frames_anteriores_entregados": int(self.anteriores_entregados),
            "eventos_con_anterior_disponible": int(
                self.eventos_con_anterior_disponible),
            "eventos_con_anterior_entregada": int(
                self.eventos_con_anterior_entregada),
            # V4.1/R05.6: proporción con conjuntos COMPATIBLES (anteriores
            # entregados / frames entregados). Sin denominador -> sin datos
            # (None), no 0/éxito.
            "pct_anteriores_global": (
                round(self.anteriores_entregados
                      / self.frames_entregados, 4)
                if self.frames_entregados else None),
            "pct_eventos_con_anterior": (
                round(self.eventos_con_anterior_entregada
                      / self.eventos_con_anterior_disponible, 4)
                if self.eventos_con_anterior_disponible else None),
            "ultimos_motivos": dict(self.ultimos_motivos),
            "fallos_por_causa": dict(self.fallos_por_causa),
            "bytes_decodificados_total": int(self.bytes_decodificados_total),
            "bytes_entregados_total": int(self.bytes_entregados_total),
            "red_agregada_mbps": round(red, 3),
            "cpu_ms_total": round(self.cpu_ms_total, 3),
            "wall_ms_total": round(self.wall_ms_total, 3),
            "wall_ms_max": round(self.wall_ms_max, 3),
            "cpu_ms_medio": round(
                self.cpu_ms_total / max(1, self.eventos_solicitados), 3),
            "counters": {
                "requested_events": int(self.eventos_solicitados),
                "admitted_events": int(self.eventos_admitidos),
                "decodable_events": int(self.eventos_decodificables),
                "decoded_events": int(self.eventos_decodificados),
                "decoded_frames": int(self.frames_decodificadas_total),
                "pretrigger_valid_frames": int(self.frames_pretrigger_total),
                "delivered_events": int(self.entregas_confirmadas),
                "delivered_frames": int(self.frames_entregados),
                "consumed_frames": int(self.frames_consumidas),
                "inferred_frames": int(self.frames_inferidas),
                "improved_frames": int(self.frames_mejoradas),
                "failed_events": int(self.fallos),
                "failed_deliveries": int(self.fallos_entrega),
            },
            "por_camara": {
                cid: dict(st) for cid, st in sorted(self.por_camara.items())
            },
            "async_decode": bool(self.async_decode),
            "max_pendientes": int(self.max_pendientes),
            "pendientes": int(self.pendientes),
            "procesadas": int(self.procesadas),
            "descartes_cola": int(self.descartes_cola),
            "pausas_governor": int(self.pausas_governor),
            "ultimo_descarte": self.ultimo_descarte,
            "prioridad_governor": int(self.prioridad_governor),
            "gop_por_camara": {
                cid: round(float(getattr(r, "gop_estimado_s", 0.0) or 0.0), 3)
                for cid, r in self.buffers.items()},
        }

    def close(self) -> None:
        self._cerrando.set()
        cola = self._cola
        if cola is not None:
            try:
                cola.put_nowait(None)
            except Exception:  # noqa: BLE001 — cola llena: el worker sale solo
                pass
        worker = self._worker
        if (worker is not None and worker.is_alive()
                and worker is not threading.current_thread()):
            try:
                worker.join(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        self._worker = None
        self._cola = None
        for ring in self.buffers.values():
            try:
                ring.clear()
            except Exception:  # noqa: BLE001
                pass
        self.buffers.clear()
        # Liberar reservas F2 del servicio (decodificados).
        if self.presupuesto is not None:
            try:
                self.presupuesto.liberar(f"{self.owner_id}:decoded", None)
            except Exception:  # noqa: BLE001
                pass



# ---------------------------------------------------------------------------
# V3/F4B-fix: fuente REAL de paquetes comprimidos (ffmpeg demux -c copy)
# ---------------------------------------------------------------------------

_TS_PACKET = 188
_MAX_EXTRADATA = 16384  # tope de SPS/PPS/VPS acumulados por códec (bytes)


def _pts_desde_pes(data: bytes) -> float | None:
    try:
        if len(data) < 9 or data[0:3] != b"\x00\x00\x01":
            return None
        flags = data[7]
        if not (flags & 0x80):  # PTS presente
            return None
        p = data[9:14]
        if len(p) < 5:
            return None
        pts = (((p[0] >> 1) & 0x07) << 30) | (p[1] << 22)
        pts |= ((p[2] >> 1) << 15) | (p[3] << 7) | (p[4] >> 1)
        return pts / 90000.0
    except (IndexError, TypeError, ValueError):
        return None


def _payload_pes(data: bytes) -> bytes:
    try:
        if len(data) < 9 or data[0:3] != b"\x00\x00\x01":
            return b""
        hlen = data[8]
        return data[9 + hlen:]
    except (IndexError, TypeError, ValueError):
        return b""


_ANNEXB_START = re.compile(rb"\x00\x00(?:\x00)?\x01")


def _next_start(data: bytes, pos: int = 0):
    """Siguiente start code Annex-B válido (misma semántica que el parser
    original: un start code de 3 bytes necesita al menos un byte después)."""
    n = len(data)
    for m in _ANNEXB_START.finditer(data, pos):
        if (m.end() - m.start()) == 3 and m.end() >= n:
            continue
        return m
    return None


def _iter_start_codes(data: bytes):
    """Devuelve (start, code_len, nal_bytes) de cada NAL Annex-B.

    Búsqueda a nivel C (`bytes`/regex) en vez del bucle byte a byte en Python
    que consumía el GIL en los 11 hilos de los taps del stream principal.
    """
    out = []
    prev = None
    pos0 = 0
    while True:
        m = _next_start(data, pos0)
        if m is None:
            break
        pos = m.start()
        if prev is not None:
            ppos, pclen = prev
            out.append((ppos, pclen, data[ppos:pos]))
        prev = (pos, m.end() - pos)
        pos0 = m.end()
    if prev is not None:
        ppos, pclen = prev
        out.append((ppos, pclen, data[ppos:]))
    return out


def inspeccionar_annexb(data: bytes, codec: str) -> dict:
    """Inspecciona un PES Annex-B: keyframe y NALs de parámetros."""
    codec = str(codec or "h264").lower()
    kf = False
    parametros = []
    for _pos, _clen, nal in _iter_start_codes(data or b""):
        if len(nal) < 5:
            continue
        header = nal[4] if nal.startswith(b"\x00\x00\x00\x01") else nal[3]
        if codec in ("h265", "hevc"):
            tipo = (header >> 1) & 0x3F
            if tipo in (16, 17, 18, 19, 20, 21):
                kf = True
            if tipo in (32, 33, 34):
                parametros.append(nal)
        else:
            tipo = header & 0x1F
            if tipo == 5:  # IDR
                kf = True
            if tipo in (7, 8):  # SPS/PPS
                parametros.append(nal)
    return {"keyframe": kf, "parametros": parametros}


class TSDemuxer:
    """Demuxer mínimo MPEG-TS → payloads PES de vídeo con PTS y códec."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.pmt_pid: int | None = None
        self.video_pid: int | None = None
        self.codec: str | None = None
        self._pes: dict[int, bytearray] = {}
        self._pts: dict[int, float | None] = {}
        self.paquetes = 0
        self.errores = 0

    def _parse_psi(self, payload: bytes, pid: int) -> None:
        if not payload:
            return
        # pointer_field
        ptr = payload[0]
        seccion = payload[1 + ptr:]
        if len(seccion) < 8:
            return
        tabla = seccion[0]
        seclen = ((seccion[1] & 0x0F) << 8) | seccion[2]
        fin = min(len(seccion), 3 + seclen - 4)
        if tabla == 0x00 and self.pmt_pid is None:
            pos = 8
            while pos + 4 <= fin:
                prog = (seccion[pos] << 8) | seccion[pos + 1]
                pidp = ((seccion[pos + 2] & 0x1F) << 8) | seccion[pos + 3]
                if prog != 0:
                    self.pmt_pid = pidp
                    break
                pos += 4
        elif tabla == 0x02 and pid == self.pmt_pid and self.video_pid is None:
            if len(seccion) < 12:
                return
            info_len = ((seccion[10] & 0x0F) << 8) | seccion[11]
            pos = 12 + info_len
            while pos + 5 <= fin:
                stype = seccion[pos]
                vpid = ((seccion[pos + 1] & 0x1F) << 8) | seccion[pos + 2]
                es_len = ((seccion[pos + 3] & 0x0F) << 8) | seccion[pos + 4]
                if stype == 0x1B:
                    self.video_pid, self.codec = vpid, "h264"
                    return
                if stype == 0x24:
                    self.video_pid, self.codec = vpid, "h265"
                    return
                pos += 5 + es_len

    def feed(self, chunk: bytes) -> list[dict]:
        self._buf.extend(chunk)
        salida: list[dict] = []
        while len(self._buf) >= _TS_PACKET:
            pkt = bytes(self._buf[:_TS_PACKET])
            del self._buf[:_TS_PACKET]
            if pkt[0] != 0x47:
                self.errores += 1
                continue
            self.paquetes += 1
            pusi = bool(pkt[1] & 0x40)
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            afc = (pkt[3] >> 4) & 0x03
            off = 4
            if afc in (2, 3):
                if off >= len(pkt):
                    continue
                off += 1 + pkt[off]
            if afc in (0, 2) or off >= len(pkt):
                continue
            payload = pkt[off:]
            if pid in (0, self.pmt_pid) and pusi:
                self._parse_psi(payload, pid)
                continue
            if self.video_pid is None or pid != self.video_pid:
                continue
            if pusi:
                prev = self._pes.pop(pid, None)
                prev_pts = self._pts.pop(pid, None)
                if prev:
                    salida.append({"data": bytes(prev), "pts": prev_pts,
                                   "codec": self.codec})
                buf = bytearray(payload)
                # PES header may start in this payload
                if buf[:3] == b"\x00\x00\x01" and len(buf) >= 9:
                    self._pts[pid] = _pts_desde_pes(bytes(buf))
                else:
                    self._pts[pid] = None
                # Guardar payload completo; se trocea en flush (payload PES)
                self._pes[pid] = bytearray(payload)
            else:
                if pid in self._pes:
                    self._pes[pid].extend(payload)
        return salida

    def flush(self) -> list[dict]:
        salida = []
        for pid, data in self._pes.items():
            salida.append({"data": bytes(data), "pts": self._pts.get(pid),
                           "codec": self.codec})
        self._pes.clear()
        self._pts.clear()
        return salida


def _cabecera_nal(nal: bytes) -> tuple[int, int] | None:
    """Devuelve (byte0, byte1) de la cabecera NAL (tras el start code)."""
    if not nal:
        return None
    off = 4 if nal.startswith(b"\x00\x00\x00\x01") else (
        3 if nal.startswith(b"\x00\x00\x01") else 0)
    if len(nal) <= off + 1:
        return None
    return nal[off], nal[off + 1]


def _codec_desde_nal(nal: bytes) -> str | None:
    """Detecta h264/h265 por la cabecera NAL sin confundir slices H.264.

    Un slice H.264 no-IDR con ``nal_ref_idc=2`` tiene primer byte ``0x41``,
    que interpretado como H.265 parece ``VPS`` (tipo 32): la detección antigua
    devolvía ``h265`` y el parser trataba todo el flujo H.264 como H.265
    (parámetros basura, keyframes perdidos). En H.265 la cabecera son 2 bytes
    con ``nuh_layer_id=0`` y ``nuh_temporal_id_plus1=1`` (segundo byte
    ``0x01``) y el primer byte es par; un slice H.264 es impar o tiene
    profile/slice header distinto de ``0x01``.
    """
    hdr = _cabecera_nal(nal)
    if hdr is None:
        return None
    h0, h1 = hdr
    if h0 & 0x80:  # forbidden_zero_bit
        return None
    t264 = h0 & 0x1F
    t265 = (h0 >> 1) & 0x3F
    if (h0 & 1) == 0 and h1 == 0x01 and t265 in (
            0, 1, 2, 3, 16, 17, 18, 19, 20, 21, 32, 33, 34):
        return "h265"
    if h0 & 1 and t264 in (1, 2, 3, 4, 5, 7):
        return "h264"
    if t264 == 8 and h0 in (0x08, 0x28, 0x48, 0x68) and h1 != 0x01:
        return "h264"  # PPS H.264 (cabecera NAL par, no confundir con H.265)
    return None


class AnnexBParser:
    """Parte un flujo Annex-B en unidades de acceso (fotogramas) sin decode.

    Usa el tipo de NAL del primer byte para detectar códec/keyframe/params y
    agrupa por VCL: un VCL nuevo cierra el AU anterior (streams de 1 slice,
    caso de las cámaras del piloto). Devuelve AUs (bytes Annex-B completos).
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.codec: str | None = None
        self._prefix = bytearray()
        self._au = bytearray()
        self._au_vcl = False
        self._au_kf = False
        # V4.12: estado de escaneo incremental (ver `feed`). `_scan` es la
        # posición del búfer desde la que aún no se ha buscado un start code;
        # `_en_nal` indica que el búfer EMPIEZA en un start code (NAL en curso).
        self._scan = 0
        self._en_nal = False
        # F4B-FIX4: lista de NALs de parámetros (bytes), no bytearray: el
        # código anterior hacía ``bytes(p)`` sobre enteros del bytearray y
        # generaba extradata de ceros (SPS/PPS perdidos → ffmpeg sin formato).
        self._params: dict[str, list[bytes]] = {}
        self.aus = 0

    @staticmethod
    def _vcl_y_kf(nal: bytes, codec: str):
        header = nal[4] if nal.startswith(b"\x00\x00\x00\x01") else nal[3]
        if codec == "h265":
            tipo = (header >> 1) & 0x3F
            return (tipo < 32, tipo in (16, 17, 18, 19, 20, 21),
                    tipo in (32, 33, 34))
        tipo = header & 0x1F
        return (tipo in (1, 2, 3, 4, 5), tipo == 5, tipo in (7, 8))

    def _emit(self, salida: list) -> None:
        if not self._au:
            return
        self.aus += 1
        salida.append({"data": bytes(self._au),
                       "codec": self.codec or "h264",
                       "keyframe": bool(self._au_kf),
                       "params": list(self._params.get(
                           self.codec or "h264", []))})
        self._au = bytearray()
        self._au_vcl = False
        self._au_kf = False

    def feed(self, chunk: bytes) -> list[dict]:
        """Alimenta el parser y devuelve los NAL completados (V4.12).

        Escaneo INCREMENTAL sobre el propio bytearray (el regex acepta buffer
        protocol, sin copias intermedias): `_scan` recuerda por dónde se quedó
        la búsqueda y `_en_nal` que el búfer empieza ya en un start code. Así
        cada byte se escanea una sola vez aunque el NAL sea de 200 KB y llegue
        en trozos de 64 KB. Antes se hacía `bytes(self._buf)` y `del
        self._buf[:m2]` por CADA NAL y se reescaneaba el búfer entero en cada
        lectura: era el 40 % del GIL de los hilos tap (perfilado 31-dic).
        """
        self._buf.extend(chunk)
        salida: list[dict] = []
        buf = self._buf
        while True:
            n = len(buf)
            if not self._en_nal:
                m1 = _next_start(buf, self._scan)
                if m1 is None:
                    # No hay start code: conservar los 3 últimos bytes (un
                    # start code de 4 puede empezar en ellos) sin reescanear.
                    self._scan = max(0, n - 3)
                    break
                ini = m1.start()
                if ini > 0:
                    del buf[:ini]
                    self._scan = max(0, self._scan - ini)
                    n = len(buf)
                self._en_nal = True
                # `_scan` queda tras el start code (3 o 4 bytes).
                self._scan = m1.end() - m1.start()
                continue
            m2 = _next_start(buf, self._scan)
            if m2 is None:
                self._scan = max(self._scan, n - 3)
                break
            nal = bytes(buf[:m2.start()])
            del buf[:m2.start()]
            # El start code encontrado abre el SIGUIENTE NAL (queda en 0).
            self._scan = m2.end() - m2.start()
            self._en_nal = True
            if nal:
                self._procesar_nal(nal, salida)
        return salida

    def _procesar_nal(self, nal: bytes, salida: list) -> None:
        if not nal:
            return
        if self.codec is None:
            detectado = _codec_desde_nal(nal)
            if detectado is None:
                # Sin evidencia suficiente de códec: no se adivina; se retiene
                # como prefijo hasta detectarlo (evita clasificar mal el flujo).
                self._prefix.extend(nal)
                return
            self.codec = detectado
        codec = self.codec or "h264"
        es_vcl, kf, es_param = self._vcl_y_kf(nal, codec)
        if es_param:
            lista = self._params.setdefault(codec, [])
            if nal not in lista:
                lista.append(nal)
            if self._au_vcl:
                # Parámetros (SPS/PPS/VPS) que llegan tras el último VCL
                # pertenecen a la siguiente unidad de acceso: cerrar la actual
                # y guardarlos como prefijo del próximo AU (no dejar un AU con
                # parámetros colgando al final, que ffmpeg rechaza).
                self._emit(salida)
            self._prefix.extend(nal)
            return
        if es_vcl:
            if self._au_vcl:
                self._emit(salida)
            if self._prefix:
                self._au.extend(self._prefix)
                self._prefix = bytearray()
            self._au.extend(nal)
            self._au_vcl = True
            if kf:
                self._au_kf = True
            return
        # SEI/otros: prefijo antes del VCL o parte del AU actual
        if self._au_vcl:
            self._au.extend(nal)
        else:
            self._prefix.extend(nal)

    def flush(self) -> list[dict]:
        salida: list[dict] = []
        # último NAL en búfer
        nals = _iter_start_codes(bytes(self._buf))
        if nals:
            self._procesar_nal(nals[-1][2], salida)
        self._emit(salida)
        self._buf.clear()
        # V4.12: reiniciar el estado de escaneo incremental.
        self._scan = 0
        self._en_nal = False
        return salida


class FFmpegPacketTap:
    """Tap RTSP → paquetes H.264/H.265 vía ffmpeg demux `-c copy` (sin decode).

    Una conexión extra por cámara (solo cámaras del piloto); el tap no
    decodifica: escribe PES Annex-B con PTS/keyframe/parámetros en el búfer.
    Aislado por cámara y con degradación segura si ffmpeg falla.
    """

    def __init__(self, url: str, on_packet, *, ffmpeg_bin: str = "ffmpeg",
                 recv_clock=None, reconnect_s: float = 2.0,
                 name: str = "retro-tap", max_reconnect_s: float = 60.0,
                 timeout_s: float | None = None,
                 video_format: str | None = None) -> None:
        self.url = str(url)
        self.on_packet = on_packet
        self.ffmpeg_bin = str(ffmpeg_bin or "ffmpeg")
        self.recv_clock = recv_clock or time.time
        self.reconnect_s = max(0.1, float(reconnect_s))
        self.max_reconnect_s = max(self.reconnect_s, float(max_reconnect_s))
        self.name = name
        self.timeout_s = timeout_s
        # Restricción opcional. Sin ella el códec se detecta en el stream del
        # demux; nunca se presupone H.264 para una cámara HEVC.
        self.video_format = video_format
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._container = None
        self.stats = {"reinicios": 0, "paquetes": 0, "keyframes": 0,
                      "errores": 0, "ultimo_error": "", "bytes": 0,
                      "primer_ts": 0.0, "ultimo_ts": 0.0,
                      "pts_reales": 0, "pts_sinteticos": 0}
        self._stats_t0 = time.monotonic()
        self._base_pts: float | None = None
        self._base_wall: float | None = None
        self._last_ts = 0.0
        self._params: dict[str, bytes] = {}

    def _cmd(self) -> list[str]:
        cmd = [self.ffmpeg_bin, "-hide_banner", "-loglevel", "error",
               "-nostdin"]
        if self.url.lower().startswith("rtsp://"):
            cmd += ["-rtsp_transport", "tcp"]
        fmt = (self.video_format
               or __import__("os").environ.get("RF_HQ_TAP_FORMAT", "h264")
               or "h264")
        fmt = "hevc" if fmt.lower() in ("h265", "hevc") else "h264"
        # Salida Annex-B cruda: los NVR/RTSP sin PTS fallan al muxear
        # mpegts ("first pts value must be set"); el parser Annex-B extrae
        # PES/PTS reales (V4.10 AC01/D03) y detecta códec/keyframe/params.
        cmd += ["-i", self.url, "-an", "-c", "copy", "-f", fmt, "pipe:1"]
        return cmd

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop,
                                        name=f"{self.name}-tap", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        container = self._container
        if container is not None:
            try:
                container.close()
            except Exception:  # noqa: BLE001
                pass
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)
        proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self._proc = None

    def _ts_para(self, pts: float | None) -> float:
        """Hora del paquete sin inventar una cadencia de captura.

        Con PTS real se conserva la diferencia entre marcas. Sin PTS, la única
        hora comprobable es la de recepción: usar un paso fijo (antes 0,04 s)
        acumulaba minutos de deriva cuando la cadencia real no era 25/s. Solo
        se aplica un mínimo monotónico de 1 ms para poder ordenar paquetes de
        la misma lectura; el llamador registra que el reloj es de recepción.
        """
        ahora = float(self.recv_clock())
        if pts is None:
            ts = ahora
        else:
            if self._base_pts is None:
                self._base_pts = pts
                self._base_wall = ahora
            ts = (self._base_wall or ahora) + (pts - self._base_pts)
        if self._last_ts and ts <= self._last_ts:
            ts = self._last_ts + 0.001
        self._last_ts = ts
        return ts

    @staticmethod
    def _codec_name(stream) -> str | None:
        name = str(getattr(getattr(stream, "codec_context", None),
                           "name", "") or "").lower()
        if name in ("h264", "avc"):
            return "h264"
        if name in ("hevc", "h265"):
            return "h265"
        return None

    @staticmethod
    def _params_annexb(payload: bytes, codec: str) -> bytes:
        params = []
        for _pos, _clen, nal in _iter_start_codes(payload):
            try:
                _vcl, _kf, is_param = AnnexBParser._vcl_y_kf(nal, codec)
            except (IndexError, ValueError):
                continue
            if is_param and nal not in params:
                params.append(nal)
        return b"".join(params)

    def _emit_demux_packet(self, packet, stream, codec: str) -> bool:
        """Publica el paquete preservando PTS/DTS/time_base del demux."""
        from motor.core.compressed_ring_buffer import CodecParams, CompressedPacket

        payload = bytes(packet)
        if not payload:
            return False
        if not (payload.startswith(b"\x00\x00\x01")
                or payload.startswith(b"\x00\x00\x00\x01")):
            self.stats["errores"] += 1
            self.stats["ultimo_error"] = "packet_not_annexb"
            return False
        tb = getattr(packet, "time_base", None) or getattr(stream, "time_base", None)
        pts_raw = getattr(packet, "pts", None)
        dts_raw = getattr(packet, "dts", None)
        try:
            pts_s = (float(pts_raw * tb)
                     if pts_raw is not None and tb is not None else None)
        except (TypeError, ValueError, OverflowError):
            pts_s = None
        ts = self._ts_para(pts_s)
        keyframe = bool(getattr(packet, "is_keyframe", False))
        if pts_s is None:
            self.stats["pts_sinteticos"] += 1
        else:
            self.stats["pts_reales"] += 1
        params_data = self._params_annexb(payload, codec)
        if params_data:
            self._params[codec] = params_data
        context = getattr(stream, "codec_context", None)
        pkt = CompressedPacket(
            seq=0, ts=ts, data=payload, keyframe=keyframe, codec=codec,
            pts=pts_raw, dts=dts_raw, time_base=tb,
            clock_domain=("pts" if pts_s is not None else "receipt"),
            pts_synthetic=pts_s is None)
        extradata = self._params.get(codec) or b""
        params = (CodecParams(
            codec, int(getattr(context, "width", 0) or 0),
            int(getattr(context, "height", 0) or 0), extradata)
                  if extradata else None)
        self.stats["paquetes"] += 1
        self.stats["bytes"] += len(payload)
        if not self.stats["primer_ts"]:
            self.stats["primer_ts"] = ts
        self.stats["ultimo_ts"] = ts
        if keyframe:
            self.stats["keyframes"] += 1
        self.on_packet(pkt, codec, params)
        return True

    def demux_once(self) -> int:
        """Abre y drena una fuente una vez usando libavformat/PyAV."""
        import av

        options = {}
        if self.url.lower().startswith("rtsp://"):
            options["rtsp_transport"] = "tcp"
            if self.timeout_s:
                options["stimeout"] = str(int(float(self.timeout_s) * 1_000_000))
        container = av.open(self.url, mode="r", options=options)
        self._container = container
        count = 0
        try:
            streams = [s for s in container.streams if s.type == "video"]
            if not streams:
                raise RuntimeError("video_stream_missing")
            stream = streams[0]
            codec = self._codec_name(stream)
            if codec is None:
                raise RuntimeError("unsupported_video_codec")
            expected = str(self.video_format or "").lower()
            if expected:
                expected = "h265" if expected in ("h265", "hevc") else "h264"
                if expected != codec:
                    raise RuntimeError("video_codec_mismatch")
            for packet in container.demux(stream):
                if self._stop.is_set():
                    break
                if self._emit_demux_packet(packet, stream, codec):
                    count += 1
        finally:
            try:
                container.close()
            finally:
                self._container = None
        return count

    def _procesar(self, parser: AnnexBParser, salida: list[dict]) -> None:
        from motor.core.compressed_ring_buffer import (CodecParams,
                                                       CompressedPacket)
        for i, item in enumerate(salida):
            payload = item.get("data") or b""
            codec = item.get("codec")
            if not payload or codec not in ("h264", "h265"):
                continue
            actual = self._params.get(codec, b"")
            for p in item.get("params") or []:
                if (p and p not in actual
                        and len(actual) + len(p) <= _MAX_EXTRADATA):
                    actual += p
            if actual:
                self._params[codec] = actual
            # V4.10 (AC01/AC02 / D03): usar el PTS REAL extraído de PES cuando
            # existe (reloj de captura real, alineado a wall en el primer PTS).
            # Solo si el paquete no trae PTS se sintetiza un paso de 0.04 s y
            # se contabiliza como sintético (no se presenta como real).
            pts_raw = item.get("pts")
            try:
                pts = float(pts_raw) if pts_raw is not None else None
            except (TypeError, ValueError):
                pts = None
            ts = self._ts_para(pts)
            if pts is not None:
                self.stats["pts_reales"] = int(
                    self.stats.get("pts_reales", 0)) + 1
            else:
                self.stats["pts_sinteticos"] = int(
                    self.stats.get("pts_sinteticos", 0)) + 1
            kf = bool(item.get("keyframe"))
            pkt = CompressedPacket(
                seq=0, ts=ts, data=payload, keyframe=kf, codec=codec,
                pts=(int(pts_raw) if isinstance(pts_raw, (int, float)) else None),
                clock_domain=("pts" if pts is not None else "receipt"),
                pts_synthetic=(pts is None))
            extradata = self._params.get(codec) or b""
            params = (CodecParams(codec, 0, 0, extradata)
                      if extradata else None)
            self.stats["paquetes"] += 1
            self.stats["bytes"] = int(self.stats.get("bytes", 0)) + len(payload)
            if not self.stats.get("primer_ts"):
                self.stats["primer_ts"] = ts
            self.stats["ultimo_ts"] = ts
            if kf:
                self.stats["keyframes"] += 1
            try:
                self.on_packet(pkt, codec, params)
            except Exception:  # noqa: BLE001
                self.stats["errores"] += 1

    def _loop(self) -> None:
        # Producción: demux por SUBPROCESO ffmpeg (copia, sin decode). Un fallo
        # nativo de libavformat/libavcodec mata solo al hijo ffmpeg, nunca al
        # proceso principal del stream (PyAV en hilo tumbaba rf-stream por SEGV
        # en libavformat; ver e3c073d y reinicios del 22-28 dic).
        espera = self.reconnect_s
        while not self._stop.is_set():
            parser = AnnexBParser()
            self._base_pts = None
            self._base_wall = None
            self._last_ts = 0.0
            proc = None
            try:
                proc = subprocess.Popen(
                    self._cmd(), stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    bufsize=0)
                self._proc = proc
                assert proc.stdout is not None
                while not self._stop.is_set():
                    # V4.12: lecturas de 64 KB (antes 4 KB). Un main de
                    # 2560x1440 a 15 fps son ~500 KB/s: con 4 KB eran ~125
                    # syscalls/s por cámara y otros tantos pases del parser
                    # en Python (los taps eran el 80-100 % de la CPU del
                    # runner). El parser ya no es cuadrático por NAL.
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    salida = parser.feed(chunk)
                    self._procesar(parser, salida)
                salida = parser.flush()
                self._procesar(parser, salida)
                if not self._stop.is_set():
                    self.stats["reinicios"] += 1
                    self.stats["ultimo_error"] = "eof_ffmpeg"
            except Exception as exc:  # noqa: BLE001 — aislado por cámara
                self.stats["errores"] += 1
                self.stats["ultimo_error"] = type(exc).__name__
            finally:
                try:
                    if proc is not None:
                        proc.terminate()
                        proc.wait(timeout=2)
                except Exception:  # noqa: BLE001
                    try:
                        if proc is not None:
                            proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                self._proc = None
            if self._stop.is_set():
                break
            self._stop.wait(min(espera, self.max_reconnect_s))
            espera = min(self.max_reconnect_s, espera * 1.5)


_MAX_STDERR_DECODE = 16 * 1024 * 1024
_DEFAULT_MAX_OUTPUT = 64 * 1024 * 1024
_ERROR_DECODE_RE = re.compile(
    r"(?i)(error while|invalid data|invalid nal|corrupt|concealing|"
    r"decode_slice_header|non-existing|out of range|truncated|packet corrupt|"
    r"failed to decode|cannot determine format|unsupported|no frame left|"
    r"missing reference|error submitting packet|error reinitializing)")


def _jpeg_fin(data: bytes, start: int) -> int | None:
    """Devuelve el offset tras el EOI de un JPEG válido o ``None``.

    Recorre marcadores/segmentos y el tren de entropía (bytes *stuffed* y
    marcadores de reinicio) para no confundir un ``FFD9`` dentro de un
    segmento APP con el fin real de la imagen.
    """
    n = len(data)
    if start < 0 or start + 2 > n or data[start:start + 2] != b"\xff\xd8":
        return None
    i = start + 2
    sin_longitud = {0x01, *range(0xD0, 0xD8)}
    while i < n:
        if data[i] != 0xFF:
            return None
        j = i + 1
        while j < n and data[j] == 0xFF:
            j += 1
        if j >= n:
            return None
        marker = data[j]
        i = j + 1
        if marker == 0xD9:
            return i
        if marker == 0xD8:
            continue
        if marker in sin_longitud:
            continue
        if i + 2 > n:
            return None
        seglen = (data[i] << 8) | data[i + 1]
        if seglen < 2 or i + seglen > n:
            return None
        if marker == 0xDA:
            # Cabecera SOS + datos de entropía hasta el siguiente marcador.
            k = i + seglen
            siguiente = None
            while k < n:
                if data[k] != 0xFF:
                    k += 1
                    continue
                m = k + 1
                while m < n and data[m] == 0xFF:
                    m += 1
                if m >= n:
                    return None
                b = data[m]
                if b == 0x00 or 0xD0 <= b <= 0xD7:
                    k = m + 1
                    continue
                siguiente = k
                break
            if siguiente is None:
                return None
            i = siguiente
            continue
        i += seglen
    return None


def _jpeg_frames(data: bytes) -> list[bytes]:
    out = []
    i = 0
    n = len(data or b"")
    while i < n:
        s = data.find(b"\xff\xd8", i)
        if s < 0:
            break
        fin = _jpeg_fin(data, s)
        if fin is None:
            # Imagen truncada/corrupta: no se entrega como si estuviera completa.
            break
        out.append(data[s:fin])
        i = fin
    return out


def _jpeg_completo(jpg: bytes) -> bool:
    """Valida estructura completa y (si hay OpenCV) decodificación real."""
    try:
        if not jpg or _jpeg_fin(jpg, 0) != len(jpg):
            return False
        try:
            import cv2
            import numpy as np
        except Exception:  # noqa: BLE001 — sin OpenCV basta la estructura
            return True
        arr = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        return bool(arr is not None and getattr(arr, "size", 0) > 0)
    except Exception:  # noqa: BLE001
        return False


def _sanitizar_stderr(text, max_len: int = 220) -> str:
    """Acota y limpia el stderr de ffmpeg: sin URLs RTSP ni credenciales."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    text = str(text or "")
    text = re.sub(r"(?i)\b(rtsps?|https?|tcp)://\S+", r"\1://***", text)
    text = re.sub(r"(?i)\b(user|pass|password|pwd|token|secret)=\S+",
                  r"\1=***", text)
    lineas = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errores = [ln for ln in lineas if re.search(
        r"(?i)error|invalid|cannot|unable|fail|no frame|corrupt|unsupported|"
        r"truncat|concealing|non-existing|out of range",
        ln)]
    elegido = " | ".join(errores[-3:]) if errores else (
        " | ".join(lineas[-2:]) if lineas else "")
    return " ".join(elegido.split())[-max_len:]


def _stderr_tiene_errores(stderr) -> bool:
    """¿El stderr de ffmpeg reporta un error/truncamiento de decodificación?"""
    if isinstance(stderr, (bytes, bytearray)):
        stderr = bytes(stderr).decode("utf-8", "replace")
    texto = str(stderr or "")
    for linea in texto.splitlines():
        if "Parsed_showinfo" in linea:
            continue
        if "UUID=" in linea or "User Data=" in linea:
            continue
        if _ERROR_DECODE_RE.search(linea):
            return True
    return False


def _pts_de_showinfo(stderr) -> list[float]:
    """Extrae los ``pts_time`` (orden de presentación) de ``-vf showinfo``."""
    if isinstance(stderr, (bytes, bytearray)):
        stderr = bytes(stderr).decode("utf-8", "replace")
    salida = []
    for m in re.finditer(r"Parsed_showinfo\S*.*?pts_time:\s*(-?[0-9.]+)",
                         str(stderr or "")):
        try:
            salida.append(float(m.group(1)))
        except ValueError:
            continue
    return salida


def _fps_de_showinfo(stderr) -> float | None:
    """FPS declarado por showinfo (``frame_rate: N/D``) o ``None`` si inválido."""
    if isinstance(stderr, (bytes, bytearray)):
        stderr = bytes(stderr).decode("utf-8", "replace")
    m = re.search(
        r"config in time_base:\s*[^,\s]+,\s*frame_rate:\s*"
        r"(-?\d+)\s*/\s*(-?\d+)", str(stderr or ""))
    if not m:
        return None
    try:
        num = int(m.group(1))
        den = int(m.group(2))
    except (TypeError, ValueError):
        return None
    if den <= 0 or num <= 0:
        return None
    fps = num / float(den)
    if not math.isfinite(fps) or fps <= 0 or fps > 1000:
        return None
    return fps


def _parametros_validos(extradata: bytes, fmt: str) -> bool:
    """¿El extradata contiene SPS+PPS (H.264) o VPS+SPS+PPS (H.265) Annex-B?"""
    if not extradata or len(extradata) < 8 or b"\x00\x00\x01" not in extradata:
        return False
    tipos = set()
    for _pos, _clen, nal in _iter_start_codes(extradata):
        hdr = _cabecera_nal(nal)
        if hdr is None:
            continue
        h0, h1 = hdr
        if fmt == "hevc":
            if (h0 & 1) == 0 and h1 == 0x01:
                tipos.add((h0 >> 1) & 0x3F)
        elif not ((h0 & 1) == 0 and h1 == 0x01
                  and ((h0 >> 1) & 0x3F) in (32, 33, 34)):
            tipos.add(h0 & 0x1F)
    if fmt == "hevc":
        return 33 in tipos and 34 in tipos
    return 7 in tipos and 8 in tipos


def _detectar_codec_annexb(data: bytes) -> str | None:
    """Vota h264/h265 por cabeceras NAL de los primeros bytes del flujo."""
    votos = {"h264": 0, "h265": 0}
    for _pos, _clen, nal in _iter_start_codes((data or b"")[:65536]):
        c = _codec_desde_nal(nal)
        if c in votos:
            votos[c] += 1
        if votos["h264"] + votos["h265"] >= 24:
            break
    if votos["h264"] == votos["h265"] == 0:
        return None
    return "h265" if votos["h265"] > votos["h264"] else "h264"


def _terminar_proceso(proc) -> None:
    """Mata el grupo del proceso hijo y lo recoge (sin huérfanos)."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=2.0)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass


def _run_ffmpeg_acotado(cmd, data: bytes, timeout_s: float,
                        max_output_bytes: int):
    """Ejecuta ffmpeg con tope de tiempo total, salida y stderr acotados.

    Devuelve ``(stdout, stderr, rc, marca)``. Al vencer el plazo o exceder la
    salida mata el grupo de procesos y lo recoge; ``marca`` indica el motivo.
    """
    restante = float(timeout_s)
    if not math.isfinite(restante) or restante <= 0:
        return b"", b"timeout_ffmpeg_decode", -9, "timeout_ffmpeg_decode"
    max_output_bytes = max(1, int(max_output_bytes or _DEFAULT_MAX_OUTPUT))
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
    except FileNotFoundError:
        return b"", b"ffmpeg_no_disponible", -2, "ffmpeg_no_disponible"
    except Exception as exc:  # noqa: BLE001
        marca = f"ffmpeg_spawn_error:{type(exc).__name__}"
        return b"", marca.encode(), -2, marca

    out_buf = bytearray()
    err_buf = bytearray()
    estado = {"overflow": False, "stderr_truncado": False}

    def _escribir():
        try:
            if proc.stdin is None:
                return
            vista = memoryview(data or b"")
            for k in range(0, len(vista), 65536):
                proc.stdin.write(bytes(vista[k:k + 65536]))
            proc.stdin.close()
        except Exception:  # noqa: BLE001 — el hijo pudo salir antes
            pass

    def _leer(stream, buf, limite, es_salida: bool):
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if len(buf) + len(chunk) <= limite:
                    buf.extend(chunk)
                else:
                    if es_salida:
                        resto = max(0, limite - len(buf))
                        if resto:
                            buf.extend(chunk[:resto])
                        estado["overflow"] = True
                        break
                    estado["stderr_truncado"] = True
                    # Se sigue drenando para no bloquear al hijo.
        except Exception:  # noqa: BLE001
            pass

    hilos = [
        threading.Thread(target=_escribir, daemon=True),
        threading.Thread(target=_leer,
                         args=(proc.stdout, out_buf, max_output_bytes, True),
                         daemon=True),
        threading.Thread(target=_leer,
                         args=(proc.stderr, err_buf, _MAX_STDERR_DECODE,
                               False), daemon=True),
    ]
    for h in hilos:
        h.start()

    limite_tiempo = time.monotonic() + restante
    timed_out = False
    while True:
        if proc.poll() is not None:
            break
        if estado["overflow"]:
            _terminar_proceso(proc)
            break
        if time.monotonic() >= limite_tiempo:
            timed_out = True
            _terminar_proceso(proc)
            break
        time.sleep(0.01)
    for h in hilos:
        h.join(timeout=1.0)
    if proc.poll() is None:
        _terminar_proceso(proc)
    rc = proc.returncode if proc.returncode is not None else -9
    salida = bytes(out_buf)
    error = bytes(err_buf)
    if timed_out:
        return salida, error + b"\ntimeout_ffmpeg_decode", -9, \
            "timeout_ffmpeg_decode"
    if estado["overflow"]:
        return salida, error + b"\nsalida_ffmpeg_excedida", -14, \
            "salida_ffmpeg_excedida"
    if estado["stderr_truncado"]:
        error += b"\nstderr_ffmpeg_excedido"
    return salida, error, rc, None


def _probar_decode(ffmpeg_bin: str, data: bytes, fmt: str, *,
                   timeout_s: float, extra_in=(), vsync: str = "vsync",
                   showinfo: bool = False, normalizar: bool = False,
                   deadline: float | None = None,
                   max_output_bytes: int = _DEFAULT_MAX_OUTPUT,
                   vf_prefix: str = ""):
    """Ejecuta una variante de decode; devuelve (jpegs, pts, rc, stderr).

    - ``normalizar`` añade ``setpts=N/FRAME_RATE/TB`` DESPUÉS de ``showinfo``
      (showinfo lee siempre los PTS de presentación originales).
    - ``deadline`` es un límite monotónico TOTAL compartido entre intentos.
    """
    if deadline is None:
        restante = float(timeout_s)
    else:
        restante = min(float(timeout_s), float(deadline) - time.monotonic())
    if restante <= 0:
        return [], [], -9, b"timeout_ffmpeg_decode"
    cmd = [ffmpeg_bin, "-hide_banner",
           "-loglevel", "info" if showinfo else "error", "-nostdin",
           "-f", fmt, *extra_in, "-i", "pipe:0"]
    if vsync == "vsync":
        cmd += ["-vsync", "0"]
    elif vsync == "fps_mode":
        cmd += ["-fps_mode", "passthrough"]
    if showinfo:
        filtro = "showinfo"
        # V4.12: muestreo previo (p. ej. `fps=2`) para no codificar a JPEG ni
        # volcar por la tubería todos los fotogramas del GOP. showinfo va
        # DESPUÉS del muestreo para leer los PTS de los frames conservados.
        if vf_prefix:
            filtro = f"{vf_prefix},{filtro}"
        if normalizar:
            filtro = f"{filtro},setpts=N/FRAME_RATE/TB"
        cmd += ["-vf", filtro]
    cmd += ["-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "pipe:1"]
    salida, stderr, rc, marca = _run_ffmpeg_acotado(
        cmd, data, restante, max_output_bytes)
    if marca and marca.encode() not in (stderr or b""):
        stderr = (stderr or b"") + b"\n" + marca.encode()
    return (_jpeg_frames(salida), _pts_de_showinfo(stderr), rc, stderr)


def _asignar_tiempos_detalle(jpegs, pts, tss, t0: float, t1: float, *,
                             fps: float | None = None) -> dict:
    """Mapea PTS de presentación a la línea temporal de captura/ingesta.

    - Exige correspondencia exacta de cantidad y orden no decreciente.
    - Con PTS repetidos usa la normalización validada ``i / fps`` (equivalente
      a ``setpts=N/FRAME_RATE/TB``) solo si el FPS es válido.
    - No inventa tiempos si faltan PTS/FPS o captura; devuelve motivo.
    - Expone incertidumbre: en Annex-B sin PTS fuente el reloj es de ingesta y
      se mide el intervalo/normalización.
    """
    n = len(jpegs or [])
    if n == 0:
        return {"tiempos": [], "pts_presentacion": [], "fps": fps,
                "incertidumbre_s": 0.0, "reloj": "ingesta",
                "pts_sinteticos": True, "repetidos": False,
                "normalizado": False, "desfase_ingesta_max_s": 0.0}
    if len(pts or []) != n:
        raise ValueError("correspondencia_pts_cantidad")
    captura = []
    for t in (tss or []):
        try:
            v = float(t)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            captura.append(v)
    if not captura:
        raise ValueError("sin_timestamps_captura")
    captura.sort()
    pts_f = []
    for p in pts:
        try:
            v = float(p)
        except (TypeError, ValueError):
            raise ValueError("pts_invalido") from None
        if not math.isfinite(v):
            raise ValueError("pts_no_finito")
        pts_f.append(v)
    tol = 1e-6
    monotono = all(pts_f[i] >= pts_f[i - 1] - tol
                   for i in range(1, n))
    repetidos = any(pts_f[i] <= pts_f[i - 1] + tol for i in range(1, n))
    anomalo = (not monotono) or repetidos
    fps_val = None
    if fps is not None:
        try:
            fps_val = float(fps)
        except (TypeError, ValueError):
            fps_val = None
        if fps_val is not None and (
                not math.isfinite(fps_val) or fps_val <= 0 or fps_val > 1000):
            fps_val = None
    normalizado = False
    if n == 1:
        intervalo = (1.0 / fps_val) if fps_val else 0.0
        return {"tiempos": [captura[0]], "pts_presentacion": [pts_f[0]],
                "fps": fps_val, "incertidumbre_s": round(intervalo, 6),
                "reloj": "ingesta", "pts_sinteticos": True,
                "repetidos": False, "normalizado": False,
                "desfase_ingesta_max_s": 0.0}
    pmin, pmax = min(pts_f), max(pts_f)
    if anomalo or pmax <= pmin + tol:
        if fps_val is None:
            if not monotono:
                raise ValueError("pts_no_monotono")
            raise ValueError("fps_desconocido")
        presentacion = [i / fps_val for i in range(n)]
        normalizado = True
    else:
        presentacion = list(pts_f)
    p0, p1 = presentacion[0], presentacion[-1]
    if p1 <= p0:
        if fps_val is None:
            raise ValueError("fps_desconocido")
        presentacion = [i / fps_val for i in range(n)]
        p0, p1 = presentacion[0], presentacion[-1]
        normalizado = True
    c0, c1 = captura[0], captura[-1]
    if c1 <= c0:
        tiempos = [c0] * n
        intervalo = (1.0 / fps_val) if fps_val else (
            (p1 - p0) / max(1, n - 1))
        return {"tiempos": tiempos, "pts_presentacion": presentacion,
                "fps": fps_val,
                "incertidumbre_s": round(max( intervalo, 0.0), 6),
                "reloj": "ingesta", "pts_sinteticos": True,
                "repetidos": bool(repetidos), "normalizado": normalizado,
                "desfase_ingesta_max_s": 0.0}
    escala = (c1 - c0) / (p1 - p0)
    tiempos = [c0 + (p - p0) * escala for p in presentacion]
    for i in range(1, n):
        if tiempos[i] < tiempos[i - 1] - 1e-9:
            raise ValueError("tiempos_no_monotono")
    intervalo = (1.0 / fps_val) if fps_val else (
        (p1 - p0) / max(1, n - 1))
    if len(captura) == n:
        # Un instante de captura por fotograma: se compara de verdad.
        desfase = max(abs(captura[i] - tiempos[i]) for i in range(n))
    else:
        # V4.12: con MUESTREO (p. ej. fps=2) hay menos fotogramas que paquetes
        # de captura. Comparar captura[i] con tiempos[i] uno a uno mezclaba
        # escalas (paquetes a 25 fps contra frames a 2 fps) y la "incertidumbre"
        # crecía hasta el tamaño de la ventana -> el worker rechazaba por
        # `reloj_incierto`. La incertidumbre real es el paso de muestreo.
        desfase = ((c1 - c0) / max(1, n - 1)) if n > 1 else 0.0
    incertidumbre = max(float(intervalo), float(desfase))
    return {"tiempos": tiempos, "pts_presentacion": presentacion,
            "fps": fps_val, "incertidumbre_s": round(incertidumbre, 6),
            "reloj": "ingesta", "pts_sinteticos": True,
            "repetidos": bool(repetidos), "normalizado": normalizado,
            "desfase_ingesta_max_s": round(desfase, 6)}


def _asignar_tiempos(jpegs, pts, tss, t0: float, t1: float, *,
                     fps: float | None = None) -> list[float]:
    """Timestamps de presentación para cada JPEG decodificado."""
    info = _asignar_tiempos_detalle(jpegs, pts, tss, t0, t1, fps=fps)
    return info["tiempos"]


def _decodificar_con_fallbacks(ffmpeg_bin: str, data: bytes, fmt: str, *,
                               timeout_s: float,
                               expected_frames: int | None = None,
                               tss=None, t0: float | None = None,
                               t1: float | None = None,
                               max_output_bytes: int = _DEFAULT_MAX_OUTPUT,
                               vf_prefix: str = ""):
    """Decodifica probando variantes acotadas por un plazo TOTAL.

    Descarta cualquier intento con rc!=0, error de decodificación en stderr,
    JPEG incompleto/corrupto, cantidad de fotogramas distinta de la esperada,
    PTS ausentes, desordenados o sin correspondencia temporal. Devuelve un
    dict con jpegs, pts, tiempos, fps, incertidumbre y detalle.
    """
    alterno = "hevc" if fmt == "h264" else "h264"
    base = [
        (fmt, (), "vsync"),
        (fmt, ("-err_detect", "ignore_err",
               "-fflags", "+genpts+discardcorrupt"), "vsync"),
        (fmt, ("-err_detect", "ignore_err"), "fps_mode"),
        (fmt, ("-err_detect", "ignore_err"), "none"),
        (alterno, ("-err_detect", "ignore_err"), "none"),
    ]
    intentos = [(f, extra, vsync, True) for f, extra, vsync in base]
    vistos = set()
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    detalle = ""
    motivos: list[str] = []
    hubo_rc0 = False
    idx = 0
    while idx < len(intentos):
        f, extra, vsync, normalizar = intentos[idx]
        idx += 1
        clave = (f, extra, vsync, normalizar)
        if clave in vistos:
            continue
        vistos.add(clave)
        restante = deadline - time.monotonic()
        if restante <= 0:
            motivos.append("timeout")
            break
        jpegs, pts, rc, stderr = _probar_decode(
            ffmpeg_bin, data, f, timeout_s=restante, extra_in=extra,
            vsync=vsync, showinfo=True, normalizar=normalizar,
            deadline=deadline, max_output_bytes=max_output_bytes,
            vf_prefix=vf_prefix)
        fps = _fps_de_showinfo(stderr)
        stderr_txt = (stderr.decode("utf-8", "replace")
                      if isinstance(stderr, (bytes, bytearray))
                      else str(stderr or ""))
        tiene_config_fps = ("config in time_base" in stderr_txt
                            and "frame_rate:" in stderr_txt)
        if normalizar and fps is None and (
                tiene_config_fps
                or "error reinitializing" in stderr_txt.lower()
                or "error while filtering" in stderr_txt.lower()):
            # FPS inválido/desconocido con showinfo activo: se prueba la
            # estrategia validada sin normalizar (PTS crecientes) o se
            # devuelve motivo; nunca se inventa hora.
            if "fps_desconocido" not in motivos:
                motivos.append("fps_desconocido")
            alt = (f, extra, vsync, False)
            if alt not in vistos:
                intentos.append(alt)
            continue
        motivo = None
        if rc != 0:
            if rc == -9:
                motivo = "timeout"
            elif rc == -14:
                motivo = "salida_excedida"
            else:
                motivo = f"rc_{rc}"
        elif _stderr_tiene_errores(stderr):
            motivo = "error_decodificacion"
        elif not jpegs:
            hubo_rc0 = rc == 0
            motivo = "sin_imagenes"
        elif expected_frames and len(jpegs) != expected_frames:
            motivo = f"frames_incompletos:{len(jpegs)}/{expected_frames}"
        elif not all(_jpeg_completo(j) for j in jpegs):
            motivo = "jpeg_invalido"
        elif len(pts) != len(jpegs):
            motivo = "correspondencia_pts_cantidad"
        else:
            info = None
            if tss is not None and t0 is not None and t1 is not None:
                try:
                    info = _asignar_tiempos_detalle(
                        jpegs, pts, tss, float(t0), float(t1), fps=fps)
                except ValueError as exc:
                    motivo = str(exc)
                    motivos.append(motivo)
                    raise RuntimeError(
                        f"ffmpeg_decode_failed:{motivo}")
            if motivo is None:
                return {
                    "jpegs": jpegs, "pts": pts, "fps": fps,
                    "tiempos": (info or {}).get("tiempos"),
                    "info": info or {}, "detalle": "",
                    "fmt": f,
                }
        motivos.append(motivo)
        if not detalle and stderr:
            if motivo in ("error_decodificacion", "sin_imagenes"):
                if _stderr_tiene_errores(stderr):
                    candidato = _sanitizar_stderr(stderr)
                else:
                    candidato = ""
            elif motivo and (motivo.startswith("rc_")
                             or motivo == "timeout"):
                candidato = (_sanitizar_stderr(stderr)
                             if _stderr_tiene_errores(stderr) else "")
            else:
                candidato = ""
            if candidato:
                detalle = candidato
    if hubo_rc0 and motivos and all(m == "sin_imagenes" for m in motivos):
        return {"jpegs": [], "pts": [], "fps": None, "tiempos": [],
                "info": {}, "detalle": "", "fmt": fmt}
    if motivos and all(m in ("timeout",) for m in motivos):
        raise RuntimeError("ffmpeg_decode_timeout")
    especificos = [m for m in motivos if (
        m in ("fps_desconocido", "pts_no_monotono", "pts_no_finito",
              "pts_invalido", "correspondencia_pts_cantidad",
              "tiempos_no_monotono", "sin_timestamps_captura",
              "jpeg_invalido", "salida_excedida")
        or (m or "").startswith("frames_incompletos"))]
    if especificos:
        razon = especificos[-1]
    elif "timeout" in motivos:
        razon = detalle or "timeout_ffmpeg_decode"
    else:
        razon = detalle or (motivos[-1] if motivos else "sin_detalle")
    raise RuntimeError(f"ffmpeg_decode_failed:{razon}")


def _paquetes_con_vcl(packets, fmt: str) -> list:
    """Paquetes que contienen al menos un NAL VCL (unidad de imagen)."""
    resultado = []
    es_hevc = fmt == "hevc"
    for p in packets or []:
        data = getattr(p, "data", b"") or b""
        tiene = False
        for _pos, _clen, nal in _iter_start_codes(data):
            hdr = _cabecera_nal(nal)
            if hdr is None:
                continue
            h0 = hdr[0]
            if es_hevc:
                if ((h0 >> 1) & 0x3F) < 32:
                    tiene = True
                    break
            elif (h0 & 0x1F) in (1, 2, 3, 4, 5):
                tiene = True
                break
        if tiene:
            resultado.append(p)
    return resultado


def decodificar_ventana_ffmpeg(pkg: dict, t0: float, t1: float, *,
                              ffmpeg_bin: str = "ffmpeg",
                              timeout_s: float = 10.0,
                              max_output_bytes: int = _DEFAULT_MAX_OUTPUT) -> list[dict]:
    """Decoder REAL de una ventana retrospectiva con ffmpeg (H.264/H.265).

    - Rechaza explícitamente ventanas sin keyframe inicial (no gasta ffmpeg).
    - Ensambla Annex-B con el extradata REAL (SPS/PPS/VPS) y detecta el códec
      del propio flujo (no confía ciegamente en la etiqueta del búfer).
    - Decodifica solo la ventana recuperada con plazo TOTAL, salida acotada y
      variantes (vsync, tolerancia a errores, formato); cualquier intento con
      error parcial, rc!=0, JPEG incompleto o correspondencia temporal inválida
      se descarta.
    - Usa ``showinfo,setpts=N/FRAME_RATE/TB`` cuando el FPS es válido; showinfo
      va antes de normalizar para conservar los PTS de presentación.
    - Mapea los tiempos de presentación a la línea temporal de captura/ingesta
      y expone la incertidumbre (Annex-B sin PTS fuente).
    - No se usa para el tap ni para decodificación permanente.
    """
    packets = pkg.get("packets") or []
    if not packets:
        return []
    if not bool(getattr(packets[0], "keyframe", True)):
        raise RuntimeError("ventana_sin_keyframe")
    codec = str(pkg.get("codec") or "h264").lower()
    fmt = "hevc" if codec in ("h265", "hevc") else "h264"
    data = b"".join(getattr(p, "data", b"") or b"" for p in packets)
    if not data:
        return []
    params = pkg.get("codec_params")
    extradata = (getattr(params, "extradata", b"") if params is not None
                 else b"") or b""
    if extradata and not _parametros_validos(extradata, fmt):
        # Extradata inválido (p. ej. ceros del bug FIX3): se descarta.
        extradata = b""
    detectado = _detectar_codec_annexb(data)
    if detectado is not None:
        fmt = "hevc" if detectado == "h265" else "h264"
        if extradata and not _parametros_validos(extradata, fmt):
            extradata = b""
    if extradata and extradata not in data[:8192]:
        data = extradata + data
    paquetes_vcl = _paquetes_con_vcl(packets, fmt)
    expected_frames = len(paquetes_vcl) if paquetes_vcl else None
    fuente_tss = paquetes_vcl if paquetes_vcl else packets
    tss = [float(getattr(p, "ts", 0.0) or 0.0) for p in fuente_tss]
    # V4.12: muestreo en el propio filtro de ffmpeg. Una ventana de 45 s a
    # 25 fps son ~1.125 fotogramas 1080p: codificarlos todos a JPEG superaba
    # el tope de salida y agotaba el plazo (`decode_timeout` en 547 de 603
    # peticiones de viavalentia). Con 2 fps salen ~90 y el mejor frame se
    # sigue eligiendo por nitidez/tamaño. `0` = comportamiento anterior.
    try:
        sample_fps = float(os.environ.get("RF_HQ_HISTORY_SAMPLE_FPS", "") or 0.0)
    except (TypeError, ValueError):
        sample_fps = 0.0
    vf_prefix = f"fps={sample_fps:g}" if sample_fps > 0.0 else ""
    if vf_prefix:
        # El recuento esperado ya no coincide con los fotogramas muestreados.
        expected_frames = None
    res = _decodificar_con_fallbacks(
        ffmpeg_bin, data, fmt, timeout_s=timeout_s,
        expected_frames=expected_frames, tss=tss, t0=t0, t1=t1,
        max_output_bytes=max_output_bytes, vf_prefix=vf_prefix)
    jpegs = res["jpegs"]
    if not jpegs:
        return []
    info = res.get("info") or {}
    tiempos = res.get("tiempos")
    if not tiempos:
        tiempos = _asignar_tiempos(
            jpegs, res.get("pts") or [], tss, t0, t1,
            fps=res.get("fps"))
    pts_pres = info.get("pts_presentacion") or []
    incertidumbre = float(info.get("incertidumbre_s", 0.0) or 0.0)
    reloj = info.get("reloj", "ingesta")
    pts_sint = bool(info.get("pts_sinteticos", True))
    normalizado = bool(info.get("normalizado", False))
    repetidos = bool(info.get("repetidos", False))
    # V4.10 (D08): procedencia REAL del fotograma: keyframe del snapshot que
    # abre la ventana + rango de paquetes reales usados + codec detectado.
    # El mapeo paquete↔fotograma no es 1:1 (B-frames/GOP), así que `packet_seq`
    # queda None por fotograma (nunca se inventa 0) y se conserva el rango.
    kf_raw = pkg.get("keyframe_seq")
    try:
        kf_seq = int(kf_raw) if kf_raw is not None else None
    except (TypeError, ValueError):
        kf_seq = None
    seqs = []
    for p in packets:
        s = getattr(p, "seq", None)
        if s is not None:
            try:
                seqs.append(int(s))
            except (TypeError, ValueError):
                pass
    packet_range = ([min(seqs), max(seqs)] if seqs else None)
    codec_out = "h265" if fmt == "hevc" else "h264"
    out = []
    for k, (jpg, ts) in enumerate(zip(jpegs, tiempos)):
        if not _jpeg_completo(jpg):
            raise RuntimeError("jpeg_no_decodificable")
        frame = jpg
        try:
            import cv2
            import numpy as np
            arr = cv2.imdecode(np.frombuffer(jpg, np.uint8),
                               cv2.IMREAD_COLOR)
            if arr is None:
                raise RuntimeError("jpeg_no_decodificable")
            frame = arr
        except RuntimeError:
            raise
        except Exception:  # noqa: BLE001 — sin OpenCV se conserva el JPEG
            pass
        item = {"ts": float(ts), "frame": frame,
                "incertidumbre_s": incertidumbre,
                "reloj": reloj, "pts_sinteticos": pts_sint,
                "pts_normalizados": normalizado,
                "pts_repetidos": repetidos,
                "keyframe_seq": kf_seq,
                "packet_seq": None,
                "packet_seq_range": packet_range,
                "codec": codec_out}
        if k < len(pts_pres):
            item["pts_presentacion"] = float(pts_pres[k])
        out.append(item)
    return out


def decodificar_ventana_jpeg(pkg: dict, t0: float, t1: float, *,
                             timeout_s: float = 20.0) -> list[dict]:
    """RF V4.10 — Decodifica una ventana de JPEG nativos (fuente MJPEG).

    Cada entrada de ``pkg["jpeg_frames"]`` ya es un JPEG nativo recibido del
    bridge; se decodifica a ndarray (sin recodificar el original) y se conserva
    ``jpeg_original`` + su hash para la procedencia. La procedencia temporal
    usa la secuencia real de la fuente como ``keyframe_seq`` (no se inventa).
    """
    entries = pkg.get("jpeg_frames") or []
    if not entries:
        return []
    out: list[dict] = []
    try:
        import cv2
        import numpy as np
    except Exception:  # noqa: BLE001
        cv2 = None
        np = None
    for e in entries:
        jpeg = e.get("jpeg") if isinstance(e, dict) else getattr(e, "jpeg", None)
        if not jpeg:
            continue
        ts = float(e.get("capture_ts") if isinstance(e, dict)
                   else getattr(e, "capture_ts", 0.0) or 0.0)
        seq = e.get("sequence") if isinstance(e, dict) else getattr(
            e, "sequence", None)
        unc = e.get("clock_uncertainty_s") if isinstance(e, dict) else getattr(
            e, "clock_uncertainty_s", None)
        src_kind = (e.get("source_kind") if isinstance(e, dict) else None) \
            or getattr(e, "jpeg_source_kind", None) or "native_source_jpeg"
        frame = None
        if cv2 is not None and np is not None:
            try:
                arr = cv2.imdecode(np.frombuffer(jpeg, np.uint8),
                                   cv2.IMREAD_COLOR)
                if arr is not None:
                    frame = arr
            except Exception:  # noqa: BLE001
                frame = None
        if frame is None:
            # JPEG no decodificable -> se descarta (no se inventa frame).
            continue
        item = {
            "ts": float(ts),
            "frame": frame,
            "jpeg_original": bytes(jpeg),
            # V4.10 (AC02): no inventar 0.5 s como certeza; propagar la
            # incertidumbre REAL medida (None si desconocida).
            "incertidumbre_s": (float(unc) if unc is not None else None),
            "reloj": "fuente_mjpeg",
            "pts_presentacion": None,
            "keyframe_seq": (int(seq) if seq is not None else None),
            "packet_seq": None,
            "packet_seq_range": ([int(seq), int(seq)] if seq is not None
                                 else None),
            "codec": "mjpeg",
            "source_kind": str(src_kind),
            "source_epoch": (int(e.get("source_epoch"))
                             if isinstance(e, dict)
                             and e.get("source_epoch") is not None else None),
        }
        out.append(item)
    return out
