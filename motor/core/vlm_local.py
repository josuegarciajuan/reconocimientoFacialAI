"""Cliente del worker VLM local (L2) — Ollama, UN ÚNICO worker compartido.

Reglas de entorno (F0-F7, §8): CPU-only, 18.5 GiB RAM, 10 clasificadores.
El modelo (qwen2.5vl:3b, ~3.2 GB) se carga UNA sola vez en el servicio Ollama
(puerto 11434); los clasificadores le hacen peticiones HTTP. NUNCA una copia
por daemon.

MEDIDAS ANTI-DESBORDE:
  - memory guard: RAM libre < vlm_ram_skip_gb => omitir (c_vlm=0);
    < vlm_ram_defer_gb => no llamar (diferir; el par queda para la siguiente pasada).
  - mutex global (FileLock): solo UNA llamada VLM en curso entre todos los
    procesos (protege RAM y serializa el worker).
  - timeout por llamada (vlm_timeout_s); si se supera => c=0 para ese par.
  - IMÁGENES REDIMENSIONADAS (max side VLM_IMG_MAX_SIDE): la codificación de
    visión en CPU es cara; a tamaño completo 2 imágenes generan ~2100 tokens
    (superaban num_ctx y tardaban minutos bajo carga). 384px -> ~500-900 tokens.
  - cache por hash-de-par: no reenviar lo ya preguntado.
  - si el lock no se consigue en ~5 s => degradar (available=False), no bloquear.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from contextlib import contextmanager

import cv2
import requests
from filelock import FileLock, Timeout as FileLockTimeout

from .config import Config
from .matching import LayerScore
from .prompts import SYSTEM_PROMPT, USER_PROMPT, map_to_layer, validate_identity_response
from .attributes import ATTRIBUTES_PROMPT, parse_attributes_response

LOCK_TIMEOUT_S = 5.0
PENDING_LOCK_TIMEOUT_S = 0.0
VLM_IMG_MAX_SIDE = 384
VLM_IMG_JPEG_QUALITY = 85
# Nombre del fichero de estado del circuit breaker dentro del cache dir VLM.
_BREAKER_FILE = ".breaker.json"


@contextmanager
def _pending_slot(cache_dir: str, max_pending: int):
    """Reserva UN slot de la cola VLM acotada, entre procesos.

    Implementación con N `FileLock` (un fichero por slot) en vez de un contador
    JSON: el lock es atómico, no se corrompe y el SO lo libera si el proceso
    muere, así que no hay fugas ni crecimiento ilimitado. Si todos los slots
    están ocupados se cede `False` inmediatamente (degradación, nunca espera).
    """
    n = max(1, int(max_pending or 1))
    for i in range(n):
        lock = FileLock(os.path.join(cache_dir, f".vlm.pending.{i}"))
        try:
            lock.acquire(timeout=PENDING_LOCK_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — sin slot disponible/IO: degradar
            continue
        try:
            yield True
        finally:
            try:
                lock.release()
            except OSError:
                pass
        return
    yield False


def _breaker_read(cache_dir: str) -> dict:
    """Lee el estado del breaker (compartido entre todos los daemons vía fichero)."""
    p = os.path.join(cache_dir, _BREAKER_FILE)
    try:
        with open(p) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"until": 0.0, "fails": 0, "last": 0.0}


def _breaker_write(cache_dir: str, data: dict) -> None:
    p = os.path.join(cache_dir, _BREAKER_FILE)
    tmp = p + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, p)
    except OSError:
        pass


def breaker_open(cache_dir: str, now: float | None = None) -> bool:
    """True si el VLM está en cooldown (no debe invocarse)."""
    data = _breaker_read(cache_dir)
    return float(data.get("until", 0.0)) > (now if now is not None else time.time())


def breaker_note_success(cache_dir: str) -> None:
    """Una llamada resuelta reinicia el contador de fallos."""
    data = _breaker_read(cache_dir)
    if data.get("fails") or data.get("until"):
        _breaker_write(cache_dir, {"until": 0.0, "fails": 0, "last": time.time()})


def breaker_note_failure(cache_dir: str, max_fails: int, cooldown_s: float) -> None:
    """Suma un fallo; al alcanzar el umbral abre el breaker durante el cooldown."""
    data = _breaker_read(cache_dir)
    fails = int(data.get("fails", 0)) + 1
    now = time.time()
    if fails >= max(1, int(max_fails)):
        _breaker_write(cache_dir, {"until": now + float(cooldown_s), "fails": 0,
                                   "last": now})
    else:
        _breaker_write(cache_dir, {"until": 0.0, "fails": fails, "last": now})


def _mem_free_gb() -> float:
    """RAM libre (MemAvailable) en GiB, leyendo /proc/meminfo (sin psutil)."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return float(line.split()[1]) / (1024.0 * 1024.0)
    except OSError:
        return 99.0
    return 99.0


class VLMClient:
    def __init__(self, cfg: Config, ruta: str):
        self.cfg = cfg
        self.cache_dir = os.path.join(ruta, cfg.llm_cache_dir, "vlm")
        self.url = f"{cfg.vlm_base_url}/api/chat"
        os.makedirs(self.cache_dir, exist_ok=True)

    def _cache_path(self, key: str) -> str:
        return os.path.join(self.cache_dir, key + ".json")

    def _read_cache(self, key: str):
        p = self._cache_path(key)
        if os.path.exists(p):
            try:
                with open(p) as fh:
                    return json.load(fh)
            except (OSError, json.JSONDecodeError):
                return None
        return None

    def _write_cache(self, key: str, s: float, c: float) -> None:
        p = self._cache_path(key)
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"s": s, "c": c, "ts": time.time()}, fh)
        os.replace(tmp, p)

    def compare(self, img_a: str, img_b: str) -> LayerScore:
        """Compara dos imágenes de la persona candidata. Nunca bloquea el flujo."""
        if not self.cfg.vlm_enabled:
            return LayerScore(available=False, reason="vlm_disabled")
        key = _pair_key(img_a, img_b)
        cached = self._read_cache(key)
        if isinstance(cached, dict) and "s" in cached and "c" in cached:
            return LayerScore(score=cached["s"], confidence=cached["c"], available=True)

        # CIRCUIT BREAKER: worker caído -> degradar YA, sin gastar vlm_timeout_s.
        if breaker_open(self.cache_dir):
            return LayerScore(available=False, reason="vlm_breaker")

        # MEMORY GUARD
        free = _mem_free_gb()
        if free < self.cfg.vlm_ram_skip_gb:
            return LayerScore(available=False, reason="vlm_ram_skip")
        if free < self.cfg.vlm_ram_defer_gb:
            return LayerScore(available=False, reason="vlm_ram_defer")

        # COLA ACOTADA + MUTEX GLOBAL: como máximo `vlm_max_pending` peticiones
        # pendientes (esperando o en curso) entre todos los daemons, y solo UNA
        # llamada HTTP simultánea al worker Ollama.
        max_pending = int(getattr(self.cfg, "vlm_max_pending", 1) or 1)
        with _pending_slot(self.cache_dir, max_pending) as has_slot:
            if not has_slot:
                return LayerScore(available=False, reason="vlm_cola_llena")
            lock_path = os.path.join(self.cache_dir, ".vlm.lock")
            try:
                with FileLock(lock_path, timeout=LOCK_TIMEOUT_S):
                    result = self._call(img_a, img_b)
                    s, c = map_to_layer(result)
            except FileLockTimeout:
                return LayerScore(available=False, reason="vlm_ocupado")
            except Exception:  # noqa: BLE001 — red/worker caído/colgado: degradar
                breaker_note_failure(self.cache_dir, self.cfg.vlm_breaker_fails,
                                     self.cfg.vlm_breaker_cooldown_s)
                return LayerScore(available=False, reason="vlm_error")

        breaker_note_success(self.cache_dir)
        if c > 0:
            try:
                self._write_cache(key, s, c)
            except OSError:
                # Fallo de disco: la señal VÁLIDA no se pierde; solo no se cachea.
                pass
        return LayerScore(score=s, confidence=c, available=c > 0.0,
                          reason="" if c > 0 else "vlm_sin_senal")

    def healthcheck(self) -> bool:
        """Chat mínimo con timeout corto; al fallar abre el circuit breaker.

        Detecta el fallo real de producción: Ollama acepta `/api/tags` pero
        `/api/chat` queda colgado (worker wedged). Así la capa VLM se degrada
        en vez de esperar `vlm_timeout_s` (90 s) en CADA cara.
        """
        if not self.cfg.vlm_enabled:
            return False
        url = f"{self.cfg.vlm_base_url}/api/chat"
        try:
            with FileLock(os.path.join(self.cache_dir, ".vlm.lock"),
                          timeout=LOCK_TIMEOUT_S):
                r = requests.post(url, json={
                    "model": self.cfg.vlm_model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": False,
                    "options": {"num_predict": 1},
                    "keep_alive": self.cfg.vlm_keep_alive_s,
                }, timeout=self.cfg.vlm_health_timeout_s)
                r.raise_for_status()
        except FileLockTimeout:
            # Mutex ocupado (otra consulta en curso): no es un fallo del worker.
            return False
        except Exception:  # noqa: BLE001
            breaker_note_failure(self.cache_dir, self.cfg.vlm_breaker_fails,
                                 self.cfg.vlm_breaker_cooldown_s)
            return False
        breaker_note_success(self.cache_dir)
        return True

    def _call(self, img_a: str, img_b: str) -> dict:
        num_ctx = max(4096, int(getattr(self.cfg, "vlm_num_ctx", 4096) or 4096))
        payload = {
            "model": self.cfg.vlm_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": USER_PROMPT, "images": [_b64(img_a), _b64(img_b)]},
            ],
            "stream": False,
            "options": {"num_ctx": num_ctx, "num_gpu": self.cfg.vlm_num_gpu},
            "keep_alive": self.cfg.vlm_keep_alive_s,
        }
        r = requests.post(self.url, json=payload, timeout=self.cfg.vlm_timeout_s)
        r.raise_for_status()
        content = r.json()["message"]["content"]
        start = content.find("{")
        end = content.rfind("}") + 1
        if start < 0 or end <= start:
            return {"probability_same": 0.5, "skip": True}
        result = json.loads(content[start:end])
        if not validate_identity_response(result):
            return {"probability_same": 0.5, "confidence": 0.0, "skip": True}
        return result

    def attributes(self, image: str) -> dict | None:
        """Extract versioned visible attributes; unavailable on any failure."""
        if not self.cfg.attributes_enabled or not self.cfg.vlm_enabled:
            return None
        if breaker_open(self.cache_dir):
            return None
        num_ctx = max(4096, int(getattr(self.cfg, "vlm_num_ctx", 4096) or 4096))
        try:
            with FileLock(os.path.join(self.cache_dir, ".vlm.lock"), timeout=LOCK_TIMEOUT_S):
                r = requests.post(self.url, json={"model": self.cfg.vlm_model,
                    "messages": [{"role": "user", "content": ATTRIBUTES_PROMPT,
                                  "images": [_b64(image)]}], "stream": False,
                    "options": {"num_ctx": num_ctx, "num_gpu": self.cfg.vlm_num_gpu}},
                    timeout=self.cfg.vlm_timeout_s)
                r.raise_for_status()
                out = parse_attributes_response(r.json()["message"]["content"])
        except Exception:  # noqa: BLE001
            breaker_note_failure(self.cache_dir, self.cfg.vlm_breaker_fails,
                                 self.cfg.vlm_breaker_cooldown_s)
            return None
        breaker_note_success(self.cache_dir)
        return out


def _b64(path: str) -> str:
    """Base64 de la imagen REDIMENSIONADA (máx. 384px) para reducir tokens de visión."""
    if not os.path.isfile(path) or os.path.getsize(path) > 5 * 1024 * 1024:
        raise ValueError("image rejected by size/type policy")
    img = cv2.imread(path)
    if img is None:
        raise ValueError("image rejected by type policy")
    h, w = img.shape[:2]
    m = max(h, w)
    if m > VLM_IMG_MAX_SIDE:
        sc = VLM_IMG_MAX_SIDE / m
        img = cv2.resize(img, (max(1, int(w * sc)), max(1, int(h * sc))),
                         interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, VLM_IMG_JPEG_QUALITY])
    if not ok:
        raise ValueError("image encoding failed")
    return base64.b64encode(buf.tobytes()).decode()


def _pair_key(img_a: str, img_b: str) -> str:
    h = hashlib.sha256()
    for p in sorted([img_a, img_b]):
        with open(p, "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()
