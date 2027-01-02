# 🤖 Espaciador de canal de Telegram

Bot que **publica en tu canal respetando un hueco mínimo entre posts** (55 min por defecto),
con ventana nocturna, cola persistente y control total desde Telegram.

> 👉 **Instalación paso a paso, a prueba de fallos: [`INSTALAR.md`](INSTALAR.md)** — un comando,
> sin editar ficheros a mano.

Tú le mandas el contenido por privado al bot y él lo va soltando poco a poco, aunque le
mandes 20 posts de golpe. Un **álbum de fotos/vídeos cuenta como un solo post**: no se
separa.

---

## 1. Las reglas del juego

Cada vez que el bot publica, decide el hueco del siguiente post:

| Situación | Qué hace |
|---|---|
| Han pasado **más** minutos que el hueco desde el último post | Publica en el siguiente ciclo (≤10 s) |
| No han pasado suficientes minutos | Espera lo que falte y publica justo al cumplirse |
| La cola está vacía | No hace nada; el contador no "corre" (si te pasas 3 h sin publicar, el siguiente sale al instante) |
| Está en ventana nocturna (p. ej. 23:00–09:00) | Retiene todo; al reanudar publica respetando el hueco |
| Está pausado (`/pausar`) | Retiene todo hasta `/reanudar` |
| Publicas tú a mano en el canal | Le mandas `/hecho` y reinicia el contador |

El **suelo duro es el mínimo** (`interval_min`, 55 min): el hueco nunca es menor. Con jitter
activo se elige un valor aleatorio entre el mínimo y el máximo (55–70) para que el canal no
parezca un metrónomo.

Ejemplo con 55–70 min y ventana 23:00–09:00:

```
12:04  ✅ publica el post #1        → hueco elegido: 61 min
13:05  ✅ publica el post #2        → hueco elegido: 55 min
14:00  ✅ publica el post #3        → hueco elegido: 70 min
15:10  ✅ publica el post #4        → hueco elegido: 68 min
...    quedan 12 en cola
23:00  🌙 ventana nocturna: se para todo
09:00  ▶️ reanuda: si ya se cumplió el hueco, publica de inmediato
```

---

## 2. Instalación

**Guía completa y a prueba de fallos: [`INSTALAR.md`](INSTALAR.md).** Lo esencial:

| Situación | Comando |
|---|---|
| Tengo el proyecto en mi PC y SSH al servidor | `bash deploy/deploy.sh root@TU_IP` |
| Solo FileZilla / panel del proveedor | subir `tg-espaciador.zip`, `unzip`, `sudo bash deploy/install.sh` |
| Ya tengo la carpeta en el servidor | `sudo bash deploy/install.sh` |
| Probar en mi propio ordenador | `bash deploy/deploy.sh --local` |
| Docker | `cp .env.example .env` + `docker compose up -d --build` |

El instalador (`deploy/install.sh`):

1. instala lo que falte (Python, venv, tzdata…);
2. crea el usuario de servicio `tgbot` y copia el código a `/opt/tg-espaciador`;
3. **te pregunta** el token, tu ID y el canal, y **verifica el token contra Telegram**;
4. crea el servicio systemd, arranca el bot y ejecuta el diagnóstico.

No hace falta editar ningún fichero a mano y se puede repetir cuantas veces quieras: no borra
la cola ni el `.env`. Opciones: `--token`, `--admins`, `--channel`, `--yes`, `--dir`, `--no-start`,
`--skip-verify`, `--uninstall`, `--help`.

Diagnóstico en cualquier momento:

```bash
cd /opt/tg-espaciador && sudo -u tgbot .venv/bin/python bot.py --doctor
sudo -u tgbot .venv/bin/python bot.py --doctor --post-test   # además publica y borra una prueba real
```

Comprueba entorno, dependencias, `.env`, base de datos, token, canal, permisos del bot y estado
del servicio, y por cada ❌ te dice qué hacer.

> ⚠️ `requirements.txt` instala `python-telegram-bot[job-queue]`. **Ese extra es necesario**: sin
> él no existe el planificador interno y el bot no publica nada.

## 3. Configuración (`.env`)

Solo se lee al arrancar. Todo lo demás se cambia en caliente por comandos y se guarda en SQLite.

| Variable | Por defecto | Qué es |
|---|---|---|
| `BOT_TOKEN` | — | Token de BotFather (**obligatorio**) |
| `ADMIN_IDS` | vacío | IDs que pueden usar el bot, separados por comas. **Sin esto nadie puede usarlo** |
| `CHANNEL_ID` | vacío | `@canal` o `-100…`. También se puede fijar con `/canal` |
| `DB_PATH` | `data/espaciador.db` | SQLite con la cola y los ajustes |
| `INTERVAL_MIN` | `55` | Hueco mínimo, en minutos |
| `JITTER_MAX` | `70` | Máximo del hueco aleatorio (`= INTERVAL_MIN` → fijo) |
| `NIGHT_ENABLED` | `1` | Ventana de silencio sí/no |
| `NIGHT_START` / `NIGHT_END` | `23:00` / `09:00` | Ventana de silencio |
| `TZ_NAME` | `Europe/Madrid` | Zona horaria de la ventana nocturna |
| `TICK_SECONDS` | `10` | Cada cuánto revisa si toca publicar |
| `ALBUM_FLUSH_SECONDS` | `2.5` | Espera para agrupar un álbum |
| `LOG_LEVEL` | `INFO` | `DEBUG` para depurar |

Los valores de `.env` solo siembran la BD **la primera vez**; luego manda la BD (comandos).

---

## 4. Comandos

### Uso diario
| Comando | Qué hace |
|---|---|
| *(cualquier mensaje)* | Se encola. Texto, fotos, vídeos, documentos, audio, stickers, álbumes… |
| `/estado` | Canal, cola, último post, hueco elegido, próximo post, noche, pausa |
| `/cola` | Los siguientes posts y la hora estimada de cada uno |
| `/ver 12` · `/borrar 12` · `/subir 12` | Ver / quitar / poner el primero |
| `/saltar` | Manda el siguiente post al final de la cola |
| `/vaciar` | Vacía la cola pendiente |
| `/publicar_ya` | Publica el siguiente ahora, con botón de confirmación |
| `/cancelar_ultimo` | Borra del canal el último publicado y lo devuelve a la cola |
| `/hecho` | "Acabo de publicar a mano": reinicia el contador |
| `/pausar` · `/reanudar` | Parar / reanudar |
| `/origen` | Mostrar u ocultar el autor de los reenvíos |
| `/firma` | Ver y configurar las firmas del canal |
| `/stats` | Pendientes, publicados totales, últimas 24 h, última semana, descartes |

### Ritmo
| Comando | Ejemplo |
|---|---|
| `/intervalo <min> [max]` | `/intervalo 55 70` · `/intervalo 55` (deja el máximo) |
| `/jitter <min> <max>` | `/jitter 55 70` |
| `/jitter off` · `/jitter on` | Fijo en el mínimo · aleatorio mínimo+15 |
| `/noche HH:MM-HH:MM` · `/noche off` | `/noche 23:00-09:00` |
| `/zona <TZ>` | `/zona Europe/Madrid` |
| `/pausar` · `/reanudar` | — |

### Config
| Comando | Qué hace |
|---|---|
| `/canal @micanal` | Fija el destino y **comprueba permisos** del bot en el canal |
| `/avisos on\|off` | Aviso privado tras cada publicación (por defecto on) |
| `/id` | Tu ID, el del chat y el canal configurado (no requiere ser admin) |
| `/ayuda` | Recordatorio de todo |

### Botones de cada post

Los mensajes de confirmación de cada post encolado (y los que abre «👁 Ver») llevan una fila
**👁 Ver · ⬆️ Prioridad · 🗑 Borrar** y otra con las flechas **⬆️ · ⬇️**:

- **⬆️ / ⬇️** suben o bajan el post **un puesto** y muestran su posición actual (p. ej.
  «posición 2 de 5»). El teclado se conserva tras cada pulsación, así que puedes moverlo
  varios puestos seguidos sin que los botones desaparezcan. Si ya está el primero o el
  último, la flecha correspondiente no hace nada.
- **⬆️ Prioridad** envía el post al principio de la cola y también conserva los botones.
- **🗑 Borrar** quita el post de la cola y retira los botones del mensaje.

Estos botones pueden usarlos los administradores de `ADMIN_IDS` y los administradores del
canal destino; `/publicar_ya` sigue siendo solo para `ADMIN_IDS`.

### Origen de los reenvíos y firmas

Al reenviar **al chat privado del bot**, el contenido se publica sin la cabecera de Telegram.
Por ejemplo, con una firma configurada:

> Texto original de la publicación.
>
> 👤 Vía Juma Freeride
>
> 📢 Sigue nuestro canal

La línea «Vía…» va al final del contenido, justo antes de la firma, y lleva solo el nombre del
canal o de la persona, nunca un enlace. Los enlaces que ya vengan en el texto original se
conservan. Los mensajes propios no llevan esa línea.
`/origen texto` activa la atribución y `/origen off` la oculta. Los modos antiguos `auto`
y `reenvio` pasan a `texto` automáticamente. No hace falta vaciar la cola.

**Para sustituir TGsignbot**, consulta primero `/getfooter` en el bot antiguo, desactívalo
con `/off` y configura la firma en el chat privado de Espaciador. No se importa `state.json`.
Solo los administradores de `ADMIN_IDS` pueden cambiar estos ajustes.

| Comando | Función |
|---|---|
| `/setfooter 📢 Sigue nuestro canal` | Sustituye todas las firmas y activa la nueva. Usa el formato de Telegram para insertar enlaces, negrita, etc. |
| `/addfooter 🏔 Comparte esta publicación` | Añade una variante. Al publicar se elige una al azar entre las que caben. |
| `/firma` o `/getfooter` | Muestra las variantes formateadas y su estado. |
| `/separator \n—\n` | Cambia el separador. Usa `/separator \n\n` para recuperar la línea en blanco. |
| `/off` y `/on` | Pausa o reactiva las firmas sin detener la cola ni borrar las variantes. |
| `/clearfooter` | Elimina todas las firmas. |

Las firmas se guardan en SQLite. Se aplican **al publicar**, también a lo que ya está en cola.
En los álbumes de la cola se usa el primer pie con texto o, si no hay ninguno, el primer elemento.
El bot conserva el contenido y omite lo que no cabe (4096 caracteres de texto o 1024 de pie),
dando prioridad al origen. Los stickers y las notas de vídeo no admiten pie.

**Si publicas directamente en el canal** configurado, concede también *Editar mensajes*.
Con las firmas activas, el bot edita textos y pies de publicaciones nuevas, sin añadirlos a la cola.
En álbumes manuales solo edita los elementos que ya tienen pie. No modifica el historial.

Los reenvíos directos al canal no se pueden editar. Por defecto, `/forwardmode skip` los deja
intactos. Con `/forwardmode copy`, firmas activas y permiso *Borrar mensajes*, el bot publica
una copia firmada y después **borra el original**. Cambia el ID del mensaje y no se conservan
sus reacciones ni comentarios. No sustituye álbumes, mensajes protegidos ni mensajes con botones.
Para evitar estos límites, reenvía al chat privado del bot.

### Vista previa de los enlaces

Los textos con enlace se publican con su vista previa grande y debajo del texto, aunque lleven
firma o «👤 Vía» y aunque la hubieras quitado al enviarlos. Si hay varios enlaces, sale la que se
veía en tu mensaje al bot; si no se veía ninguna, la del primero. El enlace de la firma nunca
genera vista previa.

En los reenvíos tampoco la generan los enlaces al canal, grupo o persona de origen, ni las
invitaciones (`t.me/+…`) que traiga el post de un canal o grupo. Se quedan en el texto, y si el
post lleva otro enlace, sale la vista previa de ese.

Telegram no la muestra en fotos, vídeos ni álbumes, y el tamaño grande depende de cada web.
Lo que publicas a mano en el canal conserva la vista previa que tú le pongas.

---

## 5. Cómo funciona por dentro

```
                 Telegram (chat privado)                Telegram (canal)
                          │                                    ▲
   mensajes ──► handlers.py (encola)                          │
                          │                                    │
                          ▼                                    │
                   SQLite: queue  ◄── publisher.py ────────────┘
                   SQLite: settings     (tick cada 10 s)
                          ▲
                          │
        comandos ──► handlers.py (cambian settings en caliente)
```

```
tg-espaciador/
├── bot.py                    # arranque, cableado de handlers y jobs
├── espaciador/
│   ├── settings.py           # .env -> Config (solo lo que no cambia en caliente)
│   ├── db.py                 # SQLite: cola + ajustes (WAL)
│   ├── scheduling.py         # lógica temporal pura (huecos, ventana nocturna, formato)
│   ├── payload.py            # mensaje de Telegram <-> post guardable <-> envío
│   ├── publisher.py          # el "tick": ¿toca publicar? publica y programa el siguiente
│   └── handlers.py           # comandos, entrada de contenido, callbacks de botones
├── tests/                    # pruebas offline (incluye integración con API simulada)
├── deploy/
│   ├── tg-espaciador.service # unidad systemd endurecida
│   └── install.sh            # instalador para Ubuntu
└── requirements.txt
```

Detalles de diseño que conviene conocer:

- **No se guardan ficheros**: los posts se almacenan como JSON con `file_id` de Telegram y el
  texto ya renderizado en HTML. Si mañana borras el mensaje original, el post se publica igual.
  La BD ocupa kilobytes.
- **Un álbum = un post**: los mensajes con el mismo `media_group_id` se agrupan durante
  ~2,5 s y se publican con `sendMediaGroup`, así que no se rompen ni ocupan varios huecos.
- **El hueco se sortea al publicar**, no al encolar: `/estado` te dice exactamente cuál tocó y
  cuándo es el siguiente post. Cambiar `/intervalo` recalcula el hueco pendiente.
- **Un mensaje de Telegram = un post**: el encolado es idempotente por `chat_id` y
  `message_ids`; si el mismo update llega a dos instancias, solo crea una fila. La huella se
  conserva aunque se borre la cola. Si una base antigua ya tiene duplicados, el reclamo cancela
  las filas pendientes repetidas y solo publica una.
- **Sin duplicados por concurrencia**: un mutex global en SQLite serializa las instancias y,
  antes de enviar, el post pasa atómicamente a `publishing`; solo una instancia puede reclamarlo.
  Si el envío falla, vuelve a `pending`
  con su cooldown. Si el proceso se cae antes de iniciar el envío, el reclamo antiguo se
  recupera tras cinco minutos. Si ya se intentó llamar a Telegram, el reclamo ambiguo pasa a
  `error` para revisión manual y no se reenvía automáticamente. Mientras haya un envío en curso
  o ambiguo, la cola se detiene para no publicar el siguiente post a ciegas. Si Telegram respondió
  pero no se puede guardar el estado en SQLite, el post queda en `publishing` hasta esa recuperación.
- **Errores**: `429` → espera lo que diga Telegram; canal sin permisos → pausa de 10 min y aviso;
  post roto → 3 intentos y se descarta avisando. Una caída de red o timeout ambiguo conserva el
  claim y pasa a revisión manual, en lugar de reintentarse y duplicar el mensaje.
- Al arrancar borra cualquier webhook (polling y webhook no conviven) y te manda un mensaje de
  "arrancado" con el resumen.

### Base de datos

```sql
queue(id, created_at, payload JSON, preview, status, priority, attempts, published_at, message_ids, error, claimed_at, claim_token, source_key, send_started_at)
settings(key, value)
source_messages(source_key PRIMARY KEY, queue_id)
```

Backup: `sudo cp /opt/tg-espaciador/data/espaciador.db{,.bak}` (o `sqlite3 … ".backup"`).
Restaurar la cola es copiar el fichero.

---

## 6. Pruebas

No necesitan token ni red:

```bash
python3 tests/test_logic.py      # huecos, ventana nocturna, prioridades, errores
python3 tests/test_handlers.py   # comandos y botones con objetos falsos
python3 tests/test_e2e.py        # app real + API de Telegram simulada en localhost
bash tests/run_all.sh            # las tres
```

`test_e2e.py` levanta un servidor HTTP que imita la Bot API y mete `Update` reales en la
aplicación: comprueba el encolado, el álbum como media group, que no publica antes de tiempo,
`/publicar_ya` con callback, la ventana nocturna y que las flechas ⬆️⬇️ conservan el teclado
al editar el mensaje.

---

## 7. Problemas típicos

| Síntoma | Causa / solución |
|---|---|
| `Conflict: terminated by other getUpdates request` | Hay otra instancia corriendo (o un webhook). `sudo systemctl stop`, mata duplicados, `pkill -f bot.py`. El bot ya borra el webhook al arrancar |
| `No JobQueue set up` / no publica nunca | Falta el extra: `pip install "python-telegram-bot[job-queue]"` |
| "No estás autorizado" | Tu ID no está en `ADMIN_IDS`. Manda `/id` y añádelo, luego `systemctl restart` |
| Avisos de "Telegram rechaza el canal" | El bot no es admin, o es admin sin *Publicar mensajes*, o lo han echado del canal |
| `/cancelar_ultimo` no borra | Falta el permiso *Borrar mensajes* para el bot en el canal |
| Publica antes de lo que quieres | Revisa `/estado`: con jitter puede tocar 55 aunque el máximo sea 70. Usa `/jitter off` o sube `/intervalo` |
| Publica justo después de un post tuyo | El bot solo mide desde sus propios posts: manda `/hecho` al publicar a mano |
| Nada sale de noche | Es la ventana nocturna: `/noche off` para desactivarla |
| Cambio el `.env` y no pasa nada | Los ajustes viven en la BD. Cámbialos por comando, o borra `data/espaciador.db` para resembrar |

---

## 8. Ideas para ampliarlo

- **Varios canales**: la BD ya está lista (añadir `channel` a `queue` y un índice por canal).
- **Hora exacta**: campo `scheduled_at` por post y que el tick lo respete.
- **Fusionar mensajes seguidos**: si mandas texto + foto en <5 s, unirlos en un post con pie.
- **Editar antes de publicar**: guardar el `message_id` y usar `editMessageText` sobre el original.
- **Borrar el original del chat privado** tras publicar, para que no se llene.
- **Reordenar arrastrando y soltando**: por ahora se hace a pulsos con ⬆️⬇️.
- **Vista previa**: publicar en un canal privado de pruebas antes del canal real.

---

## 9. Chuleta de operación

```bash
sudo systemctl status tg-espaciador        # estado
sudo journalctl -u tg-espaciador -f        # logs en vivo
sudo journalctl -u tg-espaciador -n 200    # últimas 200 líneas
sudo systemctl restart tg-espaciador       # reiniciar
sudo systemctl stop tg-espaciador          # parar
cd /opt/tg-espaciador && sudo -u tgbot .venv/bin/python bot.py --doctor   # diagnóstico
bash deploy/deploy.sh root@TU_IP           # actualizar desde tu PC
sudo bash deploy/install.sh --uninstall    # quitar el servicio (conserva los datos)
```

Actualizar código: vuelve a lanzar `sudo bash deploy/install.sh` (no toca `.env` ni `data/`)
y luego `sudo systemctl restart tg-espaciador`.
