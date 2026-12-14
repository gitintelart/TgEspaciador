#!/usr/bin/env python3
"""Arranque del bot espaciador de Telegram.

Uso:
    python bot.py           # arranca el bot (polling)
    python bot.py --check   # valida configuración, BD y token, y sale
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time

from telegram import BotCommand
from telegram.error import InvalidToken, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from espaciador.db import Store
from espaciador.doctor import run_doctor
from espaciador.handlers import Handlers
from espaciador.publisher import Publisher
from espaciador.settings import Config

log = logging.getLogger("espaciador")

COMANDOS = [
    BotCommand("estado", "Resumen: cola, próximo post, intervalo"),
    BotCommand("cola", "Ver los siguientes posts y cuándo tocan"),
    BotCommand("publicar_ya", "Publicar el siguiente ahora mismo"),
    BotCommand("ver", "Ver el detalle de un post"),
    BotCommand("borrar", "Quitar un post de la cola"),
    BotCommand("subir", "Poner un post el primero"),
    BotCommand("saltar", "Mandar el siguiente al final"),
    BotCommand("vaciar", "Vaciar la cola"),
    BotCommand("cancelar_ultimo", "Borrar del último publicado y devolverlo a la cola"),
    BotCommand("intervalo", "Cambiar el hueco mínimo (min)"),
    BotCommand("jitter", "Hueco aleatorio min-max o fijo"),
    BotCommand("noche", "Ventana de silencio, p. ej. 23:00-09:00"),
    BotCommand("hecho", "Acabo de publicar a mano (reinicia el contador)"),
    BotCommand("pausar", "Parar las publicaciones"),
    BotCommand("reanudar", "Reanudar las publicaciones"),
    BotCommand("canal", "Configurar el canal destino"),
    BotCommand("zona", "Zona horaria"),
    BotCommand("avisos", "Avisos de publicación on/off"),
    BotCommand("origen", "Mantener el canal/usuario de origen al reenviar"),
    BotCommand("firma", "Ver las firmas del canal y sus opciones"),
    BotCommand("setfooter", "Establecer o reemplazar la firma"),
    BotCommand("addfooter", "Añadir una variante de firma"),
    BotCommand("stats", "Estadísticas"),
    BotCommand("ayuda", "Ayuda"),
]


def bootstrap(store: Store, cfg: Config) -> None:
    """Siembra los ajustes de la BD desde .env solo la primera vez."""
    if store.get("_bootstrapped") == "1":
        if not store.get("channel") and cfg.channel:
            store.set("channel", cfg.channel)
        return
    store.set_many(
        {
            "interval_min": max(1, cfg.interval_min),
            "jitter_max": max(cfg.interval_min, cfg.jitter_max),
            "night_enabled": "1" if cfg.night_enabled else "0",
            "night_start": cfg.night_start,
            "night_end": cfg.night_end,
            "timezone": cfg.timezone,
            "channel": cfg.channel,
            "_bootstrapped": "1",
        }
    )
    log.info("Ajustes iniciales cargados desde .env")


async def _check(cfg: Config) -> int:
    """Validación previa al despliegue: no arranca el polling."""
    print("── Comprobación de configuración ──")
    print(f"  token:        {'ok' if ':' in cfg.token else 'FORMATO RARO'}")
    print(f"  ADMIN_IDS:    {cfg.admin_ids or '¡VACÍO! (nadie podrá usar el bot)'}")
    print(f"  CHANNEL_ID:   {cfg.channel or '(se configura con /canal)'}")
    print(f"  DB_PATH:      {cfg.db_path}")
    print(f"  Zona horaria: {cfg.timezone}")
    print(f"  Intervalo:    {cfg.interval_min}–{cfg.jitter_max} min")
    print(
        f"  Noche:        {'sí' if cfg.night_enabled else 'no'} "
        f"{cfg.night_start}–{cfg.night_end}"
    )

    store = Store(cfg.db_path)
    bootstrap(store, cfg)
    print(f"  SQLite:       ok ({store.count_pending()} pendientes en cola)")
    store.close()

    try:
        from telegram import Bot

        me = await Bot(cfg.token).get_me()
        print(f"  getMe():      ok -> @{me.username} (id {me.id})")
    except TelegramError as exc:
        print(f"  getMe():      FALLO -> {exc}")
        return 1
    except Exception as exc:  # red, DNS...
        print(f"  getMe():      FALLO de red -> {exc}")
        return 1
    print("Todo listo ✅")
    return 0


def build_application(cfg: Config) -> Application:
    store = Store(cfg.db_path)
    bootstrap(store, cfg)

    publisher = Publisher(store, bot=None, admin_ids=cfg.admin_ids)  # bot se inyecta abajo

    app = ApplicationBuilder().token(cfg.token).build()
    publisher.bot = app.bot
    handlers = Handlers(store, publisher, cfg)

    # Accesibles desde los tests y desde futuras extensiones
    app.bot_data["store"] = store
    app.bot_data["publisher"] = publisher
    app.bot_data["handlers"] = handlers

    add = app.add_handler
    add(MessageHandler(filters.UpdateType.CHANNEL_POST, handlers.on_channel_post))
    add(CommandHandler(["firma", "setfooter", "addfooter", "getfooter", "clearfooter",
                        "separator", "on", "off", "forwardmode"], handlers.cmd_firma,
                       filters=filters.ChatType.PRIVATE))
    add(CommandHandler(["start", "ayuda", "help"], handlers.cmd_start))
    add(CommandHandler(["estado", "status"], handlers.cmd_estado))
    add(CommandHandler(["cola", "lista", "queue"], handlers.cmd_cola))
    add(CommandHandler("ver", handlers.cmd_ver))
    add(CommandHandler(["borrar", "del"], handlers.cmd_borrar))
    add(CommandHandler(["vaciar", "limpiar"], handlers.cmd_vaciar))
    add(CommandHandler("subir", handlers.cmd_subir))
    add(CommandHandler("saltar", handlers.cmd_saltar))
    add(CommandHandler(["publicar_ya", "ahora", "publicar"], handlers.cmd_publicar_ya))
    add(CommandHandler(["cancelar_ultimo", "deshacer"], handlers.cmd_cancelar_ultimo))
    add(CommandHandler("intervalo", handlers.cmd_intervalo))
    add(CommandHandler("jitter", handlers.cmd_jitter))
    add(CommandHandler(["noche", "silencio"], handlers.cmd_noche))
    add(CommandHandler(["zona", "timezone"], handlers.cmd_zona))
    add(CommandHandler(["hecho", "marcar"], handlers.cmd_hecho))
    add(CommandHandler("pausar", handlers.cmd_pausar))
    add(CommandHandler("reanudar", handlers.cmd_reanudar))
    add(CommandHandler(["canal", "channel"], handlers.cmd_canal))
    add(CommandHandler(["origen", "fuente"], handlers.cmd_origen))
    add(CommandHandler("avisos", handlers.cmd_avisos))
    add(CommandHandler("stats", handlers.cmd_stats))
    add(CommandHandler("id", handlers.cmd_id))
    add(CallbackQueryHandler(handlers.on_callback))

    contenido = (
        filters.ChatType.PRIVATE
        & ~filters.COMMAND
        & ~filters.StatusUpdate.ALL
        & (
            filters.TEXT
            | filters.PHOTO
            | filters.VIDEO
            | filters.ANIMATION
            | filters.Document.ALL
            | filters.AUDIO
            | filters.VOICE
            | filters.VIDEO_NOTE
            | filters.Sticker.ALL
        )
    )
    add(MessageHandler(contenido, handlers.on_text_content))

    # El tick que decide si toca publicar
    app.job_queue.run_repeating(
        publisher.tick_job,
        interval=cfg.tick_seconds,
        first=5,
        name="tick",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )
    # Cierre de álbumes (agrupa los mensajes que llegan juntos)
    app.job_queue.run_repeating(
        handlers.flush_albums_job,
        interval=1,
        first=1.5,
        name="albums",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    async def post_init(app_: Application) -> None:
        # Por si en algún momento se configuró un webhook: polling y webhook no conviven
        try:
            await app_.bot.delete_webhook(drop_pending_updates=False)
        except TelegramError as exc:
            log.warning("No se pudo borrar el webhook: %s", exc)
        try:
            await app_.bot.set_my_commands(COMANDOS)
        except TelegramError as exc:
            log.warning("No se pudo fijar el menú de comandos: %s", exc)
        try:
            me = await app_.bot.get_me()
            log.info("Conectado como @%s (id %s)", me.username, me.id)
        except TelegramError as exc:
            log.error("No se pudo validar el token: %s", exc)

        canal = store.get("channel") or "(sin canal: usa /canal @micanal)"
        await publisher.notify(
            "🤖 <b>Espaciador arrancado</b>\n"
            f"• Canal: <code>{canal}</code>\n"
            f"• Estado: {'pausado' if store.get_bool('paused') else 'activo'}\n"
            f"• Cola: {store.count_pending()} pendientes\n"
            f"• Hueco: {store.get('interval_min')}–{store.get('jitter_max')} min\n"
            f"• Hora del servidor: {time.strftime('%Y-%m-%d %H:%M:%S')}"
        )

    app.post_init = post_init
    return app


def main() -> int:
    cfg = Config.load()
    logging.basicConfig(
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        level=getattr(logging, cfg.log_level, logging.INFO),
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if "--doctor" in sys.argv:
        return asyncio.run(run_doctor(cfg, post_test="--post-test" in sys.argv))

    if "--check" in sys.argv:
        return asyncio.run(_check(cfg))

    app = build_application(cfg)
    log.info("Arrancando el bot (polling)…")
    try:
        app.run_polling(allowed_updates=["message", "callback_query", "channel_post"], drop_pending_updates=False)
    except InvalidToken:
        log.error(
            "TOKEN INVÁLIDO: Telegram rechaza el BOT_TOKEN del fichero .env. "
            "Cópialo de nuevo desde @BotFather (/mybots → API Token) y reinicia el servicio. "
            "También puedes repetir el instalador: sudo bash deploy/install.sh"
        )
        return 2
    except TelegramError as exc:
        log.error("No se pudo arrancar por un error de Telegram: %s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("Detenido a mano.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
