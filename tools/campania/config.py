"""Configuración de la campaña de recall (solo variables `RF_CAMPANIA_*`).

El módulo no toca red ni disco: solo resuelve rutas y parámetros para que el
resto de componentes sea testeable con valores explícitos.
"""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass


def _env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return default if v is None or v == "" else v


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(_env(name, str(default))))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    v = _env(name, "1" if default else "0").strip().lower()
    return v in ("1", "true", "yes", "on", "si", "sí")


def project_root() -> str:
    """Raíz del proyecto (tres niveles por encima de este fichero... dos)."""
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@dataclass
class CampaniaConfig:
    """Parámetros operativos de la campaña."""

    root: str
    fps: float = 3.0
    segment_s: int = 60
    jpeg_quality: int = 60
    # Códec del segmento. XVID (MPEG-4) ~14 KB/fotograma a 704x576; MJPG ~85 KB.
    # Se puede forzar MJPG con RF_CAMPANIA_FOURCC=MJPG si se prefiere calidad
    # intra-fotograma a costa de ~6x disco.
    fourcc: str = "XVID"
    max_long_side: int = 1280
    drain_frames: int = 1
    read_timeout_s: float = 5.0
    reconnect_backoff_s: float = 2.0
    substream: bool = True
    cameras: str = ""

    # Retención y disco (lado dev)
    retention_h: float = 12.0
    min_free_gb: float = 20.0
    spool_max_gb: float = 2.0

    # Oráculo
    oracle_det_size: int = 640
    oracle_det_size_large: int = 1280
    oracle_large_side: int = 1400
    oracle_min_det: float = 0.5
    oracle_min_side_px: float = 24.0
    oracle_min_faceness: float = 0.0
    pase_iou_min: float = 0.3
    pase_max_gap_s: float = 1.5
    pase_dist_factor: float = 2.5
    # `oracle_large_side`: por encima de este lado se usa det_size grande (1280,
    # ~1,5 s/frame). Los segmentos guardados a 1280 usan 640 (~0,2 s), que es lo
    # que cuesta que el oráculo siga el ritmo de 11 cámaras.
    # Fracción de píxeles que deben cambiar para que se invoque al detector.
    motion_min: float = 0.002

    # Correlación
    match_window_s: float = 2.5
    # Un pase más reciente que el snapshot de BD menos este margen no se puede
    # juzgar: la ingesta del clasificador va por detrás (PENDIENTE, no FAIL).
    eval_delay_s: float = 180.0
    crossing_window_s: float = 3.0
    crossing_canvas: tuple[int, int] = (750, 562)
    crossing_margin_px: float = 10.0

    @property
    def data_dir(self) -> str:
        return os.path.join(self.root, "motor", "campania")

    @property
    def spool_dir(self) -> str:
        return os.path.join(self.data_dir, "spool")

    @property
    def state_file(self) -> str:
        return os.path.join(self.spool_dir, "state.json")

    @property
    def stop_file(self) -> str:
        return os.path.join(self.spool_dir, "STOP")

    def camera_ids(self) -> list[str]:
        return [c.strip() for c in self.cameras.split(",") if c.strip()]


def load_config(root: str | None = None) -> CampaniaConfig:
    cfg = CampaniaConfig(
        root=root or _env("RF_CAMPANIA_ROOT", project_root()),
        fps=_env_float("RF_CAMPANIA_FPS", 3.0),
        segment_s=_env_int("RF_CAMPANIA_SEGMENT_S", 60),
        jpeg_quality=_env_int("RF_CAMPANIA_JPEG_QUALITY", 60),
        fourcc=_env("RF_CAMPANIA_FOURCC", "XVID"),
        max_long_side=_env_int("RF_CAMPANIA_MAX_LONG_SIDE", 1280),
        drain_frames=_env_int("RF_CAMPANIA_DRAIN_FRAMES", 1),
        read_timeout_s=_env_float("RF_CAMPANIA_READ_TIMEOUT_S", 5.0),
        reconnect_backoff_s=_env_float("RF_CAMPANIA_RECONNECT_BACKOFF_S", 2.0),
        substream=_env_bool("RF_CAMPANIA_SUBSTREAM", True),
        cameras=_env("RF_CAMPANIA_CAMERAS", ""),
        retention_h=_env_float("RF_CAMPANIA_RETENTION_H", 12.0),
        min_free_gb=_env_float("RF_CAMPANIA_MIN_FREE_GB", 20.0),
        spool_max_gb=_env_float("RF_CAMPANIA_SPOOL_MAX_GB", 2.0),
        oracle_det_size=_env_int("RF_CAMPANIA_ORACLE_DET", 640),
        oracle_det_size_large=_env_int("RF_CAMPANIA_ORACLE_DET_LARGE", 1280),
        oracle_large_side=_env_int("RF_CAMPANIA_ORACLE_LARGE_SIDE", 1400),
        oracle_min_det=_env_float("RF_CAMPANIA_ORACLE_MIN_DET", 0.5),
        oracle_min_side_px=_env_float("RF_CAMPANIA_ORACLE_MIN_SIDE_PX", 24.0),
        oracle_min_faceness=_env_float("RF_CAMPANIA_ORACLE_MIN_FACENESS", 0.0),
        pase_dist_factor=_env_float("RF_CAMPANIA_PASE_DIST_FACTOR", 2.5),
        motion_min=_env_float("RF_CAMPANIA_MOTION_MIN", 0.002),
        match_window_s=_env_float("RF_CAMPANIA_MATCH_WINDOW_S", 2.5),
        eval_delay_s=_env_float("RF_CAMPANIA_EVAL_DELAY_S", 180.0),
        crossing_window_s=_env_float("RF_CAMPANIA_CROSSING_WINDOW_S", 3.0),
    )
    # Sensible: el muestreo nunca puede superar 1/segmento.
    if cfg.fps <= 0.1:
        cfg.fps = 0.1
    if cfg.segment_s < 5:
        cfg.segment_s = 5
    return cfg


def load_cameras(cfg: CampaniaConfig) -> list[dict]:
    """Cámaras activas desde la BD local (`ws.php listado_camaras_bench`).

    Devuelve `[{cam, nombre, url, local_id}]`. Filtra por `RF_CAMPANIA_CAMERAS`.
    """
    try:
        r = subprocess.run(
            ["php", os.path.join(cfg.root, "ws.php"), "listado_camaras_bench"],
            capture_output=True, text=True, timeout=40, cwd=cfg.root,
        )
        data = json.loads(r.stdout.strip() or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return []
    out: list[dict] = []
    allowed = set(cfg.camera_ids())
    for d in data:
        cam = str(d.get("cam") or d.get("id") or "")
        url = str(d.get("url_conexion") or "")
        if not cam or not url.lower().startswith("rtsp://"):
            continue
        if allowed and cam not in allowed:
            continue
        out.append({
            "cam": cam,
            "nombre": str(d.get("nombre") or ""),
            "url": url,
            "local_id": int(d.get("local_id") or 1),
        })
    return out


def substream_url(url: str) -> str:
    """Cambia `subtype=0` por `subtype=1` (substream barato de decodificar)."""
    if "subtype=1" in url:
        return url
    return url.replace("subtype=0", "subtype=1")
