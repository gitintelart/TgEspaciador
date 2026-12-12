#!/usr/bin/env bash
# ============================================================================
#  Instalación remota en un comando, desde tu ordenador.
#
#      bash deploy/deploy.sh root@TU_IP
#      bash deploy/deploy.sh vps                    (si tienes alias en ~/.ssh/config)
#      bash deploy/deploy.sh root@TU_IP --local     (instalar en ESTE ordenador)
#      bash deploy/deploy.sh root@TU_IP --update    (ACTUALIZAR un bot ya instalado)
#
#  Sube el proyecto, ejecuta el instalador allí (te pregunta el token por SSH)
#  y te deja el bot corriendo. Se puede repetir: actualiza sin perder la cola.
#
#  Opciones:
#    -p, --port NÚMERO        puerto SSH (por defecto 22)
#    --install-args "..."     argumentos extra para install.sh
#    --update                 actualizar sin preguntas (no toca .env ni la cola)
#    --upload-only            solo subir, no instalar
#    --local                  no usar SSH: instalar en esta máquina
#    --token/--admins/--channel ...   se pasan al instalador (sin preguntas)
# ============================================================================
set -Eeuo pipefail

DEST=""
PORT="22"
UPLOAD_ONLY=0
LOCAL=0
UPDATE_MODE=0
REMOTE_DIR="/tmp/tg-espaciador"
PASS_ARGS=()

if [[ -t 1 ]]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; C=$'\033[36m'; Z=$'\033[0m'
else B=""; G=""; Y=""; R=""; C=""; Z=""; fi
step() { printf "\n%s==> %s%s\n" "$B$C" "$*" "$Z"; }
ok()   { printf "  %s✅%s %s\n" "$G" "$Z" "$*"; }
warn() { printf "  %s⚠️ %s %s\n" "$Y" "$Z" "$*"; }
die()  { printf "\n  %s❌ %s%s\n\n" "$R" "$*" "$Z" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--port)         PORT="${2:?}"; shift 2 ;;
    --upload-only)     UPLOAD_ONLY=1; shift ;;
    --update)          UPDATE_MODE=1; shift ;;
    --local)           LOCAL=1; shift ;;
    --install-args)    read -r -a tmp <<<"${2:?}"; PASS_ARGS+=("${tmp[@]}"); shift 2 ;;
    --token|--admins|--channel|--dir)
                       PASS_ARGS+=("$1" "${2:?}"); shift 2 ;;
    -h|--help)         grep '^#' "$0" | grep -v '^#!/' | sed 's/^# \{0,1\}//' | sed -n '1,22p'; exit 0 ;;
    -*)                PASS_ARGS+=("$1"); shift ;;   # --yes, --no-start, --skip-verify…
    *)                 DEST="$1"; shift ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
[[ -f "$PROJECT_DIR/bot.py" ]] || die "No encuentro bot.py en $PROJECT_DIR"

# ---------------------------------------------------------------- modo local
if [[ $LOCAL -eq 1 ]]; then
  step "Instalando en ESTE ordenador"
  exec bash "$PROJECT_DIR/deploy/install.sh" ${PASS_ARGS[@]+"${PASS_ARGS[@]}"}
fi

[[ -n "$DEST" ]] || die "Falta el destino. Ejemplos:
       bash deploy/deploy.sh root@203.0.113.10
       bash deploy/deploy.sh vps            (alias de ~/.ssh/config)
  ¿No sabes la IP? Está en el panel de tu proveedor (Hetzner, Contabo, DigitalOcean, IONOS…).
  ¿No tienes servidor? Puedes instalarlo en tu propio ordenador con: --local"

[[ "$DEST" == *@* || "$DEST" != *" "* ]] || die "Formato raro: $DEST"

SSH_OPTS=(-p "$PORT" -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new)

# ---------------------------------------------------------------- probar SSH
step "Comprobando la conexión con $DEST (puerto $PORT)"
if ! ssh "${SSH_OPTS[@]}" -o BatchMode=yes "$DEST" "echo ok" >/dev/null 2>&1; then
  printf "\n  No puedo entrar sin contraseña. Posibles causas:\n\n"
  printf "   1. La IP o el usuario no son correctos (prueba: ssh -p %s %s)\n" "$PORT" "$DEST"
  printf "   2. El puerto no es %s (prueba -p 2222 u otro)\n" "$PORT"
  printf "   3. Aún no tienes clave SSH. Créala y súbela:\n"
  printf "        ssh-keygen -t ed25519        (Enter a todo si no tienes una)\n"
  printf "        ssh-copy-id -p %s %s\n" "$PORT" "$DEST"
  printf "   4. Es la primera conexión y pide confirmar la huella: haz 'ssh %s' una vez a mano.\n\n" "$DEST"
  printf "   También puedes probar ahora con contraseña (te la pedirá):\n"
  printf "        ssh -t -p %s %s 'echo conexión ok'\n\n" "$PORT" "$DEST"
  die "Sin acceso SSH no puedo continuar."
fi
ok "SSH funcionando"

# ---------------------------------------------------------------- subir
step "Subiendo el proyecto a $DEST:$REMOTE_DIR"
ssh "${SSH_OPTS[@]}" "$DEST" "mkdir -p '$REMOTE_DIR'" || die "No pude crear $REMOTE_DIR en el servidor"
if command -v rsync >/dev/null && ssh "${SSH_OPTS[@]}" "$DEST" "command -v rsync >/dev/null"; then
  rsync -a --delete \
    --exclude '.venv' --exclude 'data' --exclude '.env' --exclude '__pycache__' \
    --exclude '*.pyc' --exclude '.git' --exclude '*.zip' \
    -e "ssh -p $PORT" "$PROJECT_DIR"/ "$DEST:$REMOTE_DIR"/ || die "rsync falló"
  ok "Subido con rsync"
else
  tar czf - -C "$PROJECT_DIR" \
    --exclude '.venv' --exclude 'data' --exclude '.env' --exclude '__pycache__' \
    --exclude '.git' --exclude '*.zip' . \
    | ssh "${SSH_OPTS[@]}" "$DEST" "tar xzf - -C '$REMOTE_DIR'" || die "La copia por tar falló"
  ok "Subido con tar+ssh (no hay rsync)"
fi

if [[ $UPLOAD_ONLY -eq 1 ]]; then
  printf "\n%sArchivos en %s:%s%s\n" "$G" "$DEST" "$REMOTE_DIR" "$Z"
  printf "Para instalarlo, entra y ejecuta:\n  ssh %s\n  sudo bash %s/deploy/install.sh\n\n" "$DEST" "$REMOTE_DIR"
  exit 0
fi

# ---------------------------------------------------------------- actualizar
if [[ $UPDATE_MODE -eq 1 ]]; then
  step "Actualizando el bot en el servidor (sin preguntas)"
  if ssh -t "${SSH_OPTS[@]}" "$DEST" "sudo bash '$REMOTE_DIR/deploy/update.sh' ${PASS_ARGS[*]+${PASS_ARGS[*]}}"; then
    cat <<EOF

${G}${B}✅ Actualizado.${Z} En Telegram: ${B}/origen${Z} para ver el modo de atribución del origen.

  Ver logs:  ssh $DEST 'sudo journalctl -u tg-espaciador -f'

EOF
    exit 0
  fi
  die "La actualización falló. Arriba está el motivo; el script deja una copia de seguridad y te dice cómo volver atrás."
fi

# ---------------------------------------------------------------- instalar
step "Instalando en el servidor (te preguntará el token)"
printf "  Responde a las preguntas que aparecerán a continuación.\n\n"
# -t para que haya terminal interactiva: así te puede preguntar el token
if ! ssh -t "${SSH_OPTS[@]}" "$DEST" \
    "sudo bash '$REMOTE_DIR/deploy/install.sh' ${PASS_ARGS[*]+${PASS_ARGS[*]}}"; then
  cat <<EOF

${Y}El instalador terminó con avisos.${Z} Los pasos que suelen quedar pendientes:

  1. Poner el canal:            en Telegram,  /canal @tucanal
  2. Añadir el bot como admin del canal con permiso "Publicar mensajes"
  3. Repetir el diagnóstico:    ssh $DEST 'cd /opt/tg-espaciador && sudo -u tgbot .venv/bin/python bot.py --doctor'

EOF
  exit 1
fi

cat <<EOF

${G}${B}✅ Hecho.${Z} Abre Telegram, habla con tu bot y manda ${B}/start${Z}.

  Ver logs:     ssh $DEST 'sudo journalctl -u tg-espaciador -f'
  Diagnóstico:  ssh $DEST 'cd /opt/tg-espaciador && sudo -u tgbot .venv/bin/python bot.py --doctor'
  Actualizar:   bash deploy/deploy.sh $DEST

EOF
