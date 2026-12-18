"""Spool durable de evidencia compacta (JPEG + metadatos), nunca vídeo.

Es la red de seguridad del pipeline de stream: si la inferencia no alcanza o el
proceso cae, el evento queda como un paquete pequeño y verificable que puede
reintentarse. Los paquetes no aplicados **no** se borran por retención normal.

Módulo sin dependencias pesadas: usa stdlib (hashlib, json, os) y es testeable en
aislamiento.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

from motor.core.pipeline_contracts import EvidencePacket

STATES = ("pending", "claimed", "applied", "dead_letter")


class SpoolError(Exception):
    """Error de integridad o de estado del spool."""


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


class NullSpool:
    """Spool que no escribe nada (modo sombra: mide sin tocar disco/BD).

    Mantiene la misma interfaz que `EvidenceSpool` para que el supervisor no
    cambie, pero descarta los paquetes y devuelve métricas a cero.
    """

    def write_packet(self, packet, jpegs) -> None:  # noqa: ARG002
        return None

    def claim(self, packet_id):  # noqa: ARG002
        return None

    def complete(self, packet_id):  # noqa: ARG002
        return None

    def fail(self, packet_id, reason):  # noqa: ARG002
        return None

    def stats(self) -> SpoolStats:
        return SpoolStats(0, 0, 0, 0, 0, 0.0, False, 0.0)

    def cleanup_applied(self, max_age_s: float, now: float | None = None) -> int:  # noqa: ARG002
        return 0


class EvidenceSpool:
    """Cola durable por estados: pending → claimed → applied | dead_letter."""

    def __init__(self, root: str | Path, max_bytes: int = 10 * 1024 ** 3):
        self.root = Path(root)
        self.max_bytes = max(1024, int(max_bytes))
        for state in STATES:
            (self.root / state).mkdir(parents=True, exist_ok=True)
        # V4/S06: los paquetes son inmutables tras el rename atómico; se cachea
        # su (bytes, mtime) para que `stats()` (llamado cada 15 s por cada
        # runner) no recorra con rglob los ficheros de miles de paquetes.
        self._cache_lock = threading.Lock()
        self._pkt_cache: dict[str, tuple[int, float]] = {}

    # -- rutas ----------------------------------------------------------

    def packet_dir(self, state: str, local_id: int, camera_id: str, packet_id: str) -> Path:
        if state not in STATES:
            raise SpoolError(f"estado inválido: {state}")
        return self.root / state / str(local_id) / str(camera_id) / _safe(packet_id)

    # -- escritura ------------------------------------------------------

    def write_packet(self, packet: EvidencePacket, jpegs: dict[str, bytes]) -> Path:
        """Publica un paquete de forma atómica e idempotente.

        `jpegs` mapea candidate_id → bytes JPEG. Devuelve el directorio final.
        """
        final = self.packet_dir("pending", packet.local_id, packet.camera_id, packet.packet_id)
        if final.exists():
            return final

        tmp = final.with_name(f".tmp-{_safe(packet.packet_id)}-{os.getpid()}")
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

    def claim(self, packet_id: str) -> Path | None:
        src = self._locate(packet_id, ("pending",))
        if src is None:
            return None
        rel = src.relative_to(self.root / "pending")
        dest = self.root / "claimed" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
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
        return dest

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
        counts = {s: 0 for s in STATES}
        total = 0
        now = time.time()
        oldest = 0.0
        seen: set[str] = set()
        with self._cache_lock:
            cache = self._pkt_cache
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
                            counts[state] += 1
                            key = pkt.path
                            seen.add(key)
                            entry = cache.get(key)
                            if entry is None:
                                entry = self._packet_size_mtime(key)
                                cache[key] = entry
                            total += int(entry[0])
                            if state == "pending":
                                age = now - float(entry[1])
                                if age > oldest:
                                    oldest = age
            if len(cache) > max(1024, 2 * len(seen) + 1000):
                self._pkt_cache = {k: v for k, v in cache.items() if k in seen}
        pct = 100.0 * total / self.max_bytes if self.max_bytes else 0.0
        return SpoolStats(
            pending=counts["pending"],
            claimed=counts["claimed"],
            applied=counts["applied"],
            dead_letter=counts["dead_letter"],
            bytes_total=total,
            oldest_pending_s=round(oldest, 1),
            over_quota=total > self.max_bytes,
            usage_pct=round(pct, 1),
        )

    def cleanup_applied(self, max_age_s: float, now: float | None = None) -> int:
        """Borra paquetes aplicados más antiguos que `max_age_s`."""
        now = time.time() if now is None else float(now)
        removed = 0
        for d in self._packet_dirs("applied"):
            try:
                if now - d.stat().st_mtime >= max_age_s:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed
