"""Розбір картинки графіка погодинних відключень (ГПВ) Закарпаттяобленерго.

Зараз це запасне джерело: основні дані бот бере з JSON API (див. source.py).

Картинка — таблиця: 12 рядків (підчерги 1-1 … 6-2) × 24 годинні клітинки.
Кожна година ділиться на дві половини по 30 хв. Кольорова половина = відключення.

Ми не покладаємося на фіксовані координати: знаходимо лінії сітки за темними
пікселями, тому невеликі зміни розміру/зсуви картинки не зламають парсер.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date

# numpy / Pillow імпортуються всередині функцій розбору: вони потрібні лише для
# запасного варіанта з картинкою, а Schedule та SUBQUEUES використовує весь бот.

SUBQUEUES = [f"{q}-{s}" for q in range(1, 7) for s in (1, 2)]
SLOTS = 48  # 24 години × 2 половини


class ParseError(Exception):
    pass


@dataclass
class Schedule:
    # підчерга -> рядок з 48 символів, '1' = світла немає, '0' = світло є
    slots: dict[str, str]
    date: date | None = None  # дата з заголовка картинки (якщо вдалося прочитати)

    def intervals(self, subqueue: str) -> list[tuple[int, int]]:
        """Список (початок, кінець) у хвилинах від початку доби."""
        return slots_to_intervals(self.slots[subqueue])


def slots_to_intervals(s: str) -> list[tuple[int, int]]:
    res, start = [], None
    for i, c in enumerate(s + "0"):
        if c == "1" and start is None:
            start = i
        elif c != "1" and start is not None:
            res.append((start * 30, i * 30))
            start = None
    return res


def fmt_min(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _line_positions(profile: np.ndarray, threshold: float) -> list[int]:
    """Центри груп суміжних індексів, де profile > threshold."""
    import numpy as np

    idx = np.where(profile > threshold)[0]
    if len(idx) == 0:
        return []
    groups, cur = [], [idx[0]]
    for i in idx[1:]:
        if i - cur[-1] <= 1:
            cur.append(i)
        else:
            groups.append(cur)
            cur = [i]
    groups.append(cur)
    return [int(round(sum(g) / len(g))) for g in groups]


def _hour_lines(xs: list[int]) -> list[int]:
    """Шукає 25 вертикальних ліній з майже однаковим кроком (24 години)."""
    best: list[int] = []
    for i in range(len(xs)):
        for j in range(i + 1, len(xs)):
            step = xs[j] - xs[i]
            if step < 15:
                continue
            seq = [xs[i], xs[j]]
            for x in xs[j + 1:]:
                if abs((x - seq[-1]) - step) <= max(3, step * 0.06):
                    seq.append(x)
                elif x - seq[-1] > step * 1.5:
                    break
            if len(seq) > len(best):
                best = seq
            if len(best) >= 25:
                return best[:25]
    raise ParseError(f"не знайдено сітку з 24 годин (знайдено {max(len(best) - 1, 0)})")


def _is_dark(px: np.ndarray) -> np.ndarray:
    return px.max(axis=-1) < 110


def _is_coloured(rgb: np.ndarray) -> bool:
    r, g, b = (float(v) for v in rgb)
    # білий фон: усі канали високі; кольорова клітинка: помітна насиченість або темніша
    return (max(r, g, b) - min(r, g, b) > 45) or (min(r, g, b) < 200 and max(r, g, b) < 230)


def parse_image(data: bytes, read_date: bool = True) -> Schedule:
    import numpy as np
    from PIL import Image

    img = Image.open(io.BytesIO(data)).convert("RGB")
    a = np.asarray(img).astype(np.int16)
    h, w, _ = a.shape
    dark = _is_dark(a)

    # 1) вертикальні лінії — шукаємо в нижній частині, де лише рядки даних
    lower = dark[int(h * 0.35): int(h * 0.95)]
    xs = _line_positions(lower.mean(axis=0), 0.6)
    hours = _hour_lines(xs)
    x0, x1 = hours[0], hours[-1]

    # 2) горизонтальні лінії в межах годинної частини таблиці
    ys = _line_positions(dark[:, x0:x1].mean(axis=1), 0.6)

    # 3) рядки даних: смуга між сусідніми лініями, через яку проходять усі годинні лінії
    rows = []
    for y_top, y_bot in zip(ys, ys[1:]):
        if y_bot - y_top < 12:
            continue
        mid = slice(y_top + 3, y_bot - 2)
        through = sum(dark[mid, max(x - 1, 0): x + 2].any(axis=1).mean() > 0.9 for x in hours[1:-1])
        if through >= len(hours) - 3:
            rows.append((y_top, y_bot))
    # заголовок з напівгодинами теж перетинається годинними лініями — він найвищий і йде першим
    if len(rows) == len(SUBQUEUES) + 1:
        rows = rows[1:]
    if len(rows) != len(SUBQUEUES):
        raise ParseError(f"очікувалось {len(SUBQUEUES)} рядків підчерг, знайдено {len(rows)}")

    slots: dict[str, str] = {}
    for name, (y_top, y_bot) in zip(SUBQUEUES, rows):
        pad_y = max(3, (y_bot - y_top) // 4)
        out = []
        for xl, xr in zip(hours, hours[1:]):
            half = (xr - xl) / 2
            for k in range(2):
                cx0 = int(xl + k * half + half * 0.25)
                cx1 = int(xl + k * half + half * 0.75)
                patch = a[y_top + pad_y: y_bot - pad_y, cx0:cx1].reshape(-1, 3)
                # медіана, щоб текст чи лінія не вплинули
                out.append("1" if _is_coloured(np.median(patch, axis=0)) else "0")
        slots[name] = "".join(out)

    sched_date = _read_date(img, x0, x1, ys) if read_date else None
    return Schedule(slots=slots, date=sched_date)


_DATE_RE = re.compile(r"(\d{1,2})[.,](\d{1,2})[.,](\d{4})")


def _read_date(img: Image.Image, x0: int, x1: int, ys: list[int]) -> date | None:
    """Читає дату з заголовка через tesseract, якщо він встановлений."""
    try:
        import pytesseract
    except ImportError:
        return None
    try:
        # заголовок — перша смуга таблиці зверху; беремо верхні ~15% над годинною частиною
        top = ys[0] if ys else 0
        bottom = next((y for y in ys if y - top > 15), int(img.height * 0.15))
        crop = img.crop((x0, top, x1, bottom)).convert("L")
        crop = crop.resize((crop.width * 2, crop.height * 2))
        text = pytesseract.image_to_string(crop, config="--psm 7")
        m = _DATE_RE.search(text.replace(" ", ""))
        if not m:
            return None
        d, mth, y = map(int, m.groups())
        return date(y, mth, d)
    except Exception:
        return None


if __name__ == "__main__":
    import sys

    sch = parse_image(open(sys.argv[1], "rb").read())
    print("Дата:", sch.date)
    for q in SUBQUEUES:
        iv = ", ".join(f"{fmt_min(s)}–{fmt_min(e)}" for s, e in sch.intervals(q)) or "без відключень"
        print(f"{q}: {iv}")
