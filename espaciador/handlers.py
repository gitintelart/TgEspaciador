"""Comandos y entrada de contenido.

Todo se controla desde el chat privado con el bot. Solo los IDs de ADMIN_IDS
pueden usarlo.
"""

from __future__ import annotations

import json
import logging
import time
from functools import wraps
from html import escape
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, Update

try:  # PTB >= 20.7 renombró ChatMember a ChatMemberMember/ChatMemberAdministrator...
    from telegram import ChatMemberAdministrator, ChatMemberOwner
except ImportError:  # pragma: no cover
    ChatMemberAdministrator = ChatMemberOwner = ()  # type: ignore
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from .db import Store
from .payload import (
    MAX_CAPTION,
    MAX_TEXT,
    attribution_text,
    detect_media_type,
    link_of,
    send_payload,
    with_attribution,
    UnsupportedContent,
    origin_label,
    payload_from_album,
    payload_from_message,
    preview_of,
    validate,
)
from .publisher import Publisher
from .scheduling import fmt_ts, humanize_delta, parse_hhmm, parse_range, next_window_start_ts
from .settings import Config
from .signatures import Signatures, visible

log = logging.getLogger(__name__)

AYUDA = """<b>Espaciador de canal</b> — publica en la cola respetando un hueco mínimo.

<b>Contenido</b>
Mándame (o reenvíame) cualquier cosa por aquí y la apilo. Un álbum de fotos/vídeos cuenta como <i>un solo post</i>.

<b>Cola</b>
/cola — siguientes posts y cuándo tocan
/ver <code>id</code> — detalle de un post
/borrar <code>id</code> — quitar de la cola
/vaciar — vaciar la cola pendiente
/subir <code>id</code> — poner el primero
/saltar — mandar el siguiente al final
/publicar_ya — publicar ahora (con confirmación)
/cancelar_ultimo — borrar del canal el último y devolverlo a la cola

<b>Ritmo</b>
/estado — resumen completo
/intervalo <code>55</code> o <code>55 70</code> — hueco mínimo / máximo
/jitter <code>55 70</code> | /jitter off — aleatorio o fijo
/noche <code>23:00-09:00</code> | /noche off — ventana de silencio
/zona <code>Europe/Madrid</code> — zona horaria
/hecho — acabo de publicar a mano: reinicia el contador
/pausar · /reanudar

<b>Config</b>
/canal <code>@micanal</code> — canal destino (debe ser admin)
/avisos on|off — aviso tras cada publicación
/origen — qué hacer con el canal/usuario de origen de lo reenviado
/firma — ver y configurar las firmas del canal
/setfooter texto — sustituir la firma · /addfooter texto — añadir variante
/stats — estadísticas
/id — tu ID y el del chat
"""


def admin_required(func):
    @wraps(func)
    async def wrapper(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        msg = update.effective_message
        if user is None:
            return None
        if not self.cfg.admin_ids:
            await msg.reply_text(
                "⚙️ El bot aún no tiene administradores configurados.\n\n"
                f"Tu ID de usuario es <code>{user.id}</code>.\n"
                "Añádelo a <code>ADMIN_IDS</code> en el fichero .env y reinicia el servicio.",
                parse_mode=ParseMode.HTML,
            )
            return None
        if user.id not in self.cfg.admin_ids:
            await msg.reply_text(
                "⛔️ No estás autorizado.\n"
                f"Tu ID de usuario es <code>{user.id}</code> (por si quieres añadirlo a ADMIN_IDS).",
                parse_mode=ParseMode.HTML,
            )
            return None
        return await func(self, update, context)

    return wrapper


class Handlers:
    def __init__(self, store: Store, publisher: Publisher, cfg: Config) -> None:
        self.store = store
        self.pub = publisher
        self.cfg = cfg
        # media_group_id -> {"messages": [...], "last": ts}
        self._albums: dict[str, dict] = {}

    # ==================================================================
    # Utilidades internas
    # ==================================================================
    @property
    def tz(self) -> str:
        return self.pub.tz()

    def _is_admin(self, update: Update) -> bool:
        user = update.effective_user
        return bool(user and self.cfg.admin_ids and user.id in self.cfg.admin_ids)

    async def _is_channel_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
        """True si el usuario es administrador (o creador) del canal destino configurado."""
        user = update.effective_user
        target = self.store.get("channel")
        if not user or not target:
            return False
        try:
            member = await context.bot.get_chat_member(target, user.id)
        except TelegramError as exc:
            log.debug("No pude comprobar si %s es admin del canal %s: %s", user.id, target, exc)
            return False
        return getattr(member, "status", "") in {"administrator", "creator"}

    def _interval(self) -> int:
        return self.pub.interval()

    def _jitter(self) -> int:
        return self.pub.jitter_max()

    def _gap_label(self) -> str:
        if self._jitter() > self._interval():
            return f"{self._interval()}–{self._jitter()} min (aleatorio)"
        return f"{self._interval()} min (fijo)"

    def _avg_gap(self) -> float:
        lo, hi = self._interval(), self._jitter()
        return (lo + hi) / 2 * 60 if hi > lo else lo * 60

    def _cancel_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("✅ Publicar ahora", callback_data="pub:yes"),
                InlineKeyboardButton("❌ No", callback_data="pub:no"),
            ]]
        )

    def _item_keyboard(self, item_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("👁 Ver", callback_data=f"ver:{item_id}"),
                InlineKeyboardButton("⬆️ Prioridad", callback_data=f"prio:{item_id}"),
                InlineKeyboardButton("🗑 Borrar", callback_data=f"del:{item_id}"),
            ], [
                InlineKeyboardButton("⬆️", callback_data=f"up:{item_id}"),
                InlineKeyboardButton("⬇️", callback_data=f"down:{item_id}"),
            ]]
        )

    async def _edit_item_message(self, query, item_id: int, text: str) -> None:
        """Edita el texto conservando el teclado del post (editMessageText lo quita si se omite)."""
        try:
            await query.edit_message_text(text, reply_markup=self._item_keyboard(item_id))
        except BadRequest as exc:
            # Pulsar dos veces la misma acción puede no cambiar ni texto ni teclado.
            if "Message is not modified" not in str(exc):
                raise

    def _next_line(self, now: Optional[float] = None) -> str:
        now = now if now is not None else time.time()
        next_at = self.store.get_float("next_publish_at")
        if not self.store.count_pending():
            return "— (cola vacía)"
        if self.pub.is_night_now(now):
            ends = self.pub.night_ends_at(now)
            return (
                f"ventana nocturna, se reanuda {fmt_ts(ends, self.tz, now) if ends else 'al terminar'}"
            )
        if next_at and next_at > now:
            return fmt_ts(next_at, self.tz, now)
        return "ahora mismo (en cuanto revise la cola)"

    # ==================================================================
    # Entrada de contenido
    # ==================================================================
    async def on_text_content(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Puede encolar contenido un admin configurado (ADMIN_IDS) o un admin del canal destino.
        if not self._is_admin(update) and not await self._is_channel_admin(update, context):
            user = update.effective_user
            await update.effective_message.reply_text(
                "⛔️ No estás autorizado.\n"
                f"Tu ID de usuario es <code>{user.id}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return

        message: Message = update.effective_message
        warning = validate(message)
        if warning:
            await message.reply_text(warning)
            return

        if message.media_group_id:
            entry = self._albums.setdefault(
                str(message.media_group_id), {"messages": [], "last": time.time()}
            )
            entry["messages"].append(message)
            entry["last"] = time.time()
            return  # la confirmación sale al cerrar el álbum

        try:
            payload = payload_from_message(message)
        except UnsupportedContent as exc:
            await message.reply_text(f"No sé publicar eso: {exc}")
            return

        item_id = self.store.enqueue(payload, preview_of(payload))
        if item_id is None:
            await message.reply_text(
                "ℹ️ Este mensaje ya estaba registrado; no se ha creado un post duplicado."
            )
            return
        await self._confirm(message, item_id, preview_of(payload))

    async def flush_albums_job(self, _context=None) -> None:
        """Cierra los álbumes que llevan quietos unos segundos y los encola."""
        now = time.time()
        for group_id, entry in list(self._albums.items()):
            if now - entry["last"] < self.cfg.album_flush_seconds:
                continue
            self._albums.pop(group_id, None)
            messages: list[Message] = entry["messages"]
            if not messages:
                continue
            try:
                payload = payload_from_album(messages)
            except UnsupportedContent as exc:
                await messages[-1].reply_text(f"No sé publicar este álbum: {exc}")
                continue
            item_id = self.store.enqueue(payload, preview_of(payload))
            if item_id is None:
                await messages[-1].reply_text(
                    "ℹ️ Este álbum ya estaba registrado; no se ha creado un post duplicado."
                )
                continue
            await self._confirm(messages[-1], item_id, preview_of(payload))

    async def _confirm(self, message: Message, item_id: int, preview: str) -> None:
        pending = self.store.count_pending()
        now = time.time()
        await message.reply_text(
            f"✅ Encolado como <b>#{item_id}</b> · {escape(preview)}\n"
            f"📚 Pendientes: {pending}\n"
            f"⏭ Tocaría: {self._next_line(now)}",
            parse_mode=ParseMode.HTML,
            reply_markup=self._item_keyboard(item_id),
        )

    # ==================================================================
    # Comandos: estado y cola
    # ==================================================================
    @admin_required
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(AYUDA, parse_mode=ParseMode.HTML)

    cmd_ayuda = cmd_start

    @admin_required
    async def cmd_estado(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        now = time.time()
        channel = self.store.get("channel") or "(sin configurar)"
        paused = self.store.get_bool("paused", False)
        pending = self.store.count_pending()
        last = self.store.get_float("last_publish_at")
        next_at = self.store.get_float("next_publish_at")
        gap = self.store.get_float("last_gap_seconds")
        night_on = self.store.get_bool("night_enabled", False)
        night_txt = (
            f"{self.store.get('night_start')}–{self.store.get('night_end')} ({self.tz})"
            if night_on
            else "desactivada"
        )
        lines = [
            "📊 <b>Estado</b>",
            f"• Canal: <code>{escape(channel)}</code>",
            f"• Funcionamiento: {'⏸ pausado' if paused else '▶️ activo'}",
            f"• Cola: <b>{pending}</b> pendientes",
            f"• Último post: {fmt_ts(last, self.tz, now) if last else 'nunca'}",
            f"• Hueco configurado: {self._gap_label()}",
        ]
        if last and gap:
            lines.append(f"• Hueco elegido para el siguiente: {gap / 60:.0f} min")
        lines.append(f"• Próximo post: <b>{self._next_line(now)}</b>")
        lines.append(f"• Noche: {night_txt}")
        if night_on:
            if self.pub.is_night_now(now):
                lines.append("  ↳ 🌙 ahora mismo en ventana de silencio")
            else:
                start = parse_hhmm(self.store.get("night_start") or "23:00")
                lines.append(
                    f"  ↳ próxima pausa: {fmt_ts(next_window_start_ts(now, self.tz, start), self.tz, now)}"
                )
        lines.append(f"• Avisos de publicación: {'sí' if self.store.get_bool('notify_publish', True) else 'no'}")
        signatures = Signatures.load(self.store)
        lines.append(f"• Firmas activas: {len(signatures.options) if signatures.enabled else 0} (/firma)")
        lines.append(f"• Origen de lo reenviado: {self.store.get('origin_mode') or 'texto'}")
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    @admin_required
    async def cmd_cola(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        limit = 10
        if context.args:
            try:
                limit = max(1, min(50, int(context.args[0])))
            except ValueError:
                pass
        rows = self.store.pending(limit)
        if not rows:
            await update.effective_message.reply_text("📭 La cola está vacía.")
            return

        now = time.time()
        next_at = self.store.get_float("next_publish_at")
        eta = next_at if next_at > now else now
        avg = self._avg_gap()
        lines = [f"📚 <b>Cola</b> ({self.store.count_pending()} pendientes)"]
        if self.store.get_bool("paused", False):
            lines.append("⏸ pausado — no se publicará nada hasta /reanudar")
        for idx, row in enumerate(rows):
            when = "⏭ ahora" if idx == 0 and eta <= now else f"~{fmt_ts(eta, self.tz, now)}"
            if idx == 0 and self.pub.is_night_now(now):
                when = "🌙 tras la ventana nocturna"
            lines.append(f"<code>#{row['id']}</code> · {escape(row['preview'])}\n     {when}")
            eta += avg
        if self.store.count_pending() > len(rows):
            lines.append(f"… y {self.store.count_pending() - len(rows)} más")
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    alias_lista = cmd_cola

    @admin_required
    async def cmd_ver(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        item = await self._item_from_args(update, context)
        if not item:
            return
        payload = json.loads(item["payload"])
        texto = [f"👁 <b>Post #{item['id']}</b> · {escape(item['preview'])}"]
        if payload.get("origin"):
            texto.append(f"↩️ Origen: <b>{escape(origin_label(payload['origin']))}</b>")
        if payload.get("kind") == "text":
            body = payload.get("text_html", "")
            texto.append("")
            texto.append(body if len(body) <= 3000 else body[:3000] + "…")
        else:
            for it in payload.get("items", []):
                texto.append(f"• {it['media_type']}")
                if it.get("caption_html"):
                    texto.append(f"  <i>{it['caption_html']}</i>")
        await update.effective_message.reply_text("\n".join(texto), parse_mode=ParseMode.HTML)

    @admin_required
    async def cmd_borrar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        item = await self._item_from_args(update, context)
        if not item:
            return
        if self.store.delete(item["id"]):
            await update.effective_message.reply_text(
                f"🗑 Borrado el post #{item['id']}: {item['preview']}\n"
                f"Quedan {self.store.count_pending()} pendientes."
            )
        else:
            await update.effective_message.reply_text("No he podido borrarlo (¿ya no estaba?).")

    @admin_required
    async def cmd_vaciar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        n = self.store.clear_pending()
        await update.effective_message.reply_text(f"🧹 Cola vaciada: {n} posts descartados.")

    @admin_required
    async def cmd_subir(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        item = await self._item_from_args(update, context)
        if not item:
            return
        self.store.bump_priority(item["id"])
        await update.effective_message.reply_text(
            f"⬆️ El post #{item['id']} pasa al principio de la cola.\n"
            f"⏭ Tocaría: {self._next_line()}"
        )

    @admin_required
    async def cmd_saltar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        item = self.store.next_item()
        if item is None:
            await update.effective_message.reply_text("📭 La cola está vacía.")
            return
        remaining = self.store.count_pending()
        if remaining <= 1:
            await update.effective_message.reply_text(
                f"Es el único post en cola (#{item['id']}); no hago nada. Usa /borrar para quitarlo."
            )
            return
        self.store.send_to_back(item["id"])
        await update.effective_message.reply_text(
            f"↪️ El post #{item['id']} pasa al final de la cola: {item['preview']}"
        )

    @admin_required
    async def cmd_publicar_ya(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        item = self.store.next_item()
        if item is None:
            await update.effective_message.reply_text("📭 La cola está vacía.")
            return
        now = time.time()
        ignore = []
        if self.store.get_bool("paused", False):
            ignore.append("el bot está pausado")
        if self.pub.is_night_now(now):
            ignore.append("estás en ventana nocturna")
        next_at = self.store.get_float("next_publish_at")
        if next_at > now:
            ignore.append(f"quedan {humanize_delta(next_at - now).replace('en ', '')} de hueco")
        extra = ("\n⚠️ Se ignorará: " + ", ".join(ignore)) if ignore else ""
        await update.effective_message.reply_text(
            f"¿Publico ya el post #{item['id']}?\n{escape(item['preview'])}{extra}",
            reply_markup=self._cancel_keyboard(),
        )

    alias_ahora = cmd_publicar_ya

    @admin_required
    async def cmd_cancelar_ultimo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        row = self.store.last_published()
        if row is None:
            await update.effective_message.reply_text("No hay ningún post publicado que cancelar.")
            return
        channel = self.store.get("channel")
        ids = json.loads(row["message_ids"] or "[]")
        borrados = 0
        if channel:
            for mid in ids:
                try:
                    await context.bot.delete_message(chat_id=channel, message_id=mid)
                    borrados += 1
                except TelegramError as exc:
                    log.warning("No se pudo borrar el mensaje %s: %s", mid, exc)
        self.store.requeue(row["id"])
        nota = "" if borrados == len(ids) else (
            "\n⚠️ No he podido borrar del canal algún mensaje (dale al bot permiso de "
            "<b>Borrar mensajes</b>)."
        )
        await update.effective_message.reply_text(
            f"↩️ Post #{row['id']} devuelto a la cola ({borrados}/{len(ids)} mensajes borrados del canal).\n"
            f"⏭ Volverá a publicarse: {self._next_line()}{nota}",
            parse_mode=ParseMode.HTML,
        )

    # ==================================================================
    # Comandos: ritmo
    # ==================================================================
    @admin_required
    async def cmd_intervalo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not context.args:
            await update.effective_message.reply_text(
                f"Intervalo actual: <b>{self._gap_label()}</b>\n"
                "Uso: /intervalo 55 · /intervalo 55 70",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            lo = int(context.args[0])
            hi = int(context.args[1]) if len(context.args) > 1 else None
        except ValueError:
            await update.effective_message.reply_text("Dime números en minutos: /intervalo 55 70")
            return
        if lo < 1:
            await update.effective_message.reply_text("El mínimo tiene que ser >= 1 minuto.")
            return
        values = {"interval_min": lo}
        current_hi = self._jitter()
        if hi is not None:
            values["jitter_max"] = max(lo, hi)
        elif current_hi < lo:
            values["jitter_max"] = lo
        self.store.set_many(values)
        gap = self.pub.reschedule()
        await update.effective_message.reply_text(
            f"⏱ Intervalo: <b>{self._gap_label()}</b>\n"
            f"Este hueco: {gap / 60:.0f} min · próximo: {self._next_line()}",
            parse_mode=ParseMode.HTML,
        )

    @admin_required
    async def cmd_jitter(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = [a.lower() for a in context.args]
        if not args:
            await update.effective_message.reply_text(
                f"Ahora mismo: <b>{self._gap_label()}</b>\n"
                "Uso: /jitter 55 70 · /jitter off (fijo) o /jitter on",
                parse_mode=ParseMode.HTML,
            )
            return
        if args[0] in {"off", "no", "0"}:
            self.store.set("jitter_max", self._interval())
            self.pub.reschedule()
            await update.effective_message.reply_text(
                f"🎯 Hueco fijo de {self._interval()} min.\nPróximo: {self._next_line()}"
            )
            return
        if args[0] in {"on", "si", "sí"}:
            self.store.set("jitter_max", self._interval() + 15)
            self.pub.reschedule()
            await update.effective_message.reply_text(
                f"🎲 Aleatorio de {self._gap_label()}.\nPróximo: {self._next_line()}"
            )
            return
        try:
            lo, hi = int(args[0]), int(args[1]) if len(args) > 1 else self._jitter()
        except ValueError:
            await update.effective_message.reply_text("Uso: /jitter 55 70")
            return
        if hi <= lo:
            self.store.set_many({"interval_min": lo, "jitter_max": lo})
        else:
            self.store.set_many({"interval_min": lo, "jitter_max": hi})
        self.pub.reschedule()
        await update.effective_message.reply_text(
            f"🎲 Hueco aleatorio de <b>{self._gap_label()}</b>.\nPróximo: {self._next_line()}",
            parse_mode=ParseMode.HTML,
        )

    @admin_required
    async def cmd_noche(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = [a.lower() for a in context.args]
        if not args:
            enabled = self.store.get_bool("night_enabled", False)
            await update.effective_message.reply_text(
                f"Ventana nocturna: <b>{'activa' if enabled else 'desactivada'}</b>"
                + (f" ({self.store.get('night_start')}–{self.store.get('night_end')})" if enabled else "")
                + "\nUso: /noche 23:00-09:00 · /noche off",
                parse_mode=ParseMode.HTML,
            )
            return
        if args[0] in {"off", "no"}:
            self.store.set("night_enabled", "0")
            await update.effective_message.reply_text("🌙 Ventana nocturna desactivada.")
            return
        raw = " ".join(context.args).replace(" ", "-") if len(args) == 2 else context.args[0]
        try:
            start, end = parse_range(raw)
        except ValueError as exc:
            await update.effective_message.reply_text(
                f"{exc}\nEjemplos: /noche 23:00-09:00 · /noche 00:30-08:00 · /noche off"
            )
            return
        if start == end:
            await update.effective_message.reply_text(
                "Inicio y fin iguales: eso equivale a desactivarla. Usa /noche off."
            )
            return
        self.store.set_many(
            {
                "night_enabled": "1",
                "night_start": f"{start.hour:02d}:{start.minute:02d}",
                "night_end": f"{end.hour:02d}:{end.minute:02d}",
            }
        )
        await update.effective_message.reply_text(
            f"🌙 Silencio de {start.strftime('%H:%M')} a {end.strftime('%H:%M')} ({self.tz}).\n"
            "Lo que quede en cola se publica al reanudar, respetando el hueco mínimo."
        )

    @admin_required
    async def cmd_zona(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not context.args:
            await update.effective_message.reply_text(f"Zona actual: {self.tz()}\nUso: /zona Europe/Madrid")
            return
        name = context.args[0]
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            await update.effective_message.reply_text(
                f"Zona desconocida: {name}\nEjemplos: Europe/Madrid, Europe/London, America/Bogota"
            )
            return
        self.store.set("timezone", name)
        await update.effective_message.reply_text(
            f"🕒 Zona horaria: {name}\nPróximo: {self._next_line()}"
        )

    @admin_required
    async def cmd_hecho(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        now = time.time()
        gap = self.pub.reschedule(last_publish_at=now)
        self.store.set_many({"last_publish_at": now, "next_publish_at": now + gap, "last_gap_seconds": gap})
        await update.effective_message.reply_text(
            "🆗 Contador reiniciado: cuento desde este momento como último post.\n"
            f"Próximo: {fmt_ts(now + gap, self.tz)} (hueco {gap / 60:.0f} min)"
        )

    alias_marcar = cmd_hecho

    @admin_required
    async def cmd_pausar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.store.set("paused", "1")
        await update.effective_message.reply_text(
            f"⏸ Pausado. Nada se publicará hasta /reanudar ({self.store.count_pending()} en cola)."
        )

    @admin_required
    async def cmd_reanudar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.store.set("paused", "0")
        await update.effective_message.reply_text(f"▶️ En marcha.\n⏭ Próximo: {self._next_line()}")

    # ==================================================================
    # Comandos: configuración
    # ==================================================================
    @admin_required
    async def cmd_canal(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not context.args:
            actual = self.store.get("channel") or "(sin configurar)"
            await update.effective_message.reply_text(
                f"Canal actual: <code>{escape(actual)}</code>\n"
                "Uso: /canal @micanal  (o /canal -1001234567890)",
                parse_mode=ParseMode.HTML,
            )
            return
        target = context.args[0].strip()
        if target.startswith("https://t.me/"):
            target = "@" + target.rsplit("/", 1)[-1]
        try:
            chat = await context.bot.get_chat(target)
        except TelegramError as exc:
            await update.effective_message.reply_text(
                f"No encuentro ese canal: {exc}\n"
                "Comprueba el @usuario y que el bot esté dentro (como administrador)."
            )
            return
        if chat.type not in {ChatType.CHANNEL, ChatType.GROUP, ChatType.SUPERGROUP}:
            await update.effective_message.reply_text("Eso no es un canal ni un grupo.")
            return

        # ¿Puede publicar?
        aviso = ""
        try:
            member = await context.bot.get_chat_member(chat.id, context.bot.id)
            status = getattr(member, "status", "")
            can_post = getattr(member, "can_post_messages", None)
            is_admin = status in {"administrator", "creator"}
            if not is_admin:
                aviso = "\n⚠️ El bot NO es administrador del canal: no podrá publicar."
            elif chat.type == ChatType.CHANNEL and can_post is False:
                aviso = "\n⚠️ Es administrador pero sin permiso para publicar mensajes."
        except TelegramError as exc:
            aviso = f"\n⚠️ No pude comprobar permisos: {exc}"

        self.store.set("channel", str(chat.id))
        nombre = f"@{chat.username}" if chat.username else escape(chat.title or str(chat.id))
        await update.effective_message.reply_text(
            f"📢 Canal configurado: <b>{nombre}</b> (<code>{chat.id}</code>){aviso}\n"
            f"⏭ Próximo: {self._next_line()}",
            parse_mode=ParseMode.HTML,
        )

    @admin_required
    async def cmd_origen(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if context.args and context.args[0].lower() in ("texto", "off"):
            self.store.set("origin_mode", context.args[0].lower())
        await update.effective_message.reply_text(
            f"Origen: {self.store.get('origin_mode')}.\n"
            "/origen texto — añade 👤 Vía y el nombre, sin enlace.\n"
            "/origen off — sin atribución. No se usa el reenvío clásico."
        )

    @admin_required
    async def cmd_firma(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        command = msg.text.split()[0].split('@')[0].lower()
        signatures = Signatures.load(self.store)
        if command in ('/setfooter', '/addfooter'):
            parts = msg.text_html.split(maxsplit=1)
            footer = parts[1].strip() if len(parts) == 2 else ''
            if not 1 <= len(visible(footer).strip()) <= MAX_CAPTION:
                await msg.reply_text(f'Uso: {command} Firma del canal (máximo 1024 caracteres).')
                return
            options = list(signatures.options) if command == '/addfooter' else []
            if footer not in options:
                options.append(footer)
            # Comprobar que Telegram acepta el formato antes de guardarlo.
            await msg.reply_text(footer, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            self.store.set_many({'footers': json.dumps(options), 'footer_enabled': 1})
            response = f'✅ Firma guardada y activada. Variantes: {len(options)}.'
        elif command == '/clearfooter':
            self.store.set('footers', '[]')
            response = 'Firmas eliminadas.'
        elif command == '/separator':
            parts = msg.text.split(maxsplit=1)
            if len(parts) != 2 or len(parts[1]) > 100:
                await msg.reply_text(r'Uso: /separator \n—\n (hasta 100 caracteres)')
                return
            self.store.set('separator', parts[1].replace('\\n', '\n'))
            response = '✅ Separador guardado.'
        elif command in ('/on', '/off'):
            self.store.set('footer_enabled', int(command == '/on'))
            response = 'Firmas activadas.' if command == '/on' else 'Firmas pausadas.'
        elif command == '/forwardmode':
            if context.args in (['copy'], ['skip']):
                self.store.set('forward_mode', context.args[0])
            response = (f"Reenvíos directos al canal: {self.store.get('forward_mode', 'skip')}.\n"
                        '/forwardmode copy — republica y borra el original (no álbumes).\n'
                        '/forwardmode skip — deja el original. No afecta a la cola.')
        else:
            status = 'activadas' if signatures.enabled else 'pausadas'
            await msg.reply_text(f'Firmas {status}: {len(signatures.options)}.\n'
                                 '/setfooter texto · /addfooter variante · /clearfooter\n'
                                 '/separator · /on · /off · /forwardmode')
            for footer in signatures.options:
                await msg.reply_text(footer, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        await msg.reply_text(response)

    async def on_channel_post(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Solo publicaciones nuevas del canal configurado, nunca ediciones."""
        post = update.channel_post
        target = self.pub.channel().lower()
        if not target or not (target == str(post.chat_id) or
                              (post.chat.username and target == '@' + post.chat.username.lower())):
            return
        signatures = Signatures.load(self.store)
        if not signatures.enabled or not signatures.options:
            return
        media = detect_media_type(post)
        if post.text is None and media in (None, 'video_note', 'sticker'):
            return
        try:
            if post.forward_origin:
                if (self.store.get('forward_mode') != 'copy' or post.media_group_id
                        or post.reply_markup or post.has_protected_content):
                    return
                member = await context.bot.get_chat_member(post.chat_id, context.bot.id)
                if not getattr(member, 'can_delete_messages', False):
                    await self.pub.notify('⚠️ No puedo sustituir el reenvío: falta permiso para borrar.')
                    return
                payload = payload_from_message(post)
                attr = attribution_text(payload.get('origin')) if self.store.get('origin_mode') != 'off' else None
                decorated = with_attribution(payload, attr, signatures)
                body = decorated['text_html'] if post.text is not None else decorated['items'][0]['caption_html']
                # Nunca borrar un reenvío si no cabe la atribución o la firma.
                if (attr and not body.startswith(attr)) or not signatures.has_footer(body):
                    return
                await send_payload(context.bot, post.chat_id, decorated)
                try:
                    await post.delete()
                except TelegramError:
                    await self.pub.notify(f'⚠️ Copia publicada, pero no pude borrar el original #{post.message_id}.')
                return
            if post.text is not None:
                body = post.text_html
                new = signatures.append(body, MAX_TEXT)
                if new != body:
                    # Si el post no lleva enlace, el de la firma no debe generar una tarjeta
                    preview = post.link_preview_options if link_of(post) else LinkPreviewOptions(is_disabled=True)
                    await post.edit_text(new, parse_mode=ParseMode.HTML, reply_markup=post.reply_markup,
                                         link_preview_options=preview)
            else:
                body = post.caption_html or ''
                if post.media_group_id and not body:
                    return
                new = signatures.append(body, MAX_CAPTION)
                if new != body:
                    await post.edit_caption(new, parse_mode=ParseMode.HTML, reply_markup=post.reply_markup)
        except TelegramError as exc:
            log.warning('No pude firmar el mensaje %s: %s', post.message_id, exc)
            await self.pub.notify('⚠️ No pude firmar el post del canal. Comprueba los permisos de edición.',
                                  key='footer_error', throttle=300)

    @admin_required
    async def cmd_avisos(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not context.args:
            on = self.store.get_bool("notify_publish", True)
            await update.effective_message.reply_text(
                f"Avisos de publicación: {'activados' if on else 'desactivados'}\nUso: /avisos on|off"
            )
            return
        valor = context.args[0].lower() in {"on", "si", "sí", "1", "true"}
        self.store.set("notify_publish", "1" if valor else "0")
        await update.effective_message.reply_text(
            f"Avisos de publicación: {'activados' if valor else 'desactivados'}"
        )

    @admin_required
    async def cmd_stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        now = time.time()
        day = self.store.stats(now - 86400)
        week = self.store.stats(now - 7 * 86400)
        await update.effective_message.reply_text(
            "📈 <b>Estadísticas</b>\n"
            f"• Pendientes: {day['pending']}\n"
            f"• Publicados totales: {day['total']}\n"
            f"• Últimas 24 h: {day['recent']}\n"
            f"• Últimos 7 días: {week['recent']}\n"
            f"• Descartados por error: {day['errors']}",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        chat = update.effective_chat
        canal = self.store.get("channel") or "(sin configurar)"
        await update.effective_message.reply_text(
            f"👤 Tu ID: <code>{user.id}</code>\n"
            f"💬 Chat: <code>{chat.id}</code>\n"
            f"📢 Canal configurado: <code>{escape(canal)}</code>\n"
            f"🔑 ¿Eres admin? {'sí' if self._is_admin(update) else 'no'}",
            parse_mode=ParseMode.HTML,
        )

    # ==================================================================
    # Callbacks de los botones
    # ==================================================================
    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        action, _, arg = (query.data or "").partition(":")
        is_admin = self._is_admin(update)

        # "pub" (Publicar ahora) sigue siendo solo de ADMIN_IDS.
        if action == "pub":
            if not is_admin:
                await query.answer("No autorizado", show_alert=True)
                return
            await query.answer()
            if arg == "yes":
                ok, msg = await self.pub.publish_now()
                await query.edit_message_text(
                    ("✅ " if ok else "⚠️ ") + msg,
                    reply_markup=None,
                )
            else:
                await self.pub.tick()
                await query.edit_message_text("❌ Cancelado.", reply_markup=None)
            return

        # Acciones por post (Ver/Borrar/Prioridad/Flechas): ADMIN_IDS o admin del canal.
        if not is_admin and not await self._is_channel_admin(update, context):
            await query.answer("No autorizado", show_alert=True)
            return
        await query.answer()

        try:
            item_id = int(arg)
        except ValueError:
            await query.edit_message_text("Referencia no válida.")
            return

        item = self.store.item(item_id)
        if item is None or item["status"] != "pending":
            await query.edit_message_text("Ese post ya no está en la cola.")
            return

        if action == "ver":
            payload = json.loads(item["payload"])
            body = payload.get("text_html") or "\n".join(
                f"• {it['media_type']}" for it in payload.get("items", [])
            )
            await query.message.reply_text(
                f"👁 <b>#{item_id}</b>\n{body[:3000]}",
                parse_mode=ParseMode.HTML,
                reply_markup=self._item_keyboard(item_id),
            )
        elif action == "del":
            self.store.delete(item_id)
            await query.edit_message_text(
                f"🗑 Borrado #{item_id}. Quedan {self.store.count_pending()} pendientes.",
                reply_markup=None,
            )
        elif action in {"prio", "up", "down"}:
            moved = {
                "prio": self.store.bump_priority,
                "up": self.store.move_up,
                "down": self.store.move_down,
            }[action](item_id)
            if not moved:
                return
            labels = {
                "prio": f"⬆️ #{item_id} al principio de la cola",
                "up": f"⬆️ #{item_id} subido un puesto",
                "down": f"⬇️ #{item_id} bajado un puesto",
            }
            pos = self.store.position(item_id)
            where = f" (posición {pos[0]} de {pos[1]})" if pos else ""
            await self._edit_item_message(
                query, item_id, f"{labels[action]}{where}.\n⏭ Tocaría: {self._next_line()}"
            )

    # ==================================================================
    # Helpers
    # ==================================================================
    async def _item_from_args(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Resuelve el <id> de un comando. Devuelve None (y ya avisa al usuario) si falla."""
        if not context.args:
            await update.effective_message.reply_text("Dime el número del post: /ver 12")
            return None
        try:
            item_id = int(context.args[0].lstrip("#"))
        except ValueError:
            await update.effective_message.reply_text("El número tiene que ser un entero: /ver 12")
            return None
        item = self.store.item(item_id)
        if item is None:
            await update.effective_message.reply_text(f"No existe el post #{item_id}.")
            return None
        if item["status"] != "pending":
            await update.effective_message.reply_text(
                f"El post #{item_id} ya está {item['status']} (no se puede tocar)."
            )
            return None
        return item
