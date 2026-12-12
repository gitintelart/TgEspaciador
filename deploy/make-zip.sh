#!/usr/bin/env bash
# Crea un .zip del proyecto listo para subir por FileZilla / el panel del proveedor.
#   bash deploy/make-zip.sh [destino.zip]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT="${1:-$(dirname "$PROJECT_DIR")/tg-espaciador.zip}"

rm -f "$OUT"
command -v zip >/dev/null || { echo "Falta 'zip'. En Ubuntu: sudo apt install zip"; exit 1; }

cd "$PROJECT_DIR"
zip -r -q "$OUT" . \
  -x '.venv/*' 'data/*' '.env' '__pycache__/*' '*/__pycache__/*' '*.pyc' '.git/*' '*.zip'

echo "✅ Creado: $OUT  ($(du -h "$OUT" | cut -f1))"
cat <<EOF

Cómo usarlo:
  1. Súbelo al servidor (FileZilla, panel del proveedor, o scp):
       scp "$OUT" root@TU_IP:/tmp/
  2. Entra por SSH y descomprime + instala:
       ssh root@TU_IP
       cd /tmp && unzip -o tg-espaciador.zip -d tg-espaciador
       cd tg-espaciador && sudo bash deploy/install.sh
EOF
