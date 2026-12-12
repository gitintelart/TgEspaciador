#!/usr/bin/env bash
# ============================================================================
#  Instalador del bot espaciador — un solo comando, todo automático.
#
#    sudo bash deploy/install.sh
#
#  Te pregunta el token (y opcionalmente tu ID y el canal), instala lo que falte,
#  crea el servicio, lo arranca y comprueba que todo funciona.
#  Se puede volver a ejecutar las veces que haga falta: no borra la cola ni el .env.
#
#  Opciones:
#    --token 123456:ABC...     token de @BotFather (si no, lo pregunta)
#    --admins 111,222          tu(s) ID(s) de Telegram
#    --channel @micanal        canal de destino
#    --yes, -y                 sin preguntas (usa .env / valores por defecto)
#    --dir /opt/otra/ruta      dónde instalarlo (por defecto /opt/tg-espaciador)
#    --no-start                instala pero no arranca el servicio
#    --skip-verify             no comprueba el token contra Telegram (servidor sin salida)
#    --uninstall               para y elimina el servicio (conserva los datos)
#    --help
# ============================================================================
set -Eeuo pipefail

# Guardamos los argumentos tal cual: si hay que relanzar con sudo, ya estarán
# consumidos por el parser y se perderían.
ORIG_ARGS=("$@")

APP_DIR="/opt/tg-espaciador"
SERVICE="tg-espaciador"
SERVICE_USER="tgbot"
ASSUME_YES=0
NO_START=0
UNINSTALL=0
OPT_TOKEN=""
OPT_ADMINS=""
OPT_CHANNEL=""
SKIP_VERIFY=0

# ---------- colores y utilidades --------------------------------------------
if [[ -t 1 ]]; then
  B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; C=$'\033[36m'; Z=$'\033[0m'
else
  B=""; G=""; Y=""; R=""; C=""; Z=""
fi

step() { printf "\n%s==> %s%s\n" "$B$C" "$*" "$Z"; }
ok()   { printf "  %s✅%s %s\n" "$G" "$Z" "$*"; }
warn() { printf "  %s⚠️ %s %s\n" "$Y" "$Z" "$*"; }
die()  { printf "\n  %s❌ %s%s\n\n" "$R" "$*" "$Z" >&2; exit 1; }

on_error() {
  printf "\n%s❌ Algo falló (línea %s).%s\n" "$R" "$1" "$Z" >&2
  printf "   No se ha roto nada: corrige el problema y vuelve a ejecutar el mismo comando.\n" >&2
  printf "   Para ver el detalle:  sudo bash install.sh --debug   (o revisa el mensaje de arriba)\n\n" >&2
}
trap 'on_error $LINENO' ERR

while [[ $# -gt 0 ]]; do
  case "$1" in
    --token)     OPT_TOKEN="${2:-}";   shift 2 ;;
    --admins)    OPT_ADMINS="${2:-}";  shift 2 ;;
    --channel)   OPT_CHANNEL="${2:-}"; shift 2 ;;
    -y|--yes)    ASSUME_YES=1; shift ;;
    --no-start)  NO_START=1; shift ;;
    --dir)       APP_DIR="${2:?falta la ruta}"; shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    --skip-verify) SKIP_VERIFY=1; shift ;;
    --debug)     set -x; shift ;;
    -h|--help)   grep '^#' "$0" | grep -v '^#!/' | sed 's/^# \{0,1\}//' | sed -n '1,25p'; exit 0 ;;
    *) die "Opción desconocida: $1  (usa --help)" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# ---------- 0. root ---------------------------------------------------------
if [[ $EUID -ne 0 ]]; then
  command -v sudo >/dev/null || die "No eres root y no hay sudo. Entra como root y repite."
  printf "%s→ Necesito permisos de administrador, reintentando con sudo…%s\n" "$Y" "$Z"
  exec sudo -E bash "$0" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

# ---------- desinstalar -----------------------------------------------------
if [[ $UNINSTALL -eq 1 ]]; then
  step "Eliminando el servicio (los datos se conservan)"
  systemctl stop "$SERVICE" 2>/dev/null || true
  systemctl disable "$SERVICE" 2>/dev/null || true
  rm -f "/etc/systemd/system/${SERVICE}.service"
  systemctl daemon-reload 2>/dev/null || true
  ok "Servicio eliminado. Sigue ahí: $APP_DIR (tu cola y tu .env)"
  exit 0
fi

printf "\n%s╔══════════════════════════════════════════════════════════╗%s\n" "$B" "$Z"
printf "%s║   Instalador del espaciador de canales de Telegram        ║%s\n" "$B" "$Z"
printf "%s╚══════════════════════════════════════════════════════════╝%s\n" "$B" "$Z"
printf "   Carpeta del proyecto: %s\n   Se instalará en:      %s\n" "$PROJECT_DIR" "$APP_DIR"

# ---------- 1. paquetes del sistema ----------------------------------------
step "Comprobando el sistema"
if command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq >/dev/null 2>&1 || warn "apt-get update falló (sigo con lo que haya instalado)"
  PACKAGES=(python3 python3-venv python3-pip tzdata ca-certificates)
  command -v rsync >/dev/null || PACKAGES+=(rsync)
  apt-get install -y -qq "${PACKAGES[@]}" >/dev/null 2>&1 || \
    apt-get install -y "${PACKAGES[@]}" >/dev/null 2>&1 || \
    warn "No pude instalar algún paquete; si el bot no arranca, instala a mano: apt install python3 python3-venv python3-pip tzdata"
  ok "Paquetes del sistema listos"
elif command -v dnf >/dev/null; then
  dnf install -y -q python3 python3-pip tzdata rsync >/dev/null 2>&1 || warn "Revisa python3/python3-pip a mano"
  ok "Paquetes del sistema listos (dnf)"
else
  warn "Gestor de paquetes desconocido: asegúrate de tener python3 (3.9+), venv y pip"
fi

command -v python3 >/dev/null || die "Falta python3. Instálalo: apt install python3 python3-venv python3-pip"
python3 - <<'PY' || die "Necesitas Python 3.9 o superior."
import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)
PY
ok "Python $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"

# ---------- 2. usuario del servicio ---------------------------------------
step "Usuario del servicio"
if id -u "$SERVICE_USER" >/dev/null 2>&1; then
  ok "El usuario '$SERVICE_USER' ya existe"
else
  useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
  ok "Usuario '$SERVICE_USER' creado"
fi

# ---------- 3. copiar el código ------------------------------------------
step "Copiando el código a $APP_DIR"
mkdir -p "$APP_DIR"
if [[ "$(readlink -f "$PROJECT_DIR")" == "$(readlink -f "$APP_DIR")" ]]; then
  ok "Ya estoy ejecutándome desde $APP_DIR"
else
  if command -v rsync >/dev/null; then
    rsync -a --delete \
      --exclude '.venv' --exclude 'data' --exclude '.env' --exclude '__pycache__' \
      --exclude '*.pyc' --exclude '.git' \
      "$PROJECT_DIR"/ "$APP_DIR"/
  else
    find "$APP_DIR" -mindepth 1 -maxdepth 1 ! -name data ! -name .env -exec rm -rf {} + 2>/dev/null || true
    tar cf - -C "$PROJECT_DIR" \
      --exclude '.venv' --exclude 'data' --exclude '.env' --exclude '__pycache__' --exclude '.git' . \
      | tar xf - -C "$APP_DIR"
  fi
  ok "Código copiado (tu .env y tu base de datos no se tocan)"
fi
mkdir -p "$APP_DIR/data"

# ---------- 4. entorno virtual y dependencias ----------------------------
step "Instalando dependencias de Python (esto tarda un poco)"
if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  python3 -m venv "$APP_DIR/.venv" || die "No pude crear el entorno virtual. Prueba: apt install python3-venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip setuptools wheel >/dev/null 2>&1 || true
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt" \
  || die "No pude instalar las dependencias. ¿Hay internet en el servidor? Prueba: $APP_DIR/.venv/bin/pip install -r $APP_DIR/requirements.txt"
"$APP_DIR/.venv/bin/python" - <<'PY' || die "Faltan módulos: borra $APP_DIR/.venv y vuelve a ejecutar el instalador."
import sys
import telegram, apscheduler
from telegram.ext import JobQueue  # noqa: F401
sys.exit(0)
PY
ok "python-telegram-bot + planificador instalados"

# ---------- 5. .env (token, admin, canal) --------------------------------
step "Configuración del bot"
ENV_FILE="$APP_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  cp "$APP_DIR/.env.example" "$ENV_FILE"
  ok "Creado $ENV_FILE a partir de .env.example"
else
  ok "Uso el .env existente (no lo sobrescribo)"
fi

set_env() { # set_env CLAVE valor
  "$APP_DIR/.venv/bin/python" - "$ENV_FILE" "$1" "$2" <<'PY'
import pathlib, sys
path, key, value = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
lines = path.read_text().splitlines()
out, done = [], False
for ln in lines:
    stripped = ln.strip()
    if stripped.startswith(key + "=") or stripped in (key,):
        out.append(f"{key}={value}")
        done = True
    else:
        out.append(ln)
if not done:
    out.append(f"{key}={value}")
path.write_text("\n".join(out) + "\n")
PY
}
get_env() { # get_env CLAVE -> valor actual (vacío si no está)
  "$APP_DIR/.venv/bin/python" - "$ENV_FILE" "$1" <<'PY'
import pathlib, sys
path, key = pathlib.Path(sys.argv[1]), sys.argv[2]
for ln in path.read_text().splitlines():
    if ln.strip().startswith(key + "="):
        print(ln.split("=", 1)[1].strip())
        break
PY
}

verify_token() { # verify_token TOKEN -> 0 si Telegram lo acepta
  "$APP_DIR/.venv/bin/python" - "$1" <<'PY'
import asyncio, sys
from telegram import Bot
from telegram.error import InvalidToken, TelegramError

async def main():
    try:
        me = await Bot(sys.argv[1]).get_me()
    except InvalidToken:
        print("Token inválido: revísalo en @BotFather (/mybots → API Token)")
        return 1
    except TelegramError as exc:
        print(f"No pude comprobar el token ({exc}). Sigo adelante; ya lo verificaremos al final.")
        return 0
    print(f"Token válido: @{me.username}")
    return 0

raise SystemExit(asyncio.run(main()))
PY
}

interactive() { [[ $ASSUME_YES -eq 0 && -t 0 ]]; }

# --- token
TOKEN="$OPT_TOKEN"
[[ -z "$TOKEN" ]] && TOKEN="$(get_env BOT_TOKEN)"
if [[ "$TOKEN" == "123456789:AAH..." || -z "$TOKEN" ]]; then TOKEN=""; fi

if interactive && [[ -z "$TOKEN" ]]; then
  printf "\n  %sNecesito el token del bot.%s\n" "$B" "$Z"
  printf "  Si aún no lo tienes: abre Telegram → @BotFather → /newbot → copia la línea\n"
  printf "  que empieza por un número (ej. 8123456789:AAH...).\n\n"
fi
for intento in 1 2 3; do
  if [[ -z "$TOKEN" ]] && interactive; then
    read -r -p "  Pega el token: " TOKEN
  fi
  [[ -n "$TOKEN" ]] && break
  [[ $intento -eq 3 ]] && die "No hay token. Ejecuta: sudo bash deploy/install.sh --token 123456:ABC..."
  warn "Token vacío, inténtalo otra vez"
done

while :; do
  if [[ $SKIP_VERIFY -eq 1 ]]; then
    warn "--skip-verify: no compruebo el token contra Telegram"
    break
  fi
  salida="$(verify_token "$TOKEN" || true)"
  printf "  %s\n" "$salida"
  if [[ "$salida" == Token\ válido* || "$salida" == No\ pude* ]]; then break; fi
  if ! interactive; then die "El token no es válido. Pásalo bien con --token o edita $ENV_FILE"; fi
  read -r -p "  Prueba otra vez (Enter para salir): " TOKEN
  [[ -z "$TOKEN" ]] && die "Instalación cancelada: token no válido."
done
set_env BOT_TOKEN "$TOKEN"
ok "Token guardado"

# --- admin ids
ADMINS="$OPT_ADMINS"
[[ -z "$ADMINS" ]] && ADMINS="$(get_env ADMIN_IDS)"
if interactive; then
  printf "\n  %s¿Cuál es tu ID de Telegram?%s (para que solo tú puedas usar el bot)\n" "$B" "$Z"
  printf "  · Mándale /id al bot y te lo dice (el bot tiene que estar arrancado)\n"
  printf "  · O abre @userinfobot en Telegram y copia el número\n"
  read -r -p "  ID (Enter para dejar '$ADMINS', puedes añadirlo luego): " nuevo
  [[ -n "${nuevo:-}" ]] && ADMINS="$nuevo"
fi
if [[ -n "$ADMINS" ]]; then
  ADMINS="${ADMINS// /}"
  set_env ADMIN_IDS "$ADMINS"
  ok "Administradores: $ADMINS"
else
  warn "Sin administradores: cuando el bot arranque, mándale /id y ejecuta"
  printf "       sudo bash %s/deploy/install.sh --admins TU_ID\n" "$APP_DIR"
fi

# --- canal
CHANNEL="$OPT_CHANNEL"
[[ -z "$CHANNEL" ]] && CHANNEL="$(get_env CHANNEL_ID)"
if interactive; then
  printf "\n  %s¿Canal de destino?%s (Enter para configurarlo luego con /canal en Telegram)\n" "$B" "$Z"
  printf "  Recuerda: añade el bot como ADMINISTRADOR del canal con 'Publicar mensajes'.\n"
  read -r -p "  Canal (ej. @micanal): " nuevo
  [[ -n "${nuevo:-}" ]] && CHANNEL="$nuevo"
fi
if [[ -n "$CHANNEL" ]]; then
  set_env CHANNEL_ID "$CHANNEL"
  ok "Canal: $CHANNEL"
else
  warn "Sin canal todavía: en Telegram, /canal @tucanal"
fi

chown "$SERVICE_USER":"$SERVICE_USER" "$ENV_FILE"
chmod 600 "$ENV_FILE"
chown -R "$SERVICE_USER":"$SERVICE_USER" "$APP_DIR/data"
ok "Permisos ajustados"

# ---------- 6. servicio systemd ------------------------------------------
step "Creando el servicio"
if ! command -v systemctl >/dev/null; then
  warn "Este sistema no tiene systemd: no puedo crear el servicio."
  cat > "$APP_DIR/run.sh" <<EOF
#!/usr/bin/env bash
# Arranque manual (sin systemd). Para pararlo: Ctrl+C o pkill -f bot.py
cd "$APP_DIR" && exec .venv/bin/python bot.py
EOF
  chmod +x "$APP_DIR/run.sh"
  warn "Arráncalo a mano con:  sudo -u $SERVICE_USER $APP_DIR/run.sh"
else
  install -m 644 "$APP_DIR/deploy/${SERVICE}.service" "/etc/systemd/system/${SERVICE}.service"
  systemctl daemon-reload 2>/dev/null || warn "systemctl daemon-reload no funcionó (¿contenedor sin systemd?)"
  systemctl enable --quiet "$SERVICE" 2>/dev/null || warn "No pude habilitarlo al arranque (systemctl enable)"
  ok "Servicio instalado en /etc/systemd/system/${SERVICE}.service"
fi

# ---------- 7. arranque ---------------------------------------------------
if [[ $NO_START -eq 1 ]]; then
  warn "--no-start: no lo arranco. Cuando quieras: sudo systemctl start $SERVICE"
else
  step "Arrancando el bot"
  systemctl restart "$SERVICE" 2>/dev/null || warn "No pude arrancar con systemctl"
  sleep 4
  if [[ "$(systemctl is-active "$SERVICE" 2>/dev/null || true)" == "active" ]]; then
    ok "El bot está corriendo (servicio systemd activo)"
  else
    warn "El servicio no está activo. Motivo (lo más relevante del registro):"
    journalctl -u "$SERVICE" -n 80 --no-pager 2>/dev/null \
      | grep -E "espaciador:|ERROR|CRITICAL|Traceback|telegram\.error|Exception" \
      | tail -6 | sed 's/^/     /' || true
    printf "     %sPistas: token mal copiado · falta de conexión a api.telegram.org · .env incompleto%s\n" "$Y" "$Z"
    if ! systemctl is-system-running >/dev/null 2>&1; then
      warn "Parece que systemd no funciona del todo aquí. Arranca en primer plano con:"
      printf "       sudo -u %s bash %s/run.sh\n" "$SERVICE_USER" "$APP_DIR"
    fi
  fi
fi

# ---------- 8. diagnóstico ----------------------------------------------
step "Comprobación final"
cd "$APP_DIR"
if ! sudo -u "$SERVICE_USER" "$APP_DIR/.venv/bin/python" bot.py --doctor; then
  warn "El diagnóstico encontró problemas (arriba están los detalles y cómo arreglarlos)."
  DIAG_FAIL=1
else
  DIAG_FAIL=0
fi

# ---------- 9. resumen --------------------------------------------------
printf "\n%s╔══════════════════════════════════════════════════════════╗%s\n" "$B$G" "$Z"
printf "%s║   ✅ Instalación terminada                                ║%s\n" "$B$G" "$Z"
printf "%s╚══════════════════════════════════════════════════════════╝%s\n" "$B$G" "$Z"
cat <<EOF

${B}Lo que queda por hacer (2 minutos, en Telegram):${Z}
  1. Abre el chat privado con tu bot y manda  /start
  2. Manda  /canal @tucanal           (si no lo pusiste ya)
  3. Manda  /estado                   verás la cola y el próximo post
  4. Mándale una foto o un texto      y aparecerá en la cola

${B}Chuleta:${Z}
  sudo systemctl status $SERVICE          estado
  sudo journalctl -u $SERVICE -f          logs en vivo
  sudo systemctl restart $SERVICE         reiniciar
  cd $APP_DIR && sudo -u $SERVICE_USER .venv/bin/python bot.py --doctor     diagnóstico
  sudo -u $SERVICE_USER .venv/bin/python bot.py --doctor --post-test        prueba real en el canal

${B}Archivos:${Z}
  $APP_DIR/.env        token, admin, canal (ya configurado)
  $APP_DIR/data/       la cola de posts (haz copia de este fichero y listo)

EOF
if [[ $DIAG_FAIL -eq 1 ]]; then
  printf "%s⚠️  Arriba hay avisos. Normalmente son dos cosas: falta poner el canal con /canal,${Z}\n" "$Y"
  printf "%s   o el bot no está añadido como administrador del canal.${Z}\n\n" "$Y"
  exit 1
fi
printf "%sTodo listo. ¡A publicar!%s\n\n" "$G" "$Z"
