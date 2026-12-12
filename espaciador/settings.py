"""Configuración de arranque leída del entorno / .env.

Aquí solo van las cosas que NO cambian en caliente.
Lo que se cambia con comandos (/intervalo, /noche, /canal...) se guarda en SQLite.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:  # python-dotenv es opcional: si no está, se usan variables del sistema
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "si", "sí", "on", "y"}


def _ids(value: str | None) -> list[int]:
    out: list[int] = []
    for chunk in (value or "").replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            out.append(int(chunk))
        except ValueError:
            print(f"[config] ADMIN_IDS: ignorando {chunk!r} (no es un número)", file=sys.stderr)
    return out


@dataclass
class Config:
    token: str
    admin_ids: list[int] = field(default_factory=list)
    channel: str = ""            # @canal o -1001234567890 (se puede cambiar luego con /canal)
    db_path: Path = Path("data/espaciador.db")
    timezone: str = "Europe/Madrid"
    interval_min: int = 55
    jitter_max: int = 70
    night_start: str = "23:00"
    night_end: str = "09:00"
    night_enabled: bool = True
    album_flush_seconds: float = 2.5   # espera para agrupar un álbum
    tick_seconds: float = 10.0         # cada cuánto revisa la cola
    log_level: str = "INFO"

    @property
    def is_configured(self) -> bool:
        return bool(self.token)

    @classmethod
    def load(cls, env_file: str | os.PathLike | None = ".env") -> "Config":
        if load_dotenv is not None and env_file:
            candidate = Path(env_file)
            if candidate.is_file():
                load_dotenv(candidate, override=False)
        env = os.environ
        token = (env.get("BOT_TOKEN") or "").strip()
        if not token:
            raise SystemExit(
                "Falta BOT_TOKEN.\n"
                "  · Si existe .env, comprueba que tiene una línea BOT_TOKEN=123456:ABC...\n"
                "  · Si no existe: sudo bash deploy/install.sh  (te lo pide él)\n"
                "  · El token te lo da @BotFather en Telegram (/newbot o /mybots)"
            )
        db_path = Path((env.get("DB_PATH") or "data/espaciador.db").strip()).expanduser()
        return cls(
            token=token,
            admin_ids=_ids(env.get("ADMIN_IDS")),
            channel=(env.get("CHANNEL_ID") or "").strip(),
            db_path=db_path,
            timezone=(env.get("TZ_NAME") or "Europe/Madrid").strip(),
            interval_min=int(env.get("INTERVAL_MIN") or 55),
            jitter_max=int(env.get("JITTER_MAX") or 70),
            night_start=(env.get("NIGHT_START") or "23:00").strip(),
            night_end=(env.get("NIGHT_END") or "09:00").strip(),
            night_enabled=_bool(env.get("NIGHT_ENABLED"), True),
            album_flush_seconds=float(env.get("ALBUM_FLUSH_SECONDS") or 2.5),
            tick_seconds=float(env.get("TICK_SECONDS") or 10),
            log_level=(env.get("LOG_LEVEL") or "INFO").strip().upper(),
        )
