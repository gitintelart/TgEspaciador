"""Persistencia en SQLite: cola de posts + ajustes que se cambian por comandos.

Dos tablas:
  queue     -> un registro por post (un álbum = un solo registro)
  settings  -> clave/valor (intervalo, noche, canal, próximo hueco...)

Se usa sqlite3 síncrono con WAL: las escrituras son de milisegundos y el bot
solo escribe desde un proceso, así que no hace falta aiosqlite.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

PENDING = "pending"
PUBLISHED = "published"
CANCELLED = "cancelled"
ERROR = "error"

# Valores por defecto. Si no están en la BD, se crean en el primer arranque.
DEFAULT_SETTINGS: dict[str, str] = {
    "channel": "",              # @canal o -100...
    "interval_min": "55",       # suelo duro del hueco, en minutos
    "jitter_max": "70",         # <= interval_min => hueco fijo
    "night_enabled": "1",
    "night_start": "23:00",
    "night_end": "09:00",
    "timezone": "Europe/Madrid",
    "paused": "0",
    "last_publish_at": "0",     # epoch del último post publicado (o marcado con /hecho)
    "next_publish_at": "0",     # epoch en que toca el siguiente (0 = cuando haya algo)
    "retry_after_at": "0",      # cooldown tras un error de la API
    "notify_publish": "1",      # avisar al admin de cada publicación
    "origin_mode": "texto",     # texto | off
    "last_gap_seconds": "0",    # hueco realmente usado la última vez (informativo)
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   REAL    NOT NULL,
    payload      TEXT    NOT NULL,
    preview      TEXT    NOT NULL DEFAULT '',
    status       TEXT    NOT NULL DEFAULT 'pending',
    priority     INTEGER NOT NULL DEFAULT 0,
    attempts     INTEGER NOT NULL DEFAULT 0,
    published_at REAL,
    message_ids  TEXT,
    error        TEXT
);

CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status, priority DESC, id ASC);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            for key, value in DEFAULT_SETTINGS.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (key, value)
                )
            # Las instalaciones anteriores también pasan a publicar sin cabecera.
            self._conn.execute(
                "UPDATE settings SET value='texto' WHERE key='origin_mode' AND value IN ('auto','reenvio')"
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return DEFAULT_SETTINGS.get(key, default)
        return row["value"]

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    def set_many(self, values: dict[str, Any]) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(k, str(v)) for k, v in values.items()],
            )
            self._conn.commit()

    def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(float(self.get(key) or default))
        except (TypeError, ValueError):
            return default

    def get_float(self, key: str, default: float = 0.0) -> float:
        try:
            return float(self.get(key) or default)
        except (TypeError, ValueError):
            return default

    def get_bool(self, key: str, default: bool = False) -> bool:
        raw = self.get(key)
        if raw is None:
            return default
        return str(raw).strip().lower() in {"1", "true", "yes", "si", "sí", "on"}

    def all_settings(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    # ------------------------------------------------------------------
    # Cola
    # ------------------------------------------------------------------
    def enqueue(self, payload: dict, preview: str = "") -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO queue(created_at, payload, preview, status) VALUES(?, ?, ?, ?)",
                (time.time(), json.dumps(payload, ensure_ascii=False), preview[:300], PENDING),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def item(self, item_id: int) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute("SELECT * FROM queue WHERE id=?", (item_id,)).fetchone()

    def next_item(self) -> Optional[sqlite3.Row]:
        """El siguiente en la cola: prioridad más alta, luego el más antiguo."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM queue WHERE status=? ORDER BY priority DESC, id ASC LIMIT 1",
                (PENDING,),
            ).fetchone()

    def pending(self, limit: int = 50) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM queue WHERE status=? ORDER BY priority DESC, id ASC LIMIT ?",
                (PENDING, limit),
            ).fetchall()

    def count_pending(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE status=?", (PENDING,)
            ).fetchone()
        return int(row["n"])

    def delete(self, item_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM queue WHERE id=? AND status=?", (item_id, PENDING)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def clear_pending(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM queue WHERE status=?", (PENDING,))
            self._conn.commit()
            return cur.rowcount

    def bump_priority(self, item_id: int) -> bool:
        """Manda el post al principio de la cola."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(priority) AS p FROM queue WHERE status=?", (PENDING,)
            ).fetchone()
            top = int(row["p"] or 0) + 1
            cur = self._conn.execute(
                "UPDATE queue SET priority=? WHERE id=? AND status=?",
                (top, item_id, PENDING),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def send_to_back(self, item_id: int) -> bool:
        """Manda el post al final de la cola (/saltar)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(priority) AS p FROM queue WHERE status=?", (PENDING,)
            ).fetchone()
            bottom = int(row["p"] or 0) - 1
            cur = self._conn.execute(
                "UPDATE queue SET priority=? WHERE id=? AND status=?",
                (bottom, item_id, PENDING),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def _renumber_pending(self, ordered_ids: list[int]) -> None:
        """Reescribe las priorities para que el orden `ordered_ids` (cabeza->cola) se respete."""
        n = len(ordered_ids)
        with self._lock:
            self._conn.executemany(
                "UPDATE queue SET priority=? WHERE id=? AND status=?",
                [(n - i, rid, PENDING) for i, rid in enumerate(ordered_ids)],
            )
            self._conn.commit()

    def _pending_ordered_ids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM queue WHERE status=? ORDER BY priority DESC, id ASC",
                (PENDING,),
            ).fetchall()
        return [r["id"] for r in rows]

    def position(self, item_id: int) -> Optional[tuple[int, int]]:
        """Posición (empezando en 1) y total de posts pendientes, o None si no está en cola."""
        ids = self._pending_ordered_ids()
        try:
            return ids.index(item_id) + 1, len(ids)
        except ValueError:
            return None

    def move_up(self, item_id: int) -> bool:
        """Sube el post un puesto en la cola (intercambia con el de arriba)."""
        with self._lock:
            ids = self._pending_ordered_ids()
            try:
                idx = ids.index(item_id)
            except ValueError:
                return False
            if idx <= 0:
                return False
            ids[idx - 1], ids[idx] = ids[idx], ids[idx - 1]
            self._renumber_pending(ids)
            return True

    def move_down(self, item_id: int) -> bool:
        """Baja el post un puesto en la cola (intercambia con el de abajo)."""
        with self._lock:
            ids = self._pending_ordered_ids()
            try:
                idx = ids.index(item_id)
            except ValueError:
                return False
            if idx >= len(ids) - 1:
                return False
            ids[idx], ids[idx + 1] = ids[idx + 1], ids[idx]
            self._renumber_pending(ids)
            return True

    def mark_published(self, item_id: int, published_at: float, message_ids: list[int]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE queue SET status=?, published_at=?, message_ids=?, error=NULL WHERE id=?",
                (PUBLISHED, published_at, json.dumps(message_ids), item_id),
            )
            self._conn.commit()

    def mark_error(self, item_id: int, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE queue SET status=?, error=? WHERE id=?", (ERROR, error[:500], item_id)
            )
            self._conn.commit()

    def requeue(self, item_id: int) -> bool:
        """Devuelve un post publicado a la cola, al principio (/cancelar_ultimo)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(priority) AS p FROM queue WHERE status=?", (PENDING,)
            ).fetchone()
            top = int(row["p"] or 0) + 1
            cur = self._conn.execute(
                "UPDATE queue SET status=?, published_at=NULL, message_ids=NULL, priority=? "
                "WHERE id=? AND status=?",
                (PENDING, top, item_id, PUBLISHED),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def bump_attempts(self, item_id: int) -> int:
        with self._lock:
            self._conn.execute(
                "UPDATE queue SET attempts=attempts+1 WHERE id=?", (item_id,)
            )
            self._conn.commit()
            row = self._conn.execute("SELECT attempts FROM queue WHERE id=?", (item_id,)).fetchone()
        return int(row["attempts"]) if row else 0

    def last_published(self) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM queue WHERE status=? ORDER BY published_at DESC LIMIT 1",
                (PUBLISHED,),
            ).fetchone()

    def prev_published_at(self, published_at: float) -> float:
        """Timestamp del post publicado justo antes de `published_at`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT published_at FROM queue WHERE status=? AND published_at < ? "
                "ORDER BY published_at DESC LIMIT 1",
                (PUBLISHED, published_at),
            ).fetchone()
        return float(row["published_at"]) if row and row["published_at"] else 0.0

    def stats(self, since: float) -> dict[str, int]:
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE status=?", (PUBLISHED,)
            ).fetchone()["n"]
            recent = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE status=? AND published_at>=?",
                (PUBLISHED, since),
            ).fetchone()["n"]
            errors = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE status=?", (ERROR,)
            ).fetchone()["n"]
            queued = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE status=?", (PENDING,)
            ).fetchone()["n"]
        return {
            "total": int(total),
            "recent": int(recent),
            "errors": int(errors),
            "pending": int(queued),
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
