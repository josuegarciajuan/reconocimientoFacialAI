#!/usr/bin/env bash
# Instala los servicios systemd del motor de reconocimiento facial.
# Uso: sudo bash deploy/install_services.sh [start]
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
SERVICES=(rf-capturador rf-detector rf-clasificador rf-clasificador-serve rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador rf-vigilar-deriva rf-calibra rf-photo)
TIMERS=(rf-calibra rf-vigilar-deriva rf-reprocesa rf-reten-backups rf-snapshots rf-sin-rostro rf-reevaluacion rf-v45-metrics rf-watchdog)
# Unidades oneshot disparadas por timer (se copian pero NO se arrancan con --now).
ONESHOT_UNITS=(rf-reprocesa rf-reten-backups rf-snapshots rf-sin-rostro rf-reevaluacion rf-v45-metrics rf-watchdog)
# Unidades que se instalan pero NO se activan automáticamente (interruptor de
# seguridad hasta la puesta en marcha controlada).
DISABLED_UNITS=(rf-pipeline rf-stream rf-stream-viavalentia)

echo "==> Copiando unidades systemd desde $DIR/deploy/systemd"
for s in "${SERVICES[@]}" "${ONESHOT_UNITS[@]}" "${DISABLED_UNITS[@]}"; do
    if [ ! -f "$DIR/deploy/systemd/$s.service" ]; then
        echo "ERROR: falta $s.service"; exit 1
    fi
    sed "s|/root/reconocimientoFacial|$DIR|g" "$DIR/deploy/systemd/$s.service" > "/etc/systemd/system/$s.service"
done
for t in "${TIMERS[@]}"; do
    if [ ! -f "$DIR/deploy/systemd/$t.timer" ]; then
        echo "ERROR: falta $t.timer"; exit 1
    fi
    sed "s|/root/reconocimientoFacial|$DIR|g" "$DIR/deploy/systemd/$t.timer" > "/etc/systemd/system/$t.timer"
done

# --- Ollama (worker VLM local): drop-in versionado ---
# La unit de distro corre como User=ollama y no ve /root/.ollama. El drop-in
# fija User=root + OLLAMA_MODELS para que systemd gestione la instancia que
# realmente usan los clasificadores (evita el serve manual huérfano y el bucle
# de reinicios por "address already in use").
OLLAMA_DROPIN="/etc/systemd/system/ollama.service.d"
if [ -f "$DIR/deploy/systemd/ollama.service.d/override.conf" ]; then
    mkdir -p "$OLLAMA_DROPIN"
    cp "$DIR/deploy/systemd/ollama.service.d/override.conf" "$OLLAMA_DROPIN/override.conf"
    echo "==> ollama: drop-in instalado (User=root, OLLAMA_MODELS=/root/.ollama/models)"
fi

systemctl daemon-reload

# Refresco de snapshots de Live/trazador: timer siempre activo (no arranca el
# motor; solo captura miniaturas) para que las previews estén frescas aunque
# nadie abra la página. Se instala aunque el motor esté en standby.
systemctl enable --now rf-snapshots.timer 2>/dev/null || true
# V4.3/T06: aplicar de inmediato la nueva periodicidad (respaldo cada 5 min)
systemctl try-restart rf-snapshots.timer 2>/dev/null || true
# Reproceso periódico de evidencias sin identificar (spec 50): franja de bajo
# tráfico, acotado por --limite. Se activa siempre que se instale.
systemctl enable --now rf-sin-rostro.timer 2>/dev/null || true
# Re-evaluación periódica de presencias sin_rostro con cara (match seguro
# contra la galería actual). Acotada por --limite y niceness baja.
systemctl enable --now rf-reevaluacion.timer 2>/dev/null || true
# V4.5 F10: monitorización automática cada 60 s (solo lectura, retención 72 h).
# Es housekeeping: se arma siempre, aunque el motor esté en standby.
mkdir -p /var/lib/rf-v45-metrics
systemctl enable --now rf-v45-metrics.timer 2>/dev/null || true
# V4.12: vigilante externo del motor cada minuto (salud real de captura). Solo
# reinicia unidades habilitadas: en standby no hace nada.
systemctl enable --now rf-watchdog.timer 2>/dev/null || true

# Prerrequisitos de runtime (no versionados): el orquestador PHP escribe ahí
# (markers aux/, tracking de hilos) y el panel (php-fpm/www-data) necesita leer
# .env para conectar a la BD.
mkdir -p "$DIR/aux" "$DIR/motor/logs" "$DIR/libs/threads_files_aux" "$DIR/admin/caras_procesadas" "$DIR/admin/fotos_camara" "$DIR/motor/recovery_spool"
chmod 777 "$DIR/libs/threads_files_aux"
chown www-data:www-data "$DIR/admin/fotos_camara" 2>/dev/null || true
chmod 775 "$DIR/admin/fotos_camara"
if [ -f "$DIR/.env" ]; then
    chown root:www-data "$DIR/.env" 2>/dev/null || true
    chmod 640 "$DIR/.env" 2>/dev/null || true
fi

# --- Límites de memoria por servicio (drop-ins) ---
# El motor es el dueño de la máquina de producción: se le asigna el 88% de la
# RAM total (dejando ~12% para SO/Apache/MySQL/Ollama/UI) repartido 55/30/15
# entre detector, capturador y foto HQ. El cálculo parte de MemTotal, así que
# un server con más RAM sube los topes automáticamente (portable dev/prod).
MEM_TOTAL_MB="$(awk '/MemTotal/ {printf "%d", ($2/1024)}' /proc/meminfo)"
BUDGET_MB=$(( MEM_TOTAL_MB * 88 / 100 ))
DET_MB=$(( BUDGET_MB * 55 / 100 ))
CAP_MB=$(( BUDGET_MB * 30 / 100 ))
PHO_MB=$(( BUDGET_MB * 15 / 100 ))
set_mem() { # set_mem <servicio> <MB>
    local svc="$1" mb="$2"
    mkdir -p "/etc/systemd/system/${svc}.service.d"
    cat > "/etc/systemd/system/${svc}.service.d/memory.conf" <<EOF
[Service]
# Generado por deploy/install_services.sh a partir de ${MEM_TOTAL_MB} MB de RAM.
# MemoryMax del cgroup: evita el OOM del motor sin ahogar al resto de la máquina.
MemoryMax=${mb}M
EOF
    echo "==> $svc: MemoryMax=${mb}M"
}
set_mem rf-detector "$DET_MB"
set_mem rf-capturador "$CAP_MB"
set_mem rf-photo "$PHO_MB"
# Pipeline: proceso ligero (despacho/recolección/sesiones), tope fijo moderado.
set_mem rf-pipeline 1024
systemctl daemon-reload

if [ "${1:-}" = "start" ]; then
    for s in "${SERVICES[@]}"; do
        systemctl enable --now "$s.service"
        echo "==> $s activado"
    done
    for t in "${TIMERS[@]}"; do
        systemctl enable --now "$t.timer"
        echo "==> $t (timer) activado"
    done
    systemctl status rf-detector --no-pager -l | head -8
fi

# Control de encendido/apagado del motor: instala el script y la regla sudoers
# para que www-data (panel web) pueda apagar/encender sin depender de systemctl.
if [ -f "$DIR/deploy/install_power_ctl.sh" ]; then
    echo "==> Instalando control de encendido/apagado (rf_power + sudoers)"
    bash "$DIR/deploy/install_power_ctl.sh" || echo "AVISO: no se pudo instalar rf-power" >&2
fi

echo "==> Listo. Comandos útiles:"
echo "    systemctl status rf-{capturador,detector,clasificador,panel-control,live,conciliador,vinculador,alarmador,vigilar-deriva}"
echo "    systemctl list-timers rf-vigilar-deriva"
echo "    journalctl -u rf-live -f"
echo "    journalctl -u rf-conciliador -f"
echo "    journalctl -u rf-vinculador -f"
echo "    journalctl -u rf-alarmador -f"
echo "    journalctl -u rf-vigilar-deriva -f"
