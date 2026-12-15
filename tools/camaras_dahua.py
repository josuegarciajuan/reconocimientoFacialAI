#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Configuración de cámaras Dahua (OEM) — tools/camaras_dahua.py

Herramienta de línea de comandos, **solo stdlib**, para ajustar el stream
principal y el OSD de las cámaras Dahua/IPC de la casa sin entrar al panel web.
Trabaja contra la API CGI de la cámara (configManager / magicBox) autenticando
por HTTP Digest.

Subcomandos:

    backup  [--cam N | --all] [--out DIR]
        Guarda un JSON atómico por cámara (Encode + VideoWidget + DeviceType)
        con marca de tiempo. Es la red de seguridad antes de tocar nada.

    apply   --cam N [--fps 10] [--bitrate 4096] [--res 1920x1080]
            [--gop 20] [--osd-move]
        Lee la config actual, modifica SOLO el main stream (MainFormat[0]) y,
        opcionalmente, mueve el OSD de fecha/título a la esquina superior
        derecha (lejos de la zona de caras). Exige un backup previo de la
        cámara, hace setConfig y VERIFICA releyendo getConfig (imprime el diff).

    restore --cam N --from <ts>
        Reaplica el JSON de backup indicado y verifica.

    show    --cam N
        Imprime resolución, fps, bitrate, codec y capacidades de resolución.

Seguridad:
- La URL RTSP (con usuario:contraseña) se lee de la BD de forma perezosa y
  NUNCA se imprime ni se registra: los mensajes se sanean mostrando solo el host.
- Sin dependencias externas (urllib/http.client de la stdlib).

El transporte HTTP es inyectable (`transport(url)->texto`) para testear sin red,
igual que el proveedor de cámaras (`cameras()->list[dict]`).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import (
    HTTPDigestAuthHandler,
    HTTPPasswordMgrWithDefaultRealm,
    build_opener,
)

# La herramienta es AUTOCONTENIDA a propósito: debe poder ejecutarse con el
# `python3` del sistema de producción (3.9), sin importar el motor (que usa
# `dataclass(slots=True)`, solo 3.10+). El saneador de credenciales se replica
# aquí con la misma política que `motor.stream_camera_worker.sanitize_error`.
_AUTH_URL_RE = re.compile(r"(?:rtsp|https?)://[^\s'\"<>]+", re.IGNORECASE)


def sanitize_error(exc: BaseException | str, url: str | None = None) -> str:
    """Texto corto sin URL ni credenciales (nunca loguear `user:pass@host`)."""
    msg = str(exc or "").strip()
    text = msg or "error"
    if url:
        text = text.replace(url, "<url>")
    return _AUTH_URL_RE.sub("<url>", text)[:200]

# --- CGI de Dahua ---------------------------------------------------------
CGI_ENCODE = "configManager.cgi?action=getConfig&name=Encode"
CGI_WIDGET = "configManager.cgi?action=getConfig&name=VideoWidget"
CGI_DEVICE_TYPE = "magicBox.cgi?action=getDeviceType"
CGI_CAPS = "magicBox.cgi?action=getCameraCaps"

# Prefijo del stream principal (índice 0 = main).
ENC_PREFIX = "table.Encode[0].MainFormat[0].Video."

_OSD_RE = re.compile(r"table\.VideoWidget\[0\]\.OSD\[(\d+)\]\.(.+)")
_URL_RE = re.compile(r"(?:rtsp|https?)://[^\s'\"]+", re.IGNORECASE)
_RES_RE = re.compile(r"\b(\d{3,4})\s*[xX]\s*(\d{3,4})\b")

DEFAULT_OUT = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "motor", "backups", "camaras"))


class CamaraError(Exception):
    """Error de la herramienta (mensaje ya saneado, sin credenciales)."""


# ---------------------------------------------------------------------------
# Parseo y diff de configuración (funciones puras y testeables)
# ---------------------------------------------------------------------------

def parse_config(texto: str) -> dict[str, str]:
    """Convierte el texto ``clave=valor`` de getConfig en un dict.

    Dahua devuelve líneas tipo ``table.Encode[0].MainFormat[0].Video.FPS=25``.
    Las líneas vacías o sin '=' se ignoran; se corta por el primer '=' para
    conservar valores que puedan contener '=' (p. ej. textos de OSD).
    """
    conf: dict[str, str] = {}
    for linea in str(texto or "").splitlines():
        linea = linea.strip()
        if not linea or "=" not in linea or linea.startswith("#"):
            continue
        clave, valor = linea.split("=", 1)
        clave = clave.strip()
        if clave:
            conf[clave] = valor.strip()
    return conf


def diff_conf(a: dict, b: dict) -> list[str]:
    """Lista ordenada de diferencias ``clave: antes -> después`` entre dos dicts."""
    claves = sorted(set(a) | set(b))
    out: list[str] = []
    for k in claves:
        va = a.get(k)
        vb = b.get(k)
        if va == vb:
            continue
        antes = "" if va is None else str(va)
        despues = "" if vb is None else str(vb)
        out.append(f"{k}: {antes} -> {despues}")
    return out


def normalize_codec(valor) -> str | None:
    """Normaliza el códec pedido a `H.264`/`H.265` (None si no se pide)."""
    if valor is None or str(valor).strip() == "":
        return None
    raw = str(valor).strip().upper().replace(" ", "")
    if raw in ("H264", "H.264", "AVC"):
        return "H.264"
    if raw in ("H265", "H.265", "HEVC"):
        return "H.265"
    raise CamaraError(f"codec no soportado: {valor!r} (usa H.264 o H.265)")


def build_encode_patch(actual: dict, fps, bitrate, width, height,
                       gop, codec=None) -> list[str]:
    """Líneas setConfig para el MAIN stream (MainFormat[0]).

    Devuelve las líneas ``table.Encode[0].MainFormat[0].Video.X=Y``. Un valor
    ``None`` omite ese campo (no lo cambia). No depende de `actual` más allá del
    contrato de firma, pero se acepta para poder usar el estado actual si algún
    día se quieren valores derivados.
    """
    campos = (
        ("Width", width),
        ("Height", height),
        ("FPS", fps),
        ("BitRate", bitrate),
        ("GOP", gop),
    )
    patch: list[str] = []
    for nombre, valor in campos:
        if valor is None:
            continue
        patch.append(f"{ENC_PREFIX}{nombre}={int(valor)}")
    codec_norm = normalize_codec(codec)
    if codec_norm is not None:
        patch.append(f"{ENC_PREFIX}Compression={codec_norm}")
    return patch


def select_osd_move(config: dict) -> list[str]:
    """Líneas para mover el OSD de fecha/título a la esquina superior derecha.

    En Dahua ``OSD[0]`` es la fecha/hora y ``OSD[1]`` el título del canal. Se
    colocan arriba a la derecha (x = ancho - margen, y escalonado) para no tapar
    la zona central donde aparecen las caras. Solo se emiten líneas para OSD que
    existan en la configuración leída: nunca se inventan índices.
    """
    try:
        ancho = int(config.get(ENC_PREFIX + "Width") or 1920)
    except (TypeError, ValueError):
        ancho = 1920
    margen = 320
    x = max(0, ancho - margen)

    presentes = sorted({
        int(m.group(1))
        for k in config
        for m in [_OSD_RE.match(k)]
        if m is not None
    })
    # Fecha/título primero (índices 0 y 1); si no están, los dos primeros.
    objetivos = [i for i in presentes if i in (0, 1)] or presentes[:2]

    patch: list[str] = []
    for n, idx in enumerate(objetivos):
        y = 10 + n * 32
        patch.append(f"table.VideoWidget[0].OSD[{idx}].Position[0]={x}")
        patch.append(f"table.VideoWidget[0].OSD[{idx}].Position[1]={y}")
    return patch


def apply_patch_to(config: dict, patch: list[str]) -> dict:
    """Devuelve una copia de `config` con las líneas `clave=valor` aplicadas."""
    nuevo = dict(config)
    for linea in patch:
        if "=" not in linea:
            continue
        k, v = linea.split("=", 1)
        nuevo[k.strip()] = v.strip()
    return nuevo


def parse_res(texto: str) -> tuple[int, int]:
    """Convierte ``1920x1080`` en ``(1920, 1080)`` validando el formato."""
    m = _RES_RE.fullmatch(str(texto or "").strip())
    if not m:
        raise CamaraError(f"resolución inválida: {texto!r} (usa ANCHOxALTO)")
    return int(m.group(1)), int(m.group(2))


def extract_resolutions(texto: str) -> list[str]:
    """Extrae resoluciones ``ANCHOxALTO`` únicas de un texto de capacidades."""
    vistas: list[str] = []
    for m in _RES_RE.finditer(str(texto or "")):
        token = f"{m.group(1)}x{m.group(2)}"
        if token not in vistas:
            vistas.append(token)
    return vistas


# ---------------------------------------------------------------------------
# Transporte HTTP (Digest) y URLs sin exponer credenciales
# ---------------------------------------------------------------------------

def _sanitize(texto) -> str:
    """Quita cualquier URL (con credenciales) de un texto para logs/mensajes."""
    return _URL_RE.sub("<url>", str(texto))


def _split_rtsp(url: str) -> tuple[str, str, str]:
    """(usuario, contraseña, host) desempaquetados de una URL RTSP."""
    p = urlsplit(url or "")
    usuario = unquote(p.username or "")
    contrasena = unquote(p.password or "")
    host = p.hostname or ""
    return usuario, contrasena, host


def _safe_host(url: str) -> str:
    return _split_rtsp(url)[2] or "<host>"


def _cgi_url(url: str, cgi: str, http_port: int = 80) -> str:
    """Construye la URL HTTP de la cámara para un CGI (incluye credenciales).

    El resultado contiene credenciales y NO debe imprimirse: es sólo para pasar
    al transporte.
    """
    usuario, contrasena, host = _split_rtsp(url)
    if not host:
        raise CamaraError("la URL RTSP no tiene host válido")
    userinfo = ""
    if usuario or contrasena:
        userinfo = f"{quote(usuario, safe='')}:{quote(contrasena, safe='')}@"
    puerto = f":{int(http_port)}" if http_port and int(http_port) != 80 else ""
    # Dahua expone la API CGI bajo `/cgi-bin/` (sin el prefijo responde 404).
    return f"http://{userinfo}{host}{puerto}/cgi-bin/{cgi}"


def default_transport(url: str, timeout: float = 15.0) -> str:
    """Transporte por defecto: GET con autenticación HTTP Digest (stdlib)."""
    p = urlsplit(url)
    usuario = unquote(p.username or "")
    contrasena = unquote(p.password or "")
    host = p.hostname or ""
    puerto = p.port or 80
    base = f"{p.scheme or 'http'}://{host}:{puerto}"
    ruta = (p.path or "/") + (f"?{p.query}" if p.query else "")

    mgr = HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, base, usuario, contrasena)
    opener = build_opener(HTTPDigestAuthHandler(mgr))
    try:
        with opener.open(base + ruta, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        raise CamaraError(f"HTTP {exc.code} en la cámara") from None
    except (URLError, socket.timeout, OSError) as exc:
        motivo = getattr(exc, "reason", exc)
        raise CamaraError(f"sin respuesta de la cámara: {_sanitize(motivo)}") from None


# ---------------------------------------------------------------------------
# Lectura de cámaras (perezosa) desde la BD vía ws.php
# ---------------------------------------------------------------------------

def load_camaras_ws(project_root: str | None = None) -> list[dict]:
    """Cámaras activas desde la BD local (igual contrato que stream_runner)."""
    root = project_root or os.path.abspath(
        os.path.join(os.path.dirname(__file__), ".."))
    try:
        r = subprocess.run(
            ["php", os.path.join(root, "ws.php"), "listado_camaras_bench"],
            capture_output=True, text=True, timeout=30, cwd=root,
        )
        data = json.loads(r.stdout.strip() or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return []
    cams: list[dict] = []
    for d in data:
        cam = str(d.get("cam") or d.get("id") or "")
        url = str(d.get("url_conexion") or "")
        if not cam or not url.lower().startswith("rtsp://"):
            continue
        cams.append({"cam": cam, "url": url,
                     "nombre": str(d.get("nombre") or "")})
    return cams


def _select_camaras(camaras: list[dict], cam, todas: bool) -> list[dict]:
    if todas:
        if not camaras:
            raise CamaraError("no hay cámaras activas en la BD")
        return camaras
    if cam is None:
        raise CamaraError("indica --cam N o --all")
    buscado = str(cam)
    for c in camaras:
        if str(c.get("cam")) == buscado:
            return [c]
    raise CamaraError(f"cámara {buscado} no encontrada en la BD")


# ---------------------------------------------------------------------------
# Persistencia de backups (JSON atómico)
# ---------------------------------------------------------------------------

def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(float(ts)).strftime("%Y%m%dT%H%M%S")


def _backup_path(out_dir: str, cam: str, stamp: str) -> str:
    return os.path.join(out_dir, f"{cam}_{stamp}.json")


def _write_json_atomic(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def find_latest_backup(out_dir: str, cam: str) -> str | None:
    """Ruta del backup más reciente de la cámara, o None si no hay."""
    prefijo = f"{cam}_"
    try:
        nombres = [n for n in os.listdir(out_dir)
                   if n.startswith(prefijo) and n.endswith(".json")]
    except OSError:
        return None
    if not nombres:
        return None
    nombres.sort()
    return os.path.join(out_dir, nombres[-1])


def find_backup(out_dir: str, cam: str, stamp: str) -> str | None:
    path = _backup_path(out_dir, cam, stamp)
    return path if os.path.isfile(path) else None


# ---------------------------------------------------------------------------
# Operaciones contra la cámara
# ---------------------------------------------------------------------------

def _get(transport, url: str, cgi: str, http_port: int) -> str:
    return transport(_cgi_url(url, cgi, http_port))


def _strip_table(clave: str) -> str:
    return clave[len("table."):] if clave.startswith("table.") else clave


def _set_config(transport, url: str, patch: list[str], http_port: int) -> str:
    """Ejecuta setConfig con las líneas dadas (quita el prefijo ``table.``)."""
    items = []
    for linea in patch:
        if "=" not in linea:
            continue
        k, v = linea.split("=", 1)
        items.append(f"{_strip_table(k.strip())}={quote(v.strip(), safe='')}")
    if not items:
        return "OK"
    cgi = "configManager.cgi?action=setConfig&" + "&".join(items)
    respuesta = transport(_cgi_url(url, cgi, http_port))
    texto = (respuesta or "").strip()
    # Dahua responde "OK" en éxito; cualquier otra cosa se considera rechazo.
    if texto and not texto.upper().startswith("OK"):
        raise CamaraError(f"setConfig rechazado por la cámara: {_sanitize(texto)[:120]}")
    return respuesta


def do_backup(cam: str, url: str, out_dir: str, transport,
              http_port: int, ts: float) -> str:
    """Guarda un backup atómico de Encode + VideoWidget + DeviceType."""
    texto_enc = _get(transport, url, CGI_ENCODE, http_port)
    encode = parse_config(texto_enc)
    try:
        widget = parse_config(_get(transport, url, CGI_WIDGET, http_port))
    except CamaraError:
        widget = {}
    try:
        device_type = _get(transport, url, CGI_DEVICE_TYPE, http_port).strip()
    except CamaraError:
        device_type = ""

    stamp = _stamp(ts)
    data = {
        "cam": str(cam),
        "host": _safe_host(url),
        "timestamp": stamp,
        "encode": encode,
        "video_widget": widget,
        "device_type": device_type,
    }
    path = _backup_path(out_dir, str(cam), stamp)
    _write_json_atomic(path, data)
    return path


def _revertir_cambios_colaterales(transport, url: str, http_port: int,
                                 antes: dict, patch: list[str]) -> list[str]:
    """Devuelve a su valor previo las claves que cambiaron sin pedirlo.

    El firmware Dahua, al fijar `MainFormat[0].Video.Width/Height`, propaga la
    resolución a `MainFormat[1..]` (substreams) y `SnapFormat[..]` (snapshots del
    panel), y a veces reinicia FPS/BitRate de esas corrientes. Aquí se reaplica
    el valor ANTERIOR de cada clave no incluida en `patch` (hasta 3 vueltas:
    algunas cámaras reordenan la propagación).
    """
    pedidas = {linea.split("=", 1)[0] for linea in patch if "=" in linea}
    revertidas: list[str] = []
    for _ in range(3):
        despues = parse_config(_get(transport, url, CGI_ENCODE, http_port))
        revertir = [f"{k}={antes[k]}" for k in sorted(antes)
                    if k not in pedidas and despues.get(k) != antes[k]
                    # La resolución es compartida por el firmware: tocarla
                    # revierte el main. Solo se revierten los demás campos.
                    and not k.endswith((".Width", ".Height", ".resolution"))]
        if not revertir:
            break
        try:
            _set_config(transport, url, revertir, http_port)
        except CamaraError:
            # Algunos firmware rechazan (HTTP 400) claves de corrientes extra:
            # no es motivo para abortar el cambio del main.
            break
        revertidas = revertir
    return revertidas


def do_apply(cam: str, url: str, transport, out_dir: str, http_port: int,
             fps, bitrate, res, gop, osd_move: bool, codec=None) -> dict:
    """Aplica cambios al main stream (y OSD opcional) y verifica releyendo."""
    if find_latest_backup(out_dir, str(cam)) is None:
        raise CamaraError(
            f"no hay backup de la cámara {cam}: ejecuta 'backup --cam {cam}' antes")

    actual = parse_config(_get(transport, url, CGI_ENCODE, http_port))

    if res:
        ancho, alto = parse_res(res)
    else:
        try:
            ancho = int(actual.get(ENC_PREFIX + "Width") or 0) or None
            alto = int(actual.get(ENC_PREFIX + "Height") or 0) or None
        except (TypeError, ValueError):
            ancho = alto = None

    patch = build_encode_patch(actual, fps, bitrate, ancho, alto, gop, codec)
    esperado = apply_patch_to(actual, patch)
    _set_config(transport, url, patch, http_port)

    # Este firmware mantiene UNA resolución para todas las corrientes (main,
    # extras y SnapFormat) y la propaga en ambos sentidos: revertir la copia
    # devuelve el main a su resolución anterior. Por eso la propagación de
    # resolución se ACEPTA (se informa en `resolucion_propagada`) y solo se
    # revierten los cambios colaterales de FPS/BitRate/GOP, que sí son
    # independientes y degradarían los substreams (25->10 fps, 1536->6144 kbps).
    revertidas = _revertir_cambios_colaterales(
        transport, url, http_port, actual, patch)

    osd_patch: list[str] = []
    widget_actual: dict = {}
    if osd_move:
        widget_actual = parse_config(_get(transport, url, CGI_WIDGET, http_port))
        osd_patch = select_osd_move({**actual, **widget_actual})
        if osd_patch:
            _set_config(transport, url, osd_patch, http_port)
            esperado = apply_patch_to(esperado, osd_patch)

    # Verificación: relectura + diff contra el estado previo.
    nuevo = parse_config(_get(transport, url, CGI_ENCODE, http_port))
    if osd_move and osd_patch:
        try:
            nuevo.update(parse_config(_get(transport, url, CGI_WIDGET, http_port)))
        except CamaraError:
            pass
    cambios = diff_conf(actual, nuevo)
    deseados = {k: v for k, v in (
        linea.split("=", 1) for linea in (patch + osd_patch) if "=" in linea)}
    # Verificación: lo pedido debe valer lo pedido y lo NO pedido debe seguir
    # como estaba (substreams/snapshots intactos).
    verificacion_ok = all(nuevo.get(k) == v for k, v in deseados.items())
    # Solo se comparan claves que YA existían en el Encode leído: `nuevo`
    # incorpora también VideoWidget y esas claves no son "colaterales".
    # La RESOLUCIÓN no cuenta como colateral: el firmware la comparte entre
    # corrientes por diseño y revertirla devolvería el main a 1080p.
    def _es_resolucion(k: str) -> bool:
        return k.endswith((".Width", ".Height", ".resolution"))

    colaterales = [k for k in actual
                   if k not in deseados and not _es_resolucion(k)
                   and actual.get(k) != nuevo.get(k)]
    resolucion_propagada = [
        f"{k}: {actual.get(k)} -> {nuevo.get(k)}" for k in actual
        if k not in deseados and _es_resolucion(k)
        and actual.get(k) != nuevo.get(k)]
    return {
        "cam": str(cam),
        "host": _safe_host(url),
        "patch": patch,
        "osd_patch": osd_patch,
        "diff": cambios,
        "revertidas": revertidas,
        "colaterales": sorted(colaterales),
        "resolucion_propagada": sorted(resolucion_propagada),
        # `verificado` = lo PEDIDO quedó aplicado. Los colaterales se informan
        # (substreams cuyo fps/bitrate se reajusta o no se puede revertir en
        # algún firmware); no invalidan el cambio del main.
        "verificado": verificacion_ok,
    }


def do_restore(cam: str, url: str, transport, out_dir: str, http_port: int,
               desde: str) -> dict:
    """Reaplica un backup concreto y verifica releyendo."""
    path = find_backup(out_dir, str(cam), desde)
    if path is None:
        raise CamaraError(
            f"no existe backup {cam}_{desde}.json en {out_dir}")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)

    encode = data.get("encode") or {}
    widget = data.get("video_widget") or {}

    patch = [f"{k}={v}" for k, v in encode.items()
             if k.startswith("table.Encode[0].MainFormat[0].")]
    if patch:
        _set_config(transport, url, patch, http_port)
    widget_patch = [f"{k}={v}" for k, v in widget.items()
                    if k.startswith("table.VideoWidget")]
    if widget_patch:
        _set_config(transport, url, widget_patch, http_port)

    actual_enc = parse_config(_get(transport, url, CGI_ENCODE, http_port))
    cambios = diff_conf(encode, actual_enc)
    esperado_ok = all(actual_enc.get(k) == v for k, v in encode.items()
                      if k.startswith("table.Encode[0].MainFormat[0]."))
    return {
        "cam": str(cam),
        "host": _safe_host(url),
        "desde": desde,
        "diff": cambios,
        "verificado": esperado_ok,
    }


def do_show(cam: str, url: str, transport, http_port: int) -> dict:
    """Resumen del main stream + capacidades de resolución (si se exponen)."""
    encode = parse_config(_get(transport, url, CGI_ENCODE, http_port))

    def _v(nombre: str):
        return encode.get(ENC_PREFIX + nombre)

    try:
        device_type = _get(transport, url, CGI_DEVICE_TYPE, http_port).strip()
    except CamaraError:
        device_type = ""
    resoluciones: list[str] = []
    try:
        caps = _get(transport, url, CGI_CAPS, http_port)
        resoluciones = extract_resolutions(caps)
    except CamaraError:
        caps = ""

    return {
        "cam": str(cam),
        "host": _safe_host(url),
        "device_type": device_type,
        "resolucion": f"{_v('Width')}x{_v('Height')}",
        "fps": _v("FPS"),
        "bitrate": _v("BitRate"),
        "codec": _v("Compression"),
        "gop": _v("GOP"),
        "resoluciones_soportadas": resoluciones,
        "caps_disponibles": bool(caps.strip()),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_common_out(p: argparse.ArgumentParser) -> None:
    p.add_argument("--out", default=DEFAULT_OUT,
                   help="directorio de backups (por defecto motor/backups/camaras)")
    p.add_argument("--puerto-http", type=int, default=80,
                   help="puerto HTTP de la cámara (por defecto 80)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Configuración de cámaras Dahua (stream principal y OSD)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backup", help="guarda un backup JSON por cámara")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--cam", type=int, help="id de cámara")
    g.add_argument("--all", action="store_true", help="todas las cámaras activas")
    _add_common_out(b)

    a = sub.add_parser("apply", help="aplica cambios al main stream")
    a.add_argument("--cam", type=int, required=True)
    a.add_argument("--fps", type=int, default=10)
    a.add_argument("--bitrate", type=int, default=4096,
                   help="bitrate del main stream en kbps")
    a.add_argument("--res", default=None, help="resolución ANCHOxALTO (p. ej. 1920x1080)")
    a.add_argument("--gop", type=int, default=20)
    a.add_argument("--codec", default=None,
                   help="códec del main stream: H.264 o H.265 (por defecto no cambia)")
    a.add_argument("--osd-move", action="store_true",
                   help="mueve fecha/título a la esquina superior derecha")
    _add_common_out(a)

    r = sub.add_parser("restore", help="reaplica un backup")
    r.add_argument("--cam", type=int, required=True)
    r.add_argument("--from", dest="desde", required=True,
                   help="marca de tiempo del backup (YYYYmmddTHHMMSS)")
    _add_common_out(r)

    s = sub.add_parser("show", help="muestra la configuración del main stream")
    s.add_argument("--cam", type=int, required=True)
    _add_common_out(s)
    return ap


def run(argv: list[str] | None = None, *, transport=None, cameras=None,
        clock=time.time, project_root: str | None = None) -> int:
    """Ejecuta la CLI. Inyectable para tests sin red ni BD."""
    args = build_parser().parse_args(argv)
    transport = transport or default_transport
    clock = clock or time.time
    provider = cameras or (lambda: load_camaras_ws(project_root))

    try:
        camaras = provider()
        if args.cmd == "backup":
            seleccion = _select_camaras(camaras, args.cam, args.all)
            hechos = []
            fallos = []
            # Una cámara que no responde a la API no debe impedir el backup del
            # resto: se avisa y se sigue (p. ej. la 14, de otro fabricante).
            for c in seleccion:
                try:
                    path = do_backup(c["cam"], c["url"], args.out, transport,
                                     args.puerto_http, clock())
                except CamaraError as exc:
                    fallos.append((str(c["cam"]), _sanitize(exc)))
                    print(f"backup FALLO cam {c['cam']}: {_sanitize(exc)}",
                          file=sys.stderr)
                    continue
                hechos.append(path)
            for path in hechos:
                print(f"backup ok: {path}")
            if fallos:
                print(f"backup: {len(hechos)} ok, {len(fallos)} fallo(s)", file=sys.stderr)
                # Ninguna cámara responde -> error; algunas sí -> parcial (1).
                return 2 if not hechos else 1
            return 0

        if args.cmd == "apply":
            (c,) = _select_camaras(camaras, args.cam, False)
            res = do_apply(c["cam"], c["url"], transport, args.out,
                           args.puerto_http, args.fps, args.bitrate,
                           args.res, args.gop, args.osd_move,
                           getattr(args, "codec", None))
            print(f"apply cam {res['cam']} ({res['host']}): "
                  f"{'verificado OK' if res['verificado'] else 'VERIFICACIÓN FALLIDA'}")
            if res["diff"]:
                print("diff tras aplicar:")
                for linea in res["diff"]:
                    print(f"  {linea}")
            else:
                print("sin diferencias tras aplicar")
            return 0 if res["verificado"] else 1

        if args.cmd == "restore":
            (c,) = _select_camaras(camaras, args.cam, False)
            res = do_restore(c["cam"], c["url"], transport, args.out,
                             args.puerto_http, args.desde)
            print(f"restore cam {res['cam']} desde {res['desde']}: "
                  f"{'verificado OK' if res['verificado'] else 'VERIFICACIÓN FALLIDA'}")
            for linea in res["diff"]:
                print(f"  {linea}")
            return 0 if res["verificado"] else 1

        if args.cmd == "show":
            (c,) = _select_camaras(camaras, args.cam, False)
            info = do_show(c["cam"], c["url"], transport, args.puerto_http)
            print(f"cam {info['cam']} ({info['host']}) {info['device_type']}".rstrip())
            print(f"  resolución: {info['resolucion']}  fps: {info['fps']}  "
                  f"bitrate: {info['bitrate']}  codec: {info['codec']}  gop: {info['gop']}")
            if info["resoluciones_soportadas"]:
                print("  resoluciones: " + ", ".join(info["resoluciones_soportadas"]))
            else:
                print("  resoluciones: no expuestas por la cámara")
            return 0

    except CamaraError as exc:
        print(f"error: {_sanitize(exc)}", file=sys.stderr)
        return 2
    return 1


def main(argv: list[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
