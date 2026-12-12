"""Lógica temporal pura (sin nada de Telegram).

Todo lo que decide *cuándo* se publica vive aquí, para poder testearlo
sin red ni token.
"""

from __future__ import annotations

import random
from datetime import datetime, time as dtime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

MINUTE = 60.0


# --------------------------------------------------------------------------
# Hueco entre publicaciones
# --------------------------------------------------------------------------
def pick_gap_seconds(interval_min: int, jitter_max: int, rng=random) -> float:
    """Devuelve el hueco (en segundos) hasta el siguiente post.

    - Si `jitter_max` <= `interval_min` => hueco fijo de `interval_min` minutos.
    - Si no => entero aleatorio en [interval_min, jitter_max] minutos.

    Nunca devuelve menos de `interval_min`: ese es el suelo duro.
    """
    interval_min = max(1, int(interval_min))
    jitter_max = max(0, int(jitter_max))
    if jitter_max <= interval_min:
        minutes = interval_min
    else:
        minutes = rng.randint(interval_min, jitter_max)
    return minutes * MINUTE


def next_publish_at(last_publish_at: float, gap_seconds: float) -> float:
    """Momento (epoch) en que toca publicar.

    Si nunca se ha publicado (`last_publish_at <= 0`) devuelve 0, que
    significa "publica en cuanto haya algo en la cola".
    """
    if not last_publish_at or last_publish_at <= 0:
        return 0.0
    return float(last_publish_at) + float(gap_seconds)


# --------------------------------------------------------------------------
# Ventana nocturna
# --------------------------------------------------------------------------
def parse_hhmm(value: str) -> dtime:
    """'23:00' -> dtime(23, 0). Lanza ValueError si el formato es incorrecto."""
    raw = (value or "").strip().replace(".", ":")
    if len(raw) == 2 and raw.isdigit():
        raw = f"{raw}:00"
    parts = raw.split(":")
    if len(parts) != 2:
        raise ValueError(f"hora inválida: {value!r} (usa HH:MM)")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"hora fuera de rango: {value!r}")
    return dtime(hour, minute)


def parse_range(value: str) -> tuple[dtime, dtime]:
    """'23:00-09:00' (o '23:00-09:00' con espacios) -> (inicio, fin)."""
    raw = (value or "").replace(" - ", "-").replace(" – ", "-").strip()
    if "-" not in raw:
        raise ValueError("usa el formato HH:MM-HH:MM, por ejemplo 23:00-09:00")
    start, end = raw.split("-", 1)
    return parse_hhmm(start), parse_hhmm(end)


def in_night_window(ts: float, tz_name: str, start: dtime, end: dtime) -> bool:
    """¿El instante `ts` cae dentro de la ventana de silencio?

    Soporta ventanas que cruzan medianoche (23:00 -> 09:00).
    Si start == end, la ventana está desactivada.
    """
    if start == end:
        return False
    local = datetime.fromtimestamp(ts, ZoneInfo(tz_name))
    t = local.time()
    if start < end:
        return start <= t < end
    # Cruza medianoche: 23:00-09:00
    return t >= start or t < end


def night_end_ts(ts: float, tz_name: str, start: dtime, end: dtime) -> Optional[float]:
    """Epoch en que termina la ventana nocturna que contiene (o precede a) `ts`.

    Devuelve None si la ventana está desactivada.
    """
    if start == end:
        return None
    tz = ZoneInfo(tz_name)
    local = datetime.fromtimestamp(ts, tz)
    if start < end:
        end_dt = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
        if end_dt < local:  # ya pasó hoy; no debería ocurrir dentro de la ventana
            end_dt = end_dt + timedelta(days=1)
        return end_dt.timestamp()
    # Ventana que cruza medianoche
    end_dt = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if local.time() >= start:
        end_dt = end_dt + timedelta(days=1)  # termina mañana por la mañana
    return end_dt.timestamp()


def next_window_start_ts(ts: float, tz_name: str, start: dtime) -> float:
    """Epoch del próximo comienzo de la ventana nocturna (para mostrarlo en /estado)."""
    tz = ZoneInfo(tz_name)
    local = datetime.fromtimestamp(ts, tz)
    start_dt = local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    if start_dt.timestamp() <= ts:
        start_dt = start_dt + timedelta(days=1)
    return start_dt.timestamp()


# --------------------------------------------------------------------------
# Formateo para los mensajes del bot
# --------------------------------------------------------------------------
def humanize_delta(seconds: float) -> str:
    """'en 1 h 5 min', 'hace 20 s' ..."""
    seconds = int(round(seconds))
    past = seconds < 0
    seconds = abs(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)

    if days:
        txt = f"{days} d {hours} h"
    elif hours:
        txt = f"{hours} h {minutes} min"
    elif minutes:
        txt = f"{minutes} min"
    else:
        txt = f"{secs} s"
    return f"hace {txt}" if past else f"en {txt}"


def fmt_ts(ts: float, tz_name: str, now: Optional[float] = None) -> str:
    """'hoy 14:32', 'mañana 09:05', '21/11 23:00' + (en 20 min)."""
    if not ts:
        return "—"
    import time as _time

    now = now if now is not None else _time.time()
    tz = ZoneInfo(tz_name)
    dt = datetime.fromtimestamp(ts, tz)
    today = datetime.fromtimestamp(now, tz).date()
    delta_days = (dt.date() - today).days
    if delta_days == 0:
        head = f"hoy {dt:%H:%M}"
    elif delta_days == 1:
        head = f"mañana {dt:%H:%M}"
    elif delta_days == -1:
        head = f"ayer {dt:%H:%M}"
    else:
        head = f"{dt:%d/%m %H:%M}"
    return f"{head} ({humanize_delta(ts - now)})"
