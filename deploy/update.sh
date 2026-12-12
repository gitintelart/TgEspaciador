#!/usr/bin/env bash
# ============================================================================
#  Actualizar un bot YA instalado (no pregunta nada, no reinstala el sistema).
#
#      sudo bash deploy/update.sh
#
#  Hace copia de seguridad del código anterior, copia la versión nueva,
#  actualiza dependencias, reinicia el servicio y ejecuta el diagnóstico.
#  NO toca tu .env ni tu base de datos (la cola se queda como está).
#
#  Opciones: --dir RUTA · --no-restart · --debug · --help
# ============================================================================
set -Eeuo pipefail

ORIG_ARGS=("$@")
APP_DIR="/opt/tg-espaciador"
SERVICE="tg-espaciador"
SERVICE_USER="tgbot"
DO_RESTART=1

if [[ -t 1 ]]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; C=$'\033[36m'; Z=$'\033[0m'
else B=""; G=""; Y=""; R=""; C=""; Z=""; fi
step() { printf "\n%s==> %s%s\n" "$B$C" "$*" "$Z"; }
ok()   { printf "  %s✅%s %s\n" "$G" "$Z" "$*"; }
warn() { printf "  %s⚠️ %s %s\n" "$Y" "$Z" "$*"; }
die()  { printf "\n  %s❌ %s%s\n\n" "$R" "$*" "$Z" >&2; exit 1; }
trap 'printf "\n%s❌ Falló en la línea %s. Tu instalación anterior sigue intacta en la copia de seguridad.%s\n\n" "$R" "$LINENO" "$Z" >&2' ERR

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir)        APP_DIR="${2:?}"; shift 2 ;;
    --no-restart) DO_RESTART=0; shift ;;
    --debug)      set -x; shift ;;
    -h|--help)    grep '^#' "$0" | grep -v '^#!/' | sed 's/^# \{0,1\}//' | sed -n '1,15p'; exit 0 ;;
    *)            die "Opción desconocida: $1" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  command -v sudo >/dev/null || die "Necesito root: entra como root o instala sudo."
  exec sudo -E bash "$0" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

[[ -d "$APP_DIR" ]] || die "No encuentro la instalación en $APP_DIR.
Si aún no está instalado, usa el instalador:
   cd $PROJECT_DIR && sudo bash deploy/install.sh"

printf "\n%s╔══════════════════════════════════════════════════╗%s\n" "$B" "$Z"
printf "%s║   Actualizando el espaciador                     ║%s\n" "$B" "$Z"
printf "%s╚══════════════════════════════════════════════════╝%s\n" "$B" "$Z"
printf "   Código nuevo: %s\n   Instalación:  %s\n" "$PROJECT_DIR" "$APP_DIR"

# ---------- 1. copia de seguridad del código actual ----------------------
step "Copia de seguridad del código actual"
BACKUP="${APP_DIR}.bak-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
if command -v rsync >/dev/null; then
  rsync -a --exclude 'data' --exclude '.venv' --exclude '__pycache__' "$APP_DIR"/ "$BACKUP"/
else
  tar cf - -C "$APP_DIR" --exclude data --exclude .venv --exclude __pycache__ . | tar xf - -C "$BACKUP"
fi
ok "$BACKUP"

# ---------- 2. copiar la versión nueva ----------------------------------
step "Copiando la versión nueva"
if [[ "$(readlink -f "$PROJECT_DIR")" == "$(readlink -f "$APP_DIR")" ]]; then
  ok "El código nuevo ya está en $APP_DIR"
else
  if command -v rsync >/dev/null; then
    rsync -a --delete \
      --exclude '.venv' --exclude 'data' --exclude '.env' --exclude '__pycache__' \
      --exclude '*.pyc' --exclude '.git' --exclude '*.zip' \
      "$PROJECT_DIR"/ "$APP_DIR"/
  else
    find "$APP_DIR" -mindepth 1 -maxdepth 1 ! -name data ! -name .env ! -name .venv -exec rm -rf {} +
    tar cf - -C "$PROJECT_DIR" --exclude .venv --exclude data --exclude .env \
      --exclude __pycache__ --exclude .git . | tar xf - -C "$APP_DIR"
  fi
  ok "Archivos actualizados (tu .env y tu cola siguen donde estaban)"
fi

# ---------- 3. dependencias ---------------------------------------------
step "Revisando dependencias"
[[ -x "$APP_DIR/.venv/bin/python" ]] || die "No hay entorno virtual en $APP_DIR/.venv. Reinstala con: sudo bash $PROJECT_DIR/deploy/install.sh"
if ! "$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt" >/dev/null 2>&1; then
  warn "No pude actualizar dependencias (¿sin internet?). Sigo con las que había."
else
  ok "Dependencias al día"
fi
"$APP_DIR/.venv/bin/python" - <<'PY' || die "Faltan módulos. Prueba: sudo bash $PROJECT_DIR/deploy/install.sh"
from telegram.ext import JobQueue  # noqa: F401
import apscheduler  # noqa: F401
PY
ok "El planificador (JobQueue/APScheduler) está disponible"

chown -R "$SERVICE_USER":"$SERVICE_USER" "$APP_DIR" 2>/dev/null || true

# ---------- 4. reiniciar ------------------------------------------------
if [[ $DO_RESTART -eq 1 ]]; then
  step "Reiniciando el servicio"
  systemctl restart "$SERVICE" 2>/dev/null || warn "No pude usar systemctl (¿contenedor?)"
  # Damos hasta 12 s: el servicio pasa por "activating" mientras arranca
  estado=""
  for _ in $(seq 1 12); do
    estado="$(systemctl is-active "$SERVICE" 2>/dev/null || true)"
    [[ "$estado" == "active" ]] && break
    [[ "$estado" == "failed" ]] && break
    sleep 1
  done
  if [[ "$estado" == "active" ]]; then
    ok "Servicio activo"
  else
    warn "Estado del servicio: ${estado:-desconocido}. Motivo:"
    journalctl -u "$SERVICE" -n 80 --no-pager 2>/dev/null \
      | grep -E "espaciador:|ERROR|CRITICAL|Traceback|telegram\.error" | tail -6 | sed 's/^/     /' || true
    printf "\n  Para volver atrás:\n     sudo rsync -a --delete %s/ %s/\n     sudo systemctl restart %s\n\n" "$BACKUP" "$APP_DIR" "$SERVICE"
  fi
else
  warn "--no-restart: reinicia tú con: sudo systemctl restart $SERVICE"
fi

# ---------- 5. diagnóstico ----------------------------------------------
step "Diagnóstico"
cd "$APP_DIR"
sudo -u "$SERVICE_USER" "$APP_DIR/.venv/bin/python" bot.py --doctor || true

cat <<EOF

${G}${B}Actualización terminada.${Z}

  Comandos nuevos de esta versión: ${B}/origen${Z}   (mantener el canal/usuario de origen al reenviar)

  ${B}Si algo va mal, vuelve atrás con:${Z}
     sudo rsync -a --delete ${BACKUP}/ ${APP_DIR}/
     sudo systemctl restart ${SERVICE}

  ${B}La copia de seguridad ocupa poco; puedes borrarla cuando confirmes que todo va bien:${Z}
     sudo rm -rf ${BACKUP}

EOF
