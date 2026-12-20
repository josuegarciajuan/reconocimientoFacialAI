"""Spool durable de evidencia compacta (JPEG + metadatos), nunca vídeo.

Es la red de seguridad del pipeline de stream: si la inferencia no alcanza o el
proceso cae, el evento queda como un paquete pequeño y verificable que puede
reintentarse. Los paquetes no aplicados **no** se borran por retención normal.

V4.1/R01 (2026-12-20):
- **Cuota efectiva**: antes ``write_packet`` no comprobaba ``max_bytes`` y el
  spool crecía sin límite (145% en producción). Ahora se reserva espacio antes
  de escribir, de forma atómica entre procesos (``flock`` acotado), con reserva
  mínima de disco; si no cabe se **rechaza** la escritura y se registra el
  rechazo (no se confirma falsamente la persistencia ni se entra en bucle).
- **Estadísticas incrementales**: ``stats()`` deja de recorrer los ~27 000
  directorios en cada llamada (bloqueaba el hilo de estado). Se mantiene un
  contador persistente (``.usage.json``) actualizado en cada transición y una
  reconciliación periódica capaz de reconstruirlo.
- **Ciclo de vida con propietario**: ``claim`` puede registrar propietario y
  existe ``recover_orphaned_claims`` para reclamaciones abandonadas. Se conserva
  compatibilidad con los paquetes históricos y su metadata.

Módulo sin dependencias pesadas: usa stdlib (hashlib, json, os) y es testeable en
aislamiento.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

from motor.core.pipeline_contracts import EvidencePacket

STATES = ("pending", "claimed", "applied", "dead_letter")

#: Reserva mínima de disco que nunca debe consumirse (V4.1/R01.5).
DEFAULT_DISK_RESERVE_GB = 30.0
#: Espera máxima del flock de cuota (segundos).
DEFAULT_QUOTA_LOCK_TIMEOUT_S = 5.0
#: Sobrecoste estimado del manifiesto al reservar antes de escribir.
_MANIFEST_OVERHEAD = 1024


class SpoolError(Exception):
    """Error de integridad o de estado del spool."""


def _env_float(nombre: str, defecto: float) -> float:
    raw = os.environ.get(nombre)
    if raw is not None and str(raw).strip() != "":
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    return float(defecto)


@dataclasses.dataclass(frozen=True, slots=True)
class SpoolStats:
    pending: int
    claimed: int
    applied: int
    dead_letter: int
    bytes_total: int
    oldest_pending_s: float
    over_quota: bool
    usage_pct: float
    updated_at: float = 0.0
    rejected: int = 0
    reconciled: bool = True
    expired_retention: int = 0


def _safe(name: str) -> str:
    """Nombre de fichero seguro para un id (los candidate_id llevan ':').

    Determinista: dos ids distintos no colisionan porque se escapan los
    caracteres no alfanuméricos con `_<hex>`.
    """
    out = []
    for ch in name:
        if ch.isalnum() or ch in "._-":
            out.append(ch)
        else:
            out.append("_" + format(ord(ch), "x"))
    return "".join(out)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _empty_usage() -> dict:
    return {
        "version": 1,
        "counts": {s: 0 for s in STATES},
        "bytes": {s: 0 for s in STATES},
        "oldest_pending_mtime": 0.0,
        "rejected": 0,
        "expired_retention": 0,
        "updated_at": 0.0,
    }


def _norm_usage(raw: object) -> dict:
    u = _empty_usage()
    if not isinstance(raw, dict):
        return u
    counts = raw.get("counts") or {}
    by = raw.get("bytes") or {}
    for s in STATES:
        try:
            u["counts"][s] = max(0, int(counts.get(s, 0) or 0))
            u["bytes"][s] = max(0, int(by.get(s, 0) or 0))
        except (TypeError, ValueError):
            pass
    try:
        u["oldest_pending_mtime"] = float(
            raw.get("oldest_pending_mtime", 0.0) or 0.0)
    except (TypeError, ValueError):
        pass
    try:
        u["rejected"] = max(0, int(raw.get("rejected", 0) or 0))
    except (TypeError, ValueError):
        pass
    try:
        u["expired_retention"] = max(0, int(raw.get("expired_retention", 0) or 0))
    except (TypeError, ValueError):
        pass
    try:
        u["updated_at"] = float(raw.get("updated_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        pass
    return u


class NullSpool:
    """Spool que no escribe nada (modo sombra: mide sin tocar disco/BD).

    Mantiene la misma interfaz que `EvidenceSpool` para que el supervisor no
    cambie, pero descarta los paquetes y devuelve métricas a cero.
    """

    def write_packet(self, packet, jpegs) -> None:  # noqa: ARG002
        return None

    def claim(self, packet_id, owner=None):  # noqa: ARG002
        return None

    def complete(self, packet_id):  # noqa: ARG002
        return None

    def fail(self, packet_id, reason):  # noqa: ARG002
        return None

    def stats(self) -> SpoolStats:
        return SpoolStats(0, 0, 0, 0, 0, 0.0, False, 0.0)

    def reconcile(self) -> SpoolStats:
        return self.stats()

    def recover_orphaned_claims(self, max_age_s: float = 0.0) -> int:  # noqa: ARG002
        return 0

    def cleanup_applied(self, max_age_s: float, now: float | None = None) -> int:  # noqa: ARG002
        return 0

    def cleanup_pending_expired(self, max_age_s: float | None = None,  # noqa: ARG002
                                now: float | None = None) -> int:
        return 0


class EvidenceSpool:
    """Cola durable por estados: pending → claimed → applied | dead_letter."""

    def __init__(self, root: str | Path, max_bytes: int = 10 * 1024 ** 3,
                 *, disk_reserve_gb: float | None = None,
                 quota_lock_timeout_s: float | None = None):
        self.root = Path(root)
        self.max_bytes = max(1024, int(max_bytes))
        for state in STATES:
            (self.root / state).mkdir(parents=True, exist_ok=True)
        # V4/S06: cache de (bytes, mtime) por paquete (compatibilidad del test).
        self._cache_lock = threading.Lock()
        self._pkt_cache: dict[str, tuple[int, float]] = {}
        # V4.1/R01: contadores incrementales compartidos entre procesos.
        # La metadata vive FUERA del árbol del spool para no contar como bytes
        # de paquetes ni contaminar recorridos.
        self._usage_path = self._meta_path("usage.json")
        self._quota_lock_path = self._meta_path("quota.lock")
        self.disk_reserve_bytes = int(
            max(0.0, _env_float("RF_DISK_RESERVE_GB", DEFAULT_DISK_RESERVE_GB)
                if disk_reserve_gb is None else float(disk_reserve_gb))
            * 1024 ** 3)
        self.quota_lock_timeout_s = max(
            0.0, _env_float("RF_SPOOL_LOCK_TIMEOUT_S",
                            DEFAULT_QUOTA_LOCK_TIMEOUT_S)
            if quota_lock_timeout_s is None else float(quota_lock_timeout_s))
        self._scan_lock = threading.Lock()
        self._usage_cache: dict | None = None
        self._usage_cache_mono = 0.0
        self.rejected = 0
        self.last_reject_reason = ""
        self._last_reject_write_mono = 0.0
        # V4.1/R01.2: el recorrido completo del histórico (~27k paquetes) puede
        # tardar minutos bajo carga. NO debe ejecutarse en el hilo de estado ni
        # de captura: se construye en segundo plano (un solo constructor entre
        # procesos) y mientras tanto se responde de forma conservadora.
        self._usage_build_started = False
        self._usage_build_lock_path = self._meta_path("usage-build.lock")
        # Máximo de paquetes que se recorren de forma síncrona al inicializar el
        # contador; por encima se construye en segundo plano.
        self.usage_scan_limit = max(
            1, int(_env_float("RF_SPOOL_SCAN_LIMIT", 200)))
        # V4.2/Q01.6: retención automática del spool. Los paquetes pending más
        # antiguos que RF_SPOOL_RETENTION_H horas se eliminan en la limpieza
        # periódica del runner (nunca en el apagado). Un solo proceso limpia
        # (flock no bloqueante) y el coste por ejecución está acotado.
        self.retention_hours = max(
            0.0, _env_float("RF_SPOOL_RETENTION_H", 24.0))
        self.retention_max_per_run = max(
            1, int(_env_float("RF_SPOOL_RETENTION_MAX_PER_RUN", 500)))
        self.retention_max_s = max(
            0.0, _env_float("RF_SPOOL_RETENTION_MAX_S", 15.0))
        self._retention_lock_path = self._meta_path("retention.lock")

    # -- metadata externa (fuera del árbol del spool) -------------------

    def _meta_path(self, suffix: str) -> str:
        root_abs = os.path.abspath(str(self.root))
        h = hashlib.sha1(root_abs.encode("utf-8")).hexdigest()[:10]
        parent = os.path.dirname(root_abs) or "."
        base = os.path.basename(root_abs) or "spool"
        return os.path.join(parent, f".spool-{base}-{h}.{suffix}")

    # -- rutas ----------------------------------------------------------

    def packet_dir(self, state: str, local_id: int, camera_id: str, packet_id: str) -> Path:
        if state not in STATES:
            raise SpoolError(f"estado inválido: {state}")
        return self.root / state / str(local_id) / str(camera_id) / _safe(packet_id)

    # -- uso incremental ------------------------------------------------

    def _read_usage(self) -> dict | None:
        try:
            with open(self._usage_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            return _norm_usage(raw)
        except (OSError, json.JSONDecodeError, ValueError):
            return None

    def _write_usage(self, usage: dict) -> None:
        directorio = os.path.dirname(self._usage_path) or "."
        os.makedirs(directorio, exist_ok=True)
        tmp = f"{self._usage_path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(usage, fh, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self._usage_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @contextlib.contextmanager
    def _quota_lock(self):
        directorio = os.path.dirname(self._quota_lock_path) or "."
        os.makedirs(directorio, exist_ok=True)
        lf = open(self._quota_lock_path, "a+", encoding="utf-8")
        try:
            if not self._flock_bounded(lf.fileno(), self.quota_lock_timeout_s):
                raise SpoolError("quota lock timeout")
            try:
                yield
            finally:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                lf.close()
            except OSError:
                pass

    @staticmethod
    def _flock_bounded(fd: int, timeout_s: float) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        except OSError:
            return False
        limite = time.monotonic() + max(0.0, float(timeout_s))
        while time.monotonic() < limite:
            time.sleep(0.005)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                continue
            except OSError:
                return False
        return False

    def _scan_usage_unlocked(self, limit: int | None = None) -> dict | None:
        """Reconstruye el contador recorriendo el árbol.

        Con ``limit`` devuelve ``None`` si hay más paquetes que ``limit`` (el
        llamador decide entonces construir en segundo plano en vez de bloquear).
        """
        usage = _empty_usage()
        oldest = 0.0
        count = 0
        for state in STATES:
            base = str(self.root / state)
            for local in self._scandir_list(base):
                try:
                    if not local.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                for cam in self._scandir_list(local.path):
                    try:
                        if not cam.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    for pkt in self._scandir_list(cam.path):
                        if pkt.name.startswith(".tmp-"):
                            continue
                        try:
                            if not pkt.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        count += 1
                        if limit is not None and count > limit:
                            return None
                        size, mtime = self._packet_size_mtime(pkt.path)
                        usage["counts"][state] += 1
                        usage["bytes"][state] += int(size)
                        if state == "pending" and mtime > 0:
                            if oldest == 0.0 or mtime < oldest:
                                oldest = mtime
        usage["oldest_pending_mtime"] = oldest
        usage["updated_at"] = time.time()
        return usage

    def _ensure_usage(self) -> dict | None:
        """Devuelve el contador si existe; si no lo construye de forma acotada.

        - Spool pequeño/vacío: el recorrido acotado (``usage_scan_limit``) es
          barato y se completa de forma síncrona.
        - Histórico grande (~27k): se lanza la construcción en segundo plano y
          se devuelve ``None`` (el llamador responde conservador) para no
          bloquear estado ni captura.
        """
        u = self._read_usage()
        if u is not None:
            return u
        with self._scan_lock:
            u = self._read_usage()
            if u is not None:
                return u
            bounded = self._scan_usage_unlocked(limit=self.usage_scan_limit)
            if bounded is None:
                self._start_usage_build()
                return None
            try:
                with self._quota_lock():
                    cur = self._read_usage()
                    if cur is not None:
                        return cur
                    self._write_usage(bounded)
            except SpoolError:
                pass
            self._usage_cache = bounded
            self._usage_cache_mono = time.monotonic()
            return bounded

    def _start_usage_build(self) -> None:
        if self._usage_build_started:
            return
        self._usage_build_started = True
        threading.Thread(target=self._build_usage_bg, name="spool-usage-build",
                         daemon=True).start()

    def _build_usage_bg(self) -> None:
        """Construye el contador una sola vez por spool (entre procesos)."""
        lf = None
        try:
            lf = open(self._usage_build_lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return  # otro proceso ya está construyendo el contador
            u = self._scan_usage_unlocked()
            prev = self._read_usage()
            if prev is not None:
                u["rejected"] = int(prev.get("rejected", 0) or 0)
            try:
                self._write_usage(u)
            except OSError:
                pass
            self._usage_cache = u
            self._usage_cache_mono = time.monotonic()
        except Exception:  # noqa: BLE001 — un fallo del constructor no rompe nada
            pass
        finally:
            if lf is not None:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lf.close()
                except OSError:
                    pass

    def reconcile(self) -> SpoolStats:
        """Reconstruye y persiste el contador desde el árbol (no borra nada)."""
        with self._scan_lock:
            u = self._scan_usage_unlocked()
            # Conserva el contador de rechazos previo si existe.
            prev = self._read_usage()
            if prev is not None:
                u["rejected"] = int(prev.get("rejected", 0) or 0)
            try:
                with self._quota_lock():
                    self._write_usage(u)
            except SpoolError:
                pass
            self._usage_cache = u
            self._usage_cache_mono = time.monotonic()
        return self._stats_from_usage(u)

    def _adjust_usage(self, counts_delta: dict, bytes_delta: dict, *,
                      reset_oldest_if_empty: bool = False,
                      oldest_pending_mtime: float | None = None) -> None:
        """Ajusta contadores de forma best-effort (nunca bloquea el flujo)."""
        if self._read_usage() is None:
            return
        try:
            with self._quota_lock():
                cur = self._read_usage()
                if cur is None:
                    return
                for state, delta in counts_delta.items():
                    cur["counts"][state] = max(
                        0, int(cur["counts"].get(state, 0)) + int(delta))
                for state, delta in bytes_delta.items():
                    cur["bytes"][state] = max(
                        0, int(cur["bytes"].get(state, 0)) + int(delta))
                if reset_oldest_if_empty and int(
                        cur["counts"].get("pending", 0)) == 0:
                    cur["oldest_pending_mtime"] = 0.0
                if oldest_pending_mtime is not None:
                    cur["oldest_pending_mtime"] = float(oldest_pending_mtime)
                cur["updated_at"] = time.time()
                self._write_usage(cur)
                self._usage_cache = cur
                self._usage_cache_mono = time.monotonic()
        except SpoolError:
            pass

    def _stats_from_usage(self, usage: dict) -> SpoolStats:
        now = time.time()
        counts = usage.get("counts") or {}
        by = usage.get("bytes") or {}
        total = sum(int(by.get(s, 0) or 0) for s in STATES)
        pending = int(counts.get("pending", 0) or 0)
        oldest = 0.0
        if pending > 0:
            om = float(usage.get("oldest_pending_mtime", 0.0) or 0.0)
            if om > 0:
                oldest = max(0.0, now - om)
        pct = 100.0 * total / self.max_bytes if self.max_bytes else 0.0
        return SpoolStats(
            pending=pending,
            claimed=int(counts.get("claimed", 0) or 0),
            applied=int(counts.get("applied", 0) or 0),
            dead_letter=int(counts.get("dead_letter", 0) or 0),
            bytes_total=total,
            oldest_pending_s=round(oldest, 1),
            over_quota=total > self.max_bytes,
            usage_pct=round(pct, 1),
            updated_at=float(usage.get("updated_at", 0.0) or 0.0),
            rejected=int(usage.get("rejected", 0) or 0),
            reconciled=True,
            expired_retention=int(usage.get("expired_retention", 0) or 0),
        )

    # -- escritura ------------------------------------------------------

    def _disk_free(self) -> int | None:
        try:
            return int(shutil.disk_usage(self.root).free)
        except OSError:
            return None

    def _register_rejection(self, reason: str, usage: dict | None = None) -> None:
        self.rejected += 1
        self.last_reject_reason = reason
        # El contador persistente se actualiza con un throttle para no
        # machacar el lock bajo saturación (miles de rechazos por segundo).
        now = time.monotonic()
        if now - self._last_reject_write_mono < 30.0:
            return
        self._last_reject_write_mono = now
        try:
            with self._quota_lock():
                cur = self._read_usage()
                if cur is None:
                    # No crear un contador falso: si el índice aún se está
                    # construyendo no se persiste el rechazo (se conserva en
                    # memoria y se contabiliza cuando exista el índice).
                    return
                cur["rejected"] = int(cur.get("rejected", 0)) + 1
                cur["updated_at"] = time.time()
                self._write_usage(cur)
        except SpoolError:
            pass

    def write_packet(self, packet: EvidencePacket, jpegs: dict[str, bytes]) -> Path | None:
        """Publica un paquete de forma atómica, idempotente y acotada por cuota.

        `jpegs` mapea candidate_id → bytes JPEG. Devuelve el directorio final o
        ``None`` si la escritura se rechaza por cuota / reserva de disco / lock
        ocupado (nunca confirma falsamente la persistencia).
        """
        final = self.packet_dir("pending", packet.local_id, packet.camera_id, packet.packet_id)
        if final.exists():
            return final

        reserve = int(sum(len(v) for v in jpegs.values()) + _MANIFEST_OVERHEAD)
        usage = self._ensure_usage()
        if usage is None:
            # Índice incremental aún construyéndose: rechazo conservador sin
            # bloquear ni crear un contador falso. (Evita crecimiento y evita
            # recorrer el histórico en el hilo de captura.)
            self._register_rejection("indice_pendiente", None)
            return None
        total = sum(int(usage["bytes"].get(s, 0) or 0) for s in STATES)
        if total + reserve > self.max_bytes:
            self._register_rejection("quota_llena", usage)
            return None
        free = self._disk_free()
        if free is not None and free - reserve < self.disk_reserve_bytes:
            self._register_rejection("reserva_disco", usage)
            return None

        now = time.time()
        rejected_reason = None
        try:
            with self._quota_lock():
                cur = self._read_usage() or usage
                if final.exists():
                    return final
                total = sum(int(cur["bytes"].get(s, 0) or 0) for s in STATES)
                if total + reserve > self.max_bytes:
                    rejected_reason = "quota_llena"
                else:
                    cur["counts"]["pending"] = int(cur["counts"].get("pending", 0)) + 1
                    cur["bytes"]["pending"] = int(cur["bytes"].get("pending", 0)) + reserve
                    if int(cur["counts"].get("pending", 0)) == 1 or \
                            float(cur.get("oldest_pending_mtime", 0.0) or 0.0) <= 0.0:
                        cur["oldest_pending_mtime"] = now
                    else:
                        cur["oldest_pending_mtime"] = min(
                            float(cur["oldest_pending_mtime"]), now)
                    cur["updated_at"] = now
                    self._write_usage(cur)
                    self._usage_cache = cur
                    self._usage_cache_mono = time.monotonic()
        except SpoolError:
            rejected_reason = "lock_ocupado"
        if rejected_reason:
            self._register_rejection(rejected_reason, usage)
            return None

        tmp = final.with_name(f".tmp-{_safe(packet.packet_id)}-{os.getpid()}")
        try:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True, exist_ok=True)

            checksums: dict[str, str] = {}
            files: dict[str, str] = {}
            for candidate_id, data in jpegs.items():
                fname = _safe(candidate_id) + ".jpg"
                (tmp / fname).write_bytes(data)
                checksums[fname] = _sha256(data)
                files[candidate_id] = fname

            manifest = dict(packet.to_dict())
            manifest["files"] = files
            manifest["_checksums"] = checksums
            (tmp / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )

            os.replace(tmp, final)
        except Exception:
            # Rollback de la reserva para no dejar el contador inflado.
            self._adjust_usage({"pending": -1}, {"pending": -reserve})
            raise

        # Corrige la reserva al tamaño real del paquete (exactitud de stats).
        try:
            actual = int(self._packet_size_mtime(final)[0])
            delta = actual - reserve
            if delta != 0:
                self._adjust_usage({}, {"pending": delta})
        except OSError:
            pass
        return final

    # -- lectura y verificación ----------------------------------------

    def read_packet(self, packet_dir: str | Path) -> tuple[EvidencePacket, dict[str, str]]:
        d = Path(packet_dir)
        raw = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        packet = EvidencePacket.from_dict(raw)
        files = dict(raw.get("files") or {})
        object.__setattr__(packet, "files", files)
        return packet, dict(raw.get("_checksums") or {})

    def verify(self, packet_dir: str | Path) -> list[str]:
        """Devuelve la lista de problemas (vacía si el paquete está íntegro)."""
        d = Path(packet_dir)
        problems: list[str] = []
        try:
            _packet, sums = self.read_packet(d)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            return [f"manifest ilegible: {exc}"]
        if not sums:
            return ["sin checksums"]
        for fname, expected in sums.items():
            f = d / fname
            if not f.is_file():
                problems.append(f"falta {fname}")
                continue
            if _sha256(f.read_bytes()) != expected:
                problems.append(f"checksum {fname}")
        return problems

    # -- listado --------------------------------------------------------

    def _packet_dirs(self, state: str) -> list[Path]:
        base = self.root / state
        out: list[Path] = []
        if not base.is_dir():
            return out
        for local in base.iterdir():
            if not local.is_dir():
                continue
            for cam in local.iterdir():
                if not cam.is_dir():
                    continue
                for pkt in cam.iterdir():
                    if pkt.is_dir() and not pkt.name.startswith(".tmp-"):
                        out.append(pkt)
        return out

    def list_pending(self) -> list[tuple[Path, EvidencePacket]]:
        out: list[tuple[Path, EvidencePacket]] = []
        for d in self._packet_dirs("pending"):
            try:
                packet, _ = self.read_packet(d)
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
            out.append((d, packet))
        out.sort(key=lambda t: t[1].created_at)
        return out

    # -- transiciones ---------------------------------------------------

    def _locate(self, packet_id: str, states: tuple[str, ...]) -> Path | None:
        for state in states:
            for d in self._packet_dirs(state):
                if d.name == _safe(packet_id):
                    return d
        return None

    def claim(self, packet_id: str, owner: str | None = None) -> Path | None:
        src = self._locate(packet_id, ("pending",))
        if src is None:
            return None
        rel = src.relative_to(self.root / "pending")
        dest = self.root / "claimed" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
        if owner:
            try:
                (dest / "owner.txt").write_text(
                    f"{owner}\n{time.time():.3f}\n", encoding="utf-8")
            except OSError:
                pass
        size = int(self._packet_size_mtime(dest)[0])
        self._adjust_usage({"pending": -1, "claimed": 1},
                           {"pending": -size, "claimed": size},
                           reset_oldest_if_empty=True)
        return dest

    def complete(self, packet_id: str) -> Path | None:
        src = self._locate(packet_id, ("claimed", "pending"))
        if src is None:
            return None
        state = src.relative_to(self.root).parts[0]
        rel = src.relative_to(self.root / state)
        dest = self.root / "applied" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
        size = int(self._packet_size_mtime(dest)[0])
        self._adjust_usage({state: -1, "applied": 1},
                           {state: -size, "applied": size},
                           reset_oldest_if_empty=True)
        return dest

    def fail(self, packet_id: str, reason: str) -> Path | None:
        src = self._locate(packet_id, ("pending", "claimed"))
        if src is None:
            return None
        state = src.relative_to(self.root).parts[0]
        rel = src.relative_to(self.root / state)
        dest = self.root / "dead_letter" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
        (dest / "reason.txt").write_text(str(reason), encoding="utf-8")
        size = int(self._packet_size_mtime(dest)[0])
        self._adjust_usage({state: -1, "dead_letter": 1},
                           {state: -size, "dead_letter": size},
                           reset_oldest_if_empty=True)
        return dest

    def recover_orphaned_claims(self, max_age_s: float = 0.0) -> int:
        """Devuelve a ``pending`` reclamaciones abandonadas más antiguas que
        ``max_age_s`` (0 = todas). Mantiene compatibilidad de los paquetes."""
        now = time.time()
        moved = 0
        for d in self._packet_dirs("claimed"):
            try:
                age = now - d.stat().st_mtime
            except OSError:
                continue
            if max_age_s and age < max_age_s:
                continue
            rel = d.relative_to(self.root / "claimed")
            dest = self.root / "pending" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(d, dest)
            except OSError:
                continue
            moved += 1
            size = int(self._packet_size_mtime(dest)[0])
            self._adjust_usage({"claimed": -1, "pending": 1},
                               {"claimed": -size, "pending": size})
        return moved

    # -- métricas y retención ------------------------------------------

    @staticmethod
    def _packet_size_mtime(path: str) -> tuple[int, float]:
        """Suma de tamaños de ficheros del paquete + mtime del directorio."""
        total = 0
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return (0, 0.0)
        stack = [path]
        while stack:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                total += e.stat().st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return (total, mtime)

    @staticmethod
    def _scandir_list(path: str) -> list:
        try:
            with os.scandir(path) as it:
                return list(it)
        except OSError:
            return []

    def stats(self) -> SpoolStats:
        # V4.1/R01: O(1) sobre el contador incremental; sin recorrer el árbol.
        # Si el contador aún se está construyendo en segundo plano se responde
        # conservador (reconciled=False, saturación) sin bloquear el estado.
        usage = self._ensure_usage()
        if usage is None:
            return SpoolStats(0, 0, 0, 0, 0, 0.0, True, 100.0, 0.0, self.rejected,
                              reconciled=False)
        return self._stats_from_usage(usage)

    def cleanup_applied(self, max_age_s: float, now: float | None = None) -> int:
        """Borra paquetes aplicados más antiguos que `max_age_s`."""
        now = time.time() if now is None else float(now)
        removed = 0
        freed = 0
        for d in self._packet_dirs("applied"):
            try:
                if now - d.stat().st_mtime >= max_age_s:
                    size = int(self._packet_size_mtime(str(d))[0])
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
                    freed += size
            except OSError:
                continue
        if removed:
            self._adjust_usage({"applied": -removed}, {"applied": -freed})
        return removed

    def _packet_created_at(self, path: Path) -> float:
        """created_at del manifiesto; si no se puede leer, mtime del paquete."""
        try:
            raw = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
            created = float(raw.get("created_at") or 0.0)
            if created > 0:
                return created
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
        try:
            return float(path.stat().st_mtime)
        except OSError:
            return 0.0

    def cleanup_pending_expired(self, max_age_s: float | None = None,
                                now: float | None = None) -> int:
        """Elimina paquetes ``pending`` más antiguos que la retención (Q01.6).

        - Solo un proceso limpia a la vez (flock no bloqueante en
          ``retention.lock``); el resto devuelve 0 sin esperar.
        - Coste acotado: ``RF_SPOOL_RETENTION_MAX_PER_RUN`` paquetes y
          ``RF_SPOOL_RETENTION_MAX_S`` segundos por ejecución.
        - Cada lote actualiza ``.usage.json`` bajo el lock de cuota (atómico
          entre procesos), incrementando ``expired_retention``.
        - Los paquetes con edad <= retención no se tocan; nunca borra
          ``claimed``/``applied``/``dead_letter``.
        """
        if max_age_s is None:
            max_age_s = self.retention_hours * 3600.0
        max_age_s = float(max_age_s)
        if max_age_s <= 0:
            return 0
        now = time.time() if now is None else float(now)
        cutoff = now - max_age_s
        limit = max(1, int(self.retention_max_per_run))
        budget_s = max(0.0, float(self.retention_max_s))
        if self._read_usage() is None:
            return 0  # índice pendiente: no borrar sin contador coherente
        directorio = os.path.dirname(self._retention_lock_path) or "."
        try:
            os.makedirs(directorio, exist_ok=True)
            lf = open(self._retention_lock_path, "a+", encoding="utf-8")
        except OSError:
            return 0
        removed = 0
        freed = 0
        try:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return 0  # otro proceso ya está limpiando
            t0 = time.monotonic()
            batch: list[tuple[Path, int]] = []
            batch_bytes = 0

            def flush_batch() -> bool:
                nonlocal removed, freed, batch, batch_bytes
                if not batch:
                    return True
                try:
                    with self._quota_lock():
                        cur = self._read_usage()
                        n = 0
                        b = 0
                        for p, sz in batch:
                            try:
                                shutil.rmtree(p)
                                n += 1
                                b += sz
                            except OSError:
                                continue
                        if cur is not None and n:
                            cur["counts"]["pending"] = max(
                                0, int(cur["counts"].get("pending", 0)) - n)
                            cur["bytes"]["pending"] = max(
                                0, int(cur["bytes"].get("pending", 0)) - b)
                            cur["expired_retention"] = int(
                                cur.get("expired_retention", 0) or 0) + n
                            if int(cur["counts"].get("pending", 0)) == 0:
                                cur["oldest_pending_mtime"] = 0.0
                            elif float(cur.get("oldest_pending_mtime", 0.0) or 0.0) < cutoff:
                                # Lo que queda es más reciente que el corte.
                                cur["oldest_pending_mtime"] = cutoff
                            cur["updated_at"] = time.time()
                            self._write_usage(cur)
                            self._usage_cache = cur
                            self._usage_cache_mono = time.monotonic()
                        removed += n
                        freed += b
                except SpoolError:
                    return False
                batch = []
                batch_bytes = 0
                return True

            for d in self._packet_dirs("pending"):
                if len(batch) >= 50:
                    if not flush_batch():
                        break
                    if removed >= limit:
                        break
                if removed + len(batch) >= limit:
                    break
                if budget_s and (time.monotonic() - t0) >= budget_s:
                    break
                created = self._packet_created_at(d)
                if created <= 0 or created >= cutoff:
                    continue
                try:
                    size = int(self._packet_size_mtime(str(d))[0])
                except OSError:
                    size = 0
                batch.append((d, size))
                batch_bytes += size
            if batch:
                flush_batch()
        finally:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                lf.close()
            except OSError:
                pass
        return removed
