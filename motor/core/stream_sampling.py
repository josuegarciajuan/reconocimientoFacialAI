"""Estrategias de muestreo de caras sobre un flujo continuo — motor/core/stream_sampling.py

Implementa las estrategias A-E de la Fase 2 del plan (`/root/.opencode/plan/2026-12-01-...`)
y la F (ventana + mejor candidato por calidad, F2b). Todas comparten la misma entrada
(frame, t) y la misma salida (detecciones), cambiando SOLO cuándo se llama al detector caro.
Eso permite medir en el banco offline recall y coste con el mismo código que correrá en el
lector en directo de la Fase 3.

Contrato del detector caro (inyectable, para tests y para `analyze` real):

    def detect(frame, roi=None) -> list[tuple[bbox, kps|None]]

- `bbox`: (x1, y1, x2, y2) en coordenadas del frame completo.
- `kps`: landmarks (5x2) si están disponibles; opcional. La calidad de la cara la mide el
  llamador con `face_sharpness`/`quality.py`; aquí las estrategias solo deciden CUÁNDO
  se infiere. El detector barato (`cheap_detect`) tiene el mismo contrato y se usa como
  puerta (B) y en el análisis de ROI.

La calidad a nivel de FRAME (sin cara) la calcula `FrameQualityScorer` (frame_quality.py).
"""
from __future__ import annotations

import collections
import dataclasses
from dataclasses import dataclass, field

import cv2
import numpy as np

from .face_tracker import FaceTracker
from .frame_quality import FrameQuality, FrameQualityScorer
from .motion import hay_movimiento


@dataclass
class StreamFrameResult:
    detections: list = field(default_factory=list)   # [(bbox, kps|None)]
    ran_detector: bool = False
    ran_cheap: bool = False
    quality: FrameQuality | None = None
    reason: str = ""


def as_array(frame):
    """Frame como ndarray (acepta ndarray, subclases y objetos con `__array__`)."""
    if isinstance(frame, np.ndarray):
        return frame
    conv = getattr(frame, "__array__", None)
    return np.asarray(conv() if callable(conv) else frame)


def _gray(frame):
    arr = as_array(frame)
    return cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY) if arr.ndim == 3 else arr


class SamplingStrategy:
    """Base: contadores de coste y API `step()`."""

    name = "base"

    def __init__(self, fps: float = 10.0):
        self.fps = float(fps) if fps and fps > 0 else 10.0
        self.frames = 0
        self.detector_calls = 0
        self.cheap_calls = 0

    def reset(self) -> None:
        self.frames = 0
        self.detector_calls = 0
        self.cheap_calls = 0

    def step(self, frame, ts: float, detect, cheap_detect=None) -> StreamFrameResult:
        raise NotImplementedError

    # ------------------------------------------------------------------ helpers
    def _call_detector(self, frame, detect, roi=None) -> list:
        self.detector_calls += 1
        got = detect(frame, roi=roi) if roi is not None else detect(frame)
        out = []
        for d in got or []:
            if len(d) < 2:
                d = (d[0], None)
            out.append((d[0], d[1]))
        return out

    @property
    def calls_per_frame(self) -> float:
        return self.detector_calls / max(1, self.frames)

    @property
    def calls_per_second(self) -> float:
        return self.calls_per_frame * self.fps

    @property
    def effective_every(self) -> float:
        """`face_every` equivalente que habría hecho falta para el mismo coste."""
        return 1.0 / self.calls_per_frame if self.detector_calls else float("inf")


class StrategyAEveryN(SamplingStrategy):
    """A — línea base del modo clip: detector caro 1 de cada N (`face_every`)."""

    name = "A_face_every"

    def __init__(self, every: int = 2, fps: float = 10.0):
        super().__init__(fps)
        self.every = max(1, int(every))

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        if (self.frames - 1) % self.every:
            return StreamFrameResult()
        return StreamFrameResult(detections=self._call_detector(frame, detect),
                                 ran_detector=True, reason="cadencia")


class StrategyBTwoStage(SamplingStrategy):
    """B — pasada barata (det@640) como puerta; la cara solo si hay candidato."""

    name = "B_two_stage"

    def __init__(self, every: int = 1, fps: float = 10.0, roi_margin: float = 0.25):
        super().__init__(fps)
        self.every = max(1, int(every))
        self.roi_margin = float(roi_margin)

    def _roi_from(self, cheap: list, w: int, h: int):
        if not cheap:
            return None
        xs1 = min(float(b[0][0]) for b in cheap)
        ys1 = min(float(b[0][1]) for b in cheap)
        xs2 = max(float(b[0][2]) for b in cheap)
        ys2 = max(float(b[0][3]) for b in cheap)
        mw, mh = (xs2 - xs1) * self.roi_margin, (ys2 - ys1) * self.roi_margin
        return (max(0, int(xs1 - mw)), max(0, int(ys1 - mh)),
                min(w, int(xs2 + mw)), min(h, int(ys2 + mh)))

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        if cheap_detect is None or (self.frames - 1) % self.every:
            return StreamFrameResult()
        self.cheap_calls += 1
        cheap = list(cheap_detect(frame) or [])
        if not cheap:
            return StreamFrameResult(ran_cheap=True, reason="puerta_sin_cara")
        h, w = as_array(frame).shape[:2]
        roi = self._roi_from(cheap, w, h)
        return StreamFrameResult(detections=self._call_detector(frame, detect, roi=roi),
                                 ran_detector=True, ran_cheap=True, reason="puerta_cara")


class StrategyCTracked(SamplingStrategy):
    """C — detectar cada N y seguir con tracker (IoU + flujo óptico) entre medias."""

    name = "C_tracked"

    def __init__(self, every: int = 10, fps: float = 10.0, **tracker_kw):
        super().__init__(fps)
        self.every = max(1, int(every))
        self.scorer = FrameQualityScorer()
        self.tracker = FaceTracker(**tracker_kw)

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        g = _gray(frame)
        if ((self.frames - 1) % self.every) == 0:
            dets = self._call_detector(frame, detect)
            q = self.scorer.score(frame).score
            self.tracker.update(g, [(d[0], q, d[1]) for d in dets], ts)
            return StreamFrameResult(detections=dets, ran_detector=True, reason="cadencia")
        self.tracker.propagate(g, ts)
        return StreamFrameResult(reason="tracker")


class StrategyDQuality(SamplingStrategy):
    """D — C + no inferir en tracks ya resueltos (calidad suficiente) hasta que caduquen."""

    name = "D_quality"

    def __init__(self, every: int = 1, fps: float = 10.0, min_good_quality: float = 0.55,
                 quality_cooldown_s: float = 2.5, max_age: int = 25):
        super().__init__(fps)
        self.every = max(1, int(every))
        self.scorer = FrameQualityScorer()
        self.tracker = FaceTracker(min_good_quality=min_good_quality,
                                   quality_cooldown_s=quality_cooldown_s, max_age=max_age)

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        g = _gray(frame)
        q = self.scorer.score(frame)
        self.tracker.propagate(g, ts)
        due = ((self.frames - 1) % self.every) == 0
        if due and (not self.tracker.tracks or self.tracker.needs_detection(ts)):
            dets = self._call_detector(frame, detect)
            # La calidad de la CARA necesita el bbox: la mide el llamador (quality.py).
            # Aquí se propaga la calidad del FRAME como cota superior provisional.
            self.tracker.update(g, [(d[0], q.score, d[1]) for d in dets], ts)
            return StreamFrameResult(detections=dets, ran_detector=True, quality=q,
                                     reason="track_inestable")
        self.tracker.note_frame_quality(q.score, ts)
        return StreamFrameResult(quality=q, reason="track_estable")


class StrategyEWindowBest(SamplingStrategy):
    """E (F2b) — ventana + mejor candidato por calidad, con presupuesto K por ventana.

    Cada frame se puntúa barato con `FrameQualityScorer` (sin inferencia). La ventana
    (`window_s`) acumula candidatos; al cerrarse se pasa el detector caro solo a los K
    mejores. Se cierra antes de tiempo cuando hay alguien sin resolver y el frame actual
    ya es un buen candidato (`score >= min_candidate_quality`), lo que da respuesta rápida
    sin gastar una inferencia en un frame barrido.
    """

    name = "E_window_best"

    def __init__(self, window_s: float = 1.0, k: int = 1, fps: float = 10.0,
                 min_good_quality: float = 0.55, quality_cooldown_s: float = 2.5,
                 max_age: int = 25, min_candidate_quality: float = 0.6,
                 max_calls_per_window: int = 3,
                 scorer: FrameQualityScorer | None = None):
        super().__init__(fps)
        self.window_s = max(0.05, float(window_s))
        self.k = max(1, int(k))
        self.min_candidate_quality = float(min_candidate_quality)
        self.max_calls_per_window = max(1, int(max_calls_per_window))
        self.scorer = scorer or FrameQualityScorer()
        self.tracker = FaceTracker(min_good_quality=min_good_quality,
                                   quality_cooldown_s=quality_cooldown_s, max_age=max_age)
        self._window_start: float | None = None
        self._candidates: list[tuple[float, object, FrameQuality]] = []

    def reset(self) -> None:
        super().reset()
        self.tracker.reset()
        self.scorer.reset()
        self._window_start = None
        self._candidates = []

    def _flush(self, ts: float, detect, budget: int) -> tuple[list, int, int]:
        cand = self._candidates
        self._candidates = []
        n = len(cand)
        cand.sort(key=lambda c: c[0], reverse=True)
        dets_out: list = []
        picked = 0
        for score, cand_frame, cand_q in cand:
            if picked >= budget:
                break
            # Si ya hay un track resuelto que no toca revisar, no se gasta presupuesto.
            if picked > 0 and self.tracker.tracks and not self.tracker.needs_detection(ts):
                break
            dets = self._call_detector(cand_frame, detect)
            self.tracker.update(_gray(cand_frame),
                                [(d[0], float(score), d[1]) for d in dets], ts)
            dets_out.extend(dets)
            picked += 1
        return dets_out, picked, n

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        q = self.scorer.score(frame)
        self._candidates.append((q.score, frame, q))
        result = StreamFrameResult(quality=q)
        if self._window_start is None:
            self._window_start = ts
        tracker = self.tracker
        if tracker.tracks:
            tracker.propagate(_gray(frame), ts)
        unresolved = (not tracker.tracks) or any(
            t.best_quality < tracker.min_good_quality for t in tracker.tracks.values())
        urgent = unresolved and q.score >= self.min_candidate_quality
        window_full = (ts - self._window_start) >= self.window_s
        if urgent or window_full:
            # Urgente: todos los candidatos (respuesta rápida). Ventana: solo los K mejores.
            budget = len(self._candidates) if urgent else self.k
            budget = min(budget, self.max_calls_per_window)
            dets, picked, n = self._flush(ts, detect, budget)
            result.detections = dets
            result.ran_detector = picked > 0
            result.reason = ("urgente_" if urgent else "ventana_") + f"de_{n}"
            self._window_start = ts
        else:
            tracker.note_frame_quality(q.score, ts)
            result.reason = "acumulando_ventana"
        return result


def defaults_from_env(ruta: str | None = None) -> dict:
    """Parámetros de muestreo desde `.env` (`RF_STREAM_*`), con los defaults del código.

    Se usa en el banco y en el futuro lector en directo para que las pruebas y producción
    compartan exactamente los mismos valores sin duplicar constantes.
    """
    from .env import get, get_float, get_int

    return {
        "window_s": get_float(ruta, "RF_STREAM_WINDOW_S", 1.0),
        "k": get_int(ruta, "RF_STREAM_WINDOW_K", 1),
        "quality_cooldown_s": get_float(ruta, "RF_STREAM_QUALITY_COOLDOWN_S", 2.5),
        "min_good_quality": get_float(ruta, "RF_STREAM_MIN_GOOD_QUALITY", 0.55),
        "min_candidate_quality": get_float(ruta, "RF_STREAM_MIN_CANDIDATE_QUALITY", 0.6),
        "sharp_ref": get_float(ruta, "RF_BENCH_SHARP_REF", 200.0),
        "bench_dir": get(ruta, "RF_STREAM_BENCH_DIR", "motor/sandbox_stream/banco"),
    }


# ---------------------------------------------------------------------------
# V3/F6 — Frecuencia de análisis adaptativa y muestreo de seguridad
# ---------------------------------------------------------------------------


def _env_raw(nombre: str) -> str | None:
    """Valor de entorno: ``os.environ`` > `.env` > None."""
    import os
    raw = os.environ.get(nombre)
    if raw is None:
        try:
            from .env import load_env
            raw = load_env(None).get(nombre)
        except Exception:  # noqa: BLE001
            raw = None
    return raw


def _env_bool_f6(nombre: str, defecto: bool) -> bool:
    """Lee un flag booleano de entorno (`.env` como respaldo)."""
    raw = _env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return bool(defecto)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _env_float_f6(nombre: str, defecto: float) -> float:
    raw = _env_raw(nombre)
    if raw is None or str(raw).strip() == "":
        return float(defecto)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(defecto)


def adaptive_fps_enabled() -> bool:
    """Flag de FPS adaptativos (``RF_ADAPTIVE_FPS``, OFF por defecto)."""
    return _env_bool_f6("RF_ADAPTIVE_FPS", False)


def seguridad_interval_s() -> float:
    """Intervalo de muestreo de seguridad por cámara (``RF_MOTION_SEGURIDAD_S``).

    0 = desactivado (default). El muestreo de seguridad abre eventos aunque no
    haya movimiento; por eso su tasa se controla por intervalo y por fase
    determinista por cámara (reparto temporal).
    """
    return max(0.0, _env_float_f6("RF_MOTION_SEGURIDAD_S", 0.0))


@dataclass(frozen=True)
class AdaptiveFpsPolicy:
    """FPS de ANÁLISIS objetivo por estado (F6.3).

    Es el ritmo de análisis del worker (movimiento/selector), no la adquisición
    RTSP: el capturador sigue entregando el último fotograma fresco.

    La tabla no divide el coste de decodificación (F1 throttlea en origen);
    solo evita análisis de movimiento/cruces en estado de inactividad.
    """

    inactividad: float = 1.5
    incipiente: float = 4.0
    evento: float = 7.0
    evento_sin_rostro: float = 10.0
    rostro_ok: float = 3.0

    def fps_para(self, estado: str) -> float:
        tabla = {
            "inactividad": self.inactividad,
            "incipiente": self.incipiente,
            "evento": self.evento,
            "evento_sin_rostro": self.evento_sin_rostro,
            "rostro_ok": self.rostro_ok,
        }
        v = float(tabla.get(str(estado), self.inactividad))
        return max(0.1, v)

    @classmethod
    def desde_entorno(cls) -> "AdaptiveFpsPolicy":
        return cls(
            inactividad=_env_float_f6("RF_ADAPTIVE_FPS_INACTIVIDAD", 1.5),
            incipiente=_env_float_f6("RF_ADAPTIVE_FPS_INCIPIENTE", 4.0),
            evento=_env_float_f6("RF_ADAPTIVE_FPS_EVENTO", 7.0),
            evento_sin_rostro=_env_float_f6("RF_ADAPTIVE_FPS_SIN_ROSTRO", 10.0),
            rostro_ok=_env_float_f6("RF_ADAPTIVE_FPS_ROSTRO", 3.0),
        )


class AdaptiveFpsController:
    """Decide qué fotogramas se analizan según el estado y gestiona el
    muestreo de seguridad repartido en el tiempo entre cámaras.

    - `debe_procesar(ts, estado)`: True si toca analizar este fotograma
      (intervalo mínimo `1 / min(fps_max, policy.fps_para(estado))`). Un cambio
      de estado habilita análisis inmediato (respuesta rápida al abrir/cerrar
      evento y al pasar a movimiento incipiente).
    - `seguridad_due(camera_id, ts, intervalo_s)`: True si toca la comprobación
      periódica independiente del movimiento. La fase inicial se deriva del
      `camera_id` (CRC32) para que las cámaras no coincidan en el mismo instante.
    """

    def __init__(self, policy: AdaptiveFpsPolicy | None = None, *,
                 fps_max: float | None = None,
                 reloj: float = 0.0) -> None:
        self.policy = policy or AdaptiveFpsPolicy()
        self.fps_max = (float(fps_max) if fps_max and fps_max > 0 else None)
        self._estado: str | None = None
        self._ultimo_analisis: float | None = None
        self._ultima_seguridad: dict[str, float] = {}
        self._inicio_seguridad: dict[str, float] = {}
        self.analizados = 0
        self.omitidos = 0
        self.seguridad_disparos = 0

    def fps_objetivo(self, estado: str) -> float:
        fps = self.policy.fps_para(estado)
        if self.fps_max is not None:
            fps = min(fps, self.fps_max)
        return max(0.1, fps)

    def debe_procesar(self, ts: float, estado: str) -> bool:
        ts = float(ts)
        if estado != self._estado:
            self._estado = estado
            self._ultimo_analisis = ts
            self.analizados += 1
            return True
        if self._ultimo_analisis is None:
            self._ultimo_analisis = ts
            self.analizados += 1
            return True
        intervalo = 1.0 / self.fps_objetivo(estado)
        if (ts - self._ultimo_analisis) >= intervalo - 1e-9:
            self._ultimo_analisis = ts
            self.analizados += 1
            return True
        self.omitidos += 1
        return False

    @staticmethod
    def fase_camara(camera_id: str) -> float:
        """Fase determinista [0,1) por cámara (reparto temporal sin ráfagas).

        Para ids numéricos (inventario real de cámaras) usa la secuencia
        equidistribuida de la razón áurea, que evita cúmulos de varias cámaras
        en el mismo segundo. Para ids arbitrarios cae a CRC32 estable.
        """
        import zlib
        texto = str(camera_id)
        try:
            n = int(texto)
        except (TypeError, ValueError):
            crc = zlib.crc32(texto.encode("utf-8")) & 0xFFFFFFFF
            return (crc % 1000) / 1000.0
        # Fracción de n * phi^-1: reparto casi uniforme y determinista.
        return float((abs(n) * 0.6180339887498949) % 1.0)

    def seguridad_due(self, camera_id: str, ts: float,
                      intervalo_s: float) -> bool:
        """¿Toca el muestreo de seguridad de esta cámara en ``ts``?

        La primera comprobación ocurre ``fase_camara * intervalo_s`` después de
        la primera observación (fase determinista por `camera_id`), de modo que
        las cámaras se reparten en el tiempo y no disparan todas a la vez.
        """
        cid = str(camera_id)
        ts = float(ts)
        intervalo_s = float(intervalo_s)
        if intervalo_s <= 0:
            return False
        if cid not in self._ultima_seguridad:
            self._ultima_seguridad[cid] = (ts - intervalo_s
                                           + self.fase_camara(cid) * intervalo_s)
        if (ts - self._ultima_seguridad[cid]) >= intervalo_s - 1e-9:
            self._ultima_seguridad[cid] = ts
            self.seguridad_disparos += 1
            return True
        return False

    def stats(self) -> dict:
        return {
            "estado": self._estado,
            "fps_objetivo": (round(self.fps_objetivo(self._estado), 2)
                             if self._estado else None),
            "analizados": self.analizados,
            "omitidos": self.omitidos,
            "seguridad_disparos": self.seguridad_disparos,
        }


# ---------------------------------------------------------------------------
# V3/F6 — Disparo adaptativo y detección de movimientos sutiles
# ---------------------------------------------------------------------------
#
# Extensión LOCALIZADA de `motor/core/motion.py` (que NO se modifica: la
# semántica legacy queda intacta para F1/F2/F3/F4/F5 y calibraciones antiguas).
# El worker de captura usa este detector cuando `RF_MOTION_ADAPTIVE=1`; apagado
# (default) usa `MotionDetector` como siempre.
#
# Qué añade sobre la diferencia de frames clásica:
#
# - **Regiones y zonas**: la imagen se divide en una rejilla (por defecto 3×3)
#   y cada zona tiene una **sensibilidad** propia (factor que reduce/amplía el
#   área mínima exigida). Permite ser más sensible en la parte alta/lejana del
#   encuadre sin bajar el umbral global.
# - **Movimiento incipiente**: fracción de píxeles activos por región
#   (`region_umbral`), señal débil que alimenta acumulación y persistencia.
# - **Acumulación temporal**: EMA por región de la actividad; cambios débiles
#   repetidos disparan (`acum_umbral`).
# - **Desplazamiento pequeño persistente**: una región con señal débil durante
#   `persist_frames` consecutivos dispara (persona que se detiene/avanza lento).
# - **Compensación de iluminación global**: si la luma media salta
#   (`luma_salto_max`), se compensa el desplazamiento global antes de diferenciar
#   (deja de disparar por el cambio de luz) y no se acumula ese frame.
# - **Supresión de ruido recurrente**: una región que parpadea (muchos cambios
#   0→1 en la historia reciente, p. ej. sombras/hojas) se ignora mientras sea
#   ruidosa: no alimenta acumulación ni persistencia, y se excluye del disparo
#   clásico de contornos.

_DEFECTOS_ENV_F6 = {
    "RF_MOTION_GRID": "3x3",
    "RF_MOTION_ZONA_SENS": "",
    "RF_MOTION_REGION_UMBRAL": "0.004",
    "RF_MOTION_ACUM_ALPHA": "0.30",
    "RF_MOTION_ACUM_UMBRAL": "0.03",
    "RF_MOTION_PERSIST_FRAMES": "3",
    "RF_MOTION_LUMA_MAX": "35",
    "RF_MOTION_RUIDO_MIN_CAMBIOS": "4",
    "RF_MOTION_RUIDO_HIST": "12",
}


def motion_adaptive_enabled() -> bool:
    """Flag reversible del disparo adaptativo (`RF_MOTION_ADAPTIVE`, OFF)."""
    return _env_bool_f6("RF_MOTION_ADAPTIVE", False)


@dataclasses.dataclass
class AdaptiveMotionConfig:
    """Parámetros del detector adaptativo (todos con default seguro)."""

    # Base compatible con MotionConfig (se heredan del detector envuelto).
    threshold: int = 21
    blur: int = 21
    dilate: int = 2
    dontCare: int = 220
    frames_a_analizar: int = 28
    frames_con_movimiento: int = 17
    # Rejilla y sensibilidad por zona.
    grid_rows: int = 3
    grid_cols: int = 3
    zona_sensibilidad: tuple[float, ...] | None = None
    # Señal débil / acumulación temporal.
    region_umbral: float = 0.004
    acum_alpha: float = 0.30
    acum_umbral: float = 0.03
    # Desplazamiento pequeño persistente.
    persist_frames: int = 3
    persist_ratio: float = 0.45
    # Iluminación global.
    luma_salto_max: float = 35.0
    # Ruido recurrente (parpadeo/oscilación y parpadeo intermitente).
    ruido_hist_frames: int = 12
    ruido_min_cambios: int = 4
    oscilacion_ratio: float = 0.5
    # V4.3/T07: filtro global de eventos nocturnos sin persona (misma regla
    # para las 42 cámaras): (A) ignora parpadeo/cambio difuso global de IR/luz
    # y (B) exige que un disparo débil (acumulación/persistencia) tenga señal
    # actual en su región por encima de `region_umbral` (no solo el 45 %).
    filtro_t07: bool = True
    filtro_luma_min: float = 1.0
    filtro_global_max_frac: float = 0.02

    @property
    def n_regiones(self) -> int:
        return max(1, int(self.grid_rows)) * max(1, int(self.grid_cols))

    def sensibilidades(self) -> tuple[float, ...]:
        n = self.n_regiones
        sens = tuple(float(x) for x in (self.zona_sensibilidad or ()))
        if len(sens) != n or any(x <= 0 for x in sens):
            return tuple(1.0 for _ in range(n))
        return sens

    @classmethod
    def desde_entorno(cls, base=None) -> "AdaptiveMotionConfig":
        """Construye la config: hereda el MotionConfig base + knobs RF_MOTION_*."""
        kw: dict = {}
        if base is not None:
            kw.update(
                threshold=int(getattr(base, "threshold", 21)),
                blur=int(getattr(base, "blur", 21)),
                dilate=int(getattr(base, "dilate", 2)),
                dontCare=int(getattr(base, "dontCare", 220)),
                frames_a_analizar=int(getattr(base, "frames_a_analizar", 28)),
                frames_con_movimiento=int(
                    getattr(base, "frames_con_movimiento", 17)),
            )
        grid = str(_env_raw("RF_MOTION_GRID")
                   or _DEFECTOS_ENV_F6["RF_MOTION_GRID"]).lower().split("x")
        try:
            rows, cols = max(1, int(grid[0])), max(1, int(grid[1]))
        except (IndexError, ValueError):
            rows, cols = 3, 3
        sens_raw = (_env_raw("RF_MOTION_ZONA_SENS")
                    or _DEFECTOS_ENV_F6["RF_MOTION_ZONA_SENS"]).strip()
        sens = None
        if sens_raw:
            try:
                valores = tuple(float(v) for v in sens_raw.split(",") if v)
                if len(valores) == rows * cols:
                    sens = valores
            except ValueError:
                sens = None
        kw.update(
            grid_rows=rows, grid_cols=cols, zona_sensibilidad=sens,
            region_umbral=_env_float_f6(
                "RF_MOTION_REGION_UMBRAL",
                float(_DEFECTOS_ENV_F6["RF_MOTION_REGION_UMBRAL"])),
            acum_alpha=_env_float_f6(
                "RF_MOTION_ACUM_ALPHA",
                float(_DEFECTOS_ENV_F6["RF_MOTION_ACUM_ALPHA"])),
            acum_umbral=_env_float_f6(
                "RF_MOTION_ACUM_UMBRAL",
                float(_DEFECTOS_ENV_F6["RF_MOTION_ACUM_UMBRAL"])),
            persist_frames=int(_env_float_f6(
                "RF_MOTION_PERSIST_FRAMES",
                float(_DEFECTOS_ENV_F6["RF_MOTION_PERSIST_FRAMES"]))),
            luma_salto_max=_env_float_f6(
                "RF_MOTION_LUMA_MAX",
                float(_DEFECTOS_ENV_F6["RF_MOTION_LUMA_MAX"])),
            ruido_min_cambios=int(_env_float_f6(
                "RF_MOTION_RUIDO_MIN_CAMBIOS",
                float(_DEFECTOS_ENV_F6[
                    "RF_MOTION_RUIDO_MIN_CAMBIOS"]))),
            ruido_hist_frames=int(_env_float_f6(
                "RF_MOTION_RUIDO_HIST",
                float(_DEFECTOS_ENV_F6["RF_MOTION_RUIDO_HIST"]))),
            filtro_t07=(str(_env_raw("RF_MOTION_FILTRO_T07") or "1").strip()
                        .lower() not in ("0", "false", "off", "no")),
            filtro_luma_min=_env_float_f6("RF_MOTION_LUMA_MIN", 1.0),
            filtro_global_max_frac=_env_float_f6(
                "RF_MOTION_GLOBAL_MAX_FRAC", 0.02),
        )
        return cls(**kw)


class AdaptiveMotionDetector:
    """Detector de movimiento con regiones/zonas, acumulación y persistencia.

    API compatible con `MotionDetector` (`process`, `hay_ahora`, `set_boost`,
    `last_bbox_norm`, atributos `boost` y `motion_list`) más las señales
    adaptativas (`incipiente`, `ultimo_motivo`, `contadores`).
    """

    adaptativo = True

    def __init__(self, cfg: AdaptiveMotionConfig | None = None, *,
                 camera_id: str = "", base=None) -> None:
        self.cfg = cfg or AdaptiveMotionConfig()
        self.camera_id = str(camera_id)
        self.base = base
        self.boost = False
        self.contadores = {k: 0 for k in (
            "frames", "clasico", "acumulacion", "persistente", "region",
            "iluminacion", "ruido")}
        self.motion_list: list = []
        self.last_bbox_norm: tuple[float, float, float, float] | None = None
        self.incipiente = False
        self.ultimo_motivo = ""
        # V4/S11: compensación de iluminación observable por separado.
        self.ultimo_brusco = False
        rows, cols = max(1, int(self.cfg.grid_rows)), max(1, int(self.cfg.grid_cols))
        self._rows, self._cols = rows, cols
        self._sens = np.asarray(self.cfg.sensibilidades(), dtype=np.float32)
        n_reg = self.cfg.n_regiones
        self._acum = np.zeros(n_reg, dtype=np.float32)
        self._persist = np.zeros(n_reg, dtype=np.int32)
        # V4/S11: disparo débil por flanco (una vez por episodio). Sin esto,
        # una zona con ruido/artefacto persistente por encima del umbral dispara
        # en TODOS los frames y mantiene un evento abierto indefinidamente
        # (lluvia, hojas, compresión), multiplicando candidatos y saturando.
        self._persist_armed = np.ones(n_reg, dtype=bool)
        self._acum_armed = np.ones(n_reg, dtype=bool)
        self._hist: collections.deque = collections.deque(
            maxlen=max(2, int(self.cfg.ruido_hist_frames)))
        self._brusco = False
        self._prev_blur = None
        self._prev_gray = None
        self._prev2_gray = None
        self._prev_luma = 0.0

    # -- compat con MotionDetector ---------------------------------------
    def set_boost(self, activo: bool) -> None:
        self.boost = bool(activo)
        if self.base is not None and hasattr(self.base, "set_boost"):
            try:
                self.base.set_boost(bool(activo))
            except Exception:  # noqa: BLE001
                pass

    def _dontCare(self) -> int:
        if self.boost and getattr(self.base, "cfg", None) is not None:
            dcb = getattr(self.base.cfg, "dontCare_boost", None)
            if dcb is not None:
                return int(dcb)
        return int(self.cfg.dontCare)

    def _frames_con_movimiento(self) -> int:
        if self.boost and getattr(self.base, "cfg", None) is not None:
            fcb = getattr(self.base.cfg, "frames_con_movimiento_boost", None)
            if fcb is not None:
                return int(fcb)
        return int(self.cfg.frames_con_movimiento)

    def hay_ahora(self) -> bool:
        return hay_movimiento(self.motion_list, self._frames_con_movimiento())

    # -- análisis ---------------------------------------------------------
    def process(self, frame):
        cfg = self.cfg
        self.contadores["frames"] += 1
        arr = frame if isinstance(frame, np.ndarray) else np.asarray(frame)
        gray = (arr if arr.ndim == 2 else cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY))
        k = max(1, int(cfg.blur))
        if k % 2 == 0:
            k += 1
        blur = cv2.GaussianBlur(gray, (k, k), 0)
        luma = float(cv2.mean(gray)[0]) if gray.size else 0.0
        if self._prev_blur is None:
            self._prev_blur = blur
            self._prev_gray = gray
            self._prev_luma = luma
            self.incipiente = False
            self.ultimo_brusco = False
            return None, False

        # 0) Ruido recurrente por OSCILACIÓN: si el frame actual es casi igual
        #    al de hace dos frames mientras difiere del anterior (A,B,A,B...),
        #    es parpadeo (sombras/hojas/sensor), no movimiento real. Un objeto
        #    desplazándose no cumple d2 << d1. Se ignora el frame entero.
        # V4/S11: absdiff uint8 en C (antes se creaban dos int16 de frame
        # completo por fotograma, coste dominante del detector adaptativo).
        d1 = float(cv2.mean(cv2.absdiff(gray, self._prev_gray))[0])
        oscila = False
        if self._prev2_gray is not None and d1 > 0:
            d2 = float(cv2.mean(cv2.absdiff(gray, self._prev2_gray))[0])
            oscila = d2 < (float(cfg.oscilacion_ratio) * d1)
        if oscila:
            self.contadores["ruido"] += 1
            self._brusco = False
            self.ultimo_brusco = False
            self.incipiente = False
            self.ultimo_motivo = ""
            self.last_bbox_norm = None
            # El parpadeo no alimenta persistencia ni acumulación: se decae.
            self._persist.fill(0)
            self._persist_armed[:] = True
            self._acum_armed[:] = True
            alpha_r = min(1.0, max(0.0, float(cfg.acum_alpha)))
            self._acum = (1.0 - alpha_r) * self._acum
            self._prev2_gray = self._prev_gray
            self._prev_blur = blur
            self._prev_gray = gray
            self._prev_luma = luma
            self.motion_list.append(0)
            self.motion_list = self.motion_list[-int(cfg.frames_a_analizar):]
            return 0, hay_movimiento(self.motion_list,
                                     self._frames_con_movimiento())

        # 1) Iluminación global: si la luma media salta, compensar el
        #    desplazamiento antes de diferenciar (y no acumular ese frame).
        delta = luma - float(self._prev_luma)
        self._brusco = abs(delta) >= float(cfg.luma_salto_max)
        self.ultimo_brusco = self._brusco
        if self._brusco:
            self.contadores["iluminacion"] += 1
            d = np.abs(blur.astype(np.int16) - delta
                       - self._prev_blur.astype(np.int16))
            diff = np.clip(d, 0, 255).astype(np.uint8)
        else:
            diff = cv2.absdiff(blur, self._prev_blur)

        thresh = cv2.threshold(diff, int(cfg.threshold), 255,
                               cv2.THRESH_BINARY)[1]
        if int(cfg.dilate) > 0:
            thresh = cv2.dilate(thresh, None, iterations=int(cfg.dilate))

        # 2) Regiones: fracción de píxeles activos por celda de la rejilla.
        h, w = thresh.shape[:2]
        rows, cols = self._rows, self._cols
        ys = np.linspace(0, h, rows + 1).astype(int)
        xs = np.linspace(0, w, cols + 1).astype(int)
        frac = np.zeros(rows * cols, dtype=np.float32)
        for r in range(rows):
            for c in range(cols):
                y0, y1 = int(ys[r]), int(ys[r + 1])
                x0, x1 = int(xs[c]), int(xs[c + 1])
                if y1 <= y0 or x1 <= x0:
                    continue
                reg = thresh[y0:y1, x0:x1]
                frac[r * cols + c] = (float(np.count_nonzero(reg))
                                      / float(reg.size))

        # 3) Sensibilidad por zona: las zonas más sensibles exigen menos
        #    fracción activa (y las menos sensibles, más) en TODAS las señales.
        frac_umbral = float(cfg.region_umbral) / np.maximum(0.1, self._sens)
        debil = frac >= (frac_umbral * float(cfg.persist_ratio))
        # Ruido recurrente intermitente: regiones que parpadean en la historia.
        self._hist.append(debil.astype(np.uint8).copy())
        ruidosa = np.zeros(rows * cols, dtype=bool)
        if len(self._hist) >= 3:
            hist = np.asarray(self._hist, dtype=np.int8)
            subidas = np.sum((hist[1:] == 1) & (hist[:-1] == 0), axis=0)
            ruidosa = subidas >= int(cfg.ruido_min_cambios)
            if bool(ruidosa.any()):
                self.contadores["ruido"] += 1
        frac_eff = np.where(ruidosa, 0.0, frac)
        # V4.3/T07 (A): cambio difuso/global de baja amplitud (parpadeo IR,
        # AGC/compresión) repartido por la mayor parte de la rejilla: no es una
        # persona. Se trata como iluminación y no alimenta movimiento.
        filtro_t07 = bool(getattr(cfg, "filtro_t07", True))
        if filtro_t07 and frac_eff.size:
            frac_base = frac_eff >= (frac_umbral * float(cfg.persist_ratio))
            n_debil = int(frac_base.sum())
            max_frac = float(frac_eff.max())
            contorno_valido = False
            if (n_debil >= max(3, int(round(frac_eff.size * 0.6)))
                    and max_frac < float(cfg.filtro_global_max_frac)):
                # T07 nunca puede anular un contorno clásico válido (persona
                # real, aunque haya cambio de luz difuso en el resto).
                try:
                    _cnts = cv2.findContours(
                        thresh, cv2.RETR_EXTERNAL,
                        cv2.CHAIN_APPROX_SIMPLE)[-2]
                    _dc = float(self._dontCare())
                    contorno_valido = any(
                        cv2.contourArea(c) >= _dc for c in _cnts)
                except Exception:  # noqa: BLE001
                    contorno_valido = False
            if (n_debil >= max(3, int(round(frac_eff.size * 0.6)))
                    and max_frac < float(cfg.filtro_global_max_frac)
                    and not contorno_valido):
                self.contadores["iluminacion"] += 1
                self._brusco = False
                self.ultimo_brusco = False
                self.incipiente = False
                self.ultimo_motivo = ""
                self.last_bbox_norm = None
                self._persist.fill(0)
                self._persist_armed[:] = True
                self._acum_armed[:] = True
                alpha_r = min(1.0, max(0.0, float(cfg.acum_alpha)))
                self._acum = (1.0 - alpha_r) * self._acum
                self._prev2_gray = self._prev_gray
                self._prev_blur = blur
                self._prev_gray = gray
                self._prev_luma = luma
                self.motion_list.append(0)
                self.motion_list = self.motion_list[-int(cfg.frames_a_analizar):]
                return 0, hay_movimiento(self.motion_list,
                                         self._frames_con_movimiento())
        # El ruido recurrente tampoco debe disparar el contorno clásico de su
        # zona: se anula en la máscara antes de buscar contornos.
        if bool(ruidosa.any()):
            thresh = thresh.copy()
            for idx in np.where(ruidosa)[0]:
                r_idx, c_idx = divmod(int(idx), cols)
                y0, y1 = int(ys[r_idx]), int(ys[r_idx + 1])
                x0, x1 = int(xs[c_idx]), int(xs[c_idx + 1])
                thresh[y0:y1, x0:x1] = 0

        # 4) Movimiento incipiente + acumulación temporal (EMA por región).
        incipiente = bool((frac_eff >= frac_umbral).any())
        if incipiente:
            self.contadores["region"] += 1
        alpha = min(1.0, max(0.0, float(cfg.acum_alpha)))
        if self._brusco:
            # En un salto de luz no se acumula (evita falsos por compensación
            # imperfecta); se mantiene la EMA previa.
            nueva_acum = self._acum
        else:
            nueva_acum = alpha * frac_eff + (1.0 - alpha) * self._acum
        self._acum = nueva_acum
        acum_umbral_reg = (float(cfg.acum_umbral)
                           / np.maximum(0.1, self._sens))
        # V4/S11: rearmar cuando la EMA baja claramente del umbral y disparar
        # por flanco; un salto de luz nunca dispara acumulación.
        self._acum_armed = np.where(
            self._acum < (acum_umbral_reg * 0.5), True, self._acum_armed)
        if self._brusco:
            acum_mask = np.zeros(len(self._acum), dtype=bool)
        else:
            acum_mask = self._acum_armed & (self._acum >= acum_umbral_reg)
            # V4.3/T07 (B): un disparo débil exige señal actual en su región
            # por encima de region_umbral (no solo el 45 % de persist_ratio).
            if filtro_t07 and not incipiente:
                acum_mask = np.zeros_like(acum_mask)
            if bool(acum_mask.any()):
                self._acum_armed &= ~acum_mask
        acum_trigger = bool(acum_mask.any())

        # 5) Desplazamiento pequeño persistente (región con señal débil varios
        #    frames seguidos). También se congela en un salto de luz.
        debil_valido = debil & ~ruidosa
        max_persist = max(1, int(cfg.persist_frames))
        if self._brusco:
            self._persist.fill(0)
            self._persist_armed[:] = True
            persist_mask = np.zeros(len(self._persist), dtype=bool)
        else:
            self._persist = np.where(
                debil_valido,
                np.minimum(self._persist + 1, max_persist), 0)
            persist_mask = (self._persist_armed & debil_valido
                            & (self._persist >= max_persist))
            if filtro_t07 and not incipiente:
                persist_mask = np.zeros_like(persist_mask)
            if bool(persist_mask.any()):
                self._persist_armed &= ~persist_mask
            # Rearme solo cuando la señal débil desaparece del todo.
            self._persist_armed = np.where(
                ~debil_valido, True, self._persist_armed)
        persist_trigger = bool(persist_mask.any())

        # 6) Clásico con sensibilidad por zona (contorno mayor >= área exigida
        #    de su zona). Con zona_sensibilidad=1 equivale a MotionDetector.
        motivo = ""
        motion = 0
        cnts, _ = cv2.findContours(thresh.copy(), cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
        activas_reg = set(i for i in range(rows * cols)
                          if frac_eff[i] >= frac_umbral[i])
        for c in cnts:
            area = float(cv2.contourArea(c))
            x, y, cw, ch = cv2.boundingRect(c)
            ri = min(rows - 1, max(0, int((y + ch / 2.0) / max(1, h) * rows)))
            ci = min(cols - 1, max(0, int((x + cw / 2.0) / max(1, w) * cols)))
            idx = ri * cols + ci
            necesidad = max(1.0, float(self._dontCare())
                            / max(0.1, float(self._sens[idx])))
            if area >= necesidad:
                motion = 1
                motivo = "clasico"
                activas_reg.add(idx)
                break
        if not motion and acum_trigger:
            motion = 1
            motivo = "acumulacion"
        if not motion and persist_trigger:
            motion = 1
            motivo = "persistente"
        if motion == 1:
            self.contadores[motivo] += 1
        # BBox normalizado: incluye también las regiones que dispararon por
        # señal débil persistente o acumulada (recorte HQ/F2 de personas
        # lejanas que el contorno clásico no alcanza).
        if motivo == "persistente":
            activas_reg.update(int(i) for i in np.where(persist_mask)[0])
        elif motivo == "acumulacion":
            activas_reg.update(int(i) for i in np.where(acum_mask)[0])

        # 7) BBox normalizado de las regiones activas (para el recorte HQ/F2).
        if activas_reg:
            r_idx = [i // cols for i in activas_reg]
            c_idx = [i % cols for i in activas_reg]
            self.last_bbox_norm = (
                float(xs[min(c_idx)]) / max(1, w),
                float(ys[min(r_idx)]) / max(1, h),
                min(1.0, float(xs[max(c_idx) + 1]) / max(1, w)),
                min(1.0, float(ys[max(r_idx) + 1]) / max(1, h)),
            )
        else:
            self.last_bbox_norm = None

        self.incipiente = incipiente
        # Conserva el último motivo real de disparo (compatibilidad con la API
        # F6: tras un flanco débil los siguientes frames ya no disparan).
        if motivo:
            self.ultimo_motivo = motivo
        self._prev2_gray = self._prev_gray
        self._prev_blur = blur
        self._prev_gray = gray
        self._prev_luma = luma
        self.motion_list.append(motion)
        self.motion_list = self.motion_list[-int(cfg.frames_a_analizar):]
        return motion, hay_movimiento(self.motion_list,
                                      self._frames_con_movimiento())


def envolver(detector, *, camera_id: str = "",
             config: AdaptiveMotionConfig | None = None):
    """Envuelve un `MotionDetector` (o equivalente) en el adaptativo.

    Hereda los parámetros base del detector original (`detector.cfg`) y los
    knobs `RF_MOTION_*`. Si `detector` ya es adaptativo, se devuelve tal cual.
    """
    if getattr(detector, "adaptativo", False):
        return detector
    base_cfg = getattr(detector, "cfg", None)
    cfg = config or AdaptiveMotionConfig.desde_entorno(base_cfg)
    det = AdaptiveMotionDetector(cfg, camera_id=camera_id, base=detector)
    try:
        if getattr(detector, "boost", False):
            det.set_boost(True)
    except Exception:  # noqa: BLE001
        pass
    return det
