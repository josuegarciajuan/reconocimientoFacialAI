"""Captura RTSP de alta resolución bajo demanda con «pool caliente» (spec 50).

Contexto medido (2026-12-16, cam 40, NVR `:556`): abrir el stream principal
CUESTA ~4,9 s (P50). Abrir una sesión nueva «por evento» no llega a un pase
corto. Por eso la sesión se mantiene **caliente**: una vez abierta, sigue
leyendo unos segundos tras el último evento de esa cámara y se reutiliza en
los siguientes; si sobra presupuesto se cierra al vencer `keepalive_s`.

Diseño:
- `main_url(url)` deriva la URL del stream principal (`subtype=0`).
- `HQCaptureManager` mantiene como mucho `max_concurrent` sesiones (semáforo),
  con cooldown por cámara y circuit breaker externo (`paused()`).
- Cada fotograma leído se recorta a la caja de interés (ROI normalizado del
  movimiento) y se entrega a `on_frame(camera_id, local_id, ts, jpeg, roi)`.
  El recorte conserva la resolución **nativa** del main: la cara llega con
  más píxeles reales que en el substream.
- `opener` inyectable para tests (por defecto `LatestFrameCapture`).

Es un módulo sin dependencias obligatorias de OpenCV: si falta `cv2`/captura,
el manager no arranca sesiones (degrada a no-op) y lo cuenta en `stats()`.
"""
from __future__ import annotations

import collections
import dataclasses
import os
import re
import threading
import time

_SUBTYPE_RE = re.compile(r"([?&]subtype=)\d+")
_STREAMTYPE_RE = re.compile(r"([?&]?streamType=)(sub|main)", re.IGNORECASE)
# Hikvision ISAPI: /Streaming/Channels/<canal><stream 2 dígitos> (101=canal 1
# principal, 102=canal 1 substream).
_HIK_RE = re.compile(r"(/streaming/channels/)(\d+)", re.IGNORECASE)


def _hik_parts(url: str):
    """(prefijo, canal, stream) si la URL es de Hikvision; si no, None."""
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    m = _HIK_RE.search(parts.path or "")
    if not m or len(m.group(2)) < 3:
        return None
    token = m.group(2)
    stream = token[-2:]
    channel = token[:-2] or "1"
    return parts, m.start(0), m.start(2), token, channel, stream


def _hik_url(url: str, stream: str | None = None,
             channel: str | None = None) -> str | None:
    info = _hik_parts(url)
    if info is None:
        return None
    parts, start0, start2, token, channel0, stream0 = info
    ch = str(channel if channel is not None else channel0)
    st = str(stream if stream is not None else stream0)
    newtoken = f"{ch}{int(st):02d}"
    path = parts.path[:start2] + newtoken + parts.path[start2 + len(token):]
    return parts._replace(path=path).geturl()


def candidate_ladder(url: str) -> list[dict]:
    """Escalera global de URLs de análisis (V4.3/T05), igual para las 42.

    Orden: (a) Dahua subtype=1, (b) Dahua subtype=2,
    (c) Hikvision /Streaming/Channels/<canal>02, (d) principal.
    Cada entrada: {"label", "kind": "sub"|"main", "url"}. Sin listas de
    cámaras: solo depende de la forma de la URL.
    """
    u = str(url or "")
    if not u:
        return []
    from urllib.parse import parse_qs, urlsplit

    try:
        q = parse_qs(urlsplit(u).query)
    except ValueError:
        q = {}
    out: list[dict] = []

    def _add(label: str, kind: str, cand: str | None):
        if not cand:
            return
        if any(x["url"] == cand for x in out):
            return
        out.append({"label": label, "kind": kind, "url": cand})

    canal = (q.get("channel") or [""])[0]
    if not canal:
        m = re.search(r"chID=(\d+)", urlsplit(u).path or "", re.IGNORECASE)
        if m:
            canal = m.group(1)
    if not canal:
        info = _hik_parts(u)
        if info:
            canal = info[4]
    canal = canal or "1"
    if _SUBTYPE_RE.search(u):
        _add("dahua_sub1", "sub", _SUBTYPE_RE.sub(r"\g<1>1", u))
        _add("dahua_sub2", "sub", _SUBTYPE_RE.sub(r"\g<1>2", u))
        _add("hik_sub", "sub", _hik_url_from_host(u, canal, "02"))
        _add("principal", "main", u)
    elif _STREAMTYPE_RE.search(u):
        _add("dahua_sub1", "sub", _STREAMTYPE_RE.sub(r"\g<1>sub", u))
        _add("hik_sub", "sub", _hik_url_from_host(u, canal, "02"))
        _add("principal", "main", _STREAMTYPE_RE.sub(r"\g<1>main", u))
    elif _hik_parts(u) is not None:
        _add("hik_sub", "sub", _hik_url(u, "02"))
        _add("principal", "main", _hik_url(u, "01"))
    else:
        _add("principal", "main", u)
    return out


def _hik_url_from_host(url: str, canal: str, stream: str) -> str | None:
    """Construye /Streaming/Channels/<canal><stream> sobre el mismo host/creds."""
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    canal = str(canal or "1")
    path = f"/Streaming/Channels/{canal}{int(stream):02d}"
    return parts._replace(path=path, query="").geturl()


def url_profile(url: str) -> dict:
    """Perfil efectivo legible (sin host ni credenciales) de una URL RTSP."""
    from urllib.parse import parse_qs, urlsplit

    u = str(url or "")
    if not u:
        return {"channel": "", "subtype": "", "route": "sin_url"}
    try:
        parts = urlsplit(u)
        q = parse_qs(parts.query)
    except ValueError:
        parts, q = None, {}
    info = _hik_parts(u)
    if info is not None:
        _p, _s0, _s2, _tok, ch, st = info
        return {"channel": str(ch), "subtype": str(int(st)),
                "route": "hikvision"}
    if "subtype" in q:
        return {"channel": str((q.get("channel") or [""])[0]),
                "subtype": str((q.get("subtype") or [""])[0]),
                "route": "dahua"}
    if "streamType" in q or re.search(r"chID=", (parts.path if parts else ""),
                                      re.IGNORECASE):
        m = re.search(r"chID=(\d+)", parts.path if parts else "",
                      re.IGNORECASE)
        st = (q.get("streamType") or [""])[0]
        return {"channel": (m.group(1) if m else ""),
                "subtype": "1" if st.lower() == "sub" else "0",
                "route": "dahua_chid"}
    return {"channel": "", "subtype": "", "route": "desconocida"}


def main_url(url: str) -> str:
    """URL RTSP del stream principal (subtype=0, streamType=main o Hik 01)."""
    u = str(url or "")
    if not u:
        return ""
    if _SUBTYPE_RE.search(u):
        return _SUBTYPE_RE.sub(r"\g<1>0", u)
    if _STREAMTYPE_RE.search(u):
        return _STREAMTYPE_RE.sub(r"\g<1>main", u)
    hik = _hik_url(u, "01")
    if hik is not None:
        return hik
    return u + ("&" if "?" in u else "?") + "subtype=0"


def substream_url(url: str) -> tuple[str, str]:
    """URL del substream (análisis) y motivo de degradación si no se identifica.

    Política global V4.2/Q03 (``RF_STREAM_MOTION_SUBSTREAM``): el análisis usa
    siempre el substream del que disponga la fuente. Si la URL no declara
    ``subtype=`` ni ``streamType=``, se devuelve la misma URL (único stream) y
    un motivo no vacío para registrarlo (degradación por fuente, sin listas de
    cámaras).
    """
    u = str(url or "")
    if not u:
        return "", "sin_url"
    if _SUBTYPE_RE.search(u):
        return _SUBTYPE_RE.sub(r"\g<1>1", u), ""
    if _STREAMTYPE_RE.search(u):
        return _STREAMTYPE_RE.sub(r"\g<1>sub", u), ""
    return u, "sin_substream_identificable"


def is_main(url: str) -> bool:
    """¿La URL ya es el stream principal?"""
    u = str(url or "")
    m = re.search(r"[?&]subtype=(\d+)", u)
    if m:
        return m.group(1) == "0"
    m2 = re.search(r"streamType=(sub|main)", u, re.IGNORECASE)
    if m2:
        return m2.group(1).lower() == "main"
    info = _hik_parts(u)
    if info is not None:
        return info[5] == "01"
    return False


def motion_substream_enabled() -> bool:
    """Flag global ``RF_STREAM_MOTION_SUBSTREAM`` (entorno > .env > False)."""
    raw = os.environ.get("RF_STREAM_MOTION_SUBSTREAM")
    if raw is None:
        try:
            from motor.core.env import load_env

            raw = load_env(None).get("RF_STREAM_MOTION_SUBSTREAM")
        except Exception:  # noqa: BLE001
            raw = None
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def bbox_a_principal(bbox, origen, destino):
    """Convierte un bbox en píxeles de ``origen`` (w,h) a ``destino`` (w,h).

    La ROI normalizada (0..1) es independiente de la resolución; esta utilidad
    convierte coordenadas en píxeles (p. ej. detección en substream 704x576 →
    recorte en main 1920x1080 o 2688x1520) con error de redondeo ≤ 1 px/eje.
    """
    sx, sy = float(origen[0]), float(origen[1])
    dx, dy = float(destino[0]), float(destino[1])
    x1, y1, x2, y2 = (float(v) for v in bbox)
    if sx <= 0 or sy <= 0:
        return (int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2)))
    return (
        int(round(x1 * dx / sx)),
        int(round(y1 * dy / sy)),
        int(round(x2 * dx / sx)),
        int(round(y2 * dy / sy)),
    )


def roi_normalizada_a_px(roi, width, height):
    """ROI normalizada 0..1 → píxeles (x1,y1,x2,y2) en la imagen destino."""
    w, h = float(width), float(height)
    x1, y1, x2, y2 = (float(v) for v in roi)
    return (
        int(round(x1 * w)), int(round(y1 * h)),
        int(round(x2 * w)), int(round(y2 * h)),
    )


@dataclasses.dataclass
class _Session:
    camera_id: str
    local_id: int
    url: str
    roi: tuple | None
    deadline: float
    stop: threading.Event
    thread: threading.Thread | None = None
    bypass_governor: bool = False
    # V4.4 U03.02: el contexto lógico de cada petición tiene su propio plazo y
    # NO se sobrescribe al refrescar la conexión de la misma cámara. La
    # conexión de vídeo (esta sesión) y la petición/observación/decisión se
    # separan: varias peticiones distintas coexistiendo => ambiguo => sin
    # confirmación.
    contexts: dict = dataclasses.field(default_factory=dict)
    # V4.7 B01: distingue "nunca hubo contexto" de "habia contexto y cadució".
    had_context: bool = False

    def add_context(self, context: dict, now: float, window: float) -> None:
        if not isinstance(context, dict):
            return
        self.had_context = True
        ev = str(context.get("event_id") or "")
        sk = str(context.get("session_key") or "")
        key = (ev, sk) if (ev or sk) else ("", f"anon:{id(context)}")
        self.contexts[key] = {"ctx": dict(context),
                              "expires": float(now) + float(window)}

    def prune_contexts(self, now: float) -> None:
        for k in [k for k, v in list(self.contexts.items())
                  if float(v.get("expires", 0.0)) <= float(now)]:
            self.contexts.pop(k, None)

    def active_context(self, now: float) -> dict | None:
        """Contexto único vigente o None si no hay o si hay ambigüedad."""
        self.prune_contexts(now)
        if len(self.contexts) == 1:
            return next(iter(self.contexts.values()))["ctx"]
        return None


class HQCaptureManager:
    """Sesiones RTSP main calientes con presupuesto (ver docstring del módulo)."""

    def __init__(
        self,
        *,
        on_frame,
        cfg=None,
        opener=None,
        clock=time.monotonic,
        paused=None,
        jpeg_quality: int = 92,
        logger=None,
        governor=None,
        storage=None,
    ):
        self.on_frame = on_frame
        self.cfg = cfg
        self.clock = clock
        self.paused = paused or (lambda: False)
        self.governor = governor
        # V3/F14B: protección de almacenamiento/memoria (opcional; None = sin
        # cambio de comportamiento). Evita abrir/regar sesiones si no cabe.
        self.storage = storage
        self.jpeg_quality = int(jpeg_quality)
        self.logger = logger
        self._opener = opener
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self._last_start: dict[str, float] = {}
        self._sem = threading.BoundedSemaphore(
            max(1, int(self._cfg("hq_max_concurrent", 2))))
        self.stats = collections.Counter()
        self._last_close_reason = ""
        # Latencia de apertura (ms desde start hasta el primer fotograma) y
        # cierres por timeout, para medir el coste real del main por NVR.
        self._open_samples = collections.deque(maxlen=50)

    # -- configuración ---------------------------------------------------

    def _cfg(self, name: str, default):
        return getattr(self.cfg, name, default) if self.cfg is not None else default

    @staticmethod
    def _roi_valida(roi):
        """ROI normalizada 0..1 en orden (x1,y1,x2,y2), o None si invalida."""
        try:
            if roi is None or len(roi) != 4:
                return None
            x1, y1, x2, y2 = (float(v) for v in roi)
            if not all(0.0 <= v <= 1.0 for v in (x1, y1, x2, y2)):
                return None
            if x2 <= x1 or y2 <= y1:
                return None
            return (x1, y1, x2, y2)
        except (TypeError, ValueError):
            return None

    # -- API -------------------------------------------------------------

    def is_active(self, camera_id: str) -> bool:
        with self._lock:
            return str(camera_id) in self._sessions

    def request(self, camera_id: str, local_id: int, url: str,
                roi=None, *, bypass_governor: bool = False,
                context: dict | None = None) -> str:
        """Pide (o refresca) una sesión HQ para una cámara.

        ``bypass_governor`` (V4.2/Q03): la HQ del primer candidato de evento ya
        está autorizada por el presupuesto con token bucket del runner y no se
        bloquea por ``permite_prioridad(5)`` en estado CRÍTICO.

        Devuelve el resultado: "active", "started", "cooldown", "budget",
        "paused", "disabled", "no_url" o "error".
        """
        cam = str(camera_id)
        if not bool(self._cfg("hq_capture_enabled", True)):
            return "disabled"
        if not url:
            return "no_url"
        if self.storage is not None:
            try:
                chk = self.storage.puede_escribir(1, categoria="candidates")
            except Exception:  # noqa: BLE001
                chk = {"ok": True}
            if not chk.get("ok"):
                self.stats["storage_limited"] += 1
                return "storage"
        gov = self.governor
        if (not bypass_governor and gov is not None
                and not gov.permite_prioridad(5)):
            self.stats["governor_limited"] += 1
            return "governor"
        if self.paused():
            self.stats["paused"] += 1
            return "paused"
        now = self.clock()
        keep = max(0.0, float(self._cfg("hq_keepalive_s", 20.0) or 0.0))
        window = max(0.5, float(self._cfg("hq_window_s", 3.0) or 3.0))
        # V4.6 A13/F04: la vigencia del contexto debe cubrir la latencia de
        # APERTURA del stream principal (medido ~4.9 s P50; hasta open_timeout).
        # Antes expiraba a `window` (3 s) y el primer fotograma del main (a ~5 s)
        # llegaba sin contexto -> no producia ninguna evaluacion HQ real.
        open_s = max(0.0, float(self._cfg("hq_open_timeout_ms", 8000) or 0) / 1000.0)
        # V4.7 B01: el contexto debe sobrevivir la apertura real del main
        # (p95 ~11.3 s) y mantenerse mientras la sesion HQ siga caliente; no
        # puede caducar a los 3-10 s. Se cubre apertura + ventana + keepalive.
        ctx_ttl = max(
            window,
            open_s + window,
            float(self._cfg("hq_assist_max_age_s", 10.0) or 10.0),
            window + keep,
            open_s + window + keep,
            float(self._cfg("hq_assist_max_age_s", 10.0) or 10.0) + open_s,
        )
        # Contrato de ROI: DEBE ser normalizado (0..1) en orden (x1,y1,x2,y2).
        # Un bbox en pixeles (valores > 1) recortaria mal el main; se rechaza.
        roi_norm = self._roi_valida(roi)
        if roi is not None and roi_norm is None:
            self.stats["bad_roi"] += 1
        with self._lock:
            sess = self._sessions.get(cam)
            if sess is not None:
                sess.roi = roi_norm if roi_norm is not None else sess.roi
                if isinstance(context, dict):
                    # V4.8 C01: con trafico continuo los contextos de pases
                    # distintos se acumulaban en la misma sesion caliente y
                    # `active_context` devolvia None (context_ambiguous) para
                    # TODOS los fotogramas => 0 evaluaciones HQ reales. Se
                    # mantiene UN unico pase vigente (el mas reciente): el
                    # fotograma HQ se asocia al ultimo pase y el anterior deja
                    # de recibir confirmaciones (no se mezclan eventos).
                    try:
                        ev = str(context.get("event_id") or "")
                        sk = str(context.get("session_key") or "")
                        newkey = (ev, sk) if (ev or sk) else ("", "")
                        if sess.contexts and newkey not in sess.contexts:
                            sess.contexts.clear()
                            self.stats["context_replaced"] += 1
                    except Exception:  # noqa: BLE001
                        pass
                    sess.add_context(context, now, ctx_ttl)
                sess.deadline = max(sess.deadline, now + window + keep)
                self.stats["refreshed"] += 1
                return "active"
            cooldown = max(0.0, float(self._cfg("hq_cooldown_s", 2.0) or 0.0))
            last = self._last_start.get(cam, 0.0)
            if cooldown > 0 and (now - last) < cooldown:
                self.stats["cooldown"] += 1
                return "cooldown"
            if not self._sem.acquire(blocking=False):
                self.stats["budget_dropped"] += 1
                return "budget"
            self._last_start[cam] = now
            sess = _Session(
                camera_id=cam, local_id=int(local_id), url=url,
                roi=roi_norm,
                deadline=now + window + keep,
                stop=threading.Event(),
                bypass_governor=bool(bypass_governor))
            if isinstance(context, dict):
                sess.add_context(context, now, ctx_ttl)
            self._sessions[cam] = sess
        try:
            t = threading.Thread(
                target=self._run, args=(sess,), name=f"hq-cam-{cam}",
                daemon=True)
            sess.thread = t
            t.start()
            self.stats["started"] += 1
            return "started"
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._sessions.pop(cam, None)
            self._sem.release()
            self._note_error(exc, url)
            self.stats["error"] += 1
            return "error"

    def stop(self) -> None:
        with self._lock:
            sesiones = list(self._sessions.values())
            self._sessions.clear()
        for s in sesiones:
            s.stop.set()
        for s in sesiones:
            if s.thread is not None:
                s.thread.join(timeout=2.0)

    def snapshot(self) -> dict:
        with self._lock:
            activas = sorted(self._sessions)
        samples = sorted(self._open_samples)
        p95 = 0.0
        if samples:
            p95 = samples[min(len(samples) - 1,
                              int(round(0.95 * (len(samples) - 1))))]
        try:
            from motor.core.prefilter import preserve_native_resolution
            native = preserve_native_resolution()
        except Exception:  # noqa: BLE001
            native = False
        return {
            "active": activas,
            "max_concurrent": int(self._cfg("hq_max_concurrent", 2)),
            "stats": dict(self.stats),
            "open_ms_p95": round(p95, 1),
            "open_ms_n": len(samples),
            "last_error": self._last_close_reason,
            "preserve_native_resolution": bool(native),
        }

    # -- sesión ----------------------------------------------------------

    def _note_error(self, exc: BaseException, url: str) -> None:
        """Registra un error sin la URL (puede llevar credenciales)."""
        msg = f"{type(exc).__name__}: {exc}"
        if url:
            msg = msg.replace(url, "<url>")
        msg = re.sub(r"(?:rtsp|https?)://\S+", "<url>", msg, flags=re.IGNORECASE)
        self._last_close_reason = " ".join(msg.split())[:200]
        if self.logger is not None:
            try:
                self.logger(f"[hq] {self._last_close_reason}")
            except Exception:  # noqa: BLE001
                pass

    def _open(self, url: str, max_read_fps: float = 0.0):
        if self._opener is not None:
            return self._opener(url)
        from motor.core.stream_capture import LatestFrameCapture

        open_ms = int(self._cfg("hq_open_timeout_ms", 8000) or 8000)
        return LatestFrameCapture(
            url, rtsp_transport="tcp", n_threads=1,
            open_timeout_ms=open_ms, read_timeout_ms=open_ms,
            # V4.2/Q03: el main bajo demanda se decodifica solo al ritmo de HQ
            # (4 fps por defecto), no a los 25 fps completos del stream.
            max_read_fps=float(max_read_fps or 0.0),
            backoff_s=0.2, backoff_max_s=1.0, name="hq-capture")

    def _run(self, sess: _Session) -> None:
        cam = sess.camera_id
        cap = None
        t_open = self.clock()
        first = False
        try:
            fps = max(0.5, float(self._cfg("hq_fps", 4.0) or 4.0))
            cap = self._open(sess.url, max_read_fps=fps)
            if hasattr(cap, "start"):
                cap.start()
            period = 1.0 / fps
            import cv2

            while not sess.stop.is_set():
                now = self.clock()
                if now > sess.deadline:
                    self._last_close_reason = "idle_timeout"
                    break
                if self.storage is not None:
                    try:
                        chk = self.storage.puede_escribir(
                            1, categoria="candidates")
                    except Exception:  # noqa: BLE001
                        chk = {"ok": True}
                    if not chk.get("ok"):
                        self._last_close_reason = "storage_blocked"
                        break
                ok, frame, ts, _dropped = (
                    cap.read_latest(0.2) if hasattr(cap, "read_latest")
                    else (*cap.read(), self.clock(), 0))
                if not ok or frame is None:
                    continue
                # V4.8 C01: si la sesion tuvo contexto de pase y YA ha
                # caducado (sin ningun contexto vigente), no se siguen
                # entregando fotogramas sin pase: se cierra la sesion. Asi no
                # se acumulan fotogramas con `context_expired` ni se reutiliza
                # la sesion main para otro pase.
                try:
                    if sess.had_context:
                        sess.prune_contexts(self.clock())
                        if not sess.contexts:
                            self._last_close_reason = "context_expired"
                            break
                except Exception:  # noqa: BLE001
                    pass
                if not first:
                    first = True
                    self._open_samples.append(
                        max(0.0, (self.clock() - t_open) * 1000.0))
                crop, jpeg = self._crop_jpeg(cv2, frame, sess.roi)
                if jpeg is None:
                    continue
                self.stats["frames"] += 1
                if crop is not None:
                    self.stats["crops"] += 1
                try:
                    ctx_frame = sess.active_context(self.clock())
                    if ctx_frame is not None:
                        self.on_frame(cam, sess.local_id, float(ts or now),
                                      jpeg, sess.roi, ctx_frame)
                    else:
                        if len(sess.contexts) > 1:
                            self.stats["context_ambiguous"] += 1
                        elif sess.had_context:
                            # V4.6 A13: habia contexto de pase pero caduco (o
                            # no es vigente): fotograma entregado sin contexto.
                            # Se contabiliza para distinguir esta causa.
                            self.stats["context_expired"] += 1
                        else:
                            # V4.7 B01: nunca hubo contexto (no es caducidad).
                            self.stats["context_absent"] += 1
                        self.on_frame(cam, sess.local_id, float(ts or now),
                                      jpeg, sess.roi)
                except Exception as exc:  # noqa: BLE001 — nunca romper la sesión
                    self._note_error(exc, sess.url)
                    self.stats["callback_errors"] += 1
                # Respiración: no bloquear si el clock es real y el frame es rápido.
                remaining = period - (self.clock() - now)
                if remaining > 0:
                    sess.stop.wait(min(remaining, period))
        except Exception as exc:  # noqa: BLE001
            self._note_error(exc, sess.url)
            self.stats["error"] += 1
        finally:
            try:
                if cap is not None and hasattr(cap, "stop"):
                    cap.stop()
            except Exception:  # noqa: BLE001
                pass
            with self._lock:
                if self._sessions.get(cam) is sess:
                    self._sessions.pop(cam, None)
            try:
                self._sem.release()
            except ValueError:
                pass

    def _crop_jpeg(self, cv2, frame, roi):
        """Recorta a `roi` (normalizado 0..1) y codifica JPEG.

        V3/F5: con `RF_PRESERVE_NATIVE_RESOLUTION=1` el límite
        `hq_max_crop_side` (640) NO reduce el único ejemplar original: se
        extrae y codifica el recorte a resolución nativa. La imagen reducida de
        análisis es un derivado aparte (p. ej. `prefilter.prepare_analysis_and_original`).
        Sin el flag se conserva el comportamiento histórico (tope 640).
        """
        try:
            from motor.core.prefilter import preserve_native_resolution

            preserved = preserve_native_resolution()
            img = frame
            nativo = None
            if roi is not None and len(roi) == 4:
                h, w = img.shape[:2]
                x1 = max(0, int(round(float(roi[0]) * w)))
                y1 = max(0, int(round(float(roi[1]) * h)))
                x2 = min(w, int(round(float(roi[2]) * w)))
                y2 = min(h, int(round(float(roi[3]) * h)))
                if (x2 - x1) >= 16 and (y2 - y1) >= 16:
                    nativo = (x1, y1, x2, y2)
                    img = img[y1:y2, x1:x2]
            max_side = float(self._cfg("hq_max_crop_side", 640.0) or 0.0)
            if not preserved and max_side > 0 and max(img.shape[:2]) > max_side:
                # Imagen de análisis/transferencia reducida (comportamiento previo).
                h, w = img.shape[:2]
                f = max_side / float(max(h, w))
                img = cv2.resize(img, (max(1, int(round(w * f))),
                                       max(1, int(round(h * f)))),
                                 interpolation=cv2.INTER_AREA)
            elif preserved:
                self.stats["native_preserved"] += 1
            ok, buf = cv2.imencode(
                ".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.jpeg_quality])
            if not ok:
                return None, None
            return img, buf.tobytes()
        except Exception:  # noqa: BLE001
            return None, None
