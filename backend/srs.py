"""Интервальные повторения (упрощённый SM-2) и порядок показа карточек."""
import random
from datetime import datetime, timedelta
from typing import Iterable, List, Optional, Tuple

MIN_EASE = 1.3
DEFAULT_EASE = 2.5
_EPOCH = datetime(1970, 1, 1)


def next_schedule(
    ease: float, interval_days: int, repetitions: int, ok: bool, now: datetime
) -> Tuple[float, int, int, datetime]:
    """Новое расписание после ответа.

    Ответы бинарные, поэтому качество SM-2 принимается равным 4 («верно») или 2 («ошибка»).
    При ошибке серия сбрасывается, а карточка сразу снова считается «к повторению».
    Возвращает (ease, interval_days, repetitions, due_at).
    """
    quality = 4 if ok else 2
    ease = max(MIN_EASE, ease + (0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02)))
    if not ok:
        return ease, 0, 0, now
    repetitions += 1
    if repetitions == 1:
        interval = 1
    elif repetitions == 2:
        interval = 6
    else:
        interval = max(interval_days + 1, round(interval_days * ease))
    return ease, interval, repetitions, now + timedelta(days=interval)


def _seconds(value: datetime) -> float:
    return (value - _EPOCH).total_seconds()


def order_cards(
    items: Iterable[Tuple[object, Optional[object]]],
    now: datetime,
    shuffle: bool,
    mistakes_first: bool,
) -> List[Tuple[object, Optional[object]]]:
    """Упорядочивает пары (карточка, статистика).

    mistakes_first=True включает «умный» порядок:
      0 — карточки с последней ошибкой;
      1 — новые и те, у которых подошёл срок повторения;
      2 — остальные, по возрастанию срока.
    Внутри групп порядок случайный, если включено перемешивание.
    """
    ordered = list(items)
    if shuffle:
        random.shuffle(ordered)
    if not mistakes_first:
        return ordered

    def group(item):
        _, stat = item
        if stat is None:
            return (1, 0.0)
        due = stat.due_at or now
        if stat.last is False:
            return (0, _seconds(due))
        if due <= now:
            return (1, 0.0)
        return (2, _seconds(due))

    ordered.sort(key=group)  # сортировка устойчивая — случайность внутри групп сохраняется
    return ordered
