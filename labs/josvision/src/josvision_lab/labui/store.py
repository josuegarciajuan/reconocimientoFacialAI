"""Persistencia del catálogo visual, gates, intentos y decisiones humanas.

El estado vive fuera de Git (por defecto bajo ``out_root``). Las aprobaciones
siempre son manuales; marcar un gate como preparado no aprueba sus tarjetas.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone

from .catalog import CARDS, GATES, card_map, cards_by_gate, public_card, public_gates

try:  # import relativo al paquete cuando se usa como ``josvision_lab.labui.store``
    from ..realtime import (
        _finite, validate_lat01_attempt, validate_physical_calibration,
    )
except ImportError:  # pragma: no cover - import directo raro
    from josvision_lab.realtime import (
        _finite, validate_lat01_attempt, validate_physical_calibration,
    )

SCHEMA = "josvision.lab-state/1"
STATE_FILENAME = "lab-state.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


class LabError(Exception):
    """Error de dominio con código estable para la API."""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class LabStore:
    def __init__(self, state_path: str, runtime=None):
        self.state_path = os.path.abspath(state_path)
        self.runtime = runtime
        self._lock = threading.RLock()
        self._state = self._load()
        self._loaded_stamp = self._stamp()

    def _stamp(self):
        try:
            st = os.stat(self.state_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _reload_if_changed(self):
        """El CLI ``labui-state`` y el servidor comparten el fichero de estado: si
        otro proceso lo cambió, se relee antes de operar para no pisar el cambio."""
        stamp = self._stamp()
        if stamp != self._loaded_stamp:
            self._state = self._load()
            self._loaded_stamp = stamp

    # ------------------------------------------------------------------ carga
    def _empty(self) -> dict:
        return {
            "schema": SCHEMA,
            "created_at": _now_iso(),
            "gates": {},
            "attempts": [],
            "decisions": [],
            "invalidations": {},
            "calibrations": [],
            "calibration_attempts": [],
        }

    def _load(self) -> dict:
        if not os.path.exists(self.state_path):
            return self._empty()
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise LabError("STATE_INVALID", f"No se puede leer el estado del laboratorio: {exc}", 500)
        if data.get("schema") != SCHEMA:
            raise LabError("STATE_SCHEMA", "Versión de estado del laboratorio no soportada", 500)
        for key in ("gates", "attempts", "decisions", "invalidations",
                    "calibrations", "calibration_attempts"):
            data.setdefault(key, {} if key in ("gates", "invalidations") else [])
        if not isinstance(data.get("calibrations"), list):
            data["calibrations"] = []
        if not isinstance(data.get("calibration_attempts"), list):
            data["calibration_attempts"] = []
        return data

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        tmp = f"{self.state_path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._state, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)
        self._loaded_stamp = self._stamp()

    # ------------------------------------------------------------ utilidades
    @staticmethod
    def _gate_order() -> list[str]:
        return [g["id"] for g in GATES]

    @staticmethod
    def _gate_def(gate_id: str) -> dict:
        for gate in GATES:
            if gate["id"] == gate_id:
                return gate
        raise LabError("GATE_UNKNOWN", f"Gate desconocido: {gate_id}", 404)

    @staticmethod
    def _card_def(card_id: str) -> dict:
        card = card_map().get(card_id)
        if card is None:
            raise LabError("CARD_UNKNOWN", f"Tarjeta desconocida: {card_id}", 404)
        return card

    def _readiness(self, gate_id: str) -> dict | None:
        return self._state["gates"].get(gate_id)

    def _attempts_for(self, card_id: str, ready_id: str | None = None) -> list[dict]:
        rows = [a for a in self._state["attempts"] if a["card_id"] == card_id]
        if ready_id is not None:
            rows = [a for a in rows if a.get("ready_id") == ready_id]
        return rows

    def _decision_for_attempt(self, attempt_id: str) -> dict | None:
        rows = [d for d in self._state["decisions"] if d.get("attempt_id") == attempt_id]
        return rows[-1] if rows else None

    def _invalidated_at(self, card_id: str) -> str | None:
        return self._state["invalidations"].get(card_id)

    def _card_state_in_gate(self, card: dict, gate_ready: dict | None) -> tuple[str, dict | None, dict | None]:
        """Devuelve estado, intento vigente y decisión vigente de una tarjeta."""
        if gate_ready is None:
            return "planificada", None, None
        ready_id = gate_ready["ready_id"]
        attempts = self._attempts_for(card["id"], ready_id)
        attempt = attempts[-1] if attempts else None
        if attempt is None:
            return "lista_para_probar", None, None
        decision = self._decision_for_attempt(attempt["id"])
        if decision is None:
            return "en_revision", attempt, None
        inval = self._invalidated_at(card["id"])
        if inval and inval > decision.get("created_at", ""):
            return "obsoleta", attempt, decision
        if decision["decision"] == "accepted":
            return "superada", attempt, decision
        return "fallida", attempt, decision

    def _snapshot(self) -> dict:
        """Calcula gates y tarjetas sin mutar el estado."""
        gates_out = []
        gate_status: dict[str, str] = {}
        card_out: dict[str, dict] = {}
        previous_accepted = True

        for gate in GATES:
            gid = gate["id"]
            if gate.get("technical"):
                status = "accepted" if previous_accepted else "pending"
                gate_status[gid] = status
                gates_out.append({"id": gid, "title": gate["title"], "technical": True,
                                  "summary": gate["summary"], "blocking": True,
                                  "status": status, "cards": [], "revision": None,
                                  "ready_at": None, "checks": []})
                continue

            ready = self._readiness(gid)
            cards = cards_by_gate(gid)
            states = {}
            for card in cards:
                st, attempt, decision = self._card_state_in_gate(card, ready)
                states[card["id"]] = st
                card_out[card["id"]] = {
                    **public_card(card),
                    "status": st,
                    "attempt": attempt,
                    "decision": decision,
                    "ready_id": ready["ready_id"] if ready else None,
                }

            if ready is None:
                status = "pending"
            else:
                values = list(states.values())
                if any(v == "fallida" for v in values):
                    status = "failed"
                elif values and all(v == "superada" for v in values):
                    status = "accepted"
                elif any(v in ("en_revision", "obsoleta") for v in values) or any(
                        v == "superada" for v in values):
                    status = "waiting_approval"
                else:
                    status = "ready"

            gate_status[gid] = status
            gates_out.append({
                "id": gid, "title": gate["title"], "summary": gate["summary"],
                "technical": False, "blocking": True, "status": status,
                "cards": [c["id"] for c in cards],
                "ready_id": ready.get("ready_id") if ready else None,
                "revision": ready.get("revision") if ready else None,
                "fingerprint": ready.get("fingerprint") if ready else None,
                "components": ready.get("components") if ready else None,
                "renewed_from": ready.get("renewed_from") if ready else None,
                "renewal_reason": ready.get("renewal_reason") if ready else None,
                "history_count": len(ready.get("history") or []) if ready else 0,
                "ready_at": ready.get("ready_at") if ready else None,
                "checks": ready.get("checks", []) if ready else [],
                "notes": ready.get("notes", "") if ready else "",
            })
            previous_accepted = previous_accepted and status == "accepted"

        # La primera tarjeta de un gate posterior al actual queda visiblemente bloqueada.
        current = next((g for g in gates_out
                        if not g.get("technical") and g["status"] != "accepted"), None)
        current_id = current["id"] if current else None
        if current_id:
            order = self._gate_order()
            cur_idx = order.index(current_id)
            for card in CARDS:
                g_idx = order.index(card["gate"])
                if g_idx > cur_idx and card_out[card["id"]]["status"] == "planificada":
                    card_out[card["id"]]["status"] = "bloqueada"
                elif g_idx < cur_idx and card_out[card["id"]]["status"] == "planificada":
                    card_out[card["id"]]["status"] = "obsoleta"

        ordered_cards = [card_out[c["id"]] for c in CARDS]
        global_blocked = any(g["status"] == "failed" for g in gates_out)
        failure = None
        for card in ordered_cards:
            if card["status"] == "fallida" and card["gate"] == current_id:
                failure = {"card_id": card["id"], "title": card["title"],
                           "note": (card.get("decision") or {}).get("note", "")}
                break
        return {
            "schema": "josvision.lab-status/1",
            "catalog_schema": "josvision.lab-catalog/1",
            "cards": ordered_cards,
            "gates": gates_out,
            "current_gate": current_id,
            "global_blocked": global_blocked,
            "failure": failure,
            "attempts": list(reversed(self._state["attempts"][-80:])),
            "decisions": list(reversed(self._state["decisions"][-80:])),
            "calibration_attempts": list(
                reversed((self._state.get("calibration_attempts") or [])[-100:])),
            "catalog_counts": {
                "cards": len(CARDS),
                "gates": len([g for g in GATES if not g.get("technical")]),
            },
            "definitions": {
                "cards": [public_card(c) for c in CARDS],
                "gates": public_gates(),
            },
        }

    # ------------------------------------------------------------- consulta
    def status(self, env: dict | None = None) -> dict:
        with self._lock:
            self._reload_if_changed()
            data = self._snapshot()
            data["env"] = env or {}
            return data

    def card(self, card_id: str) -> dict:
        with self._lock:
            self._reload_if_changed()
            snap = self._snapshot()
            for card in snap["cards"]:
                if card["id"] == card_id:
                    return card
            raise LabError("CARD_UNKNOWN", f"Tarjeta desconocida: {card_id}", 404)

    # ---------------------------------------------------------- mutaciones
    def gate_ready(self, gate_id: str, *, revision: str, checks: list | None = None,
                   notes: str = "", actor: str = "opencode") -> dict:
        with self._lock:
            self._reload_if_changed()
            gate = self._gate_def(gate_id)
            if gate.get("technical"):
                raise LabError("GATE_TECHNICAL", "Un gate técnico no se activa desde el catálogo")
            snap = self._snapshot()
            if snap["current_gate"] != gate_id:
                raise LabError(
                    "GATE_NOT_CURRENT",
                    f"Solo puede prepararse el gate actual ({snap['current_gate']}); "
                    f"recibido {gate_id}",
                )
            current = next(g for g in snap["gates"] if g["id"] == gate_id)
            if current["status"] == "accepted":
                raise LabError("GATE_ACCEPTED", "El gate ya está superado")
            previous = self._readiness(gate_id)
            if current["status"] == "failed":
                if not revision:
                    raise LabError("REVISION_REQUIRED", "Se requiere revisión tras un rechazo")
                if previous and previous.get("revision") == revision:
                    raise LabError("REVISION_UNCHANGED",
                                   "Tras un rechazo debe existir una revisión nueva que probar")
            elif current["status"] in ("ready", "waiting_approval"):
                raise LabError("GATE_ALREADY_READY",
                               "El gate ya está habilitado; completa o repite los intentos actuales")
            ready = {
                "gate_id": gate_id,
                "ready_id": "rdy-" + uuid.uuid4().hex[:12],
                "revision": str(revision or ""),
                "checks": list(checks or []),
                "notes": str(notes or ""),
                "actor": str(actor or "opencode"),
                "ready_at": _now_iso(),
            }
            self._state["gates"][gate_id] = ready
            self._save()
            return ready

    def renew_gate_ready(self, gate_id: str, *, revision: str, checks: list | None = None,
                         notes: str = "", actor: str = "opencode", fingerprint: str = "",
                         components: dict | None = None, reason: str = "") -> dict:
        """Renovacion tecnica AUDITADA de la preparacion de un gate ya listo (COR-08).

        - Conserva el historial completo (``history`` del gate + ``gate_renewals``).
        - No fabrica rechazos ni decisiones humanas: las aprobaciones de gates
          anteriores (p. ej. G1) quedan intactas; las decisiones de intentos de
          esta preparacion siguen en ``decisions`` como historial.
        - La nueva preparacion tiene un ``ready_id`` NUEVO: los intentos de la
          revision anterior NO cuentan como evidencia de la nueva (y la
          validacion de sesion exige revision exacta, por lo que una sesion
          obsoleta no puede aprobar LAT-01).
        - No permite renovar un gate ya superado (G2 sigue bloqueado) ni un gate
          fallido (eso exige un intento nuevo legitimo, no una renovacion).
        """
        with self._lock:
            self._reload_if_changed()
            gate = self._gate_def(gate_id)
            if gate.get("technical"):
                raise LabError("GATE_TECHNICAL", "Un gate técnico no se activa desde el catálogo")
            snap = self._snapshot()
            current = next(g for g in snap["gates"] if g["id"] == gate_id)
            if current["status"] == "accepted":
                raise LabError("GATE_ACCEPTED", "El gate ya está superado; no se renueva")
            if snap["current_gate"] != gate_id:
                raise LabError("GATE_NOT_CURRENT",
                               f"Solo puede renovarse el gate actual ({snap['current_gate']}); "
                               f"recibido {gate_id}")
            if current["status"] == "failed":
                raise LabError("GATE_FAILED",
                               "Un gate fallido exige un intento nuevo legitimo, no una renovación")
            previous = self._readiness(gate_id)
            if previous is None or current["status"] not in ("ready", "waiting_approval"):
                raise LabError("GATE_NOT_READY_TO_RENEW",
                               "Solo se renueva la preparacion tecnica de un gate ya listo")
            revision = str(revision or "").strip()
            fingerprint = str(fingerprint or "").strip()
            reason = str(reason or "").strip()
            checks = list(checks or [])
            if not revision:
                raise LabError("REVISION_REQUIRED", "La renovación exige la revisión vigente")
            if not fingerprint:
                raise LabError("FINGERPRINT_REQUIRED",
                               "La renovación exige el fingerprint reproducible de componentes")
            if not checks:
                raise LabError("CHECKS_REQUIRED", "La renovación exige las comprobaciones superadas")
            if not reason:
                raise LabError("REASON_REQUIRED", "La renovación debe justificarse (motivo auditado)")
            old_rev = str(previous.get("revision") or "")
            old_fp = str(previous.get("fingerprint") or "")
            if revision == old_rev and fingerprint == old_fp:
                raise LabError("RENEWAL_UNCHANGED",
                               "La revisión y el fingerprint ya coinciden con la preparación vigente")
            history = list(previous.get("history") or [])
            history.append({
                "replaced_at": _now_iso(),
                "ready_id": previous.get("ready_id"),
                "revision": old_rev,
                "fingerprint": old_fp,
                "checks": list(previous.get("checks") or []),
                "notes": previous.get("notes") or "",
                "ready_at": previous.get("ready_at"),
                "replaced_by_actor": str(actor),
                "renewal_reason": reason,
            })
            ready = {
                "gate_id": gate_id,
                "ready_id": "rdy-" + uuid.uuid4().hex[:12],
                "revision": revision,
                "fingerprint": fingerprint,
                "components": dict(components or {}),
                "checks": checks,
                "notes": str(notes or ""),
                "actor": str(actor or "opencode"),
                "ready_at": _now_iso(),
                "renewed_from": previous.get("ready_id"),
                "renewal_reason": reason,
                "history": history,
            }
            self._state["gates"][gate_id] = ready
            self._state.setdefault("gate_renewals", []).append({
                "gate_id": gate_id, "at": _now_iso(), "actor": str(actor),
                "previous_ready_id": previous.get("ready_id"),
                "previous_revision": old_rev, "previous_fingerprint": old_fp,
                "revision": revision, "fingerprint": fingerprint,
                "checks": checks, "reason": reason,
            })
            self._save()
            return ready

    @staticmethod
    def _normalize_camera(camera) -> dict | None:
        """Referencia visible de la cámara usada en un intento (sin URL ni secreto)."""
        if camera is None:
            return None
        if not isinstance(camera, dict):
            raise LabError("CAMERA_INVALID", "La cámara del intento debe ser un objeto", 400)
        source = str(camera.get("source") or "").strip()
        instance = str(camera.get("instance") or "").strip()
        cam_id = str(camera.get("id") or "").strip()
        name = str(camera.get("name") or "").strip()
        if not source or not cam_id or not name:
            raise LabError("CAMERA_INVALID", "La cámara del intento requiere instancia, id y nombre", 400)
        return {"source": source, "instance": instance or source, "id": cam_id, "name": name}

    def record_attempt(self, card_id: str, *, outcome: str, summary: str = "",
                       evidence: list | None = None, notes: str = "",
                       mode: str = "browser", camera: dict | None = None,
                       runtime_session_id: str | None = None) -> dict:
        if outcome not in ("passed", "failed"):
            raise LabError("OUTCOME_INVALID", "El resultado debe ser passed o failed", 400)
        mode = str(mode or "browser")
        camera_ref = self._normalize_camera(camera)
        if mode == "camera" and camera_ref is None:
            raise LabError("CAMERA_REQUIRED",
                           "Un intento de cámara debe indicar la cámara usada", 400)
        with self._lock:
            self._reload_if_changed()
            card = self._card_def(card_id)
            snap = self._snapshot()
            if snap["current_gate"] != card["gate"]:
                raise LabError("CARD_BLOCKED", "La tarjeta pertenece a un gate que no está activo")
            if snap["global_blocked"]:
                raise LabError("DEVELOPMENT_BLOCKED",
                               "Hay una tarjeta bloqueante rechazada; el desarrollo está detenido")
            gate = next(g for g in snap["gates"] if g["id"] == card["gate"])
            if gate["status"] not in ("ready", "waiting_approval"):
                raise LabError("GATE_NOT_READY", "El gate todavía no está listo para probar")
            current_card = next(c for c in snap["cards"] if c["id"] == card_id)
            if current_card["status"] == "superada":
                raise LabError("CARD_ALREADY_ACCEPTED", "La tarjeta ya está superada")
            ready = self._readiness(card["gate"])
            validation = None
            runtime_summary = None
            if card_id == "LAT-01":
                validation, runtime_summary = self._validate_lat01(
                    outcome=outcome, mode=mode, camera_ref=camera_ref,
                    ready=ready, runtime_session_id=runtime_session_id)
            attempt = {
                "id": "att-" + uuid.uuid4().hex[:12],
                "card_id": card_id,
                "gate_id": card["gate"],
                "ready_id": ready["ready_id"],
                "revision": ready["revision"],
                "outcome": outcome,
                "summary": str(summary or ""),
                "evidence": list(evidence or []),
                "notes": str(notes or ""),
                "mode": mode,
                "camera": camera_ref,
                "created_at": _now_iso(),
            }
            if card_id == "LAT-01":
                attempt["runtime_session_id"] = runtime_session_id
                attempt["runtime"] = runtime_summary
                attempt["validation"] = validation
            self._state["attempts"].append(attempt)
            self._state["attempts"] = self._state["attempts"][-500:]
            self._save()
            return attempt

    # ------------------------------------------------- calibraciones fisicas
    def record_calibration(self, calibration: dict, *, camera: dict, profile: dict,
                           revision: str) -> dict:
        """Valida con ``validate_physical_calibration`` y persiste la calibracion."""
        if not isinstance(calibration, dict):
            raise LabError("CALIBRATION_INVALID", "La calibración debe ser un objeto", 400)
        result = validate_physical_calibration(
            calibration, camera=camera or {}, profile=profile or {},
            expected_revision=str(revision or ""))
        if not result["ok"]:
            raise LabError(
                "CALIBRATION_INVALID",
                "Calibración física inválida: " + ", ".join(result["reasons"]),
                400)
        with self._lock:
            self._reload_if_changed()
            rows = list(self._state.get("calibrations") or [])
            rows.append(dict(calibration))
            self._state["calibrations"] = rows[-100:]
            self._save()
            return dict(calibration)

    def record_calibration_attempt(self, calibration: dict, *, camera: dict,
                                   profile: dict, revision: str, ok: bool,
                                   reasons: list | None = None) -> dict:
        """Persiste SIEMPRE el resumen de una calibracion (aceptada o rechazada).

        Sirve como evidencia de estudio: guarda los percentiles medidos aunque la
        validacion contra el perfil haya rechazado la calibracion.
        """
        cal = calibration if isinstance(calibration, dict) else {}
        row = {
            "at": _now_iso(),
            "ok": bool(ok),
            "reasons": [str(r) for r in (reasons or [])],
            "camera": dict(camera or {}),
            "profile": dict(profile or {}),
            "revision": str(revision or ""),
            "p50_ms": cal.get("p50_ms"),
            "p95_ms": cal.get("p95_ms"),
            "p99_ms": cal.get("p99_ms"),
            "samples": cal.get("samples"),
            "uncertainty_ms": cal.get("uncertainty_ms"),
            "display_refresh_ms": cal.get("display_refresh_ms"),
            "method": cal.get("method"),
        }
        with self._lock:
            self._reload_if_changed()
            rows = list(self._state.get("calibration_attempts") or [])
            rows.append(row)
            self._state["calibration_attempts"] = rows[-100:]
            self._save()
            return dict(row)

    @staticmethod
    def _calibration_matches(cal: dict, *, camera: dict, profile: dict, revision: str) -> bool:
        if not isinstance(cal, dict):
            return False
        cam = camera or {}
        prof = profile or {}
        cal_cam = cal.get("camera") or {}
        if not str(cal_cam.get("id") or "") or not all(
                str(cal_cam.get(k, "")) == str(cam.get(k, ""))
                for k in ("source", "instance", "id")):
            return False
        cal_prof = cal.get("profile") or {}
        if (str(cal_prof.get("id", "")) != str(prof.get("id", ""))
                or str(cal_prof.get("version", "")) != str(prof.get("version", ""))):
            return False
        return str(cal.get("revision", "")) == str(revision or "")

    def latest_calibration(self, *, camera: dict, profile: dict,
                           revision: str) -> dict | None:
        """Calibracion valida mas reciente que coincide en camara, perfil y revision."""
        with self._lock:
            self._reload_if_changed()
            for cal in reversed(self._state.get("calibrations") or []):
                if not self._calibration_matches(
                        cal, camera=camera, profile=profile, revision=revision):
                    continue
                result = validate_physical_calibration(
                    cal, camera=camera or {}, profile=profile or {},
                    expected_revision=str(revision or ""))
                profile_complete = _finite((profile or {}).get("max_p95_ms"))
                if result["ok"] or (
                        not profile_complete
                        and result["reasons"] == ["physical_profile_threshold_unknown"]):
                    return dict(cal)
            return None

    def _validate_lat01(self, *, outcome: str, mode: str, camera_ref: dict | None,
                        ready: dict, runtime_session_id: str | None):
        """Validacion autoritativa de LAT-01 en el servidor (RT-10).

        * Nunca se acepta una fuente sintetica.
        * Las metricas se leen del registro del servidor, no del cliente.
        * Un intento NEGATIVO puede registrarse sin metricas (para documentar fallos).
        * Un intento positivo exige sesion de runtime valida y elegibilidad completa
          (incluida la latencia fisica medida).
        """
        if mode != "camera":
            raise LabError("EVIDENCE_SYNTHETIC",
                           "LAT-01 exige una camara real; el esqueleto sintetico no mide latencia", 400)
        if camera_ref is None:
            raise LabError("CAMERA_REQUIRED", "LAT-01 exige indicar la camara usada", 400)
        if outcome == "failed":
            summary = None
            if runtime_session_id and self.runtime is not None:
                summary = self.runtime.summary(runtime_session_id)
            return ({"eligible": False, "reasons": ["negative_attempt"], "checks": {}},
                    summary)
        if not runtime_session_id:
            raise LabError("RUNTIME_SESSION_REQUIRED",
                           "LAT-01 exige una sesion de runtime creada por el servidor", 400)
        if self.runtime is None:
            raise LabError("RUNTIME_UNAVAILABLE",
                           "El laboratorio no tiene registro de runtime activo", 409)
        record = self.runtime.get(runtime_session_id)
        if record is None:
            raise LabError("RUNTIME_SESSION_UNKNOWN",
                           "La sesion de runtime no existe en este servidor", 404)
        summary = self.runtime.summary(runtime_session_id)
        # Si la sesion no trae su propia calibracion fisica valida, se inyecta (en
        # una COPIA, sin mutar el registro) la calibracion persistida mas reciente
        # que coincida exactamente en camara, perfil y revision.
        own = validate_physical_calibration(
            record.get("physical_latency"), camera=record.get("camera") or {},
            profile=record.get("profile") or {},
            expected_revision=str(record.get("revision") or ""))
        if not own["ok"]:
            inherited = self.latest_calibration(
                camera=record.get("camera") or {},
                profile=record.get("profile") or {},
                revision=str(record.get("revision") or ""))
            if inherited is not None:
                record = dict(record)
                record["physical_latency"] = inherited
        validation = validate_lat01_attempt(record, expected_revision=ready["revision"],
                                            camera_ref=camera_ref)
        return validation, summary

    def decide(self, card_id: str, *, decision: str, note: str = "",
               attempt_id: str | None = None) -> dict:
        if decision not in ("accepted", "rejected"):
            raise LabError("DECISION_INVALID", "La decisión debe ser accepted o rejected", 400)
        with self._lock:
            self._reload_if_changed()
            card = self._card_def(card_id)
            snap = self._snapshot()
            if snap["current_gate"] != card["gate"]:
                raise LabError("CARD_BLOCKED", "La tarjeta pertenece a un gate que no está activo")
            if snap["global_blocked"] and decision == "accepted":
                raise LabError("DEVELOPMENT_BLOCKED",
                               "Hay una tarjeta bloqueante rechazada; el desarrollo está detenido")
            gate = next(g for g in snap["gates"] if g["id"] == card["gate"])
            if gate["status"] not in ("ready", "waiting_approval"):
                raise LabError("GATE_NOT_READY", "No hay un intento vigente que decidir")
            ready = self._readiness(card["gate"])
            attempts = self._attempts_for(card_id, ready["ready_id"])
            if not attempts:
                raise LabError("ATTEMPT_REQUIRED", "Primero debe existir un intento registrado")
            attempt = None
            if attempt_id:
                attempt = next((a for a in attempts if a["id"] == attempt_id), None)
                if attempt is None:
                    raise LabError("ATTEMPT_UNKNOWN", "El intento no pertenece a la revisión vigente")
                if attempts[-1]["id"] != attempt["id"]:
                    raise LabError("ATTEMPT_NOT_LATEST", "Solo puede decidirse sobre el último intento")
            else:
                attempt = attempts[-1]
            if self._decision_for_attempt(attempt["id"]) is not None:
                raise LabError("DECISION_EXISTS", "Ese intento ya tiene una decisión humana")
            if card_id == "LAT-01" and decision == "accepted":
                validation = attempt.get("validation") or {}
                reasons = list(validation.get("reasons") or [])
                eligible = bool(validation.get("eligible"))
                if attempt.get("outcome") != "passed":
                    eligible = False
                    reasons.append("attempt_not_passed")
                if not eligible:
                    raise LabError(
                        "ACCEPTANCE_BLOCKED",
                        "LAT-01 no puede aprobarse: " + ", ".join(reasons or ["sin evidencia"]),
                        409,
                    )
            row = {
                "id": "dec-" + uuid.uuid4().hex[:12],
                "card_id": card_id,
                "gate_id": card["gate"],
                "attempt_id": attempt["id"],
                "ready_id": ready["ready_id"],
                "revision": ready["revision"],
                "decision": decision,
                "note": str(note or ""),
                "actor": "operator",
                "created_at": _now_iso(),
            }
            self._state["decisions"].append(row)
            self._state["decisions"] = self._state["decisions"][-500:]
            self._save()
            return row

    def invalidate_card(self, card_id: str, *, reason: str = "") -> dict:
        with self._lock:
            self._reload_if_changed()
            self._card_def(card_id)
            row = {"at": _now_iso(), "reason": str(reason or "")}
            self._state["invalidations"][card_id] = row["at"]
            self._save()
            return {"card_id": card_id, **row}

    def reset(self) -> None:
        with self._lock:
            self._reload_if_changed()
            self._state = self._empty()
            self._save()


def default_state_path(out_root: str) -> str:
    return os.path.join(out_root, STATE_FILENAME)


__all__ = ["LabStore", "LabError", "default_state_path", "SCHEMA", "STATE_FILENAME"]
