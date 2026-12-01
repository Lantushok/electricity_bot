"""Телеграм-бот: графік погодинних відключень Закарпаттяобленерго.

Команди:
  /start     — привітання і вибір підчерги
  /info      — повторити інформацію про бота
  /group     — змінити підчергу
  /today     — графік на сьогодні
  /tomorrow  — графік на завтра (якщо вже опублікований)
  /calendar  — .ics файл з відключеннями для календаря iPhone
  /stop      — відписатися від сповіщень

Розклад (час Києва):
  06:00            — щоденна розсилка графіка на сьогодні
  07:00 … 23:00    — перевірка раз на годину, повідомлення лише якщо графік змінився
                     (або з'явився графік на завтра)
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import date, time, timedelta
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from calendar_ics import build_ics
from schedule_parser import SUBQUEUES, fmt_min, slots_to_intervals
from source import KYIV, Fetched, get_schedules, kyiv_today

BASE = Path(__file__).resolve().parent


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env(BASE / ".env")

TOKEN = os.environ.get("BOT_TOKEN", "")
DB_PATH = Path(os.environ.get("DB_PATH", BASE / "bot.db"))
MORNING_HOUR = int(os.environ.get("MORNING_HOUR", "6"))
LAST_CHECK_HOUR = int(os.environ.get("LAST_CHECK_HOUR", "23"))
ALARM_MINUTES = int(os.environ.get("ALARM_MINUTES", "15"))

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

WEEKDAYS = ["понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя"]


# ---------------------------------------------------------------- база даних
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, subqueue TEXT, active INTEGER DEFAULT 1)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS sent (chat_id INTEGER, day TEXT, slots TEXT, PRIMARY KEY (chat_id, day))"
    )
    return con


def set_user(chat_id: int, subqueue: str) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO users(chat_id, subqueue, active) VALUES(?,?,1) "
            "ON CONFLICT(chat_id) DO UPDATE SET subqueue=excluded.subqueue, active=1",
            (chat_id, subqueue),
        )
        con.execute("DELETE FROM sent WHERE chat_id=?", (chat_id,))


def get_subqueue(chat_id: int) -> str | None:
    with db() as con:
        row = con.execute("SELECT subqueue FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    return row[0] if row else None


def deactivate(chat_id: int) -> None:
    with db() as con:
        con.execute("UPDATE users SET active=0 WHERE chat_id=?", (chat_id,))


def active_users() -> list[tuple[int, str]]:
    with db() as con:
        return con.execute("SELECT chat_id, subqueue FROM users WHERE active=1 AND subqueue IS NOT NULL").fetchall()


def get_sent(chat_id: int, day: date) -> str | None:
    with db() as con:
        row = con.execute("SELECT slots FROM sent WHERE chat_id=? AND day=?", (chat_id, day.isoformat())).fetchone()
    return row[0] if row else None


def mark_sent(chat_id: int, day: date, slots: str) -> None:
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO sent(chat_id, day, slots) VALUES(?,?,?)", (chat_id, day.isoformat(), slots)
        )
        con.execute("DELETE FROM sent WHERE day < ?", ((kyiv_today() - timedelta(days=3)).isoformat(),))


# ---------------------------------------------------------------- тексти
def day_title(d: date) -> str:
    today = kyiv_today()
    rel = "сьогодні" if d == today else "завтра" if d == today + timedelta(days=1) else ""
    rel = f"{rel}, " if rel else ""
    return f"{rel}{d:%d.%m.%Y} ({WEEKDAYS[d.weekday()]})"


def dur(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h} год {m} хв" if m else f"{h} год"


def format_slots(slots: str) -> str:
    iv = slots_to_intervals(slots)
    if not iv:
        return "🟢 Відключень не заплановано"
    lines = [f"🔴 {fmt_min(s)}–{fmt_min(e)}  ({dur(e - s)})" for s, e in iv]
    total = sum(e - s for s, e in iv)
    lines.append(f"Без світла всього: {dur(total)}")
    return "\n".join(lines)


def schedule_text(d: date, subqueue: str, slots: str, header: str = "⚡ Графік відключень") -> str:
    return f"<b>{header}</b>\n{day_title(d)}, підчерга <b>{subqueue}</b>\n\n{format_slots(slots)}"


def group_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for q in range(1, 7):
        rows.append([InlineKeyboardButton(f"{q}-{s}", callback_data=f"sq:{q}-{s}") for s in (1, 2)])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- команди
INTRO = (
    "Привіт! Я надсилаю графік погодинних відключень Закарпаттяобленерго.\n\n"
    f"Щодня о {MORNING_HOUR:02d}:00 — графік на день, далі щогодини до {LAST_CHECK_HOUR:02d}:00 "
    "перевіряю сайт і пишу, якщо графік змінився або з'явився графік на завтра."
)

COMMANDS_HELP = (
    "Команди:\n"
    "/today — графік на сьогодні\n"
    "/tomorrow — графік на завтра\n"
    "/group — змінити підчергу\n"
    "/calendar — додати відключення в календар iPhone\n"
    "/info — ця довідка\n"
    "/stop — вимкнути сповіщення"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(f"{INTRO}\n\nОбери свою підчергу:", reply_markup=group_keyboard())


async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    sq = get_subqueue(chat_id)
    with db() as con:
        row = con.execute("SELECT active FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    if sq and row and row[0]:
        status = f"✅ Твоя підчерга: <b>{sq}</b>, сповіщення увімкнено."
    elif sq:
        status = f"🔕 Підчерга {sq}, але сповіщення вимкнено. Увімкнути: /start"
    else:
        status = "Підчергу ще не обрано — натисни /start."
    await update.effective_message.reply_text(
        f"{INTRO}\n\n{status}\n\n{COMMANDS_HELP}", parse_mode=ParseMode.HTML
    )


async def cmd_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    current = get_subqueue(update.effective_chat.id)
    note = f"Зараз обрано: {current}.\n" if current else ""
    await update.effective_message.reply_text(f"{note}Обери підчергу:", reply_markup=group_keyboard())


async def on_group_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    sq = q.data.split(":", 1)[1]
    if sq not in SUBQUEUES:
        await q.answer("Невідома підчерга")
        return
    chat_id = update.effective_chat.id
    set_user(chat_id, sq)
    await q.answer(f"Обрано {sq}")
    await q.edit_message_text(f"✅ Твоя підчерга: {sq}. Команда /group — змінити.")
    # одразу показуємо актуальний графік
    try:
        data = await get_schedules()
    except Exception:
        log.exception("fetch failed")
        await context.bot.send_message(chat_id, "Не вдалося зараз отримати графік з сайту, спробую пізніше.")
        return
    if not data:
        await context.bot.send_message(chat_id, "Графік на сьогодні ще не опубліковано. Повідомлю, щойно з'явиться.")
    for d, f in sorted(data.items()):
        slots = f.schedule.slots[sq]
        await context.bot.send_message(chat_id, schedule_text(d, sq, slots), parse_mode=ParseMode.HTML)
        mark_sent(chat_id, d, slots)


async def _show_day(update: Update, offset: int) -> None:
    chat_id = update.effective_chat.id
    sq = get_subqueue(chat_id)
    if not sq:
        await update.effective_message.reply_text("Спочатку обери підчергу:", reply_markup=group_keyboard())
        return
    try:
        data = await get_schedules()
    except Exception:
        log.exception("fetch failed")
        await update.effective_message.reply_text("Не вдалося отримати графік з сайту. Спробуй пізніше.")
        return
    d = kyiv_today() + timedelta(days=offset)
    f = data.get(d)
    if not f:
        what = "сьогодні" if offset == 0 else "завтра"
        await update.effective_message.reply_text(f"Графік на {what} ще не опубліковано.")
        return
    await update.effective_message.reply_text(schedule_text(d, sq, f.schedule.slots[sq]), parse_mode=ParseMode.HTML)


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_day(update, 0)


async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_day(update, 1)


async def cmd_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    sq = get_subqueue(chat_id)
    if not sq:
        await update.effective_message.reply_text("Спочатку обери підчергу:", reply_markup=group_keyboard())
        return
    try:
        data = await get_schedules()
    except Exception:
        log.exception("fetch failed")
        await update.effective_message.reply_text("Не вдалося отримати графік з сайту. Спробуй пізніше.")
        return
    days = {d: f.schedule.slots[sq] for d, f in data.items()}
    if not any(slots_to_intervals(s) for s in days.values()):
        await update.effective_message.reply_text("Немає запланованих відключень, додавати в календар нічого.")
        return
    ics = build_ics(sq, days, ALARM_MINUTES)
    first = min(days)
    await update.effective_message.reply_document(
        document=ics,
        filename=f"vidkluchennia_{sq}_{first:%d-%m}.ics",
        caption=(
            "📅 Відкрий файл на iPhone → «Додати все» (Add All), і відключення з'являться в Календарі "
            f"з нагадуванням за {ALARM_MINUTES} хв.\n"
            "Якщо графік зміниться — надішли /calendar ще раз (старі події краще видалити)."
        ),
    )


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    deactivate(update.effective_chat.id)
    await update.effective_message.reply_text("Сповіщення вимкнено. Щоб увімкнути знову — /start")


# ---------------------------------------------------------------- розсилки
async def _send(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str) -> bool:
    try:
        await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        return True
    except Forbidden:
        log.info("user %s blocked the bot, deactivating", chat_id)
        deactivate(chat_id)
    except Exception:
        log.exception("send to %s failed", chat_id)
    return False


async def job_morning(context: ContextTypes.DEFAULT_TYPE) -> None:
    """06:00 — графік на сьогодні всім, навіть якщо він не змінився."""
    try:
        data = await get_schedules(force=True)
    except Exception:
        log.exception("morning fetch failed")
        data = None
    today = kyiv_today()
    for chat_id, sq in active_users():
        f = data.get(today) if data else None
        if f:
            slots = f.schedule.slots[sq]
            if await _send(context, chat_id, schedule_text(today, sq, slots, "☀️ Доброго ранку! Графік відключень")):
                mark_sent(chat_id, today, slots)
        else:
            await _send(context, chat_id, "☀️ Графік на сьогодні ще не опубліковано. Перевірятиму щогодини.")
    if data:
        await _notify_changes(context, data, skip_today=True)


async def job_hourly(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        data = await get_schedules(force=True)
    except Exception:
        log.exception("hourly fetch failed")
        return
    await _notify_changes(context, data)


async def _notify_changes(context: ContextTypes.DEFAULT_TYPE, data: dict[date, Fetched], skip_today: bool = False) -> None:
    today = kyiv_today()
    for chat_id, sq in active_users():
        for d, f in sorted(data.items()):
            if skip_today and d == today:
                continue
            new = f.schedule.slots[sq]
            old = get_sent(chat_id, d)
            if old == new:
                continue
            if old is None:
                header = "🆕 Опубліковано графік" if d > today else "⚡ Графік відключень"
                text = schedule_text(d, sq, new, header)
            else:
                text = schedule_text(d, sq, new, "⚠️ Графік змінився!") + f"\n\n<i>Було:</i>\n{format_slots(old)}"
            if await _send(context, chat_id, text):
                mark_sent(chat_id, d, new)


# ---------------------------------------------------------------- запуск
async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [
            ("today", "Графік на сьогодні"),
            ("tomorrow", "Графік на завтра"),
            ("group", "Змінити підчергу"),
            ("calendar", "Додати відключення в календар iPhone"),
            ("info", "Що вміє бот і поточні налаштування"),
            ("stop", "Вимкнути сповіщення"),
        ]
    )


def main() -> None:
    if not TOKEN:
        raise SystemExit("Задай BOT_TOKEN у файлі .env (токен від @BotFather)")
    db().close()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("info", cmd_info))
    app.add_handler(CommandHandler("help", cmd_info))
    app.add_handler(CommandHandler("group", cmd_group))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    app.add_handler(CommandHandler("calendar", cmd_calendar))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CallbackQueryHandler(on_group_chosen, pattern=r"^sq:"))

    jq = app.job_queue
    jq.run_daily(job_morning, time(MORNING_HOUR, 0, tzinfo=KYIV), name="morning")
    for h in range(MORNING_HOUR + 1, LAST_CHECK_HOUR + 1):
        jq.run_daily(job_hourly, time(h, 0, tzinfo=KYIV), name=f"check-{h:02d}")
    log.info("Бот запущено")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
