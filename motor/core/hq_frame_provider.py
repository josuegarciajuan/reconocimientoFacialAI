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

import os
import re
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
    ) -> None:
        self.buffers: dict = dict(buffers or {})
        self.strategy = strategy
        self.decoder = decoder
        self.decoders = dict(decoders or {})
        self.on_frames = on_frames
        self.broker = broker
        self.encoder = encoder
        self.local_id = int(local_id)
        self.presupuesto = presupuesto
        self.owner_id = str(owner_id)
        self.max_frames = max(1, int(max_frames or 8))
        self.camera_event_priority = int(camera_event_priority)
        self.reloj = reloj or time.time
        self.liberar_frames = bool(liberar_frames)
        self.camaras_activas = (set(str(c) for c in camaras_activas)
                                if camaras_activas is not None else set())
        self.solicitudes = 0
        self.recuperadas = 0
        self.fallos = 0
        self.frames_entregados = 0
        self.frames_anteriores = 0
        self.ultimos_motivos: dict = {}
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

    # -- activación ------------------------------------------------------
    def activar_camaras(self, camaras) -> None:
        self.camaras_activas = {str(c) for c in (camaras or [])}

    def activa(self, camera_id: str) -> bool:
        return str(camera_id) in self.camaras_activas

    def perfil_camara(self, camera_id: str) -> str:
        if self.strategy is not None:
            try:
                return self.strategy.perfil(str(camera_id))
            except Exception:  # noqa: BLE001
                pass
        return "DUAL_COMPRESSED" if not self.camaras_activas else "MAIN_WARM"

    # -- ingesta de paquetes comprimidos ---------------------------------
    def registrar_paquete(self, camera_id: str, packet, *, codec="h264",
                          codec_params=None, pre_s=None, post_s=None,
                          window_s=None, budget_bytes=None) -> dict:
        from motor.core.compressed_ring_buffer import (CodecParams,
                                                       CompressedRingBuffer)
        cid = str(camera_id)
        if not self.activa(cid):
            return {"ok": False, "motivo": "camara_no_activa"}
        ring = self.buffers.get(cid)
        if ring is None:
            ring = CompressedRingBuffer(
                pre_s=pre_s, post_s=post_s, window_s=window_s,
                budget_bytes=budget_bytes, codec=codec,
                presupuesto=self.presupuesto,
                owner_id=f"{self.owner_id}:{cid}")
            self.buffers[cid] = ring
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
                self.solicitar(cid, event_start, event_end, **kw)
                self.procesadas += 1
            except Exception:  # noqa: BLE001 — nunca tumba el worker
                self.fallos += 1
            finally:
                with self._lock:
                    self.pendientes = max(0, int(self.pendientes) - 1)

    def solicitar_async(self, camera_id: str, event_start: float,
                        event_end: float | None = None, **kw) -> dict:
        """Encola la recuperación fuera de la ruta caliente de captura.

        - Respeta el governor F2: si el estado no permite la prioridad de la
          recuperación (``prioridad_governor``, por defecto 2 = evidencia
          mínima) no se encola y se registra `pausas_governor`.
        - Cola acotada (`max_pendientes`): si está llena se descarta con
          motivo `cola_llena` (no crece ni bloquea la captura).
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
            self._asegurar_worker()
            if self._cola is None:
                return {"encolado": False, "motivo": "cola_no_disponible"}
            with self._lock:
                pendientes = int(self.pendientes)
            if pendientes >= self.max_pendientes:
                self.descartes_cola += 1
                self.ultimo_descarte = "cola_llena"
                return {"encolado": False, "motivo": "cola_llena"}
            try:
                self._cola.put_nowait((cid, float(event_start), event_end, kw))
            except Exception:  # noqa: BLE001 — queue.Full
                self.descartes_cola += 1
                self.ultimo_descarte = "cola_llena"
                return {"encolado": False, "motivo": "cola_llena"}
            with self._lock:
                self.pendientes += 1
            return {"encolado": True, "motivo": ""}
        except Exception as exc:  # noqa: BLE001 — degradación segura
            return {"encolado": False, "motivo": f"error:{type(exc).__name__}"}

    def solicitar(self, camera_id: str, event_start: float,
                  event_end: float | None = None, *,
                  motion_ts: float | None = None,
                  trigger_ts: float | None = None,
                  deadline_s: float | None = None,
                  local_id: int | None = None) -> dict:
        """Recupera los fotogramas anteriores al disparo para un evento."""
        self.solicitudes += 1
        cid = str(camera_id)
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
            "delivered": 0, "degradado": True, "recursos_liberados": True,
            "timestamps": [], "frames_refs_liberadas": False,
            "correspondencia_temporal": {},
        }
        try:
            if not self.activa(cid):
                resultado["motivo"] = "camara_no_activa"
                self.ultimos_motivos[cid] = resultado["motivo"]
                self.fallos += 1
                return resultado
            ring = self.buffers.get(cid)
            if ring is None:
                resultado["motivo"] = "sin_buffer"
                self.ultimos_motivos[cid] = resultado["motivo"]
                self.fallos += 1
                return resultado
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
                resultado["motivo"] = "sin_keyframe_o_parametros"
                self.ultimos_motivos[cid] = resultado["motivo"]
                self.fallos += 1
                return resultado
            decoder = self._decoder_para(cid)
            if decoder is None:
                resultado["motivo"] = "decoder_no_disponible"
                self.ultimos_motivos[cid] = resultado["motivo"]
                self.fallos += 1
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
            if not frames:
                # F4B-FIX4: una ventana que no produce ninguna imagen no es una
                # recuperación; se declara como fallo diagnosticable (antes
                # contaba como `recuperada` con 0 frames).
                resultado["motivo"] = "sin_frames_decodificados"
                self.ultimos_motivos[cid] = resultado["motivo"]
                self.fallos += 1
                return resultado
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
                },
            })
            # Entrega al consumidor/selector F3 (prioridad V2=2 "original").
            entregados = 0
            if self.broker is not None and self.encoder is not None:
                try:
                    from motor.core.pipeline_contracts import FrameCandidate
                    for f in seleccion:
                        self._seq += 1
                        jpeg = self.encoder(f["frame"])
                        if not jpeg:
                            continue
                        cand = FrameCandidate(
                            candidate_id=f"retro-{cid}-{self._seq}",
                            event_id=f"retro-{cid}-{int(inicio * 1000)}",
                            local_id=int(local_id if local_id is not None
                                         else self.local_id),
                            camera_id=cid, frame_idx=self._seq,
                            frame_ts=float(f["ts"]), bucket_idx=0,
                            quality=0.5,
                            priority=int(self.camera_event_priority),
                            reasons=("retro", "hq"), source="hq")
                        res = self.broker.submit(cand)
                        if getattr(res, "value", res) in ("accepted",):
                            entregados += 1
                except Exception:  # noqa: BLE001 — fallo de entrega no rompe
                    entregados = 0
            if self.on_frames is not None:
                try:
                    self.on_frames(cid, seleccion, resultado)
                except Exception:  # noqa: BLE001
                    pass
            resultado["delivered"] = entregados
            self.frames_entregados += max(entregados, len(seleccion)
                                          if self.broker is None else 0)
            self.frames_anteriores += len(anteriores)
            self.recuperadas += 1
        except Exception as exc:  # noqa: BLE001 — degradación segura
            resultado["ok"] = False
            detalle = str(exc)
            if detalle:
                resultado["motivo"] = (
                    f"error:{type(exc).__name__}:{detalle[:160]}")
            else:
                resultado["motivo"] = f"error:{type(exc).__name__}"
            resultado["degradado"] = True
            self.fallos += 1
            self.ultimos_motivos[cid] = resultado["motivo"]
        finally:
            # Liberar referencias temporales de fotogramas YA entregados.
            if self.liberar_frames and resultado.get("frames"):
                for f in resultado["frames"]:
                    if isinstance(f, dict):
                        f["frame"] = None
                resultado["frames_refs_liberadas"] = True
            resultado["recursos_liberados"] = True
            resultado["wall_ms"] = round((time.perf_counter() - t_wall)
                                         * 1000.0, 3)
            resultado["cpu_ms"] = round((time.process_time() - t_cpu)
                                        * 1000.0, 3)
        return resultado

    def stats(self) -> dict:
        return {
            "activadas": sorted(self.camaras_activas),
            "buffers": len(self.buffers),
            "solicitudes": self.solicitudes,
            "recuperadas": self.recuperadas,
            "fallos": self.fallos,
            "frames_entregados": self.frames_entregados,
            "frames_anteriores": self.frames_anteriores,
            "pct_anteriores_global": (
                round(self.frames_anteriores
                      / max(1, self.frames_entregados), 4)
                if self.frames_entregados else 0.0),
            "ultimos_motivos": dict(self.ultimos_motivos),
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


def _iter_start_codes(data: bytes):
    """Devuelve (start, code_len, nal_bytes) de cada NAL Annex-B."""
    i = 0
    n = len(data)
    salidas = []
    while i + 3 < n:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                salidas.append((i, 3))
                i += 3
                continue
            if i + 3 < n and data[i + 2] == 0 and data[i + 3] == 1:
                salidas.append((i, 4))
                i += 4
                continue
        i += 1
    out = []
    for k, (pos, clen) in enumerate(salidas):
        fin = salidas[k + 1][0] if k + 1 < len(salidas) else len(data)
        out.append((pos, clen, data[pos:fin]))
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
        self._buf.extend(chunk)
        salida: list[dict] = []
        while True:
            data = bytes(self._buf)
            nals = _iter_start_codes(data)
            if len(nals) < 2:
                break
            # Conservar el último NAL incompleto en el búfer.
            pos, _clen, nal = nals[0]
            siguiente_pos = nals[1][0]
            del self._buf[:siguiente_pos]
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
            if not self._au_vcl:
                self._prefix.extend(nal)
                return
            self._au.extend(nal)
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
                 timeout_s: float | None = None) -> None:
        self.url = str(url)
        self.on_packet = on_packet
        self.ffmpeg_bin = str(ffmpeg_bin or "ffmpeg")
        self.recv_clock = recv_clock or time.time
        self.reconnect_s = max(0.1, float(reconnect_s))
        self.max_reconnect_s = max(self.reconnect_s, float(max_reconnect_s))
        self.name = name
        self.timeout_s = timeout_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self.stats = {"reinicios": 0, "paquetes": 0, "keyframes": 0,
                      "errores": 0, "ultimo_error": ""}
        self._base_pts: float | None = None
        self._base_wall: float | None = None
        self._last_ts = 0.0
        self._params: dict[str, bytes] = {}

    def _cmd(self) -> list[str]:
        cmd = [self.ffmpeg_bin, "-hide_banner", "-loglevel", "error",
               "-nostdin"]
        if self.url.lower().startswith("rtsp://"):
            cmd += ["-rtsp_transport", "tcp"]
        # Salida Annex-B cruda: los NVR/RTSP sin PTS fallan al muxear
        # mpegts ("first pts value must be set"); el parser Annex-B pone
        # timestamp por llegada y detecta códec/keyframe/params.
        cmd += ["-i", self.url, "-an", "-c", "copy", "-f", "h264",
                "pipe:1"]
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
        ahora = float(self.recv_clock())
        if pts is None:
            ts = self._last_ts + 0.04 if self._last_ts else ahora
        else:
            if self._base_pts is None:
                self._base_pts = pts
                self._base_wall = ahora
            ts = (self._base_wall or ahora) + (pts - self._base_pts)
        if ts <= self._last_ts:
            ts = self._last_ts + 0.001
        self._last_ts = ts
        return ts

    def _procesar(self, parser: AnnexBParser, salida: list[dict]) -> None:
        from motor.core.compressed_ring_buffer import (CodecParams,
                                                       CompressedPacket)
        base = float(self.recv_clock())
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
            ts = max(self._last_ts + 0.001 if self._last_ts else base,
                     base + i * 0.04)
            self._last_ts = ts
            kf = bool(item.get("keyframe"))
            pkt = CompressedPacket(seq=0, ts=ts, data=payload,
                                   keyframe=kf, codec=codec)
            extradata = self._params.get(codec) or b""
            params = (CodecParams(codec, 0, 0, extradata)
                      if extradata else None)
            self.stats["paquetes"] += 1
            if kf:
                self.stats["keyframes"] += 1
            try:
                self.on_packet(pkt, codec, params)
            except Exception:  # noqa: BLE001
                self.stats["errores"] += 1

    def _loop(self) -> None:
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
                    chunk = proc.stdout.read(4096)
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


def _jpeg_frames(data: bytes) -> list[bytes]:
    out = []
    i = 0
    while True:
        s = data.find(b"\xff\xd8", i)
        if s < 0:
            break
        e = data.find(b"\xff\xd9", s + 2)
        if e < 0:
            break
        out.append(data[s:e + 2])
        i = e + 2
    return out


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
        r"(?i)error|invalid|cannot|unable|fail|no frame|corrupt|unsupported",
        ln)]
    elegido = " | ".join(errores[-3:]) if errores else (
        " | ".join(lineas[-2:]) if lineas else "")
    return " ".join(elegido.split())[-max_len:]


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


def _parametros_validos(extradata: bytes, fmt: str) -> bool:
    """¿El extradata contiene SPS+PPS (H.264) o SPS+PPS (H.265) Annex-B?"""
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


def _probar_decode(ffmpeg_bin: str, data: bytes, fmt: str, *,
                   timeout_s: float, extra_in=(), vsync: str = "vsync",
                   showinfo: bool = False):
    """Ejecuta una variante de decode; devuelve (jpegs, pts, rc, stderr)."""
    cmd = [ffmpeg_bin, "-hide_banner",
           "-loglevel", "info" if showinfo else "error", "-nostdin",
           "-f", fmt, *extra_in, "-i", "pipe:0"]
    if vsync == "vsync":
        cmd += ["-vsync", "0"]
    elif vsync == "fps_mode":
        cmd += ["-fps_mode", "passthrough"]
    if showinfo:
        cmd += ["-vf", "showinfo"]
    cmd += ["-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "pipe:1"]
    try:
        proc = subprocess.run(cmd, input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return [], [], -9, b"timeout_ffmpeg_decode"
    return (_jpeg_frames(proc.stdout or b""),
            _pts_de_showinfo(proc.stderr or b""),
            proc.returncode, proc.stderr or b"")


def _decodificar_con_fallbacks(ffmpeg_bin: str, data: bytes, fmt: str, *,
                               timeout_s: float):
    """Decodifica probando variantes (vsync, tolerancia a errores, formato).

    Devuelve ``(jpegs, pts, stderr_detalle)``. Si ffmpeg falla en todas las
    variantes sin producir nada, lanza ``RuntimeError`` con el stderr real
    saneado (sin URLs) para diagnóstico en producción.
    """
    alterno = "hevc" if fmt == "h264" else "h264"
    intentos = [
        (fmt, (), "vsync", True),
        (fmt, ("-err_detect", "ignore_err",
               "-fflags", "+genpts+discardcorrupt"), "vsync", False),
        (fmt, ("-err_detect", "ignore_err"), "fps_mode", False),
        (fmt, ("-err_detect", "ignore_err"), "none", False),
        (alterno, ("-err_detect", "ignore_err"), "none", False),
    ]
    detalle = ""
    hubo_rc0 = False
    for f, extra, vsync, show in intentos:
        jpegs, pts, rc, stderr = _probar_decode(
            ffmpeg_bin, data, f, timeout_s=timeout_s, extra_in=extra,
            vsync=vsync, showinfo=show)
        if jpegs:
            return jpegs, pts, ""
        if rc == 0:
            hubo_rc0 = True
            continue
        if not detalle:
            err = (stderr.decode("utf-8", "replace")
                   if isinstance(stderr, (bytes, bytearray)) else str(stderr))
            if ("Unrecognized option" not in err
                    and "Option not found" not in err):
                detalle = _sanitizar_stderr(stderr)
    if hubo_rc0:
        return [], [], ""
    raise RuntimeError(f"ffmpeg_decode_failed:{detalle or 'sin_detalle'}")


def _asignar_tiempos(jpegs, pts, tss, t0: float, t1: float) -> list[float]:
    """Timestamps de presentación para cada JPEG decodificado."""
    a = float(tss[0]) if tss else float(t0)
    b = float(tss[-1]) if tss else float(t1)
    if b < a:
        b = a
    if pts and len(pts) == len(jpegs):
        pmin, pmax = min(pts), max(pts)
        if len(jpegs) == 1:
            return [a]
        if pmax > pmin and b > a:
            escala = (b - a) / (pmax - pmin)
            return [a + (p - pmin) * escala for p in pts]
    if len(jpegs) == len(tss):
        return list(tss)
    if len(jpegs) <= 1:
        return [a]
    paso = (b - a) / (len(jpegs) - 1)
    return [a + i * paso for i in range(len(jpegs))]


def decodificar_ventana_ffmpeg(pkg: dict, t0: float, t1: float, *,
                              ffmpeg_bin: str = "ffmpeg",
                              timeout_s: float = 10.0) -> list[dict]:
    """Decoder REAL de una ventana retrospectiva con ffmpeg (H.264/H.265).

    - Rechaza explícitamente ventanas sin keyframe inicial (no gasta ffmpeg).
    - Ensambla Annex-B con el extradata REAL (SPS/PPS/VPS) y detecta el códec
      del propio flujo (no confía ciegamente en la etiqueta del búfer).
    - Decodifica solo la ventana recuperada, con variantes (vsync, tolerancia a
      errores, formato) y diagnóstico de stderr saneado si falla.
    - Ordena los timestamps por presentación (``showinfo``) para B-frames.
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
    jpegs, pts, _detalle = _decodificar_con_fallbacks(
        ffmpeg_bin, data, fmt, timeout_s=timeout_s)
    if not jpegs:
        return []
    tss = [float(getattr(p, "ts", 0.0) or 0.0) for p in packets]
    tiempos = _asignar_tiempos(jpegs, pts, tss, t0, t1)
    out = []
    for jpg, ts in zip(jpegs, tiempos):
        frame = jpg
        try:
            import cv2
            import numpy as np
            arr = cv2.imdecode(np.frombuffer(jpg, np.uint8),
                               cv2.IMREAD_COLOR)
            if arr is not None:
                frame = arr
        except Exception:  # noqa: BLE001
            pass
        out.append({"ts": float(ts), "frame": frame})
    return out
