"""Persistencia en SQLite: cola de posts + ajustes que se cambian por comandos.

Tres tablas:
  queue           -> un registro por post (un álbum = un solo registro)
  settings        -> clave/valor (intervalo, noche, canal, próximo hueco...)
  source_messages -> identidad de los mensajes de Telegram ya recibidos

Se usa sqlite3 síncrono con WAL: las escrituras son de milisegundos y no hace
falta aiosqlite. El reclamo de los posts también se serializa entre procesos.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

PENDING = "pending"
PUBLISHING = "publishing"
PUBLISHED = "published"
CANCELLED = "cancelled"
ERROR = "error"

# Un proceso que se cae con un post en curso no debe bloquearla para siempre.
# La marca se fija al reclamar; cinco minutos son más que suficiente para una
# llamada a Telegram, incluso con una conexión lenta.
CLAIM_LEASE_SECONDS = 300.0
# El mutex global caduca después que los claims: al recuperarlo, estos ya
# pueden liberarse en la misma pasada de recuperación.
PUBLISH_LOCK_LEASE_SECONDS = CLAIM_LEASE_SECONDS + 30.0


def _source_key(payload: Any) -> Optional[str]:
    """Identidad estable de un mensaje de Telegram, si el payload la incluye.

    Los IDs de mensaje son únicos dentro de un chat. Para un álbum se ordenan
    para que el orden de llegada de sus updates no cree claves distintas.
    Los payloads antiguos o de prueba sin estos campos no se deduplican.
    """
    if not isinstance(payload, dict):
        return None
    chat_id = payload.get("from_chat_id")
    if chat_id is None:
        return None
    try:
        chat = int(chat_id)
    except (TypeError, ValueError):
        return None
    album_id = payload.get("media_group_id")
    if album_id is not None:
        return f"{chat}:album:{album_id}"
    message_ids = payload.get("message_ids")
    if not isinstance(message_ids, (list, tuple)) or not message_ids:
        return None
    try:
        ids = tuple(sorted(int(message_id) for message_id in message_ids))
    except (TypeError, ValueError):
        return None
    return f"{chat}:" + ",".join(str(message_id) for message_id in ids)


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
    "publish_lock_token": "",   # mutex global entre procesos (interno)
    "publish_lock_until": "0",  # caducidad del mutex global (interno)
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
    error        TEXT,
    claimed_at   REAL,
    claim_token  TEXT,
    source_key   TEXT,
    send_started_at REAL
);

CREATE TABLE IF NOT EXISTS source_messages (
    source_key TEXT PRIMARY KEY,
    queue_id   INTEGER NOT NULL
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
            # `CREATE TABLE IF NOT EXISTS` no añade columnas a una base antigua.
            columns = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(queue)").fetchall()
            }
            added_send_started = False
            for name, declaration in (
                ("claimed_at", "REAL"),
                ("claim_token", "TEXT"),
                ("source_key", "TEXT"),
                ("send_started_at", "REAL"),
            ):
                if name not in columns:
                    try:
                        self._conn.execute(f"ALTER TABLE queue ADD COLUMN {name} {declaration}")
                        if name == "send_started_at":
                            added_send_started = True
                    except sqlite3.OperationalError as exc:
                        # Otro proceso puede haber hecho la migración a la vez.
                        if "duplicate column name" not in str(exc).lower():
                            raise
            if added_send_started:
                # Una fila publishing de una versión anterior es ambigua: no
                # sabemos si Telegram ya la aceptó. No la requeue automáticamente.
                self._conn.execute(
                    "UPDATE queue SET send_started_at=COALESCE(claimed_at, ?) "
                    "WHERE status=? AND send_started_at IS NULL",
                    (time.time(), PUBLISHING),
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_queue_source_key ON queue(source_key)"
            )
            for key, value in DEFAULT_SETTINGS.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (key, value)
                )
            # Las instalaciones anteriores también pasan a publicar sin cabecera.
            self._conn.execute(
                "UPDATE settings SET value='texto' WHERE key='origin_mode' AND value IN ('auto','reenvio')"
            )
            self._conn.commit()
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._backfill_source_keys()
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            self.recover_stale_claims()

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
    def _backfill_source_keys(self) -> None:
        """Rellena las claves de filas legacy y conserva una huella incluso si se borra la cola.

        Debe ejecutarse dentro de una transacción. `source_messages` no tiene
        FOREIGN KEY a propósito: un update repetido no debe poder reinsertar un
        mensaje que el usuario ya borró de la cola.
        """
        rows = self._conn.execute(
            "SELECT id, payload, source_key FROM queue ORDER BY id"
        ).fetchall()
        for row in rows:
            key = row["source_key"]
            if not key:
                try:
                    payload = json.loads(row["payload"])
                except (TypeError, ValueError):
                    continue
                key = _source_key(payload)
                if key:
                    self._conn.execute(
                        "UPDATE queue SET source_key=? WHERE id=? AND source_key IS NULL",
                        (key, row["id"]),
                    )
            if key:
                self._conn.execute(
                    "INSERT OR IGNORE INTO source_messages(source_key, queue_id) VALUES(?, ?)",
                    (key, row["id"]),
                )

    def enqueue(self, payload: dict, preview: str = "") -> Optional[int]:
        """Encola un post y devuelve su ID, o `None` si ya estaba registrado.

        La comprobación y la inserción van en `BEGIN IMMEDIATE`: dos procesos
        que reciban el mismo update no pueden crear las dos filas a la vez.
        """
        key = _source_key(payload)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if key:
                    known = self._conn.execute(
                        "SELECT queue_id FROM source_messages WHERE source_key=?", (key,)
                    ).fetchone()
                    if known is None:
                        # También cubre una base antigua que aún no tuvo el backfill.
                        known = self._conn.execute(
                            "SELECT id AS queue_id FROM queue WHERE source_key=? "
                            "ORDER BY id LIMIT 1",
                            (key,),
                        ).fetchone()
                        if known is not None:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO source_messages(source_key, queue_id) "
                                "VALUES(?, ?)",
                                (key, known["queue_id"]),
                            )
                    if known is not None:
                        self._conn.commit()
                        return None

                cur = self._conn.execute(
                    "INSERT INTO queue(created_at, payload, preview, status, source_key) "
                    "VALUES(?, ?, ?, ?, ?)",
                    (
                        time.time(),
                        json.dumps(payload, ensure_ascii=False),
                        preview[:300],
                        PENDING,
                        key,
                    ),
                )
                if key:
                    self._conn.execute(
                        "INSERT INTO source_messages(source_key, queue_id) VALUES(?, ?)",
                        (key, int(cur.lastrowid)),
                    )
                self._conn.commit()
                return int(cur.lastrowid)
            except Exception:
                self._conn.rollback()
                raise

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

    def acquire_publish_lock(self) -> Optional[str]:
        """Adquiere el mutex global de publicación entre procesos.

        Devuelve un token propio, o `None` si otro proceso tiene el mutex
        vigente. La caducidad evita que un proceso caído lo bloquee para siempre.
        """
        token = uuid.uuid4().hex
        now = time.time()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT value FROM settings WHERE key='publish_lock_token'"
                ).fetchone()
                current = row["value"] if row else ""
                until_row = self._conn.execute(
                    "SELECT value FROM settings WHERE key='publish_lock_until'"
                ).fetchone()
                try:
                    until = float(until_row["value"]) if until_row else 0.0
                except (TypeError, ValueError):
                    until = 0.0
                if current and until > now:
                    self._conn.rollback()
                    return None
                self._conn.execute(
                    "INSERT INTO settings(key, value) VALUES('publish_lock_token', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (token,),
                )
                self._conn.execute(
                    "INSERT INTO settings(key, value) VALUES('publish_lock_until', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(now + PUBLISH_LOCK_LEASE_SECONDS),),
                )
                self._conn.commit()
                return token
            except Exception:
                self._conn.rollback()
                raise

    def release_publish_lock(self, token: str) -> bool:
        """Libera el mutex solo si el token coincide con el propietario actual."""
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT value FROM settings WHERE key='publish_lock_token'"
                ).fetchone()
                if row is None or row["value"] != token:
                    self._conn.rollback()
                    return False
                self._conn.execute(
                    "UPDATE settings SET value='' WHERE key='publish_lock_token'"
                )
                self._conn.execute(
                    "UPDATE settings SET value='0' WHERE key='publish_lock_until'"
                )
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def claim_item(self, item_id: int) -> Optional[sqlite3.Row]:
        """Reclama un post y descarta duplicados del mismo mensaje de Telegram.

        El cambio de estado se confirma antes de llamar a Telegram. Además, si
        la cola ya contiene filas duplicadas de una versión anterior, solo una
        puede llegar a `publishing`; las demás pendientes se cancelan en la
        misma transacción.
        """
        token = uuid.uuid4().hex
        with self._lock:
            try:
                # BEGIN IMMEDIATE serializa también a conexiones de otros procesos.
                self._conn.execute("BEGIN IMMEDIATE")
                # También cubre filas insertadas por una versión anterior que
                # aún no tenían source_key ni source_messages.
                self._backfill_source_keys()
                target = self._conn.execute(
                    "SELECT * FROM queue WHERE id=? AND status=?", (item_id, PENDING)
                ).fetchone()
                if target is None:
                    self._conn.rollback()
                    return None

                key = target["source_key"]
                if key:
                    others = self._conn.execute(
                        "SELECT id, status, send_started_at FROM queue "
                        "WHERE source_key=? AND id<>?",
                        (key, item_id),
                    ).fetchall()
                    already_sent = next(
                        (
                            row for row in others
                            if row["status"] in (PUBLISHED, PUBLISHING)
                            or row["send_started_at"] is not None
                        ),
                        None,
                    )
                    pending_duplicates = [
                        row["id"] for row in others if row["status"] == PENDING
                    ]
                    if already_sent is not None:
                        # No enviar una segunda copia aunque ya exista una
                        # publicada o una publicación en curso del mismo origen.
                        ids = pending_duplicates + [item_id]
                        placeholders = ",".join("?" for _ in ids)
                        self._conn.execute(
                            f"UPDATE queue SET status=?, error=?, claimed_at=NULL, "
                            f"claim_token=NULL WHERE status=? AND id IN ({placeholders})",
                            (
                                CANCELLED,
                                f"duplicado del post #{already_sent['id']}",
                                PENDING,
                                *ids,
                            ),
                        )
                        self._conn.commit()
                        return None
                    if pending_duplicates:
                        placeholders = ",".join("?" for _ in pending_duplicates)
                        self._conn.execute(
                            f"UPDATE queue SET status=?, error=?, claimed_at=NULL, "
                            f"claim_token=NULL WHERE status=? AND id IN ({placeholders})",
                            (
                                CANCELLED,
                                f"duplicado del post #{item_id}",
                                PENDING,
                                *pending_duplicates,
                            ),
                        )

                cur = self._conn.execute(
                    "UPDATE queue SET status=?, claimed_at=?, claim_token=? "
                    "WHERE id=? AND status=?",
                    (PUBLISHING, time.time(), token, item_id, PENDING),
                )
                if cur.rowcount != 1:
                    self._conn.rollback()
                    return None
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.item(item_id)

    def mark_send_started(self, item_id: int, claim_token: str) -> bool:
        """Marca que se va a llamar a Telegram, si seguimos siendo dueños del claim.

        Debe confirmarse antes de la llamada. Si este UPDATE falla, el publisher
        no debe enviar: así un fallo de SQLite no crea una ambigüedad invisible.
        """
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                cur = self._conn.execute(
                    "UPDATE queue SET send_started_at=? "
                    "WHERE id=? AND status=? AND claim_token=?",
                    (time.time(), item_id, PUBLISHING, claim_token),
                )
                self._conn.commit()
                return cur.rowcount == 1
            except Exception:
                self._conn.rollback()
                raise

    def release_claim(self, item_id: int, claim_token: str) -> bool:
        """Devuelve a `pending` un post cuyo envío falló, si seguimos siendo su dueño."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE queue SET status=?, claimed_at=NULL, claim_token=NULL, "
                "send_started_at=NULL WHERE id=? AND status=? AND claim_token=?",
                (PENDING, item_id, PUBLISHING, claim_token),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def recover_stale_claims(self, max_age: float = CLAIM_LEASE_SECONDS) -> int:
        """Recupera caídas sin enviar y aísla envíos cuyo resultado es ambiguo.

        Si no se llegó a `mark_send_started`, no se llamó a Telegram y el post
        puede volver a `pending`. Si la marca está presente, el proceso pudo
        caer después de que Telegram aceptara el mensaje: se pasa a `error` y
        no se reenvía automáticamente. Así se prioriza no duplicar sobre reintentar
        ciegamente una publicación ambigua.
        """
        cutoff = time.time() - max_age
        with self._lock:
            # Fast path: un tick normal no debe tomar ni un lock de escritura
            # cuando no hay ningún reclamo vencido.
            stale = self._conn.execute(
                "SELECT 1 FROM queue WHERE status=? AND (claimed_at IS NULL OR claimed_at < ?) LIMIT 1",
                (PUBLISHING, cutoff),
            ).fetchone()
            if stale is None:
                return 0
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                stale_condition = "status=? AND (claimed_at IS NULL OR claimed_at < ?)"
                pre_send = self._conn.execute(
                    f"SELECT id FROM queue WHERE {stale_condition} "
                    "AND send_started_at IS NULL",
                    (PUBLISHING, cutoff),
                ).fetchall()
                ambiguous = self._conn.execute(
                    f"SELECT id FROM queue WHERE {stale_condition} "
                    "AND send_started_at IS NOT NULL",
                    (PUBLISHING, cutoff),
                ).fetchall()
                if not pre_send and not ambiguous:
                    self._conn.rollback()
                    return 0

                recovered = 0
                if pre_send:
                    cur = self._conn.execute(
                        "UPDATE queue SET status=?, claimed_at=NULL, claim_token=NULL, "
                        "send_started_at=NULL WHERE status=? "
                        "AND (claimed_at IS NULL OR claimed_at < ?) "
                        "AND send_started_at IS NULL",
                        (PENDING, PUBLISHING, cutoff),
                    )
                    recovered += cur.rowcount
                if ambiguous:
                    ids = [row["id"] for row in ambiguous]
                    placeholders = ",".join("?" for _ in ids)
                    cur = self._conn.execute(
                        "UPDATE queue SET status=?, error=?, claimed_at=NULL, claim_token=NULL "
                        f"WHERE status=? AND send_started_at IS NOT NULL "
                        f"AND (claimed_at IS NULL OR claimed_at < ?) AND id IN ({placeholders})",
                        (
                            ERROR,
                            "Envío ambiguo: Telegram pudo aceptarlo; revisión manual antes de reintentarlo",
                            PUBLISHING,
                            cutoff,
                            *ids,
                        ),
                    )
                    recovered += cur.rowcount
                    log.warning(
                        "Reclamos ambiguos marcados para revisión manual: %s", ids
                    )
                self._conn.commit()
                return recovered
            except Exception:
                self._conn.rollback()
                raise

    def unresolved_send(self) -> Optional[sqlite3.Row]:
        """Devuelve un envío en curso o ambiguo que debe frenar la cola.

        `publishing` incluye un reclamo todavía válido. Un `error` con marca de
        envío es distinto de un error definitivo: significa que Telegram pudo
        aceptar el mensaje y requiere revisión antes de publicar otro post.
        """
        with self._lock:
            return self._conn.execute(
                "SELECT id, status, send_started_at FROM queue "
                "WHERE status=? OR (status=? AND send_started_at IS NOT NULL) "
                "ORDER BY id LIMIT 1",
                (PUBLISHING, ERROR),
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

    def mark_published(
        self, item_id: int, published_at: float, message_ids: list[int],
        claim_token: Optional[str] = None,
    ) -> bool:
        """Marca un post publicado y libera su reclamo.

        Si se pasa `claim_token`, el update solo actúa si ese proceso sigue
        siendo el dueño del reclamo; un trabajador antiguo no puede sobrescribir
        el estado de uno nuevo.
        """
        with self._lock:
            if claim_token is None:
                cur = self._conn.execute(
                    "UPDATE queue SET status=?, published_at=?, message_ids=?, error=NULL, "
                    "claimed_at=NULL, claim_token=NULL, send_started_at=NULL WHERE id=?",
                    (PUBLISHED, published_at, json.dumps(message_ids), item_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE queue SET status=?, published_at=?, message_ids=?, error=NULL, "
                    "claimed_at=NULL, claim_token=NULL, send_started_at=NULL "
                    "WHERE id=? AND status=? AND claim_token=?",
                    (PUBLISHED, published_at, json.dumps(message_ids), item_id, PUBLISHING, claim_token),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_error(
        self, item_id: int, error: str, claim_token: Optional[str] = None
    ) -> bool:
        with self._lock:
            if claim_token is None:
                cur = self._conn.execute(
                    "UPDATE queue SET status=?, error=?, claimed_at=NULL, claim_token=NULL, "
                    "send_started_at=NULL WHERE id=?",
                    (ERROR, error[:500], item_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE queue SET status=?, error=?, claimed_at=NULL, claim_token=NULL, "
                    "send_started_at=NULL WHERE id=? AND status=? AND claim_token=?",
                    (ERROR, error[:500], item_id, PUBLISHING, claim_token),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def requeue(self, item_id: int) -> bool:
        """Devuelve un post publicado a la cola, al principio (/cancelar_ultimo)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(priority) AS p FROM queue WHERE status=?", (PENDING,)
            ).fetchone()
            top = int(row["p"] or 0) + 1
            cur = self._conn.execute(
                "UPDATE queue SET status=?, published_at=NULL, message_ids=NULL, priority=?, "
                "claimed_at=NULL, claim_token=NULL, send_started_at=NULL WHERE id=? AND status=?",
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
