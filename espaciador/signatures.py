"""Firmas del canal, compartidas por la cola y las publicaciones manuales."""
from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from html import escape, unescape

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
