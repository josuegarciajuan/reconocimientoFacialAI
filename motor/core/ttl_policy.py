"""Politica de TTL: utilidad inmediata vs vigencia de evidencia (V4.4 U05.02).

Se distinguen dos dominios que NO deben confundirse:

1. UTILIDAD INMEDIATA DE UNA IMAGEN (dominio "inmediatez"): cuanto tiempo una
   observacion/candidato sigue siendo util para una decision en directo
   (sesiones de identidad, memoria de camara, pista, candidato sin identidad,
   material de rescate). Caducar aqui NO significa perder evidencia: la
   evidencia ya preservada vive en otro dominio.

2. VIGENCIA DE UNA EVIDENCIA YA PRESERVADA (dominio "evidencia"): cuanto tiempo
   se conserva la evidencia ya publicada/guardada (fotos, clips, ledger). Su
   caducidad retira almacenamiento, no una decision pendiente.

Ademas: una operacion HISTORICA (retro/diferida) no debe modificar el orden ni
el estado temporal de una operacion EN DIRECTO. El orden temporal en directo se
protege con reloj monotono/guardas de ts (p. ej. `_remember_cam` no retrocede).

Este modulo solo documenta/clasifica; no cambia ningun valor por si mismo.
"""
from __future__ import annotations

# Campo de config -> dominio. Cualquier TTL no listado se considera "inmediato"
# hasta documentarlo, para no relajar por error la conservacion de evidencia.
DOMINIOS = {
    # --- utilidad inmediata ---
    "identity_session_ttl_s": "inmediatez",
    "identity_track_max_age_s": "inmediatez",
    "identity_cam_memory_ttl_s": "inmediatez",
    "identity_candidate_ttl_s": "inmediatez",
    "rescue_max_age_s": "inmediatez",
    "hq_assist_max_age_s": "inmediatez",
    "apariencia_max_age_s": "inmediatez",
    # --- vigencia de evidencia conservada ---
    "evidence_retention_s": "evidencia",
    "torso_ttl_days": "evidencia",
    "template_bank_max_age_d": "evidencia",
}


def dominio_de(campo: str) -> str:
    return DOMINIOS.get(str(campo), "inmediatez")


def clasificar_ttl(cfg) -> dict:
    """Devuelve {campo: {valor, dominio}} para los TTL conocidos de `cfg`."""
    out = {}
    for campo, dom in DOMINIOS.items():
        if hasattr(cfg, campo):
            out[campo] = {"valor": getattr(cfg, campo), "dominio": dom}
    return out
