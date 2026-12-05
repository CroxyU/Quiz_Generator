"""Напоминания по почте: «пора повторить карточки» и «серия под угрозой».

Фоновая задача раз в 10 минут проверяет пользователей, у которых включены напоминания и наступил
выбранный ими час (по их часовому поясу). Письмо уходит не чаще раза в сутки и только если
пользователь сегодня ещё не занимался и есть что повторять или есть серия, которую можно потерять.
"""
import asyncio
import traceback
from datetime import date, datetime, timedelta
from typing import Callable, Optional, Set

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import distinct, func, select

from . import mailer
from .db import AnswerLog, AsyncSessionLocal, Card, CardStat, FlashcardSet, User, utcnow
from .deps import loads, normalize_settings
from .security import unsubscribe_signature

CHECK_INTERVAL_SEC = 600
STREAK_LOOKBACK_DAYS = 400


def streak_before(days: Set[str], today: date) -> int:
    """Сколько дней подряд до сегодняшнего (не включая его) пользователь занимался."""
    streak, day = 0, today - timedelta(days=1)
    while day.isoformat() in days:
        streak += 1
        day -= timedelta(days=1)
    return streak


def _plural(n: int, one: str, few: str, many: str) -> str:
    a, b = n % 10, n % 100
    return one if a == 1 and b != 11 else few if 2 <= a <= 4 and not 12 <= b <= 14 else many


def compose(user: User, due: int, streak: int) -> tuple:
    base = mailer.app_base_url()
    lines = [f"Здравствуйте, {user.name or user.username}!", ""]
    if due:
        lines.append(f"Пора повторить {due} {_plural(due, 'карточку', 'карточки', 'карточек')} — "
                     "самое время, чтобы они лучше запомнились.")
    if streak:
        lines.append(f"Ваша серия — {streak} {_plural(streak, 'день', 'дня', 'дней')} подряд. "
                     "Позанимайтесь сегодня, чтобы не потерять её.")
    lines += ["", f"Открыть Шалфей: {base}/", "",
              "Не хотите получать такие письма? Отключить напоминания в один клик:",
              f"{base}/api/unsubscribe?u={user.id}&s={unsubscribe_signature(user.id)}"]
    return "Пора позаниматься — Шалфей", "\n".join(lines)


async def send_due_reminders(
    now: Optional[datetime] = None,
    session_factory=AsyncSessionLocal,
    send: Optional[Callable[[str, str, str], bool]] = None,
) -> int:
    """Рассылает напоминания тем, кому пора. Возвращает число отправленных писем."""
    now = now or utcnow()
    send = send or mailer.send_email
    sent = 0
    async with session_factory() as db:
        for user in (await db.execute(select(User))).scalars().all():
            settings = normalize_settings(loads(user.settings, {}))
            if not settings["remind"]:
                continue
            local = now + timedelta(minutes=settings["tz_offset"])
            local_day = local.date().isoformat()
            if local.hour != settings["remind_hour"] or user.last_reminder_day == local_day:
                continue
            user.last_reminder_day = local_day   # отмечаем сразу: даже если слать нечего, второй раз за день не смотрим

            since = (local.date() - timedelta(days=STREAK_LOOKBACK_DAYS)).isoformat()
            days = {d for (d,) in await db.execute(
                select(distinct(AnswerLog.day)).where(AnswerLog.user_id == user.id, AnswerLog.day >= since)
            )}
            if local_day in days:
                continue   # сегодня уже занимался
            due = (await db.execute(
                select(func.count()).select_from(CardStat)
                .join(Card, Card.id == CardStat.card_id)
                .join(FlashcardSet, FlashcardSet.id == Card.set_id)
                .where(CardStat.user_id == user.id, FlashcardSet.user_id == user.id, CardStat.due_at <= now)
            )).scalar_one()
            streak = streak_before(days, local.date())
            if not due and not streak:
                continue

            subject, text = compose(user, due, streak)
            if await run_in_threadpool(send, user.email, subject, text):
                sent += 1
        await db.commit()
    return sent


async def reminder_loop() -> None:
    while True:
        try:
            sent = await send_due_reminders()
            if sent:
                print(f"[reminders] отправлено напоминаний: {sent}")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — фоновая задача не должна падать из-за одной ошибки
            traceback.print_exc()
        await asyncio.sleep(CHECK_INTERVAL_SEC)
