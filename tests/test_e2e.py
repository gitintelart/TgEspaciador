"""Prueba de integración SIN Telegram: levanta un servidor HTTP local que imita
la Bot API y mete updates reales (parseados por python-telegram-bot) en la app.

Ejecutar:  python tests/test_e2e.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram import Update  # noqa: E402

ADMIN = 4242
CHANNEL = -1009999
TOKEN = "123:ABC"


class ApiState:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.msg_id = 500


STATE = ApiState()


def parse_body(raw: str) -> dict:
    """PTB manda form-urlencoded (o JSON); normalizamos a dict."""
    if not raw.strip():
        return {}
    if raw.lstrip().startswith(("{", "[")):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    out: dict = {}
    for key, values in parse_qs(raw, keep_blank_values=True).items():
        value = values[0]
        try:
            out[key] = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            out[key] = value
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silencio
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode()
        method = self.path.rsplit("/", 1)[-1]
        data = parse_body(raw)
        STATE.calls.append((method, data))
        STATE.msg_id += 1

        if method == "getMe":
            result = {
                "id": 123,
                "is_bot": True,
                "first_name": "Espaciador",
                "username": "espaciador_test_bot",
            }
        elif method in {"setMyCommands", "deleteWebhook"}:
            result = True
        elif method == "getChatMember":
            result = {"status": "administrator", "user": {"id": 123, "first_name": "Bot", "is_bot": True},
                      "can_delete_messages": True, "can_post_messages": True, "can_edit_messages": True,
                      "can_post_stories": False, "can_edit_stories": False, "can_delete_stories": False,
                      "can_be_edited": False, "is_anonymous": False, "can_manage_chat": True,
                      "can_manage_video_chats": False, "can_restrict_members": False,
                      "can_promote_members": False, "can_change_info": False, "can_invite_users": False}
        elif method == "deleteMessage":
            result = True
        elif method == "sendMediaGroup":
            result = [
                {
                    "message_id": STATE.msg_id + i,
                    "date": int(time.time()),
                    "chat": {"id": data.get("chat_id", CHANNEL), "type": "channel"},
                    "photo": [{"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}],
                    "media_group_id": "999",
                }
                for i, _ in enumerate(data.get("media", []))
            ]
        else:  # sendMessage / sendPhoto / ...
            result = {
                "message_id": STATE.msg_id,
                "date": int(time.time()),
                "chat": {"id": data.get("chat_id", CHANNEL), "type": "channel"},
                "text": data.get("text", "") or data.get("caption", ""),
            }

        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_api() -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def msg_update(message_id: int, text: str = "", photo: bool = False, group: str | None = None,
               chat_id: int = ADMIN, caption: str = "", bot=None,
               reenviado_de: str | None = None) -> Update:
    message = {
        "message_id": message_id,
        "date": int(time.time()),
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
    }
    if photo:
        message["photo"] = [
            {"file_id": f"photo-{message_id}", "file_unique_id": f"u{message_id}", "width": 800, "height": 600}
        ]
        if caption:
            message["caption"] = caption
    else:
        message["text"] = text
        if text.startswith("/"):
            # Telegram marca los comandos con una entidad bot_command
            message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
            ]
        elif "https://" in text:
            inicio = text.index("https://")
            message["entities"] = [
                {"type": "url", "offset": inicio, "length": len(text[inicio:].split()[0])}
            ]
    if group:
        message["media_group_id"] = group
    if reenviado_de:
        message["forward_origin"] = {
            "type": "channel",
            "date": int(time.time()),
            "chat": {
                "id": -100777333,
                "type": "channel",
                "title": "Canal Original",
                "username": reenviado_de,
            },
            "message_id": 33,
        }
    return Update.de_json({"update_id": message_id, "message": message}, bot=bot)


async def main() -> int:
    srv, port = start_api()
    import bot as bot_mod
    from espaciador.settings import Config

    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config(
            token=TOKEN,
            admin_ids=[ADMIN],
            channel=str(CHANNEL),
            db_path=Path(tmp) / "e2e.db",
            interval_min=55,
            jitter_max=70,
            night_enabled=False,
            album_flush_seconds=0.3,
            tick_seconds=5,
        )
        app = bot_mod.build_application(cfg)
        app.bot._base_url = f"http://127.0.0.1:{port}/bot"  # type: ignore[attr-defined]
        app.bot._base_file_url = f"http://127.0.0.1:{port}/file/bot"  # type: ignore[attr-defined]

        await app.initialize()
        await app.start()

        store = app.bot_data["store"]
        publisher = app.bot_data["publisher"]
        handlers = app.bot_data["handlers"]

        # 1) El admin manda un texto -> se encola y se confirma
        await app.process_update(msg_update(1, text="Primer <b>post</b>", bot=app.bot))
        pend = store.count_pending()
        assert pend == 1, f"esperaba 1 en cola, hay {pend}"
        confirmaciones = [c for c in STATE.calls if c[0] == "sendMessage" and c[1].get("chat_id") == ADMIN]
        assert confirmaciones, "no se confirmó el encolado"
        print("  ok   texto encolado + confirmación")

        # 2) Álbum de 3 fotos -> un solo post
        for i, mid in enumerate((10, 11, 12)):
            await app.process_update(msg_update(mid, photo=True, group="g1", caption="álbum" if i == 0 else "", bot=app.bot))
        await asyncio.sleep(cfg.album_flush_seconds + 0.2)
        await handlers.flush_albums_job()
        assert store.count_pending() == 2, store.count_pending()
        album_payloads = [
            json.loads(r["payload"]) for r in store.pending() if '"album"' in r["payload"]
        ]
        assert album_payloads and album_payloads[0]["kind"] == "album"
        assert len(album_payloads[0]["items"]) == 3, album_payloads
        print("  ok   álbum agrupado en un único post")

        # 3) Como hace >55 min del último post, el tick publica ya
        store.set_many({"last_publish_at": time.time() - 3600, "next_publish_at": 0})
        await publisher.tick()
        publicados = [c for c in STATE.calls if c[0] == "sendMessage" and c[1].get("chat_id") == CHANNEL]
        assert publicados, "no se publicó en el canal"
        from html import unescape

        assert unescape(publicados[0][1]["text"]) == "Primer <b>post</b>"
        assert publicados[0][1]["parse_mode"] == "HTML"
        gap = store.get_float("next_publish_at") - store.get_float("last_publish_at")
        assert 55 * 60 <= gap <= 70 * 60, gap
        print(f"  ok   publicado en el canal (siguiente hueco: {gap / 60:.0f} min)")

        # 4) El siguiente NO se publica hasta que se cumpla el hueco
        await publisher.tick()
        grupos = [c for c in STATE.calls if c[0] == "sendMediaGroup"]
        assert not grupos, "no debía publicar el álbum todavía"
        print("  ok   el álbum espera su hueco")

        # 5) /estado responde
        antes = len(STATE.calls)
        await app.process_update(msg_update(20, text="/estado", bot=app.bot))
        nuevos = [c for c in STATE.calls[antes:] if c[0] == "sendMessage"]
        assert nuevos and "Estado" in nuevos[0][1]["text"]
        print("  ok   /estado responde")

        # 6) /publicar_ya -> botón + callback publicado
        antes = len(STATE.calls)
        await app.process_update(msg_update(21, text="/publicar_ya", bot=app.bot))
        assert any("Publicar ahora" in str(c[1].get("reply_markup")) for c in STATE.calls[antes:])
        cb = Update.de_json(
            {
                "update_id": 22,
                "callback_query": {
                    "id": "cb1",
                    "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
                    "chat_instance": "1",
                    "data": "pub:yes",
                    "message": {
                        "message_id": 777,
                        "date": int(time.time()),
                        "chat": {"id": ADMIN, "type": "private"},
                        "text": "¿Publico ya?",
                    },
                },
            },
            bot=app.bot,
        )
        await app.process_update(cb)
        grupos = [c for c in STATE.calls if c[0] == "sendMediaGroup"]
        assert grupos and len(grupos[0][1]["media"]) == 3, grupos
        print("  ok   /publicar_ya publica el álbum como media group")

        # 7) Comandos de configuración
        await app.process_update(msg_update(30, text="/intervalo 90 120", bot=app.bot))
        assert store.get_int("interval_min") == 90 and store.get_int("jitter_max") == 120
        await app.process_update(msg_update(31, text="/noche 23:00-08:00", bot=app.bot))
        assert store.get("night_end") == "08:00" and store.get_bool("night_enabled")
        await app.process_update(msg_update(32, text="/ver 99", bot=app.bot))
        print("  ok   comandos de configuración")

        # 8) Ventana nocturna: se fuerza "ahora" dentro de la ventana
        store.set_many({"night_enabled": "1", "night_start": "00:00", "night_end": "23:59"})
        store.enqueue({"kind": "text", "text_html": "nocturno"}, "nocturno")
        store.set_many({"last_publish_at": time.time() - 9999, "next_publish_at": 0})
        antes = len(STATE.calls)
        await publisher.tick()
        assert len(STATE.calls) == antes, "no debe publicar de noche"
        store.set("night_enabled", "0")
        await publisher.tick()
        assert len(STATE.calls) > antes
        print("  ok   ventana nocturna respetada")

        # 9) Reenvío de otro canal: hay que mantener el origen
        store.clear_pending()
        store.set_many({"night_enabled": "0", "paused": "0", "origin_mode": "auto"})
        await app.process_update(
            msg_update(40, text="Post de otro canal", bot=app.bot, reenviado_de="canal_original")
        )
        await app.process_update(msg_update(41, text="/setfooter Mi & Canal", bot=app.bot))
        pend = store.pending()
        assert pend, "no se encoló el reenvío"
        payload = json.loads(pend[-1]["payload"])
        assert payload.get("origin", {}).get("username") == "canal_original", payload
        print("  ok   el reenvío se encola con su origen")

        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        await publisher.tick()
        assert not any(method == "forwardMessage" for method, _ in STATE.calls)
        sent = [data for method, data in STATE.calls if method == 'sendMessage' and data['chat_id'] == CHANNEL]
        assert sent[-1]['text'] == 'Post de otro canal\n\n👤 Vía Canal Original\n\nMi &amp; Canal'
        assert sent[-1]['link_preview_options'] == {"is_disabled": True}  # sin enlace propio
        print("  ok   publicado con autor sin enlace, texto y firma")

        # 9b) Con «Vía» y firma, la vista previa es la del enlace del post
        await app.process_update(
            msg_update(42, text="Mira https://youtu.be/abc hoy", bot=app.bot, reenviado_de="canal_original")
        )
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        await publisher.tick()
        sent = [data for method, data in STATE.calls if method == 'sendMessage' and data['chat_id'] == CHANNEL]
        assert "Mira https://youtu.be/abc hoy" in sent[-1]['text']
        assert sent[-1]['link_preview_options'] == {"url": "https://youtu.be/abc", "prefer_large_media": True}
        print("  ok   vista previa del enlace, también con «Vía» y firma")

        # 9c) El enlace al canal de origen se queda en el texto, pero sin su tarjeta
        await app.process_update(
            msg_update(43, text="Únete: https://t.me/canal_original", bot=app.bot, reenviado_de="canal_original")
        )
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        await publisher.tick()
        sent = [data for method, data in STATE.calls if method == 'sendMessage' and data['chat_id'] == CHANNEL]
        assert "Únete: https://t.me/canal_original" in sent[-1]['text']
        assert sent[-1]['link_preview_options'] == {"is_disabled": True}
        print("  ok   sin vista previa del canal de origen")

        # 10) Álbum reenviado: sigue siendo álbum y lleva la línea «Vía …»
        store.clear_pending()
        for i, mid in enumerate((50, 51, 52)):
            await app.process_update(
                msg_update(mid, photo=True, group="g2", bot=app.bot,
                           caption="fotos" if i == 0 else "", reenviado_de="canal_original")
            )
        await asyncio.sleep(cfg.album_flush_seconds + 0.2)
        await handlers.flush_albums_job()
        antes_grupos = len([c for c in STATE.calls if c[0] == "sendMediaGroup"])
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        await publisher.tick()
        grupos = [c for c in STATE.calls if c[0] == "sendMediaGroup"]
        assert len(grupos) == antes_grupos + 1, "el álbum debe publicarse como álbum"
        primero = grupos[-1][1]["media"][0]
        caption = (primero.get("caption") if isinstance(primero, dict) else primero.caption) or ""
        assert caption == "fotos\n\n👤 Vía Canal Original\n\nMi &amp; Canal", caption
        assert not grupos[-1][1]["media"][1].get("caption")
        print("  ok   álbum reenviado: sigue siendo álbum y con «Vía …» en el pie")

        # 11) /origen cambia el modo
        await app.process_update(msg_update(60, text="/origen texto", bot=app.bot))
        assert (store.get("origin_mode") or "") == "texto", store.get("origin_mode")
        await app.process_update(msg_update(61, text="/origen", bot=app.bot))
        print("  ok   /origen funciona")

        async def channel_post(channel, text, **extra):
            post = {"chat": {"id": channel, "type": "channel"}, "message_id": 99,
                    "date": int(time.time()), "text": text, **extra}
            if text is None:
                post.pop("text")
            await app.process_update(Update.de_json({"update_id": 99, "channel_post": post}, app.bot))

        await app.process_update(msg_update(62, text=r"/separator \n—\n", bot=app.bot))
        await channel_post(CHANNEL, "Manual")
        assert STATE.calls[-1][0] == 'editMessageText', STATE.calls[-1]
        assert STATE.calls[-1][1]['text'] == 'Manual\n—\nMi &amp; Canal'
        assert STATE.calls[-1][1]['link_preview_options'] == {"is_disabled": True}  # ni la de la firma
        tarjeta = {"url": "https://youtu.be/abc", "show_above_text": True}
        await channel_post(CHANNEL, "https://youtu.be/abc", link_preview_options=tarjeta)
        assert STATE.calls[-1][1]['link_preview_options'] == tarjeta  # a mano, se respeta la tuya
        photo = [{"file_id": "f1", "file_unique_id": "u1", "width": 100, "height": 100}]
        await channel_post(CHANNEL, None, photo=photo)
        assert STATE.calls[-1][0] == 'editMessageCaption'
        assert STATE.calls[-1][1]['caption'] == 'Mi &amp; Canal'
        before = len(STATE.calls)
        await channel_post(CHANNEL, "Manual\n—\nMi & Canal")
        await channel_post(CHANNEL - 1, "Otro canal")
        assert len(STATE.calls) == before
        origin = {"type": "hidden_user", "date": int(time.time()), "sender_user_name": "Ana"}
        await channel_post(CHANNEL, "Manual", forward_origin=origin)
        assert len(STATE.calls) == before  # no reemplazar sin autorización
        await app.process_update(msg_update(66, text="/forwardmode copy", bot=app.bot))
        await channel_post(CHANNEL, "Manual", forward_origin=origin)
        assert [method for method, _ in STATE.calls[-3:]] == ['getChatMember', 'sendMessage', 'deleteMessage']
        assert STATE.calls[-2][1]['text'] == 'Manual\n\n👤 Vía Ana\n—\nMi &amp; Canal'
        assert STATE.calls[-1][1]['message_id'] == 99
        await channel_post(CHANNEL, 'a' * 4096, forward_origin=origin)
        assert STATE.calls[-1][0] == 'getChatMember'
        await app.process_update(msg_update(63, text="/addfooter Alternativa", bot=app.bot))
        assert json.loads(store.get('footers')) == ['Mi &amp; Canal', 'Alternativa']
        await app.process_update(msg_update(64, text="/off", bot=app.bot))
        before = len(STATE.calls)
        await channel_post(CHANNEL, "Pausado")
        assert len(STATE.calls) == before
        await app.process_update(msg_update(65, text="/clearfooter", bot=app.bot))
        assert json.loads(store.get('footers')) == []
        print("  ok   firmas, separador, canal manual, pausas y duplicados")

        # 12) Las flechas de reordenación conservan el teclado al editar el mensaje
        store.clear_pending()
        x = store.enqueue({"kind": "text", "text_html": "X"}, "X")
        y = store.enqueue({"kind": "text", "text_html": "Y"}, "Y")
        antes = len(STATE.calls)
        cb = Update.de_json(
            {
                "update_id": 70,
                "callback_query": {
                    "id": "cb-down",
                    "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
                    "chat_instance": "1",
                    "data": f"down:{x}",
                    "message": {
                        "message_id": 778,
                        "date": int(time.time()),
                        "chat": {"id": ADMIN, "type": "private"},
                        "text": "confirmación",
                    },
                },
            },
            bot=app.bot,
        )
        await app.process_update(cb)
        edits = [c[1] for c in STATE.calls[antes:] if c[0] == "editMessageText"]
        assert edits, "debe editarse el mensaje de confirmación"
        markup = edits[0].get("reply_markup")
        assert markup and all(
            data in str(markup) for data in (f"ver:{x}", f"prio:{x}", f"del:{x}", f"up:{x}", f"down:{x}")
        ), markup
        assert "posición 2 de 2" in edits[0]["text"], edits[0]
        assert [r["id"] for r in store.pending()] == [y, x]
        print("  ok   ⬇️ conserva los botones en editMessageText")

        await app.stop()
        await app.shutdown()
    srv.shutdown()
    print("\nIntegración OK ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
