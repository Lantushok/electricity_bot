"""Отримання картинок графіка з сайту Закарпаттяобленерго.

Сторінка https://zakarpat.energy/customers/break-in-electricity-supply/schedule/
сама картинку не містить: вона підтягується з API, яке використовує їхній сайт
outage.zakarpat.energy. Там є два «налаштування» з шляхом до картинки:
  pw_gpv_image_today    — графік на сьогодні
  pw_gpv_image_tomorrow — графік на завтра (з'являється ввечері, якщо є)
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from schedule_parser import ParseError, Schedule, parse_image

API = "https://api-outage-zakarpat-energy.inneti.net"
KEYS = {"pw_gpv_image_today": 0, "pw_gpv_image_tomorrow": 1}
KYIV = ZoneInfo("Europe/Kyiv")
HEADERS = {"User-Agent": "Mozilla/5.0 (outage-schedule-bot)"}

log = logging.getLogger(__name__)

# Кеш: користувацькі команди (/start, /today, ...) беруть графік звідси,
# а сайт смикають не частіше ніж раз на CACHE_MINUTES. Планові перевірки
# оновлюють кеш примусово (force=True).
CACHE_SECONDS = int(os.environ.get("CACHE_MINUTES", "15")) * 60
_cache: dict[date, "Fetched"] = {}
_cache_at: float = 0.0
_lock = asyncio.Lock()
# Розібрані картинки за URL+розміром, щоб не ганяти OCR для того самого файлу
_parsed: dict[str, tuple[bytes, "Schedule"]] = {}


@dataclass
class Fetched:
    schedule: Schedule
    image_url: str
    image: bytes


def kyiv_today() -> date:
    return datetime.now(KYIV).date()


def _fresh_view(data: dict[date, Fetched]) -> dict[date, Fetched]:
    today = kyiv_today()
    return {d: f for d, f in data.items() if d >= today}


async def get_schedules(force: bool = False) -> dict[date, Fetched]:
    """Графіки з кешу; якщо кеш застарів (або force) — завантажує заново.

    Одночасні запити чекають на одне завантаження замість кількох.
    Якщо сайт недоступний, а кеш є — повертає кеш.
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
    """Завантажує з сайту {дата: графік} для всіх опублікованих зараз картинок."""
    result: dict[date, Fetched] = {}
    today = kyiv_today()
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, follow_redirects=True) as client:
        for key, offset in KEYS.items():
            r = await client.get(f"{API}/api/options", params={"option_key": key})
            r.raise_for_status()
            members = r.json().get("hydra:member") or []
            path = (members[0].get("value") or "").strip() if members else ""
            if len(path) <= 1:
                continue
            url = path if path.startswith("http") else API + path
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
            # дата з заголовка картинки надійніша; якщо OCR недоступний — за ключем
            d = sched.date or (today + timedelta(days=offset))
            if d < today:
                continue  # стара картинка, ще не замінена
            sched.date = d
            result[d] = Fetched(sched, url, img.content)
    return result
