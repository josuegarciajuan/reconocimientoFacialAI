"""Planificador durable y acotado de recuperación multifotograma.

Responsabilidades:
- Admitir ``RecoveryBundle`` pequeños en un ``RecoverySpool`` (única fuente de
  estado durable; este módulo no escribe estado propio persistente).
- Ordenar de forma determinista y justa por cámara/antigüedad, preparar,
  reclamar con ``owner`` + lease y devolver un ``RecoveryDispatch`` verificado.
- Aplicar un presupuesto de ejecuciones por ventana deslizante y una función
  de permiso inyectada (por ejemplo ``ResourceGovernor.permite_trickle``), sin
  reclamar el bundle si no hay permiso o capacidad: en ese caso permanece en el
  spool y se registra el motivo de aplazamiento.
- Recuperar claims huérfanos/vencidos antes de planificar y evitar duplicados
  por ``bundle_id`` (la reentrega idéntica es idempotente).
- Completar o enviar a ``dead_letter`` con causa visible.

Límites deliberados:
- No toca base de datos, red, modelos ni escritor real.
- El presupuesto y el cursor round-robin viven en memoria del proceso; ante un
  reinicio el estado durable sigue siendo exclusivamente el spool (los bundles
  permanecen y los claims vencidos se recuperan). No se persiste estado paralelo
  fuera del spool.
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from motor.core.recovery_contracts import RecoveryBundle, RecoveryOutcome
from motor.core.recovery_spool import (
    RecoverySpool,
    RecoverySpoolError,
    RecoverySpoolStats,
)

#: Motivos de aplazamiento expuestos en ``RecoverySchedulerStats.defer_reasons``.
DEFER_SIN_PERMISO = "sin_permiso"
DEFER_ERROR_PERMISO = "error_permiso"
DEFER_SIN_CAPACIDAD = "sin_capacidad"
DEFER_PRESUPUESTO_AGOTADO = "presupuesto_agotado"
DEFER_RECLAMADO_POR_OTRO = "reclamado_por_otro"
DEFER_NO_DISPONIBLE = "no_disponible"
DEFER_SPOOL_OCUPADO = "spool_ocupado"
DEFER_CORRUPTO = "bundle_corrupto"

ADMISSION_ADMITTED = "admitted"
ADMISSION_DUPLICATE = "duplicate"
ADMISSION_REJECTED = "rejected"


class RecoverySchedulerError(ValueError):
    """Configuración o uso inválido del planificador."""


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryPermissionContext:
    """Contexto inmutable entregado a la función de permiso inyectada."""

    bundle_id: str
    owner: str
    camera_id: str
    instance: str
    local_id: int
    origin_generation: str
    track_id: str
    created_at: float
    age_s: float


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryAdmission:
    """Resultado explícito de ``admit``."""

    bundle_id: str
    status: str
    reason: str = ""
    path: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in (ADMISSION_ADMITTED, ADMISSION_DUPLICATE)

    @property
    def admitted(self) -> bool:
        return self.status == ADMISSION_ADMITTED

    @property
    def duplicate(self) -> bool:
        return self.status == ADMISSION_DUPLICATE

    @property
    def rejected(self) -> bool:
        return self.status == ADMISSION_REJECTED


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryDispatch:
    """Entrega verificada de un bundle reclamado por ``owner``."""

    bundle: RecoveryBundle
    bundle_id: str
    owner: str
    camera_id: str
    claimed_at: float
    lease_expires_at: float
    jpegs: dict[str, bytes]

    @property
    def member_sha256(self) -> tuple[tuple[str, str], ...]:
        """Checksums de los miembros entregados (passthrough sin alteración)."""
        return tuple((m.member_id, m.sha256) for m in self.bundle.members)


@dataclasses.dataclass(frozen=True, slots=True)
class RecoverySchedulerStats:
    """Métricas del planificador y del spool subyacente."""

    spool: RecoverySpoolStats
    inflight: int
    dispatched_total: int
    completed_total: int
    dead_lettered_total: int
    deferred_total: int
    rejected_admissions: int
    duplicate_admissions: int
    recovered_claims_total: int
    defer_reasons: dict[str, int]
    last_defer_reason: str
    budget_limit: int | None
    budget_used: int
    budget_remaining: int | None
    window_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "inflight": self.inflight,
            "dispatched_total": self.dispatched_total,
            "completed_total": self.completed_total,
            "dead_lettered_total": self.dead_lettered_total,
            "deferred_total": self.deferred_total,
            "rejected_admissions": self.rejected_admissions,
            "duplicate_admissions": self.duplicate_admissions,
            "recovered_claims_total": self.recovered_claims_total,
            "defer_reasons": dict(self.defer_reasons),
            "last_defer_reason": self.last_defer_reason,
            "budget_limit": self.budget_limit,
            "budget_used": self.budget_used,
            "budget_remaining": self.budget_remaining,
            "window_s": self.window_s,
            "spool": {
                "pending": self.spool.pending,
                "prepared": self.spool.prepared,
                "claimed": self.spool.claimed,
                "waiting_application": self.spool.waiting_application,
                "applied": self.spool.applied,
                "dead_letter": self.spool.dead_letter,
                "bytes_total": self.spool.bytes_total,
                "oldest_pending_s": self.spool.oldest_pending_s,
                "over_quota": self.spool.over_quota,
                "usage_pct": self.spool.usage_pct,
                "rejected": self.spool.rejected,
                "last_reject_reason": self.spool.last_reject_reason,
            },
        }


def _always_allowed(_context: RecoveryPermissionContext) -> bool:
    return True


def _key(bundle_id: str) -> str:
    return hashlib.sha256(bundle_id.encode("utf-8")).hexdigest()


class RecoveryScheduler:
    """Planificador acotado sobre un ``RecoverySpool`` (sin estado durable extra)."""

    def __init__(
        self,
        spool: RecoverySpool,
        *,
        owner: str | None = None,
        lease_s: float | None = None,
        max_executions_per_window: int | None = 4,
        window_s: float = 60.0,
        permission_fn: Callable[[RecoveryPermissionContext], bool] | None = None,
        max_inflight: int = 1,
        max_bundle_members: int = 8,
        max_member_bytes: int = 4 * 1024 * 1024,
        max_bundle_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        if not isinstance(spool, RecoverySpool):
            raise RecoverySchedulerError("se esperaba RecoverySpool")
        if owner is None:
            owner = f"recovery-scheduler-{os.getpid()}"
        if not isinstance(owner, str) or not owner.strip():
            raise RecoverySchedulerError("owner inválido")
        if "\x00" in owner or any(ord(ch) < 32 for ch in owner):
            raise RecoverySchedulerError("owner inválido")
        lease = spool.default_lease_s if lease_s is None else float(lease_s)
        if lease <= 0:
            raise RecoverySchedulerError("lease_s debe ser > 0")
        if max_executions_per_window is not None:
            if isinstance(max_executions_per_window, bool) or not isinstance(
                max_executions_per_window, int
            ):
                raise RecoverySchedulerError(
                    "max_executions_per_window debe ser entero o None"
                )
            if max_executions_per_window < 0:
                raise RecoverySchedulerError(
                    "max_executions_per_window debe ser >= 0"
                )
        if float(window_s) <= 0:
            raise RecoverySchedulerError("window_s debe ser > 0")
        if permission_fn is not None and not callable(permission_fn):
            raise RecoverySchedulerError("permission_fn debe ser invocable")
        if int(max_inflight) < 0:
            raise RecoverySchedulerError("max_inflight debe ser >= 0")
        for name, value in (
            ("max_bundle_members", max_bundle_members),
            ("max_member_bytes", max_member_bytes),
            ("max_bundle_bytes", max_bundle_bytes),
        ):
            if int(value) < 1:
                raise RecoverySchedulerError(f"{name} debe ser >= 1")

        self.spool = spool
        self.owner = owner
        self.lease_s = lease
        self.max_executions_per_window = max_executions_per_window
        self.window_s = float(window_s)
        self.permission_fn = permission_fn or _always_allowed
        self.max_inflight = int(max_inflight)
        self.max_bundle_members = int(max_bundle_members)
        self.max_member_bytes = int(max_member_bytes)
        self.max_bundle_bytes = int(max_bundle_bytes)

        self._budget_ts: list[float] = []
        self._last_camera: str | None = None
        self._dispatched_total = 0
        self._completed_total = 0
        self._dead_lettered_total = 0
        self._deferred_total = 0
        self._rejected_admissions = 0
        self._duplicate_admissions = 0
        self._recovered_claims_total = 0
        self._defer_reasons: dict[str, int] = {}
        self._last_defer_reason = ""

    # -- tiempo / presupuesto -------------------------------------------

    @staticmethod
    def _time(now: float | None) -> float:
        return time.time() if now is None else float(now)

    def _prune_budget(self, now: float) -> None:
        cutoff = now - self.window_s
        if self._budget_ts and self._budget_ts[0] <= cutoff:
            self._budget_ts = [ts for ts in self._budget_ts if ts > cutoff]

    def _budget_used(self, now: float) -> int:
        self._prune_budget(now)
        return len(self._budget_ts)

    def _budget_full(self, now: float) -> bool:
        if self.max_executions_per_window is None:
            return False
        return self._budget_used(now) >= self.max_executions_per_window

    def _record_defer(self, reason: str) -> None:
        self._deferred_total += 1
        self._defer_reasons[reason] = self._defer_reasons.get(reason, 0) + 1
        self._last_defer_reason = reason

    # -- admisión -------------------------------------------------------

    def admit(
        self,
        bundle: RecoveryBundle,
        jpegs: dict[str, bytes],
    ) -> RecoveryAdmission:
        """Admite un bundle pequeño en el spool de forma idempotente y explícita."""
        if not isinstance(bundle, RecoveryBundle):
            return self._reject_admission("", "se esperaba RecoveryBundle")
        bundle_id = bundle.bundle_id
        if len(bundle.members) > self.max_bundle_members:
            return self._reject_admission(
                bundle_id,
                f"bundle_miembros_excedidos:{len(bundle.members)}>{self.max_bundle_members}",
            )
        if not isinstance(jpegs, dict):
            return self._reject_admission(bundle_id, "jpegs_invalidos")
        total = 0
        for member in bundle.members:
            data = jpegs.get(member.member_id)
            if not isinstance(data, (bytes, bytearray)):
                return self._reject_admission(bundle_id, "jpegs_incompletos")
            size = len(data)
            if size > self.max_member_bytes:
                return self._reject_admission(bundle_id, "miembro_bytes_excedido")
            total += size
        if total > self.max_bundle_bytes:
            return self._reject_admission(bundle_id, "bundle_bytes_excedido")
        if set(jpegs.keys()) != {m.member_id for m in bundle.members}:
            return self._reject_admission(bundle_id, "jpegs_incompletos")

        existing = self._read_existing_manifest(bundle_id)
        if existing is not None and existing != bundle:
            return self._reject_admission(
                bundle_id, "bundle_id_duplicado_distinto"
            )

        try:
            path = self.spool.write_bundle(bundle, jpegs)
        except RecoverySpoolError as exc:
            return self._reject_admission(bundle_id, str(exc))
        if path is None:
            reason = self.spool.last_reject_reason or "rechazado_por_spool"
            return self._reject_admission(bundle_id, reason)

        if existing is not None:
            self._duplicate_admissions += 1
            return RecoveryAdmission(
                bundle_id=bundle_id,
                status=ADMISSION_DUPLICATE,
                reason="duplicado",
                path=str(path),
            )
        return RecoveryAdmission(
            bundle_id=bundle_id,
            status=ADMISSION_ADMITTED,
            reason="",
            path=str(path),
        )

    def _reject_admission(self, bundle_id: str, reason: str) -> RecoveryAdmission:
        self._rejected_admissions += 1
        return RecoveryAdmission(
            bundle_id=bundle_id,
            status=ADMISSION_REJECTED,
            reason=reason,
            path=None,
        )

    def _read_existing_manifest(self, bundle_id: str) -> RecoveryBundle | None:
        try:
            return self.spool.read_manifest(bundle_id)
        except RecoverySpoolError:
            return None

    # -- orquestación de despacho --------------------------------------

    def recover_orphans(self, now: float | None = None) -> int:
        """Devuelve al spool claims vencidos o sin metadata válida."""
        t = self._time(now)
        moved = self.spool.recover_orphaned_claims(now=t)
        self._recovered_claims_total += int(moved)
        return int(moved)

    def dispatch_one(
        self,
        *,
        now: float | None = None,
        recover_orphans: bool = True,
    ) -> RecoveryDispatch | None:
        """Despacha como máximo un bundle respetando permiso, cuota y capacidad."""
        t = self._time(now)
        items = self.dispatch_available(
            now=t, limit=1, recover_orphans=recover_orphans
        )
        return items[0] if items else None

    def dispatch_available(
        self,
        *,
        now: float | None = None,
        limit: int | None = None,
        recover_orphans: bool = True,
    ) -> list[RecoveryDispatch]:
        """Despacha bundles disponibles hasta agotar presupuesto/capacidad/permiso."""
        t = self._time(now)
        if limit is not None and limit < 0:
            raise RecoverySchedulerError("limit debe ser >= 0")
        if recover_orphans:
            self.recover_orphans(now=t)
        if limit == 0:
            return []

        candidates = self._ordered_candidates()
        if not candidates:
            return []

        inflight = int(self.spool.stats(now=t).claimed)
        dispatched: list[RecoveryDispatch] = []

        for bundle, _state, created_ts in candidates:
            if limit is not None and len(dispatched) >= limit:
                break
            if self.max_inflight <= 0 or inflight >= self.max_inflight:
                self._record_defer(DEFER_SIN_CAPACIDAD)
                break
            if self._budget_full(t):
                self._record_defer(DEFER_PRESUPUESTO_AGOTADO)
                break

            context = RecoveryPermissionContext(
                bundle_id=bundle.bundle_id,
                owner=self.owner,
                camera_id=bundle.provenance.camera_id,
                instance=bundle.provenance.instance,
                local_id=bundle.provenance.local_id,
                origin_generation=bundle.provenance.origin_generation,
                track_id=bundle.provenance.track_id,
                created_at=created_ts,
                age_s=max(0.0, t - created_ts),
            )
            try:
                allowed = bool(self.permission_fn(context))
            except Exception:
                self._record_defer(DEFER_ERROR_PERMISO)
                continue
            if not allowed:
                # No se reclama: el bundle permanece en el spool.
                self._record_defer(DEFER_SIN_PERMISO)
                continue

            try:
                prepared = self.spool.prepare(bundle.bundle_id)
            except RecoverySpoolError as exc:
                self._quarantine(bundle.bundle_id, exc, owner=None)
                self._record_defer(DEFER_CORRUPTO)
                continue
            if prepared is None:
                # Otro worker lo reclamó/movió entre el listado y prepare().
                self._record_defer(DEFER_RECLAMADO_POR_OTRO)
                continue

            try:
                claimed_dir = self.spool.claim(
                    bundle.bundle_id, self.owner, self.lease_s, now=t
                )
            except RecoverySpoolError as exc:
                if str(exc) == "lock_ocupado":
                    self._record_defer(DEFER_SPOOL_OCUPADO)
                else:
                    self._quarantine(bundle.bundle_id, exc, owner=None)
                    self._record_defer(DEFER_CORRUPTO)
                continue
            if claimed_dir is None:
                self._record_defer(DEFER_RECLAMADO_POR_OTRO)
                continue

            try:
                got_bundle, jpegs = self.spool.read_bundle(bundle.bundle_id)
            except RecoverySpoolError as exc:
                self._quarantine(bundle.bundle_id, exc, owner=self.owner)
                self._record_defer(DEFER_CORRUPTO)
                continue

            self._budget_ts.append(t)
            self._prune_budget(t)
            self._dispatched_total += 1
            self._last_camera = got_bundle.provenance.camera_id
            inflight += 1
            dispatched.append(
                RecoveryDispatch(
                    bundle=got_bundle,
                    bundle_id=got_bundle.bundle_id,
                    owner=self.owner,
                    camera_id=got_bundle.provenance.camera_id,
                    claimed_at=t,
                    lease_expires_at=t + self.lease_s,
                    jpegs=jpegs,
                )
            )

        return dispatched

    def _quarantine(
        self, bundle_id: str, exc: Exception, *, owner: str | None
    ) -> None:
        reason = f"corrupto: {exc}"
        try:
            self.spool.fail(bundle_id, reason, owner=owner)
        except RecoverySpoolError:
            pass

    # -- orden justo determinista --------------------------------------

    def _scan_state(self, state: str) -> list[tuple[RecoveryBundle, str, float]]:
        base = self.spool.root / state
        out: list[tuple[RecoveryBundle, str, float]] = []
        try:
            entries = list(os.scandir(base))
        except OSError:
            return out
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            manifest_path = Path(entry.path) / "manifest.json"
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                bundle = RecoveryBundle.from_dict(raw)
            except Exception:
                continue
            if _key(bundle.bundle_id) != entry.name:
                continue
            try:
                mtime = manifest_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            out.append((bundle, state, mtime))
        return out

    def _ordered_candidates(self) -> list[tuple[RecoveryBundle, str, float]]:
        """Orden justo determinista: round-robin por cámara, antigüedad dentro.

        Cada cámara tiene su cola ordenada por (created_at, bundle_id). Las
        cámaras se ordenan por la antigüedad de su bundle más viejo y el inicio
        rota tras la última cámara despachada, de modo que con capacidad
        limitada ninguna cámara sufre inanición mientras haya hueco.
        """
        entries: list[tuple[RecoveryBundle, str, float]] = []
        seen: set[str] = set()
        for state in ("pending", "prepared"):
            for bundle, st, mtime in self._scan_state(state):
                if bundle.bundle_id in seen:
                    continue
                seen.add(bundle.bundle_id)
                created_ts = bundle.created_at if bundle.created_at > 0 else mtime
                entries.append((bundle, st, created_ts))
        if not entries:
            return []

        by_camera: dict[str, list[tuple[RecoveryBundle, str, float]]] = {}
        for entry in entries:
            camera = entry[0].provenance.camera_id
            by_camera.setdefault(camera, []).append(entry)
        for camera in by_camera:
            by_camera[camera].sort(key=lambda item: (item[2], item[0].bundle_id))

        cameras = sorted(
            by_camera.keys(),
            key=lambda cam: (by_camera[cam][0][2], cam),
        )
        if self._last_camera in by_camera and len(cameras) > 1:
            idx = cameras.index(self._last_camera)
            cameras = cameras[idx + 1 :] + cameras[: idx + 1]

        queues = {
            cam: collections.deque(by_camera[cam]) for cam in by_camera
        }
        ordered: list[tuple[RecoveryBundle, str, float]] = []
        while True:
            progressed = False
            for cam in cameras:
                queue = queues[cam]
                if queue:
                    ordered.append(queue.popleft())
                    progressed = True
            if not progressed:
                break
        return ordered

    # -- cierre ---------------------------------------------------------

    def _resolve_claim(
        self,
        claim: RecoveryDispatch | str,
        owner: str | None,
    ) -> tuple[str, str]:
        if isinstance(claim, RecoveryDispatch):
            bundle_id = claim.bundle_id
            resolved_owner = owner if owner is not None else claim.owner
        elif isinstance(claim, str):
            bundle_id = claim
            resolved_owner = owner if owner is not None else self.owner
        else:
            raise RecoverySchedulerError("se esperaba RecoveryDispatch o bundle_id")
        return bundle_id, resolved_owner

    def complete(
        self,
        claim: RecoveryDispatch | str,
        *,
        outcome: RecoveryOutcome | None = None,
        owner: str | None = None,
        now: float | None = None,
    ) -> Path | None:
        """Confirma el consumo del bundle (``applied``), idempotente."""
        bundle_id, resolved_owner = self._resolve_claim(claim, owner)
        path = self.spool.complete(
            bundle_id,
            owner=resolved_owner,
            outcome=outcome,
            now=now,
        )
        if path is not None:
            self._completed_total += 1
        return path

    def dead_letter(
        self,
        claim: RecoveryDispatch | str,
        reason: str,
        *,
        owner: str | None = None,
    ) -> Path | None:
        """Envía el bundle a ``dead_letter`` con causa visible."""
        bundle_id, resolved_owner = self._resolve_claim(claim, owner)
        path = self.spool.fail(bundle_id, reason, owner=resolved_owner)
        if path is not None:
            self._dead_lettered_total += 1
        return path

    # -- métricas -------------------------------------------------------

    def stats(self, now: float | None = None) -> RecoverySchedulerStats:
        t = self._time(now)
        spool_stats = self.spool.stats(now=t)
        used = self._budget_used(t)
        if self.max_executions_per_window is None:
            remaining: int | None = None
        else:
            remaining = max(0, self.max_executions_per_window - used)
        return RecoverySchedulerStats(
            spool=spool_stats,
            inflight=spool_stats.claimed,
            dispatched_total=self._dispatched_total,
            completed_total=self._completed_total,
            dead_lettered_total=self._dead_lettered_total,
            deferred_total=self._deferred_total,
            rejected_admissions=self._rejected_admissions,
            duplicate_admissions=self._duplicate_admissions,
            recovered_claims_total=self._recovered_claims_total,
            defer_reasons=dict(self._defer_reasons),
            last_defer_reason=self._last_defer_reason,
            budget_limit=self.max_executions_per_window,
            budget_used=used,
            budget_remaining=remaining,
            window_s=self.window_s,
        )
