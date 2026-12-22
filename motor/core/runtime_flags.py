"""V4.7 B06: flags efectivos del PROCESO REAL para el pipeline clasico (ojos).

El smoke verificaba los flags de ojos con ``Config.from_env`` (codigo nuevo),
no con el proceso realmente en marcha. Aqui cada servicio Python que consume la
politica compartida escribe, al arrancar, un fichero acotado con su pid, hora de
arranque y flags efectivos. ``read_runtime_flags`` solo considera procesos
vivos, de modo que el smoke comprueba el proceso real.

Sin secretos ni entorno completo: solo nombre y valor de cada flag.
"""
from __future__ import annotations

import json
import os
import time

_DIR = os.path.join("motor", "logs")


def _pid_alive(pid) -> bool:
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def effective_flags(config=None, extra: dict | None = None) -> dict:
    """Mapa de flags efectivos (snake_case) del proceso actual."""
    flags: dict = {}
    try:
        from motor.core.config import Config
        cfg = config if config is not None else Config()
        for name in (
            "purity_quarantine_veto", "merge_impure_dst_guard",
            "merge_side_moving", "merge_singleton_same_cam",
            "hq_identity_assist", "hq_assist_require_hq_offer",
            "hq_assist_require_same_track", "hq_assist_shadow",
            "rescue_enabled", "rescue_fusion", "keep_low_quality",
        ):
            flags[name] = int(bool(getattr(cfg, name, False)))
    except Exception:  # noqa: BLE001
        pass
    try:
        from motor.core.multiscale_detector import multiscale_enabled
        flags["multiscale_detect"] = int(bool(multiscale_enabled()))
    except Exception:  # noqa: BLE001
        pass
    try:
        from motor.core.prefilter import (
            adaptive_enhancement_enabled, adaptive_enhancement_shadow,
            preserve_native_resolution)
        ae = bool(adaptive_enhancement_enabled())
        flags["ae_enabled"] = int(ae)
        flags["ae"] = int(ae)
        flags["ae_shadow"] = int(bool(adaptive_enhancement_shadow()))
        flags["preserve_native_resolution"] = int(bool(
            preserve_native_resolution()))
    except Exception:  # noqa: BLE001
        pass
    try:
        from motor.core.compressed_ring_buffer import retro_buffer_enabled
        flags["retro_buffer"] = int(bool(retro_buffer_enabled()))
    except Exception:  # noqa: BLE001
        pass
    try:
        from motor.core.quality import best_photo_enabled
        flags["best_photo_v3"] = int(bool(best_photo_enabled()))
    except Exception:  # noqa: BLE001
        pass
    # V4.9: flags de captura HQ histórica (config efectiva del proceso).
    try:
        from motor.core.config import Config as _CfgHQ
        cfg_h = config if config is not None else _CfgHQ()
        flags["hq_history"] = int(bool(
            getattr(cfg_h, "hq_history_enabled", False)))
        # V4.10 (D13): conservar precisión decimal de los flags reales
        # (antes `int(float(0.9))->0`, `int(float(2.5))->2`).
        def _dec(name, defecto):
            try:
                return round(float(getattr(cfg_h, name, defecto) or defecto), 3)
            except (TypeError, ValueError):
                return float(defecto)

        flags["hq_history_window_s"] = _dec("hq_history_window_s", 45.0)
        flags["hq_history_max_window_s"] = _dec("hq_history_max_window_s", 60.0)
        flags["hq_history_post_s"] = _dec("hq_history_post_s", 2.5)
        flags["hq_history_clock_tol_s"] = _dec("hq_history_clock_tol_s", 0.9)
        flags["hq_history_require_geometry"] = int(bool(
            getattr(cfg_h, "hq_history_require_geometry", True)))
    except Exception:  # noqa: BLE001
        pass
    for k, v in (extra or {}).items():
        key = str(k)
        if key.startswith("RF_"):
            key = key[3:].lower()
            if key == "ae_enabled":
                pass
        flags[str(key).lower()] = int(bool(v))
    return flags


def _path(root: str, role: str) -> str:
    return os.path.join(str(root), _DIR, f"effective_flags_{role}.json")


def write_runtime_flags(root: str, *, role: str, pid: int | None = None,
                        config=None, extra: dict | None = None) -> str:
    """Escribe los flags efectivos del proceso actual (atomico, best-effort)."""
    path = _path(root, str(role))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "role": str(role),
            "pid": int(pid if pid is not None else os.getpid()),
            "started": time.time(),
            "flags": effective_flags(config, extra),
        }
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=True)
        os.replace(tmp, path)
    except OSError:
        pass
    return path


def _list_files(root: str) -> list[str]:
    d = os.path.join(str(root), _DIR)
    try:
        return [os.path.join(d, f) for f in os.listdir(d)
                if f.startswith("effective_flags_") and f.endswith(".json")]
    except OSError:
        return []


def read_runtime_flags(root: str, *, role: str | None = None,
                       alive_only: bool = True) -> dict:
    """Lee los flags efectivos de los procesos vivos (fusion si no hay rol)."""
    files = _list_files(root)
    cands = []
    for p in files:
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if role is not None and str(data.get("role")) != str(role):
            continue
        alive = _pid_alive(data.get("pid"))
        if alive_only and not alive:
            continue
        data["alive"] = alive
        data["_mtime"] = os.path.getmtime(p)
        cands.append(data)
    if not cands:
        return {"alive": False, "flags": {}}
    cands.sort(key=lambda d: float(d.get("_mtime", 0.0)))
    merged: dict = {}
    for d in cands:
        fl = d.get("flags")
        if isinstance(fl, dict):
            merged.update(fl)
    newest = cands[-1]
    return {
        "alive": any(bool(d.get("alive")) for d in cands),
        "pid": newest.get("pid"),
        "role": newest.get("role"),
        "started": newest.get("started"),
        "roles": [str(d.get("role")) for d in cands],
        "flags": merged,
    }
