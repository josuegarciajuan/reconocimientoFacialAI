"""Registro de camaras por instancia (resolucion en servidor).

El cliente (navegador) nunca dicta una URL: pide una IDENTIDAD de camara
``{source, instance, id}`` y el servidor resuelve la fuente interna de ESA
instancia. Cada instancia (RF laboral, Ojos personal) tiene su propio origen,
de modo que la misma ID numerica en RF y Ojos son camaras distintas y la
autorizacion de una no concede acceso a la otra.

Configuracion (env ``JOSVISION_CAMERA_SOURCES``, JSON)::

    {"ojos": {"live_base": "http://127.0.0.1:8084",
              "token_secret_env": "RF_LIVE_TOKEN",
              "instances": ["ojos"],
              "cameras": null},
     "rf":   {"live_base": "https://...", "token_secret_env": "RF_LIVE_TOKEN_RF",
              "instances": ["laboral"], "cameras": [1, 2, 3]}}

``cameras`` (opcional) restringe las IDs autorizadas en esa instancia.
Si una instancia no esta configurada, la resolucion FALLA explicitamente
(``instance_not_configured``); nunca se reutiliza el live local de otra.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Optional


class CameraSourceError(ValueError):
    """La camara no se puede resolver en la instancia solicitada."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CameraResolver:
    def __init__(self, sources: dict[str, dict], *, env: Optional[dict] = None):
        self._env = dict(os.environ if env is None else env)
        self._sources = {str(k): dict(v) for k, v in (sources or {}).items()}

    @classmethod
    def from_env(cls, env: Optional[dict] = None, extra: Optional[dict] = None) -> "CameraResolver":
        env = dict(os.environ if env is None else env)
        raw = env.get("JOSVISION_CAMERA_SOURCES", "").strip()
        sources: dict[str, dict] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    sources = {str(k): dict(v) for k, v in parsed.items() if isinstance(v, dict)}
            except json.JSONDecodeError:
                sources = {}
        local = env.get("JOSVISION_LOCAL_SOURCE", "ojos")
        if local and local not in sources:
            sources[local] = {
                "live_base": env.get("JOSVISION_LIVE_BASE", "http://127.0.0.1:8084"),
                "token_secret_env": "RF_LIVE_TOKEN",
                "instances": [env.get("JOSVISION_INSTANCE", local)],
            }
        if env.get("JOSVISION_RF_LIVE_BASE") and "rf" not in sources:
            sources["rf"] = {
                "live_base": env["JOSVISION_RF_LIVE_BASE"],
                "token_secret_env": "JOSVISION_RF_LIVE_TOKEN",
                "instances": [env.get("JOSVISION_RF_INSTANCE", "laboral")],
            }
        if extra:
            for k, v in extra.items():
                sources[str(k)] = dict(v)
        return cls(sources, env=env)

    def configured(self) -> bool:
        return bool(self._sources)

    def sources(self) -> list[dict]:
        """Descripcion publica de instancias configuradas (sin URLs ni secretos)."""
        out = []
        for key, cfg in sorted(self._sources.items()):
            out.append({
                "key": key,
                "instances": list(cfg.get("instances") or []),
                "authorized_ids": (list(cfg["cameras"]) if cfg.get("cameras") is not None else None),
            })
        return out

    def resolve(self, camera: dict) -> dict:
        if not isinstance(camera, dict):
            raise CameraSourceError("camera_invalid", "camara invalida")
        key = str(camera.get("source") or "").strip()
        instance = str(camera.get("instance") or key).strip()
        cam_id = str(camera.get("id") or "").strip()
        if not key or not cam_id:
            raise CameraSourceError("camera_incomplete", "faltan source o id")
        if not cam_id.isdigit() or int(cam_id) <= 0:
            raise CameraSourceError("camera_id_invalid", "el id de camara debe ser numerico positivo")
        cfg = self._sources.get(key)
        if cfg is None:
            raise CameraSourceError("instance_not_configured",
                                    f"la instancia {key!r} no esta configurada en el servidor")
        allowed_instances = [str(x) for x in (cfg.get("instances") or [])]
        if allowed_instances and instance not in allowed_instances:
            raise CameraSourceError("instance_scope_mismatch",
                                    f"la instancia {instance!r} no pertenece al ambito {key!r}")
        allowed_ids = cfg.get("cameras")
        if allowed_ids is not None and int(cam_id) not in {int(x) for x in allowed_ids}:
            raise CameraSourceError("camera_not_in_instance",
                                    f"la camara {cam_id} no existe en la instancia {key!r}")
        kind = str(cfg.get("kind") or "mjpeg_http").strip().lower()
        if not kind:
            raise CameraSourceError("source_kind_invalid", "la instancia no declara tipo de fuente")
        live_base = str(cfg.get("live_base") or "").rstrip("/")
        if not live_base.startswith(("http://", "https://")):
            raise CameraSourceError("live_base_invalid", "live_base no es una URL http(s)")
        ticket = ""
        secret_env = cfg.get("token_secret_env")
        if secret_env:
            signing_key = self._env.get(str(secret_env), "")
            window_s = int(cfg.get("token_window_s") or 300)
            if signing_key:
                window = int(time.time() // window_s)
                ticket = hmac.new(signing_key.encode("utf-8"), f"live:{cam_id}:{window}".encode("utf-8"),
                                  hashlib.sha256).hexdigest()
        url = f"{live_base}/live?id={cam_id}" + (f"&token={ticket}" if ticket else "")
        out = {"kind": kind, "url": url, "source": key, "instance": instance,
               "camera_id": cam_id, "signed": bool(ticket)}
        # Parametros opcionales por tipo (se conservan sin exponerlos al cliente).
        for k in ("interval_s", "path", "device", "transport", "fps", "scale",
                  "quality", "origin_mode", "realtime", "loop", "width", "height"):
            if k in cfg:
                out[k] = cfg[k]
        return out
