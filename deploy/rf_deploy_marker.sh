#!/usr/bin/env bash
# =============================================================================
# rf_deploy_marker.sh — marcador FUERA DE GIT del ultimo despliegue aplicado.
#
# V4.6 F02/A01: el despliegue no puede depender solo de `git diff OLD..NEW` en
# un checkout que el workflow ya actualizo (OLD == NEW y no se reiniciaba nada;
# ojos seguia ejecutando codigo anterior). Cada instancia registra el SHA
# realmente desplegado y la marca de tiempo del reinicio; si el marcador no
# coincide con `main`, el despliegue reinicia los servicios activos afectados
# aunque OLD == NEW.
#
# Uso (se hace `source`):
#   . deploy/rf_deploy_marker.sh
#   rf_marker_get <rol> <clave>
#   rf_marker_set <rol> <sha> [servicios]
# =============================================================================

RF_MARKER_ROOT="${RF_DEPLOY_MARKER_DIR:-/var/lib/rf-deploy}"

rf_marker_path() {
    printf '%s/%s/last_deploy.txt' "$RF_MARKER_ROOT" "${1:?rol}"
}

rf_marker_get() {
    local rol="$1" clave="$2" f
    f="$(rf_marker_path "$rol")"
    [ -f "$f" ] || return 0
    grep -m1 "^${clave}=" "$f" 2>/dev/null | cut -d= -f2- || true
}

rf_marker_set() {
    local rol="$1" sha="$2" servicios="${3:-}" ts_arg="${4:-}" f dir ts tmp
    f="$(rf_marker_path "$rol")"
    dir="$(dirname "$f")"
    mkdir -p "$dir" 2>/dev/null || true
    # V4.7 B06: ts = instante del reinicio (pre-reinicio si se pasa); el smoke
    # compara el arranque de cada proceso contra el con tolerancia estrecha.
    ts="${ts_arg:-$(date +%s)}"
    tmp="${f}.tmp.$$"
    {
        printf 'sha=%s\n' "$sha"
        printf 'ts=%s\n' "$ts"
        printf 'restart_ts=%s\n' "$ts"
        printf 'ts_iso=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        printf 'services=%s\n' "$servicios"
    } > "$tmp"
    mv -f "$tmp" "$f"
}

# ¿El marcador esta obsoleto respecto al SHA a desplegar? (1=si, 0=no)
rf_deploy_stale() {
    local marker_sha="${1:-}" new_sha="${2:-}"
    if [ -z "$marker_sha" ] || [ "$marker_sha" != "$new_sha" ]; then
        echo 1
    else
        echo 0
    fi
}

# ¿Hay que forzar el reinicio de TODOS los servicios activos gestionados?
# $1=marker_sha $2=new_sha $3=changed_nonempty(0/1) $4=marker_commit_valido(0/1)
rf_deploy_force_all_needed() {
    local marker_sha="${1:-}" new_sha="${2:-}" changed="${3:-0}" valid="${4:-0}"
    if [ "$(rf_deploy_stale "$marker_sha" "$new_sha")" = "1" ] \
            && { [ "$changed" = "0" ] || [ "$valid" = "0" ] || [ -z "$marker_sha" ]; }; then
        echo 1
    else
        echo 0
    fi
}
