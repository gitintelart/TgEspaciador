"""El corazón del bot: cada `tick` decide si toca publicar y lo hace.

Regla de oro:
    ahora >= último_post + hueco(55–70 min)  ->  publica ya
    si no                                     ->  espera

Además respeta la ventana nocturna, la pausa y un pequeño cooldown tras errores.
"""

from __future__ import annotations

import asyncio
import logging
import time
from html import escape
from typing import Optional

from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from .db import Store
from .payload import publish_payload
from .signatures import Signatures
from .scheduling import in_night_window, night_end_ts, parse_hhmm, pick_gap_seconds

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
CHANNEL_ERROR_COOLDOWN = 600.0   # 10 min si el canal da problemas (sin permisos, etc.)
TRANSIENT_COOLDOWN = 45.0        # red caída, timeout...
ITEM_ERROR_COOLDOWN = 5.0        # un post concreto falló: prueba el siguiente enseguida


def _retry_after_seconds(err: RetryAfter) -> float:
    value = getattr(err, "retry_after", 30)
    try:
        return float(value.total_seconds())  # type: ignore[union-attr]
    except AttributeError:
        return float(value)


def _looks_like_channel_error(err: TelegramError) -> bool:
    if isinstance(err, Forbidden):
        return True
    text = str(err).lower()
    return any(
        key in text
        for key in (
            "chat not found",
            "not enough rights",
            "have no rights",
            "not a member",
            "bot was kicked",
            "chat_id is empty",
            "peer_id_invalid",
            "channel_invalid",
            "chat_write_forbidden",
        )
    )


class Publisher:
    def __init__(self, store: Store, bot, admin_ids: list[int]) -> None:
        self.store = store
        self.bot = bot
        self.admin_ids = admin_ids
        self._lock = asyncio.Lock()
        self._last_notice: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------
    def channel(self) -> str:
        return (self.store.get("channel") or "").strip()

    def tz(self) -> str:
        return self.store.get("timezone") or "Europe/Madrid"

    def interval(self) -> int:
        return max(1, self.store.get_int("interval_min", 55))

    def jitter_max(self) -> int:
        return self.store.get_int("jitter_max", self.interval())

    def night(self) -> tuple[bool, object, object]:
        enabled = self.store.get_bool("night_enabled", False)
        start = parse_hhmm(self.store.get("night_start") or "23:00")
        end = parse_hhmm(self.store.get("night_end") or "09:00")
        return enabled, start, end

    def is_night_now(self, now: Optional[float] = None) -> bool:
        enabled, start, end = self.night()
        if not enabled:
            return False
        return in_night_window(now if now is not None else time.time(), self.tz(), start, end)

    def night_ends_at(self, now: Optional[float] = None) -> Optional[float]:
        enabled, start, end = self.night()
        if not enabled:
            return None
        return night_end_ts(now if now is not None else time.time(), self.tz(), start, end)

    def new_gap(self) -> float:
        return pick_gap_seconds(self.interval(), self.jitter_max())

    def reschedule(self, last_publish_at: Optional[float] = None) -> float:
        """Recalcula `next_publish_at` a partir del último post. Devuelve el hueco usado."""
        last = self.store.get_float("last_publish_at") if last_publish_at is None else last_publish_at
        gap = self.new_gap()
        if last <= 0:
            next_at = 0.0
        else:
            next_at = last + gap
        self.store.set_many({"next_publish_at": next_at, "last_gap_seconds": gap})
        return gap

    async def notify(self, text: str, key: Optional[str] = None, throttle: float = 0.0) -> None:
        """Manda un aviso privado a los admins (con throttle opcional por `key`)."""
        if key and throttle:
            now = time.time()
            if now - self._last_notice.get(key, 0.0) < throttle:
                return
            self._last_notice[key] = now
        for admin_id in self.admin_ids:
            try:
                await self.bot.send_message(chat_id=admin_id, text=text, parse_mode=ParseMode.HTML)
            except TelegramError as exc:  # el admin puede no haber iniciado el bot
                log.debug("No se pudo avisar a %s: %s", admin_id, exc)

    # ------------------------------------------------------------------
    # Tick periódico
    # ------------------------------------------------------------------
    async def tick_job(self, _context=None) -> None:
        try:
            await self.tick()
        except Exception:  # nunca dejamos que un job muera
            log.exception("Error inesperado en el tick")

    async def tick(self) -> None:
        async with self._lock:
            now = time.time()
            if self.store.get_bool("paused", False):
                return
            if self.store.get_float("retry_after_at") > now:
                return
            item = self.store.next_item()
            if item is None:
                return
            next_at = self.store.get_float("next_publish_at")
            if next_at and now < next_at:
                return
            if self.is_night_now(now):
                ends = self.night_ends_at(now)
                log.info("Ventana nocturna activa; el post #%s espera hasta %s", item["id"], ends)
                return
            await self._publish(item, now)

    # ------------------------------------------------------------------
    # Publicación
    # ------------------------------------------------------------------
    async def publish_now(self) -> tuple[bool, str]:
        """Ignora el hueco (y la noche) y publica el siguiente post ya mismo."""
        async with self._lock:
            if self.store.get_bool("paused", False):
                return False, "El bot está pausado. Usa /reanudar primero."
            item = self.store.next_item()
            if item is None:
                return False, "La cola está vacía."
            return await self._publish(item, time.time())

    async def _publish(self, item, now: float) -> tuple[bool, str]:
        channel = self.channel()
        if not channel:
            self.store.set("retry_after_at", now + CHANNEL_ERROR_COOLDOWN)
            await self.notify(
                "⚠️ No hay canal configurado.\nUsa <code>/canal @micanal</code> "
                "(el bot debe ser administrador con permiso para publicar).",
                key="no_channel",
                throttle=300,
            )
            return False, "No hay canal configurado."

        import json

        try:
            payload = json.loads(item["payload"])
        except (TypeError, ValueError):
            self.store.mark_error(item["id"], "payload corrupto")
            await self.notify(f"❌ Post #{item['id']} corrupto en la BD; descartado.")
            return False, "Post corrupto."

        log.info("Publicando post #%s en %s", item["id"], channel)
        try:
            message_ids = await publish_payload(
                self.bot, channel, payload, self.store.get("origin_mode") or "texto",
                Signatures.load(self.store),
            )
        except RetryAfter as exc:
            wait = _retry_after_seconds(exc) + 2
            self.store.set("retry_after_at", time.time() + wait)
            log.warning("Rate limit de Telegram: esperando %.0f s", wait)
            return False, f"Rate limit: reintento en {wait:.0f} s."
        except NetworkError as exc:
            self.store.set("retry_after_at", time.time() + TRANSIENT_COOLDOWN)
            log.warning("Error de red publicando: %s", exc)
            return False, "Error de red; reintento en unos segundos."
        except TelegramError as exc:
            if _looks_like_channel_error(exc):
                self.store.set("retry_after_at", time.time() + CHANNEL_ERROR_COOLDOWN)
                await self.notify(
                    "🚫 Telegram rechaza el canal "
                    f"<code>{channel}</code>:\n<i>{exc}</i>\n\n"
                    "Comprueba que el bot sigue en el canal y que es administrador con "
                    "permiso <b>Publicar mensajes</b> (y <b>Borrar mensajes</b> si quieres "
                    "/cancelar_ultimo). Reintento en 10 min.",
                    key="channel_error",
                    throttle=CHANNEL_ERROR_COOLDOWN,
                )
                return False, f"Error de canal: {exc}"

            attempts = self.store.bump_attempts(item["id"])
            if attempts >= MAX_ATTEMPTS:
                self.store.mark_error(item["id"], str(exc))
                self.store.set("retry_after_at", time.time() + ITEM_ERROR_COOLDOWN)
                await self.notify(
                    f"❌ Descartado el post #{item['id']} tras {attempts} intentos:\n"
                    f"<i>{exc}</i>\n\nResumen: <code>{escape(item['preview'])}</code>"
                )
                return False, f"Descartado tras {attempts} intentos: {exc}"

            self.store.set("retry_after_at", time.time() + 30 * attempts)
            log.warning("Fallo publicando #%s (intento %s): %s", item["id"], attempts, exc)
            await self.notify(
                f"⚠️ No se pudo publicar el post #{item['id']} (intento {attempts}/"
                f"{MAX_ATTEMPTS}):\n<i>{exc}</i>",
                key=f"item_error:{item['id']}",
                throttle=120,
            )
            return False, f"Error: {exc}"

        # ---- Éxito -----------------------------------------------------
        published_at = time.time()
        self.store.mark_published(item["id"], published_at, message_ids)
        gap = self.new_gap()
        self.store.set_many(
            {
                "last_publish_at": published_at,
                "next_publish_at": published_at + gap,
                "last_gap_seconds": gap,
                "retry_after_at": 0,
            }
        )
        log.info("Publicado #%s (mensajes %s). Siguiente hueco: %.0f min", item["id"], message_ids, gap / 60)

        if self.store.get_bool("notify_publish", True):
            from .scheduling import fmt_ts

            await self.notify(
                f"✅ Publicado el post #{item['id']}\n"
                f"{escape(item['preview'])}\n"
                f"⏭ Siguiente: {fmt_ts(published_at + gap, self.tz())}"
            )
        return True, "Publicado."
