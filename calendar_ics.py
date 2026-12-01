"""Генерація .ics файлу з відключеннями для календаря iPhone."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from schedule_parser import slots_to_intervals

KYIV = ZoneInfo("Europe/Kyiv")


def _utc(d: date, minutes: int) -> str:
    local = datetime.combine(d, time(0), KYIV) + timedelta(minutes=minutes)
    # перерахунок через UTC коректно враховує перехід на літній/зимовий час
    local = local.astimezone(timezone.utc)
    return local.strftime("%Y%m%dT%H%M%SZ")


def build_ics(subqueue: str, days: dict[date, str], alarm_minutes: int = 15) -> bytes:
    """days: {дата: рядок 48 слотів для підчерги}."""
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//outage-schedule-bot//UA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:Відключення {subqueue}",
    ]
    for d, slots in sorted(days.items()):
        for start, end in slots_to_intervals(slots):
            uid = f"{d:%Y%m%d}-{start}-{end}-{subqueue}@outage-bot"
            lines += [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{now}",
                f"DTSTART:{_utc(d, start)}",
                f"DTEND:{_utc(d, end)}",
                f"SUMMARY:⚡ Немає світла ({subqueue})",
                "DESCRIPTION:Графік погодинних відключень Закарпаттяобленерго",
                "TRANSP:OPAQUE",
            ]
            if alarm_minutes:
                lines += [
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    "DESCRIPTION:Скоро вимкнуть світло",
                    f"TRIGGER:-PT{alarm_minutes}M",
                    "END:VALARM",
                ]
            lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")
