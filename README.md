# Бот графіка відключень Закарпаттяобленерго

Телеграм-бот, який щодня о 06:00 (Київ) надсилає графік відключень для твоєї підчерги,
потім щогодини до 23:00 перевіряє сайт і пише, якщо графік змінився або з'явився графік на завтра.

## Команди

| Команда | Що робить |
|---|---|
| `/start` | привітання і вибір підчерги (1-1 … 6-2) |
| `/info` | повторити інформацію про бота, поточну підчергу і список команд |
| `/group` | змінити підчергу |
| `/today`, `/tomorrow` | показати графік зараз |
| `/calendar` | надсилає `.ics` файл: відкрий на iPhone → «Додати все», і відключення з'являться в Календарі з нагадуванням |
| `/stop` | вимкнути сповіщення |

## Звідки бот бере дані

Основне джерело — JSON API, яким користується інтеграція
[svitlo_live](https://github.com/chaichuk/svitlo_live) для Home Assistant:
`https://dtek-api.svitlo-proxy.workers.dev/` (регіон `zakarpatska-oblast`).
Там для кожної підчерги (`1.1` … `6.2`) є графік на сьогодні й завтра по півгодинах:
`1` — світло є, `2` — світла немає. Розпізнавати картинку більше не потрібно.

Запасний варіант: якщо API недоступне або в ньому ще немає графіка на сьогодні,
бот бере картинку з API сайту outage.zakarpat.energy
(`https://api-outage-zakarpat-energy.inneti.net/api/options?option_key=pw_gpv_image_today`
і `pw_gpv_image_tomorrow`) і розбирає її (`schedule_parser.py`, дату читає через tesseract).
Вимкнути запасний варіант: `IMAGE_FALLBACK=0` у `.env`.

## Встановлення на Raspberry Pi

1. Створи бота в Telegram у [@BotFather](https://t.me/BotFather) (`/newbot`) і скопіюй токен.

2. Скопіюй папку `outage-bot` на Pi у `/home/pi/outage-bot`, наприклад:
   ```bash
   scp -r outage-bot pi@raspberrypi.local:/home/pi/
   ```

3. На Pi:
   ```bash
   sudo apt update
   sudo apt install -y python3-venv tesseract-ocr
   cd ~/outage-bot
   python3 -m venv venv
   venv/bin/pip install -r requirements.txt
   cp .env.example .env
   nano .env          # встав свій BOT_TOKEN
   ```

4. Перевір, що парсер працює:
   ```bash
   venv/bin/python bot.py        # Ctrl+C щоб зупинити
   ```
   Напиши боту `/start`, обери підчергу, і він одразу надішле актуальний графік.

5. Автозапуск через systemd (якщо твій користувач не `pi`, заміни `pi` і шляхи в `outage-bot.service`):
   ```bash
   sudo cp outage-bot.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now outage-bot
   journalctl -u outage-bot -f      # логи
   ```

Час Pi не важливий: розклад рахується в часовому поясі Europe/Kyiv.
Графік кешується в пам'яті: команди користувачів звертаються до API не частіше ніж раз на 15 хв
(`CACHE_MINUTES` у `.env`), а щогодинні перевірки завжди оновлюють його примусово.
Підписки зберігаються в `bot.db` (SQLite) поруч із ботом.

## Перевірити парсер на картинці

```bash
venv/bin/python schedule_parser.py шлях/до/картинки.png
```
