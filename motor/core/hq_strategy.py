#!/usr/bin/env python3
"""Estrategia de captura HQ/retrospectiva por cámara (V3/F4A).

Cada cámara recibe un perfil propio; **no** se activa un perfil global para
todas sin comprobar consumo y capacidades:

| Perfil | Idea | Coste |
|---|---|---|
| ``SUB_ONLY`` | Solo substream (recurso de emergencia) | mínimo |
| ``NVR_REPLAY`` | Recuperación desde grabación/NVR | bajo/medio |
| ``MAIN_WARM`` | Sesión main caliente bajo demanda (comportamiento actual) | medio |
| ``DUAL_COMPRESSED`` | Substream + búfer circular comprimido del main (4-8 Mbps) | alto |
| ``MAIN_NATIVE`` | Main nativo directo (máxima calidad) | máximo |

Defaults seguros: ``RF_F4_HQ_STRATEGY=0`` (off) y, si se activa sin configuración
por cámara, ``MAIN_WARM`` (nunca ``DUAL_COMPRESSED`` globalmente). Se degrada a
``SUB_ONLY`` como recurso de emergencia (gobernador CRÍTICO, memoria o red no
disponibles, cámara sin stream principal).

Configuración (``os.environ`` > ``.env`` > default):

- ``RF_F4_HQ_STRATEGY``: 0/1 activa la estrategia;
- ``RF_F4_DEFAULT_PROFILE``: perfil por defecto (default ``MAIN_WARM``);
- ``RF_F4_CAMERA_PROFILES``: JSON ``{"14": "MAIN_WARM", "35": "DUAL_COMPRESSED"}``
  (``DUAL_COMPRESSED``/``MAIN_NATIVE``/``NVR_REPLAY`` solo por cámara explícita);
- ``RF_F4_BITRATE_MBPS`` (default 4.0), ``RF_F4_WINDOW_S`` (default 7.0);
- ``RF_RESOURCE_BUFFER_MB``/ventana del búfer comprimido como presupuesto.

Estimación: 4 Mbps × 7 s ÷ 8 ≈ 3.5 MB/cámara; 42 cámaras ≈ 147 MB (sin índices
ni memoria de decodificación; la red disponible se mide aparte).
"""
from __future__ import annotations

import dataclasses
import json
import os

PERFILES = ("SUB_ONLY", "NVR_REPLAY", "MAIN_WARM", "DUAL_COMPRESSED",
            "MAIN_NATIVE")
PERFIL_EMERGENCIA = "SUB_ONLY"
PERFIL_DEFECTO_SEGURO = "MAIN_WARM"
#: Perfiles que exigen configuración explícita por cámara.
PERFILES_EXPLICITOS = ("DUAL_COMPRESSED", "MAIN_NATIVE", "NVR_REPLAY")
COSTES = {
    "SUB_ONLY": {"red_mbps": 0.0, "buffer": False, "main": False},
    "NVR_REPLAY": {"red_mbps": 0.0, "buffer": False, "main": False},
    "MAIN_WARM": {"red_mbps": 4.0, "buffer": False, "main": True},
    "DUAL_COMPRESSED": {"red_mbps": 8.0, "buffer": True, "main": True},
    "MAIN_NATIVE": {"red_mbps": 8.0, "buffer": False, "main": True},
}

MB = 1024 * 1024
DEFAULT_BITRATE_MBPS = 4.0
DEFAULT_WINDOW_S = 7.0


def _env_get(nombre: str):
    raw = os.environ.get(nombre)
    if raw is not None:
        return raw
    try:
        from motor.core.env import load_env
        return load_env(None).get(nombre)
    except Exception:  # noqa: BLE001
        return None


def _env_bool(nombre: str, defecto: bool = False) -> bool:
    raw = _env_get(nombre)
    if raw is None:
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _env_float(nombre: str, defecto: float) -> float:
    raw = _env_get(nombre)
    try:
        return float(raw) if raw is not None and str(raw).strip() != "" else defecto
    except (TypeError, ValueError):
        return defecto


def strategy_enabled() -> bool:
    """Flag `RF_F4_HQ_STRATEGY` (off por defecto)."""
    return _env_bool("RF_F4_HQ_STRATEGY", False)


def normalizar_perfil(perfil) -> str | None:
    if perfil is None:
        return None
    p = str(perfil).strip().upper()
    return p if p in PERFILES else None


def estimar_bytes_camara(bitrate_mbps: float = DEFAULT_BITRATE_MBPS,
                         window_s: float = DEFAULT_WINDOW_S) -> int:
    """Bytes estimados de búfer comprimido por cámara (sin índices)."""
    return int(max(0.0, float(bitrate_mbps)) * 1_000_000 / 8.0
               * max(0.0, float(window_s)))


def estimar_total(camaras: int, *, perfil: str = "DUAL_COMPRESSED",
                  bitrate_mbps: float = DEFAULT_BITRATE_MBPS,
                  window_s: float = DEFAULT_WINDOW_S) -> dict:
    por_cam = estimar_bytes_camara(bitrate_mbps, window_s)
    almacena = bool(COSTES.get(perfil, {}).get("buffer"))
    total = por_cam * max(0, int(camaras)) if almacena else 0
    return {"camaras": int(camaras), "perfil": perfil,
            "bytes_por_camara": por_cam,
            "mb_por_camara": round(por_cam / 1_000_000.0, 3),
            "total_bytes": total,
            "total_mb": round(total / 1_000_000.0, 2),
            "almacena_buffer": almacena}


@dataclasses.dataclass
class DecisionPerfil:
    camera_id: str
    perfil: str
    solicitado: str | None = None
    explicito: bool = False
    motivo: str = ""
    degradado: bool = False

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


class HQStrategy:
    """Perfil HQ/retrospectivo por cámara con defaults seguros y presupuesto."""

    def __init__(
        self,
        *,
        perfiles_camara: dict | None = None,
        perfiles_explicitos: set | None = None,
        default_profile: str | None = None,
        budget_bytes: int | None = None,
        bitrate_mbps: float | None = None,
        window_s: float | None = None,
        pre_s: float | None = None,
        post_s: float | None = None,
    ) -> None:
        self.perfiles_camara = dict(perfiles_camara or {})
        explic = perfiles_explicitos if perfiles_explicitos is not None else set()
        self.perfiles_explicitos = {str(c) for c in explic}
        default = normalizar_perfil(default_profile) or PERFIL_DEFECTO_SEGURO
        if default not in PERFILES:
            default = PERFIL_DEFECTO_SEGURO
        self.default_profile = default
        self.bitrate_mbps = (DEFAULT_BITRATE_MBPS if bitrate_mbps is None
                             else float(bitrate_mbps))
        self.window_s = (DEFAULT_WINDOW_S if window_s is None
                         else float(window_s))
        self.pre_s = pre_s
        self.post_s = post_s
        if budget_bytes is None:
            try:
                from motor.core.compressed_ring_buffer import \
                    ventana_por_defecto
                budget_bytes = int(ventana_por_defecto()["budget_bytes"])
            except Exception:  # noqa: BLE001
                budget_bytes = 512 * MB
        self.budget_bytes = max(0, int(budget_bytes))
        self.bloqueados_globales = 0

    @classmethod
    def desde_entorno(cls) -> "HQStrategy":
        """Construye la estrategia desde ``.env``/entorno (defaults seguros).

        Si ``RF_F4_PROFILE`` pide un perfil explícito global (p. ej.
        ``DUAL_COMPRESSED``) sin configuración por cámara, **no** se aplica
        globalmente: se queda el perfil seguro y se registra el bloqueo.
        """
        default = normalizar_perfil(_env_get("RF_F4_DEFAULT_PROFILE")) or \
            PERFIL_DEFECTO_SEGURO
        global_req = normalizar_perfil(_env_get("RF_F4_PROFILE"))
        perfiles: dict[str, str] = {}
        explicitos: set[str] = set()
        crudo = _env_get("RF_F4_CAMERA_PROFILES")
        if crudo:
            try:
                data = json.loads(crudo)
                if isinstance(data, dict):
                    for cam, perfil in data.items():
                        p = normalizar_perfil(perfil)
                        if p:
                            perfiles[str(cam)] = p
                            explicitos.add(str(cam))
            except (TypeError, ValueError):
                pass
        # Un perfil global "explícito" no se expande a todas las cámaras.
        bloqueo = bool(global_req in PERFILES_EXPLICITOS and not explicitos)
        if bloqueo and default in PERFILES_EXPLICITOS:
            default = PERFIL_DEFECTO_SEGURO
        strat = cls(
            perfiles_camara=perfiles, perfiles_explicitos=explicitos,
            default_profile=default,
            bitrate_mbps=_env_float("RF_F4_BITRATE_MBPS",
                                    DEFAULT_BITRATE_MBPS),
            window_s=_env_float("RF_F4_WINDOW_S", DEFAULT_WINDOW_S))
        if bloqueo:
            strat.bloqueados_globales += 1
        strat._perfil_global_solicitado = global_req if bloqueo else None
        return strat

    def perfil_configurado(self, camera_id: str) -> str:
        cid = str(camera_id)
        return normalizar_perfil(self.perfiles_camara.get(cid)) or \
            self.default_profile

    def perfil(self, camera_id: str) -> str:
        return self.perfil_configurado(camera_id)

    def asignar(self, camera_id: str, perfil, *, soporta_main: bool = True,
                soporta_nvr: bool = False,
                explicito: bool | None = None) -> DecisionPerfil:
        """Asigna/valida un perfil por cámara (sin activar globalmente)."""
        cid = str(camera_id)
        p = normalizar_perfil(perfil)
        es_explicito = (cid in self.perfiles_explicitos
                        if explicito is None else bool(explicito))
        if p is None:
            return DecisionPerfil(cid, self.default_profile, str(perfil),
                                  es_explicito, "perfil_invalido", True)
        if p in PERFILES_EXPLICITOS and not es_explicito:
            self.bloqueados_globales += 1
            return DecisionPerfil(
                cid, self.default_profile, p, False,
                f"{p} requiere configuración explícita por cámara", True)
        if p in ("DUAL_COMPRESSED", "MAIN_WARM", "MAIN_NATIVE") and \
                not soporta_main:
            return DecisionPerfil(cid, PERFIL_EMERGENCIA, p, es_explicito,
                                  "cámara sin stream principal", True)
        if p == "NVR_REPLAY" and not soporta_nvr:
            return DecisionPerfil(cid, PERFIL_EMERGENCIA, p, es_explicito,
                                  "cámara sin NVR/grabación disponible", True)
        self.perfiles_camara[cid] = p
        if es_explicito:
            self.perfiles_explicitos.add(cid)
        return DecisionPerfil(cid, p, p, es_explicito, "", False)

    def plan(self, camaras, *, capacidades: dict | None = None,
             governor_state: str = "NORMAL", memoria_ok: bool = True,
             red_ok: bool = True, red_disponible_mbps: float | None = None
             ) -> dict:
        """Plan por cámara: perfil efectivo, motivos, presupuesto y avisos.

        ``camaras`` puede ser una lista de ids o de dicts con ``camera_id`` y
        capacidades (``soporta_main``, ``soporta_nvr``, ``explicito``).
        """
        capacidades = capacidades or {}
        decisiones: list[DecisionPerfil] = []
        total_buffer = 0
        estado = str(governor_state or "NORMAL").upper()
        emergencia = estado in ("ALTO", "CRITICO") or not memoria_ok or \
            not red_ok
        for item in camaras or []:
            if isinstance(item, dict):
                cid = str(item.get("camera_id", item.get("cam", "")))
                caps = dict(capacidades.get(cid) or {})
                for k in ("soporta_main", "soporta_nvr", "explicito"):
                    if k in item and k not in caps:
                        caps[k] = item[k]
            else:
                cid = str(item)
                caps = dict(capacidades.get(cid) or {})
            if not cid:
                continue
            perfil_cfg = self.perfil_configurado(cid)
            explicito = (cid in self.perfiles_explicitos
                         or bool(caps.get("explicito")))
            if emergencia:
                decision = DecisionPerfil(
                    cid, PERFIL_EMERGENCIA, perfil_cfg, explicito,
                    f"emergencia:{estado if estado in ('ALTO','CRITICO') else 'recursos'}",
                    perfil_cfg != PERFIL_EMERGENCIA)
            else:
                decision = self.asignar(
                    cid, perfil_cfg,
                    soporta_main=bool(caps.get("soporta_main", True)),
                    soporta_nvr=bool(caps.get("soporta_nvr", False)),
                    explicito=explicito)
            decisiones.append(decision)
        # Presupuesto global del búfer comprimido: si DUAL_COMPRESSED excede
        # el presupuesto, se degrada a per-cámara (las últimas primero) a
        # MAIN_WARM/SUB_ONLY de forma determinista.
        for dec in decisiones:
            if dec.perfil == "DUAL_COMPRESSED":
                total_buffer += estimar_bytes_camara(self.bitrate_mbps,
                                                     self.window_s)
        excedido = self.budget_bytes > 0 and total_buffer > self.budget_bytes
        if excedido:
            for dec in reversed(decisiones):
                if dec.perfil == "DUAL_COMPRESSED" and total_buffer > self.budget_bytes:
                    total_buffer -= estimar_bytes_camara(
                        self.bitrate_mbps, self.window_s)
                    dec.solicitado = dec.solicitado or dec.perfil
                    dec.perfil = PERFIL_EMERGENCIA
                    dec.motivo = "presupuesto_buffer_excedido"
                    dec.degradado = True
                    excedido = total_buffer > self.budget_bytes
        # Red: la estimación de 4 Mbps/cámara no garantiza que la red aguante
        # todas las conexiones; si se informa capacidad y se supera, degradar.
        red_excedida = False
        if red_disponible_mbps is not None and red_disponible_mbps >= 0:
            demanda = sum(COSTES[d.perfil]["red_mbps"] for d in decisiones)
            if demanda > float(red_disponible_mbps):
                red_excedida = True
                for dec in reversed(decisiones):
                    if COSTES[dec.perfil]["red_mbps"] <= 0:
                        continue
                    dec.solicitado = dec.solicitado or dec.perfil
                    dec.perfil = PERFIL_EMERGENCIA
                    dec.motivo = "red_insuficiente"
                    dec.degradado = True
                    demanda = sum(COSTES[d.perfil]["red_mbps"]
                                  for d in decisiones)
                    if demanda <= float(red_disponible_mbps):
                        break
        por_camara = {d.camera_id: d.perfil for d in decisiones}
        return {
            "estado_governor": estado,
            "emergencia": emergencia,
            "por_camara": por_camara,
            "decisiones": [d.to_dict() for d in decisiones],
            "camaras": len(decisiones),
            "buffer_bytes_estimado": total_buffer,
            "buffer_budget_bytes": self.budget_bytes,
            "buffer_mb_estimado": round(total_buffer / 1_000_000.0, 2),
            "presupuesto_excedido": bool(
                self.budget_bytes and total_buffer > self.budget_bytes),
            "red_excedida": red_excedida,
            "advertencias": [d.motivo for d in decisiones if d.motivo],
            "distribucion": {p: sum(1 for d in decisiones if d.perfil == p)
                             for p in PERFILES},
        }

    def snapshot(self) -> dict:
        return {
            "enabled": strategy_enabled(),
            "default_profile": self.default_profile,
            "perfiles": dict(self.perfiles_camara),
            "explicitos": sorted(self.perfiles_explicitos),
            "bitrate_mbps": self.bitrate_mbps,
            "window_s": self.window_s,
            "budget_bytes": self.budget_bytes,
            "bloqueados_globales": self.bloqueados_globales,
        }


def cargar_estrategia(camaras=None, **kwargs) -> HQStrategy:
    """Atajo: estrategia desde entorno y plan opcional."""
    strat = HQStrategy.desde_entorno()
    for k, v in kwargs.items():
        if hasattr(strat, k):
            setattr(strat, k, v)
    return strat



# ---------------------------------------------------------------------------
# V3/F4B: activación gradual por lista de cámaras + plan de escalado
# ---------------------------------------------------------------------------

PLAN_ESCALADO = (
    {"fase": 1, "grupo": 3,
     "criterio": "1 cámara hotel 1080p + 1 cámara hotel resolución superior + "
                 "1 cámara de oficina que ya trabaja en principal",
     "objetivo": "validar correspondencia temporal, red y CPU con 3 cámaras"},
    {"fase": 2, "grupo": 4,
     "criterio": "ampliar al grupo de 4 cámaras del mismo NVR/local",
     "objetivo": "medir consumo agregado y backpressure"},
    {"fase": 3, "grupo": 8,
     "criterio": "segundo grupo de 8 cámaras con perfiles validados",
     "objetivo": "medir PSI/CPU/RAM y ajustar presupuesto"},
    {"fase": 4, "grupo": None,
     "criterio": "resto por tandas manteniendo protecciones de consumo",
     "objetivo": "escalado progresivo hasta cobertura completa"},
)


def _parse_lista_camaras(raw) -> set[str]:
    if raw is None or str(raw).strip() == "":
        return set()
    return {x.strip() for x in str(raw).replace(";", ",").split(",")
            if x.strip()}


def retro_cameras_enabled() -> set[str]:
    """Cámaras con captura retrospectiva activa (`RF_F4_RETRO_CAMERAS`).

    Requiere el flag global `RF_F4_RETRO_BUFFER=1`; default vacío (nada activo).
    Acepta lista ``"14,35,40"`` o JSON/lista; también ``RF_F4_RETRO_CAMERAS``
    por cámara no expande nada si está vacío.
    """
    try:
        from motor.core.compressed_ring_buffer import retro_buffer_enabled
    except Exception:  # noqa: BLE001
        retro_buffer_enabled = lambda: False  # noqa: E731
    if not (retro_buffer_enabled() or _env_bool("RF_F4_RETRO_CAMERAS_FORZAR",
                                                False)):
        return set()
    crudo = _env_get("RF_F4_RETRO_CAMERAS")
    if crudo is None:
        return set()
    texto = str(crudo).strip()
    if texto.startswith("["):
        try:
            data = json.loads(texto)
            if isinstance(data, list):
                return {str(x).strip() for x in data if str(x).strip()}
        except (TypeError, ValueError):
            pass
    return _parse_lista_camaras(texto)


def retro_global_enabled() -> bool:
    """Política global única de retrospectiva (V4/S09).

    Con `RF_F4_RETRO_BUFFER=1` y sin lista explícita (`RF_F4_RETRO_CAMERAS`
    ausente/vacía/`*`) la misma política se aplica al inventario completo,
    sin pilotos ni listas de cámaras seleccionadas.
    """
    try:
        from motor.core.compressed_ring_buffer import retro_buffer_enabled
    except Exception:  # noqa: BLE001
        retro_buffer_enabled = lambda: False  # noqa: E731
    if not (retro_buffer_enabled() or _env_bool("RF_F4_RETRO_CAMERAS_FORZAR",
                                                False)):
        return False
    crudo = _env_get("RF_F4_RETRO_CAMERAS")
    texto = "" if crudo is None else str(crudo).strip()
    return texto in ("", "*", "all", "todas")


def plan_escalado(camaras=None) -> dict:
    """Plan de escalado gradual por tandas (sin activar todo globalmente)."""
    cams = [str(c if not isinstance(c, dict) else c.get("camera_id", ""))
            for c in (camaras or [])]
    cams = [c for c in cams if c]
    sugeridas: list[list[str]] = []
    idx = 0
    for etapa in PLAN_ESCALADO:
        grupo = etapa["grupo"]
        if grupo is None:
            resto = cams[idx:]
            if resto:
                sugeridas.append(resto)
            idx = len(cams)
        else:
            bloque = cams[idx:idx + grupo]
            if bloque:
                sugeridas.append(bloque)
            idx += grupo
    return {
        "etapas": [dict(e, camaras=sugeridas[i] if i < len(sugeridas) else [])
                   for i, e in enumerate(PLAN_ESCALADO)],
        "orden_sugerido": [c for bloque in sugeridas for c in bloque],
        "total_camaras": len(cams),
        "nota": "activación por lotes con RF_F4_RETRO_CAMERAS y métricas de "
                "red/CPU/RAM/PSI por etapa; nunca todo global de una vez",
    }
