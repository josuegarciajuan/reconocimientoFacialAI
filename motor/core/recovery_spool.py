"""Spool durable y compacto de ``RecoveryBundle`` (solo JPEG + manifiesto).

Motivo de implementación atómica propia en vez de forzar ``EvidenceSpool``:
el contrato de recuperación necesita estados adicionales (``prepared``,
``waiting_application``), claims con ``owner`` + lease renovable y vencimiento
explícito, y transiciones idempotentes repetibles. ``EvidenceSpool`` no cubre
esos estados ni la propiedad con lease; forzarlo perdería semántica. Se
mantienen sus mismas convenciones de cuota, checksums, rechazo explícito y
recuperación de huérfanos.

Garantías:
- Solo se aceptan JPEG (cabecera SOI) referenciados por miembros del bundle;
  nunca vídeo ni binarios arbitrarios.
- Escritura atómica por directorio temporal + ``os.replace`` bajo un lock
  exclusivo dentro del propio ``root`` (nada se escribe fuera de él).
- La clave de directorio es el SHA-256 del ``bundle_id`` y toda referencia
  JPEG se valida sin traversal ni rutas absolutas.
- Cuota y reserva de disco se comprueban antes de escribir; si no caben se
  devuelve ``None`` y se incrementa ``rejected``/``last_reject_reason`` sin
  crear ningún archivo (nunca persistencia ficticia).
- Reentrega del mismo bundle es idempotente; mismo ``bundle_id`` con contenido
  distinto se rechaza con error explícito.
- Un claim vencido o sin metadata se recupera a ``pending`` con
  ``recover_orphaned_claims``; las transiciones pueden repetirse sin duplicar.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from motor.core.recovery_contracts import (
    BUNDLE_STATES,
    RecoveryBundle,
    RecoveryContractError,
    RecoveryOutcome,
)

STATES = BUNDLE_STATES
DEFAULT_LEASE_S = 60.0
DEFAULT_DISK_RESERVE_GB = 0.0
DEFAULT_QUOTA_LOCK_TIMEOUT_S = 5.0

_JPEG_REF_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}\.(?:jpg|jpeg)$", re.IGNORECASE
)
_VIDEO_EXT_RE = re.compile(
    r"\.(?:mp4|mkv|avi|mov|ts|m4v|webm|flv|h264|h265|hevc)$", re.IGNORECASE
)
_MAX_ID_LEN = 512


class RecoverySpoolError(Exception):
    """Error de integridad, estado, propiedad o entrada inválida del spool."""


@dataclasses.dataclass(frozen=True, slots=True)
class RecoverySpoolStats:
    pending: int
    prepared: int
    claimed: int
    waiting_application: int
    applied: int
    dead_letter: int
    bytes_total: int
    oldest_pending_s: float
    over_quota: bool
    usage_pct: float
    rejected: int
    last_reject_reason: str = ""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RecoverySpool:
    """Cola durable de bundles con cuota, checksums, claims y lease."""

    def __init__(
        self,
        root: str | Path,
        max_bytes: int = 10 * 1024 ** 3,
        *,
        disk_reserve_gb: float = DEFAULT_DISK_RESERVE_GB,
        lease_s: float = DEFAULT_LEASE_S,
        quota_lock_timeout_s: float = DEFAULT_QUOTA_LOCK_TIMEOUT_S,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max(1, int(max_bytes))
        self.disk_reserve_bytes = max(
            0, int(float(disk_reserve_gb) * 1024 ** 3)
        )
        self.default_lease_s = float(lease_s)
        if self.default_lease_s <= 0:
            raise RecoverySpoolError("lease_s debe ser > 0")
        self.quota_lock_timeout_s = max(0.0, float(quota_lock_timeout_s))
        self._lock_path = self.root / ".spool.lock"
        self.rejected = 0
        self.last_reject_reason = ""
        for state in STATES:
            (self.root / state).mkdir(parents=True, exist_ok=True)

    # -- validación / rutas --------------------------------------------

    @staticmethod
    def _check_bundle_id(bundle_id: object) -> str:
        if not isinstance(bundle_id, str) or not bundle_id:
            raise RecoverySpoolError("bundle_id inválido")
        if len(bundle_id) > _MAX_ID_LEN:
            raise RecoverySpoolError("bundle_id demasiado largo")
        if ".." in bundle_id or "/" in bundle_id or "\\" in bundle_id:
            raise RecoverySpoolError("bundle_id con ruta o traversal")
        if "\x00" in bundle_id or any(ord(ch) < 32 for ch in bundle_id):
            raise RecoverySpoolError("bundle_id con caracteres de control")
        if bundle_id.startswith(".") or bundle_id.strip() != bundle_id:
            raise RecoverySpoolError("bundle_id inválido")
        return bundle_id

    @staticmethod
    def _check_owner(owner: object) -> str:
        if not isinstance(owner, str) or not owner.strip():
            raise RecoverySpoolError("owner inválido")
        if "\x00" in owner or any(ord(ch) < 32 for ch in owner):
            raise RecoverySpoolError("owner inválido")
        return owner

    @staticmethod
    def _key(bundle_id: str) -> str:
        return _sha256_text(bundle_id)

    def _state_dir(self, state: str, bundle_id: str) -> Path:
        if state not in STATES:
            raise RecoverySpoolError(f"estado inválido: {state}")
        return self.root / state / self._key(bundle_id)

    def _locate_in(self, state: str, bundle_id: str) -> Path | None:
        d = self._state_dir(state, bundle_id)
        try:
            if d.is_dir() and not d.is_symlink():
                return d
        except OSError:
            return None
        return None

    def _locate(self, bundle_id: str) -> tuple[str, Path] | None:
        self._check_bundle_id(bundle_id)
        for state in STATES:
            d = self._locate_in(state, bundle_id)
            if d is not None:
                return state, d
        return None

    @staticmethod
    def _validate_jpeg_ref(ref: object) -> str:
        if not isinstance(ref, str) or not ref:
            raise RecoverySpoolError("jpeg_ref inválido")
        if ".." in ref or "/" in ref or "\\" in ref or "\x00" in ref:
            raise RecoverySpoolError("jpeg_ref con ruta o traversal")
        if _VIDEO_EXT_RE.search(ref) or not _JPEG_REF_RE.fullmatch(ref):
            raise RecoverySpoolError("solo se admite JPEG; vídeo rechazado")
        return ref

    @staticmethod
    def _path_inside(base: Path, name: str) -> Path:
        base_res = base.resolve()
        candidate = (base / name).resolve()
        if candidate == base_res or base_res not in candidate.parents:
            raise RecoverySpoolError("ruta fuera del directorio del bundle")
        return candidate

    # -- lock -----------------------------------------------------------

    @contextlib.contextmanager
    def _lock(self):
        lf = open(self._lock_path, "a+", encoding="utf-8")
        try:
            if not self._flock_bounded(lf.fileno(), self.quota_lock_timeout_s):
                raise RecoverySpoolError("lock_ocupado")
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
        limit = time.monotonic() + max(0.0, float(timeout_s))
        while time.monotonic() < limit:
            time.sleep(0.005)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                continue
            except OSError:
                return False
        return False

    # -- utilidades de disco -------------------------------------------

    def _reject(self, reason: str) -> None:
        self.rejected += 1
        self.last_reject_reason = reason

    def _disk_free(self) -> int | None:
        try:
            return int(shutil.disk_usage(self.root).free)
        except OSError:
            return None

    def _dir_bytes(self, path: Path) -> int:
        total = 0
        stack = [path]
        while stack:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(Path(e.path))
                            elif e.is_file(follow_symlinks=False):
                                total += e.stat().st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def _iter_state_dirs(self, state: str) -> list[Path]:
        base = self.root / state
        out: list[Path] = []
        try:
            with os.scandir(base) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            out.append(Path(e.path))
                    except OSError:
                        continue
        except OSError:
            return out
        return out

    def _total_bytes_unlocked(self) -> int:
        total = 0
        for state in STATES:
            for d in self._iter_state_dirs(state):
                total += self._dir_bytes(d)
        return total

    @staticmethod
    def _write_bytes_fsync(path: Path, data: bytes) -> None:
        with open(path, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    @classmethod
    def _write_json(cls, path: Path, obj: Any) -> None:
        data = json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
        tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        try:
            cls._write_bytes_fsync(tmp, data)
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    @staticmethod
    def _read_json(path: Path) -> Any | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return None

    # -- escritura ------------------------------------------------------

    def write_bundle(
        self,
        bundle: RecoveryBundle,
        jpegs: dict[str, bytes],
    ) -> Path | None:
        """Persiste el bundle de forma atómica, idempotente y acotada.

        Devuelve el directorio final (``pending`` o el estado existente si la
        reentrega es idéntica) o ``None`` si se rechaza por cuota, reserva de
        disco o lock ocupado. Entradas inválidas (checksum, vídeo, refs,
        contenido distinto para el mismo id) lanzan ``RecoverySpoolError``.
        """
        if not isinstance(bundle, RecoveryBundle):
            raise RecoverySpoolError("se esperaba RecoveryBundle")
        bundle_id = self._check_bundle_id(bundle.bundle_id)
        if not isinstance(jpegs, dict):
            raise RecoverySpoolError("jpegs debe ser un dict member_id -> bytes")
        expected_ids = {m.member_id for m in bundle.members}
        if set(jpegs.keys()) != expected_ids:
            raise RecoverySpoolError(
                "jpegs debe contener exactamente los member_id del bundle"
            )

        payloads: dict[str, bytes] = {}
        seen_refs: set[str] = set()
        for m in bundle.members:
            data = jpegs[m.member_id]
            if not isinstance(data, (bytes, bytearray)):
                raise RecoverySpoolError(f"JPEG inválido para {m.member_id}")
            raw = bytes(data)
            if not raw.startswith(b"\xff\xd8"):
                raise RecoverySpoolError(
                    f"contenido no JPEG rechazado para {m.member_id} (vídeo u otro)"
                )
            if _sha256_bytes(raw) != m.sha256:
                raise RecoverySpoolError(
                    f"checksum no coincide para {m.member_id}"
                )
            ref = self._validate_jpeg_ref(m.jpeg_ref)
            low = ref.lower()
            if low in seen_refs:
                raise RecoverySpoolError("jpeg_ref duplicado")
            seen_refs.add(low)
            payloads[ref] = raw

        manifest = bundle.to_dict()
        manifest_bytes = json.dumps(
            manifest, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
        reserve = len(manifest_bytes) + sum(len(v) for v in payloads.values())
        key = self._key(bundle_id)

        try:
            with self._lock():
                existing = self._locate(bundle_id)
                if existing is not None:
                    _state, d = existing
                    raw_existing = self._read_json(d / "manifest.json")
                    if raw_existing == manifest:
                        return d
                    raise RecoverySpoolError(
                        "bundle_id ya existe con contenido distinto"
                    )

                total = self._total_bytes_unlocked()
                if total + reserve > self.max_bytes:
                    self._reject("quota_llena")
                    return None
                free = self._disk_free()
                if free is not None and free - reserve < self.disk_reserve_bytes:
                    self._reject("reserva_disco")
                    return None

                final = self.root / "pending" / key
                final.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.root / f".tmp-{key[:16]}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                try:
                    tmp.mkdir(parents=True, exist_ok=False)
                    for ref, data in payloads.items():
                        target = self._path_inside(tmp, ref)
                        self._write_bytes_fsync(target, data)
                    self._write_bytes_fsync(tmp / "manifest.json", manifest_bytes)
                    os.replace(tmp, final)
                except Exception:
                    shutil.rmtree(tmp, ignore_errors=True)
                    raise
                return final
        except RecoverySpoolError as exc:
            if str(exc) == "lock_ocupado":
                self._reject("lock_ocupado")
                return None
            raise

    # -- lectura / verificación ----------------------------------------

    def read_manifest(self, bundle_id: str) -> RecoveryBundle:
        self._check_bundle_id(bundle_id)
        loc = self._locate(bundle_id)
        if loc is None:
            raise RecoverySpoolError("bundle no encontrado")
        _state, d = loc
        raw = self._read_json(d / "manifest.json")
        if raw is None:
            raise RecoverySpoolError("manifest ilegible")
        try:
            bundle = RecoveryBundle.from_dict(raw)
        except RecoveryContractError as exc:
            raise RecoverySpoolError(f"manifest inválido: {exc}") from exc
        if bundle.bundle_id != bundle_id:
            raise RecoverySpoolError("manifest no coincide con bundle_id")
        return bundle

    def read_bundle(self, bundle_id: str) -> tuple[RecoveryBundle, dict[str, bytes]]:
        """Lee manifiesto y JPEGs verificando checksums; lanza si corrupto."""
        bundle = self.read_manifest(bundle_id)
        loc = self._locate(bundle_id)
        assert loc is not None
        _state, d = loc
        out: dict[str, bytes] = {}
        for m in bundle.members:
            ref = self._validate_jpeg_ref(m.jpeg_ref)
            p = self._path_inside(d, ref)
            try:
                data = p.read_bytes()
            except OSError as exc:
                raise RecoverySpoolError(f"falta {ref}") from exc
            if _sha256_bytes(data) != m.sha256:
                raise RecoverySpoolError(f"checksum {ref}")
            if not data.startswith(b"\xff\xd8"):
                raise RecoverySpoolError(f"archivo no JPEG: {ref}")
            out[m.member_id] = data
        return bundle, out

    def verify(self, bundle_id: str) -> list[str]:
        """Problemas de integridad del bundle (lista vacía si está íntegro)."""
        try:
            self._check_bundle_id(bundle_id)
        except RecoverySpoolError as exc:
            return [str(exc)]
        loc = self._locate(bundle_id)
        if loc is None:
            return ["no existe"]
        _state, d = loc
        raw = self._read_json(d / "manifest.json")
        if raw is None:
            return ["manifest ilegible"]
        try:
            bundle = RecoveryBundle.from_dict(raw)
        except RecoveryContractError as exc:
            return [f"manifest inválido: {exc}"]
        problems: list[str] = []
        if bundle.bundle_id != bundle_id:
            problems.append("bundle_id del manifiesto no coincide")
        for m in bundle.members:
            try:
                ref = self._validate_jpeg_ref(m.jpeg_ref)
            except RecoverySpoolError as exc:
                problems.append(str(exc))
                continue
            try:
                p = self._path_inside(d, ref)
            except RecoverySpoolError as exc:
                problems.append(str(exc))
                continue
            if not p.is_file():
                problems.append(f"falta {ref}")
                continue
            try:
                data = p.read_bytes()
            except OSError:
                problems.append(f"ilegible {ref}")
                continue
            if _sha256_bytes(data) != m.sha256:
                problems.append(f"checksum {ref}")
            if not data.startswith(b"\xff\xd8"):
                problems.append(f"no JPEG {ref}")
        return problems

    # -- claims y transiciones -----------------------------------------

    def _claim_path(self, d: Path) -> Path:
        return self._path_inside(d, "claim.json")

    def _read_claim(self, d: Path) -> dict[str, Any] | None:
        raw = self._read_json(d / "claim.json")
        return raw if isinstance(raw, dict) else None

    def prepare(self, bundle_id: str) -> Path | None:
        """Valida referencias y pasa ``pending`` → ``prepared`` (idempotente)."""
        self._check_bundle_id(bundle_id)
        with self._lock():
            loc = self._locate(bundle_id)
            if loc is None:
                return None
            state, d = loc
            if state == "prepared":
                return d
            if state != "pending":
                return None
            problems = self.verify(bundle_id)
            if problems:
                raise RecoverySpoolError("bundle corrupto: " + "; ".join(problems))
            dest = self.root / "prepared" / self._key(bundle_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(d, dest)
            return dest

    def claim(
        self,
        bundle_id: str,
        owner: str,
        lease_s: float | None = None,
        now: float | None = None,
    ) -> Path | None:
        """Reclama el bundle para un ``owner`` con lease (un solo dueño)."""
        self._check_bundle_id(bundle_id)
        owner = self._check_owner(owner)
        lease = self.default_lease_s if lease_s is None else float(lease_s)
        if lease <= 0:
            raise RecoverySpoolError("lease_s debe ser > 0")
        t = time.time() if now is None else float(now)
        with self._lock():
            loc = self._locate(bundle_id)
            if loc is None:
                return None
            state, d = loc
            if state == "claimed":
                claim = self._read_claim(d)
                if claim is None:
                    return None
                if claim.get("owner") == owner:
                    try:
                        expires = float(claim.get("lease_expires_at"))
                    except (TypeError, ValueError):
                        return None
                    if t < expires:
                        return d
                return None
            if state not in ("pending", "prepared"):
                return None
            problems = self.verify(bundle_id)
            if problems:
                raise RecoverySpoolError("bundle corrupto: " + "; ".join(problems))
            dest = self.root / "claimed" / self._key(bundle_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(d, dest)
            self._write_json(
                dest / "claim.json",
                {
                    "owner": owner,
                    "claimed_at": t,
                    "lease_expires_at": t + lease,
                    "pid": os.getpid(),
                },
            )
            return dest

    def renew_claim(
        self,
        bundle_id: str,
        owner: str,
        lease_s: float | None = None,
        now: float | None = None,
    ) -> bool:
        """Renueva el lease del dueño actual si sigue vigente."""
        self._check_bundle_id(bundle_id)
        owner = self._check_owner(owner)
        lease = self.default_lease_s if lease_s is None else float(lease_s)
        if lease <= 0:
            raise RecoverySpoolError("lease_s debe ser > 0")
        t = time.time() if now is None else float(now)
        with self._lock():
            d = self._locate_in("claimed", bundle_id)
            if d is None:
                return False
            claim = self._read_claim(d)
            if claim is None:
                return False
            if claim.get("owner") != owner:
                raise RecoverySpoolError("owner no coincide con el claim")
            try:
                expires = float(claim.get("lease_expires_at"))
            except (TypeError, ValueError):
                return False
            if t >= expires:
                return False
            claim["lease_expires_at"] = t + lease
            claim["renewed_at"] = t
            self._write_json(d / "claim.json", claim)
            return True

    def _verify_claim_owner(self, d: Path, owner: str | None) -> None:
        claim = self._read_claim(d)
        if claim is None:
            raise RecoverySpoolError("claim ausente o ilegible")
        claim_owner = claim.get("owner")
        if not isinstance(claim_owner, str) or not claim_owner:
            raise RecoverySpoolError("claim sin owner")
        if owner != claim_owner:
            raise RecoverySpoolError("owner no coincide con el claim")

    def submit_for_application(
        self,
        bundle_id: str,
        owner: str,
        outcome: RecoveryOutcome,
        now: float | None = None,
    ) -> Path | None:
        """``claimed`` → ``waiting_application`` con propuesta para escritor."""
        self._check_bundle_id(bundle_id)
        owner = self._check_owner(owner)
        if not isinstance(outcome, RecoveryOutcome):
            raise RecoverySpoolError("se esperaba RecoveryOutcome")
        if outcome.bundle_id != bundle_id:
            raise RecoverySpoolError("outcome.bundle_id no coincide")
        t = time.time() if now is None else float(now)
        with self._lock():
            loc = self._locate(bundle_id)
            if loc is None:
                return None
            state, d = loc
            expected = outcome.to_dict()
            if state == "waiting_application":
                self._verify_claim_owner(d, owner)
                existing = self._read_json(d / "outcome.json")
                if existing == expected:
                    return d
                raise RecoverySpoolError("outcome distinto ya registrado")
            if state != "claimed":
                return None
            self._verify_claim_owner(d, owner)
            claim = self._read_claim(d) or {}
            try:
                expires = float(claim.get("lease_expires_at"))
            except (TypeError, ValueError):
                raise RecoverySpoolError("lease ilegible")
            if t >= expires:
                raise RecoverySpoolError("lease vencida")
            self._write_json(d / "outcome.json", expected)
            dest = self.root / "waiting_application" / self._key(bundle_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(d, dest)
            return dest

    def complete(
        self,
        bundle_id: str,
        owner: str | None = None,
        outcome: RecoveryOutcome | None = None,
        now: float | None = None,
    ) -> Path | None:
        """Confirma aplicación: ``claimed``/``waiting_application`` → ``applied``."""
        self._check_bundle_id(bundle_id)
        if owner is not None:
            owner = self._check_owner(owner)
        if outcome is not None:
            if not isinstance(outcome, RecoveryOutcome):
                raise RecoverySpoolError("se esperaba RecoveryOutcome")
            if outcome.bundle_id != bundle_id:
                raise RecoverySpoolError("outcome.bundle_id no coincide")
        _ = now
        with self._lock():
            loc = self._locate(bundle_id)
            if loc is None:
                return None
            state, d = loc
            if state == "applied":
                return d
            if state not in ("claimed", "waiting_application"):
                return None
            self._verify_claim_owner(d, owner)
            if outcome is not None:
                existing = self._read_json(d / "outcome.json")
                if existing is not None and existing != outcome.to_dict():
                    raise RecoverySpoolError("outcome distinto ya registrado")
                if existing is None:
                    self._write_json(d / "outcome.json", outcome.to_dict())
            dest = self.root / "applied" / self._key(bundle_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(d, dest)
            return dest

    def fail(
        self,
        bundle_id: str,
        reason: str,
        owner: str | None = None,
    ) -> Path | None:
        """Terminal con motivo visible: ``*`` → ``dead_letter`` (idempotente)."""
        self._check_bundle_id(bundle_id)
        if not isinstance(reason, str) or not reason.strip():
            raise RecoverySpoolError("reason no puede estar vacío")
        if owner is not None:
            owner = self._check_owner(owner)
        with self._lock():
            loc = self._locate(bundle_id)
            if loc is None:
                return None
            state, d = loc
            if state == "dead_letter":
                return d
            if state not in ("pending", "prepared", "claimed", "waiting_application"):
                return None
            if state in ("claimed", "waiting_application"):
                self._verify_claim_owner(d, owner)
            self._write_bytes_fsync(d / "reason.txt", reason.encode("utf-8"))
            dest = self.root / "dead_letter" / self._key(bundle_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(d, dest)
            return dest

    def recover_orphaned_claims(
        self,
        max_age_s: float = 0.0,
        now: float | None = None,
    ) -> int:
        """Devuelve a ``pending`` claims vencidos o sin metadata válida."""
        t = time.time() if now is None else float(now)
        max_age = max(0.0, float(max_age_s))
        moved = 0
        with self._lock():
            for d in self._iter_state_dirs("claimed"):
                claim = self._read_claim(d)
                orphan = False
                if claim is None:
                    orphan = True
                else:
                    try:
                        expires = float(claim.get("lease_expires_at"))
                    except (TypeError, ValueError):
                        expires = None
                    try:
                        claimed_at = float(claim.get("claimed_at"))
                    except (TypeError, ValueError):
                        try:
                            claimed_at = d.stat().st_mtime
                        except OSError:
                            claimed_at = t
                    if expires is not None and t >= expires:
                        orphan = True
                    if max_age > 0 and (t - claimed_at) >= max_age:
                        orphan = True
                if not orphan:
                    continue
                dest = self.root / "pending" / d.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    continue
                try:
                    cp = d / "claim.json"
                    if cp.exists():
                        cp.unlink()
                except OSError:
                    pass
                try:
                    os.replace(d, dest)
                except OSError:
                    continue
                moved += 1
        return moved

    # -- métricas / limpieza -------------------------------------------

    def stats(self, now: float | None = None) -> RecoverySpoolStats:
        t = time.time() if now is None else float(now)
        counts = {s: 0 for s in STATES}
        total = 0
        oldest_mtime: float | None = None
        for state in STATES:
            for d in self._iter_state_dirs(state):
                counts[state] += 1
                total += self._dir_bytes(d)
                if state == "pending":
                    try:
                        m = d.stat().st_mtime
                    except OSError:
                        m = 0.0
                    if m > 0 and (oldest_mtime is None or m < oldest_mtime):
                        oldest_mtime = m
        oldest_s = 0.0
        if counts["pending"] and oldest_mtime is not None:
            oldest_s = max(0.0, t - oldest_mtime)
        pct = 100.0 * total / self.max_bytes if self.max_bytes else 0.0
        return RecoverySpoolStats(
            pending=counts["pending"],
            prepared=counts["prepared"],
            claimed=counts["claimed"],
            waiting_application=counts["waiting_application"],
            applied=counts["applied"],
            dead_letter=counts["dead_letter"],
            bytes_total=total,
            oldest_pending_s=round(oldest_s, 1),
            over_quota=total > self.max_bytes,
            usage_pct=round(pct, 1),
            rejected=self.rejected,
            last_reject_reason=self.last_reject_reason,
        )

    def cleanup_applied(
        self,
        max_age_s: float,
        now: float | None = None,
    ) -> int:
        t = time.time() if now is None else float(now)
        max_age = float(max_age_s)
        if max_age <= 0:
            return 0
        removed = 0
        with self._lock():
            for d in self._iter_state_dirs("applied"):
                try:
                    age = t - d.stat().st_mtime
                except OSError:
                    continue
                if age < max_age:
                    continue
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        return removed
