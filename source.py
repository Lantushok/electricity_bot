"""Отримання графіка відключень Закарпаттяобленерго.

Основне джерело — JSON API, яким користується інтеграція svitlo_live для Home Assistant
(https://github.com/chaichuk/svitlo_live, const.py → DTEK_API_URL):
  GET https://dtek-api.svitlo-proxy.workers.dev/
  → {"body": "<json>", "timestamp": ...}, де body = {"date_today", "date_tomorrow", "regions": [...]}
  регіон cpu="zakarpatska-oblast", schedule = {"1.1": {"2026-12-01": {"00:00": 1, "00:30": 2, ...}}}
  код 1 — світло є, 2 — світла немає, 0 / відсутній — невідомо.

Запасне джерело (якщо API недоступне або не має графіка на сьогодні) — картинка з сайту
обленерго, яку розбирає schedule_parser.py:
  https://api-outage-zakarpat-energy.inneti.net/api/options?option_key=pw_gpv_image_today
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from schedule_parser import SLOTS, SUBQUEUES, Schedule

API_URL = os.environ.get("SCHEDULE_API_URL", "https://dtek-api.svitlo-proxy.workers.dev/")
REGION = "zakarpatska-oblast"
IMAGE_API = "https://api-outage-zakarpat-energy.inneti.net"
IMAGE_KEYS = {"pw_gpv_image_today": 0, "pw_gpv_image_tomorrow": 1}
IMAGE_FALLBACK = os.environ.get("IMAGE_FALLBACK", "1") not in ("0", "false", "no")
KYIV = ZoneInfo("Europe/Kyiv")
HEADERS = {"User-Agent": "Mozilla/5.0 (outage-schedule-bot)"}

log = logging.getLogger(__name__)

# Кеш: користувацькі команди (/start, /today, ...) беруть графік звідси,
# а API смикають не частіше ніж раз на CACHE_MINUTES. Планові перевірки
# оновлюють кеш примусово (force=True).
CACHE_SECONDS = int(os.environ.get("CACHE_MINUTES", "15")) * 60
_cache: dict[date, "Fetched"] = {}
_cache_at: float = 0.0
_lock = asyncio.Lock()
# Розібрані картинки за URL, щоб не розбирати той самий файл повторно
_parsed: dict[str, tuple[bytes, Schedule]] = {}


@dataclass
class Fetched:
    schedule: Schedule
    source: str  # "api" або "image"


def kyiv_today() -> date:
    return datetime.now(KYIV).date()


def _fresh_view(data: dict[date, Fetched]) -> dict[date, Fetched]:
    today = kyiv_today()
    return {d: f for d, f in data.items() if d >= today}


async def get_schedules(force: bool = False) -> dict[date, Fetched]:
    """Графіки з кешу; якщо кеш застарів (або force) — завантажує заново.

    Одночасні запити чекають на одне завантаження замість кількох.
    Якщо джерела недоступні, а кеш є — повертає кеш.
    """
    global _cache, _cache_at
    started = time.monotonic()
    async with _lock:
        if _cache_at and _cache_at >= started:
            return _fresh_view(_cache)  # хтось щойно оновив, поки ми чекали
        if not force and _cache_at and time.monotonic() - _cache_at < CACHE_SECONDS:
            return _fresh_view(_cache)
        try:
            data = await fetch_schedules()
        except Exception:
            if _cache_at:
                log.exception("fetch failed, serving cached schedule")
                return _fresh_view(_cache)
            raise
        _cache, _cache_at = data, time.monotonic()
        return _fresh_view(data)


async def fetch_schedules() -> dict[date, Fetched]:
    """{дата: графік} з API; якщо API не дало графіка на сьогодні — добирає з картинок."""
    result: dict[date, Fetched] = {}
    api_error: Exception | None = None
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, follow_redirects=True) as client:
        try:
            result = await fetch_api(client)
        except Exception as e:  # noqa: BLE001
            api_error = e
            log.warning("API недоступне: %s", e)

        if IMAGE_FALLBACK and kyiv_today() not in result:
            try:
                images = await fetch_images(client)
            except Exception:
                log.exception("запасне джерело (картинка) теж не спрацювало")
                images = {}
            for d, f in images.items():
                result.setdefault(d, f)
            if images:
                log.info("використано картинку для: %s", ", ".join(str(d) for d in sorted(images)))

    if not result and api_error:
        raise api_error
    return result


def parse_api(payload: dict) -> dict[date, Schedule]:
    """Розбирає відповідь API в {дата: Schedule} для Закарпаття."""
    body = payload.get("body")
    data = json.loads(body) if isinstance(body, str) else payload
    region = next((r for r in data.get("regions", []) if r.get("cpu") == REGION), None)
    if region is None:
        raise ValueError(f"регіону {REGION} немає у відповіді API")
    queues = region.get("schedule") or {}

    days: dict[date, dict[str, str]] = {}
    for sq in SUBQUEUES:
        for day_iso, slots_map in (queues.get(sq.replace("-", ".")) or {}).items():
            if not isinstance(slots_map, dict):
                continue
            codes = [int(slots_map.get(f"{i // 2:02d}:{(i % 2) * 30:02d}", 0) or 0) for i in range(SLOTS)]
            if not any(c in (1, 2) for c in codes):
                continue  # дата є, але графіка ще немає
            days.setdefault(date.fromisoformat(day_iso), {})[sq] = "".join("1" if c == 2 else "0" for c in codes)

    result: dict[date, Schedule] = {}
    for d, slots in days.items():
        missing = [sq for sq in SUBQUEUES if sq not in slots]
        if missing:
            log.warning("API: на %s немає підчерг %s, пропускаю день", d, ", ".join(missing))
            continue
        result[d] = Schedule(slots=slots, date=d)
    return result


async def fetch_api(client: httpx.AsyncClient) -> dict[date, Fetched]:
    r = await client.get(API_URL)
    r.raise_for_status()
    today = kyiv_today()
    return {d: Fetched(s, "api") for d, s in parse_api(r.json()).items() if d >= today}


async def fetch_images(client: httpx.AsyncClient) -> dict[date, Fetched]:
    """Запасний варіант: картинки графіка з сайту обленерго."""
    from schedule_parser import ParseError, parse_image  # numpy/Pillow потрібні лише тут

    result: dict[date, Fetched] = {}
    today = kyiv_today()
    for key, offset in IMAGE_KEYS.items():
        r = await client.get(f"{IMAGE_API}/api/options", params={"option_key": key})
        r.raise_for_status()
        members = r.json().get("hydra:member") or []
        path = (members[0].get("value") or "").strip() if members else ""
        if len(path) <= 1:
            continue
        url = path if path.startswith("http") else IMAGE_API + path
        img = await client.get(url)
        img.raise_for_status()
        cached = _parsed.get(url)
        if cached and cached[0] == img.content:
            sched = cached[1]
        else:
            try:
                sched = parse_image(img.content)
            except ParseError as e:
                log.error("Не вдалося розібрати %s: %s", url, e)
                continue
            if len(_parsed) > 10:
                _parsed.clear()
            _parsed[url] = (img.content, sched)
        d = sched.date or (today + timedelta(days=offset))
        if d < today:
            continue  # стара картинка, ще не замінена
        sched.date = d
        result[d] = Fetched(sched, "image")
    return result
