#!/usr/bin/env bash
# Instala el wrapper de correcciones manuales de identidad (rf_identidad.sh)
# y su regla sudoers para www-data.
# Uso: sudo bash deploy/install_identity_ctl.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Preparando wrapper de identidad"
chmod 0750 "$DIR/deploy/rf_identidad.sh"
chown root:root "$DIR/deploy/rf_identidad.sh"

echo "==> Instalando regla sudoers para www-data"
RULE="/etc/sudoers.d/rf-identidad"
TMP="$(mktemp /etc/sudoers.d/.rf-identidad.XXXXXX)"
sed "s|/root/reconocimientoFacial|$DIR|g" "$DIR/deploy/sudoers/rf-identidad" > "$TMP"
chmod 0440 "$TMP"
chown root:root "$TMP"
if ! visudo -cf "$TMP" >/dev/null; then
    rm -f "$TMP"
    echo "ERROR: regla sudoers inválida" >&2
    exit 1
fi
mv -f "$TMP" "$RULE"

echo "==> Validando sudoers"
visudo -c

echo "==> Comprobando acceso de www-data"
if sudo -u www-data sudo -n "$DIR/deploy/rf_identidad.sh" encodings 1 __probe__ >/dev/null 2>&1; then
    echo "==> OK: www-data puede ejecutar las correcciones de identidad"
else
    echo "==> AVISO: www-data no ha podido ejecutar el wrapper; revisa la regla sudoers" >&2
fi

echo "==> Listo. Probar manualmente:"
echo "    sudo -u www-data sudo -n $DIR/deploy/rf_identidad.sh encodings 1 <codigo>"
