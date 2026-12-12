"""`bot.py --doctor`: diagnóstico de instalación en un vistazo.

Comprueba dependencias, token, base de datos, canal, permisos del bot y servicio,
y por cada fallo dice qué hacer. No modifica nada (salvo con --post-test, que manda
un mensaje de prueba al canal y lo borra).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

OK = "✅"
WARN = "⚠️ "
BAD = "❌"

A = "\033[32m" if sys.stdout.isatty() else ""
R = "\033[31m" if sys.stdout.isatty() else ""
Y = "\033[33m" if sys.stdout.isatty() else ""
B = "\033[1m" if sys.stdout.isatty() else ""
Z = "\033[0m" if sys.stdout.isatty() else ""

problems: list[str] = []
warnings: list[str] = []


def line(icon: str, label: str, detail: str = "") -> None:
    color = ""
    if icon == BAD:
        color = R
    elif icon.strip() == "⚠️":
        color = Y
    elif icon == OK:
        color = A
    print(f"  {color}{icon}{Z} {label}{(' — ' + detail) if detail else ''}")


def fail(label: str, hint: str) -> None:
    line(BAD, label)
    print(f"     {B}→ {hint}{Z}")
    problems.append(label)


def warn(label: str, hint: str = "") -> None:
    line(WARN, label)
    if hint:
        print(f"     → {hint}")
    warnings.append(label)


def mask(token: str) -> str:
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}…{token[-3:]}"


def _systemctl(*args: str) -> Optional[str]:
    if not shutil.which("systemctl"):
        return None
    try:
        out = subprocess.run(
            ["systemctl", *args], capture_output=True, text=True, timeout=10
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if out.returncode != 0:
        return None
    return (out.stdout or out.stderr).strip()


async def run_doctor(cfg, post_test: bool = False) -> int:
    print(f"\n{B}── Diagnóstico del espaciador ──{Z}\n")

    # 1. Python y dependencias ------------------------------------------------
    print(f"{B}1. Entorno{Z}")
    py = sys.version_info
    if py >= (3, 9):
        line(OK, f"Python {py.major}.{py.minor}.{py.micro}")
    else:
        fail(f"Python {py.major}.{py.minor}", "necesitas Python 3.9 o superior (Ubuntu 22.04+ ya lo trae)")

    try:
        import telegram

        line(OK, f"python-telegram-bot {telegram.__version__}")
    except ImportError:
        fail("python-telegram-bot no instalado", "pip install -r requirements.txt")

    try:
        import apscheduler

        line(OK, f"APScheduler {apscheduler.__version__} (planificador)")
    except ImportError:
        fail(
            "Falta el planificador (APScheduler)",
            'pip install "python-telegram-bot[job-queue]"  — sin esto el bot no publica nunca',
        )

    try:
        import zoneinfo

        zoneinfo.ZoneInfo(cfg.timezone)
        line(OK, f"Zona horaria {cfg.timezone}")
    except Exception as exc:  # noqa: BLE001
        fail(f"Zona horaria inválida ({cfg.timezone}): {exc}", "usa algo como Europe/Madrid")

    # 2. Configuración -------------------------------------------------------
    print(f"\n{B}2. Configuración (.env){Z}")
    env_path = Path(".env")
    if env_path.is_file():
        line(OK, f".env encontrado en {env_path.resolve()}")
    else:
        warn("No hay .env en el directorio actual", "se están usando variables de entorno del sistema")
    line(OK, f"Token: {mask(cfg.token)}")
    if cfg.admin_ids:
        line(OK, f"ADMIN_IDS: {cfg.admin_ids}")
    else:
        warn(
            "ADMIN_IDS vacío: nadie podrá usar el bot",
            "mándale /id al bot y añade tu número con:  sudo bash deploy/install.sh --admins TU_ID",
        )
    if cfg.channel:
        line(OK, f"CHANNEL_ID: {cfg.channel}")
    else:
        warn("Sin canal configurado", "se puede fijar con /canal @micanal desde Telegram")

    # 3. Base de datos -------------------------------------------------------
    print(f"\n{B}3. Base de datos{Z}")
    from .db import Store

    try:
        store = Store(cfg.db_path)
        line(OK, f"SQLite accesible en {cfg.db_path}")
        print(
            f"     intervalos {store.get('interval_min')}–{store.get('jitter_max')} min · "
            f"noche {'sí' if store.get_bool('night_enabled') else 'no'} "
            f"{store.get('night_start')}–{store.get('night_end')} · "
            f"{store.count_pending()} en cola"
        )
        canal_bd = store.get("channel") or ""
    except Exception as exc:  # noqa: BLE001
        fail(f"No puedo abrir la base de datos: {exc}", f"revisa permisos de {cfg.db_path} (debe poder escribir el usuario del servicio)")
        store = None
        canal_bd = ""

    # 4. Token / conexión ----------------------------------------------------
    print(f"\n{B}4. Conexión con Telegram{Z}")
    from telegram import Bot
    from telegram.error import BadRequest, Forbidden, InvalidToken, NetworkError, TelegramError

    bot = Bot(cfg.token)
    me = None
    try:
        me = await bot.get_me()
        line(OK, f"Token válido — soy @{me.username} (id {me.id})")
    except InvalidToken:
        fail("Token inválido", "cópialo otra vez de @BotFather (formato 123456:ABC-DEF...)")
    except NetworkError as exc:
        fail(f"Sin conexión a api.telegram.org: {exc}", "revisa la red/DNS del servidor (curl -s https://api.telegram.org)")
    except TelegramError as exc:
        fail(f"Error hablando con Telegram: {exc}", "vuelve a intentarlo en un minuto")

    # 5. Canal ---------------------------------------------------------------
    print(f"\n{B}5. Canal de destino{Z}")
    channel = canal_bd or cfg.channel
    if me is None:
        warn("No se puede comprobar el canal sin token válido")
    elif not channel:
        warn(
            "Sin canal configurado",
            "en Telegram: abre el chat con el bot, manda /canal @tucanal",
        )
    else:
        try:
            chat = await bot.get_chat(channel)
            nombre = f"@{chat.username}" if getattr(chat, "username", None) else chat.title
            line(OK, f"Canal accesible: {nombre} ({chat.id}, {chat.type})")
            member = await bot.get_chat_member(chat.id, me.id)
            status = getattr(member, "status", "?")
            can_post = getattr(member, "can_post_messages", None)
            can_delete = getattr(member, "can_delete_messages", None)
            if status in {"administrator", "creator"}:
                line(OK, f"El bot es {status} del canal")
            else:
                fail(
                    f"El bot NO es administrador (status: {status})",
                    "Canal → Administradores → Añadir → tu bot → activa 'Publicar mensajes'",
                )
            if chat.type == "channel":
                if can_post is False:
                    fail(
                        "Es administrador pero SIN permiso para publicar",
                        "edita los permisos del bot en el canal y activa 'Publicar mensajes'",
                    )
                elif can_post:
                    line(OK, "Permiso 'Publicar mensajes' activo")
            if can_delete is False:
                warn(
                    "Sin permiso 'Borrar mensajes'",
                    "/cancelar_ultimo no podrá deshacer publicaciones (el resto funciona)",
                )
            elif can_delete:
                line(OK, "Permiso 'Borrar mensajes' activo")
        except BadRequest as exc:
            fail(
                f"No encuentro el canal '{channel}': {exc}",
                "usa /canal @usuario_exacto (o /canal -1001234567890) y comprueba que el bot está dentro",
            )
        except Forbidden as exc:
            fail(f"Sin acceso al canal: {exc}", "añade el bot como administrador del canal")
        except TelegramError as exc:
            fail(f"Error comprobando el canal: {exc}", "reinténtalo")

        if post_test and problems == []:
            print("\n  Probando a publicar de verdad…")
            try:
                msg = await bot.send_message(
                    chat_id=channel,
                    text="🧪 Mensaje de prueba del espaciador. Se borrará en 3 segundos.",
                    disable_notification=True,
                )
                line(OK, "Publicación de prueba enviada")
                await asyncio.sleep(3)
                try:
                    await bot.delete_message(chat_id=channel, message_id=msg.message_id)
                    line(OK, "Mensaje de prueba borrado")
                except TelegramError:
                    warn("No pude borrar el mensaje de prueba", "falta permiso 'Borrar mensajes'; bórralo a mano")
            except TelegramError as exc:
                fail(f"No se pudo publicar en el canal: {exc}", "revisa permisos y que el bot siga en el canal")

    # 6. Servicio ------------------------------------------------------------
    print(f"\n{B}6. Servicio (systemd){Z}")
    unidad = _systemctl("cat", "tg-espaciador.service")
    if unidad is None:
        warn(
            "El servicio tg-espaciador.service no está instalado",
            "sudo bash deploy/install.sh",
        )
    else:
        line(OK, "Unidad systemd instalada")
        estado = _systemctl("is-active", "tg-espaciador")
        if estado == "active":
            line(OK, "Servicio activo")
        elif estado:
            fail(f"Servicio {estado}", "sudo journalctl -u tg-espaciador -n 50 --no-pager")
        enabled = _systemctl("is-enabled", "tg-espaciador")
        if enabled == "enabled":
            line(OK, "Arranca solo al reiniciar el servidor")
        else:
            warn("El servicio no está habilitado al arranque", "sudo systemctl enable tg-espaciador")

    # Resumen ----------------------------------------------------------------
    print(f"\n{B}── Resumen ──{Z}")
    if problems:
        print(f"  {R}{len(problems)} problema(s) que impiden funcionar:{Z}")
        for p in problems:
            print(f"   • {p}")
        print(f"\n  Corrige lo anterior y vuelve a ejecutar:  {B}python bot.py --doctor{Z}")
        if store:
            store.close()
        return 1
    if warnings:
        print(f"  {Y}{len(warnings)} aviso(s), el bot puede funcionar:{Z}")
        for w in warnings:
            print(f"   • {w}")
    else:
        print(f"  {A}Todo correcto.{Z}")
    print("\n  En Telegram: /start · /estado · /canal @tucanal · manda un post de prueba\n")
    if store:
        store.close()
    return 0
