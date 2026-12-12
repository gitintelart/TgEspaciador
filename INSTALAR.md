# Instalar el bot — guía a prueba de fallos

Todo se reduce a **un comando**. El instalador te pregunta lo que necesita, instala los
paquetes que falten, crea el servicio, lo arranca y comprueba al final qué funciona y qué no.
Si lo ejecutas dos veces conserva la cola y reutiliza el token.

---

## Paso 0 · Ten a mano estos datos (2 minutos)

| Dato | Dónde se consigue |
|---|---|
| **Token** del bot | Telegram → [@BotFather](https://t.me/BotFather) → `/newbot` (o `/mybots` → tu bot → *API Token*). Formato: `8123456789:AAH...` |
| **Tu ID de Telegram** | Abre [@userinfobot](https://t.me/userinfobot) y copia el número. (También te lo dice el bot con `/id` una vez arrancado) |
| Canal destino *(opcional)* | El `@usuario` del canal |

**Y lo más importante:** añade el bot como **administrador del canal** con el permiso
*Publicar mensajes* (Canal → Administradores → Añadir administrador → busca tu bot).
Sin esto el bot arranca pero no puede publicar.

---

## Paso 1 · Elige tu caso y copia el comando

### 🅐 Tengo el proyecto en mi ordenador y acceso SSH al servidor → **1 comando**

```bash
bash deploy/deploy.sh root@TU_IP
```

- `root@TU_IP` → cámbialo por tu usuario e IP reales. En muchos VPS es `root@203.0.113.10`;
  en otros `ubuntu@…`, `debian@…`, `admin@…`. La IP está en el panel de tu proveedor.
- Si el servidor usa otro puerto SSH: `bash deploy/deploy.sh root@TU_IP -p 2222`
- Te preguntará el token, tu ID y el canal. Al final te deja el bot corriendo y verificado.

### 🅑 Solo sé usar FileZilla o el panel del proveedor → **zip**

1. Crea **`tg-espaciador.zip`** con `bash deploy/make-zip.sh` desde la raíz del proyecto. Se guarda en la carpeta superior.
2. Súbelo al servidor en `/tmp` (FileZilla, gestor de archivos del panel, o `scp tg-espaciador.zip root@TU_IP:/tmp/`).
3. Conéctate por SSH (botón *Console/Terminal* del panel) y pega esto entero:

```bash
cd /tmp && unzip -o tg-espaciador.zip -d tg-espaciador && cd tg-espaciador && sudo bash deploy/install.sh
```

### 🅒 Ya tengo la carpeta en el servidor → **1 comando**

```bash
cd /ruta/donde/este/tg-espaciador
sudo bash deploy/install.sh
```

### 🅓 No tengo servidor todavía, o quiero probarlo antes

**En tu propio ordenador con Linux y systemd** (instala el servicio con permisos de administrador):

```bash
bash deploy/deploy.sh --local
```

**Para probarlo sin instalar el servicio** (Linux, WSL o macOS con Python 3.10 o superior):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env
chmod 600 .env
# Edita .env: rellena BOT_TOKEN y ADMIN_IDS antes de continuar.
.venv/bin/python bot.py
```

Deja el ordenador encendido mientras quieras que publique. Si cierras la sesión, el proceso manual se para.

**Con Docker** (si ya lo tienes instalado):

```bash
cp -n .env.example .env
chmod 600 .env
# Edita .env: rellena BOT_TOKEN y ADMIN_IDS antes de continuar.
mkdir -p data
sudo chown 10001 data   # en Linux, para que el usuario del contenedor pueda escribir
docker compose up -d --build
docker compose logs -f
```

---

## Paso 2 · Lo que te va a preguntar (y qué responder)

```text
╔══════════════════════════════════════════════════════════╗
║   Instalador del espaciador de canales de Telegram        ║
╚══════════════════════════════════════════════════════════╝

==> Comprobando el sistema            → instalará python3, venv, pip… si faltan
  ✅ Python 3.13
==> Usuario del servicio              → crea el usuario 'tgbot'
==> Copiando el código a /opt/tg-espaciador
==> Instalando dependencias de Python  → aquí tarda ~30 s
==> Configuración del bot

  Necesito el token del bot.
  Pega el token: 8123456789:AAH...
  Token válido: @mi_bot                      ← ✅ comprobado contra Telegram de verdad

  ¿Cuál es tu ID de Telegram?
  ID: 123456789

  ¿Canal de destino?
  Canal (ej. @micanal): @micanal

==> Creando el servicio
==> Arrancando el bot
  ✅ El bot está corriendo
==> Comprobación final
  ✅ Token válido — soy @mi_bot
  ✅ Canal accesible: @micanal
  ✅ El bot es administrator del canal
  ✅ Permiso 'Publicar mensajes' activo
  ✅ Servicio activo
```

Si algo sale en ❌, justo debajo aparece **qué hacer** (`→ …`). Casi siempre es «añade el bot
como administrador del canal».

**Atajos sin preguntas** (con el token ya guardado en `/opt/tg-espaciador/.env`):

```bash
sudo bash deploy/install.sh --admins 123456789 --channel @micanal --yes
```

Existe `--token`, pero es preferible el modo interactivo para no dejar el token en el historial.
Otras opciones: `--no-start`, `--uninstall`, `--skip-verify` (omite la verificación del token), `--help`.
Si usas `--dir /otra/ruta`, adapta también las rutas de `deploy/tg-espaciador.service` antes de instalar.

---

## Paso 3 · Comprobar que funciona (4 pasos en Telegram)

1. Abre el chat privado con tu bot → **`/start`**
2. **`/canal @tucanal`** ← si no lo pusiste en el instalador (te dice si le faltan permisos)
3. **`/estado`** ← verás canal, cola y próximo post
4. Mándale un texto o una foto → aparece en la cola y se publica cuando toque

Para una prueba **real** de publicación (manda un mensaje al canal e intenta borrarlo):

```bash
cd /opt/tg-espaciador && sudo -u tgbot .venv/bin/python bot.py --doctor --post-test
```

Ese mismo comando, sin `--post-test`, es tu **diagnóstico general**: dice en verde/rojo el token,
las dependencias, el canal, los permisos y el servicio, y por cada rojo indica el remedio.

---

## Si algo falla

| Lo que ves | Qué pasa | Solución |
|---|---|---|
| `Could not resolve hostname vps` | `vps` era un ejemplo, no un host real | usa `root@TU_IP` |
| `Permission denied (publickey)` | no hay clave SSH | `ssh-copy-id root@TU_IP` |
| `Connection refused` / se queda colgado | puerto distinto de 22 o firewall | añade `-p 2222` (o el que use tu proveedor) |
| `El token no es válido` | copiado mal, o caducado | BotFather → `/mybots` → tu bot → *API Token* → *Revoke* y copia el nuevo |
| `❌ El bot NO es administrador` | falta el permiso en el canal | Canal → Administradores → Añadir → tu bot → *Publicar mensajes* |
| `❌ No encuentro el canal` | el `@` no es exacto, o el bot no está dentro | `/canal @usuario_exacto`; el canal debe ser público o el bot estar dentro |
| `⚠️ ADMIN_IDS vacío` | no pusiste tu ID | `sudo bash /opt/tg-espaciador/deploy/install.sh --admins TU_ID` (o re-ejecuta desde tu PC) |
| Servicio `failed` | mira el motivo exacto | `sudo journalctl -u tg-espaciador -n 40 --no-pager` |
| `No JobQueue set up` | instalación incompleta | `sudo bash deploy/install.sh` otra vez (reinstala dependencias) |
| `Conflict: terminated by other getUpdates` | hay dos instancias del bot | detén la instancia duplicada y ejecuta `sudo systemctl restart tg-espaciador` |
| Todo verde pero no publica | está en ventana nocturna o pausado | `/estado` → `/noche off` o `/reanudar` |

¿Atascado? Este comando da el parte completo. Oculta el token y los datos privados antes de compartirlo:

```bash
cd /opt/tg-espaciador && sudo -u tgbot .venv/bin/python bot.py --doctor; sudo journalctl -u tg-espaciador -n 30 --no-pager
```

---

## Después: lo del día a día

```bash
sudo systemctl status tg-espaciador       # ¿está vivo?
sudo journalctl -u tg-espaciador -f       # ver qué hace en vivo
sudo systemctl restart tg-espaciador      # reiniciar
```

| Quiero… | Comando / acción |
|---|---|
| Actualizar el bot | `bash deploy/deploy.sh root@TU_IP` (conserva `.env` y la cola) |
| Cambiar el token | edita `/opt/tg-espaciador/.env` y ejecuta `sudo systemctl restart tg-espaciador` |
| Cambiar el canal | `/canal @tucanal` |
| Copia de seguridad | `sudo sqlite3 /opt/tg-espaciador/data/espaciador.db ".backup '$HOME/espaciador.db'"` |
| Ver los posts en cola sin Telegram | `sudo sqlite3 /opt/tg-espaciador/data/espaciador.db "select id,preview from queue where status='pending'"` |
| Desinstalar (sin borrar datos) | `sudo bash /opt/tg-espaciador/deploy/install.sh --uninstall` |
| Desinstalar del todo | después de desinstalar y respaldar los datos, elimina `/opt/tg-espaciador` y el usuario `tgbot` si solo se usa para este servicio |

Dónde queda todo en el servidor:

```text
/opt/tg-espaciador/.env          token, tu ID, canal  (permisos 600, solo el bot lo lee)
/opt/tg-espaciador/data/         la cola y los ajustes (SQLite)
/opt/tg-espaciador/deploy/       instalador y unidad systemd
/etc/systemd/system/tg-espaciador.service
```

Los comandos del bot (`/estado`, `/cola`, `/intervalo`, `/noche`, `/hecho`…) están en el
[README](README.md#4-comandos).
