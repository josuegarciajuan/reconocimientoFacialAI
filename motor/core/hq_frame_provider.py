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
                          codec_params=None, pre_s=4.0, post_s=3.0,
                          window_s=7.0, budget_bytes=None) -> dict:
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
        if codec_params is not None and ring.codec_params is None:
            if isinstance(codec_params, dict):
                codec_params = CodecParams(**codec_params)
            ring.configurar_codec(codec_params)
        try:
            return ring.append(packet)
        except Exception as exc:  # noqa: BLE001 — nunca rompe la captura
            self.fallos += 1
            return {"ok": False, "motivo": f"error_append:{type(exc).__name__}"}

    # -- recuperación ----------------------------------------------------
    def _decoder_para(self, camera_id: str):
        fn = self.decoders.get(str(camera_id))
        return fn or self.decoder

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
            paquete = ring.recover(inicio, fin)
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
        }

    def close(self) -> None:
        for ring in self.buffers.values():
            try:
                ring.clear()
            except Exception:  # noqa: BLE001
                pass
        self.buffers.clear()
