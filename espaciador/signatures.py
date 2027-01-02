"""Firmas del canal, compartidas por la cola y las publicaciones manuales."""
from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from html import escape, unescape
from typing import Optional

from .db import Store


def visible(html: str) -> str:
    return unescape(re.sub(r'<[^>]*>', '', html))


@dataclass(frozen=True)
class Signatures:
    options: tuple[str, ...] = ()
    separator: str = "\n\n"
    enabled: bool = True

    @classmethod
    def load(cls, store: Store) -> Signatures:
        return cls(tuple(json.loads(store.get('footers') or '[]')),
                   store.get('separator') or '\n\n', store.get_bool('footer_enabled', True))

    def append(self, body: str, limit: int) -> str:
        if not self.enabled or not self.options:
            return body
        if self.has_footer(body):
            return body
        prefix = body + escape(self.separator) if body else ''
        remaining = limit - len(visible(prefix))
        candidates = [option for option in self.options if len(visible(option)) <= remaining]
        return prefix + random.choice(candidates) if candidates else body

    def has_footer(self, body: str) -> bool:
        plain = visible(body).rstrip()
        return any(plain == name or plain.endswith(self.separator + name) or plain.endswith("\n" + name)
               for name in (visible(option).rstrip() for option in self.options))

    def insert_before_footer(self, body: str, insertion: str) -> Optional[str]:
        """Inserta texto justo antes de una firma que ya está al final.

        Devuelve `None` si no reconoce el sufijo. Es importante no adivinarlo:
        una copia de reenvío no debe borrarse si no podemos conservar tanto la
        atribución como la firma.
        """
        if not insertion or not self.has_footer(body):
            return None

        stripped = body.rstrip()
        trailing = body[len(stripped):]
        separators = tuple(dict.fromkeys(
            separator for separator in (escape(self.separator), self.separator, "\n")
            if separator
        ))
        # Las opciones pueden guardarse como HTML o como texto plano. Probamos
        # ambas formas sin alterar el HTML que ya contiene el mensaje.
        options = sorted(self.options, key=len, reverse=True)
        for option in options:
            for option_html in dict.fromkeys((option, escape(option))):
                for separator in separators:
                    suffix = separator + option_html
                    if not stripped.endswith(suffix):
                        continue
                    core = stripped[:-len(suffix)]
                    if core:
                        return core + "\n\n" + insertion + suffix + trailing
                    return insertion + suffix + trailing
                if stripped == option_html:
                    separator = escape(self.separator) or "\n\n"
                    return insertion + separator + option_html + trailing
        return None
