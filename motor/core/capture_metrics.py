#!/usr/bin/env python3
"""Métricas de captura facial V3 (F0) — solo lectura y ligero.

Recoge, sin decodificar vídeo ni tocar la configuración de los motores, una
foto reproducible de la **captura facial** a partir de:

  1. el estado de cada motor de stream (``motor/logs/stream_status*.json``,
     uno por establecimiento/local: p. ej. ``stream_status.json`` para el
     local 1 y ``stream_status_viavalentia.json`` para el local 3);
  2. el consumo efectivo de los procesos ``stream_runner`` de la máquina que
     ejecuta el monitor leyendo ``/proc`` (CPU en ticks, RSS) y las presiones
     del sistema (``/proc/pressure/*``);
  3. las cámaras configuradas (fichero, variable de entorno, BD vía
     ``ws.php listado_camaras_bench`` o, como última red, las presentes en los
     estados). Las cámaras configuradas que no aparecen en el estado se
     incluyen marcadas como desconocidas/sin datos.

Contadores acumulados → incrementos por intervalo
--------------------------------------------------
Los contadores del motor son acumulados desde su arranque. ``AcumuladorIntervalos``
guarda la base del corte anterior y devuelve solo el delta del intervalo. Si
cambia la generación, cambia el instante de arranque o algún acumulado baja
(reinicio del servicio), la base se reinicia y el intervalo se marca como
``reinicio`` **sin emitir incrementos negativos**.

Coste objetivo del monitor: < 1 % de una CPU (solo lectura de JSON pequeños y
``/proc``; nunca abre streams ni codifica imágenes). El propio informe expone
``coste_colecta_s`` y ``coste_cpu_pct_estimado``.

Uso directo (diagnóstico):
    python3 -m motor.core.capture_metrics --ruta .
    python3 -m motor.core.capture_metrics --ruta . --intervalo 10 --json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

VERSION = 1
DEFAULT_INTERVAL_S = 10.0
DEFAULT_PROC_REFRESH_S = 60.0
ENV_INTERVALO = "RF_CAPTURE_METRICS_INTERVAL_S"
ENV_PROC_REFRESH = "RF_CAPTURE_PROC_REFRESH_S"
ENV_CAMARAS = "RF_CAPTURE_CAMARAS"

#: Etiqueta legible por local (los ids son datos: si no está, se usa local-<id>).
NOMBRES_LOCALES = {
    "1": "oficina",
    "3": "viavalentia",
}

#: Alias de métricas clave → recorridos de contadores (se suman si hay varios).
METRICAS_CLAVE: dict[str, tuple[str, ...]] = {
    "eventos_abiertos": ("events.total",),
    "eventos_con_evidencia": ("events.kept_evidence",),
    "candidatos_generados": ("candidates.accepted",),
    "candidatos_reemplazados": ("candidates.replaced",),
    "candidatos_caducados": ("candidates.stale",),
    "candidatos_descartados": ("candidates.shed",),
    "inferencias": ("inference.processed",),
    "caras_detectadas": ("inference.faces",),
    "caras_conservadas": ("inference.identity.small_face_kept",),
    "caras_pequenas_bloqueadas": ("inference.identity.small_face_blocked",),
    # Caras que llegan a una decisión de identidad (cualquier veredicto).
    "fotografias_clasificables": (
        "inference.matches", "inference.provisional", "inference.reinforced",
        "inference.deferred", "inference.discarded"),
    "match": ("inference.matches",),
    "provisional": ("inference.provisional",),
    "reinforce": ("inference.reinforced",),
    "defer": ("inference.deferred",),
    "discard": ("inference.discarded",),
    "hq_queued": ("inference.hq_queued",),
    "hq_faces": ("inference.hq_faces",),
    "hq_manager_abiertas": ("hq.manager.stats.started",),
    "hq_manager_frames": ("hq.manager.stats.frames",),
    "hq_manager_crops": ("hq.manager.stats.crops",),
    "hq_manager_pausas": ("hq.manager.stats.paused",),
    "rescue_queued": ("inference.rescue.queued",),
    "rescue_done": ("inference.rescue.done",),
    "rescue_matched": ("inference.rescue.matched",),
    "rescue_rejected": ("inference.rescue.rejected",),
    "encodings_admitidos": ("inference.identity.encodings_admitted",),
    "encodings_rechazados": ("inference.identity.encodings_rejected",),
    "admitidas": ("inference.admitted",),
    "admitidas_omitidas": ("inference.admission_skipped",),
    "cruces": ("crossings.total",),
    "cruces_guardados": ("crossings.saved",),
    "clips_codificados": ("clips.encoded",),
    "consolidaciones": ("consolidation.ops",),
    "calidad_fiable_aceptadas": ("inference.calidad_fiable_accepts",),
    "apariencia_hits": ("inference.apariencia_hits",),
    "body_redetectadas": ("inference.body_redetected",),
    "late_resueltas": ("inference.identity.late_resolved",),
    "candidatos_confirmados": ("inference.identity.candidate_confirmed",),
    "candidatos_caducados_identidad": ("inference.identity.candidate_expired",),
    # V4/S02: trazabilidad de intentos (solo presentes si el motor es v2+).
    "inferencias_reales": ("inference.attempts.inferences_real",),
    "intentos_total": ("inference.attempts.total",),
    "intentos_detector_ok_faces": (
        "inference.attempts.counters.detector_ok_faces",),
    "intentos_detector_ok_empty": (
        "inference.attempts.counters.detector_ok_empty",),
    "intentos_stale": ("inference.attempts.counters.stale",),
    "intentos_out_of_order": ("inference.attempts.counters.out_of_order",),
    "intentos_missing_frame": (
        "inference.attempts.counters.missing_frame",),
    "intentos_decode_error": ("inference.attempts.counters.decode_error",),
    "intentos_detector_error": (
        "inference.attempts.counters.detector_error",),
    "intentos_sombra": ("inference.attempts.counters.shadow",),
    "intentos_rejected": ("inference.attempts.counters.rejected",),
    "intentos_post_failure": ("inference.attempts.post_failure",),
    "eventos_con_inferencia_real": ("broker.events_processed",),
    "eventos_sin_inferencia": ("broker.events_lost",),
    "eventos_pendientes_recuperacion": ("broker.events_pending_recovery",),
    "eventos_sin_resolver": ("broker.events_unresolved",),
    "primeros_no_procesados": ("broker.first_candidate_not_processed",),
    # V4.6 F03/F04/F09/F10: contadores nuevos de HQ/identidad/readback.
    "hq_assist_requests": ("inference.hq_assist.requests",),
    "hq_assist_confirmed": ("inference.hq_assist.confirmed",),
    "hq_assist_rejected": ("inference.hq_assist.rejected",),
    "hq_assist_direct_confirmed": ("inference.hq_assist.direct_confirmed",),
    "hq_assist_shadow_proposed": ("inference.hq_assist.shadow_proposed",),
    "hq_assist_shadow_rejected": ("inference.hq_assist.shadow_rejected",),
    "hq_assist_duplicates": ("inference.hq_assist.duplicates",),
    "hq_assist_temporal_rejected": (
        "inference.hq_assist.temporal_rejected",),
    "hq_assist_birth_deferred": ("inference.hq_assist.birth_deferred",),
    "hq_confirm_confirmed": ("inference.identity.hq_confirm_confirmed",),
    "hq_confirm_rejected": ("inference.identity.hq_confirm_rejected",),
    "hq_confirm_failed": ("inference.identity.hq_confirm_failed",),
    "hq_confirm_duplicates": ("inference.identity.hq_confirm_duplicates",),
    "hq_confirm_ambiguous": ("inference.identity.hq_confirm_ambiguous",),
    "hq_confirm_terminal_error": (
        "inference.identity.hq_confirm_terminal_error",),
    "evidence_readback_ok": ("inference.evidence_readback.ok",),
    "evidence_readback_fail": ("inference.evidence_readback.fail",),
    "esperas_hq_expired": (
        "inference.hq_assist.identity_wait_terminal.expired",),
    "esperas_hq_cancelled": (
        "inference.hq_assist.identity_wait_terminal.cancelled",),
    "esperas_hq_resolved": (
        "inference.hq_assist.identity_wait_terminal.resolved",),
    "contadores_temporales_ok": (
        "inference.hq_assist.temporal_states.demonstrated",),
    "contadores_temporales_unknown": (
        "inference.hq_assist.temporal_states.unknown",),
    "contadores_temporales_incompatible": (
        "inference.hq_assist.temporal_states.incompatible",),
    # V4.6 F10: pipeline clasico (p. ej. ojos) medido de la BD real.
    "clasico_fotos": ("classic.fotos",),
    "clasico_personas": ("classic.personas",),
    "clasico_estancias": ("classic.estancias",),
    "clasico_avistamientos": ("classic.avistamientos",),
    "fusiones_retenidas": ("classic.merges_retenidas",),
}

#: Prefijos de contadores que se resumen como motivos de rechazo.
_PREFIJOS_MOTIVOS = {
    "discard": "inference.identity.discard_reasons.",
    "defer": "inference.identity.defer_reasons.",
    "admission": "inference.identity.admission_reasons.",
    "admission_captura": "inference.admission_reasons.",
}

#: Claves de captura por cámara que son contadores acumulados.
_CONTADORES_CAMARA_CAPTURE = (
    "reconnects", "dropped", "frames_read", "decode_errors", "read_failures",
    "reconnect_count", "child_restart_count", "child_exit_count",
    "format_changes", "open_attempts", "open_failures", "successful_opens",
    "decoded_total", "delivered_total", "replaced_total", "stderr_suppressed",
    "child_restarts",
)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------


def _a_numero(valor):
    """Número finito o ``None`` (bool excluido)."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return valor
    return None


def _a_entero(valor) -> int | None:
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        return valor
    if isinstance(valor, float) and valor.is_integer():
        return int(valor)
    return None


def _iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _es_seguro(path: str) -> bool:
    return bool(path) and not str(path).endswith(".tmp")


# ---------------------------------------------------------------------------
# Lectura de estados del motor
# ---------------------------------------------------------------------------


def leer_status(path: str) -> dict:
    """Lee un ``stream_status*.json`` (``{}`` si falta o está corrupto)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _local_de_status(status: dict, fallback: str = "1") -> str:
    """Id de local a partir del contenido del estado (o del nombre)."""
    for clave in ("local_id", "local"):
        valor = status.get(clave) if isinstance(status, dict) else None
        if valor is not None and str(valor).strip():
            return str(valor).strip()
    for cam in (status.get("cameras") or []) if isinstance(status, dict) else []:
        if isinstance(cam, dict) and cam.get("local_id") is not None:
            return str(cam.get("local_id"))
    return str(fallback)


def _local_de_nombre(path: str) -> str:
    """Local implícito en el nombre del fichero de estado."""
    base = os.path.basename(path)
    if base == "stream_status.json":
        return "1"
    if base == "stream_status_viavalentia.json":
        return "3"
    if base.startswith("stream_status_") and base.endswith(".json"):
        resto = base[len("stream_status_"):-len(".json")]
        return resto or "1"
    return "1"


def descubrir_status(ruta: str) -> dict[str, str]:
    """Descubre los ``stream_status*.json`` presentes → ``{local_id: ruta}``."""
    logs = os.path.join(ruta, "motor", "logs")
    out: dict[str, str] = {}
    try:
        ficheros = sorted(glob.glob(os.path.join(logs, "stream_status*.json")))
    except OSError:
        ficheros = []
    for path in ficheros:
        if not _es_seguro(path) or not os.path.isfile(path):
            continue
        status = leer_status(path)
        local = _local_de_status(status, _local_de_nombre(path))
        out.setdefault(local, path)
    return out


def cargar_estados(ruta: str, *, locales: list[str] | None = None,
                   status_files: dict[str, str] | None = None) -> dict[str, dict]:
    """Carga el estado de cada local → ``{local_id: {"path", "status"}}``.

    ``status_files`` permite inyectar rutas por local (pruebas/CLI). Si se
    indica ``locales``, ese conjunto manda (un local sin fichero queda presente
    pero vacío, para marcarlo como sin datos).
    """
    rutas = descubrir_status(ruta)
    if status_files:
        for local, path in status_files.items():
            rutas[str(local)] = path
    if locales:
        rutas = {str(l): rutas.get(str(l)) for l in locales}
    salida: dict[str, dict] = {}
    for local in sorted(rutas, key=lambda x: (len(x), x)):
        path = rutas.get(local)
        status = leer_status(path) if path else {}
        salida[str(local)] = {"path": path or None, "status": status}
    return salida


# ---------------------------------------------------------------------------
# Cámaras configuradas
# ---------------------------------------------------------------------------


def _nueva_camara(local: str, cid: str, nombre: str = "") -> dict:
    return {"camera_id": str(cid), "local_id": str(local),
            "nombre": nombre or ""}


def normalizar_lista_camaras(data, local_defecto: str = "1") -> dict[str, dict]:
    """Normaliza varias formas de lista de cámaras → ``{local: {cid: cam}}``.

    Acepta ``["14", "15"]``, ``[{"camera_id": "14", "local_id": 1}]``,
    ``{"cameras": [...]}`` o ``{"1": [...], "3": [...]}``.
    """
    out: dict[str, dict] = {}

    def _add(local, cid, nombre=""):
        local = str(local if local not in (None, "") else local_defecto)
        cid = str(cid or "").strip()
        if not cid:
            return
        out.setdefault(local, {}).setdefault(
            cid, _nueva_camara(local, cid, str(nombre or "")))

    def _item(local, item):
        if isinstance(item, dict):
            cid = item.get("camera_id")
            if cid is None:
                cid = item.get("cam", item.get("id"))
            loc = item.get("local_id", item.get("local", local))
            _add(loc, cid, item.get("nombre") or item.get("name") or "")
        else:
            _add(local, item)

    datos = data
    if isinstance(datos, dict):
        for k in ("cameras", "camaras"):
            if k in datos and len(datos) == 1:
                datos = datos[k]
                break
    if isinstance(datos, dict):
        # {"14": {...}} sin local explícito o {"1": [...], "3": [...]}
        lista_por_local = all(
            isinstance(v, (list, tuple, dict)) and not
            (isinstance(v, dict) and ("camera_id" in v or "cam" in v))
            for v in datos.values()) if datos else False
        if lista_por_local:
            for local, val in datos.items():
                if isinstance(val, dict):
                    for cid, info in val.items():
                        if isinstance(info, dict):
                            _add(local, info.get("camera_id", cid),
                                 info.get("nombre") or "")
                        else:
                            _add(local, cid)
                elif isinstance(val, (list, tuple)):
                    for item in val:
                        _item(local, item)
        else:
            for item in datos.values():
                _item(local_defecto, item)
    elif isinstance(datos, (list, tuple)):
        for item in datos:
            _item(local_defecto, item)
    return out


def camaras_desde_env(texto: str | None = None,
                      local_defecto: str = "1") -> dict[str, dict]:
    """Lee ``RF_CAPTURE_CAMARAS``: ``"14,15"`` o ``"1:14,3:35"``."""
    raw = os.environ.get(ENV_CAMARAS) if texto is None else texto
    out: dict[str, dict] = {}
    for trozo in str(raw or "").replace(";", ",").split(","):
        trozo = trozo.strip()
        if not trozo:
            continue
        local = local_defecto
        if ":" in trozo:
            local, trozo = (p.strip() for p in trozo.split(":", 1))
        cid = trozo.strip()
        if cid:
            out.setdefault(local, {})[cid] = _nueva_camara(local, cid)
    return out


def camaras_desde_php(ruta: str, *, timeout: float = 15.0) -> dict[str, dict]:
    """Cámaras activas de la BD local vía ``ws.php listado_camaras_bench``.

    Solo se conservan ids/locales/nombres: la URL nunca sale de esta función.
    Si no hay PHP/BD responde ``{}`` sin lanzar.
    """
    ws = os.path.join(ruta, "ws.php")
    if not os.path.isfile(ws):
        return {}
    try:
        r = subprocess.run(["php", ws, "listado_camaras_bench"],
                           capture_output=True, text=True, timeout=timeout,
                           cwd=ruta)
        data = json.loads(r.stdout.strip() or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}
    out: dict[str, dict] = {}
    if not isinstance(data, list):
        return out
    for d in data:
        if not isinstance(d, dict):
            continue
        cid = d.get("cam") if d.get("cam") is not None else d.get("camera_id")
        if cid in (None, ""):
            continue
        local = str(d.get("local_id") or 1)
        out.setdefault(local, {})[str(cid)] = _nueva_camara(
            local, str(cid), str(d.get("nombre") or ""))
    return out


def _fusionar_camaras(dest: dict[str, dict],
                      src: dict[str, dict]) -> dict[str, dict]:
    for local, cams in (src or {}).items():
        local = str(local)
        for cid, cam in (cams or {}).items():
            dest.setdefault(local, {}).setdefault(str(cid), dict(cam))
    return dest


def camaras_desde_estados(estados: dict[str, dict]) -> dict[str, dict]:
    """Union de cámaras presentes en los estados → ``{local: {cid: cam}}``."""
    out: dict[str, dict] = {}
    for local, entrada in (estados or {}).items():
        status = (entrada or {}).get("status") or {}
        for cam in status.get("cameras") or []:
            if not isinstance(cam, dict):
                continue
            cid = cam.get("camera_id")
            if cid in (None, ""):
                continue
            loc = str(cam.get("local_id") or local)
            out.setdefault(loc, {})[str(cid)] = _nueva_camara(loc, str(cid))
    return out


def cargar_camaras_configuradas(ruta: str, *, locales: list[str] | None = None,
                                camaras_config=None, archivo: str | None = None,
                                permitir_php: bool = True,
                                estados: dict[str, dict] | None = None
                                ) -> dict[str, dict]:
    """Cámaras configuradas por local, de la fuente más fiable disponible.

    Orden: argumento explícito → archivo → ``RF_CAPTURE_CAMARAS`` → BD/PHP →
    cámaras presentes en los estados. Se fusionan (sin duplicados).
    """
    out: dict[str, dict] = {}
    if camaras_config is not None:
        _fusionar_camaras(out, normalizar_lista_camaras(camaras_config))
    if archivo:
        try:
            with open(archivo, encoding="utf-8") as fh:
                data = json.load(fh)
            _fusionar_camaras(out, normalizar_lista_camaras(data))
        except (OSError, json.JSONDecodeError):
            pass
    _fusionar_camaras(out, camaras_desde_env())
    if permitir_php:
        _fusionar_camaras(out, camaras_desde_php(ruta))
    if estados:
        _fusionar_camaras(out, camaras_desde_estados(estados))
    if locales is not None:
        permitidos = {str(x) for x in locales}
        out = {k: v for k, v in out.items() if k in permitidos}
    return out


# ---------------------------------------------------------------------------
# Normalización del estado a contadores/medidores
# ---------------------------------------------------------------------------


def _contar_enteros(data, prefijo: str, out: dict[str, int],
                    *excluir: str) -> None:
    """Aplana recursivamente los enteros de un dict en claves con puntos."""
    if not isinstance(data, dict):
        return
    for clave, valor in data.items():
        if clave in excluir:
            continue
        ruta = f"{prefijo}.{clave}" if prefijo else str(clave)
        if isinstance(valor, dict):
            _contar_enteros(valor, ruta, out)
        else:
            entero = _a_entero(valor)
            if entero is not None:
                out[ruta] = entero


def _contadores_camara(cam: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for clave in ("frames", "events", "crossings", "reconnects",
                  "capture_dropped"):
        entero = _a_entero(cam.get(clave))
        if entero is not None:
            out[clave] = entero
    buf = cam.get("buffer")
    if isinstance(buf, dict):
        for clave in ("evicted", "overflow_events"):
            entero = _a_entero(buf.get(clave))
            if entero is not None:
                out[f"buffer.{clave}"] = entero
    cap = cam.get("capture")
    if isinstance(cap, dict):
        for clave in _CONTADORES_CAMARA_CAPTURE:
            entero = _a_entero(cap.get(clave))
            if entero is not None:
                out[f"capture.{clave}"] = entero
        for prefijo in ("errors_by_category", "reconnect_reasons"):
            valores = cap.get(prefijo)
            if isinstance(valores, dict):
                for nombre, valor in valores.items():
                    entero = _a_entero(valor)
                    if entero is not None:
                        out[f"capture.{prefijo}.{nombre}"] = entero
    return out


def _medidores_camara(cam: dict) -> dict:
    cap = cam.get("capture") if isinstance(cam.get("capture"), dict) else {}
    perfil = cam.get("stream_profile") if isinstance(
        cam.get("stream_profile"), dict) else {}
    ancho, alto = cap.get("width"), cap.get("height")
    resolucion = f"{ancho}x{alto}" if ancho and alto else None
    error = str(cam.get("error") or "")
    estado_cap = str(cap.get("state") or "")
    if error:
        estado = "error"
    elif not cap and cam.get("frames") is None:
        estado = "sin_datos"
    elif cap and estado_cap and estado_cap not in ("streaming", "ok", "activo"):
        estado = estado_cap
    else:
        estado = "ok"
    return {
        "estado": estado,
        "fps_procesado_15s": cam.get("processed_fps_15s"),
        "fps_procesado_60s": cam.get("processed_fps_60s"),
        "fps_decodificado_15s": cap.get("decoded_fps_15s"),
        "fps_decodificado_60s": cap.get("decoded_fps_60s"),
        "fps_fuente": cap.get("source_fps"),
        "edad_frame_s": cam.get("frame_age_s"),
        "captura_lag_s": cam.get("capture_lag_s"),
        "ultimo_frame_ts": cam.get("last_frame_ts"),
        "reconexiones": cam.get("reconnects"),
        "capture_dropped": cam.get("capture_dropped"),
        "perfil": dict(perfil),
        "backend": cap.get("backend"),
        "codec": cap.get("codec"),
        "resolucion": resolucion,
        "error_lector": error,
        "ultimo_error": str(cam.get("last_error") or ""),
    }


def _camara_ausente(cid: str, *, nombre: str = "") -> dict:
    return {
        "camera_id": str(cid),
        "presente": False,
        "estado": "desconocida",
        "nombre": nombre or "",
        "contadores": {},
        "medidores": {},
    }


def normalizar_snapshot(status: dict, local_id: str) -> dict:
    """Normaliza el estado de un local a contadores/medidores estables.

    Tolerante a versiones antiguas del estado: si falta una sección, se omite.
    """
    local = str(local_id)
    if not isinstance(status, dict) or not status:
        return {
            "local_id": local,
            "presente": False,
            "modo": None,
            "instancia": None,
            "generacion": "",
            "iniciado_en": None,
            "actualizado_en": None,
            "transcurrido_s": None,
            "salud": {},
            "contadores": {},
            "medidores": {},
            "camaras": {},
        }

    contadores: dict[str, int] = {}

    def _raiz(clave, *excluir):
        valor = status.get(clave)
        if isinstance(valor, dict):
            _contar_enteros(valor, clave, contadores, *excluir)

    # events y candidates: todos sus enteros son contadores.
    _raiz("events")
    _raiz("candidates")

    # broker: solo contadores (no gauges de cola).
    broker = status.get("broker")
    if isinstance(broker, dict):
        for clave in ("accepted", "duplicates", "overflows", "completed",
                      "dropped_stale", "dropped_replaced", "dropped_worse",
                      "dropped_protected", "events_processed", "events_lost",
                      "events_pending_recovery", "events_unresolved",
                      "inferences_real", "attempts_unknown",
                      "attempts_post_failure", "duplicate_completions",
                      "first_candidate_not_processed"):
            entero = _a_entero(broker.get(clave))
            if entero is not None:
                contadores[f"broker.{clave}"] = entero
        if isinstance(broker.get("attempts"), dict):
            _contar_enteros(broker["attempts"], "broker.attempts", contadores)
        if isinstance(broker.get("event_terminal_outcomes"), dict):
            _contar_enteros(broker["event_terminal_outcomes"],
                            "broker.event_terminal_outcomes", contadores)

    # crossings: contadores agregados.
    cruces = status.get("crossings")
    if isinstance(cruces, dict):
        for clave in ("total", "saved", "errors", "dropped",
                      "rejected_outside_segment", "rejected_short_track",
                      "rejected_static", "rejected_dedup"):
            entero = _a_entero(cruces.get(clave))
            if entero is not None:
                contadores[f"crossings.{clave}"] = entero
        por_cam = cruces.get("by_camera")
        if isinstance(por_cam, dict):
            for cam, n in por_cam.items():
                entero = _a_entero(n)
                if entero is not None:
                    contadores[f"crossings.by_camera.{cam}"] = entero

    # clips: contadores (sin topes/ajustes de configuración).
    clips = status.get("clips")
    if isinstance(clips, dict):
        for clave in ("encoded", "failed", "dropped", "frames_written"):
            entero = _a_entero(clips.get(clave))
            if entero is not None:
                contadores[f"clips.{clave}"] = entero

    # consolidation: solo ops (pending/last_run_s son medidores).
    cons = status.get("consolidation")
    if isinstance(cons, dict):
        entero = _a_entero(cons.get("ops"))
        if entero is not None:
            contadores["consolidation.ops"] = entero

    # inference: contadores escalares + subsecciones contables.
    inf = status.get("inference")
    if isinstance(inf, dict):
        for clave in (
                "processed", "faces", "matches", "provisional", "reinforced",
                "deferred", "discarded", "errors", "low_calls", "high_calls",
                "escalated", "crop_escalations", "low_negatives", "detect_roi",
                "stale_skipped", "out_of_order", "publish_skipped_stale",
                "admitted", "admission_skipped", "torso_admitted",
                "symmetry_used", "objects_suppressed", "hq_faces",
                "hq_queued", "body_redetected", "calidad_fiable_accepts",
                "apariencia_hits"):
            entero = _a_entero(inf.get(clave))
            if entero is not None:
                contadores[f"inference.{clave}"] = entero
        # Subsecciones con contadores.
        if isinstance(inf.get("rescue"), dict):
            _contar_enteros(inf["rescue"], "inference.rescue", contadores)
        if isinstance(inf.get("hq_assist"), dict):
            _contar_enteros(inf["hq_assist"], "inference.hq_assist",
                            contadores)
        if isinstance(inf.get("evidence_readback"), dict):
            _contar_enteros(inf["evidence_readback"],
                            "inference.evidence_readback", contadores,
                            "last_fail")
        if isinstance(inf.get("identity"), dict):
            _contar_enteros(inf["identity"], "inference.identity", contadores)
        if isinstance(inf.get("admission_reasons"), dict):
            _contar_enteros(inf["admission_reasons"],
                            "inference.admission_reasons", contadores)
        if isinstance(inf.get("birth_cascade"), dict):
            _contar_enteros(inf["birth_cascade"], "inference.birth_cascade",
                            contadores, "mode")
        if isinstance(inf.get("evidence"), dict):
            _contar_enteros(inf["evidence"], "inference.evidence",
                            contadores, "file")
        if isinstance(inf.get("cascade"), dict):
            _contar_enteros(inf["cascade"], "inference.cascade", contadores)
        if isinstance(inf.get("publication"), dict):
            _contar_enteros(inf["publication"], "inference.publication",
                            contadores, "generation")
        if isinstance(inf.get("attempts"), dict):
            _contar_enteros(
                inf["attempts"], "inference.attempts", contadores,
                "timings_monotonic_s", "clock_domains", "privacy", "version")

    # classic: contadores del pipeline clasico (BD real consultada por ws.php).
    if isinstance(status.get("classic"), dict):
        _contar_enteros(status["classic"], "classic", contadores)

    # hq: actividad del gestor y candidatos.
    hq = status.get("hq")
    if isinstance(hq, dict):
        if isinstance(hq.get("manager"), dict):
            if isinstance(hq["manager"].get("stats"), dict):
                _contar_enteros(hq["manager"]["stats"], "hq.manager.stats",
                                contadores)
            for clave in ("open_ms_n",):
                entero = _a_entero(hq["manager"].get(clave))
                if entero is not None:
                    contadores[f"hq.manager.{clave}"] = entero
        if isinstance(hq.get("candidates"), dict):
            _contar_enteros(hq["candidates"], "hq.candidates", contadores)

    # Cámaras.
    camaras: dict[str, dict] = {}
    for cam in status.get("cameras") or []:
        if not isinstance(cam, dict):
            continue
        cid = cam.get("camera_id")
        if cid in (None, ""):
            continue
        cam_local = cam.get("local_id")
        if cam_local not in (None, "") and str(cam_local) != local:
            # Estado de un proceso multi-local: no mezclar cámaras de otro local.
            continue
        cid = str(cid)
        camaras[cid] = {
            "camera_id": cid,
            "presente": True,
            "estado": _medidores_camara(cam).get("estado", "ok"),
            "contadores": _contadores_camara(cam),
            "medidores": _medidores_camara(cam),
        }

    # Medidores globales (no acumulativos).
    salud = status.get("health") if isinstance(status.get("health"), dict) else {}
    medidores = {
        "transcurrido_s": _a_numero(status.get("elapsed_s")),
        "actualizado_ts": _a_numero(status.get("ts")),
        "iniciado_ts": _a_numero(status.get("started_at")),
        "salud_estado": salud.get("state"),
        "salud_captura": salud.get("capture_state"),
        "salud_pipeline": salud.get("pipeline_state"),
        "salud_motivos": list(salud.get("reasons") or []),
        "reinicio_recomendado": bool(salud.get("restart_recommended")),
        "cola_pendiente": _a_entero(
            (status.get("broker") or {}).get("pending")
            if isinstance(status.get("broker"), dict) else None),
        "cola_edad_marco_s": _a_numero(
            (status.get("broker") or {}).get("oldest_frame_age_s")
            if isinstance(status.get("broker"), dict) else None),
        "cola_edad_pendiente_s": _a_numero(
            (status.get("broker") or {}).get("oldest_pending_s")
            if isinstance(status.get("broker"), dict) else None),
        "spool_pendiente": _a_entero(
            (status.get("spool") or {}).get("pending")
            if isinstance(status.get("spool"), dict) else None),
        "spool_uso_pct": _a_numero(
            (status.get("spool") or {}).get("usage_pct")
            if isinstance(status.get("spool"), dict) else None),
        "workers_vivos": _a_entero(
            ((inf or {}).get("workers") or {}).get("alive")
            if isinstance(inf, dict) and isinstance(inf.get("workers"), dict)
            else None),
        "inferencia_pendiente": _a_entero(
            inf.get("pending") if isinstance(inf, dict) else None),
        "sesiones_activas": _a_entero(
            ((inf or {}).get("identity") or {}).get("sessions_active")
            if isinstance(inf, dict) and isinstance(inf.get("identity"), dict)
            else None),
        "candidatos_activos": _a_entero(
            ((inf or {}).get("identity") or {}).get("candidates_active")
            if isinstance(inf, dict) and isinstance(inf.get("identity"), dict)
            else None),
        "stop_reason": (status.get("lifecycle") or {}).get("stop_reason")
        if isinstance(status.get("lifecycle"), dict) else None,
        # V4.6 F10: campos exigidos por la monitorizacion ampliada.
        "pendientes": _a_entero(
            (status.get("broker") or {}).get("pending")
            if isinstance(status.get("broker"), dict) else None),
        "edad_max_cola_s": _a_numero(
            (status.get("broker") or {}).get("oldest_pending_s")
            if isinstance(status.get("broker"), dict)
            else (status.get("broker") or {}).get("oldest_frame_age_s")
            if isinstance(status.get("broker"), dict) else None),
        "diferidos": _a_entero(
            inf.get("deferred") if isinstance(inf, dict) else None),
        "caducados": _a_entero(
            (status.get("candidates") or {}).get("stale")
            if isinstance(status.get("candidates"), dict) else None),
        "duplicados": _a_entero(
            (status.get("candidates") or {}).get("duplicates")
            if isinstance(status.get("candidates"), dict) else None),
        "fallos_persistencia": _a_entero(
            ((inf or {}).get("publication") or {}).get("errors")
            if isinstance(inf, dict)
            and isinstance(inf.get("publication"), dict) else None),
        "evidencias_escritas": _a_entero(
            (((inf or {}).get("publication") or {}).get("evidence") or {}
             ).get("written")
            if isinstance(inf, dict) else None),
        "evidencias_fallidas": _a_entero(
            (((inf or {}).get("publication") or {}).get("evidence") or {}
             ).get("failed")
            if isinstance(inf, dict) else None),
        "mejor_foto_persistidas": _a_entero(
            ((inf or {}).get("best_photo") or {}).get("persisted")
            if isinstance(inf, dict)
            and isinstance(inf.get("best_photo"), dict) else None),
        "latencias": (dict((inf or {}).get("latency_s") or {})
                      if isinstance(inf, dict)
                      and isinstance(inf.get("latency_s"), dict) else {}),
        "readback_ok": _a_entero(
            ((inf or {}).get("evidence_readback") or {}).get("ok")
            if isinstance(inf, dict)
            and isinstance(inf.get("evidence_readback"), dict) else None),
        "readback_fail": _a_entero(
            ((inf or {}).get("evidence_readback") or {}).get("fail")
            if isinstance(inf, dict)
            and isinstance(inf.get("evidence_readback"), dict) else None),
        "gobernador": (dict((status.get("resources") or {}).get("governor")
                            or {})
                       if isinstance(status.get("resources"), dict) else {}),
        "memoria": (dict((status.get("resources") or {}).get("storage") or {})
                    if isinstance(status.get("resources"), dict) else {}),
        "spool": (dict(status.get("spool") or {})
                  if isinstance(status.get("spool"), dict) else {}),
    }

    consumo_etapas = {}
    if isinstance(inf, dict):
        if isinstance(inf.get("profile_ms"), dict):
            consumo_etapas["profile_ms"] = dict(inf["profile_ms"])
        for clave in ("latency_s", "queue_wait_s", "frame_age_s",
                      "end_to_end_s"):
            if isinstance(inf.get(clave), dict):
                consumo_etapas[clave] = dict(inf[clave])
        att = inf.get("attempts")
        if isinstance(att, dict) and isinstance(
                att.get("timings_monotonic_s"), dict):
            consumo_etapas["attempt_timings_s"] = dict(
                att["timings_monotonic_s"])
        if isinstance(att, dict) and isinstance(att.get("clock_domains"), dict):
            consumo_etapas["clock_domains"] = dict(att["clock_domains"])

    metrics_version = None
    if isinstance(inf, dict):
        metrics_version = _a_entero(inf.get("metrics_version"))
    return {
        "local_id": local,
        "presente": True,
        "metrics_version": metrics_version,
        "modo": status.get("mode"),
        "instancia": status.get("instance"),
        "generacion": str(status.get("generation") or ""),
        "iniciado_en": _a_numero(status.get("started_at")),
        "actualizado_en": _a_numero(status.get("ts")),
        "transcurrido_s": _a_numero(status.get("elapsed_s")),
        "salud": salud,
        "contadores": contadores,
        "medidores": medidores,
        "camaras": camaras,
        "consumo_etapas": consumo_etapas,
        # V4.6 F02/F10: flags efectivos del proceso (si el estado los expone).
        "effective_flags": (dict(status.get("effective_flags") or {})
                            if isinstance(status.get("effective_flags"), dict)
                            else {}),
        "sha": str(status.get("sha") or ""),
        "started_epoch": _a_numero(status.get("started_epoch")),
    }


def motivos_rechazo(contadores: dict[str, int]) -> dict[str, dict[str, int]]:
    """Extrae los contadores de motivos de rechazo/defer/admisión."""
    out = {nombre: {} for nombre in _PREFIJOS_MOTIVOS}
    for clave, valor in (contadores or {}).items():
        for nombre, prefijo in _PREFIJOS_MOTIVOS.items():
            if clave.startswith(prefijo):
                out[nombre][clave[len(prefijo):]] = int(valor)
    return out


def resumen_metricas(contadores: dict[str, int]) -> dict[str, int]:
    """Alias legibles de las métricas clave (0 si el contador no existe)."""
    out: dict[str, int] = {}
    for alias, rutas in METRICAS_CLAVE.items():
        total = 0
        for ruta in rutas:
            try:
                total += int((contadores or {}).get(ruta) or 0)
            except (TypeError, ValueError):
                pass
        out[alias] = total
    return out


# ---------------------------------------------------------------------------
# Consumo de proceso y presión del sistema (/proc)
# ---------------------------------------------------------------------------


def descubrir_pids_proceso(proc_root: str = "/proc",
                           patron: str = "stream_runner", *,
                           comms_permitidos: tuple[str, ...] | None = (
                               "python", "uv")) -> list[int]:
    """Pids de procesos que casan ``patron`` en ``proc_root``.

    Barrido completo de ``/proc``: se descarta primero por ``comm`` lo que no
    es intérprete Python (``comms_permitidos=None`` lo desactiva). El barrido
    es la parte cara (~0.1 s con miles de pids), por eso el recolector lo
    refresca cada ``proc_refresh_s`` y no en cada toma.
    """
    try:
        entradas = os.listdir(proc_root)
    except OSError:
        return []
    pids: list[int] = []
    for nombre in sorted(entradas):
        if not nombre.isdigit():
            continue
        pdir = os.path.join(proc_root, nombre)
        if comms_permitidos is not None:
            try:
                with open(os.path.join(pdir, "comm"), encoding="utf-8",
                          errors="ignore") as fh:
                    comm = fh.read().strip().lower()
            except OSError:
                continue
            if not any(c in comm for c in comms_permitidos):
                continue
        try:
            with open(os.path.join(pdir, "cmdline"), "rb") as fh:
                cmd = fh.read().decode("utf-8", "ignore").replace("\x00", " ")
        except OSError:
            continue
        if patron not in cmd:
            continue
        pids.append(int(nombre))
    return pids


def _leer_pid_proceso(proc_root: str, pid: int, patron: str,
                      page_kb: int) -> tuple[bool, int, int]:
    """Devuelve ``(casa_patron, ticks, rss_kb)`` para un pid concreto."""
    pdir = os.path.join(proc_root, str(pid))
    try:
        with open(os.path.join(pdir, "cmdline"), "rb") as fh:
            cmd = fh.read().decode("utf-8", "ignore").replace("\x00", " ")
    except OSError:
        return False, 0, 0
    if patron not in cmd:
        return False, 0, 0
    ticks = 0
    rss_kb = 0
    try:
        with open(os.path.join(pdir, "stat"), encoding="utf-8",
                  errors="ignore") as fh:
            stat = fh.read()
        tras = stat.rsplit(")", 1)[1].split()
        ticks = int(tras[11]) + int(tras[12])
    except (OSError, IndexError, ValueError):
        pass
    try:
        with open(os.path.join(pdir, "statm"), encoding="utf-8",
                  errors="ignore") as fh:
            partes = fh.read().split()
        rss_kb = int(partes[1]) * page_kb
    except (OSError, IndexError, ValueError):
        pass
    return True, ticks, rss_kb


def leer_consumo_proceso(proc_root: str = "/proc",
                         patron: str = "stream_runner", *,
                         pids: list[int] | None = None,
                         comms_permitidos: tuple[str, ...] | None = (
                             "python", "uv")) -> dict:
    """Suma CPU (ticks) y RSS (kB) de los procesos que casan ``patron``.

    Solo lee ``/proc``. Si se pasa ``pids`` (caché del recolector) se evita el
    barrido completo y solo se verifica/lee cada pid; si no, se descubre.
    Nunca devuelve cmdline (podría llevar rutas o parámetros): únicamente
    pids, ticks y memoria.
    """
    try:
        clk = int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        clk = 100
    try:
        page_kb = int(os.sysconf("SC_PAGE_SIZE")) // 1024
    except (AttributeError, ValueError, OSError):
        page_kb = 4
    candidatos = list(pids) if pids is not None else descubrir_pids_proceso(
        proc_root, patron, comms_permitidos=comms_permitidos)
    encontrados: list[int] = []
    ticks = 0
    rss_kb = 0
    for pid in candidatos:
        casa, t, r = _leer_pid_proceso(proc_root, int(pid), patron, page_kb)
        if not casa:
            continue
        encontrados.append(int(pid))
        ticks += t
        rss_kb += r
    return {"procesos": len(encontrados), "cpu_ticks": ticks, "rss_kb": rss_kb,
            "pids": sorted(encontrados), "clk_tck": clk}


def leer_psi(proc_root: str = "/proc") -> dict:
    """Lee ``/proc/pressure/{cpu,io,memory}`` (algunas/full si existen)."""
    out: dict[str, dict] = {}
    for tipo in ("cpu", "io", "memory"):
        path = os.path.join(proc_root, "pressure", tipo)
        try:
            with open(path, encoding="utf-8") as fh:
                lineas = fh.read().splitlines()
        except OSError:
            continue
        datos: dict[str, dict] = {}
        for linea in lineas:
            partes = linea.split()
            if not partes:
                continue
            alcance = partes[0]
            rec: dict[str, float | int] = {}
            for token in partes[1:]:
                if "=" not in token:
                    continue
                clave, valor = token.split("=", 1)
                try:
                    rec[clave] = float(valor) if "." in valor else int(valor)
                except ValueError:
                    continue
            if rec:
                datos[alcance] = rec
        if datos:
            out[tipo] = datos
    return out


# ---------------------------------------------------------------------------
# Acumulados → incrementos por intervalo + detección de reinicios
# ---------------------------------------------------------------------------


def _delta_contadores(previos: dict[str, int], nuevos: dict[str, int], *,
                      reinicio: bool = False) -> dict[str, int]:
    """Delta no negativo por clave. En reinicio todo el intervalo es 0."""
    if reinicio:
        return {clave: 0 for clave in nuevos}
    salida: dict[str, int] = {}
    for clave, valor in nuevos.items():
        previo = previos.get(clave)
        if previo is None:
            salida[clave] = max(0, int(valor))
        else:
            salida[clave] = max(0, int(valor) - int(previo))
    return salida


def _es_reinicio(previo: dict | None, snap: dict) -> bool:
    """¿Cambió generación/arranque o bajó algún acumulado?"""
    if not previo:
        return False
    gen_prev = previo.get("generacion") or ""
    gen_now = snap.get("generacion") or ""
    if gen_prev and gen_now and gen_prev != gen_now:
        return True
    ini_prev = previo.get("iniciado_en")
    ini_now = snap.get("iniciado_en")
    if ini_prev is not None and ini_now is not None and abs(
            float(ini_now) - float(ini_prev)) > 1e-6:
        return True
    for clave, valor in (previo.get("contadores") or {}).items():
        actual = (snap.get("contadores") or {}).get(clave)
        if actual is not None and int(actual) < int(valor):
            return True
    return False


class AcumuladorIntervalos:
    """Convierte contadores acumulados en incrementos por intervalo.

    - Primera lectura: establece la base, incrementos a 0.
    - Reinicio (generación/arranque distinto o acumulado que baja): reinicia
      la base y emite incrementos 0, con ``reinicio=True``.
    - Nunca emite valores negativos (``max(0, actual - previo)``).
    """

    def __init__(self) -> None:
        self._base: dict[str, dict] = {}

    def paso(self, snaps: dict[str, dict]) -> dict[str, dict]:
        salida: dict[str, dict] = {}
        for local, snap in (snaps or {}).items():
            local = str(local)
            presente = bool(snap.get("presente"))
            if not presente:
                self._base.pop(local, None)
                camaras = {
                    cid: {"presente": cam.get("presente", False),
                          "estado": cam.get("estado", "desconocida"),
                          "reinicio": False, "incrementos": {},
                          "contadores": {}, "medidores": {}}
                    for cid, cam in (snap.get("camaras") or {}).items()
                }
                salida[local] = {
                    "local_id": local,
                    "presente": False,
                    "reinicio": False,
                    "camaras": camaras,
                    "incrementos": {},
                    "medidores": dict(snap.get("medidores") or {}),
                    "motivos_rechazo_incrementos": {},
                }
                continue

            previo = self._base.get(local)
            reinicio = _es_reinicio(previo, snap)
            if previo is None:
                incrementos = {k: 0 for k in (snap.get("contadores") or {})}
            else:
                incrementos = _delta_contadores(
                    previo.get("contadores") or {},
                    snap.get("contadores") or {},
                    reinicio=reinicio)

            camaras_out: dict[str, dict] = {}
            prev_cams = (previo or {}).get("camaras") or {}
            for cid, cam in (snap.get("camaras") or {}).items():
                if not cam.get("presente", True):
                    camaras_out[cid] = {
                        "presente": False,
                        "estado": cam.get("estado", "desconocida"),
                        "reinicio": False,
                        "incrementos": {},
                        "contadores": {},
                        "medidores": {},
                    }
                    continue
                actuales = cam.get("contadores") or {}
                base_cam = prev_cams.get(cid)
                if reinicio or base_cam is None:
                    inc_cam = {k: 0 for k in actuales}
                    reinicio_cam = bool(reinicio)
                else:
                    reinicio_cam = any(
                        actuales.get(k, base_cam.get("contadores", {}).get(k, 0))
                        < base_cam["contadores"].get(k, 0)
                        for k in base_cam.get("contadores") or {})
                    inc_cam = _delta_contadores(
                        base_cam.get("contadores") or {}, actuales,
                        reinicio=reinicio_cam)
                camaras_out[cid] = {
                    "presente": True,
                    "estado": cam.get("estado", "ok"),
                    "reinicio": reinicio_cam,
                    "incrementos": inc_cam,
                    "contadores": dict(actuales),
                    "medidores": dict(cam.get("medidores") or {}),
                }

            self._base[local] = {
                "generacion": snap.get("generacion") or "",
                "iniciado_en": snap.get("iniciado_en"),
                "contadores": dict(snap.get("contadores") or {}),
                "camaras": {
                    cid: {"contadores": dict((c or {}).get("contadores") or {})}
                    for cid, c in (snap.get("camaras") or {}).items()
                    if c.get("presente", True)
                },
            }
            salida[local] = {
                "local_id": local,
                "presente": True,
                "reinicio": reinicio,
                "incrementos": incrementos,
                "camaras": camaras_out,
                "medidores": dict(snap.get("medidores") or {}),
                "motivos_rechazo_incrementos": motivos_rechazo(incrementos),
            }
        return salida

    def reiniciar(self, local: str | None = None) -> None:
        if local is None:
            self._base.clear()
        else:
            self._base.pop(str(local), None)


# ---------------------------------------------------------------------------
# Recolector y construcción del informe
# ---------------------------------------------------------------------------


def _medias_consolidadas(por_local: dict[str, dict]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for local, datos in por_local.items():
        out[local] = dict(datos or {})
    return out


_SERVICIOS_CLASICOS = ("rf-capturador", "rf-detector", "rf-clasificador",
                       "rf-clasificador-serve", "rf-photo", "rf-pipeline",
                       "rf-vinculador", "rf-escucha")


def metricas_clasico_php(ruta: str, local: str, *,
                         timeout: float = 10.0) -> dict:
    """V4.6 F10/A02: metricas REALES del pipeline clasico via ws.php (solo lectura)."""
    ws = os.path.join(ruta, "ws.php")
    if not os.path.isfile(ws):
        return {}
    try:
        r = subprocess.run(["php", ws, "metricas_clasico", str(local)],
                           capture_output=True, text=True, timeout=timeout,
                           cwd=ruta)
        data = json.loads(r.stdout.strip() or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}


def _systemctl_activos(servicios) -> list[str]:
    """Servicios classicos ACTIVE segun systemd (vaciolo si no hay systemctl)."""
    try:
        r = subprocess.run(["systemctl", "is-active", *servicios],
                           capture_output=True, text=True, timeout=5)
        lines = (r.stdout or "").strip().splitlines()
        return [s for s, st in zip(servicios, lines) if st.strip() == "active"]
    except (OSError, subprocess.SubprocessError):
        return []


def _parse_systemd_timestamp(raw: str) -> float | None:
    """Convierte ActiveEnterTimestamp (numero o texto systemd) a epoch UTC.

    V4.7 B03: ``systemctl show --timestamp=unix`` NO es soportado en systemd
    249 ("Invalid value: unix"), lo que hacia caer a ``time.time()`` y generaba
    una generacion distinta cada minuto. Aqui se parsea ``ActiveEnterTimestamp``
    (p. ej. ``Mon 2026-12-21 20:31:12 CET``) con ``date -d`` (sin flags no
    soportados). Nunca lanza.
    """
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        v = float(txt)
        return v if v > 0 else None
    except (TypeError, ValueError):
        pass
    try:
        r = subprocess.run(["date", "-d", txt, "+%s"],
                           capture_output=True, text=True, timeout=5)
        out = (r.stdout or "").strip()
        if out:
            v = float(out)
            return v if v > 0 else None
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        pass
    return None


def _start_epoch_min(servicios) -> float | None:
    vals: list[float] = []
    try:
        for s in servicios or ():
            r = subprocess.run(
                ["systemctl", "show", "-p", "ActiveEnterTimestamp",
                 "--value", str(s)],
                capture_output=True, text=True, timeout=5)
            v = _parse_systemd_timestamp(getattr(r, "stdout", ""))
            if v is not None:
                vals.append(v)
    except (OSError, subprocess.SubprocessError):
        return min(vals) if vals else None
    return min(vals) if vals else None


def _git_sha(ruta: str) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(ruta), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL, timeout=5)
        return out.decode("ascii", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def descubrir_estado_clasico(ruta: str, local: str, *,
                             permitir_php: bool = True) -> dict:
    """Construye un snapshot tipo stream-status para el pipeline CLASICO.

    V4.6 F10/A02: ojos (pipeline clasico) no escribe ``stream_status*.json``;
    antes la monitorizacion daba ``presente=false`` y ceros. Aqui se comprueba
    la presencia real (servicios systemd activos), la generacion (SHA + arranque
    de servicios) y las metricas reales de BD via ``ws.php`` (solo lectura).
    """
    if not permitir_php:
        return {}
    ws = os.path.join(ruta, "ws.php")
    if not os.path.isfile(ws):
        return {}
    activos = _systemctl_activos(_SERVICIOS_CLASICOS)
    if not activos:
        return {}
    sha = _git_sha(ruta)
    start = _start_epoch_min(activos) or time.time()
    now = time.time()
    datos = metricas_clasico_php(ruta, local)
    # Camaras activas reales (dinamicas, de la BD).
    cams = []
    try:
        r = subprocess.run(
            ["php", ws, "listado_camaras_bench", str(local)],
            capture_output=True, text=True, timeout=10, cwd=ruta)
        arr = json.loads(r.stdout.strip() or "[]")
        if isinstance(arr, list):
            for d in arr:
                if isinstance(d, dict) and d.get("cam") not in (None, ""):
                    cams.append({"camera_id": str(d.get("cam")),
                                 "local_id": str(local),
                                 "frames": int(datos.get("fotos") or 0)})
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass
    capturando = any(s in activos for s in (
        "rf-capturador", "rf-detector", "rf-clasificador",
        "rf-clasificador-serve"))
    if not capturando:
        cams = []
    fotos = int(datos.get("fotos") or 0)
    estancias = int(datos.get("estancias") or 0)
    personas = int(datos.get("personas") or 0)
    avist = int(datos.get("avistamientos") or 0)
    return {
        "mode": "classic",
        "generation": f"clasico:{sha[:12]}:{int(start)}",
        "instance": socket.gethostname(),
        "sha": sha,
        "started_at": start,
        "started_epoch": start,
        "elapsed_s": round(max(0.0, now - start), 1),
        "ts": now,
        "cameras": cams,
        "events": {"total": estancias, "kept_evidence": fotos},
        "candidates": {"accepted": fotos},
        "classic": {
            "fotos": fotos,
            "personas": personas,
            "estancias": estancias,
            "avistamientos": avist,
            "servicios_activos": len(activos),
            "ultima_foto_epoch": _a_numero(datos.get("ultima_foto_epoch")),
        },
        "health": {"state": "ok" if activos else "unavailable",
                   "reasons": []},
        "effective_flags": {},
    }


class RecolectorCaptura:
    """Recoge métricas de captura de todos los locales y calcula intervalos."""

    def __init__(self, ruta: str = ".", *, interval_s: float = DEFAULT_INTERVAL_S,
                 proc_refresh_s: float | None = None,
                 locales: list[str] | None = None,
                 status_files: dict[str, str] | None = None,
                 camaras_config=None, archivo_camaras: str | None = None,
                 permitir_php: bool = True, proc_root: str = "/proc",
                 patron_proceso: str = "stream_runner",
                 reloj=None) -> None:
        self.ruta = ruta
        try:
            intervalo = float(interval_s)
        except (TypeError, ValueError):
            intervalo = DEFAULT_INTERVAL_S
        self.interval_s = intervalo if intervalo > 0 else DEFAULT_INTERVAL_S
        if proc_refresh_s is None:
            try:
                proc_refresh_s = float(os.environ.get(
                    ENV_PROC_REFRESH, DEFAULT_PROC_REFRESH_S))
            except (TypeError, ValueError):
                proc_refresh_s = DEFAULT_PROC_REFRESH_S
        self.proc_refresh_s = max(0.0, float(proc_refresh_s))
        self.locales = [str(x) for x in locales] if locales else None
        self.status_files = status_files
        self.camaras_config = camaras_config
        self.archivo_camaras = archivo_camaras
        self.permitir_php = permitir_php
        self.proc_root = proc_root
        self.patron_proceso = patron_proceso
        self.reloj = reloj or time.time
        self.acumulador = AcumuladorIntervalos()
        self._consumo_previo: dict | None = None
        self._ts_previo: float | None = None
        self._pids_proceso: list[int] | None = None
        self._pids_refrescados_ts: float | None = None
        self.recolectas = 0

    # -- una toma -------------------------------------------------------
    def recolectar(self, *, ahora: float | None = None) -> dict:
        t0 = time.perf_counter()
        ahora = float(ahora if ahora is not None else self.reloj())
        estados = cargar_estados(self.ruta, locales=self.locales,
                                 status_files=self.status_files)
        configuradas = cargar_camaras_configuradas(
            self.ruta, locales=self.locales,
            camaras_config=self.camaras_config,
            archivo=self.archivo_camaras,
            permitir_php=self.permitir_php, estados=estados)

        # V4.6 F10/A02: locales sin stream-status (pipeline clasico) se miden
        # con su estado real (servicios + BD via ws.php), no con ceros.
        for local in list(configuradas):
            ent = estados.get(local) or {}
            st_actual = ent.get("status") or {}
            if not st_actual.get("cameras") and not st_actual.get("generation"):
                cl = descubrir_estado_clasico(
                    self.ruta, str(local),
                    permitir_php=self.permitir_php)
                if cl:
                    estados[str(local)] = {"path": None, "status": cl}

        snaps: dict[str, dict] = {}
        locales_tot = set(estados) | set(configuradas)
        if self.locales:
            locales_tot |= set(self.locales)
        for local in sorted(locales_tot, key=lambda x: (len(x), x)):
            status = (estados.get(local) or {}).get("status") or {}
            snap = normalizar_snapshot(status, local)
            # Añadir cámaras configuradas ausentes del estado.
            for cid, cam_cfg in (configuradas.get(local) or {}).items():
                if cid not in (snap.get("camaras") or {}):
                    snap.setdefault("camaras", {})[cid] = _camara_ausente(
                        cid, nombre=cam_cfg.get("nombre") or "")
            snaps[local] = snap

        deltas = self.acumulador.paso(snaps)

        # El barrido de /proc es caro con miles de pids: se refresca la lista
        # de pids cada `proc_refresh_s` y entre medias solo se leen esos pids.
        necesita_scan = (
            self._pids_proceso is None
            or self._pids_refrescados_ts is None
            or self.proc_refresh_s <= 0
            or (ahora - self._pids_refrescados_ts) >= self.proc_refresh_s
            or ahora < self._pids_refrescados_ts)
        scan_s = 0.0
        if necesita_scan:
            tscan = time.perf_counter()
            self._pids_proceso = descubrir_pids_proceso(
                self.proc_root, self.patron_proceso)
            scan_s = time.perf_counter() - tscan
            self._pids_refrescados_ts = ahora
        proceso = leer_consumo_proceso(
            self.proc_root, self.patron_proceso, pids=self._pids_proceso)
        psi = leer_psi(self.proc_root)
        dt = (ahora - self._ts_previo) if self._ts_previo is not None else None
        cpu_pct = None
        if self._consumo_previo is not None and dt and dt > 0:
            dticks = max(0, proceso["cpu_ticks"] -
                         self._consumo_previo.get("cpu_ticks", 0))
            clk = proceso.get("clk_tck") or 100
            cpu_pct = round((dticks / clk) / dt * 100.0, 3)
        self._consumo_previo = dict(proceso)
        self._ts_previo = ahora
        self.recolectas += 1

        coste_s = time.perf_counter() - t0
        if scan_s > 0 and self.proc_refresh_s > 0:
            factor = min(1.0, self.interval_s / self.proc_refresh_s)
            coste_amort_s = coste_s - scan_s + scan_s * factor
        else:
            coste_amort_s = coste_s
        informe = construir_informe(
            ruta=self.ruta, snaps=snaps, deltas=deltas,
            configuradas=configuradas, proceso=proceso, psi=psi,
            cpu_pct=cpu_pct, ahora=ahora, interval_s=self.interval_s,
            coste_s=coste_s, coste_amort_s=coste_amort_s, scan_s=scan_s,
            proc_refresh_s=self.proc_refresh_s)
        return informe


def _nombre_local(local: str) -> str:
    return NOMBRES_LOCALES.get(str(local), f"local-{local}")


def construir_informe(*, ruta: str, snaps: dict[str, dict],
                      deltas: dict[str, dict], configuradas: dict[str, dict],
                      proceso: dict, psi: dict, cpu_pct: float | None,
                      ahora: float, interval_s: float,
                      coste_s: float, coste_amort_s: float | None = None,
                      scan_s: float = 0.0,
                      proc_refresh_s: float = 0.0) -> dict:
    """Construye el informe final separado por establecimiento y cámara."""
    establecimientos: dict[str, dict] = {}
    resumen_est: dict[str, dict] = {}
    metricas_por_local: dict[str, dict] = {}
    incrementos_por_local: dict[str, dict] = {}
    total_cfg = 0
    total_pres = 0

    for local in sorted(snaps, key=lambda x: (len(x), x)):
        snap = snaps[local]
        delta = deltas.get(local) or {}
        inc = delta.get("incrementos") or {}
        cfg = configuradas.get(local) or {}

        camaras_rep: dict[str, dict] = {}
        for cid in sorted(snap.get("camaras") or {},
                          key=lambda c: (len(c), c)):
            cam = snap["camaras"][cid]
            dcam = (delta.get("camaras") or {}).get(cid) or {}
            camaras_rep[cid] = {
                "camera_id": cid,
                "presente": bool(cam.get("presente", False)),
                "estado": cam.get("estado", "desconocida"),
                "nombre": (cfg.get(cid) or {}).get("nombre") or "",
                "reinicio": bool(dcam.get("reinicio")),
                "contadores": dict(cam.get("contadores") or {}),
                "incrementos": dict(dcam.get("incrementos") or {}),
                "medidores": dict(cam.get("medidores") or {}),
            }
        contadores = dict(snap.get("contadores") or {})
        metricas = resumen_metricas(contadores)
        inc_metricas = resumen_metricas(inc)
        presentes = sum(1 for c in camaras_rep.values() if c["presente"])
        ausentes = sum(1 for c in camaras_rep.values() if not c["presente"])
        total_cfg += len(camaras_rep)
        total_pres += presentes

        establecimientos[local] = {
            "local_id": local,
            "nombre": _nombre_local(local),
            "presente": bool(snap.get("presente")),
            "modo": snap.get("modo"),
            "instancia": snap.get("instancia"),
            "generacion": snap.get("generacion") or "",
            "iniciado_en": snap.get("iniciado_en"),
            "iniciado_iso": _iso(snap.get("iniciado_en")),
            "actualizado_en": snap.get("actualizado_en"),
            "transcurrido_s": snap.get("transcurrido_s"),
            "salud": dict(snap.get("salud") or {}),
            "reinicio": bool(delta.get("reinicio")),
            "contadores": contadores,
            "incrementos": inc,
            "metricas": metricas,
            "metricas_incremento": inc_metricas,
            "motivos_rechazo": motivos_rechazo(contadores),
            "motivos_rechazo_incrementos": motivos_rechazo(inc),
            "consumo_etapas": dict(snap.get("consumo_etapas") or {}),
            "medidores": dict(snap.get("medidores") or {}),
            "camaras": camaras_rep,
            # V4.6 F02/F10: flags efectivos y version procedentes del estado.
            "flags_efectivos": dict(snap.get("effective_flags") or {}),
            "sha_proceso": str(snap.get("sha") or ""),
            "started_epoch": snap.get("started_epoch"),
        }
        resumen_est[local] = {
            "nombre": _nombre_local(local),
            "presente": bool(snap.get("presente")),
            "camaras_configuradas": len(camaras_rep),
            "camaras_presentes": presentes,
            "camaras_ausentes": ausentes,
            "metricas": metricas,
            "metricas_incremento": inc_metricas,
        }
        metricas_por_local[local] = metricas
        incrementos_por_local[local] = inc_metricas

    # Agregado global (suma de locales).
    claves = set()
    for m in metricas_por_local.values():
        claves |= set(m)
    metricas_global = {k: sum(int(m.get(k) or 0)
                               for m in metricas_por_local.values())
                       for k in sorted(claves)}
    incrementos_global = {k: sum(int(m.get(k) or 0)
                                 for m in incrementos_por_local.values())
                          for k in sorted(claves)}

    coste_instant = (round(coste_s / interval_s * 100.0, 4)
                     if interval_s and interval_s > 0 else None)
    coste_base = coste_s if coste_amort_s is None else coste_amort_s
    coste_cpu_pct = (round(coste_base / interval_s * 100.0, 4)
                     if interval_s and interval_s > 0 else None)
    return {
        "version": VERSION,
        "generado_en": _iso(ahora),
        "ts": ahora,
        "ruta": os.path.abspath(ruta),
        "intervalo_s": interval_s,
        "proc_refresh_s": proc_refresh_s,
        "coste_scan_s": round(scan_s, 5),
        "coste_colecta_s": round(coste_s, 5),
        "coste_amortizado_s": round(coste_base, 5),
        "coste_cpu_pct_instantaneo": coste_instant,
        # Coste medio amortizado por intervalo (objetivo < 1 % de una CPU).
        "coste_cpu_pct_estimado": coste_cpu_pct,
        "establecimientos": establecimientos,
        "resumen": {
            "camaras_configuradas": total_cfg,
            "camaras_presentes": total_pres,
            "camaras_ausentes": total_cfg - total_pres,
            "metricas": metricas_global,
            "metricas_incremento": incrementos_global,
            "establecimientos": resumen_est,
        },
        "proceso": {
            "rf_stream": {
                "procesos": proceso.get("procesos", 0),
                "cpu_ticks": proceso.get("cpu_ticks", 0),
                "rss_kb": proceso.get("rss_kb", 0),
                "cpu_pct_intervalo": cpu_pct,
                "pids": list(proceso.get("pids") or []),
            },
            "psi": psi,
        },
    }


# ---------------------------------------------------------------------------
# Presentación legible
# ---------------------------------------------------------------------------


def _tabla(cabeceras: list[str], filas: list[list]) -> str:
    celdas = [[str(c) for c in cabeceras]]
    celdas += [["—" if v is None or v == "" else str(v) for v in fila]
               for fila in filas]
    anchos = [max(len(fila[i]) for fila in celdas)
              for i in range(len(cabeceras))]
    lineas = []
    for i, fila in enumerate(celdas):
        lineas.append("  ".join(c.ljust(anchos[j]) for j, c in enumerate(fila)))
        if i == 0:
            lineas.append("  ".join("-" * a for a in anchos))
    return "\n".join(lineas)


def formatear_resumen(informe: dict) -> str:
    """Resumen legible: cabecera, por establecimiento y tabla por cámara."""
    lineas: list[str] = []
    lineas.append(f"== Métricas de captura V3 — {informe.get('generado_en')} ==")
    lineas.append(
        f"intervalo={informe.get('intervalo_s')} s · "
        f"coste_colecta={informe.get('coste_colecta_s')} s · "
        f"coste_cpu_est={informe.get('coste_cpu_pct_estimado')} %")
    proc = informe.get("proceso") or {}
    rf = proc.get("rf_stream") or {}
    lineas.append(
        f"procesos rf-stream: {rf.get('procesos')} · "
        f"rss={round((rf.get('rss_kb') or 0) / 1024, 1)} MB · "
        f"cpu_intervalo={rf.get('cpu_pct_intervalo')} %")
    psi = proc.get("psi") or {}
    if psi.get("cpu"):
        some = psi["cpu"].get("some") or {}
        lineas.append(f"PSI cpu avg10={some.get('avg10')} %")
    res = informe.get("resumen") or {}
    lineas.append(
        f"cámaras configuradas={res.get('camaras_configuradas')} · "
        f"presentes={res.get('camaras_presentes')} · "
        f"ausentes={res.get('camaras_ausentes')}")
    gm = res.get("metricas") or {}
    if gm:
        lineas.append(
            "global: eventos={eventos_abiertos} candidatos={candidatos_generados} "
            "inferencias={inferencias} inferencias_reales={inferencias_reales} "
            "caras={caras_detectadas} "
            "conservadas={caras_conservadas} "
            "clasificables={fotografias_clasificables} "
            "eventos_real={eventos_con_inferencia_real}/{eventos_sin_inferencia} "
            "hq={hq_queued}/{hq_faces} rescue={rescue_queued}".format(**gm))

    for local in sorted(informe.get("establecimientos") or {},
                        key=lambda x: (len(x), x)):
        est = informe["establecimientos"][local]
        lineas.append("")
        lineas.append(
            f"--- Establecimiento {local} ({est.get('nombre')}) ---")
        lineas.append(
            f"presente={est.get('presente')} modo={est.get('modo')} "
            f"gen={est.get('generacion')} transcurrido={est.get('transcurrido_s')} s"
            f" salud={(est.get('salud') or {}).get('state')}")
        m = est.get("metricas") or {}
        d = est.get("metricas_incremento") or {}
        if m:
            lineas.append(
                "métricas (acum / +intervalo): " + " · ".join(
                    f"{k}={m.get(k)}/{d.get(k, 0)}" for k in (
                        "eventos_abiertos", "candidatos_generados",
                        "candidatos_reemplazados", "candidatos_caducados",
                        "inferencias", "inferencias_reales",
                        "intentos_detector_error", "intentos_post_failure",
                        "eventos_con_inferencia_real", "eventos_sin_inferencia",
                        "caras_detectadas",
                        "caras_conservadas", "fotografias_clasificables",
                        "hq_queued", "rescue_queued")))
        motivos = est.get("motivos_rechazo") or {}
        for nombre in ("discard", "defer", "admission", "admission_captura"):
            if motivos.get(nombre):
                lineas.append(f"  rechazo/{nombre}: {motivos[nombre]}")
        filas = []
        for cid in sorted(est.get("camaras") or {},
                          key=lambda c: (len(c), c)):
            c = est["camaras"][cid]
            md = c.get("medidores") or {}
            cc = c.get("contadores") or {}
            filas.append([
                cid, c.get("estado"), c.get("presente"),
                md.get("fps_procesado_60s"), md.get("fps_decodificado_60s"),
                md.get("edad_frame_s"), cc.get("reconnects"),
                cc.get("frames"), cc.get("events"), cc.get("crossings"),
                c.get("reinicio"),
            ])
        if filas:
            lineas.append(_tabla(
                ["Cam", "estado", "pres", "fps60", "dec60", "edad_s",
                 "recon", "frames", "eventos", "cruces", "reinicio"], filas))
    return "\n".join(lineas)


def escribir_json(path: str, data: dict) -> str:
    """Escritura atómica de JSON (crea el directorio si falta)."""
    tmp = path + ".tmp"
    directorio = os.path.dirname(os.path.abspath(path))
    os.makedirs(directorio, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto")
    ap.add_argument("--intervalo", type=float,
                    default=float(os.environ.get(ENV_INTERVALO, DEFAULT_INTERVAL_S)),
                    help="intervalo de captura en segundos (default 10)")
    ap.add_argument("--locales", default=None,
                    help="locales separados por coma (default: todos)")
    ap.add_argument("--status-file", action="append", default=[],
                    help="LOCAL=RUTA del estado (repetible)")
    ap.add_argument("--camaras-config", default=None,
                    help="JSON con cámaras configuradas")
    ap.add_argument("--no-php", action="store_true",
                    help="no consultar cámaras configuradas vía ws.php")
    ap.add_argument("--salida", default=None, help="escribe el informe JSON aquí")
    ap.add_argument("--json", action="store_true", help="salida JSON por stdout")
    args = ap.parse_args(argv)

    locales = [x.strip() for x in args.locales.split(",") if x.strip()] \
        if args.locales else None
    status_files = {}
    for item in args.status_file:
        if "=" in item:
            local, path = item.split("=", 1)
            status_files[local.strip()] = path.strip()
    rec = RecolectorCaptura(
        args.ruta, interval_s=args.intervalo, locales=locales,
        status_files=status_files or None,
        archivo_camaras=args.camaras_config,
        permitir_php=not args.no_php)
    informe = rec.recolectar()
    if args.salida:
        escribir_json(args.salida, informe)
    if args.json:
        print(json.dumps(informe, ensure_ascii=False, indent=1))
    else:
        print(formatear_resumen(informe))
    return 0


if __name__ == "__main__":
    sys.exit(main())
