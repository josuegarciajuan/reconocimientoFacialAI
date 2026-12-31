"""Puerta de NACIMIENTO (birth gate) — 2026-12-10.

Ninguna vía puede crear una ficha de identidad sin pasar por aquí. La puerta
aplica TODOS los checks de evidencia y devuelve una decisión EXPLÍCITA:

  - `allow`     : nace como ficha (definitiva o tentativa si se agotó el plazo);
  - `pending`   : todavía no hay evidencia suficiente → se reevalúa en cada pase;
  - `tentative` : se agotó `RF_BIRTH_MAX_DEFER_S` → nace TENTATIVA (auto-fusión
                  posterior), nunca definitiva por falta de evidencia.

Checks (independientes, todos auditados):
  1. Calidad      : nitidez, lado, det_score y faceness (norma del embedding).
  2. Candidatos   : la observación ya se comparó contra galería ∪ evidencia; si
                    un candidato tiene cara buena incompatible, no se fusiona.
  3. Pose         : sin frontal → mínimo de observaciones, poses y segundos.
  4. Torso        : si hay descriptor fresco, solo APOYA; nunca basta solo.
  5. Continuidad  : la resuelve el llamador (asignar/fusionar, no crear).
  6. Contradicción: cara buena de un candidato que no cuadra → no fusionar.
  7. Silueta      : NUNCA veta un nacimiento (`RF_BIRTH_SIL_VETO=0`).

La auditoría (`birth_gate_audit.jsonl`) es best-effort: un fallo de disco no
puede tumbar el stream, pero cada alta intenta registrarse.
"""
from __future__ import annotations

import dataclasses
import json
import os
import time


ALLOW = "allow"
PENDING = "pending"
TENTATIVE = "tentative"
DENY = "deny"

POSE_FRONTAL = "f"
POSE_OBLIQUE = "m45"
POSE_PROFILE = "pi"


def _pose_class(obs, cfg) -> str:
    """Copia estable de `identity_service.pose_class` (evita import circular)."""
    if not bool(getattr(cfg, "identity_pose_gate", True)):
        return POSE_FRONTAL
    yaw = float(getattr(obs, "yaw", 0.0) or 0.0)
    pitch = float(getattr(obs, "pitch", 0.0) or 0.0)
    if yaw != yaw or pitch != pitch:
        return POSE_PROFILE
    birth = float(getattr(cfg, "identity_birth_max_yaw", 35.0))
    match = float(getattr(cfg, "identity_match_max_yaw", 60.0))
    max_pitch = float(getattr(cfg, "identity_max_pitch", 30.0))
    label = getattr(obs, "pose", None)
    if label in ("pi", "pd"):
        return POSE_PROFILE
    if abs(yaw) > match:
        return POSE_PROFILE
    if abs(yaw) <= birth and abs(pitch) <= max_pitch:
        return POSE_FRONTAL
    return POSE_OBLIQUE


@dataclasses.dataclass
class BirthGateResult:
    decision: str
    reason: str
    checks: dict
    age_s: float = 0.0
    pose_count: int = 0
    frontal: int = 0

    @property
    def allow(self) -> bool:
        return self.decision in (ALLOW, TENTATIVE)

    @property
    def tentative(self) -> bool:
        return self.decision == TENTATIVE


def _check_quality(rep, cfg) -> tuple[bool, str]:
    if float(rep.sharpness) < float(cfg.identity_min_sharpness):
        return False, "nitidez"
    if float(rep.face_side) < float(cfg.identity_min_face_side):
        return False, "lado"
    if float(rep.det_score) < float(cfg.identity_min_det_score):
        return False, "det_score"
    min_norm = float(getattr(cfg, "identity_min_emb_norm", 0.0) or 0.0)
    norm = getattr(rep, "emb_norm", None)
    if min_norm > 0 and norm is not None:
        try:
            if float(norm) < min_norm:
                return False, "faceness"
        except (TypeError, ValueError):
            pass
    return True, ""


def _poses(observations, cfg) -> int:
    """Nº de poses distintas (clase de pose) observadas."""
    labels = set()
    for o in observations:
        try:
            labels.add(_pose_class(o, cfg))
        except Exception:  # noqa: BLE001
            continue
    return len(labels)


def _frontal(observations, cfg) -> int:
    n = 0
    for o in observations:
        try:
            if _pose_class(o, cfg) == "f":
                n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def birth_gate(*, observations, rep,
               cfg, age_s: float = 0.0, path: str = "normal",
               profile_only: bool = False,
               candidate_scores: dict | None = None,
               candidate_good_face_incompatible: bool = False,
               torso_fresh: bool = False,
               sil_score: float | None = None,
               now: float | None = None) -> BirthGateResult:
    """Evalúa la puerta de nacimiento. Nunca lanza."""
    now = time.time() if now is None else float(now)
    obs = list(observations or [])
    rep = rep or (max(obs, key=lambda o: o.quality_rank()) if obs else None)
    checks: dict = {"path": path}
    if rep is None:
        return BirthGateResult(DENY, "sin_observacion", checks)

    ok_q, why_q = _check_quality(rep, cfg)
    checks["calidad"] = ok_q
    if not ok_q:
        checks["motivo_calidad"] = why_q
        return BirthGateResult(DENY, why_q, checks, age_s=age_s)

    # V4.12: tamaño REAL en el stream analizado. El lado equivalente del
    # principal (x escala) no añade información: una cara de 20 px en el
    # substream no debe crear una ficha aunque se muestre como 54 px.
    try:
        stream_side = float(getattr(rep, "face_side_stream", 0.0) or 0.0)
    except (TypeError, ValueError):
        stream_side = 0.0
    min_stream = float(getattr(cfg, "identity_birth_min_stream_side", 0.0)
                       or 0.0)
    if stream_side > 0.0:
        checks["lado_stream"] = round(stream_side, 1)
    # V4.12: una observación del PRINCIPAL (HQ) sí puede crear aunque el
    # substream no: es la cara de buena calidad la que debe decidir el alta.
    if (not profile_only and stream_side > 0.0 and min_stream > 0.0
            and stream_side < min_stream
            and not bool(getattr(rep, "from_hq", False))):
        return BirthGateResult(DENY, "cara_pequena_stream", checks,
                               age_s=age_s)

    if not bool(getattr(cfg, "birth_gate", True)):
        checks["gate"] = "off"
        return BirthGateResult(ALLOW, "gate_off", checks, age_s=age_s)

    n_obs = len(obs)
    poses = _poses(obs, cfg)
    frontal = _frontal(obs, cfg)
    track_s = max(0.0, float(age_s))
    checks.update({"obs": n_obs, "poses": poses, "frontal": frontal,
                   "track_s": round(track_s, 2)})
    # Diagnóstico de calidad (2026-12-11): se audita SIEMPRE para poder
    # recalibrar `birth_min_quality_grad` con datos nuevos sin volver a medir
    # a mano. No cambia ninguna decisión por sí mismo.
    try:
        checks["nitidez"] = round(float(rep.sharpness), 1)
    except (TypeError, ValueError):
        pass
    if getattr(rep, "sharpness_norm", None) is not None:
        checks["nitidez_norm"] = round(float(rep.sharpness_norm), 1)
    grad = getattr(rep, "gradient", None)
    if grad is not None:
        checks["grad"] = round(float(grad), 1)
    checks["lado"] = round(float(getattr(rep, "face_side", 0.0) or 0.0), 1)
    checks["det_score"] = round(float(getattr(rep, "det_score", 0.0) or 0.0), 3)

    # 5/6) Continuidad y contradicción las resuelve el llamador; un candidato
    # con cara buena incompatible JAMÁS se fusiona ni se usa para nacer.
    checks["contradiccion"] = bool(candidate_good_face_incompatible)
    if candidate_good_face_incompatible:
        return BirthGateResult(DENY, "contradiccion_cara_buena", checks,
                               age_s=age_s, pose_count=poses, frontal=frontal)

    # 3) Pose: frontal o evidencia multi-pose/tiempo suficiente.
    require_frontal = bool(getattr(cfg, "birth_require_frontal", True))
    min_obs = max(1, int(getattr(cfg, "birth_min_obs", 3)))
    min_poses = max(1, int(getattr(cfg, "birth_min_poses", 2)))
    min_track = float(getattr(cfg, "birth_min_track_s", 3.0))
    pose_ok = True
    if profile_only:
        # Un perfil coherente puede nacer `perfil_only` (sin encoding de cara)
        # pero NUNCA con evidencia aislada: mismas exigencias de observaciones
        # y segundos de pista.
        pose_ok = (n_obs >= min_obs and track_s >= min_track)
    elif require_frontal and frontal == 0:
        pose_ok = (n_obs >= min_obs and poses >= min_poses
                   and track_s >= min_track)

    # 3b) Calidad con UNA SOLA observación (2026-12-11). Medido en la captura
    #     del 2026-12-10/11: de 9 nacimientos por la vía normal con `obs=1`,
    #     5 acabaron duplicados (fichas 4 y 21, y 11/13/22 que se fusionaron
    #     solas). En 4 y 21 la puerta dio `allow` porque el Laplaciano en bruto
    #     se infla con los bloques de compresión HEVC y no había ninguna otra
    #     evidencia que esperar. Con una única foto mala NO se crea identidad:
    #     queda `pending` hasta que llegue una observación mejor; si no llega,
    #     el tope `birth_max_defer_s` la hace nacer `tentative` (auto-fusionable),
    #     así que nadie se pierde.
    low_quality_single = False
    min_grad = float(getattr(cfg, "birth_min_quality_grad", 0.0) or 0.0)
    if (min_grad > 0.0 and n_obs == 1 and not profile_only
            and grad is not None and float(grad) < min_grad):
        low_quality_single = True
        checks["calidad_una_obs"] = False
        if pose_ok:
            pose_ok = False
    checks["pose_ok"] = pose_ok

    # 4) Torso: apoyo, nunca suficiente solo.
    checks["torso_apoyo"] = bool(torso_fresh
                                 and getattr(cfg, "birth_torso_support", True))
    # 7) Silueta: nunca veta el nacimiento.
    if sil_score is not None:
        checks["sil"] = round(float(sil_score), 3)
    checks["sil_veto"] = bool(getattr(cfg, "birth_sil_veto", False))

    # 2) Candidatos: si la cara ya casa con una ficha (match) no debe nacer;
    # este check se delega en la decisión previa, pero si el llamador pasa
    # scores y el top supera el ancla, se marca para reevaluar.
    if candidate_scores and bool(getattr(cfg, "birth_use_evidence", True)):
        try:
            top = max(float(v) for v in candidate_scores.values())
        except (TypeError, ValueError):
            top = 0.0
        checks["mejor_candidato"] = round(top, 3)
        face_min = float(getattr(cfg, "combined_face_min", 0.30))
        if top >= face_min and not pose_ok:
            # Hay una cara plausible pero la pose/evidencia no permite decidir:
            # NO se fusiona a ciegas y NO se crea todavía.
            return BirthGateResult(PENDING, "candidato_sin_pose", checks,
                                   age_s=age_s, pose_count=poses, frontal=frontal)
        # Con un candidato plausible NO basta una frontal aislada: la puerta
        # exime de `birth_min_obs`/`birth_min_track_s` cuando hay frontal, así
        # que 641 de 835 altas de producción se hacían con una sola observación
        # y acababan duplicadas (207 tentativas activas, 176 con 1-2
        # avistamientos). Si hay candidato, se exige la evidencia mínima ya
        # configurada; pasado `birth_max_defer_s` nace TENTATIVA (auto-fusionable).
        floor = float(getattr(cfg, "birth_candidate_floor", 0.20) or 0.0)
        if pose_ok and floor > 0.0 and top >= floor:
            if n_obs < min_obs or track_s < min_track:
                tope = float(getattr(cfg, "birth_max_defer_s", 900.0))
                if track_s >= tope:
                    checks["decision"] = TENTATIVE
                    return BirthGateResult(TENTATIVE, "candidato_tope_diferido",
                                           checks, age_s=age_s,
                                           pose_count=poses, frontal=frontal)
                return BirthGateResult(
                    PENDING, "candidato_evidencia_insuficiente", checks,
                    age_s=age_s, pose_count=poses, frontal=frontal)

    if pose_ok:
        checks["decision"] = ALLOW
        return BirthGateResult(ALLOW, "checks_ok", checks, age_s=age_s,
                               pose_count=poses, frontal=frontal)

    # Sin evidencia suficiente: pending hasta el tope; luego tentativa.
    # `birth_pending_s` (10 min) es la espera NORMAL: se reevalúa en cada pase
    # y se registra que ya pasó el plazo cómodo; `birth_max_defer_s` (15 min)
    # es el tope duro tras el cual nace TENTATIVA (auto-fusión posterior).
    pending_s = float(getattr(cfg, "birth_pending_s", 600.0))
    max_defer = float(getattr(cfg, "birth_max_defer_s", 900.0))
    if track_s >= max_defer:
        checks["decision"] = TENTATIVE
        return BirthGateResult(TENTATIVE, "tope_diferido", checks, age_s=age_s,
                               pose_count=poses, frontal=frontal)
    checks["decision"] = PENDING
    if low_quality_single:
        reason = "calidad_insuficiente_una_obs"
    else:
        reason = ("pending_plazo_normal_cumplido" if track_s >= pending_s
                  else "evidencia_insuficiente")
    return BirthGateResult(PENDING, reason, checks, age_s=age_s,
                           pose_count=poses, frontal=frontal)


def audit_path(ruta: str, local_id: int | str = 1) -> str:
    return os.path.join(str(ruta), "motor", "stream_published",
                        f"birth_gate_audit_{local_id}.jsonl")


def audit_birth(ruta: str, local_id: int | str, *, camera_id: str,
                path: str, decision: str, reason: str, checks: dict,
                person: str | None = None, flags: dict | None = None,
                extra: dict | None = None) -> None:
    """Registra un nacimiento/intento. Best-effort: nunca lanza."""
    try:
        entry = {"ts": time.time(), "camera_id": str(camera_id or ""),
                 "path": path, "decision": decision, "reason": reason,
                 "person": person, "checks": checks,
                 "flags": flags or {}}
        if extra:
            entry.update(extra)
        p = audit_path(ruta, local_id)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — instrumentar no puede romper el stream
        return


def current_flags(cfg) -> dict:
    return {
        "RF_BIRTH_GATE": int(bool(getattr(cfg, "birth_gate", True))),
        "RF_BIRTH_REQUIRE_FRONTAL": int(bool(getattr(cfg, "birth_require_frontal", True))),
        "RF_BIRTH_MIN_OBS": int(getattr(cfg, "birth_min_obs", 3)),
        "RF_BIRTH_MIN_POSES": int(getattr(cfg, "birth_min_poses", 2)),
        "RF_BIRTH_MIN_TRACK_S": float(getattr(cfg, "birth_min_track_s", 3.0)),
        "RF_BIRTH_PENDING_S": float(getattr(cfg, "birth_pending_s", 600.0)),
        "RF_BIRTH_MAX_DEFER_S": float(getattr(cfg, "birth_max_defer_s", 900.0)),
        "RF_BIRTH_USE_EVIDENCE": int(bool(getattr(cfg, "birth_use_evidence", True))),
        "RF_BIRTH_TORSO_SUPPORT": int(bool(getattr(cfg, "birth_torso_support", True))),
        "RF_BIRTH_SIL_VETO": int(bool(getattr(cfg, "birth_sil_veto", False))),
        "RF_BIRTH_MIN_QUALITY_GRAD": float(getattr(cfg, "birth_min_quality_grad", 0.0)),
    }
