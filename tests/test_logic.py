"""Tests offline: no hace falta token ni red.

Ejecutar:  python tests/test_logic.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from datetime import time as dtime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram import LinkPreviewOptions, Message  # noqa: E402

from espaciador.db import Store  # noqa: E402
from espaciador.payload import (  # noqa: E402
    attribution_text,
    origin_of,
    payload_from_album,
    payload_from_message,
    preview_of,
    publish_payload,
    send_payload,
    with_attribution,
)
from espaciador.publisher import Publisher  # noqa: E402
from espaciador.scheduling import (  # noqa: E402
    fmt_ts,
    humanize_delta,
    in_night_window,
    night_end_ts,
    parse_hhmm,
    parse_range,
    pick_gap_seconds,
)

TZ = "Europe/Madrid"
MIN = 60.0


# ---------------------------------------------------------------- scheduling
def test_parse_hhmm():
    assert parse_hhmm("23:00") == dtime(23, 0)
    assert parse_hhmm("9:05") == dtime(9, 5)
    assert parse_hhmm("07") == dtime(7, 0)
    assert parse_hhmm("23") == dtime(23, 0)  # atajo: "23" == "23:00"
    for bad in ("24:00", "23:61", "abc", "", "23:00:00"):
        try:
            parse_hhmm(bad)
        except ValueError:
            continue
        raise AssertionError(f"debería fallar: {bad}")


def test_parse_range():
    assert parse_range("23:00-09:00") == (dtime(23, 0), dtime(9, 0))
    assert parse_range("00:30 - 08:00") == (dtime(0, 30), dtime(8, 0))


def test_gap_is_never_below_minimum():
    for _ in range(500):
        gap = pick_gap_seconds(55, 70)
        assert 55 * MIN <= gap <= 70 * MIN, gap


def test_fixed_gap_when_jitter_off():
    for _ in range(50):
        assert pick_gap_seconds(55, 55) == 55 * MIN
        assert pick_gap_seconds(55, 0) == 55 * MIN  # jitter desactivado


def _ts(y, m, d, hh, mm):
    return __import__("datetime").datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(TZ)).timestamp()


def test_night_window_wrapping_midnight():
    start, end = dtime(23, 0), dtime(9, 0)
    assert in_night_window(_ts(2026, 11, 20, 23, 30), TZ, start, end) is True
    assert in_night_window(_ts(2026, 11, 21, 3, 0), TZ, start, end) is True
    assert in_night_window(_ts(2026, 11, 21, 8, 59), TZ, start, end) is True
    assert in_night_window(_ts(2026, 11, 21, 9, 0), TZ, start, end) is False
    assert in_night_window(_ts(2026, 11, 21, 15, 0), TZ, start, end) is False
    assert in_night_window(_ts(2026, 11, 21, 22, 59), TZ, start, end) is False


def test_night_window_same_day():
    start, end = dtime(14, 0), dtime(16, 0)
    assert in_night_window(_ts(2026, 11, 21, 15, 0), TZ, start, end) is True
    assert in_night_window(_ts(2026, 11, 21, 17, 0), TZ, start, end) is False


def test_night_window_disabled():
    assert in_night_window(_ts(2026, 11, 21, 3, 0), TZ, dtime(0, 0), dtime(0, 0)) is False


def test_night_end_ts():
    start, end = dtime(23, 0), dtime(9, 0)
    inside = _ts(2026, 11, 21, 2, 0)
    assert night_end_ts(inside, TZ, start, end) == _ts(2026, 11, 21, 9, 0)
    late = _ts(2026, 11, 21, 23, 45)
    assert night_end_ts(late, TZ, start, end) == _ts(2026, 11, 22, 9, 0)


def test_humanize():
    assert humanize_delta(90) == "en 1 min"
    assert humanize_delta(-3700) == "hace 1 h 1 min"
    assert "en" in fmt_ts(time.time() + 600, TZ)


# ---------------------------------------------------------------- payload
def _fake_photo_message(message_id: int, chat_id: int = 1, caption: str = ""):
    return SimpleNamespace(
        message_id=message_id,
        chat_id=chat_id,
        text=None,
        caption=caption,
        caption_html=caption.replace("<", "&lt;"),
        text_html=None,
        photo=[SimpleNamespace(file_id=f"file-{message_id}")],
        video=None,
        animation=None,
        document=None,
        audio=None,
        voice=None,
        video_note=None,
        sticker=None,
    )


def test_album_is_one_post():
    msgs = [_fake_photo_message(i, caption="hola" if i == 1 else "") for i in (3, 1, 2)]
    for message in msgs:
        message.media_group_id = "album-1"
    payload = payload_from_album(msgs)
    assert payload["media_group_id"] == "album-1"
    assert payload["kind"] == "album"
    assert len(payload["items"]) == 3
    assert payload["items"][0]["file_id"] == "file-1"  # ordenado por message_id
    assert payload["items"][0]["caption_html"] == "hola"
    assert payload["message_ids"] == [1, 2, 3]
    assert "3" in preview_of(payload)


def test_album_dedup_uses_media_group_id():
    """El mismo álbum no se duplica aunque llegue con un subconjunto de mensajes."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "albums.db")
        try:
            payload = {
                "kind": "album",
                "from_chat_id": 1,
                "message_ids": [1, 2],
                "media_group_id": "album-1",
            }
            assert store.enqueue(payload, "álbum") is not None
            assert store.enqueue({**payload, "message_ids": [1]}, "álbum") is None
            assert store.count_pending() == 1
        finally:
            store.close()


class FakeBot:
    """Bot falso: registra las llamadas y simula message_id crecientes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._next_id = 100

    def _new(self) -> int:
        self._next_id += 1
        return self._next_id

    async def send_message(self, **kwargs):
        self.calls.append(("send_message", kwargs))
        return SimpleNamespace(message_id=self._new())

    async def send_media_group(self, **kwargs):
        self.calls.append(("send_media_group", kwargs))
        return [SimpleNamespace(message_id=self._new()) for _ in kwargs["media"]]

    async def send_photo(self, **kwargs):
        self.calls.append(("send_photo", kwargs))
        return SimpleNamespace(message_id=self._new())

    async def forward_message(self, **kwargs):
        self.calls.append(("forward_message", kwargs))
        if getattr(self, "fail_forward", False):
            from telegram.error import BadRequest

            raise BadRequest("Message to forward not found")
        return SimpleNamespace(message_id=self._new())

    async def delete_message(self, **kwargs):
        self.calls.append(("delete_message", kwargs))
        return True


# ---------------------------------------------------------------- publisher
def _publisher(tmpdir: str) -> tuple[Store, Publisher, FakeBot]:
    store = Store(Path(tmpdir) / "test.db")
    bot = FakeBot()
    pub = Publisher(store, bot, admin_ids=[])  # sin admins: no intenta avisar
    store.set("channel", "@canal_prueba")
    store.set_many({"interval_min": 55, "jitter_max": 70, "night_enabled": "0"})
    return store, pub, bot


def test_queue_empty_does_nothing():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        asyncio.run(pub.tick())
        assert bot.calls == []
        store.close()


def test_same_telegram_message_is_enqueued_once():
    """El mismo update no puede crear dos posts, ni entre conexiones."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "shared.db"
        stores = [Store(path), Store(path)]
        try:
            payload = {
                "kind": "text",
                "text_html": "MISMO CONTENIDO",
                "from_chat_id": 4242,
                "message_ids": [77],
            }
            first_id = stores[0].enqueue(payload, "MISMO")
            assert first_id is not None
            assert stores[1].enqueue(payload, "MISMO") is None
            assert stores[0].count_pending() == 1

            # Un mensaje distinto, aunque tenga el mismo texto, sí se encola.
            other = {**payload, "message_ids": [78]}
            assert stores[1].enqueue(other, "OTRO") is not None
            assert stores[0].count_pending() == 2

            # La huella del update también permanece si se borra la fila.
            assert stores[0].delete(first_id)
            assert stores[1].enqueue(payload, "MISMO") is None
            assert stores[0].count_pending() == 1
        finally:
            for store in stores:
                store.close()


def test_existing_duplicate_rows_publish_only_once():
    """Una cola legacy con dos filas del mismo mensaje no se publica dos veces."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        try:
            payload = {
                "kind": "text",
                "text_html": "MISMO CONTENIDO",
                "from_chat_id": 4242,
                "message_ids": [77],
            }
            # Simula filas creadas antes de la deduplicación, sin source_key.
            for _ in range(2):
                store._conn.execute(
                    "INSERT INTO queue(created_at, payload, preview, status) "
                    "VALUES(?, ?, ?, ?)",
                    (time.time(), json.dumps(payload), "MISMO", "pending"),
                )
            store._conn.commit()
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})

            asyncio.run(pub.tick())
            assert len(bot.calls) == 1, bot.calls
            assert store.item(1)["status"] == "published"
            assert store.item(2)["status"] == "cancelled"
            assert store.count_pending() == 0

            store.set("next_publish_at", 0)
            asyncio.run(pub.tick())
            assert len(bot.calls) == 1
        finally:
            store.close()


def test_ambiguous_legacy_duplicate_is_not_published_again():
    """Un error ambiguo también frena otra fila del mismo mensaje origen."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        try:
            payload = {
                "kind": "text",
                "text_html": "MISMO CONTENIDO",
                "from_chat_id": 4242,
                "message_ids": [77],
            }
            for status in ("error", "pending"):
                store._conn.execute(
                    "INSERT INTO queue(created_at, payload, preview, status, source_key, "
                    "send_started_at) VALUES(?, ?, ?, ?, ?, ?)",
                    (
                        time.time(), json.dumps(payload), "MISMO", status,
                        "4242:77", time.time() - 400 if status == "error" else None,
                    ),
                )
            store._conn.commit()
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})

            asyncio.run(pub.tick())
            assert bot.calls == []
            assert store.item(1)["status"] == "error"
            # La cola se detiene antes de publicar; el reclamo cancela la copia.
            assert store.item(2)["status"] == "pending"
            assert store.claim_item(2) is None
            assert store.item(2)["status"] == "cancelled"
        finally:
            store.close()


def test_publishes_when_gap_already_passed():
    """Si hace >55 min del último post, publica en el primer tick."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": time.time() - 3600, "next_publish_at": 0})
        asyncio.run(pub.tick())
        tipos = [c[0] for c in bot.calls]
        assert "send_message" in tipos, tipos
        assert store.count_pending() == 0
        gap = store.get_float("next_publish_at") - store.get_float("last_publish_at")
        assert 55 * MIN <= gap <= 70 * MIN, gap
        store.close()


def test_waits_when_gap_not_reached():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        now = time.time()
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": now, "next_publish_at": now + 10 * MIN})
        asyncio.run(pub.tick())
        assert bot.calls == []
        assert store.count_pending() == 1
        store.close()


def test_night_window_blocks_then_releases():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        now = time.time()
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": now - 3600, "next_publish_at": 0})
        # Ventana que cubre "ahora mismo" con seguridad
        hora = __import__("datetime").datetime.now(ZoneInfo(TZ))
        store.set_many(
            {
                "night_enabled": "1",
                "night_start": f"{(hora.hour - 1) % 24:02d}:00",
                "night_end": f"{(hora.hour + 1) % 24:02d}:00",
            }
        )
        asyncio.run(pub.tick())
        assert bot.calls == [], "no debería publicar en ventana nocturna"
        # Al desactivar la ventana, publica
        store.set("night_enabled", "0")
        asyncio.run(pub.tick())
        assert bot.calls and bot.calls[0][0] == "send_message"
        store.close()


def test_paused_blocks():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"paused": "1", "last_publish_at": time.time() - 7200})
        asyncio.run(pub.tick())
        assert bot.calls == []
        ok, _ = asyncio.run(pub.publish_now())
        assert ok is False
        store.close()


def test_force_publish_ignores_gap():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        now = time.time()
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": now, "next_publish_at": now + 30 * MIN})
        ok, msg = asyncio.run(pub.publish_now())
        assert ok, msg
        assert len(bot.calls) == 1
        store.close()


def test_priority_order():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        a = store.enqueue({"kind": "text", "text_html": "A"}, "A")
        store.enqueue({"kind": "text", "text_html": "B"}, "B")
        store.bump_priority(a)
        assert store.next_item()["id"] == a
        store.send_to_back(a)
        assert store.next_item()["id"] != a
        store.close()


def test_move_up_down_one_position():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        a = store.enqueue({"kind": "text", "text_html": "A"}, "A")
        b = store.enqueue({"kind": "text", "text_html": "B"}, "B")
        c = store.enqueue({"kind": "text", "text_html": "C"}, "C")

        def order():
            return [r["id"] for r in store.pending()]

        assert order() == [a, b, c]

        # B sube un puesto (intercambia con A)
        assert store.move_up(b)
        assert order() == [b, a, c]

        # B baja un puesto (intercambia con A de nuevo)
        assert store.move_down(b)
        assert order() == [a, b, c]

        # C sube dos veces hasta la cabeza
        assert store.move_up(c)
        assert order() == [a, c, b]
        assert store.move_up(c)
        assert order() == [c, a, b]

        # En los extremos no se mueve y devuelve False
        assert not store.move_up(c)
        assert not store.move_down(b)
        assert order() == [c, a, b]
        store.close()


def test_album_publishes_as_media_group():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        payload = payload_from_album([_fake_photo_message(i) for i in (1, 2, 3)])
        store.enqueue(payload, preview_of(payload))
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        asyncio.run(pub.tick())
        grupos = [c for c in bot.calls if c[0] == "send_media_group"]
        assert len(grupos) == 1
        assert len(grupos[0][1]["media"]) == 3
        assert "send_photo" not in [c[0] for c in bot.calls]
        store.close()


def test_text_payload_keeps_html():
    with tempfile.TemporaryDirectory() as tmp:
        bot = FakeBot()
        payload = {"kind": "text", "text_html": "hola <b>mundo</b>", "from_chat_id": 1, "message_ids": [1]}
        asyncio.run(send_payload(bot, "@canal", payload))
        _, kwargs = bot.calls[0]
        assert kwargs["text"] == "hola <b>mundo</b>"
        assert kwargs["parse_mode"] == "HTML"


def test_error_does_not_loop_forever():
    """Un error de canal deja cooldown y no consume la cola."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)

        async def boom(**kwargs):
            from telegram.error import Forbidden

            raise Forbidden("chat not found")

        bot.send_message = boom  # type: ignore[assignment]
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        asyncio.run(pub.tick())
        assert store.count_pending() == 1, "el post sigue en cola"
        assert store.get_float("retry_after_at") > time.time(), "debe haber cooldown"
        store.close()


def test_bad_request_consumes_item_attempts():
    """BadRequest no debe confundirse con una caída de red en PTB 21.11."""
    from telegram.error import BadRequest

    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        calls = []

        async def bad_request(**kwargs):
            calls.append(kwargs)
            raise BadRequest("Bad Request: photo too large")

        bot.send_message = bad_request
        try:
            item_id = store.enqueue({"kind": "text", "text_html": "foto"}, "foto")
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})

            async def run():
                await pub.tick()
                first = store.item(item_id)
                assert first["attempts"] == 1, dict(first)
                assert 25 < store.get_float("retry_after_at") - time.time() <= 30
                store.set("retry_after_at", 0)
                await pub.tick()
                store.set("retry_after_at", 0)
                await pub.tick()

            asyncio.run(run())
            final = store.item(item_id)
            assert len(calls) == 3
            assert final["attempts"] == 3
            assert final["status"] == "error"
        finally:
            store.close()


def test_concurrent_instances_publish_only_once():
    """Dos procesos no pueden enviar el mismo pending antes de que se confirme."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "shared.db"
        stores = [Store(path), Store(path)]
        bots = [FakeBot(), FakeBot()]
        publishers = [Publisher(store, bot, []) for store, bot in zip(stores, bots)]
        try:
            for store in stores:
                store.set("channel", "@canal_prueba")
                store.set_many({"night_enabled": "0", "last_publish_at": 0, "next_publish_at": 0})
            item_id = stores[0].enqueue(
                {"kind": "media", "items": [{"media_type": "photo", "file_id": "same", "caption_html": ""}]},
                "misma foto",
            )
            second_id = stores[0].enqueue(
                {"kind": "media", "items": [{"media_type": "photo", "file_id": "other", "caption_html": ""}]},
                "otra foto",
            )

            # Forza el solapamiento: el segundo tick llega mientras el primero
            # todavía está esperando a Telegram.
            original_send = bots[0].send_photo

            async def slow_send(**kwargs):
                await asyncio.sleep(0.05)
                return await original_send(**kwargs)

            bots[0].send_photo = slow_send

            async def run():
                await asyncio.gather(*(publisher.tick() for publisher in publishers))

            asyncio.run(run())
            assert sum(len(bot.calls) for bot in bots) == 1, [bot.calls for bot in bots]
            assert stores[0].item(item_id)["status"] == "published"
            assert stores[0].item(second_id)["status"] == "pending"
        finally:
            for store in stores:
                store.close()


def test_db_failure_after_send_does_not_retry_each_tick():
    """Si Telegram ya respondió pero SQLite falla, no hay un reenvío por tick."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        try:
            item_id = store.enqueue(
                {"kind": "media", "items": [{"media_type": "photo", "file_id": "same", "caption_html": ""}]},
                "misma foto",
            )
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})

            def fail_mark_published(*args):
                raise RuntimeError("database is locked")

            store.mark_published = fail_mark_published

            async def run():
                await pub.tick()
                await pub.tick()
                await pub.tick()

            asyncio.run(run())
            assert len(bot.calls) == 1, bot.calls
            assert store.item(item_id)["status"] == "publishing"
            assert store.get_float("next_publish_at") > time.time()
        finally:
            store.close()


def test_stale_send_is_not_requeued_after_accepted_send():
    """Un envío ambiguo no reaparece como pending al caducar el claim."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        try:
            item_id = store.enqueue({"kind": "text", "text_html": "aceptado"}, "aceptado")
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})

            def fail_mark_published(*args):
                raise RuntimeError("database is locked")

            store.mark_published = fail_mark_published
            asyncio.run(pub.tick())
            assert len(bot.calls) == 1
            assert store.item(item_id)["status"] == "publishing"
            assert store.item(item_id)["send_started_at"] is not None

            # Simula que el proceso murió y que el claim ya es antiguo.
            store._conn.execute(
                "UPDATE queue SET claimed_at=? WHERE id=?", (time.time() - 301, item_id)
            )
            store._conn.commit()
            store.set_many({"next_publish_at": 0, "retry_after_at": 0})
            asyncio.run(pub.tick())

            final = store.item(item_id)
            assert len(bot.calls) == 1, bot.calls
            assert final["status"] == "error"
            assert "ambiguo" in final["error"]
            assert store.count_pending() == 0
        finally:
            store.close()


def test_failed_send_marker_does_not_call_telegram():
    """Si no se puede dejar constancia, no se arriesga un envío sin rastro."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        try:
            item_id = store.enqueue({"kind": "text", "text_html": "sin marca"}, "sin marca")
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})

            def fail_mark(*args):
                raise RuntimeError("database is locked")

            store.mark_send_started = fail_mark
            asyncio.run(pub.tick())
            assert bot.calls == []
            assert store.item(item_id)["status"] == "publishing"
            assert store.item(item_id)["send_started_at"] is None

            # La caída fue antes de llamar a Telegram: puede recuperarse.
            store.mark_send_started = Store.mark_send_started.__get__(store)
            store._conn.execute(
                "UPDATE queue SET claimed_at=? WHERE id=?", (time.time() - 301, item_id)
            )
            store._conn.commit()
            assert store.recover_stale_claims() == 1
            assert store.item(item_id)["status"] == "pending"
            assert bot.calls == []
        finally:
            store.close()


def test_lease_kept_after_send_marker():
    """Una marca posterior al claim debe prevalecer al caducarlo."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "lease.db")
        try:
            item_id = store.enqueue({"kind": "text", "text_html": "lease"}, "lease")
            item = store.claim_item(item_id)
            assert item["send_started_at"] is None
            assert store.mark_send_started(item_id, item["claim_token"])
            before = store.item(item_id)["send_started_at"]
            store._conn.execute(
                "UPDATE queue SET claimed_at=? WHERE id=?", (before - 1, item_id)
            )
            store._conn.commit()
            store._conn.execute(
                "UPDATE queue SET claimed_at=? WHERE id=?", (time.time() - 301, item_id)
            )
            store._conn.commit()
            assert store.recover_stale_claims() == 1
            assert store.item(item_id)["status"] == "error"
        finally:
            store.close()


def test_network_error_does_not_retry_ambiguously():
    """Una pérdida de respuesta no autoriza a reenviar el mismo mensaje."""
    from telegram.error import NetworkError

    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        calls = []

        async def network_error(**kwargs):
            calls.append(kwargs)
            raise NetworkError("network")

        bot.send_message = network_error
        try:
            item_id = store.enqueue({"kind": "text", "text_html": "red"}, "red")
            second_id = store.enqueue(
                {"kind": "text", "text_html": "red 2", "from_chat_id": 4242, "message_ids": [78]},
                "red 2",
            )
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})
            asyncio.run(pub.tick())
            row = store.item(item_id)
            assert len(calls) == 1
            assert row["status"] == "publishing"
            assert row["send_started_at"] is not None

            store.set_many({"next_publish_at": 0, "retry_after_at": 0})
            asyncio.run(pub.tick())
            assert len(calls) == 1
            assert store.item(second_id)["status"] == "pending"
            ok, _ = asyncio.run(pub.publish_now())
            assert not ok
            assert len(calls) == 1

            store._conn.execute(
                "UPDATE queue SET claimed_at=? WHERE id=?", (time.time() - 301, item_id)
            )
            store._conn.commit()
            asyncio.run(pub.tick())
            assert store.item(item_id)["status"] == "error"
            assert store.item(second_id)["status"] == "pending"
            assert len(calls) == 1
        finally:
            store.close()


def test_stale_claim_is_recovered():
    """Un proceso caído no deja la cola bloqueada para siempre."""
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        try:
            item_id = store.enqueue({"kind": "text", "text_html": "recuperado"}, "recuperado")
            claimed = store.claim_item(item_id)
            assert claimed is not None and claimed["status"] == "publishing"
            store._conn.execute(
                "UPDATE queue SET claimed_at=? WHERE id=?", (time.time() - 301, item_id)
            )
            store._conn.commit()
            store.set_many({"last_publish_at": 0, "next_publish_at": 0})
            asyncio.run(pub.tick())
            assert len(bot.calls) == 1
            assert store.item(item_id)["status"] == "published"
        finally:
            store.close()


def test_cancel_last_requeues():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, bot = _publisher(tmp)
        item_id = store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        asyncio.run(pub.tick())
        assert store.count_pending() == 0
        last = store.last_published()
        assert last is not None and json.loads(last["message_ids"])
        store.requeue(item_id)
        assert store.count_pending() == 1
        store.close()


def test_settings_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "s.db")
        store.set_many({"interval_min": 60, "jitter_max": 90, "paused": "1"})
        assert store.get_int("interval_min") == 60
        assert store.get_int("jitter_max") == 90
        assert store.get_bool("paused") is True
        assert store.get("timezone") == "Europe/Madrid"  # valor por defecto
        store.close()


# ---------------------------------------------------------------- origen
def _origin_channel():
    return SimpleNamespace(
        type="channel",
        chat=SimpleNamespace(title="Canal Original", username="canal_original", id=-100),
        message_id=42,
    )


def _fake_forward_message(message_id: int, origin, caption: str = ""):
    msg = _fake_photo_message(message_id, caption=caption)
    msg.forward_origin = origin
    return msg


def test_origin_detectado_en_reenvio():
    origin = origin_of(_fake_forward_message(1, _origin_channel()))
    assert origin["type"] == "channel"
    assert origin["title"] == "Canal Original"
    assert origin["username"] == "canal_original"
    assert origin["message_id"] == 42


def test_mensaje_normal_no_tiene_origen():
    msg = _fake_photo_message(1)
    msg.forward_origin = None
    assert origin_of(msg) is None


def test_atribucion_nunca_enlaza_al_origen():
    canal = {"type": "channel", "title": "Canal & Cía", "username": "canal_x", "message_id": 7}
    assert attribution_text(canal) == "👤 Vía Canal &amp; Cía"  # escapado para HTML

    privado = {"type": "channel", "title": "Canal Privado", "username": None}
    assert attribution_text(privado) == "👤 Vía Canal Privado"

    usuario = {"type": "user", "title": "Ana", "username": "ana"}
    assert attribution_text(usuario) == "👤 Vía Ana"

    oculto = {"type": "hidden_user", "title": "Alguien"}
    assert attribution_text(oculto) == "👤 Vía Alguien"

    # Telegram enlazaría por su cuenta lo que lleva este nombre: el carácter invisible lo evita
    ofertas = {"type": "channel", "title": "Ofertas @ofertas t.me/ofertas", "username": "ofertas"}
    assert attribution_text(ofertas) == "👤 Vía Ofertas @\u2060ofertas t.\u2060me/ofertas"

    assert attribution_text(None) is None


def test_atribucion_se_mete_en_texto_y_pie():
    txt = {"kind": "text", "text_html": "hola"}
    nuevo = with_attribution(txt, "👤 Vía X")
    assert nuevo["text_html"] == "hola\n\n👤 Vía X"
    assert txt["text_html"] == "hola", "no debe mutar el original"

    media = {"kind": "media", "items": [{"media_type": "photo", "file_id": "f", "caption_html": "pie"}]}
    assert with_attribution(media, "👤 Vía X")["items"][0]["caption_html"] == "pie\n\n👤 Vía X"

    album = {
        "kind": "album",
        "items": [
            {"media_type": "photo", "file_id": "a", "caption_html": ""},
            {"media_type": "photo", "file_id": "b", "caption_html": ""},
        ],
    }
    nuevo = with_attribution(album, "👤 Vía X")
    assert nuevo["items"][0]["caption_html"] == "👤 Vía X"
    assert nuevo["items"][1]["caption_html"] == ""


def test_atribucion_va_antes_de_una_firma_existente():
    from espaciador.signatures import Signatures

    firmas = Signatures(("Canal",), "\n—\n")
    payload = {"kind": "text", "text_html": "Post\n—\nCanal"}
    nuevo = with_attribution(payload, "👤 Vía X", firmas)
    assert nuevo["text_html"] == "Post\n\n👤 Vía X\n—\nCanal"
    assert nuevo["text_html"].count("Canal") == 1

    # Sin firma previa, la atribución también queda antes de la que se añade.
    nuevo = with_attribution({"kind": "text", "text_html": "Post"}, "👤 Vía X", firmas)
    assert nuevo["text_html"] == "Post\n\n👤 Vía X\n—\nCanal"


def test_atribucion_no_rompe_limites():
    largo = {"kind": "text", "text_html": "x" * 4090}
    assert with_attribution(largo, "👤 Vía X")["text_html"] == "x" * 4090  # no cabe -> se omite


def test_payload_guarda_el_origen():
    msg = _fake_forward_message(3, _origin_channel(), caption="hola")
    payload = payload_from_message(msg)
    assert payload["origin"]["title"] == "Canal Original"
    assert "Canal Original" in preview_of(payload)


def test_modo_reenvio_antiguo_publica_como_texto():
    bot = FakeBot()
    payload = {
        "kind": "text",
        "text_html": "hola",
        "from_chat_id": 1,
        "message_ids": [10],
        "origin": {"type": "channel", "title": "C", "username": "c", "message_id": 5},
    }
    asyncio.run(publish_payload(bot, "@canal", payload, "reenvio"))
    assert [c[0] for c in bot.calls] == ["send_message"]
    assert bot.calls[0][1]["text"] == "hola\n\n👤 Vía C"


def test_modo_texto_publica_con_linea_de_origen():
    bot = FakeBot()
    payload = {
        "kind": "text",
        "text_html": "hola",
        "from_chat_id": 1,
        "message_ids": [10],
        "origin": {"type": "channel", "title": "C", "username": "c", "message_id": 5},
    }
    asyncio.run(publish_payload(bot, "@canal", payload, "texto"))
    assert [c[0] for c in bot.calls] == ["send_message"]
    assert "Vía" in bot.calls[0][1]["text"] and "hola" in bot.calls[0][1]["text"]


def test_modo_auto_album_usa_atribucion_no_forward():
    bot = FakeBot()
    payload = payload_from_album([_fake_photo_message(1, caption="a"), _fake_photo_message(2)])
    payload["origin"] = {"type": "channel", "title": "Canal Original", "username": "canal_original", "message_id": 9}
    asyncio.run(publish_payload(bot, "@canal", payload, "auto"))
    assert [c[0] for c in bot.calls] == ["send_media_group"], "el álbum debe seguir siendo álbum"
    primera = bot.calls[0][1]["media"][0]
    assert "Vía" in (primera.caption or "")


def test_modo_auto_mensaje_suelto_copia():
    bot = FakeBot()
    payload = {
        "kind": "media",
        "items": [{"media_type": "photo", "file_id": "f", "caption_html": ""}],
        "from_chat_id": 1,
        "message_ids": [11],
        "origin": {"type": "channel", "title": "C", "username": "c", "message_id": 5},
    }
    asyncio.run(publish_payload(bot, "@canal", payload, "auto"))
    assert [c[0] for c in bot.calls] == ["send_photo"]
    assert bot.calls[0][1]["caption"] == "👤 Vía C"


def test_sin_origen_nada_cambia():
    bot = FakeBot()
    payload = {"kind": "text", "text_html": "hola", "from_chat_id": 1, "message_ids": [10]}
    asyncio.run(publish_payload(bot, "@canal", payload, "reenvio"))
    assert [c[0] for c in bot.calls] == ["send_message"], "sin origen no se reenvía jamás"
    assert bot.calls[0][1]["text"] == "hola"


def test_reenvio_no_depende_del_original():
    bot = FakeBot()
    bot.fail_forward = True
    payload = {
        "kind": "text",
        "text_html": "hola",
        "from_chat_id": 1,
        "message_ids": [10],
        "origin": {"type": "channel", "title": "C", "username": "c", "message_id": 5},
    }
    asyncio.run(publish_payload(bot, "@canal", payload, "reenvio"))
    tipos = [c[0] for c in bot.calls]
    assert tipos == ["send_message"], tipos
    assert "Vía" in bot.calls[-1][1]["text"]


def test_modo_off_no_toca_nada():
    bot = FakeBot()
    payload = {
        "kind": "text",
        "text_html": "hola",
        "from_chat_id": 1,
        "message_ids": [10],
        "origin": {"type": "channel", "title": "C", "username": "c"},
    }
    asyncio.run(publish_payload(bot, "@canal", payload, "off"))
    assert bot.calls[0][1]["text"] == "hola"


def test_firmas_con_formato_y_limites():
    from espaciador.signatures import Signatures

    firmas = Signatures(("<b>Canal</b>",), " & ")
    assert firmas.append("Texto", 10) == "Texto"
    assert firmas.append("Texto", 13) == "Texto &amp; <b>Canal</b>"
    assert firmas.append("Texto &amp; Canal", 100) == "Texto &amp; Canal"
    assert firmas.append("", 5) == "<b>Canal</b>"
    assert Signatures(("Larga", "A")).append("", 1) == "A"
    assert Signatures(("A",), enabled=False).append("Post", 20) == "Post"


def test_migracion_y_persistencia_de_firmas():
    from espaciador.signatures import Signatures

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'old.db'
        store = Store(path)
        store.set_many({'origin_mode': 'reenvio', 'footers': '["Canal"]'})
        store.close()
        store = Store(path)
        assert store.get('origin_mode') == 'texto'
        assert Signatures.load(store).options == ('Canal',)
        store.close()


# ---------------------------------------------------------------- vista previa de enlaces
def _mensaje(texto: str, *enlaces: tuple, **extra) -> Message:
    """Mensaje como los que entrega Telegram. Cada enlace: (texto visible, URL oculta o None)."""
    def utf16(trozo: str) -> int:
        return len(trozo.encode("utf-16-le")) // 2

    entidades = [
        {
            **({"type": "text_link", "url": url} if url else {"type": "url"}),
            "offset": utf16(texto[: texto.index(visto)]),
            "length": utf16(visto),
        }
        for visto, url in enlaces
    ]
    datos = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}, "text": texto}
    return Message.de_json({**datos, "entities": entidades, **extra}, None)


def test_enlace_elegido_para_la_vista_previa():
    a, b = "https://a.com/1", "https://b.com/2"
    casos = (
        (_mensaje("hola"), None),
        (_mensaje(f"🎬 Mira {a}", (a, None)), a),
        (_mensaje(f"Léelo aquí o en {b}", ("aquí", a), (b, None)), a),
        (_mensaje("youtu.be/abc", ("youtu.be/abc", None)), "http://youtu.be/abc"),
        # Como Telegram: los dominios sueltos y los tg:// no cuentan
        (_mensaje(f"En amazon.es: {a}", ("amazon.es", None), (a, None)), a),
        (_mensaje("Compra en amazon.es", ("amazon.es", None)), None),
        (_mensaje("Escríbeme", ("Escríbeme", "tg://user?id=1")), None),
        # Manda la tarjeta que ya se ve en el mensaje; si la quitaste, el primer enlace
        (_mensaje(f"{a} {b}", (a, None), (b, None), link_preview_options={"url": b}), b),
        (_mensaje(f"Mira {a}", (a, None), link_preview_options={"is_disabled": True}), a),
    )
    for mensaje, esperado in casos:
        assert payload_from_message(mensaje)["link"] == esperado, mensaje.text


def test_vista_previa_ignora_los_enlaces_al_origen():
    """En un reenvío no sale la tarjeta de quien lo publicó: se busca otro enlace."""
    canal = {"type": "channel", "date": 0, "message_id": 3,
             "chat": {"id": -100, "type": "channel", "title": "Otro", "username": "Otro_Canal"}}
    ana = {"type": "user", "date": 0,
           "sender_user": {"id": 5, "is_bot": False, "first_name": "Ana", "username": "ana"}}
    noticia = "https://a.com/1"

    def elegido(origen, *urls, **extra):
        mensaje = _mensaje(" y ".join(urls), *((url, None) for url in urls), forward_origin=origen, **extra)
        return payload_from_message(mensaje)["link"]

    for suyo in (
        "https://t.me/otro_canal", "t.me/Otro_Canal/15?single", "https://t.me/s/otro_canal",
        "https://t.me/boost/otro_canal", "https://www.telegram.me/otro_canal", "https://otro_canal.t.me/15",
        "https://t.me/+AbC-123", "https://t.me/joinchat/AbC",  # invitaciones: se dan por suyas
    ):
        assert elegido(canal, suyo) is None, suyo
        assert elegido(canal, suyo, link_preview_options={"url": suyo}) is None, suyo
        assert elegido(canal, suyo, noticia) == noticia, suyo
    assert elegido(ana, "https://t.me/ana") is None

    # Los demás enlaces de Telegram sí la llevan
    for ajeno in ("https://t.me/otro_canal_2", "https://t.me/tercero/7", "https://t.dog/otro_canal",
                  "https://a.com/t.me/otro_canal"):
        assert elegido(canal, ajeno) == ajeno
    assert elegido(ana, "https://t.me/+AbC") == "https://t.me/+AbC"
    assert elegido(None, "https://t.me/otro_canal") == "https://t.me/otro_canal"


def _vista_previa(payload: dict, firma: str = "", modo: str = "texto") -> LinkPreviewOptions:
    from espaciador.signatures import Signatures

    bot = FakeBot()
    firmas = Signatures((firma,) if firma else ())
    asyncio.run(publish_payload(bot, "@canal", {"kind": "text", **payload}, modo, firmas))
    return bot.calls[0][1]["link_preview_options"]


def test_vista_previa_al_publicar():
    firma = '<a href="https://t.me/micanal">Mi canal</a>'
    origen = {"origin": {"type": "channel", "title": "C", "username": "c"}}
    enlace = {"text_html": "Mira https://a.com/1", "link": "https://a.com/1"}
    grande = LinkPreviewOptions(url="https://a.com/1", prefer_large_media=True)
    assert _vista_previa(enlace) == grande
    assert _vista_previa(enlace, firma) == grande
    assert _vista_previa({**enlace, **origen}) == grande
    assert _vista_previa({**enlace, **origen}, firma) == grande

    # Sin enlace propio no sale ninguna: ni la de la firma ni la del origen, aunque no se añada nada
    ninguna = LinkPreviewOptions(is_disabled=True)
    assert _vista_previa({"text_html": "hola", "link": None}, firma) == ninguna
    assert _vista_previa({"text_html": "Únete: https://t.me/c", "link": None, **origen}, modo="off") == ninguna


def test_vista_previa_de_lo_que_ya_estaba_en_cola():
    """Los posts encolados por versiones anteriores, sin `link` o con el del origen, lo sacan de su HTML."""
    origen = {"type": "channel", "title": "C", "username": "c_oficial"}
    wiki = "https://es.wikipedia.org/wiki/Mercurio_(planeta)"
    for html, esperado in (
        ("Mira (https://a.com/?x=1&amp;y=2).", "https://a.com/?x=1&y=2"),
        (f"<b>{wiki}</b>", wiki),
        ('<a href="tg://user?id=5">Ana</a>: <a href="https://a.com/1">aquí</a>', "https://a.com/1"),
        ("En amazon.es: youtu.be/abc", "http://youtu.be/abc"),
        ('<a href="https://t.me/c_oficial">Únete</a> t.me/c_oficial www.a.com/1', "http://www.a.com/1"),
        ("Entra.Gratis/ya en https://a.com/1", "https://a.com/1"),
    ):
        for post in ({"text_html": html}, {"text_html": html, "link": "https://t.me/c_oficial"}):
            opciones = _vista_previa({**post, "origin": origen}, "Mi canal")
            assert opciones == LinkPreviewOptions(url=esperado, prefer_large_media=True), (post, opciones)
    for html in ("hola", "Compra en amazon.es", "Únete: t.me/c_oficial"):
        for post in ({"text_html": html}, {"text_html": html, "link": "https://t.me/c_oficial"}):
            opciones = _vista_previa({**post, "origin": origen}, modo="off")
            assert opciones == LinkPreviewOptions(is_disabled=True), (post, opciones)


# ---------------------------------------------------------------- runner

if __name__ == "__main__":
    fallos = 0
    pruebas = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for nombre, fn in pruebas:
        try:
            fn()
            print(f"  ok   {nombre}")
        except Exception as exc:  # noqa: BLE001
            fallos += 1
            import traceback

            print(f"  FALLO {nombre}: {exc}")
            traceback.print_exc()
    print(f"\n{len(pruebas) - fallos}/{len(pruebas)} pruebas correctas")
    sys.exit(1 if fallos else 0)
