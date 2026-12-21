#!/usr/bin/env bash
# Despliega las dos instancias desde el mismo `main`:
#   1. laboral (mail) con deploy_prod.sh
#   2. personal (liveyourdre2) con deploy_ojos.sh
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
bash "$DIR/deploy/deploy_prod.sh" "$@"
bash "$DIR/deploy/ojos/deploy_ojos.sh" "$@"

# El runtime de los workers de SuperServer es una copia del motor fuera del
# repo (/opt/taildeck/reconocimientoFacial/motor). Si se indican los nodos en
# RF_WORKER_NODES (p. ej. "ip1 ip2" o "root@ip1 root@ip2"), se sincroniza el código tras
# cada despliegue para que ojos/laboral no ejecuten una versión antigua.
if [ -n "${RF_WORKER_NODES:-}" ]; then
    echo "[deploy_all] sincronizando motor a workers: $RF_WORKER_NODES"
    # shellcheck disable=SC2086
    bash "$DIR/deploy/docker/sync_motor_code.sh" $RF_WORKER_NODES
else
    echo "[deploy_all] AVISO: RF_WORKER_NODES no definido; no se sincroniza el motor de los workers (usa deploy/docker/sync_motor_code.sh)."
fi
