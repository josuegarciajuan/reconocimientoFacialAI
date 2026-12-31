"""Runner del pipeline de stream (modo sombra y autoridad).

Descubre las cámaras activas de la casa (`ws.php listado_camaras_bench`), levanta
un `CameraWorker` por cámara y los une al broker/spool a través de
`StreamSupervisor`.

Modos:

- ``shadow`` (por defecto): mide y valida sin escribir BD, galería, revisión ni
  clips. Usa `NullSpool`; los candidatos se cuentan pero no se persisten.
- ``authority``: escribe evidencia en el spool. Exige que no haya procesos
  legacy del motor en marcha para evitar doble escritura.

Uso en `mail`:

    motor/venv/bin/python motor/stream_runner.py --mode shadow --minutes 120
    motor/venv/bin/python motor/stream_runner.py --mode shadow --camaras 17,24
    motor/venv/bin/python motor/stream_runner.py --status

La URL RTSP lleva credenciales: nunca se registra en logs ni en el estado.
"""
from __future__ import annotations

import argparse
import json
import dataclasses
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, replace
from typing import Callable, Sequence

# Permite ejecutar el runner como script (`python motor/stream_runner.py`)
# además de como módulo (`-m motor.stream_runner`).
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.evidence_spool import EvidenceSpool, NullSpool
from motor.core.inference_broker import (CandidateBroker,
                                         broker_priority_v2_enabled)
from motor.core.pipeline_contracts import (
    CandidatePriority,
    FrameCandidate,
    new_run_generation,
)
from motor.core.stream_buffer import StreamRingBuffer
from motor.core.profiling import (cpu_now, get_stage_profiler,
                                  stage_profile_enabled)
from motor.core.threads import effective_thread_limits
from motor.core.resource_governor import (MuestreadorSistema, ResourceGovernor,
                                          PRIORIDADES, governor_enabled)
from motor.core.resource_budget import PresupuestoGlobal
from motor.core.storage_protection import (StorageProtection,
                                           protection_enabled)
from motor.core.stream_crossings import (
    CameraCrossingTracker,
    CrossingWriter,
    load_lineas_from_ws,
    persist_crossing,
)
from motor.core.hq_capture import candidate_ladder, motion_substream_enabled
from motor.core.stream_health import evaluate as evaluate_health
from motor.evidence_clip_writer import ClipWriter
from motor.stream_camera_worker import CameraWorker, sanitize_error
from motor.stream_service import StreamSupervisor

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MODES = ("shadow", "authority")
# Fuentes que el runner puede capturar: RTSP (laboral) y HTTP/HTTPS MJPEG
# (bridge camaraip de ojos). El backend FFMPEG de OpenCV abre ambos esquemas.
SUPPORTED_STREAM_SCHEMES = ("rtsp://", "http://", "https://")


def is_supported_stream_url(url: str | None) -> bool:
    return str(url or "").strip().lower().startswith(SUPPORTED_STREAM_SCHEMES)


def _env_flag_float(nombre: str, defecto: float) -> float:
    """Flag numérico: primero el entorno del proceso (systemd/EnvironmentFile)
    y solo si no está, el `.env` del proyecto.

    `motor.core.env.get_float` lee únicamente el fichero `.env`; un valor
    puesto con `Environment=` en la unit systemd (p. ej.
    `RF_STREAM_CAPTURE_MAX_FPS=8`) no llegaba al default del CLI y la mejora
    quedaba desactivada aunque estuviera configurada en la unit.
    """
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    try:
        from motor.core.env import get_float

        return float(get_float(None, nombre, defecto))
    except Exception:  # noqa: BLE001
        try:
            return float(defecto)
        except (TypeError, ValueError):
            return 0.0


def _env_flag_int(nombre: str, defecto: int) -> int:
    """Igual que ``_env_flag_float`` para flags enteros (entorno > .env)."""
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            pass
    try:
        from motor.core.env import get_int

        return int(get_int(None, nombre, int(defecto)))
    except Exception:  # noqa: BLE001
        try:
            return int(defecto)
        except (TypeError, ValueError):
            return 0


def _env_flag_bool(nombre: str, defecto: bool = False) -> bool:
    """Flag booleano con precedencia entorno del proceso > .env > default."""
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")
    try:
        from motor.core.env import get_bool

        return bool(get_bool(None, nombre, defecto))
    except Exception:  # noqa: BLE001
        return bool(defecto)


def videos_habilitados() -> bool:
    """Interruptor global RF_VIDEOS_ENABLED (0 = no grabar clips de vídeo).

    Apagado por defecto: el almacenamiento de clips por captura llena el disco
    rápido. Con 0 no se instancia ClipWriter ni se escribe ningún .mp4/.json.
    """
    return _env_flag_bool("RF_VIDEOS_ENABLED", False)


def _wrap_perfil(prof, stage: str, fn):
    """Envuelve ``fn`` midiendo reloj+CPU en ``stage`` si el perfilado está on."""
    if prof is None or not getattr(prof, "enabled", False):
        return fn

    def _llamada(*args, **kwargs):
        t_wall = time.perf_counter()
        t_cpu = cpu_now()
        try:
            return fn(*args, **kwargs)
        finally:
            prof.add(stage, time.perf_counter() - t_wall,
                     cpu_now() - t_cpu)

    _llamada.__name__ = "perfilada_" + getattr(fn, "__name__", "fn")
    return _llamada


class _MotionPerfilado:
    """Proxy de detector de movimiento que mide la etapa ``motion_detect``."""

    def __init__(self, interno, prof):
        self._interno = interno
        self._prof = prof

    def process(self, frame):
        prof = self._prof
        if prof is None or not getattr(prof, "enabled", False):
            return self._interno.process(frame)
        t_wall = time.perf_counter()
        t_cpu = cpu_now()
        try:
            return self._interno.process(frame)
        finally:
            prof.add("motion_detect", time.perf_counter() - t_wall,
                     cpu_now() - t_cpu)

    def __getattr__(self, nombre):
        return getattr(self._interno, nombre)


class _BufferPerfilado:
    """Proxy de StreamRingBuffer: mide escritura (push) y lectura (get)."""

    def __init__(self, interno, prof):
        self._interno = interno
        self._prof = prof

    def push(self, *args, **kwargs):
        prof = self._prof
        if prof is None or not getattr(prof, "enabled", False):
            return self._interno.push(*args, **kwargs)
        t_wall = time.perf_counter()
        t_cpu = cpu_now()
        try:
            return self._interno.push(*args, **kwargs)
        finally:
            prof.add("buffer_write", time.perf_counter() - t_wall,
                     cpu_now() - t_cpu)

    def get(self, *args, **kwargs):
        prof = self._prof
        if prof is None or not getattr(prof, "enabled", False):
            return self._interno.get(*args, **kwargs)
        t_wall = time.perf_counter()
        t_cpu = cpu_now()
        try:
            return self._interno.get(*args, **kwargs)
        finally:
            prof.add("buffer_read", time.perf_counter() - t_wall,
                     cpu_now() - t_cpu)

    def __getattr__(self, nombre):
        return getattr(self._interno, nombre)


@dataclass(frozen=True)
class CameraSpec:
    """Configuración mínima de una cámara para el runner."""

    local_id: int
    camera_id: str
    url: str
    url_publica: str = ""
    fps: int = 12
    segundos_analizar: int = 2
    porcentaje_mov: int = 60
    dontCare: int = 220
    sensibilidad: int = 1
    threshold: int | None = None
    blur: int | None = None
    dilate: int | None = None
    # V4.2/Q03: motivo de degradación por fuente (sin substream identificable).
    stream_motion_note: str = ""
    # URL original (main/único stream) para fallback si el substream falla.
    analysis_fallback_url: str = ""
    # V4.3/T05: escalera global de candidatos de análisis (misma para las 42).
    analysis_candidates: list = dataclasses.field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> "CameraSpec":
        return cls(
            local_id=int(d.get("local_id") or 1),
            camera_id=str(d.get("cam") or d.get("camera_id") or ""),
            url=str(d.get("url_conexion") or d.get("url") or ""),
            url_publica=str(d.get("url_publica") or ""),
            fps=int(d.get("fps") or 12),
            segundos_analizar=int(d.get("segundos_analizar") or 2),
            porcentaje_mov=int(d.get("porcentaje_mov") or 60),
            dontCare=int(d.get("dontCare") or 220),
            sensibilidad=int(d.get("sensibilidad") or 1),
            threshold=d.get("threshold"),
            blur=d.get("blur"),
            dilate=d.get("dilate"),
        )

    def stream_profile(self) -> dict:
        """Canal/subtipo efectivos del RTSP, sin host ni credenciales.

        El estado público NUNCA incluye la URL (lleva usuario y contraseña) ni
        el host. Para diagnosticar qué perfil se está leyendo basta con
        ``channel``/``subtype`` de la query RTSP.
        """
        from urllib.parse import parse_qs, urlsplit

        try:
            query = parse_qs(urlsplit(self.url or "").query)
        except ValueError:
            query = {}
        canal = (query.get("channel") or [""])[0]
        subtipo = (query.get("subtype") or [""])[0]
        return {"channel": str(canal), "subtype": str(subtipo)}

    def public(self) -> dict:
        out = {
            "camera_id": self.camera_id,
            "local_id": self.local_id,
            "fps": self.fps,
            "stream_profile": self.stream_profile(),
        }
        if self.stream_motion_note:
            out["stream_motion_note"] = self.stream_motion_note
        return out


def load_specs_from_casa(filtro: set[str] | None = None,
                        local: int | None = None) -> list[CameraSpec]:
    """Cámaras activas desde la BD local (solo en el host con PHP y BD).

    ``local`` filtra por ``local_id`` en la propia BD (multi-local, spec 47):
    cada proceso de captura sirve a un único local.
    """
    cmd = ["php", os.path.join(PROYECTO, "ws.php"), "listado_camaras_bench"]
    if local:
        cmd.append(str(int(local)))
    try:
        r = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=30, cwd=PROYECTO,
        )
        data = json.loads(r.stdout.strip() or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return []
    specs = []
    for d in data:
        spec = CameraSpec.from_dict(d)
        if not is_supported_stream_url(spec.url):
            continue
        if filtro and spec.camera_id not in filtro:
            continue
        if local and spec.local_id != int(local):
            continue
        specs.append(spec)
    return specs


def load_specs_from_json(path: str, filtro: set[str] | None = None) -> list[CameraSpec]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data = data.get("camaras") or data.get("cameras") or []
    specs = [CameraSpec.from_dict(d) for d in data]
    return [s for s in specs if not filtro or s.camera_id in filtro]


def parse_burst_ms(text) -> tuple[int, ...]:
    """Convierte `RF_STREAM_BURST_MS` ("0,500,1200,2500") en tupla ordenada.

    Acepta vacío, `0`, `off` o `none` como ráfaga apagada. Ignora valores no
    numéricos o negativos y ordena de menor a mayor para que un `.env`
    desordenado no rompa la semántica (tiempos mínimos crecientes).
    """
    raw = str(text or "").strip().lower()
    if raw in ("", "0", "off", "none", "false"):
        return ()
    out: list[int] = []
    for arg in raw.replace(";", ",").split(","):
        arg = arg.strip()
        if not arg:
            continue
        try:
            value = int(float(arg))
        except ValueError:
            continue
        if value >= 0:
            out.append(value)
    return tuple(sorted(set(out)))


def legacy_running() -> bool:
    """True si hay procesos legacy del motor que podrían escribir a la vez."""
    patrones = ("guarda_movimientosV3.py", "procesa_video.py", "clasificador.py")
    for pat in patrones:
        try:
            r = subprocess.run(["pgrep", "-f", f"[{pat[0]}]{pat[1:]}"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                return True
        except (subprocess.SubprocessError, OSError):
            continue
    return False


@dataclass
class CameraRuntime:
    spec: CameraSpec
    worker: CameraWorker
    buffer: StreamRingBuffer
    error: str = ""
    thread: threading.Thread | None = None
    crossing_tracker: CameraCrossingTracker | None = None


def hq_frame_max_age_s(cfg) -> float:
    """V4.7 B01 / V4.8 C01: antiguedad maxima admitida de un contexto HQ desde
    la PETICION. Debe cubrir la latencia real de apertura del stream principal
    (hq_open_timeout_ms) y la vigencia del contexto en el gestor
    (open + window + keepalive), para no descartar como huérfano un fotograma
    que el gestor entrega CON contexto valido.
    """
    try:
        base = float(getattr(cfg, "hq_assist_max_age_s", 10.0) or 10.0)
    except (TypeError, ValueError):
        base = 10.0
    try:
        open_s = float(getattr(cfg, "hq_open_timeout_ms", 8000) or 0) / 1000.0
    except (TypeError, ValueError):
        open_s = 8.0
    try:
        window = float(getattr(cfg, "hq_window_s", 3.0) or 3.0)
    except (TypeError, ValueError):
        window = 3.0
    try:
        keep = float(getattr(cfg, "hq_keepalive_s", 20.0) or 20.0)
    except (TypeError, ValueError):
        keep = 20.0
    return max(base, base + max(0.0, open_s),
               max(0.0, open_s) + window + keep)


class StreamRunner:
    """Orquesta workers, broker y spool para todas las cámaras."""

    def __init__(
        self,
        specs: list[CameraSpec],
        *,
        mode: str = "shadow",
        spool_root: str | None = None,
        clip_root: str | None = None,
        clip_retention_days: float = 4.0,
        clip_frames_dump: int = 12,
        generation: str | None = None,
        instance: str = "rf",
        resize: float = 0.5,
        buffer_seconds: float = 45.0,
        buffer_max_mb: int = 64,
        broker_max_items: int = 64,
        broker_max_per_camera: int = 2,
        max_frame_age_s: float = 30.0,
        overflow_spool_age_s: float = 10.0,
        legacy_check: Callable[[], bool] | None = None,
        inference: bool = False,
        det_size_low: int | None = None,
        inference_workers: int = 3,
        warmup_s: float = 240.0,
        prewarm: bool = True,
        max_fps: float = 8.0,
        capture_tcp: bool = True,
        capture_backend: str = "thread",
        isolated_cameras: Sequence[str] | None = None,
        decoder_threads: int = 1,
        capture_max_fps: float = 0.0,
        reconnect_jitter: float = 0.25,
        startup_spread_s: float = 5.0,
        buffer_fps: float | None = None,
        early_motion_trigger: bool = True,
        max_event_s: float = 180.0,
        shed_above: int = 150,
        selector_min_gap_ms: int = 2000,
        selector_burst_ms: Sequence[int] | None = None,
        project_root: str | None = None,
        lines_provider: Callable[[str], Sequence] | None = None,
        crossing_persist: Callable | None = None,
        crossing_writer: CrossingWriter | None = None,
        forced_local_id: int | None = None,
        resource_governor: bool | None = None,
        storage_protection: bool | None = None,
    ):
        if mode not in MODES:
            raise ValueError(f"modo inválido: {mode}")
        self.project_root = os.path.abspath(project_root or PROYECTO)
        # Multi-local (spec 47): un proceso de captura sirve a UN solo local.
        # La galería, la evidencia y los candidatos se derivan de `local`. Si
        # llegan cámaras de locales distintos se aborta para no mezclar
        # identidades entre locales (falso merge irrecuperable).
        locales = {s.local_id for s in specs}
        if forced_local_id is not None:
            locales.discard(int(forced_local_id))
            if locales:
                raise RuntimeError(
                    "cámaras de locales mezclados en un proceso local=%s: %s"
                    % (forced_local_id, sorted(locales | {int(forced_local_id)})))
            self._forced_local = int(forced_local_id)
        elif len(locales) > 1:
            raise RuntimeError(
                "cámaras de varios locales (%s) sin --local: arranca un "
                "proceso por local" % sorted(locales))
        else:
            self._forced_local = None
        # V4.2/Q03: política global de análisis sobre substream (misma regla
        # para las 42 cámaras; sin listas). El principal queda para HQ.
        self._motion_substream_enabled = bool(motion_substream_enabled())
        if self._motion_substream_enabled:
            specs = [self._spec_con_substream(s) for s in (specs or [])]
        # Cruces de línea: sin proveedor de líneas no se activa nada (tests y
        # hosts sin BD siguen funcionando igual que antes).
        self.lines_provider = lines_provider
        # La persistencia va por cola: el hilo RTSP nunca espera a disco/PHP.
        self._crossing_persist = crossing_persist or persist_crossing
        if mode != "authority":
            self.crossing_writer = None
        else:
            self.crossing_writer = crossing_writer or CrossingWriter(
                self.project_root, persist=self._crossing_persist)
        self.crossings_total = 0
        self.crossings_saved = 0
        self.crossings_errors = 0
        self.crossings_by_camera: dict[str, int] = {}
        self._cross_lock = threading.Lock()
        # Flag del barrido de retención en segundo plano (clip-cleanup). Debe
        # existir desde el arranque: el bucle principal lo lee con acceso
        # directo (`or self._cleanup_running`) en el cálculo del próximo
        # barrido y su ausencia provocaba AttributeError ~10 min después de
        # arrancar → rf-stream en bucle de reinicios (dic-2026, restart 281).
        self._cleanup_running = False
        self.mode = mode
        self.generation = generation or new_run_generation()
        self.instance = instance
        self.resize = float(resize)
        self.buffer_seconds = float(buffer_seconds)
        self.buffer_max_mb = int(buffer_max_mb)
        self.det_size_low = int(det_size_low) if det_size_low else None
        self.inference_workers = max(1, int(inference_workers))
        # Ventana de calentamiento: durante N segundos no se penaliza la cola
        # (la primera inferencia puede tardar en cargar el modelo en frío).
        self.warmup_s = float(warmup_s)
        self.prewarm = bool(prewarm)
        # Tope de fps de decodificación: 11 RTSP a 12 fps saturaban la CPU y
        # dejaban sin tiempo a la inferencia. 8 fps conserva el movimiento.
        self.max_fps = float(max_fps)
        # Transporte RTSP del capturador: TCP por defecto (UDP perdía paquetes
        # y generaba frames corruptos con estas cámaras Dahua).
        self.capture_tcp = bool(capture_tcp)
        # Backend de captura por cámara:
        #   thread   -> un hilo lector en este proceso (comportamiento histórico)
        #   isolated -> un proceso hijo por cámara (aísla fallos y stderr)
        #   hybrid   -> isolated sólo para `isolated_cameras` (piloto seguro)
        backend = str(capture_backend or "thread").lower()
        if backend not in ("thread", "isolated", "hybrid"):
            raise ValueError(f"backend de captura inválido: {backend}")
        self.capture_backend = backend
        self.isolated_cameras = {str(c) for c in (isolated_cameras or [])}
        # Hilos del decoder por captura: con 11 cámaras, el pool por defecto de
        # OpenCV saturaba la CPU (145 hilos medidos). 0 = criterio de OpenCV.
        self.decoder_threads = max(0, int(decoder_threads or 0))
        try:
            self.capture_max_fps = max(0.0, float(capture_max_fps or 0.0))
        except (TypeError, ValueError):
            self.capture_max_fps = 0.0
        # V3/F1: perfilado por etapas (wall+CPU) compartido en el proceso.
        self.stage_profiler = (get_stage_profiler("stream")
                               if stage_profile_enabled() else None)
        # V3/F2+F14A: gestor dinámico de recursos y protección de almacenamiento.
        # Flags apagados por defecto (RF_RESOURCE_GOVERNOR / RF_STORAGE_PROTECTION).
        gov_on = governor_enabled() if resource_governor is None else bool(resource_governor)
        prot_on = protection_enabled() if storage_protection is None else bool(storage_protection)
        self.resource_governor = None
        self._muestreador_sistema = None
        self.resource_budget = None
        if gov_on:
            self.resource_governor = ResourceGovernor(enabled=True)
            self._muestreador_sistema = MuestreadorSistema(self.project_root)
        # F14B: el presupuesto global F2 se comparte también cuando solo está
        # activa la protección de almacenamiento (para acotar F4/F11/F5).
        if gov_on or prot_on:
            self.resource_budget = PresupuestoGlobal(
                os.path.join(self.project_root, "motor", "logs",
                             "resource_budget.json"))
        self.storage_protection = (
            StorageProtection(
                self.project_root, presupuesto=self.resource_budget,
                owner_id=f"storage:{self.instance}:{os.getpid()}",
                pid=os.getpid())
            if prot_on else None)
        # V3/F4B -> V4/S09: recuperación retrospectiva end-to-end global.
        self.retro_service = None
        self._retro_cand_reserved: dict = {}
        self._retro_cand_owner = f"retro-cand:{self.instance}:{os.getpid()}"
        try:
            from motor.core.compressed_ring_buffer import retro_buffer_enabled
            from motor.core.hq_strategy import (HQStrategy,
                                                retro_cameras_enabled,
                                                retro_global_enabled)
            from motor.core.hq_frame_provider import (RetroRecoveryService,
                                                       retro_async_enabled,
                                                       retro_prioridad_governor)
            if retro_buffer_enabled():
                activas = retro_cameras_enabled()
                global_retro = False
                if not activas and retro_global_enabled():
                    # Política única para todo el inventario del proceso
                    # (sin listas de cámaras piloto).
                    global_retro = True
                    activas = {str(getattr(s, "camera_id", ""))
                               for s in (specs or [])
                               if str(getattr(s, "camera_id", "") or "")}
                try:
                    _cfg_retro = self._capture_cfg()
                    _max_frames = int(getattr(
                        _cfg_retro, "stream_hq_frames", 8) or 8)
                    _pw = float(getattr(
                        _cfg_retro, "retro_post_wait_s", 0.5) or 0.5)
                    _pwm = float(getattr(
                        _cfg_retro, "retro_post_wait_max_s", 1.5) or 1.5)
                except Exception:  # noqa: BLE001
                    _max_frames, _pw, _pwm = 8, 0.5, 1.5
                self.retro_service = RetroRecoveryService(
                    strategy=HQStrategy.desde_entorno(),
                    camaras_activas=activas,
                    global_activo=global_retro,
                    # V4/S09: UNA vía de entrega confirmada al almacén + C.
                    deliver=self._retro_deliver,
                    presupuesto=getattr(self, "resource_budget", None),
                    owner_id=f"retro:{self.instance}:{os.getpid()}",
                    max_frames=max(1, _max_frames),
                    # F4B-FIX5: decode fuera de la ruta caliente, acotado.
                    async_decode=retro_async_enabled(),
                    max_pendientes=2,
                    post_wait_s=_pw,
                    post_wait_max_s=_pwm,
                    governor=getattr(self, "resource_governor", None),
                    prioridad_governor=retro_prioridad_governor())
        except Exception:  # noqa: BLE001
            self.retro_service = None
        self.governor_shed = 0
        # V4.2/Q03: presupuesto de la HQ del primer candidato de evento.
        # Token bucket global (por proceso/local) que autoriza la apertura del
        # main sin quedar bloqueada por el governor en CRÍTICO; el resto de
        # prioridades 5+ siguen sujetas al governor. Regla idéntica en ambos
        # locales (mismos parámetros).
        self._hq_first_rate = max(
            0.0, _env_flag_float("RF_HQ_FIRST_RATE_PER_S", 0.5))
        self._hq_first_burst = max(
            1.0, _env_flag_float("RF_HQ_FIRST_BURST", 2.0))
        self._hq_first_tokens = float(self._hq_first_burst)
        self._hq_first_last = time.monotonic()
        self._hq_gov_bypass_until: dict[str, float] = {}
        self._hq_first_bypassed = 0
        self._hq_first_rate_limited = 0
        # V4.2/Q06: presupuesto mínimo y acotado para el SEGUNDO candidato de
        # cada evento (mejor foto): máximo 1 mejora por evento + token bucket
        # global, incluso cuando el governor está en ALTO/CRÍTICO.
        self._gov_second_rate = max(
            0.0, _env_flag_float("RF_GOV_SECOND_RATE_PER_S", 0.5))
        self._gov_second_burst = max(
            1.0, _env_flag_float("RF_GOV_SECOND_BURST", 2.0))
        self._gov_second_tokens = float(self._gov_second_burst)
        self._gov_second_last = time.monotonic()
        self._gov_second_granted: dict[str, float] = {}
        self._gov_second_allowed = 0
        self._gov_second_rate_limited = 0
        self._gov_second_duplicate_blocked = 0
        # V4.1/R02: latido y muestreo independiente del governor/estado.
        self._last_gov_sample_mono: float | None = None
        self._last_cycle_mono = time.monotonic()
        self._last_status_ts = 0.0
        self._gov_stop: threading.Event | None = None
        self._gov_thread: threading.Thread | None = None
        self._resource_cache: dict | None = None
        self._resource_cache_mono = 0.0
        self.reconnect_jitter = max(0.0, min(1.0, float(reconnect_jitter)))
        self.startup_spread_s = max(0.0, float(startup_spread_s))
        # Ritmo de JPEG de fotogramas no candidatos (búfer/clip).
        self.buffer_fps = float(buffer_fps) if buffer_fps is not None else 2.0
        self.early_motion_trigger = bool(early_motion_trigger)
        self.max_event_s = float(max_event_s)
        # Backpressure de origen (guardia extra): a partir de esta cola se
        # descartan mejoras sin perder el primer fotograma de cada evento
        # (0 desactiva el descarte). La política principal vive en el broker:
        # cola acotada por cámara + caducidad por edad del fotograma.
        self.shed_above = int(shed_above)
        self.selector_min_gap_ms = int(selector_min_gap_ms)
        # Ráfaga inicial por evento (spec 34): valores en ms relativos al inicio
        # del evento. `None` conserva el comportamiento histórico (sin ráfaga).
        self.selector_burst_ms = tuple(
            int(v) for v in (selector_burst_ms or ()) if int(v) >= 0)
        # Frescura: un candidato que ya no representa el presente no se infiere.
        self.broker_max_per_camera = max(1, int(broker_max_per_camera))
        self.max_frame_age_s = max(0.0, float(max_frame_age_s))
        self.overflow_spool_age_s = max(0.0, float(overflow_spool_age_s))
        self.stop_reason = ""
        # Verdadero cuando el runner está parando: los hilos de inferencia
        # mueren a propósito y el estado final NO debe parecer un fallo real.
        self._stopping = False
        # Contadores de descarte (se inicializan antes del broker: su callback
        # de evicción puede dispararse en cuanto haya cola).
        self.accepted = 0
        self.duplicates = 0
        self.full = 0
        self.shed = 0
        self.stale = 0
        self.replaced = 0

        if mode == "authority":
            check = legacy_check or legacy_running
            if check():
                raise RuntimeError(
                    "modo authority rechazado: hay procesos legacy del motor activos"
                )

        self.broker_v2 = broker_priority_v2_enabled()
        self.broker = CandidateBroker(
            max_items=broker_max_items,
            max_per_camera=self.broker_max_per_camera,
            max_frame_age_s=self.max_frame_age_s,
            overflow_spool_age_s=self.overflow_spool_age_s,
            # Un candidato retirado (caducado o reemplazado) libera su fotograma
            # del búfer: sin esto los frames fijados se acumulan en memoria.
            on_evict=self._on_broker_evict,
            # V3/F3: prioridades 0-5, primer candidato protegido y cola
            # diferida (respeta el presupuesto global de F2 si está activo).
            priority_v2=self.broker_v2,
            presupuesto=getattr(self, "resource_budget", None),
            owner_id=f"broker:{self.instance}:{os.getpid()}",
            deferred_handler=self._on_deferred_reference,
            # V4/S04: copia inmutable del JPEG antes de soltar el pin del
            # productor; la cola diferida deja de depender del búfer vivo.
            frame_reader=self._read_candidate_jpeg,
        )
        if mode == "authority":
            root = spool_root or os.path.join(PROYECTO, "motor", "stream_spool")
            self.spool = EvidenceSpool(root)
            if videos_habilitados():
                croot = clip_root or os.path.join(PROYECTO, "motor", "stream_clips")
                # `clip_frames_dump`: guarda N fotogramas de cada clip como JPEG
                # para que el oráculo offline (`motor/audit/oraculo_pases.py`) pueda
                # re-analizar la evidencia y medir recall real de pases. 0 = off.
                self.clip_writer = ClipWriter(
                    croot, retention_days=clip_retention_days,
                    frames_dump=clip_frames_dump)
            else:
                # RF_VIDEOS_ENABLED=0: no se graban clips de vídeo por captura.
                self.clip_writer = None
        else:
            self.spool = NullSpool()
            self.clip_writer = None
        self.supervisor = StreamSupervisor(
            spool=self.spool, broker=self.broker, generation=self.generation,
            instance=self.instance, clip_writer=self.clip_writer,
            # Liberar el frame sin worker: el broker puede descartar por
            # frescura desde el hilo del consumidor o del productor.
            release=self._release,
        )

        self.total_cameras = max(1, len(specs))
        self._thumb_writer = None
        self.runtimes: list[CameraRuntime] = []
        for spec in specs:
            self.runtimes.append(self._build_runtime(spec))

        self.inference_worker = None
        self.infer_process = None
        if mode == "authority" and inference:
            self._build_inference()
        self._inf_threads: list[threading.Thread] = []
        # Solo los hilos de inferencia (el de consolidación no cuenta para el
        # health: su caída no impide reconocer).
        self._inference_threads: list[threading.Thread] = []

        self._consolidation_ops = 0
        self._consolidation_last = 0.0
        self.events = 0
        self.events_kept = 0
        self.started_at = 0.0
        self._retro_taps: dict = {}
        # V4.9: servicio único de captura HQ HISTÓRICA (búfer main comprimido).
        self.hq_history_service = None
        self._hq_history_counts = {"delivered": 0, "accepted": 0, "other": 0}
        self._hq_history_seen: dict = {}
        self._hq_history_seq = 0
        self._hq_history_init_error = ""
        self._iniciar_hq_history(specs)
        self._iniciar_retro_taps(specs)

    # -- V4.9: captura HQ histórica -------------------------------------
    def _iniciar_hq_history(self, specs) -> None:
        """Crea el servicio único de captura HQ histórica para TODO el inventario.

        Política común (sin listas de cámaras/pilotos/A-B): cada cámara con
        stream principal RTSP recibe un tap comprimido + búfer circular. Si el
        flag no está activo no se abre ningún recurso (rollback limpio).
        """
        self.hq_history_service = None
        try:
            from motor.core.hq_history import (
                HistoryConfig, MainHistoryService, history_enabled)
            if not history_enabled():
                return
            cfg = HistoryConfig.from_env(cameras=len(specs or []))
            # AC08/AC09: FSM durable en disco (gitignored). Vacío en cfg ->
            # ruta por defecto del proyecto para sobrevivir reinicios.
            ledger_path = str(getattr(cfg, "ledger_path", "") or "")
            if not ledger_path:
                ledger_path = os.path.join(
                    PROYECTO, "motor", "logs", "hq_request_ledger.json")
            svc = MainHistoryService(
                on_candidate=self._on_hq_history_resolved,
                cfg=cfg,
                presupuesto=getattr(self, "resource_budget", None),
                owner_id=f"hqhist:{self.instance}:{os.getpid()}",
                clock=time.time,
                logger=getattr(self, "_logger", None),
                sub_jpeg_provider=self._hq_history_sub_jpeg,
                ledger_path=ledger_path)
            svc._analyzer = self._hq_history_analyzer
            svc._analyzer_crop = self._hq_history_analyzer_crop
            # V4.12: el frame completo de la ventana HQ mantiene el detector
            # de siempre (`det_size`, 1280) aunque `det_size_high` del worker
            # baje para la pasada alta del stream.
            try:
                self._hq_hist_det_size = int(
                    getattr(self._capture_cfg(), "det_size", 1280) or 1280)
            except Exception:  # noqa: BLE001 — sin config vale el del worker
                self._hq_hist_det_size = 0
            info = svc.start(specs)
            self.hq_history_service = svc
            self._hq_history_start_info = info
            # Compartir los búferes con RetroRecoveryService: una sola
            # conexión RTSP principal por cámara (nunca dos taps).
            retro = getattr(self, "retro_service", None)
            if retro is not None:
                try:
                    retro.buffers = svc.buffers
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001 — nunca rompe la captura
            self.hq_history_service = None
            self._hq_history_init_error = f"{type(exc).__name__}: {exc}"

    #: V4.12: sin fotogramas de captura durante este tiempo la cámara está
    #: caída y su tap HQ no puede aportar ventana histórica.
    _TAP_SIN_FRAMES_S = 60.0

    def _reconciliar_taps_hq(self, cameras, now=None) -> None:
        """Para/reanuda los taps HQ según la captura esté viva (V4.12).

        Se llama desde el ciclo de estado (cada ~30 s). Una cámara que no
        entrega fotogramas (RTSP caído) no puede dar ventana histórica: su tap
        solo gasta una conexión y CPU. Al volver los fotogramas se reabre.
        """
        svc = getattr(self, "hq_history_service", None)
        if svc is None or not hasattr(svc, "set_tap_activo"):
            return
        now = float(time.time() if now is None else now)
        # Arranque: las cámaras tardan unos segundos en entregar el primer
        # fotograma. No se suspende ningún tap en el arranque (la ventana HQ
        # se construiría sin datos en cada reinicio).
        started = float(getattr(self, "started_at", 0.0) or 0.0)
        if started <= 0 or (now - started) < 90.0:
            return
        for cam in cameras or []:
            if not isinstance(cam, dict):
                continue
            cid = str(cam.get("camera_id") or "")
            if not cid:
                continue
            last = float(cam.get("last_frame_ts") or 0.0)
            vivo = bool(last > 0) and (now - last) <= self._TAP_SIN_FRAMES_S
            try:
                svc.set_tap_activo(cid, vivo)
            except Exception:  # noqa: BLE001 — nunca rompe el estado
                continue

    def _hq_history_reconnect(self, camera_id):
        """Propaga la reconexión de captura a la fuente histórica (AC02/C)."""
        svc = getattr(self, "hq_history_service", None)
        if svc is None:
            return
        try:
            svc.notify_reconnect(str(camera_id))
        except Exception:  # noqa: BLE001 — nunca rompe la captura
            return

    def _hq_history_ingest_frame(self, camera_id, frame, ts):
        """Alimenta el búfer JPEG histórico con un frame de la conexión ya abierta.

        Sólo actúa en cámaras con fuente histórica JPEG (HTTP MJPEG). No abre
        ninguna conexión nueva ni toca cámaras RTSP (que usan tap comprimido).
        """
        svc = getattr(self, "hq_history_service", None)
        if svc is None:
            return
        srcs = getattr(svc, "jpeg_sources", None)
        if not srcs:
            return
        src = srcs.get(str(camera_id))
        if src is None:
            return
        try:
            if not src.rate_ok(ts):
                return
            import cv2
            q = int(getattr(self._capture_cfg(), "retro_jpeg_q", 92) or 92)
            ok, buf = cv2.imencode(".jpg", frame,
                                   [cv2.IMWRITE_JPEG_QUALITY, q])
            if not ok:
                return
            # V4.10 (AC01/A): el capturador usa cv2.VideoCapture, que DECODIFICA
            # el MJPEG a ndarray; los bytes originales del bridge NO están
            # accesibles por esa vía. Por tanto estos bytes son RECODIFICADOS:
            # se etiqueta como tal (nunca "native_source_jpeg") y se documenta
            # el motivo. La incertidumbre temporal se MIDE en la fuente
            # (None aquí = derivar del intervalo real; nunca 0.5 fijo).
            svc.ingest_jpeg(str(camera_id), buf.tobytes(), float(ts),
                            clock_domain="capture",
                            clock_uncertainty_s=None,
                            reencoded=True,
                            jpeg_source_kind="reencoded_ndarray_jpeg")
        except Exception:  # noqa: BLE001 — nunca rompe la captura
            return

    def _hq_history_sub_jpeg(self, camera_id, ts):
        """JPEG reciente del substream más cercano a `ts` (calibración geom.)."""
        rt = self._runtime_for(str(camera_id))
        if rt is None or getattr(rt, "buffer", None) is None:
            return None
        try:
            fs = rt.buffer.frames_between(float(ts) - 1.0, float(ts) + 1.0)
            if not fs:
                return None
            best = min(fs, key=lambda f: abs(
                float(getattr(f, "frame_ts", 0.0) or 0.0) - float(ts)))
            return getattr(best, "jpeg", None)
        except Exception:  # noqa: BLE001
            return None

    def _hq_history_analyzer_crop(self, img):
        """Analizador para RECORTES de región (V4.12).

        `_analizar_region_nativa` recorta la zona del pase a resolución nativa:
        pasarle el detector del frame completo (1280) la ampliaba sin ganar
        nada y costaba ~4x por cada ventana. Con `crop_det_size` (640) la cara
        del recorte queda igual de visible y el coste baja.
        """
        ds = 640
        try:
            ds = int(getattr(self._capture_cfg(), "crop_det_size", 640) or 640)
        except Exception:  # noqa: BLE001 — sin config se usa el valor seguro
            ds = 640
        return StreamRunner._hq_history_detect(self, img, ds)

    def _hq_history_analyzer(self, img):
        """Analizador REAL (modelo compartido del worker) para frames del main.

        Devuelve un resultado TIPADO (dict con ``status``) que distingue
        "sin caras" de un fallo de integración. V4.9 hacía
        ``int(getattr(w, "det_size_high", 1280))`` con ``det_size_high``
        = ``(1280, 1280)`` -> TypeError, atrapado por ``except Exception:
        return []``: el detector NUNCA se ejecutaba y toda imagen parecía vacía.
        """
        w = getattr(self, "inference_worker", None)
        # V4.12: tamaño PROPIO de la ventana HQ (no depende de `det_size_high`
        # del worker, que puede bajar para la pasada alta del stream).
        ds = int(getattr(self, "_hq_hist_det_size", 0) or 0) or (
            getattr(w, "det_size_high", 1280) if w is not None else 1280)
        # Llamada por la clase: los dobles de prueba del runner son objetos
        # ligeros (`SimpleNamespace`) con `inference_worker` y nada más.
        return StreamRunner._hq_history_detect(self, img, ds or 1280)

    def _hq_history_detect(self, img, det_size):
        """Detección de la ventana histórica con resultado TIPADO."""
        from motor.core.hq_history import (
            DETECTOR_INTERNAL_ERROR, DETECTOR_INVALID_CONFIG,
            DETECTOR_INVALID_FRAME, DETECTOR_OK_EMPTY, DETECTOR_OK_FACES,
            DETECTOR_TIMEOUT, DETECTOR_UNAVAILABLE, InvalidDetectorSize,
            detector_outcome, detector_size_scalar)
        t0 = time.time()
        w = getattr(self, "inference_worker", None)
        if w is None:
            return detector_outcome(status=DETECTOR_UNAVAILABLE,
                                    error="sin inference_worker")
        if img is None or not hasattr(img, "shape"):
            return detector_outcome(status=DETECTOR_INVALID_FRAME,
                                    error="frame_invalido")
        try:
            ds = detector_size_scalar(det_size or 1280)
        except InvalidDetectorSize as exc:
            return detector_outcome(status=DETECTOR_INVALID_CONFIG,
                                    error=str(exc),
                                    elapsed_s=time.time() - t0)
        try:
            faces = w._analyze_generic(img, ds, 0.3)
        except InvalidDetectorSize as exc:
            return detector_outcome(status=DETECTOR_INVALID_CONFIG,
                                    error=str(exc), det_size=(ds, ds),
                                    elapsed_s=time.time() - t0)
        except TimeoutError as exc:
            return detector_outcome(status=DETECTOR_TIMEOUT, error=str(exc),
                                    det_size=(ds, ds),
                                    elapsed_s=time.time() - t0)
        except Exception as exc:  # noqa: BLE001
            return detector_outcome(
                status=DETECTOR_INTERNAL_ERROR,
                error=f"{type(exc).__name__}: {exc}",
                det_size=(ds, ds), elapsed_s=time.time() - t0)
        faces_list = list(faces or [])
        return detector_outcome(
            faces=faces_list,
            status=(DETECTOR_OK_FACES if faces_list else DETECTOR_OK_EMPTY),
            det_size=(ds, ds), elapsed_s=time.time() - t0)

    def _native_scale_for(self, camera_id):
        """Factor stream analizado -> principal (ancho main/ancho stream).

        Los umbrales de identidad (40/96 px) son de la época del stream
        principal; con el análisis en substream el bbox es más pequeño y hay
        que expresarlo en px equivalentes del principal. Sin dato verificado:
        1.0 (no se inventa escala).
        """
        cid = str(camera_id or "")
        for rt in (getattr(self, "runtimes", ()) or ()):
            try:
                spec = getattr(rt, "spec", None)
                cam = str(getattr(spec, "camera_id", "") or "")
            except Exception:  # noqa: BLE001
                continue
            if cam != cid:
                continue
            eff = getattr(getattr(rt, "worker", None), "stream_effective", None)
            if not isinstance(eff, dict):
                return 1.0
            try:
                mw = float(eff.get("main_width") or 0.0)
                sw = float(eff.get("width") or 0.0)
            except (TypeError, ValueError):
                return 1.0
            if mw > 0.0 and sw > 0.0 and mw != sw:
                return mw / sw
            return 1.0
        return 1.0

    def _hq_history_request(self, pass_req):
        """Callback del worker: admite una petición histórica inmutable."""
        svc = getattr(self, "hq_history_service", None)
        if svc is None:
            return {"admitted": False, "status": "rejected_sin_servicio"}
        if str(getattr(self, "mode", "authority")) != "authority":
            return {"admitted": False, "status": "rejected_modo"}
        try:
            return svc.submit(pass_req)
        except Exception as exc:  # noqa: BLE001
            return {"admitted": False,
                    "status": f"rejected_error:{type(exc).__name__}"}

    def _request_hq_for_presence(self, candidate) -> int:
        """V4.10 (AC11): pide HQ por PRESENCIA/región, sin cara previa.

        Una pista corporal (o un ROI de movimiento con señal plausible) basta
        para solicitar la ventana histórica del main. No depende de que el
        substream haya detectado una cara y no afirma que una ampliación sea
        píxel nativo. Devuelve cuántas solicitudes fueron admitidas.
        """
        if str(getattr(self, "mode", "authority")) != "authority":
            return 0
        if getattr(self, "hq_history_service", None) is None:
            return 0
        try:
            from motor.core.presence_hq import build_presence_hq_requests
        except Exception:  # noqa: BLE001
            return 0
        frame = None
        try:
            frame = self._buffer_for(candidate)
        except Exception:  # noqa: BLE001
            frame = None
        jpeg = getattr(frame, "jpeg", b"") or b""
        if not jpeg:
            return 0
        # Throttle por cámara: no inundar la cola histórica con una petición
        # por fotograma de una persona presente (AC12/operación real).
        try:
            interval = float(os.environ.get(
                "RF_HQ_PRESENCE_MIN_INTERVAL_S") or 2.0)
        except (TypeError, ValueError):
            interval = 2.0
        cid = str(getattr(candidate, "camera_id", "") or "")
        now_mono = time.monotonic()
        last_map = getattr(self, "_hq_presence_last_mono", None)
        if not isinstance(last_map, dict):
            last_map = self._hq_presence_last_mono = {}
        counts = getattr(self, "_hq_presence_counts", None)
        if interval > 0.0 and cid and (
                now_mono - float(last_map.get(cid, 0.0) or 0.0)) < interval:
            if isinstance(counts, dict):
                counts["throttled"] = int(counts.get("throttled", 0)) + 1
            return 0
        if cid:
            last_map[cid] = now_mono
        orig = getattr(frame, "original_size", None)
        ref_size = None
        if orig:
            try:
                ref_size = (int(orig[0]), int(orig[1]))
            except (TypeError, ValueError, IndexError):
                ref_size = None
        try:
            plans = build_presence_hq_requests(
                candidate, jpeg=jpeg, ref_size=ref_size,
                request_wall=time.time())
        except Exception:  # noqa: BLE001
            plans = []
        counts = getattr(self, "_hq_presence_counts", None)
        if not isinstance(counts, dict):
            counts = self._hq_presence_counts = {
                "requests": 0, "admitted": 0, "rejected": 0}
        admitted_n = 0
        for plan in plans:
            counts["requests"] = int(counts.get("requests", 0)) + 1
            try:
                res = self._hq_history_request(plan.request)
            except Exception:  # noqa: BLE001
                res = None
            ok = False
            if isinstance(res, dict):
                status = str(res.get("status") or "")
                ok = (res.get("admitted") is not False
                      and status in ("queued", "extended", "deduplicated"))
            if ok:
                admitted_n += 1
                counts["admitted"] = int(counts.get("admitted", 0)) + 1
            else:
                counts["rejected"] = int(counts.get("rejected", 0)) + 1
        return admitted_n

    def _on_hq_history_resolved(self, pass_req, history_frame,
                                _dedupe_key: str | None = None) -> None:
        """Entrega membresía hq_confirm histórica; compatible con K=1.

        El resultado de un lote puede traer varios originales diversos de la
        MISMA pista. Cada uno se entrega como candidato independiente con su
        propia clave de transporte; la deduplicación final de identidad sigue
        en el escritor. ``recovery_members``=() conserva el camino antiguo.
        """
        members = tuple(getattr(history_frame, "recovery_members", ()) or ())
        if members and _dedupe_key is None:
            rid0 = str(getattr(pass_req, "request_id", "") or "")
            settled = getattr(self, "_hq_history_settled", None)
            if not isinstance(settled, dict):
                settled = self._hq_history_settled = {}
            if settled.get(rid0) is True:
                # Ya confirmado: una reentrega del mismo lote no se reprocesa.
                return
            # Un intento anterior con NACK se puede reenviar: se reabre.
            settled.pop(rid0, None)
            seen = getattr(self, "_hq_history_seen", None)
            if not isinstance(seen, dict):
                seen = self._hq_history_seen = {}
            # 1) Registrar TODOS los miembros esperados ANTES de entregar:
            #    así un ACK temprano nunca cierra el lote antes de tiempo.
            pending_members = []
            deliverable = 0
            for i, member in enumerate(members):
                if not isinstance(member, dict):
                    continue
                jpeg_m = member.get("jpeg") or b""
                if not jpeg_m:
                    continue
                deliverable += 1
                key_m = f"{rid0}:{member.get('sha256') or i}"
                if key_m in seen:
                    continue
                pending_members.append((i, member, jpeg_m, key_m))
            if pending_members:
                b = getattr(self, "_hq_history_batches", None)
                if b is None:
                    b = self._hq_history_batches = {}
                batch = b.setdefault(rid0, {})
                for _i, _m, _j, key_m in pending_members:
                    batch[key_m] = None
                # 2) Entregar cada miembro; un fallo de entrega es NACK del
                #    padre (sin ACK previo) y no bloquea a los restantes.
                for i, member, jpeg_m, key_m in pending_members:
                    try:
                        hist_m = dataclasses.replace(
                            history_frame,
                            jpeg=jpeg_m,
                            capture_ts=float(member.get("capture_ts")
                                            or history_frame.capture_ts),
                            sha256=str(member.get("sha256")
                                      or history_frame.sha256),
                            crop_roi=(tuple(member.get("crop_roi") or ())
                                      or history_frame.crop_roi),
                            crop_px=(tuple(member.get("crop_px") or ())
                                     or history_frame.crop_px),
                            face_bbox=(tuple(member.get("face_bbox") or ())
                                       or history_frame.face_bbox),
                            source_size=(tuple(member.get("source_size") or ())
                                         or history_frame.source_size),
                            pts=(member.get("pts")
                                 if member.get("pts") is not None
                                 else history_frame.pts),
                            clock_uncertainty_s=(
                                member.get("clock_uncertainty_s")
                                if member.get("clock_uncertainty_s") is not None
                                else history_frame.clock_uncertainty_s),
                            packet_seq=(member.get("packet_seq")
                                        if member.get("packet_seq") is not None
                                        else history_frame.packet_seq),
                            keyframe_seq=(member.get("keyframe_seq")
                                          if member.get("keyframe_seq") is not None
                                          else history_frame.keyframe_seq),
                            association=dict(member.get("association")
                                             or history_frame.association),
                            faces=tuple(member.get("faces")
                                        or history_frame.faces),
                            score=float(member.get("score")
                                        or history_frame.score),
                            recovery_members=(),
                        )
                        self._on_hq_history_resolved(pass_req, hist_m, key_m)
                    except Exception:  # noqa: BLE001
                        self._on_hq_delivery(rid0, False, "member_error",
                                             member_id=key_m)
                        continue
                    # Si el miembro no fue aceptado ni reportó NACK explícito,
                    # se registra un fallo visible para el lote.
                    batch_now = (getattr(self, "_hq_history_batches", None)
                                 or {}).get(rid0)
                    if (key_m not in seen and isinstance(batch_now, dict)
                            and batch_now.get(key_m) is None):
                        self._on_hq_delivery(rid0, False,
                                             "entrega_sin_resultado",
                                             member_id=key_m)
                return
            if deliverable:
                # Todos ya fueron entregados en un intento previo (p. ej. la
                # petición se reintenta): sus ACK de worker llegan aparte.
                return
            # Ningún miembro traía JPEG: se conserva el candidato base para no
            # convertir un problema de lote en pérdida silenciosa.
        cid = str(getattr(pass_req, "camera_id", ""))
        rt = self._runtime_for(cid)
        if rt is None:
            self._hq_history_counts["other"] = int(
                getattr(self, "_hq_history_counts", {}).get("other", 0)) + 1
            return
        jpeg = getattr(history_frame, "jpeg", b"") or b""
        if not jpeg:
            self._hq_history_counts["other"] = int(
                getattr(self, "_hq_history_counts", {}).get("other", 0)) + 1
            return
        rid = str(getattr(pass_req, "request_id", "") or "")
        seen_key = _dedupe_key or rid
        # Un único candidato final por pase (idempotente por request_id).
        # V4.10 (D05): NO se marca `seen` hasta conocer que el supervisor ACEPTÓ
        # el candidato. V4.9 lo marcaba antes de submit(), por lo que un rechazo
        # del broker perdía definitivamente el pase (contador delivered ficticio
        # y frame fijado). Ahora un rechazo libera el pin y permite reintento.
        seen = getattr(self, "_hq_history_seen", None)
        if seen is None:
            seen = self._hq_history_seen = {}
        if seen_key in seen:
            self._hq_history_counts["other"] = int(
                self._hq_history_counts.get("other", 0)) + 1
            return
        self._hq_history_seq = int(getattr(self, "_hq_history_seq", 0)) + 1
        idx = 2_000_000 + self._hq_history_seq
        ts = float(getattr(history_frame, "capture_ts", time.time())
                   or time.time())
        try:
            rt.buffer.push(idx, ts, jpeg, quality=0.0, motion_ratio=0.0)
            rt.buffer.pin(idx)
        except Exception:  # noqa: BLE001
            self._hq_history_counts["other"] = int(
                self._hq_history_counts.get("other", 0)) + 1
            return
        candidate_id = f"hqhist-{cid}-{self._hq_history_seq}"
        try:
            hist = history_frame.to_dict()
        except Exception:  # noqa: BLE001
            hist = {}
        # V4.10: se conserva el event_id ORIGINAL para la coherencia de
        # procedencia con la sesión de identidad; el broker exime a los
        # candidatos históricos del rechazo por evento ya terminal.
        hq_confirm = dict(hist)
        hq_confirm.update({
            "source_kind": "hq_history",
            "hq_active": True,
            "camera_id": cid,
            "local_id": int(getattr(pass_req, "local_id", 0) or 0),
            "event_id": str(getattr(pass_req, "event_id", "") or ""),
            "session_key": str(getattr(pass_req, "session_key", "") or ""),
            "track_id": str(getattr(pass_req, "track_id", "") or ""),
            "request_id": rid,
            **({"recovery_member_id": _dedupe_key} if _dedupe_key else {}),
            "frame_id": candidate_id,
            "frame_idx": idx,
            "frame_sha256": str(getattr(history_frame, "sha256", "") or ""),
            "frame_bytes": len(jpeg),
            "ts": ts,
            "capture_ts": ts,
            "bbox": (list(pass_req.roi_norm) if pass_req.roi_norm else None),
            "ref_size": ([int(v) for v in
                          getattr(history_frame, "source_size", ())][:2]
                         or None),
        })
        cand = FrameCandidate(
            candidate_id=candidate_id,
            event_id=str(getattr(pass_req, "event_id", "") or ""),
            local_id=int(getattr(pass_req, "local_id", 0) or 0),
            camera_id=cid,
            frame_idx=idx,
            frame_ts=ts,
            bucket_idx=0,
            quality=0.0,
            motion_ratio=0.0,
            priority=(2 if getattr(self, "broker_v2", False)
                      else int(CandidatePriority.QUALITY_IMPROVEMENT)),
            keep_evidence=False,
            reasons=("hq", "hq_confirm"),
            roi=(tuple(history_frame.crop_roi)
                 if getattr(history_frame, "crop_roi", None) else None),
            source="hq_confirm",
            hq_context=hq_confirm,
        )
        # Una entrega que falla en el broker se contabiliza aparte y NO se
        # marca como entregada (no se pierde el pase; se permite reintento).
        self._hq_history_counts["attempted"] = int(
            self._hq_history_counts.get("attempted", 0)) + 1
        try:
            res = self.supervisor.submit(rt.worker, cand)
            name = getattr(res, "value", str(res))
        except Exception:  # noqa: BLE001
            name = "error"
        if name == "accepted":
            seen[seen_key] = time.time()
            if len(seen) > 4096:
                try:
                    seen.pop(next(iter(seen)))
                except StopIteration:
                    pass
            self._hq_history_counts["delivered"] = int(
                self._hq_history_counts.get("delivered", 0)) + 1
            self._hq_history_counts["accepted"] = int(
                self._hq_history_counts.get("accepted", 0)) + 1
        else:
            self._hq_history_counts["rejected"] = int(
                self._hq_history_counts.get("rejected", 0)) + 1
            self._hq_history_counts["other"] = int(
                self._hq_history_counts.get("other", 0)) + 1
            try:
                rt.buffer.unpin(idx)
            except Exception:  # noqa: BLE001
                pass
            # AC08: NACK real si el broker no acepta el candidato. En un lote
            # se canaliza por miembro para no cerrar el padre antes de tiempo.
            if _dedupe_key:
                self._on_hq_delivery(rid, False, f"broker_{name}",
                                     member_id=_dedupe_key)
            else:
                fn = getattr(getattr(self, "hq_history_service", None),
                             "ack_request", None)
                if callable(fn):
                    try:
                        fn(rid, ok=False, reason=f"broker_{name}")
                    except Exception:  # noqa: BLE001
                        pass

    def _hq_mark_settled(self, request_id, ok: bool) -> None:
        settled = getattr(self, "_hq_history_settled", None)
        if not isinstance(settled, dict):
            settled = self._hq_history_settled = {}
        settled[str(request_id)] = bool(ok)
        while len(settled) > 4096:
            try:
                settled.pop(next(iter(settled)))
            except StopIteration:
                break

    def _on_hq_delivery(self, request_id, ok, outcome, member_id=None) -> None:
        """ACK/NACK del worker al servicio histórico (AC08).

        En un lote solo se confirma la petición padre cuando TODOS sus miembros
        han terminado correctamente. Un fallo de miembro manda NACK de la
        petición padre (sin ACK previo), de modo que el transporte reintenta
        sin dejar la petición «already_acked» a medias. Una petición ya cerrada
        no vuelve a confirmarse (un éxito tardío tras NACK no emite ACK).
        """
        svc = getattr(self, "hq_history_service", None)
        fn = getattr(svc, "ack_request", None) if svc is not None else None
        rid = str(request_id)
        settled = getattr(self, "_hq_history_settled", None)
        if not isinstance(settled, dict):
            settled = self._hq_history_settled = {}
        if member_id:
            if rid in settled:
                # Ya cerrado (ACK o NACK): un reporte tardío no cambia nada.
                return
            batches = getattr(self, "_hq_history_batches", None)
            if not isinstance(batches, dict):
                batches = self._hq_history_batches = {}
            batch = batches.get(rid)
            if not isinstance(batch, dict):
                batch = batches[rid] = {}
            batch[str(member_id)] = bool(ok)
            if any(v is False for v in batch.values()):
                batches.pop(rid, None)
                self._hq_mark_settled(rid, False)
                # El reintento del transporte debe poder re-entregar miembros.
                seen = getattr(self, "_hq_history_seen", None)
                if isinstance(seen, dict):
                    for k in [k for k in seen
                              if str(k).startswith(rid + ":")]:
                        seen.pop(k, None)
                if callable(fn):
                    try:
                        fn(request_id, ok=False, reason=str(outcome or ""))
                    except Exception:  # noqa: BLE001
                        pass
                return
            if batch and all(v is True for v in batch.values()):
                batches.pop(rid, None)
                self._hq_mark_settled(rid, True)
                if callable(fn):
                    try:
                        fn(request_id, ok=True, reason=str(outcome or ""))
                    except Exception:  # noqa: BLE001
                        pass
            return
        if rid in settled:
            return
        self._hq_mark_settled(rid, bool(ok))
        if callable(fn):
            try:
                fn(request_id, ok=bool(ok), reason=str(outcome or ""))
            except Exception:  # noqa: BLE001
                pass

    def _iniciar_retro_taps(self, specs) -> None:
        """Conecta la fuente REAL de paquetes comprimidos (ffmpeg demux).

        V4/S09: política global única en todo el inventario (sin pilotos ni
        listas). Se conserva `RF_F4_RETRO_CAMERAS` solo como compatibilidad
        explícita en pruebas; producción usa lista vacía = todas.
        """
        svc = getattr(self, "retro_service", None)
        if svc is None:
            return
        hist = getattr(self, "hq_history_service", None)
        if hist is not None:
            # V4.9: se comparte el búfer/tap del servicio HQ histórico; NUNCA
            # se abre un segundo FFmpegPacketTap sobre la misma cámara y el
            # tope RF_F4_RETRO_MAX_TAPS no aplica a la captura HQ histórica.
            try:
                svc.buffers = hist.buffers
            except Exception:  # noqa: BLE001
                pass
            if svc.decoder is None:
                try:
                    _max_dec = max(1, int(os.environ.get(
                        "RF_F4_RETRO_MAX_DECODE") or 2))
                except (TypeError, ValueError):
                    _max_dec = 2
                try:
                    _to = max(1.0, float(os.environ.get(
                        "RF_F4_RETRO_DECODE_TIMEOUT_S") or 30.0))
                except (TypeError, ValueError):
                    _to = 30.0
                sem = getattr(self, "_retro_decode_sem", None)
                if sem is None:
                    sem = self._retro_decode_sem = \
                        threading.BoundedSemaphore(_max_dec)

                def _decode_limitado(pkg, t0, t1, _t=_to, _sem=sem):
                    if not _sem.acquire(timeout=max(5.0, _t)):
                        return None
                    try:
                        from motor.core.hq_frame_provider import \
                            decodificar_ventana_ffmpeg
                        return decodificar_ventana_ffmpeg(
                            pkg, t0, t1, timeout_s=_t)
                    finally:
                        _sem.release()

                svc.decoder = _decode_limitado
            return
        if not (getattr(svc, "global_activo", False)
                or getattr(svc, "camaras_activas", None)):
            return
        try:
            from motor.core.hq_capture import is_main, main_url
            from motor.core.hq_frame_provider import (FFmpegPacketTap,
                                                       decodificar_ventana_ffmpeg)
        except Exception:  # noqa: BLE001
            return
        # V4.3/T09(a): presupuesto global de decodificaciones simultáneas
        # (máx RF_F4_RETRO_MAX_DECODE, default 2) y tope global de taps
        # (RF_F4_RETRO_MAX_TAPS, 0=sin tope para tests; 2 en units). Los taps
        # son procesos ffmpeg demux (copia, sin decode) y una caída suya jamás
        # toca la captura ordinaria.
        try:
            _max_dec = max(1, int(os.environ.get(
                "RF_F4_RETRO_MAX_DECODE") or 2))
        except (TypeError, ValueError):
            _max_dec = 2
        try:
            _max_taps = max(0, int(os.environ.get(
                "RF_F4_RETRO_MAX_TAPS") or 0))
        except (TypeError, ValueError):
            _max_taps = 0
        if svc.decoder is None:
            # F4B-FIX5: timeout de decode configurable (por defecto 30 s). Bajo
            # carga CRÍTICA (PSI alto) el tiempo de pared de un decode corto
            # puede superar ampliamente el de CPU.
            try:
                _to = float(os.environ.get("RF_F4_RETRO_DECODE_TIMEOUT_S")
                            or 30.0)
            except (TypeError, ValueError):
                _to = 30.0
            _to = max(1.0, _to)
            if not hasattr(self, "_retro_decode_sem"):
                self._retro_decode_sem = threading.BoundedSemaphore(_max_dec)

            def _decode_limitado(pkg, t0, t1, _t=_to,
                                 _sem=self._retro_decode_sem):
                if not _sem.acquire(timeout=max(5.0, _t)):
                    return None
                try:
                    return decodificar_ventana_ffmpeg(
                        pkg, t0, t1, timeout_s=_t)
                finally:
                    _sem.release()

            svc.decoder = _decode_limitado
        activas = set(svc.camaras_activas)
        global_retro = bool(getattr(svc, "global_activo", False))
        candidatos = []
        for spec in specs or []:
            cid = str(getattr(spec, "camera_id", ""))
            if not cid:
                continue
            if not global_retro and cid not in activas:
                continue
            if cid in getattr(self, "_retro_taps", {}):
                continue
            candidatos.append(spec)
        if _max_taps and len(candidatos) > _max_taps:
            # Reparto global por turnos horarios (misma regla para todas las
            # cámaras, sin listas): se rotan los taps del presupuesto.
            candidatos.sort(key=lambda sp: str(getattr(sp, "camera_id", "")))
            n = len(candidatos)
            inicio = int(time.time() // 3600) % n
            elegidos = [candidatos[(inicio + i) % n]
                        for i in range(_max_taps)]
            self._retro_taps_limited = int(len(candidatos) - len(elegidos))
            candidatos = elegidos
        for spec in candidatos:
            cid = str(getattr(spec, "camera_id", ""))
            if not cid:
                continue
            url = str(getattr(spec, "url", "") or "")
            if not url:
                continue
            if not is_main(url):
                url = main_url(url)
            if not url.lower().startswith("rtsp://"):
                continue

            def _on_packet(pkt, codec, params, cam=cid, _svc=svc):
                try:
                    _svc.registrar_paquete(cam, pkt, codec=codec,
                                           codec_params=params)
                except Exception:  # noqa: BLE001 — tap aislado por cámara
                    pass

            tap = FFmpegPacketTap(url, _on_packet, name=f"retro-{cid}")
            tap.start()
            self._retro_taps[cid] = tap

    def close_retro(self) -> None:
        for tap in list(getattr(self, "_retro_taps", {}).values()):
            try:
                tap.stop()
            except Exception:  # noqa: BLE001
                pass
        self._retro_taps = {}
        svc = getattr(self, "retro_service", None)
        if svc is not None:
            try:
                svc.close()
            except Exception:  # noqa: BLE001
                pass
        # Liberar reservas de candidatas retro pendientes de liberación.
        mapa = getattr(self, "_retro_cand_reserved", None)
        if mapa and getattr(self, "resource_budget", None) is not None:
            for n in list(mapa.values()):
                try:
                    self.resource_budget.liberar(
                        self._retro_cand_owner, "candidates", int(n or 0))
                except Exception:  # noqa: BLE001
                    pass
            mapa.clear()

    # -- construcción ---------------------------------------------------

    @staticmethod
    def _spec_con_substream(spec: CameraSpec) -> CameraSpec:
        """Aplica la política global de análisis sobre substream a una cámara.

        Si la URL permite derivar el substream, se usa para análisis. Si no, se
        conserva la URL original y se registra el motivo (degradación por
        fuente, nunca lista de cámaras).
        """
        from motor.core.hq_capture import substream_url

        original = getattr(spec, "url", "")
        ladder = candidate_ladder(original)
        url, motivo = substream_url(original)
        if url and url != spec.url:
            return replace(spec, url=url,
                           stream_motion_note=str(motivo or ""),
                           analysis_fallback_url=spec.url,
                           analysis_candidates=ladder)
        if motivo and motivo != getattr(spec, "stream_motion_note", ""):
            return replace(spec, stream_motion_note=str(motivo),
                           analysis_candidates=ladder)
        return replace(spec, analysis_candidates=ladder)

    def _gov_second_token(self, now: float | None = None) -> bool:
        """Consume 1 token del presupuesto global de mejoras (2º candidato)."""
        if self._gov_second_rate <= 0:
            return False
        now = time.monotonic() if now is None else float(now)
        dt = max(0.0, now - self._gov_second_last)
        self._gov_second_last = now
        self._gov_second_tokens = min(
            self._gov_second_burst,
            self._gov_second_tokens + dt * self._gov_second_rate)
        if self._gov_second_tokens >= 1.0:
            self._gov_second_tokens -= 1.0
            return True
        return False

    def _gov_permite_segundo(self, candidate, now: float | None = None) -> bool:
        """¿Se concede la mejora del segundo candidato de este evento?

        Máximo 1 por evento (independiente de la prioridad) y tasa global
        acotada por token bucket. Las primeras capturas no pasan por aquí.
        """
        ev = str(getattr(candidate, "event_id", "") or "")
        if ev and ev in self._gov_second_granted:
            self._gov_second_duplicate_blocked = int(
                getattr(self, "_gov_second_duplicate_blocked", 0)) + 1
            return False
        if not self._gov_second_token(now):
            self._gov_second_rate_limited = int(
                getattr(self, "_gov_second_rate_limited", 0)) + 1
            return False
        if ev:
            self._gov_second_granted[ev] = time.monotonic() if now is None else float(now)
            if len(self._gov_second_granted) > 4096:
                try:
                    self._gov_second_granted.pop(
                        next(iter(self._gov_second_granted)))
                except KeyError:
                    pass
        self._gov_second_allowed = int(
            getattr(self, "_gov_second_allowed", 0)) + 1
        return True

    def _hq_first_token(self, now: float | None = None) -> bool:
        """Consume 1 token del presupuesto global de HQ de primer candidato."""
        if self._hq_first_rate <= 0:
            return False
        now = time.monotonic() if now is None else float(now)
        dt = max(0.0, now - self._hq_first_last)
        self._hq_first_last = now
        self._hq_first_tokens = min(
            self._hq_first_burst,
            self._hq_first_tokens + dt * self._hq_first_rate)
        if self._hq_first_tokens >= 1.0:
            self._hq_first_tokens -= 1.0
            return True
        return False

    def _capture_cfg(self):
        """Config del `.env` para la captura (perezosa, una vez por proceso)."""
        cfg = getattr(self, "_cap_cfg", None)
        if cfg is None:
            from motor.core.config import Config

            cfg = Config.from_env(self.project_root)
            self._cap_cfg = cfg
        return cfg

    def _analysis_eff_fps(self, spec) -> float:
        """FPS efectivo de ANÁLISIS de una cámara (V4.12).

        `spec.fps` es el nominal de la cámara; `max_fps` (RF_STREAM_MAX_FPS) y
        `capture_max_fps` (RF_STREAM_CAPTURE_MAX_FPS) recortan lo que de
        verdad se decodifica. La ventana de movimiento se expresa en segundos
        (`segundos_analizar`), así que su buffer se construye con el fps REAL:
        alimentar a 4 fps un detector de 8 fps duplicaría la ventana de "2 s" y
        retrasaría el disparo.
        """
        try:
            fps = float(getattr(spec, "fps", 0) or 0)
        except (TypeError, ValueError):
            fps = 0.0
        topes = [float(self.max_fps or 0.0), float(self.capture_max_fps or 0.0)]
        for tope in topes:
            if tope > 0:
                fps = min(fps, tope) if fps > 0 else tope
        return max(1.0, fps)

    def _build_runtime(self, spec: CameraSpec) -> CameraRuntime:
        from motor.core.motion import MotionConfig, MotionDetector

        buffer = StreamRingBuffer(
            max_seconds=self.buffer_seconds,
            max_bytes=self.buffer_max_mb * 1024 * 1024,
        )
        selector = CandidateSelector(SelectorConfig(
            min_gap_ms=self.selector_min_gap_ms,
            burst_ms=self.selector_burst_ms,
            priority_v2=getattr(self, "broker_v2", False)))
        # La ventana de movimiento debe usar el fps REAL de procesado, no el
        # fps nominal de la cámara: con `fps=15` y `max_fps=8` la ventana de
        # 3 s abarcaba 5,6 s y exigía 36 fotogramas con movimiento (~4,5 s).
        eff_fps = self._analysis_eff_fps(spec)
        motion = MotionDetector(MotionConfig(
            segundos_analizar=spec.segundos_analizar,
            porcentaje_mov=spec.porcentaje_mov,
            dontCare=spec.dontCare,
            fps=int(round(eff_fps)),
            sensibilidad=max(1, spec.sensibilidad),
            threshold=spec.threshold if spec.threshold is not None else 21,
            blur=spec.blur if spec.blur is not None else 21,
            dilate=spec.dilate if spec.dilate is not None else 2,
        ))

        tracker = self._build_crossing_tracker(spec)
        # spec 50, Fase 1: calidad JPEG de candidatos y puntuación de calidad
        # por fotograma (activa las «mejoras de calidad» del selector: se
        # publica el mejor fotograma del cubo, no solo el primero).
        cap_cfg = self._capture_cfg()
        cand_q = int(getattr(cap_cfg, "stream_cand_jpeg_q", 0) or 0)
        quality_fn = None
        if bool(getattr(cap_cfg, "stream_quality_selector", True)):
            try:
                from motor.core.frame_quality import FrameQualityScorer

                _scorer = FrameQualityScorer()
                quality_fn = lambda frame, _s=_scorer: float(
                    _s.score(frame).score)  # noqa: E731
            except Exception:  # noqa: BLE001 — sin cv2 se sigue con calidad 0
                quality_fn = None
        holder: dict[str, CameraWorker] = {}
        prof = self.stage_profiler
        prof_on = bool(prof is not None and getattr(prof, "enabled", False))
        kwargs_worker = {}
        scw = None
        orig_default_encoder = None
        if prof_on:
            def _resize_perfilada(frame, _scale=self.resize, _prof=prof):
                import cv2

                t_wall = time.perf_counter()
                t_cpu = cpu_now()
                try:
                    return cv2.resize(frame, None, fx=_scale, fy=_scale)
                finally:
                    _prof.add("resize", time.perf_counter() - t_wall,
                              cpu_now() - t_cpu)

            kwargs_worker["resize"] = _resize_perfilada
            # V4/S11: el perfilado de movimiento se aplica DESPUÉS de construir
            # el worker; así mide también el detector adaptativo (antes el
            # proxy quedaba como `base` del adaptativo y no ejecutaba process).
            kwargs_worker["buffer"] = _BufferPerfilado(buffer, prof)
            try:
                import motor.stream_camera_worker as _scw

                scw = _scw
                orig_default_encoder = scw._default_encoder

                def _encoder_perfilado(q=80, _orig=orig_default_encoder,
                                       _prof=prof):
                    return _wrap_perfil(_prof, "jpeg_encode", _orig(q))

                scw._default_encoder = _encoder_perfilado
            except Exception:  # noqa: BLE001 — sin perfilado no se rompe nada
                scw = None
                orig_default_encoder = None
        fallback_url = getattr(spec, "analysis_fallback_url", "") or None
        # V4.3/T05: con escalera en el hijo de captura, el fallback ciego del
        # worker (15 s sin frames) competía con la sonda de la escalera y caía
        # a main antes de tiempo (cam19). La escalera ya cae por sí sola al
        # principal y revalida ante fallos; se desactiva el fallback antiguo.
        if getattr(spec, "analysis_candidates", None):
            fallback_url = None
        try:
            worker = CameraWorker(
                local_id=spec.local_id,
                camera_id=spec.camera_id,
                url=spec.url,
                buffer=kwargs_worker.get("buffer", buffer),
                selector=selector,
                on_candidate=lambda c: self._on_candidate(holder["w"], c),
                on_event_closed=lambda e: self._on_event_closed(holder["w"], e),
                motion_detector=motion,
                resize=kwargs_worker.get("resize"),
                resize_scale=self.resize,
                fps=int(round(eff_fps)),
                early_motion_trigger=self.early_motion_trigger,
                max_event_s=self.max_event_s,
                crossing_tracker=tracker,
                capture_factory=self._make_capture_factory(spec),
                buffer_fps=self.buffer_fps,
                candidate_jpeg_quality=cand_q,
                quality_fn=quality_fn,
                # V4/S11: integración efectiva del governor F2 en el worker de
                # captura (el muestreo de seguridad y el trabajo opcional deben
                # consultar el estado real del proceso, no un fallback abierto).
                governor=getattr(self, "resource_governor", None),
                fallback_url=fallback_url,
                motion_rescale_ref=(
                    (960, 540)
                    if (getattr(spec, "analysis_fallback_url", "")
                        and self._motion_substream_enabled)
                    else None),
                on_stream_resolved=self._note_stream_resolved,
                on_crossing=(
                    (lambda evs, frame, ts, cam=spec.camera_id:
                     self._on_crossings(cam, evs, frame, ts))
                    if tracker is not None else None),
            )
            # V4.10 (D02): alimenta el búfer histórico JPEG de fuentes MJPEG
            # reutilizando ESTA conexión (sin abrir una segunda).
            worker.on_frame_raw = lambda frame, _ts, _cam=spec.camera_id: \
                self._hq_history_ingest_frame(_cam, frame, _ts)
            # V4.10 (AC02/C): la reconexión real de captura abre nueva época en
            # la fuente histórica (no se mezclan épocas en un snapshot).
            worker.on_capture_reconnect = lambda _n=0, _cam=spec.camera_id: \
                self._hq_history_reconnect(_cam)
            if prof_on:
                worker.motion = _MotionPerfilado(worker.motion, prof)
        finally:
            if scw is not None and orig_default_encoder is not None:
                try:
                    scw._default_encoder = orig_default_encoder
                except Exception:  # noqa: BLE001
                    pass
        holder["w"] = worker
        return CameraRuntime(spec=spec, worker=worker, buffer=buffer,
                             crossing_tracker=tracker)

    def usa_captura_aislada(self, camera_id: str) -> bool:
        """¿Esta cámara se decodifica en un proceso hijo?"""
        if self.capture_backend == "isolated":
            return True
        if self.capture_backend == "thread":
            return False
        return str(camera_id) in self.isolated_cameras

    def _startup_offset(self, camera_id: str) -> float:
        """Retraso escalonado estable por cámara (0..startup_spread_s).

        Evita que un reinicio del servicio abra 11 RTSP en el mismo instante.
        Se deriva del id para que el reparto sea el mismo entre reinicios.
        """
        if self.startup_spread_s <= 0:
            return 0.0
        try:
            base = sum(ord(c) for c in str(camera_id))
        except TypeError:
            base = 0
        pasos = max(1, int(getattr(self, "total_cameras", 11) or 11))
        return round((base % pasos) * (self.startup_spread_s / pasos), 3)

    def _make_capture_factory(self, spec: CameraSpec) -> Callable:
        """Fábrica de capturadores de última-foto para UNA cámara.

        Se crea perezosamente aquí para no importar OpenCV en tests que sólo
        construyen el runner y consultan `status()` sin arrancar cámaras.
        """
        transport = "tcp" if self.capture_tcp else "udp"
        aislada = self.usa_captura_aislada(spec.camera_id)
        offset = self._startup_offset(spec.camera_id)
        perfil = spec.stream_profile()
        etiqueta = f"{perfil['channel']}/{perfil['subtype']}".strip("/")
        # V4.3/T04: resize + detección de movimiento en el proceso de captura.
        motion_cfg = None
        if aislada and _env_flag_int("RF_CAPTURE_MOTION_CHILD", 0):
            try:
                # V4.12: mismo fps efectivo que el análisis (incluye el tope de
                # decodificación capture_max_fps) para que la ventana del
                # detector de movimiento siga midiendo segundos reales.
                eff_fps = self._analysis_eff_fps(spec)
                motion_cfg = {
                    "segundos_analizar": int(spec.segundos_analizar),
                    "porcentaje_mov": int(spec.porcentaje_mov),
                    "dontCare": int(spec.dontCare),
                    "fps": int(round(eff_fps)),
                    "sensibilidad": max(1, int(spec.sensibilidad)),
                    "threshold": (int(spec.threshold)
                                  if spec.threshold is not None else 21),
                    "blur": int(spec.blur) if spec.blur is not None else 21,
                    "dilate": int(spec.dilate) if spec.dilate is not None else 2,
                    "scale": float(self.resize),
                    "stabilize_s": float(_env_flag_float(
                        "RF_MOTION_STABILIZE_S", 2.0)),
                    "publish_grace_s": float(_env_flag_float(
                        "RF_CAPTURE_MOTION_GRACE_S", 3.0)),
                    "keepalive_s": float(_env_flag_float(
                        "RF_CAPTURE_KEEPALIVE_S", 0.5)),
                    "rescale_ref": (
                        [960, 540]
                        if (getattr(spec, "analysis_fallback_url", "")
                            and self._motion_substream_enabled) else None),
                }
            except Exception:  # noqa: BLE001 — sin config se queda en-hilo
                motion_cfg = None

        ladder = (list(getattr(spec, "analysis_candidates", None) or [])
                  if self._motion_substream_enabled else None)

        def factory(url: str, open_ms: int, read_ms: int):
            from motor.stream_capture_metrics import CaptureMetrics

            metrics = CaptureMetrics(
                backend="isolated" if aislada else "thread",
                transport=transport, profile=etiqueta,
                decoder_threads=self.decoder_threads,
            )
            if aislada:
                from motor.stream_capture_isolated import IsolatedFrameCapture

                return IsolatedFrameCapture(
                    url, camera_id=spec.camera_id,
                    open_timeout_ms=open_ms, read_timeout_ms=read_ms,
                    rtsp_transport=transport, n_threads=self.decoder_threads,
                    max_read_fps=self.capture_max_fps,
                    stage_profiler=self.stage_profiler,
                    backoff_jitter=self.reconnect_jitter,
                    startup_delay_s=offset, metrics=metrics,
                    motion_cfg=motion_cfg,
                    analysis_candidates=(ladder if url == spec.url else None),
                )
            from motor.core.stream_capture import LatestFrameCapture

            return LatestFrameCapture(
                url, open_timeout_ms=open_ms, read_timeout_ms=read_ms,
                rtsp_transport=transport, n_threads=self.decoder_threads,
                max_read_fps=self.capture_max_fps,
                stage_profiler=self.stage_profiler,
                backoff_jitter=self.reconnect_jitter,
                startup_delay_s=offset, metrics=metrics,
            )

        return factory

    def _build_crossing_tracker(self, spec: CameraSpec):
        """Tracker de cruces de la cámara (None si no hay proveedor de líneas)."""
        if self.lines_provider is None:
            return None
        from motor.cruces import CrossingConfig

        try:
            lineas = list(self.lines_provider(spec.camera_id) or [])
        except Exception:  # noqa: BLE001 — sin BD: cámaras sin cruces, no caída
            lineas = []
        # Se crea tracker aunque no haya líneas: el refresco periódico recoge las
        # que se dibujen después en el panel sin reiniciar el servicio.
        try:
            cfg = CrossingConfig.from_env(self.project_root)
        except Exception:  # noqa: BLE001
            cfg = CrossingConfig()
        return CameraCrossingTracker(
            spec.camera_id, lineas, cfg,
            lines_provider=self.lines_provider,
            refresh_s=300.0,
        )

    # -- inferencia -----------------------------------------------------

    def _runtime_for(self, camera_id: str):
        for rt in self.runtimes:
            if rt.spec.camera_id == str(camera_id):
                return rt
        return None

    def _buffer_for(self, candidate):
        rt = self._runtime_for(candidate.camera_id)
        return rt.buffer.get(candidate.frame_idx) if rt is not None else None

    def _resolve_original_frame(self, local_id, camera_id, frame_id, frame_idx):
        """V4.7 B02: recupera el fotograma ORIGINAL del buffer de su camara.

        Fuente real para demostrar la correspondencia temporal del pase HQ: el
        fotograma debe seguir presente en el anillo (p. ej. pinned/retro) y se
        devuelve su huella sha256 y tamano para compararlos con el contexto.
        """
        try:
            import hashlib
            rt = self._runtime_for(str(camera_id))
            if rt is None or frame_idx is None:
                return {"ok": False}
            buf = getattr(rt, "buffer", None)
            if buf is None:
                return {"ok": False}
            fr = buf.get(int(frame_idx))
            if fr is None:
                return {"ok": False}
            jpeg = getattr(fr, "jpeg", b"") or b""
            if not jpeg:
                return {"ok": False}
            return {
                "ok": True,
                "sha256": hashlib.sha256(jpeg).hexdigest(),
                "size": len(jpeg),
                "ts": float(getattr(fr, "frame_ts", 0.0) or 0.0),
                "clock_domain": "captura",
            }
        except Exception:  # noqa: BLE001
            return {"ok": False}

    def _read_candidate_jpeg(self, candidate):
        """JPEG del candidato para la copia diferida (V4/S04).

        Se invoca fuera del lock del broker, mientras el pin del productor
        sigue vivo; devuelve bytes inmutables o ``None`` si el fotograma ya no
        está disponible (en ese caso no se difiere: no se inventa evidencia).
        """
        frame = self._buffer_for(candidate)
        if frame is None:
            return None
        jpeg = getattr(frame, "jpeg", None)
        return jpeg if jpeg else None

    def _release(self, candidate) -> None:
        rt = self._runtime_for(candidate.camera_id)
        if rt is not None:
            rt.worker.release_candidate(candidate)
        # V4/S09: liberar la reserva de candidatas del candidato retro.
        mapa = getattr(self, "_retro_cand_reserved", None)
        if mapa:
            n = mapa.pop(candidate.candidate_id, None)
            if n and getattr(self, "resource_budget", None) is not None:
                try:
                    self.resource_budget.liberar(
                        self._retro_cand_owner, "candidates", int(n or 0))
                except Exception:  # noqa: BLE001
                    pass

    def retro_registrar_paquete(self, camera_id: str, packet, **kw) -> dict:
        """Alimenta el búfer comprimido de una cámara (fuente inyectable F4B)."""
        svc = getattr(self, "retro_service", None)
        if svc is None:
            return {"ok": False, "motivo": "retro_desactivado"}
        try:
            return svc.registrar_paquete(camera_id, packet, **kw)
        except Exception as exc:  # noqa: BLE001 — nunca rompe la captura
            return {"ok": False, "motivo": f"error:{type(exc).__name__}"}

    def _retro_deliver(self, camera_id: str, frames, meta: dict) -> dict:
        """Vía ÚNICA de entrega confirmada de retro HQ (V4/S09).

        Codifica cada fotograma a JPEG, lo conserva en el almacén de la cámara
        (`StreamRingBuffer`) con pin (reserva transferida al candidato) y lo
        encola en el broker como `source="retro"`. El acuse solo cuenta lo
        aceptado, con bytes accesibles en el búfer; todo se ejecuta antes del
        `finally` de `solicitar()`, que libera las referencias del servicio.
        """
        rt = self._runtime_for(camera_id)
        if rt is None:
            return {"ok": False, "delivered": 0, "bytes": 0,
                    "bytes_accessible": False, "reserved": False,
                    "motivo": "camara_sin_runtime"}
        meta = dict(meta or {})
        try:
            import cv2
            import numpy as np
            q = int(getattr(self._capture_cfg(), "retro_jpeg_q", 92) or 92)
        except Exception:  # noqa: BLE001
            cv2 = np = None
            q = 92
        delivered = 0
        bytes_tot = 0
        delivered_ts: list[float] = []
        motivo = ""
        ref_size = meta.get("ref_size") or ()
        ref_size = tuple(int(v) for v in ref_size) if len(ref_size) >= 2 else ()
        roi = meta.get("roi")
        roi_t = tuple(float(v) for v in roi) if roi else None
        local_id = int(meta.get("local_id") or rt.spec.local_id or 1)
        event_key = str(meta.get("event_key") or f"retro-{camera_id}")
        frame_ref = str(meta.get("frame_ref") or event_key)
        track_idx = meta.get("frame_idx")
        for f in frames or []:
            if not isinstance(f, dict):
                continue
            img = f.get("frame")
            if img is None:
                continue
            if isinstance(img, (bytes, bytearray)):
                jpeg = bytes(img)
            else:
                if cv2 is None or np is None:
                    motivo = "sin_encoder"
                    continue
                try:
                    ok, buf = cv2.imencode(
                        ".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
                    jpeg = buf.tobytes() if ok else b""
                except Exception:  # noqa: BLE001
                    jpeg = b""
            if not jpeg:
                motivo = motivo or "encode_fallido"
                continue
            # Presupuesto de candidatas (F2) antes de conservar bytes.
            if getattr(self, "resource_budget", None) is not None:
                try:
                    r = self.resource_budget.reservar(
                        self._retro_cand_owner, "candidates", len(jpeg),
                        pid=os.getpid())
                except Exception:  # noqa: BLE001
                    r = {"ok": False, "motivo": "error_presupuesto"}
                if not r.get("ok"):
                    motivo = "presupuesto_candidates"
                    break
            self._retro_seq = int(getattr(self, "_retro_seq", 0)) + 1
            idx = 2_000_000 + self._retro_seq
            try:
                rt.buffer.push(
                    idx, float(f.get("ts") or 0.0), jpeg, quality=0.5,
                    motion_ratio=0.0, source="retro",
                    original_size=ref_size or None)
                pinned = rt.buffer.pin(idx)
            except Exception:  # noqa: BLE001
                pinned = False
            if not pinned:
                if getattr(self, "resource_budget", None) is not None:
                    try:
                        self.resource_budget.liberar(
                            self._retro_cand_owner, "candidates", len(jpeg))
                    except Exception:  # noqa: BLE001
                        pass
                motivo = motivo or "buffer_no_pin"
                continue
            cand = FrameCandidate(
                candidate_id=f"retro-{camera_id}-{idx}",
                event_id=event_key,
                local_id=local_id,
                camera_id=str(camera_id),
                frame_idx=idx,
                frame_ts=float(f.get("ts") or 0.0),
                bucket_idx=0,
                quality=0.5,
                motion_ratio=0.0,
                priority=(2 if getattr(self, "broker_v2", False)
                          else int(CandidatePriority.QUALITY_IMPROVEMENT)),
                keep_evidence=False,
                reasons=("retro", "hq"),
                roi=roi_t,
                source="retro",
                source_ref=frame_ref,
                ref_size=ref_size,
                track_frame_idx=(None if track_idx is None
                                 else int(track_idx)),
            )
            try:
                res = self.supervisor.submit(rt.worker, cand)
                name = getattr(res, "value", str(res))
            except Exception as exc:  # noqa: BLE001
                name = f"error:{type(exc).__name__}"
                try:
                    rt.buffer.unpin(idx)
                except Exception:  # noqa: BLE001
                    pass
            if name == "accepted":
                delivered += 1
                bytes_tot += len(jpeg)
                try:
                    delivered_ts.append(float(f.get("ts") or 0.0))
                except (TypeError, ValueError):
                    pass
                if not hasattr(self, "_retro_cand_reserved"):
                    self._retro_cand_reserved = {}
                self._retro_cand_reserved[cand.candidate_id] = len(jpeg)
            else:
                # supervisor.submit ya libera (unpin) en no aceptados.
                if getattr(self, "resource_budget", None) is not None:
                    try:
                        self.resource_budget.liberar(
                            self._retro_cand_owner, "candidates", len(jpeg))
                    except Exception:  # noqa: BLE001
                        pass
                if not motivo:
                    motivo = f"broker_{name}"
        bytes_ok = bool(delivered > 0)
        if bytes_ok:
            # Verificación explícita: los bytes quedan accesibles en el búfer.
            try:
                for cid_ in list(getattr(self, "_retro_cand_reserved", {})):
                    if not cid_.startswith(f"retro-{camera_id}-"):
                        continue
                    idx = int(cid_.rsplit("-", 1)[-1])
                    if rt.buffer.get(idx) is None:
                        bytes_ok = False
                        break
            except Exception:  # noqa: BLE001
                bytes_ok = False
        return {
            "ok": bytes_ok,
            "delivered": delivered if bytes_ok else 0,
            "bytes": bytes_tot if bytes_ok else 0,
            "bytes_accessible": bytes_ok,
            "reserved": bool(delivered > 0 and bytes_ok),
            "motivo": "" if bytes_ok else (motivo or "no_confirmado"),
            # V4.1/R05.6: timestamps de los fotogramas realmente aceptados,
            # para poder contar "anteriores entregados" con un conjunto
            # compatible con "entregados" (no mezclar seleccionados/entregados).
            "delivered_ts": list(delivered_ts) if bytes_ok else [],
        }

    def _retro_feedback(self, kind: str, camera_id: str, n: int = 1) -> None:
        svc = getattr(self, "retro_service", None)
        if svc is None:
            return
        try:
            svc.notificar(camera_id, kind, n)
        except Exception:  # noqa: BLE001
            pass

    def _retro_on_event(self, candidate) -> None:
        svc = getattr(self, "retro_service", None)
        if svc is None:
            return
        try:
            cam = str(candidate.camera_id)
            if not svc.activa(cam):
                return
            ts = float(candidate.frame_ts or 0.0)
            rt = self._runtime_for(cam)
            ref_size = ()
            frame_idx = getattr(candidate, "frame_idx", None)
            if rt is not None and frame_idx is not None:
                try:
                    fr = rt.buffer.get(int(frame_idx))
                    if fr is not None:
                        ref_size = (tuple(fr.original_size)
                                    if getattr(fr, "original_size", None)
                                    else tuple(getattr(fr, "analysis_size", ())
                                               or ()))
                except Exception:  # noqa: BLE001
                    ref_size = ()
            kw = dict(
                motion_ts=ts, trigger_ts=ts,
                local_id=int(getattr(candidate, "local_id", 1) or 1),
                event_key=str(getattr(candidate, "event_id", "") or ""),
                frame_ref=str(getattr(candidate, "candidate_id", "") or ""),
                ref_size=ref_size or None,
                roi=getattr(candidate, "roi", None),
                frame_idx=(None if frame_idx is None else int(frame_idx)),
            )
            if getattr(svc, "async_decode", False):
                # F4B-FIX5: no bloquear `_on_candidate` (ruta caliente).
                # V4/S09: event_end=None → selección al disponer del tramo
                # posterior, en el worker asíncrono.
                svc.solicitar_async(cam, ts, None, **kw)
            else:
                svc.solicitar(cam, ts, None, **kw)
        except Exception:  # noqa: BLE001 — HQ falla sin tumbar la captura
            pass

    def _on_deferred_reference(self, candidate, reason: str = "") -> None:
        """Referencia de primer candidato transferida a la cola diferida (F3).

        Se invoca FUERA del lock del broker. La cola ya es dueña de la copia
        inmutable del JPEG; aquí solo se cuentan referencias y se despierta al
        consumidor del worker (V4/S04).
        """
        self._deferred_refs = int(getattr(self, "_deferred_refs", 0)) + 1
        self._last_deferred_ref = {
            "candidate_id": getattr(candidate, "candidate_id", ""),
            "camera_id": getattr(candidate, "camera_id", ""),
            "reason": reason,
        }
        evt = getattr(getattr(self, "broker", None), "deferred_wakeup", None)
        if evt is not None:
            try:
                evt.set()
            except Exception:  # noqa: BLE001
                pass

    def _on_broker_evict(self, candidate, reason: str = "") -> None:
        """El broker retiró un candidato: liberar su frame y contarlo.

        Se ejecuta fuera del lock del broker. Nunca toca evidencia ya aceptada
        (clips, cruces, paquetes persistidos): solo trabajo de inferencia que
        aún no había empezado.
        """
        supervisor = getattr(self, "supervisor", None)
        if supervisor is not None:
            supervisor.drop_evicted(candidate, reason)

    def _mark_face(self, camera_id: str, event_id: str) -> None:
        """Marca el evento abierto para conservar clip (solo si sigue abierto)."""
        rt = self._runtime_for(camera_id)
        if rt is not None and rt.worker.event_open and rt.worker.event_id == event_id:
            rt.worker.mark_face_found()

    def _build_inference(self) -> None:
        from motor.core.camara_calib import config_para_camara
        from motor.core.config import Config
        from motor.core.face_zones_store import cargar as cargar_zonas
        from motor.core.face_zones_store import guardar as guardar_zonas
        from motor.core.identity_service import AutonomousIdentityService
        from motor.core.store import FaceStore
        from motor.local_publication_sink import PublicationSink
        from motor.stream_inference_worker import InferenceWorker, file_publisher

        local = self._forced_local if self._forced_local is not None else (
            self.runtimes[0].spec.local_id if self.runtimes else 1)
        cfg = Config.from_env(PROYECTO)
        # A2 (spec 34): `--det-low` explícito gana; si no, `RF_STREAM_DET_LOW`
        # del `.env` (default 640). El worker de inferencia recibe el valor ya
        # resuelto (compatibilidad con la API previa).
        if self.det_size_low is None:
            self.det_size_low = int(getattr(cfg, "stream_det_low", 640) or 640)
        store = FaceStore(os.path.join(
            PROYECTO, "motor", "bbdd_reconocimiento", str(local), "face_enc_v2"))
        # Overrides por cámara (docs/specs/31): `camaras.calib` superpuesto sobre
        # el `.env`. Sin overrides, devuelve el MISMO objeto `cfg`.
        cfg_for = lambda cam: config_para_camara(cfg, cam, PROYECTO)
        identity = AutonomousIdentityService(
            store, cfg, cfg_for=cfg_for,
            hq_ledger_path=os.path.join(
                PROYECTO, "motor", "logs",
                f"hq_confirm_ledger_{local}.json"))
        self._cfg = cfg
        self._store = store
        self._identity_local = local
        sink = PublicationSink(
            os.path.join(PROYECTO, "motor", "stream_published", f"{local}.jsonl"),
            file_publisher(PROYECTO), self.generation)

        # F2 (spec 34): almacén de zonas de caras por cámara. Se carga una vez
        # por proceso (caché por mtime) y se guarda de forma incremental desde
        # el worker de inferencia.
        def zones_for(cam: str):
            return cargar_zonas(self.project_root, local, cam)

        def zones_save(cam: str, model) -> None:
            guardar_zonas(model, self.project_root, local, cam)

        # V4.3/T03: proceso de inferencia aislado (RF_INFER_PROCESS=1).
        client = None
        low_fn = high_fn = None
        # V4.12: pasada ALTA del stream con su propio det_size (0 = det_size).
        # La ventana HQ conserva el suyo (`_hq_hist_det_size`, ver
        # `_iniciar_hq_history`): aquí solo baja la red de seguridad del
        # stream (frame completo cada N negativas y respaldo del escalado).
        # Precedencia entorno del proceso (unit systemd) > `.env` > det_size.
        det_high = _env_flag_int(
            "RF_STREAM_DET_HIGH",
            int(getattr(cfg, "stream_det_high", 0) or 0)) or int(
            getattr(cfg, "det_size", 1280))
        det_high = max(160, min(1920, int(det_high)))
        try:
            if bool(_env_flag_int("RF_INFER_PROCESS", 0)):
                from motor.core.inference_process import InferenceProcessClient
                client = InferenceProcessClient(
                    processes=_env_flag_int("RF_INFER_PROCESSES", 1),
                    lanes_per_process=_env_flag_int("RF_INFER_LANES", 3),
                    nice=_env_flag_int("RF_INFER_NICE", -5),
                    det_low=int(self.det_size_low), det_high=det_high,
                    preload=True)
                self.infer_process = client
                _min = 0.3
                low_fn = lambda img, c=client, lo=int(self.det_size_low), m=_min:                     c.analyze(img, det_size=lo, min_score=m)
                high_fn = lambda img, c=client, hi=det_high, m=_min:                     c.analyze(img, det_size=hi, min_score=m)
                print(
                    f"[stream] inferencia en proceso aislado: "
                    f"{client.processes} proceso(s) x {client.lanes_per_process} "
                    f"lanes, nice={client.nice}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — sin proceso se sigue en-hilo
            print(f"[stream] aviso: proceso de inferencia no disponible: {exc}",
                  file=sys.stderr)
            try:
                if client is not None:
                    client.stop()
            except Exception:  # noqa: BLE001
                pass
            client = None
            self.infer_process = None
            low_fn = high_fn = None
        try:
            self.inference_worker = InferenceWorker(
            broker=self.broker, supervisor=self.supervisor,
            buffer_for=self._buffer_for, release=self._release,
            store=store, cfg=cfg, cfg_for=cfg_for, sink=sink, identity=identity,
            generation=self.generation, local_id=local, review_root=PROYECTO,
            analyze_low_fn=low_fn, analyze_high_fn=high_fn,
            det_size_low=(self.det_size_low, self.det_size_low),
            # V4.12: `det_size_high` es también la pasada alta del stream
            # (`analyze_high`); la ventana HQ usa `_hq_hist_det_size` aparte.
            det_size_high=(det_high, det_high),
            on_face_found=self._mark_face,
            on_sin_identidad=lambda cam, roi=None, context=None: self._hq_request(cam, roi, context=context),
            on_hq_history_request=self._hq_history_request,
            on_hq_delivery=self._on_hq_delivery,
            on_retro_feedback=self._retro_feedback,
            facezones_for=zones_for, facezones_save=zones_save,
            max_frame_age_s=self.max_frame_age_s,
            candidates_path=os.path.join(
                PROYECTO, "motor", "pending", "candidates", f"{local}.json"),
            stage_profiler=self.stage_profiler,
            resource_governor=self.resource_governor,
            resource_budget=getattr(self, "resource_budget", None),
            storage_protection=getattr(self, "storage_protection", None),
            )
        except Exception:
            try:
                if client is not None:
                    client.stop()
            except Exception:  # noqa: BLE001
                pass
            self.infer_process = None
            raise
        # V4.7 B02: fuente real de correspondencia temporal para el worker.
        try:
            self.inference_worker.frame_resolver = self._resolve_original_frame
        except Exception:  # noqa: BLE001
            pass
        # Escala de tamaño de cara: stream analizado (substream) -> principal.
        try:
            self.inference_worker.native_scale_for = self._native_scale_for
        except Exception:  # noqa: BLE001
            pass
        if client is not None:
            from motor.core.hq_history import detector_size_scalar
            w = self.inference_worker
            w.analyze_fn_generic = lambda img, ds, ms, c=client: c.analyze(
                img, det_size=detector_size_scalar(ds), min_score=float(ms))
            w.reembed_fn = lambda img, kps, c=client: c.reembed(img, kps)

            def _ae_embedding(im, c=client):
                try:
                    faces = c.analyze(im, det_size=640, min_score=0.2)
                    if not faces:
                        return None
                    f = max(faces, key=lambda x: float(
                        getattr(x, "det_score", 0.0) or 0.0))
                    return getattr(f, "embedding", None)
                except Exception:  # noqa: BLE001
                    return None

            w.ae_embedding_fn = _ae_embedding
        # Candidatos sin identidad de la ejecución anterior: sobreviven al
        # reinicio del servicio (antes se perdían y el pase no se publicaba).
        try:
            n = self.inference_worker.load_candidates()
            if n:
                print(f"[stream] candidatos restaurados: {n}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        # V4/S06: un solo precalentado (estaba duplicado: cargaba/infería los
        # modelos dos veces seguidas antes de arrancar cámaras, retrasando el
        # inicio del servicio y gastando CPU sin cambiar el estado final).
        self._prewarm_inference(cfg)

    def _prewarm_inference(self, cfg) -> None:
        """Carga el modelo ANTES de arrancar las cámaras.

        Sin esto, con la galería vacía la primera inferencia compite con la
        decodificación de N streams y la carga en frío puede tardar minutos:
        la cola crece, el watchdog la ve crítica y detiene el runner. Constructor
        único y en serie evita además dos inicializaciones concurrentes.
        """
        if not self.prewarm:
            return
        client = getattr(self, "infer_process", None)
        if client is not None:
            try:
                high = int(getattr(cfg, "det_size", 0) or 0)
                sizes = [int(self.det_size_low)]
                if high and high != self.det_size_low:
                    sizes.append(high)
                if not client.warmup(sizes):
                    print("[stream] aviso: precalentado del proceso de "
                          "inferencia falló", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001
                print(f"[stream] aviso: precalentado de modelo falló: {exc}",
                      file=sys.stderr)
            return
        try:
            import numpy as np

            from motor.core.model import analyze

            blank = np.zeros((160, 120, 3), dtype=np.uint8)
            analyze(blank, det_size=(self.det_size_low, self.det_size_low),
                    min_score=0.9)
            high = int(getattr(cfg, "det_size", 0) or 0)
            if high and high != self.det_size_low:
                analyze(blank, det_size=(high, high), min_score=0.9)
        except Exception as exc:  # noqa: BLE001
            print(f"[stream] aviso: precalentado de modelo falló: {exc}",
                  file=sys.stderr)

    # -- callbacks ------------------------------------------------------

    # -- HQ RTSP main (spec 50, Fase 2) ---------------------------------

    def _hq_manager(self):
        """Manager de captura HQ perezoso (una sola instancia por runner)."""
        mgr = getattr(self, "_hq_mgr", None)
        if mgr is not None:
            return mgr
        from motor.core.hq_capture import HQCaptureManager

        def _paused():
            # Breaker: con la cola de inferencia saturada no se añade trabajo;
            # tampoco con la latencia extremo a extremo degradada (mismo
            # criterio que stream_health: p95 >= 30 s).
            try:
                if (self.shed_above > 0
                        and self.broker.pending() >= self.shed_above):
                    return True
            except Exception:  # noqa: BLE001
                pass
            try:
                w = getattr(self, "inference_worker", None)
                if w is not None:
                    samp = getattr(w, "_end_to_end", None)
                    vals = sorted(float(v) for v in list(samp or ()))
                    if vals:
                        idx = min(len(vals) - 1, int(round(0.95 * (len(vals) - 1))))
                        if vals[idx] >= float(getattr(
                                self._capture_cfg(), "hq_pause_e2e_p95_s", 30.0) or 30.0):
                            return True
            except Exception:  # noqa: BLE001
                pass
            return False

        gov = getattr(self, "resource_governor", None)
        # V4.2/Q03: el gobernador se consulta dentro de HQCaptureManager.request
        # (permite bypass acotado para la HQ del primer candidato). `_paused`
        # mantiene solo los frenos de saturación/almacenamiento.

        sp = getattr(self, "storage_protection", None)
        if sp is not None:
            _pausar_base2 = _paused

            def _paused():  # noqa: F811 — protección de disco/memoria F14B
                try:
                    chk = sp.puede_escribir(1, categoria="candidates")
                    if not chk.get("ok"):
                        return True
                except Exception:  # noqa: BLE001
                    pass
                return _pausar_base2()

        mgr = HQCaptureManager(
            on_frame=self._on_hq_frame,
            cfg=self._capture_cfg(),
            storage=getattr(self, "storage_protection", None),
            paused=_paused,
            governor=gov,
        )
        self._hq_mgr = mgr
        self._hq_seq = 0
        return mgr

    def _note_stream_resolved(self, camera_id: str, info: dict) -> None:
        """Guarda (fuera de Git) la escalera resuelta por cámara para auditoría."""
        try:
            store = getattr(self, "_stream_resolved", None)
            if store is None:
                store = self._stream_resolved = {}
            store[str(camera_id)] = dict(info)
            local = getattr(self, "_identity_local", None) or 1
            ruta = os.path.join(self.project_root, "motor", "logs",
                                f"stream_resolved_{local}.json")
            tmp = ruta + ".tmp"
            os.makedirs(os.path.dirname(ruta), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"updated_at": time.time(), "cameras": store}, fh,
                          ensure_ascii=False)
            os.replace(tmp, ruta)
        except Exception:  # noqa: BLE001 — diagnóstico, nunca rompe la captura
            pass

    def _hq_request(self, camera_id: str, roi=None, *, first: bool = False,
                    context: dict | None = None) -> str | None:
        """Pide una sesión HQ (main) para la cámara si procede.

        V4.2/Q03: la petición del primer candidato de evento (``first=True``)
        se autoriza con un token bucket global aunque el governor esté en
        CRÍTICO (no queda bloqueada por ``permite_prioridad(5)``); las demás
        peticiones siguen sujetas al governor.

        V4.4 U03.03: devuelve el estado de admisión del gestor HQ
        (``started``/``active`` = admitida; cualquier otro valor u ``None`` =
        no admitida) para que el worker solo difiera nacimientos ante
        solicitudes realmente admitidas.
        """
        try:
            if self.mode != "authority":
                return
            if getattr(self, "hq_history_service", None) is not None:
                # V4.9: la ruta normal usa el servicio HQ histórico (búfer del
                # main). No se abre ninguna sesión RTSP principal bajo demanda.
                self._hq_live_skipped = int(
                    getattr(self, "_hq_live_skipped", 0)) + 1
                return
            rt = self._runtime_for(camera_id)
            if rt is None:
                return
            from motor.core.hq_capture import is_main, main_url

            gov = getattr(self, "resource_governor", None)
            bypass = False
            if gov is not None and not gov.permite_prioridad(
                    PRIORIDADES["mejora_resolucion"]):
                mgr = self._hq_manager()
                cam_s = str(camera_id)
                active = bool(mgr.is_active(cam_s))
                if not first and not active:
                    # V4.8 C01/C04: en ALTO el governor no debe impedir para
                    # siempre la peticion HQ de una cara: goteo acotado.
                    trickle = getattr(gov, "permite_trickle", None)
                    ok_trickle = False
                    if callable(trickle):
                        try:
                            ok_trickle = bool(trickle("hq_request",
                                                      prioridad=5))
                        except Exception:  # noqa: BLE001
                            ok_trickle = False
                    if not ok_trickle:
                        self.governor_shed = int(
                            getattr(self, "governor_shed", 0)) + 1
                        return
                    self._hq_gov_trickle = int(
                        getattr(self, "_hq_gov_trickle", 0)) + 1
                    first = True
                if first and not active:
                    if not self._hq_first_token():
                        self._hq_first_rate_limited = int(
                            getattr(self, "_hq_first_rate_limited", 0)) + 1
                        return
                # Mantén permitidos los candidatos HQ de esta sesión mientras
                # dure su ventana/keepalive (la sesión refresca su deadline).
                # V4.8 C01: refrescar el CONTEXTO de una sesión ya activa no
                # abre ninguna conexión nueva y se permite siempre.
                keep = float(getattr(self._capture_cfg(),
                                     "hq_keepalive_s", 20.0) or 20.0)
                window = float(getattr(self._capture_cfg(),
                                       "hq_window_s", 3.0) or 3.0)
                self._hq_gov_bypass_until[cam_s] = (
                    time.monotonic() + keep + window + 5.0)
                if first:
                    self._hq_first_bypassed = int(
                        getattr(self, "_hq_first_bypassed", 0)) + 1
                bypass = True
            # URL realmente usada por el worker (puede haber caído a main por
            # fallback de fuente); si ya es main no se abre otra sesión HQ.
            url_efectiva = str(getattr(rt.worker, "url", "") or rt.spec.url)
            hq_attr = getattr(rt.worker, "hq_url", "__missing__")
            if hq_attr != "__missing__":
                # V4.3/T05: el principal coherente con la ruta elegida
                # (p. ej. Hik /Streaming/Channels/<canal>01 verificado por la
                # escalera). Cadena vacía = no verificado → sin HQ.
                if not hq_attr:
                    return
                url = str(hq_attr)
                if is_main(url_efectiva) and url == url_efectiva:
                    return
            else:
                if is_main(url_efectiva):
                    return
                url = main_url(url_efectiva)
            if str(camera_id) in getattr(self, "_retro_taps", {}):
                # V4/S09: el tap retrospectivo ya mantiene el main comprimido;
                # no se abre una segunda petición principal innecesaria.
                self._hq_retro_skipped = int(
                    getattr(self, "_hq_retro_skipped", 0)) + 1
                return
            # V4.6 A13: marca wall-time de la PETICION (no del fotograma de
            # origen) para validar la vigencia frente a la latencia de apertura
            # del stream principal sin depender del dominio del reloj del frame.
            if isinstance(context, dict):
                context = dict(context)
                context.setdefault("request_wall", time.time())
            return self._hq_manager().request(
                camera_id, rt.spec.local_id, url, roi=roi,
                bypass_governor=bypass, context=context)
        except Exception:  # noqa: BLE001 — el HQ nunca rompe la captura normal
            return None

    def _on_hq_frame(self, camera_id: str, local_id: int, ts: float,
                     jpeg: bytes, roi=None, context: dict | None = None) -> None:
        """Recibe un recorte del main y lo encola como candidato `source=hq`."""
        rt = self._runtime_for(camera_id)
        if rt is None or not jpeg:
            return
        # V4.2/Q03: no inundar el broker/spool con fotogramas HQ de la misma
        # cámara si ya hay un candidato pendiente (la evidencia HQ es una
        # alternativa por evento, no un flujo continuo).
        # V4.8 C01: con inferencia lenta (p95 ~40 s) el broker casi siempre
        # tiene un candidato pendiente de la cámara y TODOS los fotogramas HQ
        # con contexto válido se descartaban como throttled => 0 evaluaciones
        # HQ. Se permite UN candidato hq_confirm por (evento, sesión) aunque
        # haya pendientes (idempotente en identidad por clave), y se sigue
        # limitando el resto.
        _ctx_ok = (isinstance(context, dict)
                   and bool(context.get("session_key"))
                   and bool(context.get("event_id")))
        _hq_confirm_ok = False
        if _ctx_ok:
            try:
                _ref = context.get("request_wall", context.get("ts"))
                if _ref is not None and (time.time() - float(_ref)) > float(
                        hq_frame_max_age_s(self._capture_cfg())):
                    _ctx_ok = False
            except Exception:  # noqa: BLE001
                _ctx_ok = False
        if _ctx_ok:
            try:
                _key = (f"{context.get('event_id')}:"
                        f"{context.get('session_key')}")
                _recent = getattr(self, "_hq_confirm_recent", None)
                if _recent is None:
                    _recent = self._hq_confirm_recent = {}
                _now = time.time()
                _last = _recent.get(_key)
                if _last is None or (_now - float(_last)) > 30.0:
                    _recent[_key] = _now
                    _hq_confirm_ok = True
                    if len(_recent) > 4096:
                        try:
                            _recent.pop(next(iter(_recent)))
                        except StopIteration:
                            pass
            except Exception:  # noqa: BLE001
                _hq_confirm_ok = False
        try:
            if (not _hq_confirm_ok
                    and int(self.broker.pending_by_camera().get(
                        str(camera_id), 0)) >= 1):
                self._hq_throttled = int(getattr(self, "_hq_throttled", 0)) + 1
                return
        except Exception:  # noqa: BLE001
            pass
        if not hasattr(self, "_hq_seq"):
            self._hq_seq = 0
        self._hq_seq += 1
        idx = 1_000_000 + self._hq_seq
        rt.buffer.push(idx, ts, jpeg, quality=0.0, motion_ratio=0.0)
        rt.buffer.pin(idx)
        hq_confirm = None
        assist_on = False
        try:
            cfg_hq = self._capture_cfg()
            assist_on = bool(getattr(cfg_hq, "hq_identity_assist", False))
            if (assist_on
                    and isinstance(context, dict)
                    and context.get("session_key") and context.get("event_id")):
                hq_confirm = dict(context)
                # V4.4 U03-A: esta confirmacion procede de una sesion HQ activa
                # (el frame se acaba de recibir del gestor HQ). Permite la
                # guarda RF_HQ_ASSIST_REQUIRE_HQ_OFFER.
                hq_confirm["hq_active"] = True
                # V4.8 C01: el recorte entregado corresponde al ROI normalizado
                # (el gestor HQ recorta al ROI). Sin este dato la geometria no
                # era demostrable y toda confirmacion se rechazaba.
                if roi is not None:
                    try:
                        if len(roi) == 4:
                            hq_confirm["crop_roi"] = [float(v) for v in roi]
                    except (TypeError, ValueError):
                        pass
                # V4.6 A13: vigencia medida desde la PETICION (cubre la
                # apertura del main), con fallback al ts del contexto.
                ref = hq_confirm.get("request_wall", hq_confirm.get("ts"))
                if ref is not None:
                    try:
                        # V4.7 B01: tolerancia = max_age + apertura del main.
                        if (time.time() - float(ref)) > hq_frame_max_age_s(cfg_hq):
                            hq_confirm = None
                    except (TypeError, ValueError):
                        pass
        except Exception:  # noqa: BLE001
            hq_confirm = None
        # V4.6 A13 / V4.7 B01: con la asistencia HQ activa, un fotograma que no
        # puede asociarse a un pase (sin contexto, vacio o caducado) se DESCARTA
        # de forma explicita y contabilizada: nunca se reutiliza como pase nuevo
        # ni se asigna a otra cara.
        if assist_on and hq_confirm is None:
            self._hq_orphan_discarded = int(
                getattr(self, "_hq_orphan_discarded", 0)) + 1
            try:
                unpin = getattr(rt.buffer, "unpin", None)
                if callable(unpin):
                    unpin(idx)
            except Exception:  # noqa: BLE001
                pass
            return
        cand = FrameCandidate(
            candidate_id=f"hq-{camera_id}-{self._hq_seq}",
            event_id=(str(hq_confirm.get("event_id"))
                      if hq_confirm is not None else f"hq-{camera_id}"),
            local_id=int(local_id),
            camera_id=str(camera_id),
            frame_idx=idx,
            frame_ts=float(ts),
            bucket_idx=0,
            quality=0.0,
            motion_ratio=0.0,
            priority=(2 if getattr(self, "broker_v2", False)
                      else int(CandidatePriority.QUALITY_IMPROVEMENT)),
            keep_evidence=False,
            reasons=(("hq", "hq_confirm") if hq_confirm is not None
                     else ("hq",)),
            roi=tuple(roi) if roi is not None else None,
            source=("hq_confirm" if hq_confirm is not None else "hq"),
            hq_context=hq_confirm,
        )
        res = self.supervisor.submit(rt.worker, cand)
        name = getattr(res, "value", str(res))
        hq_stats = getattr(self, "_hq_counts", None)
        if hq_stats is None:
            hq_stats = self._hq_counts = {"accepted": 0, "other": 0}
        if name == "accepted":
            hq_stats["accepted"] += 1
        else:
            hq_stats["other"] += 1
            rt.buffer.unpin(idx)

    @staticmethod
    def _es_primer_candidato(candidate) -> bool:
        """Primera evidencia del evento: V1 NEW_EVENT(1) o broker V2 (0)."""
        try:
            p = int(getattr(candidate, "priority", -1))
        except (TypeError, ValueError):
            return False
        return p in (0, int(CandidatePriority.NEW_EVENT))

    def _on_candidate(self, worker: CameraWorker, candidate: FrameCandidate) -> None:
        # V3/F2: bajo saturación el gestor de recursos reduce primero las
        # mejoras opcionales (prioridad 5+) y conserva primeras capturas (1-4).
        gov = getattr(self, "resource_governor", None)
        if (gov is not None
                and int(getattr(candidate, "priority", 0)) >
                int(CandidatePriority.NEW_EVENT)):
            permitido = bool(gov.permite_prioridad(
                PRIORIDADES["mejora_resolucion"]))
            if (not permitido
                    and getattr(candidate, "source", "") == "hq"):
                # V4.2/Q03: candidatos HQ de una sesión de primer candidato
                # autorizada por el token bucket (no bloqueados por el governor).
                hasta = self._hq_gov_bypass_until.get(
                    str(candidate.camera_id), 0.0)
                permitido = time.monotonic() < hasta
            if not permitido and getattr(candidate, "source", "") != "hq":
                # V4.2/Q06: presupuesto acotado para el segundo candidato de
                # cada evento (mejor foto) aunque el governor esté restrictivo.
                permitido = self._gov_permite_segundo(candidate)
            if not permitido:
                # V4.8 C04: en ALTO (sostenido por latencia/PSI) los candidatos
                # opcionales (retro, mejor foto, hq_confirm) se descartaban
                # todos para siempre (retro consumed=0). Goteo acotado por
                # fuente con el mismo governor, sin inundar CPU.
                trickle = getattr(gov, "permite_trickle", None)
                if callable(trickle):
                    try:
                        _src = str(getattr(candidate, "source", "") or "opt")
                        permitido = bool(trickle(
                            f"cand:{_src}",
                            prioridad=int(getattr(candidate, "priority", 0))))
                        if permitido:
                            self.governor_trickle = int(
                                getattr(self, "governor_trickle", 0)) + 1
                    except Exception:  # noqa: BLE001
                        permitido = False
            if not permitido:
                self.supervisor.drop_candidate(worker, candidate)
                self.governor_shed = int(getattr(self, "governor_shed", 0)) + 1
                return
        # Backpressure de origen: si la inferencia va muy retrasada se descartan
        # los fotogramas de mejora, nunca el primero de un evento. La evidencia
        # visual sigue garantizada por el clip del evento.
        if (self.mode == "authority" and self.inference_worker is not None
                and self.shed_above > 0
                and self.broker.pending() >= self.shed_above
                and candidate.priority > int(CandidatePriority.NEW_EVENT)):
            self.supervisor.drop_candidate(worker, candidate)
            self.shed += 1
            return
        # Spec 50, Fase 2: al abrir un evento con movimiento/cuerpo se pide una
        # sesión del stream principal (caliente) para captar la cara con más
        # píxeles reales.
        try:
            if self._es_primer_candidato(candidate):
                self._hq_request(candidate.camera_id,
                                 getattr(candidate, "roi", None), first=True)
        except Exception:  # noqa: BLE001
            pass
        if (self._es_primer_candidato(candidate)):
            self._retro_on_event(candidate)
        # V4.10 (AC11): presencia/región solicita HQ histórico aunque no haya
        # cara previa en el substream (personas estáticas/sentadas).
        try:
            if getattr(candidate, "body_tracks", ()) or getattr(
                    candidate, "roi", None) is not None:
                self._request_hq_for_presence(candidate)
        except Exception:  # noqa: BLE001
            pass
        res = self.supervisor.submit(worker, candidate)
        name = getattr(res, "value", str(res))
        if name == "accepted":
            self.accepted += 1
            if self.mode == "shadow":
                # En sombra no hay consumidor de inferencia: se completa al
                # instante para no acumular frames fijados (fuga de memoria).
                # Se marca `shadow`: libera recursos pero NO cuenta inferencia.
                self.supervisor.complete_candidate(
                    worker, candidate, result="shadow")
        elif name == "duplicate":
            self.duplicates += 1
        elif name == "full":
            self.full += 1
        elif name == "stale":
            # Caducado antes de entrar: no se infiere ni se persiste.
            self.stale += 1
        elif name == "dropped":
            # Reemplazado por trabajo más urgente/fresco de la misma cámara.
            self.replaced += 1

    def _on_event_closed(self, worker: CameraWorker, event: dict) -> None:
        self.events += 1
        if event.get("keep_evidence"):
            self.events_kept += 1
        self.supervisor.on_event_closed(worker, event)
        # V4/S05: cierre explícito del evento en el broker; solo compacta si
        # no quedan activos, pendientes, en vuelo ni diferidos (idempotente).
        close_event = getattr(self.broker, "close_event", None)
        if callable(close_event):
            try:
                close_event(str(event.get("event_id") or ""))
            except Exception:  # noqa: BLE001
                pass

    def _on_crossings(self, camera_id: str, events, frame, ts: float) -> None:
        """Contabiliza los cruces y, en authority, los registra en BD.

        En shadow solo se cuentan (igual que los candidatos): medir no debe
        escribir evidencia que luego haya que purgar.
        """
        n = len(events or [])
        if not n:
            return
        cam = str(camera_id)
        with self._cross_lock:
            self.crossings_total += n
            self.crossings_by_camera[cam] = self.crossings_by_camera.get(cam, 0) + n
        if self.mode != "authority" or self.crossing_writer is None:
            return
        for sc in events:
            if not self.crossing_writer.submit(sc, frame):
                with self._cross_lock:
                    self.crossings_errors += 1

    def _crossings_status(self) -> dict:
        writer = self.crossing_writer.stats() if self.crossing_writer else None
        detalle = {}
        for rt in self.runtimes:
            tracker = rt.crossing_tracker
            if tracker is not None:
                detalle[rt.spec.camera_id] = tracker.stats()
        return {
            "enabled": self.lines_provider is not None,
            "lines": sum(len(rt.crossing_tracker.lineas)
                         for rt in self.runtimes
                         if rt.crossing_tracker is not None),
            "total": self.crossings_total,
            "saved": writer["saved"] if writer else 0,
            "errors": (writer["errors"] if writer else 0) + self.crossings_errors,
            "pending": writer["pending"] if writer else 0,
            "dropped": writer["dropped"] if writer else 0,
            "by_camera": dict(self.crossings_by_camera),
            "by_line": {
                lid: n
                for stats in detalle.values()
                for lid, n in (stats.get("by_line") or {}).items()
            },
            "rejected_outside_segment": sum(
                int(s.get("rejected_outside_segment", 0)) for s in detalle.values()),
            "rejected_short_track": sum(
                int(s.get("rejected_short_track", 0)) for s in detalle.values()),
            "rejected_static": sum(
                int(s.get("rejected_static", 0)) for s in detalle.values()),
            "rejected_dedup": sum(
                int(s.get("rejected_dedup", 0)) for s in detalle.values()),
            "cameras": detalle,
        }

    # -- ejecución ------------------------------------------------------

    def _start_thumbnails(self) -> None:
        """Miniaturas del panel desde el último fotograma del motor (T06/D4)."""
        if getattr(self, "_thumb_writer", None) is not None:
            return
        if not _env_flag_int("RF_THUMB_ENGINE", 1):
            return
        try:
            from motor.core.thumbnails import ThumbnailWriter

            cams = [str(rt.spec.camera_id) for rt in self.runtimes]

            def provider(cam):
                rt = self._runtime_for(cam)
                w = getattr(rt, "worker", None) if rt is not None else None
                return getattr(w, "last_frame", None) if w is not None else None

            tw = ThumbnailWriter(project_root=self.project_root,
                                 cameras=cams, frame_provider=provider)
            self._thumb_writer = tw
            tw.start()
        except Exception as exc:  # noqa: BLE001 — sin miniaturas se sigue
            print(f"[stream] aviso: miniaturas del motor no disponibles: {exc}",
                  file=sys.stderr)

    def run(self, *, minutes: float | None = None,
            stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        self.started_at = time.time()
        self._start_thumbnails()
        for rt in self.runtimes:
            def target(rt=rt):
                try:
                    rt.worker.run(stop=stop.is_set)
                except Exception as exc:  # noqa: BLE001
                    rt.error = sanitize_error(exc, rt.spec.url)
                    try:
                        traceback.print_exception(type(exc), exc, exc.__traceback__)
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    # El hilo murió (p. ej. captura sin timeouts agotada). Si
                    # no fue una parada pedida, la cámara debe contar como
                    # caída: antes el runner la seguía viendo "viva".
                    if not stop.is_set():
                        rt.error = rt.worker.last_error or "lector detenido"
            rt.thread = threading.Thread(target=target, name=f"cam-{rt.spec.camera_id}",
                                         daemon=True)
            rt.thread.start()

        if self.inference_worker is not None:
            for i in range(self.inference_workers):
                th = threading.Thread(
                    target=self.inference_worker.run, args=(stop,),
                    name=f"inference-{i}", daemon=True)
                th.start()
                self._inf_threads.append(th)
                self._inference_threads.append(th)
            th = threading.Thread(target=self._consolidate_loop, args=(stop,),
                                  name="consolidate", daemon=True)
            th.start()
            self._inf_threads.append(th)

        # V4.1/R02.2: muestreo del governor y renovación del presupuesto en un
        # ciclo PROPIO (2 s monotónico), independiente del estado y del bucle
        # principal. Antes la renovación vivía en el bucle principal y podía
        # bloquearlo si el flock compartido estaba ocupado.
        self._start_governor_loop(stop)

        deadline = None if minutes is None else self.started_at + minutes * 60.0
        next_cleanup = time.time() + 600.0
        try:
            while not stop.is_set():
                if deadline is not None and time.time() >= deadline:
                    break
                self._last_cycle_mono = time.monotonic()
                if self.clip_writer is not None:
                    self.clip_writer.drain()
                if time.time() >= next_cleanup:
                    # V4/S06: el barrido de retención (os.walk recursivo de
                    # clips) se ejecuta en un hilo aparte para no bloquear el
                    # bucle principal ni retener el GIL del pipeline.
                    if (self.clip_writer is not None
                            and not getattr(self, "_cleanup_running", False)):
                        self._cleanup_running = True

                        def _bg_cleanup(cw=self.clip_writer):
                            try:
                                cw.cleanup()
                            except Exception:  # noqa: BLE001
                                pass
                            finally:
                                self._cleanup_running = False

                        threading.Thread(target=_bg_cleanup, name="clip-cleanup",
                                         daemon=True).start()
                    try:
                        self._storage_cleanup()
                    except Exception:  # noqa: BLE001
                        pass
                    next_cleanup = time.time() + (
                        60.0 if getattr(self.clip_writer, "last_cleanup_truncated", False)
                        or getattr(self, "_cleanup_running", False) else 600.0)
                time.sleep(0.5)
        finally:
            stop.set()
            self._stopping = True
            for th in self._inf_threads:
                th.join(timeout=10)
            for rt in self.runtimes:
                if rt.thread is not None:
                    rt.thread.join(timeout=10)
            if self.crossing_writer is not None and hasattr(self.crossing_writer, "stop"):
                # Vaciar la cola: los cruces ya detectados no deben perderse.
                self.crossing_writer.stop()
            mgr = getattr(self, "_hq_mgr", None)
            if mgr is not None:
                try:
                    mgr.stop()
                except Exception:  # noqa: BLE001
                    pass
            try:
                hist = getattr(self, "hq_history_service", None)
                if hist is not None:
                    hist.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.close_retro()
            except Exception:  # noqa: BLE001
                pass
            try:
                w = getattr(self, "inference_worker", None)
                if w is not None and hasattr(w, "release_temp_resources"):
                    w.release_temp_resources()
            except Exception:  # noqa: BLE001
                pass
            try:
                tw = getattr(self, "_thumb_writer", None)
                if tw is not None:
                    tw.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                ip = getattr(self, "infer_process", None)
                if ip is not None:
                    ip.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._storage_cleanup(final=True)
            except Exception:  # noqa: BLE001
                pass

    def _storage_cleanup(self, *, final: bool = False) -> None:
        """F14B: traza acotada (con rotación) del estado de almacenamiento.

        V4.1/R04: NO se llama aquí a ``release_temp_resources()``. Esa rutina es
        de PARADA (``shutdown``): descarta la cola diferida
        (``drop_all_deferred`` -> ``deferred_interrupted``), vacía
        ``_hq_frames``/``_best_photo_pending_update`` y cancela el rescate.
        Invocarla cada 600 s en el bucle principal (como hacía la rama
        ``not final``) destruía trabajo en vuelo cada 10 min y explicaba los
        contadores ``deferred_interrupted`` altos y las mejoras que nunca se
        aplicaban. La liberación de temporales se hace solo en la parada real
        (``run()`` finally / ``release_temp_resources``).
        """
        sp = getattr(self, "storage_protection", None)
        if sp is None:
            return
        try:
            base = os.path.join(self.project_root, "motor", "logs")
            os.makedirs(base, exist_ok=True)
            est = sp.estado()
            disco = est.get("disco") or {}
            mem = est.get("memoria") or {}
            cola = est.get("cola") or {}
            linea = json.dumps({
                "ts": round(time.time(), 3),
                "ok": bool(est.get("ok")),
                "disco_nivel": disco.get("nivel"),
                "disco_libre_gb": disco.get("free_gb"),
                "mem_nivel": mem.get("nivel"),
                "mem_disponible_gb": mem.get("disponible_gb"),
                "cola_bloqueada": bool(cola.get("bloqueada")),
                "final": bool(final),
            }, ensure_ascii=False)
            sp.escribir_diagnostico(
                os.path.join(base, "storage_protection.jsonl"), linea)
        except Exception:  # noqa: BLE001
            pass
        # V4.2/Q01.6: retención automática del spool en la limpieza periódica
        # (nunca en el apagado). Acotada y con lock: un solo proceso limpia.
        if not final:
            try:
                spool = getattr(self, "spool", None)
                fn = getattr(spool, "cleanup_pending_expired", None)
                if callable(fn):
                    removed = int(fn() or 0)
                    if removed:
                        self.spool_retention_removed = int(
                            getattr(self, "spool_retention_removed", 0)) + removed
            except Exception:  # noqa: BLE001 — la retención nunca rompe el flujo
                pass

    # -- consolidación automática ---------------------------------------

    def _consolidate_loop(self, stop: threading.Event) -> None:
        """Fusiona/confirma provisionales sin intervención humana.

        Usa un lock de fichero porque el clasificador legacy (si alguna vez
        vuelve a correr) también puede vaciar la cola; dos workers a la vez
        podrían fusionar dos veces la misma identidad.
        """
        cfg = getattr(self, "_cfg", None)
        store = getattr(self, "_store", None)
        local = getattr(self, "_identity_local", None)
        if cfg is None or store is None or local is None:
            return
        interval = max(5.0, float(getattr(cfg, "consolidate_interval_s", 60.0)))
        # Un lock por local: oficina y viavalentia tienen colas independientes
        # y no deben bloquearse entre sí (antes compartían consolidate.lock y
        # los dos runners se hacían timeout cada minuto).
        lock_path = os.path.join(
            PROYECTO, "motor", "pending", f"consolidate_{local}.lock")

        while not stop.is_set():
            try:
                from filelock import FileLock

                from motor.consolidar_nacidos import (  # noqa: F401
                    pending_count, run_once, sweep_groups)

                os.makedirs(os.path.dirname(lock_path), exist_ok=True)
                with FileLock(lock_path, timeout=10):
                    n = run_once(
                        PROYECTO, str(local), cfg, store,
                        log=lambda *a: print(*a, file=sys.stderr),
                        confirm_after_s=float(
                            getattr(cfg, "identity_confirm_after_s", 900.0)),
                    )
                    # A2: barrido de grupos de duplicados ya existentes (con 3+
                    # copias el margen por nacimiento nunca se cumple). Spec 36:
                    # si hay identidades jóvenes pendientes, barrer cada <=300 s
                    # para recuperar el corte de pista antes de que se confirme
                    # como "nueva definitiva".
                    now = time.time()
                    if now >= float(getattr(self, "_next_sweep", 0.0) or 0.0):
                        n += sweep_groups(
                            PROYECTO, str(local), cfg, store,
                            log=lambda *a: print(*a, file=sys.stderr))
                        sweep_s = max(
                            60.0, float(getattr(cfg, "consolidation_sweep_s", 900.0)))
                        try:
                            if pending_count(PROYECTO, str(local)) > 0:
                                sweep_s = min(sweep_s, 300.0)
                        except Exception:  # noqa: BLE001
                            pass
                        self._next_sweep = now + sweep_s
                if n:
                    self._consolidation_ops += int(n)
                self._consolidation_last = time.time()
            except Exception as exc:  # noqa: BLE001 — nunca detener el pipeline
                # Un lock ocupado es normal entre barridos: no inundar el log
                # con tracebacks. Los errores reales sí se registran.
                if exc.__class__.__name__ == "Timeout":
                    print(f"[consolidar] lock ocupado, reintento: {exc}",
                          file=sys.stderr)
                else:
                    traceback.print_exc()
            stop.wait(interval)

    def consolidation_status(self) -> dict:
        last = float(getattr(self, "_consolidation_last", 0.0) or 0.0)
        pending = 0
        cfg = getattr(self, "_cfg", None)
        local = getattr(self, "_identity_local", None)
        if cfg is not None and local is not None:
            try:
                from motor.consolidar_nacidos import pending_count

                pending = pending_count(PROYECTO, str(local))
            except Exception:  # noqa: BLE001
                pending = 0
        return {
            "ops": int(getattr(self, "_consolidation_ops", 0)),
            "pending": int(pending),
            "last_run_s": round(time.time() - last, 1) if last else None,
        }

    def _inference_status(self) -> dict | None:
        """Estado del pool: métricas del worker + liveness de sus hilos.

        `alive == 0` con hilos arrancados es un fallo real (no saturación) y el
        health pedirá reinicio; un latido viejo con cola pendiente indica un
        pool bloqueado (p. ej. modelo colgado), también reiniciable.
        """
        if self.inference_worker is None:
            return None
        stats = self.inference_worker.stats()
        threads = list(self._inference_threads)
        # Durante la parada los hilos se están uniendo: reportarlos como
        # "muertos" convertiría cada reinicio en un falso `restart_required`.
        if threads and not self._stopping:
            stats["workers"] = {
                "threads": len(threads),
                "alive": sum(1 for th in threads if th.is_alive()),
                **self.inference_worker.health(),
            }
        return stats

    def _resource_indicators(self) -> dict:
        """Indicadores actuales para el gestor dinámico de recursos."""
        pendiente, maximo = 0, 64
        try:
            pendiente = int(self.broker.pending())
            maximo = int(getattr(self.broker, "max_items", 64) or 64)
        except Exception:  # noqa: BLE001
            pass
        latencia = None
        w = getattr(self, "inference_worker", None)
        if w is not None:
            vals = sorted(float(v) for v in list(
                getattr(w, "_latency", ()) or ()))
            if vals:
                latencia = vals[min(len(vals) - 1,
                                    int(round(0.95 * (len(vals) - 1))))]
        if self._muestreador_sistema is None:
            return {}
        return self._muestreador_sistema.leer(
            broker_pending=pendiente, broker_max=maximo,
            latency_p95_s=latencia)

    def _muestrear_recursos(self) -> None:
        gov = getattr(self, "resource_governor", None)
        if gov is None:
            return
        try:
            gov.muestrear(self._resource_indicators())
            self._last_gov_sample_mono = time.monotonic()
        except Exception:  # noqa: BLE001 — nunca romper el estado del runner
            pass

    def _renew_resource_budget(self) -> None:
        """V4/S07: renueva el TTL de las reservas globales de este proceso."""
        pres = getattr(self, "resource_budget", None)
        if pres is None:
            return
        fn = getattr(pres, "renovar_proceso", None)
        if not callable(fn):
            return
        try:
            fn(pid=os.getpid())
        except Exception:  # noqa: BLE001 — nunca rompe el runner
            pass

    def _refresh_resource_cache(self) -> None:
        """Refresca (fuera de status) las instantáneas de presupuesto/almacén.

        Cualquier operación de disco o de flock compartido se hace aquí, en el
        hilo del governor, para que ``status()`` nunca se bloquee por ellas.
        """
        sp = getattr(self, "storage_protection", None)
        est = None
        if sp is not None:
            try:
                est = {**sp.estado(), "enabled": True}
            except Exception:  # noqa: BLE001
                est = {"enabled": True}
        pres = getattr(self, "resource_budget", None)
        bud = None
        if pres is not None:
            try:
                bud = pres.snapshot()
            except Exception:  # noqa: BLE001
                bud = {}
        self._resource_cache = {"storage": est, "budget": bud}
        self._resource_cache_mono = time.monotonic()

    def _start_governor_loop(self, stop: threading.Event) -> None:
        if self._gov_thread is not None:
            return
        gov = getattr(self, "resource_governor", None)
        pres = getattr(self, "resource_budget", None)
        sp = getattr(self, "storage_protection", None)
        if gov is None and pres is None and sp is None:
            return
        self._gov_stop = stop
        self._gov_thread = threading.Thread(
            target=self._governor_loop, args=(stop,),
            name="governor", daemon=True)
        self._gov_thread.start()

    def _governor_loop(self, stop: threading.Event) -> None:
        """Ciclo periódico independiente (reloj monotónico, ~2 s).

        Muestrea el governor, renueva el presupuesto global y refresca las
        instantáneas que lee el estado. Resistente a excepciones: un fallo de
        una vuelta no detiene el ciclo ni bloquea a los demás hilos.
        """
        gov = getattr(self, "resource_governor", None)
        try:
            intervalo = (float(getattr(getattr(gov, "umbrales", None),
                                       "intervalo_s", 2.0))
                         if gov is not None else 2.0)
        except Exception:  # noqa: BLE001
            intervalo = 2.0
        intervalo = max(0.5, min(10.0, intervalo))
        while not stop.is_set():
            try:
                self._muestrear_recursos()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._renew_resource_budget()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._refresh_resource_cache()
            except Exception:  # noqa: BLE001
                pass
            stop.wait(intervalo)

    def _resource_status(self) -> dict:
        """Estado de recursos para ``status()``: SIN muestrear ni renovar aquí.

        ``status()`` debe ser rápido y no bloquearse en el flock compartido ni
        en disco: usa las instantáneas que refresca el hilo del governor.
        """
        gov = getattr(self, "resource_governor", None)
        age = None
        if self._last_gov_sample_mono is not None:
            age = round(max(0.0, time.monotonic() - self._last_gov_sample_mono), 2)
        out = {
            "governor": (gov.snapshot() if gov is not None
                         else {"enabled": False, "estado": "NORMAL"}),
            "governor_shed": int(getattr(self, "governor_shed", 0)),
            "governor_sample_age_s": age,
            "governor_effective_state": (gov.estado_efectivo()
                                         if gov is not None else "NORMAL"),
        }
        cache = getattr(self, "_resource_cache", None)
        sp = getattr(self, "storage_protection", None)
        pres = getattr(self, "resource_budget", None)
        # Si el hilo del governor aún no ha publicado su primera instantánea
        # (p. ej. status() llamado antes de run()), se refresca una vez aquí
        # con operaciones acotadas (flock con timeout), nunca bloqueante.
        need_budget = pres is not None and not (cache or {}).get("budget")
        need_storage = sp is not None and (cache is None or "storage" not in cache)
        if cache is None or need_budget or need_storage:
            try:
                self._refresh_resource_cache()
                cache = self._resource_cache or {}
            except Exception:  # noqa: BLE001
                cache = cache or {}
        if sp is None:
            out["storage"] = {"enabled": False}
        else:
            out["storage"] = cache.get("storage") or {"enabled": True}
        if pres is not None:
            out["budget"] = cache.get("budget") or {}
        return out

    def _stage_profile_status(self) -> dict:
        """Estado del perfilado por etapa: compartido + hijos aislados."""
        prof = getattr(self, "stage_profiler", None)
        enabled = bool(prof is not None and getattr(prof, "enabled", False))
        out: dict = {"enabled": enabled,
                     "stages": prof.snapshot() if enabled else {}}
        if enabled:
            hijos: dict[str, dict] = {}
            for rt in getattr(self, "runtimes", []) or []:
                sp = (getattr(rt.worker, "capture_stats", None) or {}).get(
                    "stage_profile")
                if isinstance(sp, dict) and sp:
                    hijos[str(rt.spec.camera_id)] = sp
            if hijos:
                out["capture_children"] = hijos
        return out

    def _effective_flags_status(self) -> dict:
        """Flag/fuente efectivos de los interruptores globales (V4/S01).

        Solo nombres de flag, valor y origen (environ/dotenv/default); nunca
        el entorno completo ni secretos.
        """
        cached = getattr(self, "_eff_flags_cache", None)
        if cached is not None:
            return cached
        try:
            from motor.core import rescue_policy as rp
            from motor.core.env import describe_pref
            cfg = getattr(self, "_cfg", None)
            out = {"rescue": rp.effective_flags(cfg)}
            others = {
                "RF_MOTION_ADAPTIVE": ("bool", False),
                "RF_ADAPTIVE_FPS": ("bool", False),
                "RF_MOTION_SEGURIDAD_S": ("float", 0.0),
                "RF_MULTISCALE_DETECT": ("bool", False),
                "RF_AE_ENABLED": ("bool", False),
                "RF_AE": ("bool", False),
                "RF_AE_SHADOW": ("bool", True),
                "RF_F4_RETRO_BUFFER": ("bool", False),
                "RF_F4_RETRO_CAMERAS_FORZAR": ("bool", False),
                "RF_CAPTURE_PROFILE_APPLY": ("bool", False),
                "RF_PRESERVE_NATIVE_RESOLUTION": ("bool", False),
                "RF_EVIDENCE_STATES_V3": ("bool", False),
                "RF_KEEP_LOW_QUALITY": ("bool", False),
                "RF_BEST_PHOTO_V3": ("bool", False),
                "RF_RESOURCE_GOVERNOR": ("bool", False),
                "RF_STORAGE_PROTECTION": ("bool", False),
                "RF_BROKER_PRIORITY_V2": ("bool", False),
                "RF_STREAM_CAPTURE_MAX_FPS": ("float", 0.0),
                # V4.6 F02/F03: flags de integridad y asistencia HQ DIRECTA
                # efectivos en el proceso en marcha (los verifica el smoke).
                "RF_PURITY_QUARANTINE_VETO": ("bool", True),
                "RF_MERGE_IMPURE_DST_GUARD": ("bool", True),
                "RF_MERGE_SIDE_MOVING": ("bool", True),
                "RF_MERGE_SINGLETON_SAME_CAM": ("bool", False),
                "RF_HQ_IDENTITY_ASSIST": ("bool", True),
                "RF_HQ_ASSIST_REQUIRE_HQ_OFFER": ("bool", True),
                "RF_HQ_ASSIST_REQUIRE_SAME_TRACK": ("bool", True),
                "RF_HQ_ASSIST_SHADOW": ("bool", False),
                # V4.9: flags de captura HQ histórica efectivos en el proceso.
                "RF_HQ_HISTORY": ("bool", False),
                "RF_HQ_HISTORY_WINDOW_S": ("float", 45.0),
                "RF_HQ_HISTORY_MAX_WINDOW_S": ("float", 60.0),
                "RF_HQ_HISTORY_POST_S": ("float", 2.5),
                "RF_HQ_HISTORY_REQUIRE_GEOMETRY": ("bool", True),
                "RF_HQ_HISTORY_SHADOW": ("bool", False),
            }
            for key, (kind, default) in others.items():
                out[key] = describe_pref(None, key, kind, default)
            self._eff_flags_cache = out
            return out
        except Exception:  # noqa: BLE001 — el informe nunca rompe el estado
            return {}

    def _git_head_sha(self) -> str:
        """SHA de git HEAD del checkout que ejecuta este proceso (cacheado)."""
        cached = getattr(self, "_git_sha_cache", None)
        if cached is not None:
            return cached
        try:
            import subprocess as _sp
            out = _sp.check_output(
                ["git", "-C", PROYECTO, "rev-parse", "HEAD"],
                stderr=_sp.DEVNULL, timeout=5)
            sha = out.decode("ascii", "replace").strip()
        except Exception:  # noqa: BLE001
            sha = ""
        self._git_sha_cache = sha
        return sha

    def _thread_limits_status(self) -> dict:
        """Límites de hilos efectivos, calculados una sola vez tras arrancar."""
        cached = getattr(self, "_thread_limits_cache", None)
        if cached is None:
            cached = effective_thread_limits()
            self._thread_limits_cache = cached
        return cached

    def _events_trigger_status(self) -> dict:
        """V4/S11: eventos cerrados por desencadenante exclusivo agregado."""
        total: dict[str, int] = {}
        for rt in getattr(self, "runtimes", []) or []:
            counts = getattr(rt.worker, "event_trigger_counts", {}) or {}
            for k, v in counts.items():
                try:
                    total[str(k)] = total.get(str(k), 0) + int(v)
                except (TypeError, ValueError):
                    continue
        return total

    def status(self) -> dict:
        sample_started = time.time()
        cameras = []
        now = time.time()
        for rt in self.runtimes:
            last_frame_ts = float(getattr(rt.worker, "last_frame_ts", 0.0) or 0.0)
            cam_pub = dict(rt.spec.public())
            worker_note = getattr(rt.worker, "stream_motion_note", "")
            eff = getattr(rt.worker, "stream_effective", None)
            if isinstance(eff, dict) and eff:
                prof_eff = eff.get("profile") or {}
                if prof_eff:
                    cam_pub["stream_profile"] = {
                        "channel": str(prof_eff.get("channel", "")),
                        "subtype": str(prof_eff.get("subtype", "")),
                        "route": str(prof_eff.get("route", "")),
                    }
                cam_pub["stream_effective"] = dict(eff)
                if eff.get("note"):
                    worker_note = str(eff.get("note"))
            if worker_note:
                cam_pub["stream_motion_note"] = worker_note
            cameras.append({
                **cam_pub,
                "frames": rt.worker.frames,
                "events": rt.worker.events,
                "crossings": int(getattr(rt.worker, "crossings", 0)),
                "crossing_error": getattr(rt.worker, "last_crossing_error", ""),
                "buffer": rt.buffer.stats(),
                "error": rt.error,
                "last_frame_ts": last_frame_ts or None,
                "frame_age_s": (round(now - last_frame_ts, 1)
                                if last_frame_ts > 0 else None),
                "reconnects": int(getattr(rt.worker, "reconnects", 0)),
                "last_error": getattr(rt.worker, "last_error", ""),
                "capture_dropped": int(getattr(rt.worker, "capture_dropped", 0)),
                "capture_lag_s": float(getattr(rt.worker, "capture_lag_s", 0.0)),
                "processed_fps_15s": rt.worker.processed_fps(15.0),
                "processed_fps_60s": rt.worker.processed_fps(60.0),
                # V4/S10: trabajo real de codificación/calidad por cámara.
                "jpeg_encodes": int(getattr(rt.worker, "jpeg_encodes", 0)),
                "quality_calls": int(getattr(rt.worker, "quality_calls", 0)),
                "quality_errors": int(getattr(rt.worker, "quality_errors", 0)),
                "adaptive": (rt.worker.adaptive_stats()
                             if hasattr(rt.worker, "adaptive_stats") else {}),
                "capture": dict(getattr(rt.worker, "capture_stats", {}) or {}),
            })
        # V4.12: los taps HQ siguen a la captura (no se mantiene una conexión
        # RTSP principal para una cámara que no entrega fotogramas).
        try:
            self._reconciliar_taps_hq(cameras, now)
        except Exception:  # noqa: BLE001 — nunca rompe el estado
            pass
        spool_stats = self.spool.stats()
        status = {
            "mode": self.mode,
            "generation": self.generation,
            "instance": self.instance,
            "started_at": self.started_at,
            # V4.6 F02: SHA del codigo que ejecuta este proceso + marca de
            # arranque en segundos epoch para detectar codigo obsoleto.
            "sha": self._git_head_sha(),
            "started_epoch": self.started_at,
            "elapsed_s": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
            "cameras": cameras,
            "candidates": {
                "accepted": self.accepted,
                "duplicates": self.duplicates,
                "full": self.full,
                "shed": self.shed,
                # Frescura/backpressure del broker (causas separadas).
                "stale": self.stale,
                "replaced": self.replaced,
            },
            "events": {"total": self.events,
                       "kept_evidence": self.events_kept,
                       "triggers": self._events_trigger_status()},
            "crossings": self._crossings_status(),
            "clips": (self.clip_writer.stats() if self.clip_writer else None),
            "inference": self._inference_status(),
            "inference_process": (self.infer_process.snapshot()
                                  if self.infer_process is not None else None),
            "thumbnails": (self._thumb_writer.stats()
                           if getattr(self, "_thumb_writer", None) is not None
                           else None),
            "lifecycle": {"stop_reason": self.stop_reason or None},
            # F2: estado de las zonas de caras por cámara (no rompe la clave
            # `inference`; es información adicional para medir la fase).
            "facezones": (self.inference_worker.facezones_status()
                          if self.inference_worker else {}),
            "consolidation": self.consolidation_status(),
            "hq": ({"manager": self._hq_mgr.snapshot(),
                    "candidates": getattr(self, "_hq_counts", {}),
                    # V4.7 B01: fotogramas HQ sin pase asociado descartados de
                    # forma explicita y contabilizada (no reutilizados).
                    "orphan_discarded": int(getattr(
                        self, "_hq_orphan_discarded", 0)),
                    "retro_skipped": int(getattr(
                        self, "_hq_retro_skipped", 0))}
                   if getattr(self, "_hq_mgr", None) is not None
                   else {"enabled": False,
                         "orphan_discarded": int(getattr(
                             self, "_hq_orphan_discarded", 0)),
                         "retro_skipped": int(getattr(
                             self, "_hq_retro_skipped", 0))}),
            "hq_first": {
                "bypassed": int(getattr(self, "_hq_first_bypassed", 0)),
                "rate_limited": int(getattr(self, "_hq_first_rate_limited", 0)),
                "tokens": round(float(getattr(self, "_hq_first_tokens", 0.0)), 3),
                "rate_per_s": float(getattr(self, "_hq_first_rate", 0.0)),
                "burst": float(getattr(self, "_hq_first_burst", 0.0)),
            },
            "gov_second": {
                "allowed": int(getattr(self, "_gov_second_allowed", 0)),
                "rate_limited": int(getattr(self, "_gov_second_rate_limited", 0)),
                "duplicate_blocked": int(getattr(
                    self, "_gov_second_duplicate_blocked", 0)),
                "tokens": round(float(getattr(self, "_gov_second_tokens", 0.0)), 3),
            },
            "broker": self.broker.stats(),
            "spool": {
                "pending": spool_stats.pending,
                "claimed": spool_stats.claimed,
                "applied": spool_stats.applied,
                "dead_letter": spool_stats.dead_letter,
                "bytes": spool_stats.bytes_total,
                "usage_pct": spool_stats.usage_pct,
                "over_quota": spool_stats.over_quota,
                "oldest_pending_s": spool_stats.oldest_pending_s,
                "rejected": spool_stats.rejected,
                "expired_retention": spool_stats.expired_retention,
                "updated_at": spool_stats.updated_at,
                "reconciled": spool_stats.reconciled,
            },
            # V3/F1: perfilado por etapa (wall+CPU, media/P50/P95/máx/n) y
            # evidencia de límites efectivos de hilos del proceso.
            "stage_profile": self._stage_profile_status(),
            # V4/S06: los límites de hilos no cambian tras el arranque; antes
            # se volvía a sondear threadpoolctl (cargando ctypes de cada
            # librería) en cada snapshot de estado (cada 15 s por proceso).
            "threads": self._thread_limits_status(),
            "resources": self._resource_status(),
            # V4.9: embudo completo de la captura HQ histórica (por cámara y
            # global) — taps/ventanas/frames/caras/asociadas/candidatos.
            "hq_history": ({
                **self.hq_history_service.stats(),
                "delivered": dict(getattr(self, "_hq_history_counts", {})),
                "presence": dict(getattr(self, "_hq_presence_counts", {})),
                "live_skipped": int(getattr(self, "_hq_live_skipped", 0)),
            } if getattr(self, "hq_history_service", None) is not None
                else {"enabled": False,
                      "init_error": getattr(self, "_hq_history_init_error", ""),
                      "live_skipped": int(getattr(self, "_hq_live_skipped", 0))}),
            "retro": ({
                "enabled": True,
                **self.retro_service.stats(),
                "taps": {cid: dict(getattr(t, "stats", {}) or {})
                         for cid, t in getattr(self, "_retro_taps", {}).items()},
            } if getattr(self, "retro_service", None) is not None
                else {"enabled": False}),
            "capture_max_fps": self.capture_max_fps,
            # V4/S01: flags/fuentes efectivos (solo interruptores globales).
            "effective_flags": self._effective_flags_status(),
            # V4.1/R02.4: latido ligero por componente (distingue proceso vivo,
            # captura, cámara entregando, inferencia y monitorización).
            "heartbeat": self._heartbeat_status(),
            # V4.1/R02.5: inicio/fin del muestreo para detectar estados lentos.
            "status_sample": {
                "started_at": sample_started,
                "ended_at": time.time(),
                "duration_s": round(time.time() - sample_started, 3),
            },
            "ts": time.time(),
        }
        # Umbral del watchdog para "inferencia bloqueada con cola pendiente".
        # Con la máquina saturada una sola decisión puede pasar de 90 s (p95
        # medido 87 s, candado de decisión hasta 145 s): el reinicio no arregla
        # la lentitud y tira las sesiones/candidatos en memoria (todo lo
        # diferido acaba en sin_rostro). Se hace configurable; default 90.
        try:
            _stall = float(os.environ.get("RF_INFERENCE_STALL_CRITICAL_S",
                                          "") or 90.0)
        except (TypeError, ValueError):
            _stall = 90.0
        status["health"] = evaluate_health(
            status, warmup_s=self.warmup_s,
            inference_stall_critical_s=_stall)
        self._last_status_ts = time.time()
        return status

    def _heartbeat_status(self) -> dict:
        now_mono = time.monotonic()
        now_wall = time.time()
        cams_con_frames = []
        for rt in self.runtimes:
            lf = float(getattr(rt.worker, "last_frame_ts", 0.0) or 0.0)
            if lf > 0 and (now_wall - lf) <= 30.0:
                cams_con_frames.append(str(rt.spec.camera_id))
        w = getattr(self, "inference_worker", None)
        inf_hb = None
        if w is not None:
            try:
                inf_hb = w.health().get("heartbeat_age_s")
            except Exception:  # noqa: BLE001
                inf_hb = None
        return {
            "pid": os.getpid(),
            "generation": self.generation,
            "runner_cycle_age_s": round(max(0.0, now_mono - self._last_cycle_mono), 2),
            "governor_sample_age_s": (
                round(max(0.0, now_mono - self._last_gov_sample_mono), 2)
                if self._last_gov_sample_mono is not None else None),
            "status_written_age_s": (
                round(max(0.0, now_wall - self._last_status_ts), 2)
                if self._last_status_ts else None),
            "inference_heartbeat_age_s": inf_hb,
            "cameras_con_frames_30s": len(cams_con_frames),
            "inference_alive": (bool(self._inference_threads) and
                                any(th.is_alive() for th in self._inference_threads)
                                if getattr(self, "_inference_threads", None) else None),
        }


def _stall_dump_loop(runner, local, stop) -> None:
    """Vuelca pilas con py-spy cuando el latido de la inferencia envejece.

    No toca el proceso (--nonblocking), deja evidencia en motor/logs y como
    mucho un volcado cada RF_STALL_DUMP_COOLDOWN_S segundos (conserva 5).
    """
    try:
        interval = float(os.environ.get("RF_STALL_DUMP_CHECK_S", "5") or 5)
        threshold = float(os.environ.get("RF_STALL_DUMP_AGE_S", "30") or 30)
        cooldown = float(os.environ.get(
            "RF_STALL_DUMP_COOLDOWN_S", "300") or 300)
    except (TypeError, ValueError):
        interval, threshold, cooldown = 5.0, 30.0, 300.0
    import shutil
    binp = os.path.join(sys.prefix, "bin", "py-spy")
    if not os.path.exists(binp):
        binp = shutil.which("py-spy") or ""
    if not binp:
        return
    outdir = os.path.join(PROYECTO, "motor", "logs")
    last = 0.0
    while not stop.wait(interval):
        try:
            w = getattr(runner, "inference_worker", None)
            if w is None:
                continue
            hb = float((w.health() or {}).get("heartbeat_age_s") or 0.0)
            now = time.time()
            if hb < threshold or (now - last) < cooldown:
                continue
            last = now
            fn = os.path.join(outdir, f"stall_dump_{local}_{int(now)}.txt")
            res = subprocess.run(
                [binp, "dump", "--pid", str(os.getpid()), "--nonblocking"],
                capture_output=True, text=True, timeout=25)
            os.makedirs(outdir, exist_ok=True)
            with open(fn, "w", encoding="utf-8") as fh:
                fh.write(f"heartbeat_age_s={hb}\n")
                fh.write(res.stdout or "")
                if res.stderr:
                    fh.write("\n--- stderr ---\n")
                    fh.write(res.stderr)
            try:
                old = sorted(
                    (f for f in os.listdir(outdir)
                     if f.startswith(f"stall_dump_{local}_")),
                    key=lambda n: os.path.getmtime(os.path.join(outdir, n)))
                for f in old[:-5]:
                    os.unlink(os.path.join(outdir, f))
            except Exception:  # noqa: BLE001
                pass
            print(f"[stream] atasco: latido {hb:.1f}s -> {fn}",
                  file=sys.stderr)
        except Exception:  # noqa: BLE001 — el vigilante nunca rompe el motor
            continue


def write_status(path: str, status: dict) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(status, fh, ensure_ascii=False)
    os.replace(tmp, path)


def _print_status(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as fh:
            print(json.dumps(json.load(fh), ensure_ascii=False, indent=2))
        return 0
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error leyendo estado: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    # Overrides de carga desde `.env` (sin tocar la unit de systemd):
    #   RF_STREAM_MAX_FPS / RF_STREAM_MIN_GAP_MS / RF_STREAM_SHED_ABOVE /
    #   RF_STREAM_CLIP_FRAMES / RF_STREAM_BROKER_MAX /
    #   RF_STREAM_BROKER_PER_CAM / RF_STREAM_MAX_FRAME_AGE_S.
    #   Un flag explícito en la línea de comandos manda.
    from motor.core.env import get_float as _gf, get_int as _gi

    def _env_str(nombre: str, defecto: str) -> str:
        return os.environ.get(nombre, defecto) or defecto

    # Topes de hilos del proceso (OpenCV/Torch) ANTES de cargar modelos: 11
    # capturas + 3 inferencias con pools por defecto saturaban la CPU.
    try:
        from motor.core.threads import limit_threads

        limit_threads()
    except Exception:  # noqa: BLE001 — sin cv2/torch se sigue igual
        pass

    ap = argparse.ArgumentParser(description="Runner del pipeline de stream")
    ap.add_argument("--mode", choices=MODES, default="shadow")
    ap.add_argument("--camaras", default=None, help="ids separados por coma")
    ap.add_argument("--specs-json", default=None, help="cámaras desde JSON (offline/tests)")
    ap.add_argument("--local", type=int, default=None,
                    help="local_id a capturar (multi-local: un proceso por local)")
    ap.add_argument("--local-name", default=None,
                    help="nombre del local a capturar (se resuelve a id vía BD)")
    ap.add_argument("--minutes", type=float, default=None)
    ap.add_argument("--resize", type=float, default=0.5)
    ap.add_argument("--spool-root", default=None)
    ap.add_argument("--clip-root", default=None)
    ap.add_argument("--clip-retention-days", type=float,
                    default=_env_flag_float("RF_CLIP_RETENTION_DAYS", 4.0),
                    help="días de retención de stream_clips (.mp4, sidecar y "
                         "frames_dump); por defecto 4 (D1 V4.3)")
    ap.add_argument("--clip-frames", type=int,
                    default=_env_flag_int("RF_STREAM_CLIP_FRAMES", 12),
                    help="fotogramas JPEG por clip para el oráculo de pases (0 = off)")
    ap.add_argument("--status-file", default=os.path.join(PROYECTO, "motor/logs/stream_status.json"))
    ap.add_argument("--status-every", type=float, default=15.0)
    ap.add_argument("--status", action="store_true", help="imprime el último estado y sale")
    ap.add_argument("--no-abort", action="store_true",
                    help="no detenerse aunque la salud sea crítica (solo authority)")
    ap.add_argument("--no-inference", action="store_true",
                    help="en authority, no consumir candidatos (solo captura/clips)")
    ap.add_argument("--det-low", type=int, default=None,
                    help="resolución de la primera etapa de detección "
                         "(por defecto RF_STREAM_DET_LOW del .env, 640)")
    ap.add_argument("--inf-workers", type=int, default=3,
                    help="hilos de inferencia en authority")
    ap.add_argument("--max-fps", type=float,
                    default=_env_flag_float("RF_STREAM_MAX_FPS", 8.0),
                    help="tope de fps de decodificación/proceso por cámara (0 = sin "
                         "tope). Debe alinearse con el fps configurado en la cámara: "
                         "procesar por encima del fps real no añade frames y gasta CPU.")
    ap.add_argument("--buffer-fps", type=float,
                    default=_env_flag_float("RF_STREAM_BUFFER_FPS", 2.0),
                    help="fps de JPEG de fotogramas no candidatos (búfer/clip)")
    ap.add_argument("--capture-tcp", type=int, choices=(0, 1), default=1,
                    help="transporte RTSP del capturador: 1=TCP (defecto, evita frames "
                         "corruptos por pérdida UDP), 0=UDP")
    ap.add_argument("--capture-backend", choices=("thread", "isolated", "hybrid"),
                    default=_env_str("RF_STREAM_CAPTURE_BACKEND", "thread"),
                    help="backend de captura: thread (hilo), isolated (proceso por "
                         "cámara) o hybrid (aislado sólo --isolated-cameras)")
    ap.add_argument("--isolated-cameras",
                    default=_env_str("RF_STREAM_ISOLATED_CAMERAS", ""),
                    help="ids separados por coma que usan captura aislada en hybrid")
    ap.add_argument("--decoder-threads", type=int,
                    default=_env_flag_int("RF_STREAM_DECODER_THREADS", 1),
                    help="hilos del decoder por cámara (0 = criterio de OpenCV)")
    ap.add_argument("--capture-max-fps", type=float,
                    default=_env_flag_float("RF_STREAM_CAPTURE_MAX_FPS", 0.0),
                    help="tope de lecturas/decodificaciones RTSP por segundo "
                         "y cámara (0 = sin límite; recomendado 8 con max-fps 8)")
    ap.add_argument("--reconnect-jitter", type=float,
                    default=_env_flag_float("RF_STREAM_RECONNECT_JITTER", 0.25),
                    help="jitter relativo del backoff de reconexión (0 = sin jitter)")
    ap.add_argument("--startup-spread", type=float,
                    default=_env_flag_float("RF_STREAM_STARTUP_SPREAD_S", 5.0),
                    help="segundos de reparto al abrir cámaras tras un reinicio")
    ap.add_argument("--max-event-s", type=float, default=180.0,
                    help="duración máxima de un evento antes de cerrarlo")
    ap.add_argument("--early-motion", type=int, choices=(0, 1),
                    default=_env_flag_int("RF_STREAM_EARLY_MOTION", 1),
                    help="abrir evento con el primer fotograma con movimiento "
                         "(1=defecto; evita perder pases cortos/lejanos)")
    ap.add_argument("--shed-above", type=int,
                    default=_env_flag_int("RF_STREAM_SHED_ABOVE", 150),
                    help="cola a partir de la cual se descartan mejoras (0 = nunca)")
    ap.add_argument("--broker-max", type=int,
                    default=_env_flag_int("RF_STREAM_BROKER_MAX", 64),
                    help="tope global de candidatos pendientes de inferencia")
    ap.add_argument("--broker-per-cam", type=int,
                    default=_env_flag_int("RF_STREAM_BROKER_PER_CAM", 2),
                    help="tope de candidatos pendientes por cámara (freshness)")
    ap.add_argument("--max-frame-age", type=float,
                    default=_env_flag_float("RF_STREAM_MAX_FRAME_AGE_S", 30.0),
                    help="edad máxima (s) de un fotograma para inferirse; "
                         "más viejo se descarta (0 = sin caducidad)")
    ap.add_argument("--min-gap-ms", type=int,
                    default=_env_flag_int("RF_STREAM_MIN_GAP_MS", 2000),
                    help="ritmo máximo por cámara entre candidatos (0 = sin tope)")
    ap.add_argument("--burst-ms", default=_env_str(
                    "RF_STREAM_BURST_MS", "0,500,1200,2500"),
                    help="ráfaga inicial por evento: tiempos mínimos en ms desde "
                         "el inicio para los primeros candidatos (solo levanta "
                         "--min-gap-ms). Vacío, 0 u off = sin ráfaga")
    ap.add_argument("--no-crossings", action="store_true",
                    help="no detectar cruces de línea (ahorra CPU; solo captura)")
    args = ap.parse_args(argv)

    if args.status:
        return _print_status(args.status_file)

    filtro = {c.strip() for c in args.camaras.split(",")} if args.camaras else None
    # Multi-local (spec 47): resuelve el local a capturar. Un proceso sirve a un
    # solo local; `--local-name` evita fijar el id numérico (dato) en la unit.
    local = args.local
    if local is None and args.local_name:
        try:
            r = subprocess.run(
                ["php", os.path.join(PROYECTO, "ws.php"),
                 "local_id_por_nombre", args.local_name],
                capture_output=True, text=True, timeout=30, cwd=PROYECTO,
            )
            local = int((r.stdout or "0").strip() or 0) or None
        except (subprocess.SubprocessError, OSError, ValueError):
            local = None
        if not local:
            print(f"local no encontrado: {args.local_name}", file=sys.stderr)
            return 2
    if args.specs_json:
        specs = load_specs_from_json(args.specs_json, filtro)
        if local:
            specs = [s for s in specs if s.local_id == int(local)]
    else:
        specs = load_specs_from_casa(filtro, local=local)
    if not specs:
        print("sin cámaras disponibles", file=sys.stderr)
        return 2

    lines_provider = None
    if not args.no_crossings:
        lines_provider = lambda cam: load_lineas_from_ws(cam, PROYECTO)  # noqa: E731

    try:
        runner = StreamRunner(
            specs, mode=args.mode, spool_root=args.spool_root,
            clip_root=args.clip_root, clip_retention_days=args.clip_retention_days,
            clip_frames_dump=args.clip_frames,
            resize=args.resize,
            inference=(args.mode == "authority" and not args.no_inference),
            det_size_low=args.det_low,
            inference_workers=args.inf_workers,
            max_fps=args.max_fps,
            capture_tcp=bool(args.capture_tcp),
            capture_backend=args.capture_backend,
            isolated_cameras=[c.strip() for c in
                              (args.isolated_cameras or "").split(",") if c.strip()],
            decoder_threads=args.decoder_threads,
            capture_max_fps=args.capture_max_fps,
            reconnect_jitter=args.reconnect_jitter,
            startup_spread_s=args.startup_spread,
            buffer_fps=args.buffer_fps,
            early_motion_trigger=bool(args.early_motion),
            max_event_s=args.max_event_s,
            shed_above=args.shed_above,
            broker_max_items=args.broker_max,
            broker_max_per_camera=args.broker_per_cam,
            max_frame_age_s=args.max_frame_age,
            selector_min_gap_ms=args.min_gap_ms,
            selector_burst_ms=parse_burst_ms(args.burst_ms),
            project_root=PROYECTO,
            lines_provider=lines_provider,
            forced_local_id=local,
        )
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3

    stop = threading.Event()

    def _sig(_signum, _frame):
        runner.stop_reason = runner.stop_reason or f"signal {_signum}"
        stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    # Vigilante de atascos: si el latido de la inferencia envejece, vuelca las
    # pilas (py-spy --nonblocking) para diagnosticar candados con evidencia.
    threading.Thread(target=_stall_dump_loop,
                     args=(runner, local, stop), daemon=True,
                     name="stall-dump").start()

    # Último estado bueno: al parar NO se recalcula la salud con los hilos ya
    # terminados (eso pintaba un `critical: sin workers` falso que podía hacer
    # que un vigilante externo reiniciara en bucle).
    last: dict = {}

    # V4.12: parada FORZADA si el cierre ordenado se queda atascado.
    # El 29-dic el watchdog pidió parar y el proceso quedó vivo con systemd en
    # `active` durante 18 h: una parada que no termina es una captura perdida
    # hasta que alguien mira. Pasado `RF_STREAM_STOP_GRACE_S` desde la orden de
    # parada se escribe el estado final y se sale con `os._exit(0)` para que
    # systemd (Restart=always) relance con código limpio.
    _grace = _env_flag_float("RF_STREAM_STOP_GRACE_S", 20.0)
    _stop_done = {"ok": False}

    def _forced_exit_watchdog():
        stop.wait()
        if _grace <= 0:
            return
        deadline = time.monotonic() + float(_grace)
        while not _stop_done["ok"] and time.monotonic() < deadline:
            time.sleep(0.2)
        if _stop_done["ok"]:
            return
        try:
            final_w = dict(last.get("st") or {})
            final_w["lifecycle"] = {
                "stop_reason": runner.stop_reason or "parada forzada",
                "stopping": True, "forced_exit": True,
                "grace_s": float(_grace)}
            final_w["ts"] = time.time()
            write_status(args.status_file, final_w)
        except Exception:  # noqa: BLE001
            pass
        try:
            print("[stream] parada forzada tras %.1fs (cierre atascado): "
                  "%s" % (float(_grace), runner.stop_reason or "sin motivo"),
                  file=sys.stderr)
            sys.stderr.flush()
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)

    threading.Thread(target=_forced_exit_watchdog, daemon=True,
                     name="stop-watchdog").start()

    def _status_loop():
        while not stop.is_set():
            try:
                prof = getattr(runner, "stage_profiler", None)
                prof_on = bool(prof is not None and getattr(prof, "enabled", False))
                t_wall = time.perf_counter() if prof_on else 0.0
                t_cpu = cpu_now() if prof_on else 0.0
                st = runner.status()
                write_status(args.status_file, st)
                if prof_on:
                    prof.add("status_write", time.perf_counter() - t_wall,
                             cpu_now() - t_cpu)
                last["st"] = st
                # Solo se detiene ante un fallo REAL (`restart_required`). La
                # saturación recuperable queda como `degraded`: el backpressure
                # ya descarta trabajo obsoleto y reiniciar no arregla nada.
                if (args.mode == "authority" and not args.no_abort
                        and (st["health"].get("restart_required")
                             or st["health"].get("restart_recommended"))):
                    runner.stop_reason = ("health: "
                                          + "; ".join(st["health"]["reasons"]))
                    print("[stream] fallo real, deteniendo: "
                          + "; ".join(st["health"]["reasons"]), file=sys.stderr)
                    stop.set()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            stop.wait(max(1.0, args.status_every))

    th = threading.Thread(target=_status_loop, daemon=True)
    th.start()
    runner.run(minutes=args.minutes, stop=stop)
    if not runner.stop_reason and args.minutes:
        runner.stop_reason = "deadline"
    stop.set()
    # Estado final: se conserva el último bueno (saturación/fallo reales) y solo
    # se anota la causa de la parada. Recalcular aquí con los hilos ya cerrados
    # marcaría "sin workers" siempre.
    final = dict(last.get("st") or runner.status())
    final["lifecycle"] = {"stop_reason": runner.stop_reason or None,
                          "stopping": True}
    final["ts"] = time.time()
    write_status(args.status_file, final)
    _stop_done["ok"] = True
    print(f"[stream] parada: {runner.stop_reason or 'sin motivo registrado'}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    # V4.12: salida directa. El 29-dic el proceso se colgó DESPUÉS de que
    # `main()` terminase, al apagar el intérprete (espera a hilos de
    # `concurrent.futures`): el vigilante ya estaba desarmado y systemd lo veía
    # `active` 18 h. `os._exit` evita ese apagado ordenado que puede bloquear.
    _rc = 0
    try:
        _rc = int(main() or 0)
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass
        os._exit(_rc)
