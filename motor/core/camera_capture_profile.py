"""Perfil de captura por cámara (V3/F12 — calibración automática controlada).

Lógica pura y determinista (sin reloj interno, sin RNG, sin acceso a hardware):
recibe ``CameraStats`` agregadas por cámara, decide el perfil de funcionamiento
(7 perfiles + ``estandar``), propone overrides acotados, aplica histéresis y
guarda un perfil anterior para reversión.

Privacidad: los JSON generados contienen exclusivamente contadores, perfiles y
límites agregados; nunca datos individuales ni credenciales.

Reglas congeladas (F12S §4):
- I1 default seguro: datos insuficientes -> ``estandar`` sin overrides.
- I2 límites/jerarquía: todo override se valida contra ``CALIB_CAMARA_RANGOS``
  y los límites del perfil; si no cumple se descarta (nunca se aplica tal cual).
- I3 no bloquear la captura: ``fps >= 5``, ``porcentaje_mov >= 20``,
  ``dontCare <= 220``, ``identity_min_face_side >= 10`` y nunca se tocan
  ``encendida``/``sistema``.
- I4 reversión: cada escritura guarda ``previous``; ``revert_*`` restaura el
  estado anterior y es idempotente.
- I5 aprendizaje controlado: histéresis (2 ventanas consecutivas con la misma
  decisión o ``confidence >= 0.7``) y como máximo un cambio por ventana >= 6 h;
  no se recalcula con ventanas < 6 h ni < 30 muestras.
- I6 determinismo: mismos ``CameraStats`` + mismo ``now`` -> mismo JSON.
- I7 privacidad: solo agregados; nunca imágenes/embeddings/personas/URLs.
- I8 sin efectos por defecto: guardar/aplicar solo con ``write=True``/flag
  explícito; este módulo no toca la BD ni la configuración física.

Persistencia runtime (gitignored): ``motor/calib/camera_profiles.json``.
La aplicación efectiva a ``camaras.calib``/tabla ``camaras`` se realiza por el
mecanismo existente del panel/``ws.php`` (no desde este módulo).
"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
from typing import Any, Iterable

# --------------------------------------------------------------------------
# Perfiles y límites (F12S §3)
# --------------------------------------------------------------------------

PROFILE_CERCANA = "cercana"
PROFILE_LEJANA = "lejana"
PROFILE_OSCURA = "oscura"
PROFILE_ALTO_TRANSITO = "alto_transito"
PROFILE_BAJO_TRANSITO = "bajo_transito"
PROFILE_MOVIMIENTO_RAPIDO = "movimiento_rapido"
PROFILE_INESTABLE = "inestable"
PROFILE_ESTANDAR = "estandar"

WORKING_PROFILES = (
    PROFILE_CERCANA,
    PROFILE_LEJANA,
    PROFILE_OSCURA,
    PROFILE_ALTO_TRANSITO,
    PROFILE_BAJO_TRANSITO,
    PROFILE_MOVIMIENTO_RAPIDO,
    PROFILE_INESTABLE,
)
ALL_PROFILES = WORKING_PROFILES + (PROFILE_ESTANDAR,)

# Orden de prioridad si varias señales coinciden (orden de la tabla F12S §3).
PROFILE_PRIORITY = (
    PROFILE_CERCANA,
    PROFILE_LEJANA,
    PROFILE_OSCURA,
    PROFILE_ALTO_TRANSITO,
    PROFILE_BAJO_TRANSITO,
    PROFILE_MOVIMIENTO_RAPIDO,
    PROFILE_INESTABLE,
)

# Regla de suficiencia (F12S §4.1).
MIN_FACES = 30
MIN_EVENTS = 20
MIN_WINDOW_S = 6.0 * 3600.0
HYSTERESIS_WINDOWS = 2
HYSTERESIS_CONFIDENCE = 0.7
MIN_CHANGE_INTERVAL_S = 6.0 * 3600.0

# Umbral de luminancia media para confirmar "oscura" (no medida aún en prod;
# el perfil solo se asigna si el dato agregado existe).
DEFAULT_LUMINANCE_THRESHOLD = 60.0
ABSENT_FRAME_AGE_S = 30.0

# V4/S14b: política algorítmica GLOBAL única para las 42 cámaras de ambos
# locales. F12 queda como diagnóstico/categorización de entradas observadas:
# los perfiles son etiquetas diagnósticas y NO aplican overrides por cámara
# (ni umbrales de identidad ni algoritmos distintos, ni pilotos/experimentos).
GLOBAL_POLICY_VERSION = "rf-v4-global-capture-1"
GLOBAL_POLICY_ID = "global_unica_42_camaras"
OVERRIDES_ENABLED = False
# Se completa tras definir PROFILE_RANGES (abajo).

# Rangos de captura permitidos (intersección con los límites del perfil).
CAPTURE_RANGOS: dict[str, tuple[float, float]] = {
    "fps": (5.0, 15.0),
    "porcentaje_mov": (20.0, 50.0),
    "dontCare": (20.0, 220.0),
}
CAPTURE_INT_KEYS = frozenset(CAPTURE_RANGOS)

# Claves prohibidas: nunca se tocan desde un perfil.
FORBIDDEN_KEYS = frozenset({
    "encendida", "sistema", "url", "rtsp", "usuario", "password",
    "persona", "person", "embedding", "imagen", "image", "frame",
})

# Tabla de perfiles: key -> (min, max, default propuesto).
PROFILE_RANGES: dict[str, dict[str, tuple[float, float, float]]] = {
    PROFILE_CERCANA: {
        "fps": (5, 12, 10),
        "dontCare": (80, 220, 120),
        "identity_min_face_side": (16, 30, 20),
        "identity_match_min_side": (30, 60, 40),
        "identity_min_sharpness": (60, 300, 120),
        "identity_min_det_score": (0.35, 0.70, 0.50),
        "identity_session_ttl_s": (3, 15, 6),
        "identity_track_max_age_s": (1.0, 5.0, 2.0),
    },
    PROFILE_LEJANA: {
        "fps": (8, 15, 12),
        "porcentaje_mov": (20, 45, 30),
        "identity_min_face_side": (10, 16, 12),
        "identity_match_min_side": (16, 32, 24),
        "identity_gallery_min_side": (16, 32, 24),
        "identity_admit_min_side": (16, 48, 32),
        "identity_birth_min_side": (16, 32, 24),
        "sr_embed_min_face": (32, 96, 64),
        "identity_min_sharpness": (0, 150, 60),
        "identity_track_max_age_s": (1.0, 6.0, 2.5),
    },
    PROFILE_OSCURA: {
        "identity_min_sharpness": (0, 120, 40),
        "identity_min_det_score": (0.05, 0.55, 0.35),
        "identity_min_face_side": (10, 16, 12),
        "sr_embed_min_face": (32, 96, 64),
        "identity_min_emb_norm": (0.0, 5.0, 0.0),
    },
    PROFILE_ALTO_TRANSITO: {
        "fps": (10, 15, 12),
        "porcentaje_mov": (30, 45, 35),
        "identity_track_iou": (0.1, 0.6, 0.3),
        "identity_track_center_dist": (1.0, 2.5, 1.5),
        "identity_track_max_age_s": (1.5, 6.0, 3.0),
        "identity_session_ttl_s": (6, 20, 10),
    },
    PROFILE_BAJO_TRANSITO: {
        "fps": (5, 12, 8),
        "dontCare": (120, 220, 160),
        "identity_min_sharpness": (60, 200, 100),
        "identity_session_ttl_s": (3, 15, 6),
    },
    PROFILE_MOVIMIENTO_RAPIDO: {
        "fps": (10, 15, 12),
        "porcentaje_mov": (30, 50, 35),
        "identity_track_iou": (0.1, 0.4, 0.2),
        "identity_track_center_dist": (1.0, 3.0, 2.0),
        "identity_track_max_age_s": (0.5, 3.0, 1.5),
        "identity_session_ttl_s": (3, 10, 5),
    },
    PROFILE_INESTABLE: {
        "fps": (5, 12, 8),
        "dontCare": (120, 220, 160),
        "identity_session_ttl_s": (4, 15, 8),
    },
    PROFILE_ESTANDAR: {},
}

# Descripción legible de cada perfil (para informes; sin datos sensibles).
PROFILE_DESCRIPTIONS: dict[str, str] = {
    PROFILE_CERCANA: "Rostro grande (p50 >= 60 px): nitidez/frontalidad.",
    PROFILE_LEJANA: "Poca resolución facial (p50 < 40 px): resolución nativa y recuperación regional.",
    PROFILE_OSCURA: "Luz baja: ratio noche/día < 0.7 y luminancia media baja.",
    PROFILE_ALTO_TRANSITO: "Alto tránsito: cobertura/reparto (events/h >= 60 y frames/evento >= 40).",
    PROFILE_BAJO_TRANSITO: "Bajo tránsito: recuperación retrospectiva (events/h < 15).",
    PROFILE_MOVIMIENTO_RAPIDO: "Movimiento rápido: priorización temporal (events/h >= 60 y frames/evento < 40).",
    PROFILE_INESTABLE: "Inestable: reconexión/tolerancia a fallos (recon/h >= 10 o fallos >= 1 % / 50 errores).",
    PROFILE_ESTANDAR: "Default seguro: sin overrides (configuración global).",
}

# V4/S14b: claves de override que seleccionan algoritmo/comportamiento/identidad
# por cámara. En política global ninguna se aplica ni persiste como efectiva.
ALGORITHM_OVERRIDE_KEYS = frozenset(
    k for ranges in PROFILE_RANGES.values() for k in ranges.keys()
)


def global_policy() -> dict:
    """Descriptor determinista de la política global única (sin secretos)."""
    return {
        "version": GLOBAL_POLICY_VERSION,
        "policy_id": GLOBAL_POLICY_ID,
        "scope": "todas_las_camaras_ambos_locales",
        "algorithm": "unico_global",
        "identity_policy": "sin_cambios_autonomos_ni_umbrales_por_camara",
        "overrides_enabled": bool(OVERRIDES_ENABLED),
        "algorithm_override_keys": sorted(ALGORITHM_OVERRIDE_KEYS),
        "profiles_diagnostic_only": list(ALL_PROFILES),
        "safe_fallback_profile": PROFILE_ESTANDAR,
        "limits": {
            "min_faces": MIN_FACES,
            "min_events": MIN_EVENTS,
            "min_window_s": MIN_WINDOW_S,
            "hysteresis_windows": HYSTERESIS_WINDOWS,
            "hysteresis_confidence": HYSTERESIS_CONFIDENCE,
            "min_change_interval_s": MIN_CHANGE_INTERVAL_S,
            "luminance_threshold": DEFAULT_LUMINANCE_THRESHOLD,
            "absent_frame_age_s": ABSENT_FRAME_AGE_S,
            "fps": {"min": CAPTURE_RANGOS["fps"][0],
                    "max": CAPTURE_RANGOS["fps"][1]},
            "porcentaje_mov": {"min": CAPTURE_RANGOS["porcentaje_mov"][0],
                               "max": CAPTURE_RANGOS["porcentaje_mov"][1]},
            "dontCare": {"min": CAPTURE_RANGOS["dontCare"][0],
                         "max": CAPTURE_RANGOS["dontCare"][1]},
        },
        "adaptive_rule": "misma_regla_global_con_valores_seguros_si_faltan_datos",
        "missing_data": "estandar_sin_overrides",
    }


def _calib_ranges() -> dict:
    """Rangos globales de CALIB_CAMARA_RANGOS (import defensivo)."""
    try:
        from motor.core.config import CALIB_CAMARA_RANGOS
        return dict(CALIB_CAMARA_RANGOS)
    except Exception:  # noqa: BLE001
        return {}


def _calib_tipos() -> dict:
    try:
        from motor.core.config import CALIB_CAMARA_TIPOS
        return dict(CALIB_CAMARA_TIPOS)
    except Exception:  # noqa: BLE001
        return {}


def bounds_for(profile: str, key: str) -> tuple[float, float] | None:
    """Intersección de límites globales y del perfil (I2)."""
    if profile not in PROFILE_RANGES:
        return None
    if key in PROFILE_RANGES[profile]:
        lo, hi, _default = PROFILE_RANGES[profile][key]
    else:
        return None
    if key in CAPTURE_RANGOS:
        glo, ghi = CAPTURE_RANGOS[key]
    else:
        glob = _calib_ranges().get(key)
        if glob is None:
            # Clave ``identity_*`` del perfil debe existir en la allowlist
            # global de config (CALIB_CAMARA_TIPOS/RANGOS).
            if key not in _calib_tipos() and key not in _calib_ranges():
                return None
            glo, ghi = (-1e18, 1e18)
        else:
            glo, ghi = float(glob[0]), float(glob[1])
    return max(float(lo), float(glo)), min(float(hi), float(ghi))


def _coerce_value(key: str, value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if key in CAPTURE_INT_KEYS or _calib_tipos().get(key) is int:
            return int(round(float(value)))
        return float(value)
    except (TypeError, ValueError):
        return None


def default_overrides(profile: str) -> dict:
    """Overrides propuestos por defecto para el perfil, ya saneados."""
    if profile not in PROFILE_RANGES or profile == PROFILE_ESTANDAR:
        return {}
    proposed = {k: spec[2] for k, spec in PROFILE_RANGES[profile].items()}
    clean, _ok, _rej = validate_overrides(profile, proposed)
    return clean


def validate_overrides(profile: str, overrides: dict | None
                       ) -> tuple[dict, bool, list]:
    """Valida overrides contra límites globales y del perfil.

    Devuelve ``(clean, within_bounds, rejected)``. Un valor fuera de rango,
    de tipo inválido o una clave prohibida/ajena al perfil se **descarta**
    (nunca se aplica tal cual) y ``within_bounds`` queda False.
    """
    clean: dict[str, int | float] = {}
    rejected: list[tuple[str, Any, str]] = []
    if not isinstance(overrides, dict):
        return clean, False, [("__all__", overrides, "not_dict")]
    if profile == PROFILE_ESTANDAR:
        if not overrides:
            return clean, True, []
        for k, v in overrides.items():
            rejected.append((str(k), v, "estandar_sin_overrides"))
        return clean, False, rejected
    if profile not in PROFILE_RANGES:
        return clean, False, [("__profile__", profile, "unknown_profile")]
    allowed = PROFILE_RANGES[profile]
    for key, value in overrides.items():
        k = str(key)
        if k in FORBIDDEN_KEYS:
            rejected.append((k, value, "forbidden_key"))
            continue
        if k not in allowed:
            rejected.append((k, value, "not_allowed_for_profile"))
            continue
        bounds = bounds_for(profile, k)
        if bounds is None:
            rejected.append((k, value, "no_bounds"))
            continue
        val = _coerce_value(k, value)
        if val is None:
            rejected.append((k, value, "invalid_type"))
            continue
        lo, hi = bounds
        if not (lo <= float(val) <= hi):
            rejected.append((k, val, f"out_of_range:{lo}:{hi}"))
            continue
        clean[k] = val
    return clean, len(rejected) == 0, rejected


def sanitize_overrides(profile: str, overrides: dict | None) -> dict:
    """Devuelve solo los overrides válidos (descarta el resto)."""
    return validate_overrides(profile, overrides)[0]


clamp_overrides = sanitize_overrides
normalize_overrides = sanitize_overrides


# --------------------------------------------------------------------------
# Entrada CameraStats (F12S §4.1 + extras agregados opcionales)
# --------------------------------------------------------------------------

def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        v = float(value)
        if v != v or abs(v) == float("inf"):
            return None
        return v
    except (TypeError, ValueError):
        return None


def _to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on", "si", "sí"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return None


def percentile(values: Iterable[Any], p: float) -> float | None:
    """Percentil determinista (índice más cercano) de una lista numérica."""
    vals: list[float] = []
    for v in values or ():
        x = _to_float(v)
        if x is not None:
            vals.append(x)
    if not vals:
        return None
    vals.sort()
    k = max(0, min(len(vals) - 1,
                   int(round((len(vals) - 1) * float(p)))))
    return float(vals[k])


def _parse_sizes(raw: Any) -> list[float]:
    """Acepta lista de tamaños o histograma {px: n}."""
    if raw is None:
        return []
    out: list[float] = []
    if isinstance(raw, dict):
        for k, n in raw.items():
            x = _to_float(k)
            cnt = _to_int(n, 0)
            if x is not None and cnt > 0:
                out.extend([x] * min(cnt, 100000))
        return out
    if isinstance(raw, (list, tuple)):
        for item in raw:
            x = _to_float(item)
            if x is not None and x > 0:
                out.append(x)
    return out


@dataclasses.dataclass
class CameraStats:
    """Agregados por cámara (solo datos no sensibles, contrato F12S §4.1)."""

    local_id: str = "1"
    camera_id: str = ""
    window_s: float = 0.0
    events: int = 0
    faces_n: int = 0
    face_sizes_px: list = dataclasses.field(default_factory=list)
    face_side_p50: float | None = None
    face_side_p90: float | None = None
    sharpness_p50: float | None = None
    day_faces: int = 0
    night_faces: int = 0
    day_side_p50: float | None = None
    night_side_p50: float | None = None
    reconnects: int = 0
    decode_errors: int = 0
    read_failures: int = 0
    open_failures: int = 0
    fps_processed: float | None = None
    stream_subtype: str | None = None
    resolution: tuple | None = None
    coverage: float | None = None
    hq_available: bool | None = None
    # Extras agregados opcionales (no obligatorios en el contrato).
    frames_read: int | None = None
    frames_per_event: float | None = None
    luminance_mean: float | None = None
    open_ms_p50: float | None = None
    cpu_est_pct: float | None = None
    zones_ready: bool | None = None
    zones_n: int | None = None
    motion_events_per_h: float | None = None
    present: bool = True
    last_frame_age_s: float | None = None
    failed_captures: int = 0
    since: float | None = None
    until: float | None = None

    @property
    def key(self) -> str:
        local = str(self.local_id or "")
        cam = str(self.camera_id or "")
        return f"{local}:{cam}" if local and cam else (cam or local)

    @property
    def absent(self) -> bool:
        return not bool(self.present)

    @classmethod
    def from_dict(cls, data: Any, *, local_id: str | None = None,
                  camera_id: str | None = None,
                  now: float | None = None) -> "CameraStats":
        """Construye de forma tolerante (entrada parcial/corrupta -> defaults)."""
        if not isinstance(data, dict):
            data = {}
        lid = str(data.get("local_id", local_id if local_id is not None else "1"))
        cam = str(data.get("camera_id", data.get("id", data.get("cam",
                    camera_id if camera_id is not None else ""))))
        sizes = _parse_sizes(data.get("face_sizes_px",
                                      data.get("face_sizes")))
        p50 = _to_float(data.get("face_side_p50"))
        if p50 is None and sizes:
            p50 = percentile(sizes, 0.50)
        p90 = _to_float(data.get("face_side_p90"))
        if p90 is None and sizes:
            p90 = percentile(sizes, 0.90)
        # day/night sizes opcionales
        day_sizes = _parse_sizes(data.get("day_face_sizes_px"))
        night_sizes = _parse_sizes(data.get("night_face_sizes_px"))
        day_p50 = _to_float(data.get("day_side_p50"))
        if day_p50 is None and day_sizes:
            day_p50 = percentile(day_sizes, 0.50)
        night_p50 = _to_float(data.get("night_side_p50"))
        if night_p50 is None and night_sizes:
            night_p50 = percentile(night_sizes, 0.50)
        res = data.get("resolution")
        if isinstance(res, dict):
            res = (res.get("width", res.get("w")),
                   res.get("height", res.get("h")))
        if isinstance(res, (list, tuple)) and len(res) == 2:
            try:
                res = (int(res[0]), int(res[1]))
            except (TypeError, ValueError):
                res = None
        else:
            res = None
        window_s = _to_float(data.get("window_s",
                                      data.get("window_seconds")))
        if window_s is None:
            window_s = 0.0
        faces_raw = data.get("faces_n", data.get("n_faces"))
        if faces_raw is None and sizes:
            faces_n = len(sizes)
        else:
            faces_n = max(0, _to_int(faces_raw, 0))
        stats = cls(
            local_id=lid, camera_id=cam, window_s=max(0.0, window_s),
            events=max(0, _to_int(data.get("events"), 0)),
            faces_n=faces_n,
            face_sizes_px=sizes,
            face_side_p50=p50,
            face_side_p90=p90,
            sharpness_p50=_to_float(data.get("sharpness_p50",
                                             data.get("sharpness"))),
            day_faces=max(0, _to_int(data.get("day_faces"), 0)),
            night_faces=max(0, _to_int(data.get("night_faces"), 0)),
            day_side_p50=day_p50,
            night_side_p50=night_p50,
            reconnects=max(0, _to_int(data.get("reconnects"), 0)),
            decode_errors=max(0, _to_int(data.get("decode_errors"), 0)),
            read_failures=max(0, _to_int(data.get("read_failures"), 0)),
            open_failures=max(0, _to_int(data.get("open_failures"), 0)),
            fps_processed=_to_float(data.get("fps_processed")),
            stream_subtype=(None if data.get("stream_subtype") is None
                            else str(data.get("stream_subtype"))),
            resolution=res,
            coverage=_to_float(data.get("coverage")),
            hq_available=_to_bool(data.get("hq_available")),
            frames_read=(None if data.get("frames_read") is None
                         else max(0, _to_int(data.get("frames_read"), 0))),
            frames_per_event=_to_float(data.get("frames_per_event")),
            luminance_mean=_to_float(data.get("luminance_mean",
                                              data.get("lum_mean",
                                                       data.get("lum_mean_p50")))),
            open_ms_p50=_to_float(data.get("open_ms_p50")),
            cpu_est_pct=_to_float(data.get("cpu_est_pct")),
            zones_ready=_to_bool(data.get("zones_ready")),
            zones_n=(None if data.get("zones_n") is None
                     else max(0, _to_int(data.get("zones_n"), 0))),
            motion_events_per_h=_to_float(data.get("motion_events_per_h")),
            present=bool(_to_bool(data.get("present", True))),
            last_frame_age_s=_to_float(data.get("last_frame_age_s")),
            failed_captures=max(0, _to_int(data.get("failed_captures"), 0)),
            since=_to_float(data.get("since")),
            until=_to_float(data.get("until")),
        )
        if stats.day_faces == 0 and stats.night_faces == 0 and (
                sizes or data.get("day_faces") is None
                and data.get("night_faces") is None):
            # Sin desglose día/noche explícito no se inventa: quedan 0.
            pass
        return stats

    def to_dict(self) -> dict:
        """Solo agregados permitidos (I7: sin imágenes/embeddings/URLs)."""
        return {
            "local_id": str(self.local_id),
            "camera_id": str(self.camera_id),
            "key": self.key,
            "window_s": round(float(self.window_s or 0.0), 3),
            "events": int(self.events),
            "faces_n": int(self.faces_n),
            "face_sizes_px": [int(round(float(x))) for x in self.face_sizes_px],
            "face_side_p50": self.face_side_p50,
            "face_side_p90": self.face_side_p90,
            "sharpness_p50": self.sharpness_p50,
            "day_faces": int(self.day_faces),
            "night_faces": int(self.night_faces),
            "day_side_p50": self.day_side_p50,
            "night_side_p50": self.night_side_p50,
            "reconnects": int(self.reconnects),
            "decode_errors": int(self.decode_errors),
            "read_failures": int(self.read_failures),
            "open_failures": int(self.open_failures),
            "fps_processed": self.fps_processed,
            "stream_subtype": self.stream_subtype,
            "resolution": list(self.resolution) if self.resolution else None,
            "coverage": self.coverage,
            "hq_available": self.hq_available,
            "frames_read": self.frames_read,
            "frames_per_event": self.frames_per_event,
            "luminance_mean": self.luminance_mean,
            "open_ms_p50": self.open_ms_p50,
            "cpu_est_pct": self.cpu_est_pct,
            "zones_ready": self.zones_ready,
            "zones_n": self.zones_n,
            "motion_events_per_h": self.motion_events_per_h,
            "present": bool(self.present),
            "absent": bool(self.absent),
            "last_frame_age_s": self.last_frame_age_s,
            "failed_captures": int(self.failed_captures),
        }


@dataclasses.dataclass
class CaptureProfileDecision:
    """Salida del calibrador para una cámara (contrato F12S §4.2)."""

    camera_id: str = ""
    profile: str = PROFILE_ESTANDAR
    confidence: float = 0.0
    reasons: list = dataclasses.field(default_factory=list)
    insufficient_data: bool = False
    overrides: dict = dataclasses.field(default_factory=dict)
    within_bounds: bool = True
    previous: dict | None = None
    window: dict = dataclasses.field(default_factory=dict)
    day_night: dict = dataclasses.field(default_factory=dict)
    # Extras de aprendizaje/observabilidad (no alteran el contrato base).
    local_id: str = ""
    proposed_profile: str = ""
    pending_profile: str | None = None
    pending_count: int = 0
    accepted_change: bool = True
    rejected_overrides: list = dataclasses.field(default_factory=list)
    signals: dict = dataclasses.field(default_factory=dict)
    # V4/S14b: overrides propuestos solo como diagnóstico; nunca efectivos.
    diagnostic_overrides: dict = dataclasses.field(default_factory=dict)
    policy_version: str = GLOBAL_POLICY_VERSION

    def to_dict(self) -> dict:
        return {
            "camera_id": str(self.camera_id),
            "local_id": str(self.local_id),
            "profile": str(self.profile),
            "confidence": round(float(self.confidence), 4),
            "reasons": [str(r) for r in self.reasons],
            "insufficient_data": bool(self.insufficient_data),
            "overrides": dict(self.overrides),
            "within_bounds": bool(self.within_bounds),
            "previous": (copy.deepcopy(self.previous)
                         if self.previous is not None else None),
            "window": copy.deepcopy(self.window),
            "day_night": copy.deepcopy(self.day_night),
            "proposed_profile": str(self.proposed_profile or self.profile),
            "pending_profile": self.pending_profile,
            "pending_count": int(self.pending_count or 0),
            "accepted_change": bool(self.accepted_change),
            "rejected_overrides": [
                [str(k), v, str(c)] for k, v, c in self.rejected_overrides
            ],
            "signals": dict(self.signals),
            "diagnostic_overrides": dict(self.diagnostic_overrides or {}),
            "overrides_effective": False if not OVERRIDES_ENABLED else True,
            "policy_version": str(self.policy_version or
                                  GLOBAL_POLICY_VERSION),
        }


def _day_night_slot(faces: int, side_p50: float | None,
                    sharpness_p50: float | None = None) -> dict | None:
    """Franja día/noche solo con >=30 muestras faciales; si no, None."""
    if int(faces or 0) < MIN_FACES or side_p50 is None:
        return None
    prof = PROFILE_ESTANDAR
    if float(side_p50) < 40.0:
        prof = PROFILE_LEJANA
    elif float(side_p50) >= 60.0:
        prof = PROFILE_CERCANA
    return {
        "faces": int(faces),
        "side_p50": round(float(side_p50), 2),
        "sharpness_p50": (None if sharpness_p50 is None
                          else round(float(sharpness_p50), 2)),
        "profile": prof,
    }


def _window_dict(stats: CameraStats, now: float | None) -> dict:
    until = stats.until
    if until is None:
        until = float(now) if now is not None else 0.0
    since = stats.since
    if since is None:
        since = float(until) - float(stats.window_s or 0.0)
    return {
        "since": float(since),
        "until": float(until),
        "n_faces": int(stats.faces_n),
        "events": int(stats.events),
        "day": int(stats.day_faces),
        "night": int(stats.night_faces),
    }


def _confidence_for(profile: str, *, p50: float | None, events_h: float,
                    frames_per_event: float | None, reconn_h: float,
                    total_errors_67m: float, ratio_night_day: float | None,
                    lum: float | None, lum_threshold: float) -> float:
    """Confianza determinista 0..1 (sin RNG) a partir de la señal."""
    def _clip(x: float) -> float:
        return max(0.0, min(1.0, float(x)))

    if profile == PROFILE_CERCANA:
        if p50 is None:
            return 0.5
        return round(_clip(0.6 + 0.4 * min(1.0, (p50 - 60.0) / 40.0)), 4)
    if profile == PROFILE_LEJANA:
        if p50 is None:
            return 0.5
        return round(_clip(0.6 + 0.4 * min(1.0, (40.0 - p50) / 25.0)), 4)
    if profile == PROFILE_OSCURA:
        base = 0.6
        if ratio_night_day is not None:
            base += 0.2 * min(1.0, max(0.0, (0.7 - ratio_night_day) / 0.4))
        if lum is not None and lum_threshold > 0:
            base += 0.2 * min(1.0, max(0.0, (lum_threshold - lum) / lum_threshold))
        return round(_clip(base), 4)
    if profile in (PROFILE_ALTO_TRANSITO, PROFILE_MOVIMIENTO_RAPIDO):
        return round(_clip(0.6 + 0.4 * min(1.0, (events_h - 60.0) / 120.0)), 4)
    if profile == PROFILE_BAJO_TRANSITO:
        return round(_clip(0.6 + 0.4 * min(1.0, (15.0 - events_h) / 15.0)), 4)
    if profile == PROFILE_INESTABLE:
        if reconn_h >= 10.0:
            return round(_clip(0.6 + 0.4 * min(1.0, (reconn_h - 10.0) / 30.0)), 4)
        return round(_clip(0.6 + 0.4 * min(1.0, total_errors_67m / 200.0)), 4)
    return 0.5


def propose_profile(stats: Any, *, now: float | None = None,
                    luminance_threshold: float = DEFAULT_LUMINANCE_THRESHOLD
                    ) -> CaptureProfileDecision:
    """Clasificación pura de una sola ventana (sin histéresis)."""
    try:
        if not isinstance(stats, CameraStats):
            stats = CameraStats.from_dict(stats, now=now)
        window = _window_dict(stats, now)
        day_night = {
            "day": _day_night_slot(stats.day_faces, stats.day_side_p50,
                                   stats.sharpness_p50),
            "night": _day_night_slot(stats.night_faces,
                                     stats.night_side_p50,
                                     stats.sharpness_p50),
        }
    except Exception:  # noqa: BLE001 — fail-safe I3
        return CaptureProfileDecision(
            camera_id="", profile=PROFILE_ESTANDAR, confidence=0.0,
            reasons=["fail_safe:entrada_corrupta"], insufficient_data=True,
            overrides={}, within_bounds=True, previous=None,
            window={"since": 0.0, "until": 0.0, "n_faces": 0, "events": 0,
                    "day": 0, "night": 0},
            day_night={"day": None, "night": None},
            proposed_profile=PROFILE_ESTANDAR)

    reasons: list[str] = []
    insufficient = (
        int(stats.faces_n or 0) < MIN_FACES
        or int(stats.events or 0) < MIN_EVENTS
        or float(stats.window_s or 0.0) < MIN_WINDOW_S
    )
    if insufficient:
        reasons.append(
            f"datos_insuficientes: faces_n={stats.faces_n}<{MIN_FACES} "
            f"o events={stats.events}<{MIN_EVENTS} "
            f"o window_s={stats.window_s:.0f}<{int(MIN_WINDOW_S)}")
        return CaptureProfileDecision(
            camera_id=str(stats.camera_id), profile=PROFILE_ESTANDAR,
            confidence=0.0, reasons=reasons, insufficient_data=True,
            overrides={}, within_bounds=True, previous=None, window=window,
            day_night=day_night, local_id=str(stats.local_id),
            proposed_profile=PROFILE_ESTANDAR)

    window_s = float(stats.window_s)
    events_h = (float(stats.events) * 3600.0 / window_s
                if window_s > 0 else 0.0)
    reconn_h = (float(stats.reconnects) * 3600.0 / window_s
                if window_s > 0 else 0.0)
    if stats.frames_per_event is not None:
        frames_per_event = float(stats.frames_per_event)
    elif stats.fps_processed is not None and stats.events:
        frames_per_event = (float(stats.fps_processed) * window_s
                            / float(stats.events))
    else:
        frames_per_event = None
    total_errors = (int(stats.decode_errors) + int(stats.read_failures)
                    + int(stats.open_failures) + int(stats.failed_captures))
    total_errors_67m = (total_errors * (67.0 * 60.0) / window_s
                        if window_s > 0 else float(total_errors))
    fail_pct = None
    if stats.frames_read is not None and int(stats.frames_read) > 0:
        fail_pct = (100.0 * (int(stats.decode_errors)
                             + int(stats.read_failures))
                    / float(stats.frames_read))
    p50 = stats.face_side_p50
    night_day_ratio = None
    if (stats.day_side_p50 is not None and stats.night_side_p50 is not None
            and float(stats.day_side_p50) > 0):
        night_day_ratio = float(stats.night_side_p50) / float(
            stats.day_side_p50)
    lum = stats.luminance_mean

    signals: dict[str, bool] = {
        PROFILE_CERCANA: p50 is not None and float(p50) >= 60.0,
        PROFILE_LEJANA: p50 is not None and float(p50) < 40.0,
        PROFILE_OSCURA: bool(
            int(stats.day_faces) >= MIN_FACES
            and int(stats.night_faces) >= MIN_FACES
            and night_day_ratio is not None and night_day_ratio < 0.7
            and lum is not None and float(lum) < float(luminance_threshold)
        ),
        PROFILE_ALTO_TRANSITO: bool(
            events_h >= 60.0 and frames_per_event is not None
            and frames_per_event >= 40.0),
        PROFILE_BAJO_TRANSITO: events_h < 15.0,
        PROFILE_MOVIMIENTO_RAPIDO: bool(
            events_h >= 60.0 and frames_per_event is not None
            and frames_per_event < 40.0),
        PROFILE_INESTABLE: bool(
            reconn_h >= 10.0
            or (fail_pct is not None and fail_pct >= 1.0)
            or total_errors_67m >= 50.0),
    }
    sig_reasons = {
        PROFILE_CERCANA: f"p50={p50:.1f}>=60" if p50 is not None else "",
        PROFILE_LEJANA: f"p50={p50:.1f}<40" if p50 is not None else "",
        PROFILE_OSCURA: (
            f"ratio_noche_dia={night_day_ratio:.2f}<0.7,"
            f"lum={lum:.1f}<{luminance_threshold:.1f}"
            if night_day_ratio is not None and lum is not None else ""),
        PROFILE_ALTO_TRANSITO: (
            f"events/h={events_h:.1f}>=60,"
            f"frames/evento={frames_per_event:.1f}>=40"
            if frames_per_event is not None else ""),
        PROFILE_BAJO_TRANSITO: f"events/h={events_h:.1f}<15",
        PROFILE_MOVIMIENTO_RAPIDO: (
            f"events/h={events_h:.1f}>=60,"
            f"frames/evento={frames_per_event:.1f}<40"
            if frames_per_event is not None else ""),
        PROFILE_INESTABLE: (
            f"reconn/h={reconn_h:.2f}>=10"
            if reconn_h >= 10.0 else
            f"fallos_pct={fail_pct:.2f}>=1" if fail_pct is not None
            and fail_pct >= 1.0 else
            f"errores_67m={total_errors_67m:.1f}>=50"),
    }
    profile = PROFILE_ESTANDAR
    for cand in PROFILE_PRIORITY:
        if signals.get(cand):
            profile = cand
            reasons.append(f"{cand}: {sig_reasons.get(cand, 'senal')}")
            break
    if profile == PROFILE_ESTANDAR:
        reasons.append("sin_senal_de_perfil: estandar_default")
        confidence = 0.5
    else:
        confidence = _confidence_for(
            profile, p50=p50, events_h=events_h,
            frames_per_event=frames_per_event, reconn_h=reconn_h,
            total_errors_67m=total_errors_67m,
            ratio_night_day=night_day_ratio, lum=lum,
            lum_threshold=float(luminance_threshold))
    overrides = default_overrides(profile)
    clean, within, rejected = validate_overrides(profile, overrides)
    return CaptureProfileDecision(
        camera_id=str(stats.camera_id), profile=profile,
        confidence=confidence, reasons=reasons, insufficient_data=False,
        overrides=clean, within_bounds=bool(within),
        previous=None, window=window, day_night=day_night,
        local_id=str(stats.local_id), proposed_profile=profile,
        rejected_overrides=rejected, signals=signals)


def decide_profile(stats: Any, *, previous: dict | None = None,
                   history: list | None = None, now: float | None = None,
                   luminance_threshold: float = DEFAULT_LUMINANCE_THRESHOLD
                   ) -> CaptureProfileDecision:
    """Decide perfil aplicando histéresis/cooldown sobre el estado anterior.

    ``previous`` es la entrada persistida de la cámara (o ``None`` si es la
    primera vez). La salida es determinista para los mismos inputs y ``now``.
    """
    proposed = propose_profile(stats, now=now,
                               luminance_threshold=luminance_threshold)
    proposed.proposed_profile = proposed.profile
    st = stats if isinstance(stats, CameraStats) else CameraStats.from_dict(
        stats, now=now)
    proposed.local_id = str(st.local_id)
    # V4/S14b: política global única. El perfil propuesto y sus valores quedan
    # como diagnóstico (diagnostic_overrides); los overrides efectivos son
    # siempre {} y no se cambian algoritmos/umbrales por cámara.
    proposed.diagnostic_overrides = copy.deepcopy(proposed.overrides or {})
    proposed.overrides = {}
    proposed.within_bounds = True
    proposed.rejected_overrides = []
    proposed.policy_version = GLOBAL_POLICY_VERSION

    if previous is not None and not isinstance(previous, dict) \
            and hasattr(previous, "to_dict"):
        try:
            previous = previous.to_dict()
        except Exception:  # noqa: BLE001
            previous = None
    prev = previous if isinstance(previous, dict) else None
    if not prev or not prev.get("profile"):
        # Primera observación: se acepta el perfil propuesto (bootstrap).
        proposed.previous = None
        proposed.accepted_change = True
        proposed.pending_profile = None
        proposed.pending_count = 0
        return proposed

    old_profile = str(prev.get("profile") or PROFILE_ESTANDAR)
    if old_profile not in ALL_PROFILES:
        old_profile = PROFILE_ESTANDAR
    # V4/S14b: aunque exista un archivo runtime previo con overrides, la
    # política global los desactiva efectivamente (diagnóstico preservado).
    old_diag = (copy.deepcopy(prev.get("overrides"))
                if isinstance(prev.get("overrides"), dict) else {})
    old_overrides = {}
    prev_snapshot = {"profile": old_profile, "overrides": {}}
    _ = old_diag

    if proposed.insufficient_data:
        # I1: sin datos suficientes -> salida segura estándar; no recalcula.
        proposed.profile = PROFILE_ESTANDAR
        proposed.overrides = {}
        proposed.diagnostic_overrides = {}
        proposed.within_bounds = True
        proposed.previous = prev_snapshot
        proposed.accepted_change = False
        proposed.pending_profile = None
        proposed.pending_count = 0
        proposed.policy_version = GLOBAL_POLICY_VERSION
        return proposed

    def _keep_old(pending_profile: str | None = None,
                  pending_count: int = 0,
                  extra_reason: str | None = None
                  ) -> CaptureProfileDecision:
        reasons = list(proposed.reasons)
        if extra_reason:
            reasons.append(extra_reason)
        return CaptureProfileDecision(
            camera_id=proposed.camera_id, profile=old_profile,
            confidence=proposed.confidence, reasons=reasons,
            insufficient_data=False, overrides=old_overrides,
            within_bounds=True, previous=prev_snapshot,
            window=proposed.window, day_night=proposed.day_night,
            local_id=proposed.local_id,
            proposed_profile=proposed.profile,
            pending_profile=(pending_profile if pending_profile
                             and pending_profile != old_profile else None),
            pending_count=int(pending_count or 0),
            accepted_change=False, rejected_overrides=[],
            signals=dict(proposed.signals),
            diagnostic_overrides=dict(proposed.diagnostic_overrides or {}),
            policy_version=GLOBAL_POLICY_VERSION)

    if proposed.profile == old_profile:
        # Mismo perfil: se refrescan diagnóstico/ventana; no se pisa previous.
        return CaptureProfileDecision(
            camera_id=proposed.camera_id, profile=old_profile,
            confidence=proposed.confidence, reasons=list(proposed.reasons),
            insufficient_data=False, overrides={}, within_bounds=True,
            previous=prev_snapshot, window=proposed.window,
            day_night=proposed.day_night, local_id=proposed.local_id,
            proposed_profile=proposed.profile, pending_profile=None,
            pending_count=0, accepted_change=False, rejected_overrides=[],
            signals=dict(proposed.signals),
            diagnostic_overrides=dict(proposed.diagnostic_overrides or {}),
            policy_version=GLOBAL_POLICY_VERSION)

    # Cooldown: como máximo un cambio por ventana >= 6 h.
    last_change = prev.get("last_change_ts", prev.get("updated_ts"))
    if (now is not None and last_change not in (None, 0)
            and float(now) >= float(last_change)
            and (float(now) - float(last_change)) < MIN_CHANGE_INTERVAL_S):
        return _keep_old(prev.get("pending_profile"),
                         int(prev.get("pending_count", 0) or 0),
                         "cooldown_6h")

    # Confianza alta: cambio inmediato.
    if proposed.confidence >= HYSTERESIS_CONFIDENCE:
        return CaptureProfileDecision(
            camera_id=proposed.camera_id, profile=proposed.profile,
            confidence=proposed.confidence, reasons=list(proposed.reasons),
            insufficient_data=False,
            overrides=dict(proposed.overrides),
            within_bounds=bool(proposed.within_bounds), previous=prev_snapshot,
            window=proposed.window, day_night=proposed.day_night,
            local_id=proposed.local_id,
            proposed_profile=proposed.profile, pending_profile=None,
            pending_count=0, accepted_change=True,
            rejected_overrides=list(proposed.rejected_overrides),
            signals=dict(proposed.signals),
            diagnostic_overrides=dict(proposed.diagnostic_overrides or {}),
            policy_version=GLOBAL_POLICY_VERSION)

    # Histéresis: 2 ventanas consecutivas con la misma propuesta.
    prev_pending = prev.get("pending_profile")
    prev_count = int(prev.get("pending_count", 0) or 0)
    if prev_pending == proposed.profile:
        count = prev_count + 1
    else:
        count = 1
    if count >= HYSTERESIS_WINDOWS:
        return CaptureProfileDecision(
            camera_id=proposed.camera_id, profile=proposed.profile,
            confidence=proposed.confidence, reasons=list(proposed.reasons),
            insufficient_data=False, overrides=dict(proposed.overrides),
            within_bounds=bool(proposed.within_bounds),
            previous=prev_snapshot, window=proposed.window,
            day_night=proposed.day_night, local_id=proposed.local_id,
            proposed_profile=proposed.profile, pending_profile=None,
            pending_count=0, accepted_change=True,
            rejected_overrides=list(proposed.rejected_overrides),
            signals=dict(proposed.signals),
            diagnostic_overrides=dict(proposed.diagnostic_overrides or {}),
            policy_version=GLOBAL_POLICY_VERSION)
    return _keep_old(proposed.profile, count, "hysteresis_1_ventana")


# --------------------------------------------------------------------------
# Persistencia runtime y reversión
# --------------------------------------------------------------------------

PROFILES_RELATIVE_PATH = os.path.join("motor", "calib",
                                      "camera_profiles.json")


def profiles_path(ruta: str = ".", path: str | None = None) -> str:
    if path:
        return str(path)
    return os.path.join(os.path.abspath(ruta), PROFILES_RELATIVE_PATH)


def load_profiles(ruta: str = ".", *, path: str | None = None) -> dict:
    """Carga el JSON de perfiles; corrupto/ausente -> ``{}`` (fail-safe)."""
    p = profiles_path(ruta, path)
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("cameras"), dict):
            return dict(data["cameras"])
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items()
                    if isinstance(v, dict) and not str(k).startswith("_")}
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_profiles(ruta: str, profiles: dict, *, path: str | None = None
                  ) -> bool:
    """Guarda perfiles con escritura atómica (solo agregados, I7)."""
    p = profiles_path(ruta, path)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        payload = {"version": 1,
                   "cameras": {str(k): _sanitize_entry(v)
                               for k, v in sorted((profiles or {}).items())
                               if isinstance(v, dict)}}
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True,
                      ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, p)
        return True
    except Exception:  # noqa: BLE001
        try:
            if os.path.exists(str(p) + ".tmp"):
                os.unlink(str(p) + ".tmp")
        except OSError:
            pass
        return False


def _sanitize_entry(entry: dict) -> dict:
    """Deja solo campos de perfil/agregados (I7: nada sensible)."""
    out = {
        "profile": str(entry.get("profile") or PROFILE_ESTANDAR),
        "overrides": {},
        "previous": None,
        "updated_ts": entry.get("updated_ts"),
        "window": copy.deepcopy(entry.get("window") or {}),
        "confidence": round(float(entry.get("confidence", 0.0) or 0.0), 4),
    }
    prof = out["profile"] if out["profile"] in ALL_PROFILES else PROFILE_ESTANDAR
    out["profile"] = prof
    clean, _ok, _rej = validate_overrides(
        prof, entry.get("overrides") if isinstance(entry.get("overrides"),
                                                   dict) else {})
    # V4/S14b: política global -> nunca se persisten overrides efectivos.
    out["overrides"] = clean if OVERRIDES_ENABLED else {}
    prev = entry.get("previous")
    if isinstance(prev, dict):
        p_prof = str(prev.get("profile") or PROFILE_ESTANDAR)
        if p_prof not in ALL_PROFILES:
            p_prof = PROFILE_ESTANDAR
        p_clean, _o, _r = validate_overrides(
            p_prof, prev.get("overrides")
            if isinstance(prev.get("overrides"), dict) else {})
        out["previous"] = {
            "profile": p_prof,
            "overrides": p_clean if OVERRIDES_ENABLED else {}}
    if "pending_profile" in entry:
        out["pending_profile"] = entry.get("pending_profile")
    if "pending_count" in entry:
        out["pending_count"] = int(entry.get("pending_count", 0) or 0)
    if "last_change_ts" in entry:
        out["last_change_ts"] = entry.get("last_change_ts")
    if "reasons" in entry:
        out["reasons"] = [str(r) for r in (entry.get("reasons") or [])][:20]
    for k in ("local_id", "camera_id"):
        if k in entry:
            out[k] = str(entry.get(k) or "")
    return out


def decision_to_entry(decision: CaptureProfileDecision,
                      previous_entry: dict | None = None, *,
                      now: float | None = None) -> dict:
    """Convierte una decisión en entrada persistible (con previous/reversión)."""
    dec = decision.to_dict()
    old = previous_entry if isinstance(previous_entry, dict) else None
    new_profile = dec["profile"]
    new_overrides = dict(dec["overrides"])
    updated = float(now) if now is not None else (
        old.get("updated_ts") if old else None)
    if dec["insufficient_data"] and old and old.get("profile"):
        # I5: no se recalcula ni se pisa un perfil aprendido con datos cortos.
        kept = _sanitize_entry(copy.deepcopy(old))
        return kept
    if old and old.get("profile"):
        old_profile = str(old.get("profile") or PROFILE_ESTANDAR)
        old_overrides = (dict(old.get("overrides") or {})
                         if OVERRIDES_ENABLED else {})
        changed = (new_profile != old_profile
                   or new_overrides != old_overrides)
        if changed and dec.get("accepted_change", True):
            entry = {
                "profile": new_profile,
                "overrides": new_overrides,
                "previous": {"profile": old_profile,
                             "overrides": old_overrides},
                "updated_ts": updated,
                "window": dec.get("window") or {},
                "confidence": dec.get("confidence", 0.0),
                "last_change_ts": updated,
                "pending_profile": None,
                "pending_count": 0,
                "reasons": list(dec.get("reasons") or []),
            }
            if dec.get("camera_id"):
                entry["camera_id"] = str(dec.get("camera_id"))
            if dec.get("local_id"):
                entry["local_id"] = str(dec.get("local_id"))
            return _sanitize_entry(entry)
        # Mismo perfil/overrides o cambio pendiente (histéresis): conservar
        # previous y last_change_ts; actualizar metadatos de la ventana.
        entry = _sanitize_entry(copy.deepcopy(old))
        entry["profile"] = old_profile if not dec.get("accepted_change") \
            else new_profile
        entry["overrides"] = (old_overrides if not dec.get("accepted_change")
                              else new_overrides)
        entry["updated_ts"] = updated
        entry["window"] = dec.get("window") or {}
        entry["confidence"] = dec.get("confidence", 0.0)
        if dec.get("accepted_change") and changed:
            entry["previous"] = {"profile": old_profile,
                                 "overrides": old_overrides}
            entry["last_change_ts"] = updated
        if dec.get("pending_profile"):
            entry["pending_profile"] = dec.get("pending_profile")
            entry["pending_count"] = int(dec.get("pending_count", 0) or 0)
        else:
            entry.pop("pending_profile", None)
            entry.pop("pending_count", None)
        if dec.get("reasons"):
            entry["reasons"] = list(dec.get("reasons") or [])
        if dec.get("camera_id"):
            entry["camera_id"] = str(dec.get("camera_id"))
        if dec.get("local_id"):
            entry["local_id"] = str(dec.get("local_id"))
        return _sanitize_entry(entry)
    # Primera escritura: si se aplica algo distinto del default global, el
    # estado anterior recuperable es `estandar` sin overrides (I4).
    base_previous = None
    if new_profile != PROFILE_ESTANDAR or new_overrides:
        base_previous = {"profile": PROFILE_ESTANDAR, "overrides": {}}
    entry = {
        "profile": new_profile,
        "overrides": new_overrides,
        "previous": base_previous,
        "updated_ts": updated,
        "window": dec.get("window") or {},
        "confidence": dec.get("confidence", 0.0),
        "last_change_ts": updated,
        "pending_profile": None,
        "pending_count": 0,
        "reasons": list(dec.get("reasons") or []),
    }
    if dec.get("camera_id"):
        entry["camera_id"] = str(dec.get("camera_id"))
    if dec.get("local_id"):
        entry["local_id"] = str(dec.get("local_id"))
    return _sanitize_entry(entry)


def apply_profiles(ruta: str, stats_list: Iterable[Any], *,
                   now: float | None = None, write: bool = False,
                   dry_run: bool | None = None,
                   path: str | None = None) -> dict:
    """Evalúa cámara(s) y (si ``write=True`` y no dry-run) persiste perfiles.

    Sin ``write``/con ``dry_run=True`` no escribe nada (I8). Devuelve el
    informe de decisiones/cambios para comparar antes/después por cámara.
    """
    if dry_run is True:
        write = False
    profiles = load_profiles(ruta, path=path)
    decisions: dict[str, CaptureProfileDecision] = {}
    before: dict[str, dict | None] = {}
    after: dict[str, dict] = {}
    changed: list[str] = []
    for idx, raw in enumerate(stats_list or ()):
        try:
            stats = raw if isinstance(raw, CameraStats) else \
                CameraStats.from_dict(raw, now=now)
            if not stats.camera_id and isinstance(raw, dict):
                stats.camera_id = str(raw.get("camera_id", ""))
            key = stats.key or f"cam:{idx}"
            old = profiles.get(key)
            dec = decide_profile(stats, previous=old, now=now)
            new_entry = decision_to_entry(dec, old, now=now)
            decisions[key] = dec
            before[key] = copy.deepcopy(old)
            after[key] = new_entry
            if old != new_entry:
                changed.append(key)
            profiles[key] = new_entry
        except Exception:  # noqa: BLE001 — fail-safe por cámara
            key = f"cam:{idx}"
            dec = CaptureProfileDecision(
                camera_id=key, profile=PROFILE_ESTANDAR, confidence=0.0,
                reasons=["fail_safe:entrada_corrupta"], insufficient_data=True,
                overrides={}, within_bounds=True,
                window={}, day_night={"day": None, "night": None},
                proposed_profile=PROFILE_ESTANDAR)
            decisions[key] = dec
            before[key] = profiles.get(key)
            after[key] = profiles.get(key) or decision_to_entry(dec, None,
                                                                 now=now)
            profiles[key] = after[key]
    written = False
    if write and not dry_run:
        written = save_profiles(ruta, profiles, path=path)
    return {
        "profiles": profiles,
        "decisions": {k: v.to_dict() for k, v in decisions.items()},
        "before": before,
        "after": after,
        "changed": changed,
        "written": bool(written),
        "dry_run": bool(not (write and not dry_run)),
    }


def _resolve_key(profiles: dict, camera: str) -> str | None:
    cam = str(camera)
    if cam in profiles:
        return cam
    for key, entry in profiles.items():
        if isinstance(entry, dict) and str(entry.get("camera_id")) == cam:
            return key
    # Permitir "local:cam" y "cam"
    if ":" in cam:
        return None
    for key in profiles:
        if str(key).endswith(":" + cam):
            return key
    return None


def revert_profile(ruta: str, camera: str, *, path: str | None = None,
                   now: float | None = None, write: bool = True) -> dict:
    """Restaura el ``previous`` de una cámara (idempotente)."""
    profiles = load_profiles(ruta, path=path)
    key = _resolve_key(profiles, str(camera))
    if key is None:
        return {"reverted": False, "key": str(camera), "reason": "not_found",
                "entry": None}
    entry = profiles.get(key) or {}
    prev = entry.get("previous")
    if not isinstance(prev, dict) or not prev.get("profile"):
        return {"reverted": False, "key": key, "reason": "no_previous",
                "entry": copy.deepcopy(entry)}
    restored = {
        "profile": str(prev.get("profile") or PROFILE_ESTANDAR),
        "overrides": copy.deepcopy(prev.get("overrides") or {}),
        "previous": None,
        "updated_ts": (float(now) if now is not None
                       else entry.get("updated_ts")),
        "window": copy.deepcopy(entry.get("window") or {}),
        "confidence": entry.get("confidence", 0.0),
        "last_change_ts": (float(now) if now is not None
                           else entry.get("last_change_ts")),
        "reasons": ["revertido"],
    }
    if entry.get("camera_id"):
        restored["camera_id"] = entry.get("camera_id")
    if entry.get("local_id"):
        restored["local_id"] = entry.get("local_id")
    restored = _sanitize_entry(restored)
    profiles[key] = restored
    if write:
        save_profiles(ruta, profiles, path=path)
    return {"reverted": True, "key": key, "reason": "ok",
            "entry": copy.deepcopy(restored)}


revert_camera_profile = revert_profile


def revert_all(ruta: str, *, path: str | None = None,
               now: float | None = None) -> dict:
    """Revierte todas las cámaras con ``previous`` (idempotente)."""
    profiles = load_profiles(ruta, path=path)
    out: dict[str, dict] = {}
    count = 0
    for key in sorted(profiles):
        entry = profiles.get(key) or {}
        prev = entry.get("previous")
        if isinstance(prev, dict) and prev.get("profile"):
            restored = _sanitize_entry({
                "profile": prev.get("profile"),
                "overrides": prev.get("overrides") or {},
                "previous": None,
                "updated_ts": (float(now) if now is not None
                               else entry.get("updated_ts")),
                "window": entry.get("window") or {},
                "confidence": entry.get("confidence", 0.0),
                "last_change_ts": (float(now) if now is not None
                                   else entry.get("last_change_ts")),
                "reasons": ["revertido"],
                "camera_id": entry.get("camera_id", ""),
                "local_id": entry.get("local_id", ""),
            })
            profiles[key] = restored
            out[key] = copy.deepcopy(restored)
            count += 1
    if count:
        save_profiles(ruta, profiles, path=path)
    return {"reverted": count, "entries": out}


def get_profile_entry(profiles: dict, camera_id: str,
                      local_id: str | None = None) -> dict | None:
    """Busca la entrada por ``local:cam`` o por ``camera_id``."""
    if not isinstance(profiles, dict):
        return None
    if local_id is not None:
        key = f"{local_id}:{camera_id}"
        if key in profiles:
            return profiles[key]
    if str(camera_id) in profiles:
        return profiles[str(camera_id)]
    key = _resolve_key(profiles, str(camera_id))
    return profiles.get(key) if key is not None else None


def profile_summary(profile: str) -> dict:
    """Metadatos públicos del perfil (para informes)."""
    prof = profile if profile in ALL_PROFILES else PROFILE_ESTANDAR
    return {
        "profile": prof,
        "description": PROFILE_DESCRIPTIONS.get(prof, ""),
        "default_overrides": (default_overrides(prof)
                              if OVERRIDES_ENABLED else {}),
        "diagnostic_overrides": default_overrides(prof),
        "overrides_enabled": bool(OVERRIDES_ENABLED),
        "policy_version": GLOBAL_POLICY_VERSION,
        "ranges": {k: {"min": v[0], "max": v[1], "default": v[2]}
                   for k, v in PROFILE_RANGES.get(prof, {}).items()},
    }


# Alias de compatibilidad para llamadores/verificadores.
decide_capture_profile = decide_profile
learn_profile = decide_profile
load_camera_profiles = load_profiles
save_camera_profiles = save_profiles
apply_capture_profiles = apply_profiles
revert = revert_profile
