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

from .db import PUBLISHING, Store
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

    def _release_claim(self, item) -> bool:
        """Libera el reclamo sin tocar el trabajo de otra instancia."""
        if item["status"] != PUBLISHING:
            return True
        return self.store.release_claim(item["id"], item["claim_token"])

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
            self.store.recover_stale_claims()
            if self.store.unresolved_send() is not None:
                log.info("Hay un envío en curso o ambiguo; la cola espera revisión.")
                return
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

            # No tomamos el mutex global cuando no hay nada listo: así un tick
            # normal no escribe dos ajustes en SQLite cada diez segundos.
            lock_token = self.store.acquire_publish_lock()
            if lock_token is None:
                return
            try:
                # Releemos el estado después de esperar el turno: otra
                # instancia pudo publicar o cambiar la configuración.
                self.store.recover_stale_claims()
                if self.store.unresolved_send() is not None:
                    log.info("Otro proceso tiene un envío en curso o ambiguo; se omite el tick.")
                    return
                now = time.time()
                if self.store.get_bool("paused", False):
                    return
                if self.store.get_float("retry_after_at") > now:
                    return
                item = self.store.next_item()
                if item is None:
                    return
                await self._publish(item, now)
            finally:
                self.store.release_publish_lock(lock_token)

    # ------------------------------------------------------------------
    # Publicación
    # ------------------------------------------------------------------
    async def publish_now(self) -> tuple[bool, str]:
        """Ignora el hueco (y la noche) y publica el siguiente post ya mismo."""
        async with self._lock:
            if self.store.get_bool("paused", False):
                return False, "El bot está pausado. Usa /reanudar primero."
            lock_token = self.store.acquire_publish_lock()
            if lock_token is None:
                return False, "Otra instancia está publicando; inténtalo de nuevo."
            try:
                if self.store.get_bool("paused", False):
                    return False, "El bot está pausado. Usa /reanudar primero."
                self.store.recover_stale_claims()
                unresolved = self.store.unresolved_send()
                if unresolved is not None:
                    return False, (
                        f"El post #{unresolved['id']} tiene un envío en curso o ambiguo; "
                        "revisa el canal antes de continuar."
                    )
                item = self.store.next_item()
                if item is None:
                    return False, "La cola está vacía."
                return await self._publish(item, time.time(), force=True)
            finally:
                self.store.release_publish_lock(lock_token)

    async def _handle_telegram_error(
        self, item, channel: str, exc: TelegramError
    ) -> tuple[bool, str]:
        """Aplica cooldown, reintentos y descarte a un error de la Bot API."""
        if _looks_like_channel_error(exc):
            self.store.set("retry_after_at", time.time() + CHANNEL_ERROR_COOLDOWN)
            if not self._release_claim(item):
                return False, "El post ya está siendo publicado por otra instancia."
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
            self.store.set("retry_after_at", time.time() + ITEM_ERROR_COOLDOWN)
            if not self.store.mark_error(item["id"], str(exc), item["claim_token"]):
                return False, "El post ya fue gestionado por otra instancia."
            await self.notify(
                f"❌ Descartado el post #{item['id']} tras {attempts} intentos:\n"
                f"<i>{exc}</i>\n\nResumen: <code>{escape(item['preview'])}</code>"
            )
            return False, f"Descartado tras {attempts} intentos: {exc}"

        self.store.set("retry_after_at", time.time() + 30 * attempts)
        if not self._release_claim(item):
            return False, "El post ya está siendo publicado por otra instancia."
        log.warning("Fallo publicando #%s (intento %s): %s", item["id"], attempts, exc)
        await self.notify(
            f"⚠️ No se pudo publicar el post #{item['id']} (intento {attempts}/"
            f"{MAX_ATTEMPTS}):\n<i>{exc}</i>",
            key=f"item_error:{item['id']}",
            throttle=120,
        )
        return False, f"Error: {exc}"

    async def _handle_ambiguous_error(self, item, exc: Exception) -> tuple[bool, str]:
        """Conserva un envío incierto para revisión, sin reintentarlo ciegamente."""
        try:
            self.store.set("retry_after_at", time.time() + TRANSIENT_COOLDOWN)
        except Exception:
            log.exception("No se pudo guardar el cooldown del envío ambiguo #%s", item["id"])
        log.warning("Envío ambiguo publicando #%s; se conserva el claim: %s", item["id"], exc)
        try:
            await self.notify(
                f"⚠️ No se puede confirmar el envío del post #{item['id']}: <i>{escape(str(exc))}</i>\n"
                "No se reintentará automáticamente ni se publicará otro post para evitar "
                "un duplicado. Revisa el canal antes de reanudar la cola.",
                key=f"ambiguous:{item['id']}",
                throttle=300,
            )
        except Exception:
            log.exception("No se pudo avisar del envío ambiguo #%s", item["id"])
        return False, "Envío ambiguo; revisión manual antes de reintentarlo."

    async def _publish(self, item, now: float, *, force: bool = False) -> tuple[bool, str]:
        # El claim es la barrera entre procesos: next_item() por sí solo no es
        # suficiente porque dos procesos pueden leer el mismo pending antes de
        # que cualquiera haya terminado de publicarlo.
        if item["status"] != PUBLISHING:
            item = self.store.claim_item(item["id"])
            if item is None:
                return False, "El post ya está siendo publicado por otra instancia."

        # Otra instancia pudo cambiar el estado mientras esperábamos el claim.
        # Revalidamos antes de enviar para no saltarnos pausa, cooldown, hueco
        # o ventana nocturna.
        if not force:
            if self.store.get_bool("paused", False):
                self._release_claim(item)
                return False, "El bot está pausado."
            if self.store.get_float("retry_after_at") > now:
                self._release_claim(item)
                return False, "Espera el cooldown antes de reintentar."
            next_at = self.store.get_float("next_publish_at")
            if next_at and now < next_at:
                self._release_claim(item)
                return False, "Aún no toca publicar."
            if self.is_night_now(now):
                self._release_claim(item)
                return False, "Ventana nocturna activa."

        channel = self.channel()
        if not channel:
            self.store.set("retry_after_at", now + CHANNEL_ERROR_COOLDOWN)
            if not self._release_claim(item):
                return False, "El post ya está siendo publicado por otra instancia."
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
            if not self.store.mark_error(item["id"], "payload corrupto", item["claim_token"]):
                return False, "El post ya fue gestionado por otra instancia."
            await self.notify(f"❌ Post #{item['id']} corrupto en la BD; descartado.")
            return False, "Post corrupto."

        log.info("Publicando post #%s en %s", item["id"], channel)
        try:
            if not self.store.mark_send_started(item["id"], item["claim_token"]):
                return False, "El post ya fue gestionado por otra instancia."
        except Exception as exc:
            # No llamamos a Telegram si no pudimos dejar la marca persistente:
            # hacerlo podría crear un reenvío imposible de reconciliar.
            log.exception("No se pudo registrar el inicio del envío #%s: %s", item["id"], exc)
            try:
                self.store.set("retry_after_at", time.time() + TRANSIENT_COOLDOWN)
            except Exception:
                log.exception("No se pudo guardar el cooldown de SQLite")
            return False, "No se pudo registrar el envío; Telegram no fue llamado."
        try:
            message_ids = await publish_payload(
                self.bot, channel, payload, self.store.get("origin_mode") or "texto",
                Signatures.load(self.store),
            )
        except RetryAfter as exc:
            wait = _retry_after_seconds(exc) + 2
            # Guardamos el cooldown antes de soltar el claim: otra instancia
            # que lo reclame después también lo verá y no reenviará el post.
            self.store.set("retry_after_at", time.time() + wait)
            if not self._release_claim(item):
                return False, "El post ya está siendo publicado por otra instancia."
            log.warning("Rate limit de Telegram: esperando %.0f s", wait)
            return False, f"Rate limit: reintento en {wait:.0f} s."
        except BadRequest as exc:
            # En PTB 21.11 BadRequest hereda de NetworkError; si se captura
            # primero como red, un post inválido se reintenta eternamente.
            return await self._handle_telegram_error(item, channel, exc)
        except NetworkError as exc:
            # Una respuesta de red perdida no demuestra que Telegram no recibió
            # el mensaje. No soltamos el claim: habría riesgo de duplicarlo.
            return await self._handle_ambiguous_error(item, exc)
        except TelegramError as exc:
            return await self._handle_telegram_error(item, channel, exc)
        except Exception as exc:
            # Timeout o error local durante la llamada: el resultado también
            # puede ser incierto. Conservamos el claim para no duplicar.
            log.exception("Error inesperado publicando #%s: %s", item["id"], exc)
            return await self._handle_ambiguous_error(item, exc)

        # ---- Éxito -----------------------------------------------------
        published_at = time.time()
        try:
            gap = self.new_gap()
            # Primero avanzamos el hueco. Si luego falla el UPDATE de la cola,
            # el post queda en `publishing` (no pending) y no se reenvía cada
            # tick; además el siguiente post no saldrá inmediatamente.
            self.store.set_many(
                {
                    "last_publish_at": published_at,
                    "next_publish_at": published_at + gap,
                    "last_gap_seconds": gap,
                    "retry_after_at": 0,
                }
            )
            completed = self.store.mark_published(
                item["id"], published_at, message_ids, item["claim_token"]
            )
            if not completed:
                log.warning("Post #%s ya fue gestionado por otra instancia", item["id"])
                return False, "El post ya fue gestionado por otra instancia."
        except Exception as exc:
            # Telegram ya respondió 200: soltar el post a pending aquí podría
            # duplicarlo. Lo dejamos en publishing para revisión/recuperación.
            log.exception(
                "Telegram publicó #%s, pero no se pudo guardar el estado: %s", item["id"], exc
            )
            try:
                await self.notify(
                    f"⚠️ Telegram publicó el post #{item['id']}, pero no se pudo guardar "
                    "el estado en SQLite. Revisa los logs y la base de datos. El post queda "
                    "en curso para evitar otro envío automático mientras dure el reclamo.",
                    key=f"db_error:{item['id']}",
                    throttle=300,
                )
            except Exception:
                log.exception("No se pudo avisar del error de SQLite")
            return False, "Publicado, pero no se pudo guardar el estado."
        log.info("Publicado #%s (mensajes %s). Siguiente hueco: %.0f min", item["id"], message_ids, gap / 60)

        if self.store.get_bool("notify_publish", True):
            from .scheduling import fmt_ts

            try:
                await self.notify(
                    f"✅ Publicado el post #{item['id']}\n"
                    f"{escape(item['preview'])}\n"
                    f"⏭ Siguiente: {fmt_ts(published_at + gap, self.tz())}"
                )
            except Exception as exc:
                log.warning("Publicación #%s guardada, pero falló el aviso: %s", item["id"], exc)
        return True, "Publicado."
