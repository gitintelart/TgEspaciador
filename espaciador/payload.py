"""Convertir mensajes de Telegram en "posts" guardables y volver a enviarlos.

Un post se guarda como JSON autocontenido, sin copiar ficheros al VPS: se
guardan los `file_id` de Telegram (que no caducan) y los textos ya
renderizados en HTML. Así el post se publica aunque el usuario borre el
mensaje original.

Formato del payload:
    {"kind": "text",  "text_html": "...", "link": "...", "from_chat_id": 1, "message_ids": [1]}
    {"kind": "media", "items": [{...}], "from_chat_id": 1, "message_ids": [1]}
    {"kind": "album", "items": [{...}, ...], "from_chat_id": 1, "message_ids": [...]}

Cada item: {"media_type": "photo|video|...", "file_id": "...", "caption_html": "..."}

`link` es el enlace del que sale la vista previa (null si no hay); nunca uno que
lleve al origen de un reenvío. Si un post encolado por una versión anterior no lo
trae, o trae el del origen, se busca en su HTML al publicar.
"""

from __future__ import annotations

import copy
import logging
import re
from html import escape, unescape
from typing import Iterable, Optional

from telegram import (
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
    MessageEntity,
)
from telegram.error import TelegramError

from .signatures import Signatures, visible

log = logging.getLogger(__name__)

# Tipos de media que se pueden reenviar individualmente
_SINGLE_ATTRS = (
    ("photo", "photo"),
    ("video", "video"),
    ("animation", "animation"),
    ("document", "document"),
    ("audio", "audio"),
    ("voice", "voice"),
    ("video_note", "video_note"),
    ("sticker", "sticker"),
)

# Tipos admitidos dentro de un álbum (sendMediaGroup)
_ALBUM_TYPES = {"photo", "video", "document", "audio"}

MAX_TEXT = 4096
MAX_CAPTION = 1024

_ICONS = {
    "text": "📝",
    "photo": "📷",
    "video": "🎬",
    "animation": "🎞",
    "document": "📄",
    "audio": "🎵",
    "voice": "🎙",
    "video_note": "⭕️",
    "sticker": "🧩",
}


class UnsupportedContent(Exception):
    """El mensaje no se puede convertir en post."""


def _html_text(message: Message) -> str:
    """Texto del mensaje renderizado en HTML (conserva negritas, enlaces, etc.)."""
    html = getattr(message, "text_html", None)
    if html:
        return html
    return escape(message.text or "")


def _html_caption(message: Message) -> str:
    html = getattr(message, "caption_html", None)
    if html:
        return html
    return escape(message.caption or "")


# ----------------------------------------------------------------------
# Enlace del que sale la vista previa
# ----------------------------------------------------------------------
# t.me/nombre, t.me/s/nombre, t.me/boost/nombre, nombre.t.me y las invitaciones t.me/+código
_TELEGRAM_LINK = re.compile(
    r"(?:https?://)?(?:(?:www\.)?(?:t\.me|telegram\.(?:me|dog))/(?:s/|boost/)*([\w+]+)|([\w-]+)\.t\.me\b)",
    re.IGNORECASE,
)
# En el HTML guardado: <a href="..."> o la URL a la vista, con o sin https://
_HTML_LINK = re.compile(
    r'<a href="([^"]+)"'
    r"|((?:(?i:https?)://|\b(?:[\w-]+\.)+[a-z]{2,}(?=[/?#]))(?:\([^\s<()]*\)|[^\s<()])+)"
)


def _leads_to(origin: Optional[dict], url: str) -> bool:
    """¿Lleva al canal, grupo o persona de donde viene el reenvío?"""
    found = _TELEGRAM_LINK.match(url)
    if not origin or not found:
        return False
    name = (found[1] or found[2]).lower()
    if name.startswith("+") or name == "joinchat":
        # Una invitación no dice de quién es; en el post de un canal, casi siempre es la suya
        return origin.get("type") in ("channel", "chat")
    return name == (origin.get("username") or "").lower()


def _first_link(urls: Iterable[str], origin: Optional[dict]) -> Optional[str]:
    """Primer enlace que puede llevar vista previa y no lleva al origen del reenvío."""
    for url in urls:
        if not re.match(r"\w+://", url) and re.search(r"[/?#]", url):
            url = f"http://{url}"  # «youtu.be/abc»
        # Como Telegram, se saltan los tg:// y los dominios sueltos («amazon.es»)
        if url.lower().startswith(("http://", "https://")) and not _leads_to(origin, url):
            return url
    return None


def link_of(message: Message) -> Optional[str]:
    """Enlace para la vista previa: el de la tarjeta del mensaje o, si no sirve, el primero."""
    origin, options = origin_of(message), message.link_preview_options
    if options and options.url and not _leads_to(origin, options.url):
        return options.url
    links = message.parse_entities([MessageEntity.URL, MessageEntity.TEXT_LINK])
    links = sorted(links.items(), key=lambda pair: pair[0].offset)
    return _first_link((entity.url or text for entity, text in links), origin)


def _link_in_html(html: str, origin: Optional[dict]) -> Optional[str]:
    """Lo mismo para los posts antiguos, de los que solo queda el HTML."""
    found = _HTML_LINK.findall(html)
    return _first_link((href or unescape(url).rstrip(".,;:!?…>\"'»”’") for href, url in found), origin)


def detect_media_type(message: Message) -> Optional[str]:
    for attr, kind in _SINGLE_ATTRS:
        if getattr(message, attr, None):
            return kind
    return None


def _file_id(message: Message, media_type: str) -> str:
    if media_type == "photo":
        return message.photo[-1].file_id
    obj = getattr(message, media_type)
    return obj.file_id


def item_from_message(message: Message) -> dict:
    media_type = detect_media_type(message)
    if media_type is None:
        raise UnsupportedContent("mensaje sin media")
    return {
        "media_type": media_type,
        "file_id": _file_id(message, media_type),
        "caption_html": _html_caption(message),
    }


def payload_from_text(message: Message) -> dict:
    text_html = _html_text(message)
    if not text_html.strip():
        raise UnsupportedContent("texto vacío")
    payload = {
        "kind": "text",
        "text_html": text_html,
        "link": link_of(message),
        "from_chat_id": message.chat_id,
        "message_ids": [message.message_id],
    }
    origin = origin_of(message)
    if origin:
        payload["origin"] = origin
    return payload


def payload_from_message(message: Message) -> dict:
    """Post de un único mensaje (texto o media suelto, NO álbum)."""
    if detect_media_type(message) is None:
        return payload_from_text(message)
    payload = {
        "kind": "media",
        "items": [item_from_message(message)],
        "from_chat_id": message.chat_id,
        "message_ids": [message.message_id],
    }
    if getattr(message, "media_group_id", None) is not None:
        payload["media_group_id"] = message.media_group_id
    origin = origin_of(message)
    if origin:
        payload["origin"] = origin
    return payload


def payload_from_album(messages: Iterable[Message]) -> dict:
    """Post de un álbum: todos los mensajes van juntos, un solo hueco."""
    ordered = sorted(messages, key=lambda m: m.message_id)
    items = [item_from_message(m) for m in ordered if detect_media_type(m) in _ALBUM_TYPES]
    if not items:
        raise UnsupportedContent("álbum sin elementos válidos")
    payload = {
        "kind": "album",
        "items": items,
        "from_chat_id": ordered[0].chat_id,
        "message_ids": [m.message_id for m in ordered],
    }
    media_group_id = next(
        (getattr(message, "media_group_id", None) for message in ordered
         if getattr(message, "media_group_id", None) is not None),
        None,
    )
    if media_group_id is not None:
        payload["media_group_id"] = media_group_id
    origin = next((o for o in (origin_of(m) for m in ordered) if o), None)
    if origin:
        payload["origin"] = origin
    return payload


def preview_of(payload: dict) -> str:
    """Resumen corto para /lista y para el mensaje de confirmación."""
    kind = payload.get("kind")
    sufijo = f" · ↩️ {origin_label(payload.get('origin'))}" if payload.get("origin") else ""
    if kind == "text":
        raw = payload.get("text_html", "")
        plain = visible(raw).replace("\n", " ").strip()
        return f"📝 {plain[:90]}{'…' if len(plain) > 90 else ''}{sufijo}"
    items = payload.get("items") or []
    if kind == "album":
        counts: dict[str, int] = {}
        for it in items:
            counts[it["media_type"]] = counts.get(it["media_type"], 0) + 1
        detail = ", ".join(f"{n}×{_ICONS.get(t, t)}" for t, n in counts.items())
        caption = next((it["caption_html"] for it in items if it.get("caption_html")), "")
        head = f"🖼 Álbum de {len(items)} ({detail})" if len(items) > 1 else "🖼 Álbum de 1"
        if caption:
            plain = visible(caption).replace("\n", " ").strip()
            head += f": {plain[:70]}{'…' if len(plain) > 70 else ''}"
        return head + sufijo
    if items:
        it = items[0]
        icon = _ICONS.get(it["media_type"], "📎")
        caption = visible(it.get("caption_html", "")).replace("\n", " ").strip()
        base = f"{icon} {it['media_type']}"
        base = f"{base}: {caption[:80]}{'…' if len(caption) > 80 else ''}" if caption else base
        return base + sufijo
    return "(post)"


def validate(message: Message) -> Optional[str]:
    """Devuelve un aviso para el usuario, o None si el mensaje es apto."""
    if detect_media_type(message) is None:
        if len(message.text or "") > MAX_TEXT:
            return (
                f"⚠️ El texto tiene {len(message.text)} caracteres y el máximo de Telegram es "
                f"{MAX_TEXT}. Mándalo en dos mensajes y se publicarán como dos posts."
            )
        return None
    caption = message.caption or ""
    if len(caption) > MAX_CAPTION:
        return (
            f"⚠️ El pie de foto tiene {len(caption)} caracteres y el máximo es {MAX_CAPTION}. "
            "Recórtalo o mándalo como mensaje de texto aparte."
        )
    return None


# ----------------------------------------------------------------------
# Origen del mensaje (de dónde viene si es un reenvío)
# ----------------------------------------------------------------------
def origin_of(message: Message) -> Optional[dict]:
    """Saca el origen del mensaje (solo si es un reenvío)."""
    fo = getattr(message, "forward_origin", None)
    if fo is None:
        # Campos antiguos, por si llega un mensaje de una versión previa de la API
        chat = getattr(message, "forward_from_chat", None)
        user = getattr(message, "forward_from", None)
        name = getattr(message, "forward_sender_name", None)
        if chat is not None:
            return {
                "type": "channel" if getattr(chat, "type", "") == "channel" else "chat",
                "title": getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id),
                "username": getattr(chat, "username", None),
                "message_id": getattr(message, "forward_from_message_id", None),
            }
        if user is not None:
            return {
                "type": "user",
                "title": user.full_name,
                "username": getattr(user, "username", None),
            }
        if name:
            return {"type": "hidden_user", "title": name}
        return None

    kind = str(getattr(getattr(fo, "type", ""), "value", getattr(fo, "type", ""))).lower()
    if kind == "channel":
        chat = fo.chat
        return {
            "type": "channel",
            "title": getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id),
            "username": getattr(chat, "username", None),
            "message_id": getattr(fo, "message_id", None),
        }
    if kind == "user":
        user = fo.sender_user
        return {
            "type": "user",
            "title": getattr(user, "full_name", None) or "un usuario",
            "username": getattr(user, "username", None),
        }
    if kind == "hidden_user":
        return {"type": "hidden_user", "title": getattr(fo, "sender_user_name", None) or "un usuario"}
    if kind == "chat":
        chat = fo.sender_chat
        return {
            "type": "chat",
            "title": getattr(chat, "title", None) or str(chat.id),
            "username": getattr(chat, "username", None),
        }
    return None


def attribution_text(origin: Optional[dict]) -> Optional[str]:
    """Línea «👤 Vía Nombre», nunca con enlace al canal o usuario de origen."""
    if not origin:
        return None
    title = origin.get("title") or "un usuario"
    # Si el nombre lleva «@canal» o «t.me/canal», Telegram lo enlazaría por su cuenta:
    # se evita con un carácter invisible (U+2060) tras la arroba o el punto.
    title = re.sub(r"([@.])\b", "\\1\u2060", title)
    return f"👤 Vía {escape(title)}"


def origin_label(origin: Optional[dict]) -> str:
    """Texto plano para confirmaciones (sin HTML)."""
    if not origin:
        return ""
    titulo = origin.get("title") or "sin nombre"
    if origin.get("type") == "channel" and origin.get("username"):
        return f"{titulo} (@{origin['username']})"
    return titulo


def decorate(body: str, limit: int, attr: Optional[str], signatures: Signatures) -> str:
    if attr:
        if signatures.has_footer(body):
            # Si el mensaje ya lleva firma, la atribución va inmediatamente
            # antes de ella, no después ni al principio.
            combined = signatures.insert_before_footer(body, attr)
        else:
            # La firma se añade después: queda contenido → Vía… → firma.
            combined = f"{body}\n\n{attr}" if body else attr
        if combined is not None and len(visible(combined)) <= limit:
            body = combined
        else:
            log.warning("No cabe la atribución; se conserva el contenido original")
    return signatures.append(body, limit)


def with_attribution(payload: dict, attr: Optional[str], signatures: Signatures = Signatures()) -> dict:
    """Formatea una copia al publicar; nunca modifica la cola original."""
    post = copy.deepcopy(payload)
    if post["kind"] == "text":
        origin, link = post.get("origin"), post.get("link")
        if "link" not in post or (link and _leads_to(origin, link)):
            link = _link_in_html(post["text_html"], origin)
        post["text_html"] = decorate(post["text_html"], MAX_TEXT, attr, signatures)
        if link:
            # Telegram ignora el tamaño si no se le indica la URL
            post["link_preview"] = LinkPreviewOptions(url=link, prefer_large_media=True)
        else:
            # Que no salga la tarjeta de la firma ni la del origen del reenvío
            post["link_preview"] = LinkPreviewOptions(is_disabled=True)
    elif items := post.get("items"):
        item = next((it for it in items if it.get("caption_html")), items[0])
        if item["media_type"] not in ("sticker", "video_note"):
            item["caption_html"] = decorate(item.get("caption_html") or "", MAX_CAPTION, attr, signatures)
    return post


# ----------------------------------------------------------------------
# Envío
# ----------------------------------------------------------------------
async def send_payload(bot, chat_id: str | int, payload: dict) -> list[int]:
    """Publica el post en el canal. Devuelve los message_id publicados.

    Lanza TelegramError si falla (lo gestiona el publisher).
    """
    kind = payload.get("kind")

    if kind == "text":
        sent = await bot.send_message(
            chat_id=chat_id,
            text=payload["text_html"],
            link_preview_options=payload.get("link_preview"),
            parse_mode="HTML",
        )
        return [sent.message_id]

    items = payload.get("items") or []
    if not items:
        raise TelegramError("post vacío")

    if kind == "album" and len(items) > 1:
        media = [_input_media(it) for it in items[:10]]
        sent_msgs = await bot.send_media_group(chat_id=chat_id, media=media)
        return [m.message_id for m in sent_msgs]

    # media suelto (o álbum de 1)
    it = items[0]
    mtype = it["media_type"]
    caption = it.get("caption_html") or None
    kwargs = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"} if caption else {
        "chat_id": chat_id
    }
    if mtype == "photo":
        sent = await bot.send_photo(photo=it["file_id"], **kwargs)
    elif mtype == "video":
        sent = await bot.send_video(video=it["file_id"], **kwargs)
    elif mtype == "animation":
        sent = await bot.send_animation(animation=it["file_id"], **kwargs)
    elif mtype == "document":
        sent = await bot.send_document(document=it["file_id"], **kwargs)
    elif mtype == "audio":
        sent = await bot.send_audio(audio=it["file_id"], **kwargs)
    elif mtype == "voice":
        sent = await bot.send_voice(voice=it["file_id"], **kwargs)
    elif mtype == "video_note":
        sent = await bot.send_video_note(video_note=it["file_id"], chat_id=chat_id)
    elif mtype == "sticker":
        sent = await bot.send_sticker(sticker=it["file_id"], chat_id=chat_id)
    else:  # fallback: copia el mensaje original
        sent = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=payload["from_chat_id"],
            message_id=payload["message_ids"][0],
        )
    return [sent.message_id]


async def publish_payload(bot, chat_id: str | int, payload: dict, origin_mode: str = "texto",
                          signatures: Signatures = Signatures()) -> list[int]:
    attr = None if origin_mode == "off" else attribution_text(payload.get("origin"))
    return await send_payload(bot, chat_id, with_attribution(payload, attr, signatures))


def _input_media(item: dict):
    mtype = item["media_type"]
    caption = item.get("caption_html") or None
    common = {"media": item["file_id"], "caption": caption}
    if caption:
        common["parse_mode"] = "HTML"
    if mtype == "video":
        return InputMediaVideo(**common)
    if mtype == "document":
        return InputMediaDocument(**common)
    if mtype == "audio":
        return InputMediaAudio(**common)
    return InputMediaPhoto(**common)
