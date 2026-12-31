"""Smoke test de los handlers y del cableado del Application (sin red).

Ejecutar:  BOT_TOKEN=123:ABC python tests/test_handlers.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram.error import BadRequest  # noqa: E402

from espaciador.db import Store  # noqa: E402
from espaciador.handlers import Handlers  # noqa: E402
from espaciador.publisher import Publisher  # noqa: E402
from espaciador.settings import Config  # noqa: E402

ADMIN = 424242


class FakeMessage:
    def __init__(self, recorder: list) -> None:
        self.recorder = recorder
        # Atributos mínimos para que payload.validate / payload_from_message funcionen.
        self.text = "texto de prueba"
        self.caption = None
        self.text_html = None
        self.caption_html = None
        self.photo = None
        self.video = None
        self.animation = None
        self.document = None
        self.audio = None
        self.voice = None
        self.video_note = None
        self.sticker = None
        self.link_preview_options = None
        self.chat_id = 1
        self.message_id = 1
        self.media_group_id = None
        self.forward_origin = None
        self.forward_from_chat = None
        self.forward_from = None
        self.forward_sender_name = None

    async def reply_text(self, text, **kwargs):
        self.recorder.append(("reply", text, kwargs))
        return SimpleNamespace(message_id=1)

    def parse_entities(self, *types):
        return {}


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.id = 777000
        self.channel_admins: set[int] = set()

    async def send_message(self, **kwargs):
        self.calls.append(("send_message", kwargs))
        return SimpleNamespace(message_id=999)

    async def get_chat(self, target):
        return SimpleNamespace(id=-100123, type="channel", username="canal", title="Canal")

    async def get_chat_member(self, chat_id, user_id):
        status = "administrator" if (user_id == self.id or user_id in self.channel_admins) else "member"
        return SimpleNamespace(status=status, can_post_messages=True)

    async def delete_message(self, **kwargs):
        self.calls.append(("delete_message", kwargs))
        return True


class FakeQuery:
    def __init__(self, estado: Optional[dict] = None) -> None:
        # `estado` puede compartirse entre callbacks sobre el mismo mensaje.
        self.estado: dict = estado if estado is not None else {}
        self.editado = None
        self.edit_kwargs: dict = {}
        self.ediciones = 0
        self.answered = False
        self.data = ""
        self.message = SimpleNamespace(reply_text=self._reply)

    async def answer(self, *args, **kwargs):
        self.answered = True

    async def edit_message_text(self, text, **kwargs):
        # Imita a Telegram: si no cambian ni texto ni teclado, devuelve BadRequest.
        markup = str(kwargs.get("reply_markup"))
        if "texto" in self.estado and (text, markup) == (self.estado["texto"], self.estado["markup"]):
            raise BadRequest("Message is not modified")
        self.estado["texto"] = text
        self.estado["markup"] = markup
        self.editado = text
        self.edit_kwargs = kwargs
        self.ediciones += 1

    async def _reply(self, text, **kwargs):
        self.editado = text


def _ctx(args=None) -> SimpleNamespace:
    return SimpleNamespace(args=args or [], bot=FakeBot())


def _update(recorder: list, user_id: int = ADMIN, chat_type: str = "private") -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_message=FakeMessage(recorder),
        effective_chat=SimpleNamespace(id=user_id, type=chat_type),
        callback_query=None,
    )


def _setup(tmp: str):
    cfg = Config(token="123:ABC", admin_ids=[ADMIN], db_path=Path(tmp) / "t.db")
    store = Store(cfg.db_path)
    bot = FakeBot()
    pub = Publisher(store, bot=bot, admin_ids=[ADMIN])
    store.set("channel", "@canal")
    store.set_many({"last_publish_at": 0, "next_publish_at": 0})
    return store, pub, Handlers(store, pub, cfg)


def _run(coro):
    return asyncio.run(coro)


def test_ayuda_y_id():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        rec: list = []
        _run(h.cmd_start(_update(rec), _ctx()))
        assert rec and "Espaciador" in rec[0][1]
        _run(h.cmd_id(_update(rec), _ctx()))
        assert str(ADMIN) in rec[-1][1]
        store.close()


def test_estado_cola_stats():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        store.enqueue({"kind": "text", "text_html": "uno"}, "📝 uno")
        store.enqueue({"kind": "text", "text_html": "dos"}, "📝 dos")
        pub.reschedule(last_publish_at=time.time())
        rec: list = []
        _run(h.cmd_estado(_update(rec), _ctx()))
        assert "Estado" in rec[-1][1] and "2" in rec[-1][1]
        _run(h.cmd_cola(_update(rec), _ctx()))
        assert "#1" in rec[-1][1] and "#2" in rec[-1][1]
        _run(h.cmd_stats(_update(rec), _ctx()))
        store.close()


def test_intervalo_jitter_noche_zona():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        rec: list = []
        _run(h.cmd_intervalo(_update(rec), _ctx(["60", "80"])))
        assert store.get_int("interval_min") == 60 and store.get_int("jitter_max") == 80
        _run(h.cmd_jitter(_update(rec), _ctx(["off"])))
        assert store.get_int("jitter_max") == 60
        _run(h.cmd_jitter(_update(rec), _ctx(["55", "70"])))
        assert store.get_int("interval_min") == 55
        _run(h.cmd_noche(_update(rec), _ctx(["23:00-09:00"])))
        assert store.get("night_start") == "23:00" and store.get_bool("night_enabled")
        _run(h.cmd_noche(_update(rec), _ctx(["off"])))
        assert not store.get_bool("night_enabled")
        _run(h.cmd_zona(_update(rec), _ctx(["America/Bogota"])))
        assert store.get("timezone") == "America/Bogota"
        _run(h.cmd_zona(_update(rec), _ctx(["Marte/Olimpo"])))
        assert store.get("timezone") == "America/Bogota"  # no acepta basura
        # reschedule dejó un hueco válido
        gap = store.get_float("next_publish_at") - store.get_float("last_publish_at")
        assert gap == 0 or gap >= 55 * 60
        store.close()


def test_canal_valida_permisos():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        rec: list = []
        _run(h.cmd_canal(_update(rec), _ctx(["@canal"])))
        assert store.get("channel") == "-100123"
        assert "Canal" in rec[-1][1]
        assert "NO es administrador" not in rec[-1][1]
        store.close()


def test_cola_operaciones():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        a = store.enqueue({"kind": "text", "text_html": "A"}, "A")
        b = store.enqueue({"kind": "text", "text_html": "B"}, "B")
        rec: list = []
        _run(h.cmd_subir(_update(rec), _ctx([str(b)])))
        assert store.next_item()["id"] == b
        _run(h.cmd_saltar(_update(rec), _ctx()))
        assert store.next_item()["id"] == a
        _run(h.cmd_ver(_update(rec), _ctx([str(a)])))
        assert "A" in rec[-1][1]
        _run(h.cmd_borrar(_update(rec), _ctx([str(a)])))
        assert store.count_pending() == 1
        _run(h.cmd_vaciar(_update(rec), _ctx()))
        assert store.count_pending() == 0
        store.close()


def test_hecho_pausar_reanudar():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        rec: list = []
        antes = time.time()
        _run(h.cmd_hecho(_update(rec), _ctx()))
        assert store.get_float("last_publish_at") >= antes
        assert store.get_float("next_publish_at") >= antes + 55 * 60
        _run(h.cmd_pausar(_update(rec), _ctx()))
        assert store.get_bool("paused")
        _run(h.cmd_reanudar(_update(rec), _ctx()))
        assert not store.get_bool("paused")
        store.close()


def test_publicar_ya_con_botones():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        rec: list = []
        _run(h.cmd_publicar_ya(_update(rec), _ctx()))
        assert "pub:yes" in str(rec[-1][2].get("reply_markup"))

        # Callback "sí"
        q = FakeQuery()
        q.data = "pub:yes"
        up = _update(rec)
        up.callback_query = q
        _run(h.on_callback(up, _ctx()))
        assert store.count_pending() == 0
        assert "Publicado" in q.editado

        # Callback "no" y callbacks de item
        store.enqueue({"kind": "text", "text_html": "otro"}, "otro")
        q2 = FakeQuery()
        q2.data = "del:2"
        up2 = _update(rec)
        up2.callback_query = q2
        _run(h.on_callback(up2, _ctx()))
        assert store.count_pending() == 0
        store.close()


def test_cancelar_ultimo():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        store.enqueue({"kind": "text", "text_html": "hola"}, "📝 hola")
        store.set_many({"last_publish_at": time.time() - 7200, "next_publish_at": 0})
        _run(pub.tick())
        assert store.count_pending() == 0
        rec: list = []
        ctx = _ctx()
        _run(h.cmd_cancelar_ultimo(_update(rec), ctx))
        assert store.count_pending() == 1, "vuelve a la cola"
        assert any(c[0] == "delete_message" for c in ctx.bot.calls), ctx.bot.calls
        store.close()


def test_origen_modos():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        rec: list = []
        assert (store.get("origin_mode") or "") == "texto"  # por defecto
        _run(h.cmd_origen(_update(rec), _ctx(["reenvio"])))
        assert store.get("origin_mode") == "texto"
        _run(h.cmd_origen(_update(rec), _ctx(["basura"])))
        assert store.get("origin_mode") == "texto", "no debe aceptar modos inventados"
        _run(h.cmd_origen(_update(rec), _ctx(["texto"])))
        assert store.get("origin_mode") == "texto"
        _run(h.cmd_origen(_update(rec), _ctx()))       # muestra el estado
        assert "origen" in rec[-1][1].lower()
        store.close()


def test_no_admin_es_rechazado():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        rec: list = []
        _run(h.cmd_estado(_update(rec, user_id=999), _ctx()))
        assert "autorizado" in rec[-1][1]
        store.close()


def test_admin_canal_encola_y_usa_botones_pero_no_publicar_ya():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        cana = 555555
        # El mismo bot para todo el test, con `cana` como admin del canal destino.
        pub.bot.channel_admins = {cana}
        ctx = SimpleNamespace(args=[], bot=pub.bot)

        # 1) Un admin del canal (NO en ADMIN_IDS) puede encolar contenido.
        rec: list = []
        _run(h.on_text_content(_update(rec, user_id=cana), ctx))
        assert store.count_pending() == 1

        # 2) Ese admin del canal también puede usar botones por post (Borrar).
        item_id = store.next_item()["id"]
        q = FakeQuery()
        q.data = f"del:{item_id}"
        up = _update(rec, user_id=cana)
        up.callback_query = q
        _run(h.on_callback(up, ctx))
        assert store.count_pending() == 0

        # 3) Pero "pub" (Publicar ahora) sigue siendo solo de ADMIN_IDS.
        store.enqueue({"kind": "text", "text_html": "otro"}, "otro")
        q2 = FakeQuery()
        q2.data = "pub:yes"
        up2 = _update(rec, user_id=cana)
        up2.callback_query = q2
        _run(h.on_callback(up2, ctx))
        assert store.count_pending() == 1, "pub debe seguir siendo solo de ADMIN_IDS"

        # 4) Un usuario que no es ni admin configurado ni admin del canal no encola.
        rec2: list = []
        _run(h.on_text_content(_update(rec2, user_id=999), ctx))
        assert store.count_pending() == 1
        assert "autorizado" in rec2[-1][1]
        store.close()


def test_botones_de_reordenacion_sobreviven_a_flechas_y_prioridad():
    with tempfile.TemporaryDirectory() as tmp:
        store, pub, h = _setup(tmp)
        a = store.enqueue({"kind": "text", "text_html": "A"}, "A")
        b = store.enqueue({"kind": "text", "text_html": "B"}, "B")
        c = store.enqueue({"kind": "text", "text_html": "C"}, "C")
        rec: list = []
        estado_mensaje: dict = {}

        def disparar(data):
            q = FakeQuery(estado_mensaje)
            q.data = data
            up = _update(rec)
            up.callback_query = q
            _run(h.on_callback(up, _ctx()))
            return q

        def botones(q):
            markup = q.edit_kwargs.get("reply_markup")
            assert markup is not None, "el teclado no debe desaparecer"
            return [btn.callback_data for row in markup.inline_keyboard for btn in row]

        esperados = [f"ver:{a}", f"prio:{a}", f"del:{a}", f"up:{a}", f"down:{a}"]

        # Bajar dos veces seguidas sobre el mismo mensaje
        q = disparar(f"down:{a}")
        assert botones(q) == esperados
        assert "posición 2 de 3" in q.editado
        assert [r["id"] for r in store.pending()] == [b, a, c]

        q = disparar(f"down:{a}")
        assert botones(q) == esperados
        assert "posición 3 de 3" in q.editado
        assert [r["id"] for r in store.pending()] == [b, c, a]

        # En el último puesto, ⬇️ no hace nada (sin error ni edición)
        q = disparar(f"down:{a}")
        assert q.ediciones == 0
        assert [r["id"] for r in store.pending()] == [b, c, a]

        # Subir y luego mandar al principio conservando el teclado
        q = disparar(f"up:{a}")
        assert botones(q) == esperados
        assert "posición 2 de 3" in q.editado

        q = disparar(f"prio:{a}")
        assert botones(q) == esperados
        assert "posición 1 de 3" in q.editado
        assert [r["id"] for r in store.pending()] == [a, b, c]

        # Repetir «Prioridad» no rompe aunque Telegram diga "Message is not modified"
        q = disparar(f"prio:{a}")
        assert q.ediciones == 0

        # En el primer puesto, ⬆️ no hace nada
        q = disparar(f"up:{a}")
        assert q.ediciones == 0

        # Borrar sí elimina el teclado porque el post ya no existe
        q = disparar(f"del:{a}")
        assert q.edit_kwargs.get("reply_markup") is None
        assert [r["id"] for r in store.pending()] == [b, c]
        store.close()


def test_wiring_de_la_aplicacion():
    os.environ.setdefault("BOT_TOKEN", "123:ABC")
    import bot as bot_mod

    cfg = Config(token="123:ABC", admin_ids=[ADMIN])
    with tempfile.TemporaryDirectory() as tmp:
        cfg.db_path = Path(tmp) / "app.db"
        app = bot_mod.build_application(cfg)
        assert app.handlers, "debe haber handlers"
        total = sum(len(v) for v in app.handlers.values())
        assert total >= 20, total
        assert app.job_queue is not None
        names = {job.name for job in app.job_queue.jobs()}
        assert names == {"tick", "albums"}, names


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
